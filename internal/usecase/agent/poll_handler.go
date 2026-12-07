package rulebase

import (
	"context"
	"fmt"
	"regexp"
	"strconv"
	"strings"
	"time"

	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	"github.com/alipbudiman/wa-ai-agent.git/pkg"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types/events"
	"go.mongodb.org/mongo-driver/v2/bson"
	"google.golang.org/protobuf/proto"
)

var (
	delayedApprovePattern = regexp.MustCompile(`(?i)\b(?:approve|setuju|acc)\s+(?:dalam|in|after)\s+(\d+)\s*(detik|s|sec|menit|m|min|jam|h|hr)\b`)
	instantApprovePattern = regexp.MustCompile(`(?i)^\s*(?:oke|ok|ya|yes|gas|sip)?\s*(?:approve|setuju|acc)\s*$`)
	vetoPattern           = regexp.MustCompile(`(?i)^\s*(?:tolak|veto|batal|cancel(?:\s+approve)?|jangan)\s*$`)
)

func parseApprovalIntent(text string) (intent string, delay time.Duration) {
	trimmed := strings.TrimSpace(text)
	if trimmed == "" {
		return "", 0
	}
	if m := delayedApprovePattern.FindStringSubmatch(trimmed); len(m) == 3 {
		n, err := strconv.Atoi(m[1])
		if err == nil && n > 0 {
			unit := strings.ToLower(m[2])
			switch {
			case strings.HasPrefix(unit, "detik"), unit == "s", unit == "sec":
				return "delayed_approve", time.Duration(n) * time.Second
			case strings.HasPrefix(unit, "menit"), unit == "m", unit == "min":
				return "delayed_approve", time.Duration(n) * time.Minute
			case strings.HasPrefix(unit, "jam"), unit == "h", unit == "hr":
				return "delayed_approve", time.Duration(n) * time.Hour
			}
		}
	}
	if instantApprovePattern.MatchString(trimmed) {
		return "approve", 0
	}
	if vetoPattern.MatchString(trimmed) {
		return "veto", 0
	}
	return "", 0
}

func computeLeadingOption(votes map[string][]string) (string, int) {
	counts := map[string]int{}
	for _, opts := range votes {
		for _, o := range opts {
			counts[o]++
		}
	}
	bestOpt := ""
	bestCount := 0
	for opt, c := range counts {
		if c > bestCount {
			bestOpt = opt
			bestCount = c
		}
	}
	return bestOpt, bestCount
}

// HandlePollUpdateMessage processes incoming WhatsApp Poll votes and updates poll_sessions.
func (h *Agents) HandlePollUpdateMessage(v *events.Message) bool {
	if v == nil || v.Message == nil || v.Message.GetPollUpdateMessage() == nil {
		return false
	}
	if h.waclient == nil {
		return true
	}

	pollUpdate := v.Message.GetPollUpdateMessage()
	creationKey := pollUpdate.GetPollCreationMessageKey()
	if creationKey == nil || creationKey.GetID() == "" {
		return true
	}

	session, err := cfg_struct.FindPollByMessageID(creationKey.GetID())
	if err != nil || session == nil || session.Status != "open" {
		return true
	}

	hashes, err := h.waclient.DecryptPollVote(context.Background(), v)
	if err != nil {
		return true
	}

	selected := make([]string, 0, len(hashes))
	for _, hx := range hashes {
		if label, ok := session.OptionHashes[hx]; ok {
			selected = append(selected, label)
		}
	}

	voter := h.resolveSender(v).ToNonAD().String()
	if session.Votes == nil {
		session.Votes = map[string][]string{}
	}
	session.Votes[voter] = selected

	update := bson.M{"votes": session.Votes}
	winner, topCount := computeLeadingOption(session.Votes)
	if session.Quorum > 0 && len(session.Votes) >= session.Quorum && winner != "" {
		update["status"] = "resolved"
		update["winning_option"] = winner
		_ = cfg_struct.UpdatePollSession(session.PollID, update)
		_ = h.waclient.SendText(context.Background(), session.ChatJID, &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("🗳️ *Poll Consensus Reached* (`%s`)\nQuestion: %s\nWinner: *%s* (%d vote(s))",
				session.PollID, session.Question, winner, topCount)),
		})
		return true
	}

	_ = cfg_struct.UpdatePollSession(session.PollID, update)
	return true
}

// handleNaturalPollApproval checks if an incoming chat text is a fast-track approve,
// delayed auto-approve ("approve dalam 5 menit"), or veto against an open poll in this chat.
func (h *Agents) handleNaturalPollApproval(v *events.Message, text string) bool {
	intent, delay := parseApprovalIntent(text)
	if intent == "" {
		return false
	}
	chatJID := v.Info.Chat.ToNonAD().String()
	session, err := cfg_struct.FindLatestOpenPollInChat(chatJID)
	if err != nil || session == nil {
		return false
	}

	actor := h.resolveSender(v).ToNonAD().String()
	switch intent {
	case "approve":
		winner, _ := computeLeadingOption(session.Votes)
		_ = cfg_struct.UpdatePollSession(session.PollID, bson.M{
			"status":         "approved",
			"approved_by":    actor,
			"winning_option": winner,
		})
		msg := fmt.Sprintf("✅ *Poll/Approval Fast-Tracked* (`%s`)\nApproved by: `%s`", session.PollID, actor)
		if winner != "" {
			msg += fmt.Sprintf("\nLeading option: *%s*", winner)
		}
		_ = h.waclient.SendText(context.Background(), chatJID, &waE2E.Message{Conversation: proto.String(msg)})
		return true

	case "delayed_approve":
		autoAt := time.Now().UTC().Add(delay)
		_ = cfg_struct.UpdatePollSession(session.PollID, bson.M{
			"auto_approve_at": autoAt,
			"approved_by":     actor,
		})
		_ = h.waclient.SendText(context.Background(), chatJID, &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("⏳ *Delayed Auto-Approve Scheduled* (`%s`)\nAkan otomatis di-approve dalam *%s* kecuali ada yang membalas `tolak` / `/veto`.", session.PollID, delay)),
		})
		go func(pollID, targetChat string, wait time.Duration) {
			time.Sleep(wait)
			latest, findErr := cfg_struct.FindPollByMessageID(session.MessageID)
			if findErr != nil || latest == nil || latest.Status != "open" {
				return
			}
			winner, _ := computeLeadingOption(latest.Votes)
			_ = cfg_struct.UpdatePollSession(pollID, bson.M{
				"status":         "approved",
				"winning_option": winner,
			})
			notice := fmt.Sprintf("✅ *Delayed Auto-Approve Executed* (`%s`) — tidak ada veto selama jendela tunggu.", pollID)
			if winner != "" {
				notice += fmt.Sprintf("\nOpsi terpilih: *%s*", winner)
			}
			_ = h.waclient.SendText(context.Background(), targetChat, &waE2E.Message{Conversation: proto.String(notice)})
		}(session.PollID, chatJID, delay)
		return true

	case "veto":
		_ = cfg_struct.UpdatePollSession(session.PollID, bson.M{
			"status":   "rejected",
			"vetoed_by": actor,
		})
		_ = h.waclient.SendText(context.Background(), chatJID, &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("🛑 *Poll/Approval Vetoed* (`%s`) oleh `%s`.", session.PollID, actor)),
		})
		return true
	}
	return false
}

// --- Direct Commands: /poll, /grill-us, /approve, /veto ---

func (h *Agents) createPollCommand(args CommandArgs, prefix, kind string) {
	raw := h.extractCommandArg(args, prefix)
	parts := strings.Split(raw, "|")
	if len(parts) < 2 {
		h.sendCommandText(args, fmt.Sprintf("Usage: `%s <question> | <opt1,opt2,...> [| max_select]`", prefix))
		return
	}
	question := strings.TrimSpace(parts[0])
	optRaw := strings.Split(parts[1], ",")
	options := make([]string, 0, len(optRaw))
	for _, o := range optRaw {
		if t := strings.TrimSpace(o); t != "" {
			options = append(options, t)
		}
	}
	maxSelect := 1
	if len(parts) >= 3 {
		if n, err := strconv.Atoi(strings.TrimSpace(parts[2])); err == nil && n > 0 {
			maxSelect = n
		}
	}
	chatJID := args.Evt.Info.Chat.ToNonAD().String()
	msgID, err := h.waclient.SendPoll(context.Background(), chatJID, question, options, maxSelect)
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to create poll: %v", err))
		return
	}
	pollID := pkg.GenerateUID()
	timeoutMin := cfg_struct.GetBotBehaviorConfig().PollDefaultTimeoutMinutes
	if timeoutMin <= 0 {
		timeoutMin = 5
	}
	deadline := time.Now().UTC().Add(time.Duration(timeoutMin) * time.Minute)
	_ = cfg_struct.CreatePollSession(cfg_struct.PollSessionDB{
		PollID:       pollID,
		MessageID:    msgID,
		ChatJID:      chatJID,
		CreatorJID:   h.resolveSender(args.Evt).ToNonAD().String(),
		Kind:         kind,
		Question:     question,
		Options:      options,
		OptionHashes: cfg_struct.BuildOptionHashMap(options),
		Status:       "open",
		DeadlineAt:   &deadline,
	})
	if kind == "grill_us" {
		h.sendCommandText(args, fmt.Sprintf("🗳️ *Grill-Us Session Created* (`%s`)\nVote pada poll di atas, atau admin bisa ketik `oke approve`, `approve dalam 5 menit`, atau `tolak`.", pollID))
	}
}

func (h *Agents) PollCmd(args CommandArgs)    { h.createPollCommand(args, "/poll", "standard") }
func (h *Agents) GrillUsCmd(args CommandArgs) { h.createPollCommand(args, "/grill-us", "grill_us") }

func (h *Agents) ApprovePollCmd(args CommandArgs) {
	arg := h.extractCommandArg(args, "/approve")
	text := "oke approve"
	if strings.Contains(strings.ToLower(arg), "dalam") || strings.Contains(strings.ToLower(arg), "in") {
		text = "approve " + arg
	}
	if !h.handleNaturalPollApproval(args.Evt, text) {
		h.sendCommandText(args, "No open poll or approval session found in this chat.")
	}
}

func (h *Agents) VetoPollCmd(args CommandArgs) {
	if !h.handleNaturalPollApproval(args.Evt, "veto") {
		h.sendCommandText(args, "No open poll or approval session found in this chat.")
	}
}
