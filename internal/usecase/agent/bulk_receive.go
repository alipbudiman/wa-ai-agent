package rulebase

import (
	"context"
	"fmt"
	"log"
	"strings"
	"time"

	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

const (
	// Mirrors COLLECT_WINDOW_SECONDS (7.0s) and IDLE_TIMEOUT_SECONDS (300.0s)
	// from the reference channel transport (AI AGENT KO DELVIN/agent/backend/application/ai/channel/wa/bot.py).
	defaultBulkCollectWindow = 7 * time.Second
	defaultBulkIdleTimeout   = 300 * time.Second
	defaultBulkQueueCapacity = 64
	defaultBulkMaxBatchSize  = 20
)

type bulkReceiveMode string

const (
	bulkModeAuthorized bulkReceiveMode = "authorized"
	bulkModeAutoReply  bulkReceiveMode = "auto_reply"
	bulkModePeerRelay  bulkReceiveMode = "peer_relay"
)

type bulkPendingTurn struct {
	Evt            *events.Message
	ResolvedSender types.JID
	Text           string
	Mode           bulkReceiveMode
}

type bulkChatPipeline struct {
	ch     chan bulkPendingTurn
	closed bool
}

func (h *Agents) getBulkBehaviorConfig() cfg_struct.BotBehaviorConfigDB {
	if h != nil && h.bulkConfigProvider != nil {
		return h.bulkConfigProvider()
	}
	return cfg_struct.GetBotBehaviorConfig()
}

func (h *Agents) bulkCollectWindow(cfg cfg_struct.BotBehaviorConfigDB) time.Duration {
	if h != nil && h.bulkCollectWindowOverride > 0 {
		return h.bulkCollectWindowOverride
	}
	if cfg.BulkReceiveWindowSeconds > 0 {
		return time.Duration(cfg.BulkReceiveWindowSeconds) * time.Second
	}
	return defaultBulkCollectWindow
}

func (h *Agents) bulkIdleTimeout() time.Duration {
	if h != nil && h.bulkIdleTimeoutOverride > 0 {
		return h.bulkIdleTimeoutOverride
	}
	return defaultBulkIdleTimeout
}

func (h *Agents) shouldBulkReceive(mode bulkReceiveMode, cfg cfg_struct.BotBehaviorConfigDB) bool {
	if !cfg.BulkReceiveEnabled {
		return false
	}
	scope := strings.ToLower(strings.TrimSpace(cfg.BulkReceiveScope))
	if scope == "" {
		scope = cfg_struct.BulkReceiveScopeAll
	}
	switch mode {
	case bulkModeAuthorized:
		return scope == cfg_struct.BulkReceiveScopeAll || scope == cfg_struct.BulkReceiveScopeAuthorizedOnly
	case bulkModeAutoReply, bulkModePeerRelay:
		return scope == cfg_struct.BulkReceiveScopeAll || scope == cfg_struct.BulkReceiveScopeReplyOnly
	default:
		return false
	}
}

func (h *Agents) bulkPipelineKey(v *events.Message, resolvedSender types.JID, mode bulkReceiveMode) string {
	chatID := ""
	if v != nil {
		chatID = v.Info.Chat.ToNonAD().String()
	}
	senderKey := ""
	if resolvedSender.User != "" {
		senderKey = resolvedSender.ToNonAD().String()
	} else if v != nil {
		senderKey = v.Info.Sender.ToNonAD().String()
	}

	baseKey := chatID
	// In group chats, isolate bursts per (chat, sender) so User A's rapid
	// messages never get merged with User B's unrelated message.
	if v != nil && v.Info.Chat.Server == types.GroupServer && senderKey != "" {
		baseKey = chatID + "|" + senderKey
	}
	if baseKey == "" {
		baseKey = senderKey
	}
	if mode == bulkModePeerRelay {
		return "relay:" + baseKey
	}
	return baseKey
}

func (h *Agents) enqueueBulkTurn(key string, turn bulkPendingTurn) {
	if h == nil {
		return
	}
	if strings.TrimSpace(key) == "" {
		h.processBulkBatch([]bulkPendingTurn{turn})
		return
	}

	for attempt := 0; attempt < 2; attempt++ {
		h.bulkMu.Lock()
		if h.bulkPipelines == nil {
			h.bulkPipelines = make(map[string]*bulkChatPipeline)
		}
		pipe, exists := h.bulkPipelines[key]
		if !exists || pipe == nil || pipe.closed {
			pipe = &bulkChatPipeline{
				ch: make(chan bulkPendingTurn, defaultBulkQueueCapacity),
			}
			h.bulkPipelines[key] = pipe
			go h.runBulkPipeline(key, pipe)
		}
		ch := pipe.ch
		h.bulkMu.Unlock()

		// Non-blocking fast path; fall back to blocking send if channel is full.
		// Recover in the rare case an idle worker closed the channel concurrently.
		sent := false
		func() {
			defer func() {
				if r := recover(); r != nil {
					sent = false
				}
			}()
			select {
			case ch <- turn:
				sent = true
			default:
				ch <- turn
				sent = true
			}
		}()
		if sent {
			return
		}
	}

	// Fallback: never drop a turn even under extreme teardown races.
	h.processBulkBatch([]bulkPendingTurn{turn})
}

func (h *Agents) runBulkPipeline(key string, pipe *bulkChatPipeline) {
	idleTimeout := h.bulkIdleTimeout()
	idleTimer := time.NewTimer(idleTimeout)
	defer idleTimer.Stop()

	for {
		// Reset idle timer cleanly before waiting for the next first turn.
		if !idleTimer.Stop() {
			select {
			case <-idleTimer.C:
			default:
			}
		}
		idleTimer.Reset(idleTimeout)

		var first bulkPendingTurn
		var ok bool
		select {
		case first, ok = <-pipe.ch:
			if !ok {
				return
			}
		case <-idleTimer.C:
			// Double-check under lock so no concurrently enqueued turn is lost.
			h.bulkMu.Lock()
			if len(pipe.ch) == 0 {
				pipe.closed = true
				if cur, exists := h.bulkPipelines[key]; exists && cur == pipe {
					delete(h.bulkPipelines, key)
				}
				close(pipe.ch)
				h.bulkMu.Unlock()
				return
			}
			h.bulkMu.Unlock()
			continue
		}

		// Phase 1 — Collect burst within COLLECT_WINDOW_SECONDS (matching reference
		// wa/bot.py & tg/bot/bot.py: deadline = now + window).
		cfg := h.getBulkBehaviorConfig()
		window := h.bulkCollectWindow(cfg)
		batch := make([]bulkPendingTurn, 1, 8)
		batch[0] = first

		if window > 0 {
			collectTimer := time.NewTimer(window)
			collecting := true
			for collecting && len(batch) < defaultBulkMaxBatchSize {
				select {
				case nextTurn, open := <-pipe.ch:
					if !open {
						collecting = false
						break
					}
					batch = append(batch, nextTurn)
				case <-collectTimer.C:
					collecting = false
				}
			}
			if !collectTimer.Stop() {
				select {
				case <-collectTimer.C:
				default:
				}
			}
		}

		// Phase 2 — Process the collected batch as a single AI turn.
		// Any turns arriving while the AI runs stay queued in pipe.ch and become
		// the next batch automatically.
		h.processBulkBatch(batch)
	}
}

func (h *Agents) processBulkBatch(batch []bulkPendingTurn) {
	if len(batch) == 0 {
		return
	}

	// Preserve mode boundaries if a chat somehow enqueues different modes in one window.
	start := 0
	for start < len(batch) {
		mode := batch[start].Mode
		end := start + 1
		for end < len(batch) && batch[end].Mode == mode {
			end++
		}
		h.dispatchBulkModeGroup(mode, batch[start:end])
		start = end
	}
}

func (h *Agents) dispatchBulkModeGroup(mode bulkReceiveMode, group []bulkPendingTurn) {
	if len(group) == 0 {
		return
	}

	texts := make([]string, 0, len(group))
	for _, item := range group {
		trimmed := strings.TrimSpace(item.Text)
		if trimmed != "" {
			texts = append(texts, trimmed)
		}
	}
	if len(texts) == 0 {
		return
	}

	combinedText := strings.Join(texts, "\n")
	last := group[len(group)-1]
	if len(group) > 1 {
		chatLabel := ""
		if last.Evt != nil {
			chatLabel = last.Evt.Info.Chat.String()
		}
		log.Printf("bulk-receive: merged %d rapid messages for %s (mode=%s)", len(group), chatLabel, mode)
	}

	switch mode {
	case bulkModeAuthorized:
		if h.bulkAuthorizedDispatch != nil {
			h.bulkAuthorizedDispatch(last.Evt, combinedText)
			return
		}
		h.ChatHandler(last.Evt, combinedText)
	case bulkModeAutoReply:
		if h.bulkAutoReplyDispatch != nil {
			_ = h.bulkAutoReplyDispatch(last.Evt, last.ResolvedSender, combinedText)
			return
		}
		if err := h.autoReplyAIHandler(last.Evt, last.ResolvedSender, combinedText); err != nil {
			if h.waclient != nil && last.Evt != nil {
				_ = h.waclient.SendText(context.Background(), last.Evt.Info.Chat.String(), &waE2E.Message{
					Conversation: proto.String(fmt.Sprintf("🤖_Sorry, I encountered an error while processing your request._\nError Details: %s", err.Error())),
				})
			}
			log.Printf("failed to process batched auto-reply for user %s: %v", last.ResolvedSender.User, err)
		} else {
			log.Printf("successfully processed batched auto-reply for user %s (%d msgs)", last.ResolvedSender.User, len(group))
		}
	case bulkModePeerRelay:
		if h.bulkPeerRelayDispatch != nil {
			h.bulkPeerRelayDispatch(last.Evt, combinedText)
			return
		}
		h.HandlePeerRelayIncoming(last.Evt, combinedText)
	}
}

func (h *Agents) enqueueAuthorizedTurn(v *events.Message, text string) {
	cfg := h.getBulkBehaviorConfig()
	if !h.shouldBulkReceive(bulkModeAuthorized, cfg) {
		if h.bulkAuthorizedDispatch != nil {
			h.bulkAuthorizedDispatch(v, text)
			return
		}
		h.ChatHandler(v, text)
		return
	}
	resolved := h.resolveSender(v)
	key := h.bulkPipelineKey(v, resolved, bulkModeAuthorized)
	h.enqueueBulkTurn(key, bulkPendingTurn{
		Evt:            v,
		ResolvedSender: resolved,
		Text:           text,
		Mode:           bulkModeAuthorized,
	})
}

func (h *Agents) enqueueAutoReplyTurn(v *events.Message, resolvedSender types.JID, text string) error {
	cfg := h.getBulkBehaviorConfig()
	if !h.shouldBulkReceive(bulkModeAutoReply, cfg) {
		if h.bulkAutoReplyDispatch != nil {
			return h.bulkAutoReplyDispatch(v, resolvedSender, text)
		}
		return h.autoReplyAIHandler(v, resolvedSender, text)
	}
	key := h.bulkPipelineKey(v, resolvedSender, bulkModeAutoReply)
	h.enqueueBulkTurn(key, bulkPendingTurn{
		Evt:            v,
		ResolvedSender: resolvedSender,
		Text:           text,
		Mode:           bulkModeAutoReply,
	})
	return nil
}

func (h *Agents) enqueuePeerRelayTurn(v *events.Message, text string) {
	cfg := h.getBulkBehaviorConfig()
	if !h.shouldBulkReceive(bulkModePeerRelay, cfg) {
		if h.bulkPeerRelayDispatch != nil {
			go h.bulkPeerRelayDispatch(v, text)
			return
		}
		go h.HandlePeerRelayIncoming(v, text)
		return
	}
	resolved := h.resolveSender(v)
	key := h.bulkPipelineKey(v, resolved, bulkModePeerRelay)
	h.enqueueBulkTurn(key, bulkPendingTurn{
		Evt:            v,
		ResolvedSender: resolved,
		Text:           text,
		Mode:           bulkModePeerRelay,
	})
}

// ShutdownBulkPipelines closes all active per-chat bulk pipelines cleanly (used in tests/shutdown).
func (h *Agents) ShutdownBulkPipelines() {
	if h == nil {
		return
	}
	h.bulkMu.Lock()
	defer h.bulkMu.Unlock()
	for key, pipe := range h.bulkPipelines {
		if pipe != nil && !pipe.closed {
			pipe.closed = true
			close(pipe.ch)
		}
		delete(h.bulkPipelines, key)
	}
}
