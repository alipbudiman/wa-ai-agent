package rulebase

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log"
	"net/http"
	"os"
	"strings"
	"time"

	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

type passiveContextPayload struct {
	ThreadID    string `json:"thread_id"`
	UserNumber  string `json:"user_number"`
	ContactName string `json:"contact_name,omitempty"`
	Message     string `json:"message"`
	ChatJID     string `json:"chat_jid,omitempty"`
	IsGroup     bool   `json:"is_group,omitempty"`
}

type proactiveRelayNotifyPayload struct {
	SessionID          string                     `json:"session_id"`
	RequesterChatJID   string                     `json:"requester_chat_jid"`
	RequesterSenderJID string                     `json:"requester_sender_jid"`
	ReceiverJID        string                     `json:"receiver_jid"`
	ReceiverName       string                     `json:"receiver_name"`
	OriginalMessage    string                     `json:"original_message"`
	ReplyText          string                     `json:"reply_text"`
	ReplyCount         int                        `json:"reply_count"`
	Turns              []cfg_struct.PeerRelayTurn `json:"turns,omitempty"`
	MediaPath          string                     `json:"media_path,omitempty"`
	MediaKind          string                     `json:"media_kind,omitempty"`
}

type proactiveRelayNotifyResponse struct {
	Success         bool   `json:"success"`
	Delivered       bool   `json:"delivered"`
	WorkflowHandled bool   `json:"workflow_handled,omitempty"`
	ActionTaken     string `json:"action_taken,omitempty"`
	Message         string `json:"message"`
}

func resolveBrainAPIBaseURL() string {
	brainURL := strings.TrimRight(strings.TrimSpace(os.Getenv("BRAIN_API_BASE_URL")), "/")
	if brainURL == "" {
		brainURL = strings.TrimRight(strings.TrimSpace(os.Getenv("BRAIN_API_URL")), "/")
	}
	if brainURL == "" {
		brainURL = "http://127.0.0.1:8000"
	}
	return brainURL
}

func buildBrainEndpoint(path string) string {
	base := resolveBrainAPIBaseURL()
	cleanPath := strings.TrimPrefix(path, "/")
	if strings.HasSuffix(base, "/api/v1") {
		return base + "/" + cleanPath
	}
	return base + "/api/v1/" + cleanPath
}

// recordPassiveIncomingContext ensures the AI agent ALWAYS receives and stores
// context from incoming unauthorized messages even when auto-reply-config is OFF,
// without sending any automatic reply to the unauthorized sender.
func (h *Agents) recordPassiveIncomingContext(v *events.Message, resolvedSender types.JID, senderNumber, messageText string) {
	cleanText := strings.TrimSpace(messageText)
	if v == nil || cleanText == "" {
		return
	}
	isGroup := v.Info.Chat.Server == types.GroupServer
	threadID := resolvedSender.ToNonAD().String()
	if isGroup {
		threadID = v.Info.Chat.ToNonAD().String()
	}
	contactName := strings.TrimSpace(v.Info.PushName)
	if contactName == "" && h.waclient != nil {
		if info, err := h.waclient.GetContact(context.Background(), resolvedSender.String()); err == nil {
			if info.FullName != "" {
				contactName = info.FullName
			} else if info.PushName != "" {
				contactName = info.PushName
			}
		}
	}

	payload := passiveContextPayload{
		ThreadID:    threadID,
		UserNumber:  resolvedSender.ToNonAD().String(),
		ContactName: contactName,
		Message:     cleanText,
		ChatJID:     v.Info.Chat.ToNonAD().String(),
		IsGroup:     isGroup,
	}
	body, err := json.Marshal(payload)
	if err != nil {
		return
	}
	req, err := http.NewRequest(http.MethodPost, buildBrainEndpoint("relay/passive-context"), bytes.NewReader(body))
	if err != nil {
		return
	}
	req.Header.Set("Content-Type", "application/json")
	client := &http.Client{Timeout: 15 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		log.Printf("passive context capture warning for %s: %v", senderNumber, err)
		return
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 {
		log.Printf("passive context capture returned status %d for %s", resp.StatusCode, senderNumber)
	}
}

// resolvePeerRelayDisplayName fetches a human-friendly name for a peer JID.
func (h *Agents) resolvePeerRelayDisplayName(targetJID, pushName string) string {
	if strings.TrimSpace(pushName) != "" {
		return strings.TrimSpace(pushName)
	}
	if h != nil && h.waclient != nil && strings.TrimSpace(targetJID) != "" {
		if info, err := h.waclient.GetContact(context.Background(), targetJID); err == nil {
			if strings.TrimSpace(info.FullName) != "" {
				return strings.TrimSpace(info.FullName)
			}
			if strings.TrimSpace(info.PushName) != "" {
				return strings.TrimSpace(info.PushName)
			}
		}
	}
	if key := cfg_struct.NormalizePhoneKey(targetJID); key != "" {
		return key
	}
	return targetJID
}

// registerPeerRelayOutbound stores/refreshes an active peer-to-peer relay linking the
// authorized requester and the target receiver so replies are proactively routed back.
func (h *Agents) registerPeerRelayOutbound(requesterChatJID, requesterSenderJID, requesterName, receiverJID, receiverName, message, outboundMsgID string) {
	sess, err := cfg_struct.UpsertPeerRelaySession(cfg_struct.PeerRelaySession{
		RequesterChatJID:   requesterChatJID,
		RequesterSenderJID: requesterSenderJID,
		RequesterName:      requesterName,
		ReceiverJID:        receiverJID,
		ReceiverPhoneKey:   cfg_struct.NormalizePhoneKey(receiverJID),
		ReceiverName:       receiverName,
		OriginalMessage:    message,
		OutboundMessageID:  outboundMsgID,
	})
	if err != nil {
		log.Printf("peer-relay: failed to register session (%s -> %s): %v", requesterChatJID, receiverJID, err)
		return
	}
	if sess != nil {
		log.Printf("peer-relay: active session %s linked requester=%s <-> receiver=%s (%s)", sess.SessionID, sess.RequesterChatJID, sess.ReceiverJID, sess.ReceiverPhoneKey)
	}
}

// HasActivePeerRelayWorkflow checks synchronously whether the incoming message
// belongs to an active peer-relay workflow harness (e.g. waiting for a peer's
// answer to clarify/extract data and trigger downstream actions). When true,
// callers should skip competing Reply Agent auto-replies so the peer receives
// only the workflow harness's purposeful follow-up (while still recording Inbox).
func (h *Agents) HasActivePeerRelayWorkflow(v *events.Message) bool {
	if v == nil || v.Info.IsFromMe {
		return false
	}
	resolvedSender := h.resolveSender(v).ToNonAD()
	senderJID := resolvedSender.String()
	senderPhoneKey := cfg_struct.NormalizePhoneKey(senderJID)
	chatJID := v.Info.Chat.ToNonAD().String()

	quotedID := ""
	if v.Message != nil {
		if ci := getMessageContextInfo(v.Message); ci != nil {
			quotedID = strings.TrimSpace(ci.GetStanzaID())
		}
	}

	sessions, err := cfg_struct.FindActivePeerRelaysByReceiver(chatJID, senderJID, senderPhoneKey, quotedID)
	if err != nil || len(sessions) == 0 {
		return false
	}
	for _, sess := range sessions {
		reqPhoneKey := cfg_struct.NormalizePhoneKey(sess.RequesterSenderJID)
		if strings.EqualFold(senderJID, sess.RequesterSenderJID) ||
			strings.EqualFold(chatJID, sess.RequesterChatJID) ||
			(reqPhoneKey != "" && reqPhoneKey == senderPhoneKey) {
			continue
		}
		if strings.HasSuffix(sess.ReceiverJID, "@g.us") && !strings.EqualFold(chatJID, sess.ReceiverJID) {
			continue
		}
		if cfg_struct.SessionHasActiveWorkflow(sess) {
			return true
		}
	}
	return false
}

// HandlePeerRelayIncoming checks whether an incoming message is a reply from a receiver
// in an active peer-to-peer relay session. Runs BY DEFAULT even when auto-reply-config is OFF.
// Replies are routed strictly peer-to-peer back to the original RequesterChatJID (NEVER
// broadcast to Reply Agent Admin Dashboard).
func (h *Agents) HandlePeerRelayIncoming(v *events.Message, incomingText string) int {
	cleanText := strings.TrimSpace(incomingText)
	if v == nil || v.Info.IsFromMe || cleanText == "" {
		return 0
	}
	resolvedSender := h.resolveSender(v).ToNonAD()
	senderJID := resolvedSender.String()
	senderPhoneKey := cfg_struct.NormalizePhoneKey(senderJID)
	chatJID := v.Info.Chat.ToNonAD().String()

	quotedID := ""
	if v.Message != nil {
		if ci := getMessageContextInfo(v.Message); ci != nil {
			quotedID = strings.TrimSpace(ci.GetStanzaID())
		}
	}

	sessions, err := cfg_struct.FindActivePeerRelaysByReceiver(chatJID, senderJID, senderPhoneKey, quotedID)
	if err != nil || len(sessions) == 0 {
		return 0
	}

	notified := 0
	for _, sess := range sessions {
		// Prevent self-loop: never relay a requester's own message back to themselves.
		reqPhoneKey := cfg_struct.NormalizePhoneKey(sess.RequesterSenderJID)
		if strings.EqualFold(senderJID, sess.RequesterSenderJID) ||
			strings.EqualFold(chatJID, sess.RequesterChatJID) ||
			(reqPhoneKey != "" && reqPhoneKey == senderPhoneKey) {
			continue
		}

		// For group receivers, only relay if the message came from that target group.
		if strings.HasSuffix(sess.ReceiverJID, "@g.us") && !strings.EqualFold(chatJID, sess.ReceiverJID) {
			continue
		}

		updated, recErr := cfg_struct.RecordPeerRelayReply(sess.SessionID, senderJID, cleanText)
		if recErr == nil && updated != nil {
			sess = *updated
		}

		receiverName := sess.ReceiverName
		if receiverName == "" {
			receiverName = h.resolvePeerRelayDisplayName(senderJID, v.Info.PushName)
		}

		// Proactively inform ONLY the original requester (never Reply Admin Dashboard broadcast).
		delivered := h.notifyPeerRelayProactively(sess, receiverName, cleanText)
		if !delivered {
			h.sendFallbackPeerRelayNotification(sess, receiverName, cleanText)
		}
		notified++
	}
	return notified
}

func extractIncomingMediaTag(text string) (string, string) {
	idx := strings.Index(strings.ToLower(text), "[incoming_media:")
	if idx < 0 {
		return "", ""
	}
	sub := text[idx:]
	end := strings.Index(sub, "]")
	if end < 0 {
		return "", ""
	}
	body := sub[len("[incoming_media:"):end]
	var mediaKind, mediaPath string
	for _, part := range strings.Split(body, "|") {
		kv := strings.SplitN(part, "=", 2)
		if len(kv) != 2 {
			continue
		}
		k := strings.ToLower(strings.TrimSpace(kv[0]))
		v := strings.TrimSpace(kv[1])
		switch k {
		case "kind":
			mediaKind = v
		case "path":
			mediaPath = v
		}
	}
	return mediaPath, mediaKind
}

func (h *Agents) notifyPeerRelayProactively(sess cfg_struct.PeerRelaySession, receiverName, replyText string) bool {
	mediaPath, mediaKind := extractIncomingMediaTag(replyText)
	payload := proactiveRelayNotifyPayload{
		SessionID:          sess.SessionID,
		RequesterChatJID:   sess.RequesterChatJID,
		RequesterSenderJID: sess.RequesterSenderJID,
		ReceiverJID:        sess.ReceiverJID,
		ReceiverName:       receiverName,
		OriginalMessage:    sess.OriginalMessage,
		ReplyText:          replyText,
		ReplyCount:         sess.ReplyCount,
		Turns:              sess.Turns,
		MediaPath:          mediaPath,
		MediaKind:          mediaKind,
	}
	body, err := json.Marshal(payload)
	if err != nil {
		return false
	}
	req, err := http.NewRequest(http.MethodPost, buildBrainEndpoint("relay/proactive-notify"), bytes.NewReader(body))
	if err != nil {
		return false
	}
	req.Header.Set("Content-Type", "application/json")
	client := &http.Client{Timeout: 120 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		log.Printf("peer-relay: brain proactive-notify failed for session %s: %v", sess.SessionID, err)
		return false
	}
	defer resp.Body.Close()
	if resp.StatusCode >= 300 {
		log.Printf("peer-relay: brain proactive-notify returned HTTP %d for session %s", resp.StatusCode, sess.SessionID)
		return false
	}
	var res proactiveRelayNotifyResponse
	if err := json.NewDecoder(resp.Body).Decode(&res); err != nil {
		return false
	}
	return res.Success && res.Delivered
}

func (h *Agents) sendFallbackPeerRelayNotification(sess cfg_struct.PeerRelaySession, receiverName, replyText string) {
	if h == nil || h.waclient == nil {
		return
	}
	origSnippet := strings.TrimSpace(sess.OriginalMessage)
	if len([]rune(origSnippet)) > 180 {
		origSnippet = string([]rune(origSnippet)[:177]) + "..."
	}
	mentions := []string{}
	prefix := ""
	if strings.HasSuffix(sess.RequesterChatJID, "@g.us") && sess.RequesterSenderJID != "" {
		mentions = append(mentions, sess.RequesterSenderJID)
		userPart := strings.Split(sess.RequesterSenderJID, "@")[0]
		prefix = fmt.Sprintf("@%s\n", userPart)
	}
	msg := fmt.Sprintf(
		"%s📩 *Balasan Pesan (Peer-to-Peer Relay)*\n"+
			"Dari: *%s* (`%s`)\n"+
			"Pesan sebelumnya:\n> %s\n\n"+
			"Balasan:\n> %s\n\n"+
			"_ID Relay: `%s` • Balas/minta AI agent untuk meneruskan balasan, atau `/relay-close %s` jika selesai._",
		prefix,
		receiverName,
		sess.ReceiverJID,
		origSnippet,
		replyText,
		sess.SessionID,
		sess.SessionID,
	)
	_, err := h.waclient.SendMessageWithOptions(context.Background(), ports.SendMessageOptions{
		To:       sess.RequesterChatJID,
		Message:  msg,
		Mentions: mentions,
	})
	if err != nil {
		log.Printf("peer-relay: fallback notification failed to %s: %v", sess.RequesterChatJID, err)
	}
}

// --- Direct Commands for Peer-to-Peer Relays ---

// /relays — list active peer-to-peer relay sessions for the current requester
func (h *Agents) ListPeerRelaysCmd(args CommandArgs) {
	chatJID := args.Evt.Info.Chat.ToNonAD().String()
	senderJID := h.resolveSender(args.Evt).ToNonAD().String()
	sessions, err := cfg_struct.ListPeerRelaySessionsByRequester(chatJID, senderJID, false)
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Gagal mengambil daftar relay: %v", err))
		return
	}
	if len(sessions) == 0 {
		h.sendCommandText(args, "Tidak ada sesi Peer-to-Peer Relay aktif saat ini.")
		return
	}
	var sb strings.Builder
	sb.WriteString("*Active Peer-to-Peer Relays:*\n")
	for i, s := range sessions {
		name := s.ReceiverName
		if name == "" {
			name = s.ReceiverJID
		}
		sb.WriteString(fmt.Sprintf("%d. *%s* (`%s`)\n   ID: `%s` | Balasan: %d\n", i+1, name, s.ReceiverJID, s.SessionID, s.ReplyCount))
		if s.LastReplyText != "" {
			sb.WriteString(fmt.Sprintf("   Terakhir: _%s_\n", s.LastReplyText))
		}
	}
	sb.WriteString("\nGunakan `/relay-close <session_id | nomor | all>` untuk menutup relay.")
	h.sendCommandText(args, sb.String())
}

// /relay-close <session_id | receiver | all>
func (h *Agents) ClosePeerRelayCmd(args CommandArgs) {
	target := strings.TrimSpace(h.extractCommandArg(args, "/relay-close"))
	if target == "" {
		h.sendCommandText(args, "Usage: `/relay-close <session_id | nomor_tujuan | all>`")
		return
	}
	chatJID := args.Evt.Info.Chat.ToNonAD().String()
	senderJID := h.resolveSender(args.Evt).ToNonAD().String()
	count, err := cfg_struct.ClosePeerRelaySession(chatJID, senderJID, target)
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Gagal menutup relay: %v", err))
		return
	}
	if count == 0 {
		h.sendCommandText(args, fmt.Sprintf("Tidak ditemukan sesi relay aktif untuk `%s`.", target))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Berhasil menutup %d sesi Peer-to-Peer Relay (`%s`).", count, target))
}
