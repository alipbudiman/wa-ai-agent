package rulebase

import (
	"context"
	"fmt"
	"log"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

func jidListToStrings(list []types.JID) []string {
	out := make([]string, 0, len(list))
	for _, j := range list {
		out = append(out, j.ToNonAD().String())
	}
	return out
}

func formatGreetingTemplate(tmpl, groupName, userJID string) string {
	userTag := "@" + strings.Split(userJID, "@")[0]
	r := strings.NewReplacer(
		"{{user}}", userTag,
		"{{group}}", groupName,
	)
	return r.Replace(tmpl)
}

func (h *Agents) HandleGroupInfoEvent(v *events.GroupInfo) {
	if v == nil || h == nil {
		return
	}
	groupJID := v.JID.ToNonAD().String()
	policy := cfg_struct.GetGroupPolicy(groupJID)

	groupName := groupJID
	if h.waclient != nil {
		if info, err := h.waclient.GetGroupInfo(context.Background(), groupJID); err == nil && info != nil && info.Name != "" {
			groupName = info.Name
		}
	}

	actor := ""
	if v.SenderPN != nil && !v.SenderPN.IsEmpty() {
		actor = v.SenderPN.ToNonAD().String()
	} else if v.Sender != nil && !v.Sender.IsEmpty() {
		actor = v.Sender.ToNonAD().String()
	}

	// Welcome & Leave Messages
	if policy.WelcomeMsgEnabled && len(v.Join) > 0 && h.waclient != nil {
		for _, joined := range v.Join {
			u := joined.ToNonAD().String()
			msg := formatGreetingTemplate(policy.WelcomeTemplate, groupName, u)
			_, _ = h.waclient.SendMessageWithOptions(context.Background(), ports.SendMessageOptions{
				To:       groupJID,
				Message:  msg,
				Mentions: []string{u},
			})
		}
	}
	if policy.LeaveMsgEnabled && len(v.Leave) > 0 && h.waclient != nil {
		for _, left := range v.Leave {
			u := left.ToNonAD().String()
			msg := formatGreetingTemplate(policy.LeaveTemplate, groupName, u)
			_, _ = h.waclient.SendMessageWithOptions(context.Background(), ports.SendMessageOptions{
				To:       groupJID,
				Message:  msg,
				Mentions: []string{u},
			})
		}
	}

	// Opt-in Group Event Memory persistence
	if !policy.GroupEventMemoryEnabled {
		return
	}

	record := func(eventType string, targets []string, newVal, summary string) {
		if err := cfg_struct.InsertGroupEvent(cfg_struct.GroupEventRecord{
			GroupJID:    groupJID,
			GroupName:   groupName,
			EventType:   eventType,
			ActorJID:    actor,
			TargetJIDs:  targets,
			NewValue:    newVal,
			SummaryText: summary,
			CreatedAt:   time.Now().UTC(),
		}); err != nil {
			log.Printf("failed to insert group event (%s) for %s: %v", eventType, groupJID, err)
		}
	}

	if len(v.Join) > 0 {
		targets := jidListToStrings(v.Join)
		record("join", targets, "", fmt.Sprintf("%s joined group %s (by %s)", strings.Join(targets, ", "), groupName, actor))
	}
	if len(v.Leave) > 0 {
		targets := jidListToStrings(v.Leave)
		record("leave", targets, "", fmt.Sprintf("%s left or was removed from group %s (by %s)", strings.Join(targets, ", "), groupName, actor))
	}
	if len(v.Promote) > 0 {
		targets := jidListToStrings(v.Promote)
		record("promote", targets, "", fmt.Sprintf("%s promoted to admin in %s (by %s)", strings.Join(targets, ", "), groupName, actor))
	}
	if len(v.Demote) > 0 {
		targets := jidListToStrings(v.Demote)
		record("demote", targets, "", fmt.Sprintf("%s demoted from admin in %s (by %s)", strings.Join(targets, ", "), groupName, actor))
	}
	if v.Name != nil {
		record("name_change", nil, v.Name.Name, fmt.Sprintf("Group %s name changed to %q by %s", groupJID, v.Name.Name, actor))
	}
	if v.Topic != nil {
		record("topic_change", nil, v.Topic.Topic, fmt.Sprintf("Group %s topic changed to %q by %s", groupName, v.Topic.Topic, actor))
	}
	if v.Announce != nil {
		record("announce_change", nil, fmt.Sprintf("%v", v.Announce.IsAnnounce), fmt.Sprintf("Group %s announce mode set to %v by %s", groupName, v.Announce.IsAnnounce, actor))
	}
	if v.Locked != nil {
		record("locked_change", nil, fmt.Sprintf("%v", v.Locked.IsLocked), fmt.Sprintf("Group %s lock mode set to %v by %s", groupName, v.Locked.IsLocked, actor))
	}
}

func (h *Agents) HandleJoinedGroupEvent(v *events.JoinedGroup) {
	if v == nil || h == nil {
		return
	}
	groupJID := v.JID.ToNonAD().String()
	policy := cfg_struct.GetGroupPolicy(groupJID)
	if !policy.GroupEventMemoryEnabled {
		return
	}
	_ = cfg_struct.InsertGroupEvent(cfg_struct.GroupEventRecord{
		GroupJID:    groupJID,
		GroupName:   v.GroupName.Name,
		EventType:   "bot_joined",
		SummaryText: fmt.Sprintf("Bot joined group %s (%s), reason=%s", v.GroupName.Name, groupJID, v.Reason),
		CreatedAt:   time.Now().UTC(),
	})
}

func cleanupExpiredRevokedMedia() {
	ttlDays := cfg_struct.GetBotBehaviorConfig().AntiUnsendMediaTTLDays
	if ttlDays <= 0 {
		ttlDays = 7
	}
	cutoff := time.Now().Add(-time.Duration(ttlDays) * 24 * time.Hour)
	root := filepath.Join("playground", "incoming", "revoked")
	entries, err := os.ReadDir(root)
	if err != nil {
		return
	}
	for _, entry := range entries {
		if entry.IsDir() {
			continue
		}
		if info, err := entry.Info(); err == nil && info.ModTime().Before(cutoff) {
			_ = os.Remove(filepath.Join(root, entry.Name()))
		}
	}
}

// TrackAntiUnsendMessage snapshots messages in opt-in groups and marks them revoked when REVOKE arrives.
// Returns true if the message was a REVOKE protocol event (so caller can stop further text routing).
func (h *Agents) TrackAntiUnsendMessage(v *events.Message, text string) bool {
	if v == nil || v.Message == nil || v.Info.Chat.Server != types.GroupServer {
		return false
	}
	groupJID := v.Info.Chat.ToNonAD().String()
	policy := cfg_struct.GetGroupPolicy(groupJID)

	// Check if this event is a REVOKE protocol message
	if pm := v.Message.GetProtocolMessage(); pm != nil && pm.GetType() == waE2E.ProtocolMessage_REVOKE {
		if !policy.AntiUnsendEnabled {
			return true
		}
		revokedID := ""
		if pm.GetKey() != nil {
			revokedID = pm.GetKey().GetID()
		}
		if revokedID != "" {
			revoker := h.resolveSender(v).ToNonAD().String()
			rec, err := cfg_struct.MarkAntiUnsendRevoked(groupJID, revokedID, revoker)
			if err == nil && rec != nil {
				summary := fmt.Sprintf("Message %s (%s) by %s was deleted in %s: %s",
					revokedID, rec.MsgType, rec.SenderJID, groupJID, rec.TextOrCaption)
				_ = cfg_struct.InsertGroupEvent(cfg_struct.GroupEventRecord{
					GroupJID:    groupJID,
					EventType:   "message_revoked",
					ActorJID:    revoker,
					TargetJIDs:  []string{rec.SenderJID},
					OldValue:    rec.TextOrCaption,
					NewValue:    rec.MediaPath,
					SummaryText: summary,
					CreatedAt:   time.Now().UTC(),
				})
			}
		}
		go cleanupExpiredRevokedMedia()
		return true
	}

	if !policy.AntiUnsendEnabled || v.Info.IsFromMe {
		return false
	}

	senderJID := h.resolveSender(v).ToNonAD().String()
	msgID := string(v.Info.ID)
	rec := cfg_struct.AntiUnsendRecord{
		GroupJID:      groupJID,
		MessageID:     msgID,
		SenderJID:     senderJID,
		MsgType:       "text",
		TextOrCaption: strings.TrimSpace(text),
	}

	// Snapshot media if present
	if h.waclient != nil {
		if img := v.Message.GetImageMessage(); img != nil {
			rec.MsgType = "image"
			rec.TextOrCaption = strings.TrimSpace(img.GetCaption())
			rec.MimeType = img.GetMimetype()
			if data, err := h.waclient.DownloadMedia(context.Background(), img); err == nil {
				rec.MediaPath = saveRevokedMediaBytes(msgID, extensionForMedia(img.GetMimetype(), "", ".jpg"), data)
			}
		} else if vid := v.Message.GetVideoMessage(); vid != nil {
			rec.MsgType = "video"
			rec.TextOrCaption = strings.TrimSpace(vid.GetCaption())
			rec.MimeType = vid.GetMimetype()
			if data, err := h.waclient.DownloadMedia(context.Background(), vid); err == nil {
				rec.MediaPath = saveRevokedMediaBytes(msgID, extensionForMedia(vid.GetMimetype(), "", ".mp4"), data)
			}
		} else if aud := v.Message.GetAudioMessage(); aud != nil {
			rec.MsgType = "audio"
			rec.MimeType = aud.GetMimetype()
			if data, err := h.waclient.DownloadMedia(context.Background(), aud); err == nil {
				rec.MediaPath = saveRevokedMediaBytes(msgID, extensionForMedia(aud.GetMimetype(), "", ".ogg"), data)
			}
		} else if doc := v.Message.GetDocumentMessage(); doc != nil {
			rec.MsgType = "document"
			rec.TextOrCaption = strings.TrimSpace(doc.GetCaption())
			rec.MimeType = doc.GetMimetype()
			if data, err := h.waclient.DownloadMedia(context.Background(), doc); err == nil {
				rec.MediaPath = saveRevokedMediaBytes(msgID, extensionForMedia(doc.GetMimetype(), doc.GetFileName(), ".bin"), data)
			}
		}
	}

	if rec.TextOrCaption != "" || rec.MediaPath != "" {
		_ = cfg_struct.RecordAntiUnsendSnapshot(rec)
	}
	return false
}

func saveRevokedMediaBytes(msgID, ext string, data []byte) string {
	dir := filepath.Join("playground", "incoming", "revoked")
	_ = os.MkdirAll(dir, 0o755)
	target := filepath.Join(dir, fmt.Sprintf("%s%s", msgID, ext))
	if err := os.WriteFile(target, data, 0o600); err != nil {
		return ""
	}
	return filepath.ToSlash(target)
}

// --- Direct Commands for Group Event Memory & Anti-Unsend ---

func (h *Agents) GroupMemoryConfigCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	arg := h.extractCommandArg(args, "/group-memory")
	groupJID := args.Evt.Info.Chat.ToNonAD().String()
	policy := cfg_struct.GetGroupPolicy(groupJID)
	if arg == "" {
		h.sendCommandText(args, fmt.Sprintf("Group Event Memory is currently *%v*.\nUsage: `/group-memory <on|off>`", policy.GroupEventMemoryEnabled))
		return
	}
	if !h.ensureBotIsGroupAdmin(args, groupJID) {
		return
	}
	val, ok := parseOnOffFlag(arg)
	if !ok {
		h.sendCommandText(args, "Usage: `/group-memory <on|off>`")
		return
	}
	policy.GroupEventMemoryEnabled = val
	if _, err := cfg_struct.UpsertGroupPolicy(policy); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Group Event Memory set to *%v*", val))
}

func (h *Agents) GroupEventsListCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	limit := 10
	if raw := h.extractCommandArg(args, "/group-events"); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil && n > 0 && n <= 30 {
			limit = n
		}
	}
	eventsList, err := cfg_struct.ListRecentGroupEvents(args.Evt.Info.Chat.ToNonAD().String(), limit)
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to fetch group events: %v", err))
		return
	}
	if len(eventsList) == 0 {
		h.sendCommandText(args, "No recorded group events yet. Enable with `/group-memory on`.")
		return
	}
	var sb strings.Builder
	sb.WriteString(fmt.Sprintf("*Recent Group Events (%d):*\n", len(eventsList)))
	for i, ev := range eventsList {
		ts := ev.CreatedAt.In(time.FixedZone("WIB", 7*3600)).Format("2006-01-02 15:04")
		sb.WriteString(fmt.Sprintf("%d. [%s] `%s` — %s\n", i+1, ts, ev.EventType, ev.SummaryText))
	}
	h.sendCommandText(args, sb.String())
}

func (h *Agents) AntiUnsendConfigCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	arg := h.extractCommandArg(args, "/anti-unsend")
	groupJID := args.Evt.Info.Chat.ToNonAD().String()
	policy := cfg_struct.GetGroupPolicy(groupJID)
	if arg == "" {
		h.sendCommandText(args, fmt.Sprintf("Anti-Unsend Memory is currently *%v*.\nUsage: `/anti-unsend <on|off>`", policy.AntiUnsendEnabled))
		return
	}
	if !h.ensureBotIsGroupAdmin(args, groupJID) {
		return
	}
	val, ok := parseOnOffFlag(arg)
	if !ok {
		h.sendCommandText(args, "Usage: `/anti-unsend <on|off>`")
		return
	}
	policy.AntiUnsendEnabled = val
	if _, err := cfg_struct.UpsertGroupPolicy(policy); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Anti-Unsend Memory set to *%v*", val))
}

func (h *Agents) RevokedLogCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	limit := 10
	if raw := h.extractCommandArg(args, "/revoked-log"); raw != "" {
		if n, err := strconv.Atoi(raw); err == nil && n > 0 && n <= 30 {
			limit = n
		}
	}
	records, err := cfg_struct.ListRevokedMessages(args.Evt.Info.Chat.ToNonAD().String(), limit)
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to fetch revoked messages: %v", err))
		return
	}
	if len(records) == 0 {
		h.sendCommandText(args, "No deleted/revoked messages recorded for this group yet. Enable with `/anti-unsend on`.")
		return
	}
	var sb strings.Builder
	sb.WriteString(fmt.Sprintf("*Deleted Messages Log (%d):*\n", len(records)))
	for i, r := range records {
		ts := r.CreatedAt.In(time.FixedZone("WIB", 7*3600)).Format("2006-01-02 15:04")
		body := r.TextOrCaption
		if body == "" {
			body = fmt.Sprintf("[%s attachment: %s]", r.MsgType, r.MediaPath)
		}
		sb.WriteString(fmt.Sprintf("%d. [%s] `%s` (%s): %s\n", i+1, ts, r.SenderJID, r.MsgType, body))
	}
	h.sendCommandText(args, sb.String())
}
