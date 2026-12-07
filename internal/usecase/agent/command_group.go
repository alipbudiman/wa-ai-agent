package rulebase

import (
	"context"
	"fmt"
	"strconv"
	"strings"
	"time"

	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

// ensureBotIsGroupAdmin checks whether the WhatsApp bot account itself is an admin
// in the target group. If not, it informs the caller and blocks group management CRUD.
func (h *Agents) ensureBotIsGroupAdmin(args CommandArgs, groupJID string) bool {
	if h == nil || h.waclient == nil {
		h.sendCommandText(args, "❌ WhatsApp client tidak tersedia.")
		return false
	}
	detail, err := h.waclient.GetGroupInfo(context.Background(), groupJID)
	if err != nil || detail == nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Gagal memverifikasi status admin bot di grup: %v", err))
		return false
	}
	if !detail.BotIsAdmin {
		h.sendCommandText(args, "⛔ AI Agent / bot *bukan admin* di grup ini, sehingga mekanisme CRUD management grup tidak dapat dijalankan.")
		return false
	}
	return true
}

// enforceGroupModeration enforces per-group anti-link and active user timeouts.
// Returns true if the incoming message was revoked/blocked by moderation.
func (h *Agents) enforceGroupModeration(v *events.Message, text string) bool {
	if v == nil || v.Info.Chat.Server != types.GroupServer || v.Info.IsFromMe || h.waclient == nil {
		return false
	}
	groupJID := v.Info.Chat.ToNonAD().String()
	policy := cfg_struct.GetGroupPolicy(groupJID)
	senderJID := h.resolveSender(v).ToNonAD().String()

	isTimedOut, _ := cfg_struct.IsUserTimedOutInGroup(groupJID, senderJID)
	isLinkViolation := policy.AntiLinkEnabled && strings.Contains(strings.ToLower(text), "chat.whatsapp.com/")
	if !isTimedOut && !isLinkViolation {
		return false
	}

	// Verify bot is still a group admin before attempting to revoke another member's message.
	detail, err := h.waclient.GetGroupInfo(context.Background(), groupJID)
	if err != nil || detail == nil || !detail.BotIsAdmin {
		return false
	}

	// Active timeout check: revoke message immediately
	if isTimedOut {
		_, _ = h.waclient.RevokeMessage(context.Background(), groupJID, v.Info.Sender.ToNonAD().String(), string(v.Info.ID))
		return true
	}

	// Anti-link check (chat.whatsapp.com): skip if sender is a group admin
	senderKey := strings.Split(senderJID, "@")[0]
	for _, p := range detail.Participants {
		if (p.IsAdmin || p.IsSuperAdmin) && (strings.EqualFold(p.JID, senderJID) || p.PhoneNumber == senderKey) {
			return false
		}
	}
	_, _ = h.waclient.RevokeMessage(context.Background(), groupJID, v.Info.Sender.ToNonAD().String(), string(v.Info.ID))
	return true
}

func (h *Agents) ListGroupsCmd(args CommandArgs) {
	groups, err := h.waclient.GetJoinedGroups(context.Background())
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to list groups: %v", err))
		return
	}
	if len(groups) == 0 {
		h.sendCommandText(args, "Bot has not joined any groups.")
		return
	}
	var sb strings.Builder
	sb.WriteString("*Joined Groups & Communities:*\n")
	for i, g := range groups {
		tag := "Group"
		if g.IsCommunity {
			tag = "Community"
		}
		adminMark := ""
		if g.BotIsAdmin {
			adminMark = " [Admin]"
		}
		sb.WriteString(fmt.Sprintf("%d. *%s* (%d members) • %s%s\n   `%s`\n", i+1, g.Name, g.ParticipantCount, tag, adminMark, g.JID))
	}
	sb.WriteString("\nUse `/leave-group <number_or_jid>` to leave a group.")
	h.sendCommandText(args, sb.String())
}

func (h *Agents) GroupInfoCmd(args CommandArgs) {
	target := h.extractCommandArg(args, "/group-info")
	if target == "" {
		if args.Evt.Info.Chat.Server != types.GroupServer {
			h.sendCommandText(args, "Usage: `/group-info [group_jid]` (or run inside a group).")
			return
		}
		target = args.Evt.Info.Chat.ToNonAD().String()
	}
	detail, err := h.waclient.GetGroupInfo(context.Background(), target)
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to get group info: %v", err))
		return
	}
	policy := cfg_struct.GetGroupPolicy(detail.JID)
	var sb strings.Builder
	sb.WriteString(fmt.Sprintf("*Group Info:* %s\n", detail.Name))
	sb.WriteString(fmt.Sprintf("- JID: `%s`\n", detail.JID))
	sb.WriteString(fmt.Sprintf("- Members: %d | Bot Admin: %v\n", detail.ParticipantCount, detail.BotIsAdmin))
	sb.WriteString(fmt.Sprintf("- Announce: %v | Locked: %v\n", detail.IsAnnounce, detail.IsLocked))
	sb.WriteString(fmt.Sprintf("- Event Memory: %v | Anti-Unsend: %v | Anti-Link: %v\n", policy.GroupEventMemoryEnabled, policy.AntiUnsendEnabled, policy.AntiLinkEnabled))
	sb.WriteString(fmt.Sprintf("- HITL (Member / Settings): %s / %s\n", policy.EffectiveMemberHITL(), policy.EffectiveSettingsHITL()))
	if detail.Topic != "" {
		sb.WriteString(fmt.Sprintf("\n*Topic:*\n%s", detail.Topic))
	}
	h.sendCommandText(args, sb.String())
}

func (h *Agents) LeaveGroupCmd(args CommandArgs) {
	arg := h.extractCommandArg(args, "/leave-group")
	target := arg
	if target == "" {
		if args.Evt.Info.Chat.Server != types.GroupServer {
			h.sendCommandText(args, "Usage: `/leave-group <index_from_/groups | group_jid>`")
			return
		}
		target = args.Evt.Info.Chat.ToNonAD().String()
	} else if idx, err := strconv.Atoi(arg); err == nil && idx >= 1 {
		groups, gErr := h.waclient.GetJoinedGroups(context.Background())
		if gErr != nil || idx > len(groups) {
			h.sendCommandText(args, fmt.Sprintf("❌ Invalid group index `%d`. Run `/groups` first.", idx))
			return
		}
		target = groups[idx-1].JID
	}
	if err := h.waclient.LeaveGroup(context.Background(), target); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to leave group `%s`: %v", target, err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Left group `%s`.", target))
}

func (h *Agents) groupParticipantCommand(args CommandArgs, prefix, action string) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "This command can only be used in a group chat.")
		return
	}
	groupJID := args.Evt.Info.Chat.ToNonAD().String()
	if !h.ensureBotIsGroupAdmin(args, groupJID) {
		return
	}
	targets := h.getMention(args.Evt)
	if len(targets) == 0 {
		raw := h.extractCommandArg(args, prefix)
		for _, tok := range strings.FieldsFunc(raw, func(r rune) bool { return r == ',' || r == ' ' }) {
			tok = strings.TrimPrefix(strings.TrimSpace(tok), "@")
			if tok != "" {
				targets = append(targets, tok)
			}
		}
	}
	if len(targets) == 0 {
		h.sendCommandText(args, fmt.Sprintf("Usage: `%s <@mention or phone_number>`", prefix))
		return
	}
	report, err := h.waclient.UpdateGroupParticipants(context.Background(), args.Evt.Info.Chat.ToNonAD().String(), targets, action)
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to %s: %v", action, err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Group `%s` %s result — succeeded: %d, already_in: %d, private_invite: %d, failed: %d",
		report.GroupJID, action, len(report.Succeeded), len(report.AlreadyIn), len(report.PrivateInvite), len(report.Failed)))
}

func (h *Agents) KickMemberCmd(args CommandArgs)    { h.groupParticipantCommand(args, "/kick", "remove") }
func (h *Agents) AddMemberCmd(args CommandArgs)     { h.groupParticipantCommand(args, "/add", "add") }
func (h *Agents) PromoteMemberCmd(args CommandArgs) { h.groupParticipantCommand(args, "/promote", "promote") }
func (h *Agents) DemoteMemberCmd(args CommandArgs)  { h.groupParticipantCommand(args, "/demote", "demote") }

func (h *Agents) GroupNameCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	groupJID := args.Evt.Info.Chat.ToNonAD().String()
	if !h.ensureBotIsGroupAdmin(args, groupJID) {
		return
	}
	name := h.extractCommandArg(args, "/group-name")
	if name == "" {
		h.sendCommandText(args, "Usage: `/group-name <new name>`")
		return
	}
	if err := h.waclient.SetGroupName(context.Background(), groupJID, name); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Group name updated to *%s*", name))
}

func (h *Agents) GroupTopicCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	groupJID := args.Evt.Info.Chat.ToNonAD().String()
	if !h.ensureBotIsGroupAdmin(args, groupJID) {
		return
	}
	topic := h.extractCommandArg(args, "/group-topic")
	if topic == "" {
		h.sendCommandText(args, "Usage: `/group-topic <new description>`")
		return
	}
	if err := h.waclient.SetGroupTopic(context.Background(), groupJID, topic); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed: %v", err))
		return
	}
	h.sendCommandText(args, "✅ Group description/topic updated.")
}

func (h *Agents) GroupAnnounceCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	groupJID := args.Evt.Info.Chat.ToNonAD().String()
	if !h.ensureBotIsGroupAdmin(args, groupJID) {
		return
	}
	val, ok := parseOnOffFlag(h.extractCommandArg(args, "/group-announce"))
	if !ok {
		h.sendCommandText(args, "Usage: `/group-announce <on|off>`")
		return
	}
	if err := h.waclient.SetGroupAnnounce(context.Background(), groupJID, val); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Group announce mode set to *%v*", val))
}

func (h *Agents) GroupLockCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	groupJID := args.Evt.Info.Chat.ToNonAD().String()
	if !h.ensureBotIsGroupAdmin(args, groupJID) {
		return
	}
	val, ok := parseOnOffFlag(h.extractCommandArg(args, "/group-lock"))
	if !ok {
		h.sendCommandText(args, "Usage: `/group-lock <on|off>`")
		return
	}
	if err := h.waclient.SetGroupLocked(context.Background(), groupJID, val); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Group lock info set to *%v*", val))
}

func (h *Agents) GroupLinkCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	groupJID := args.Evt.Info.Chat.ToNonAD().String()
	if !h.ensureBotIsGroupAdmin(args, groupJID) {
		return
	}
	reset := strings.EqualFold(h.extractCommandArg(args, "/group-link"), "reset")
	link, err := h.waclient.GetGroupInviteLink(context.Background(), groupJID, reset)
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to get invite link: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("🔗 Group Invite Link:\n%s", link))
}

func (h *Agents) JoinLinkCmd(args CommandArgs) {
	link := h.extractCommandArg(args, "/join-link")
	if link == "" {
		h.sendCommandText(args, "Usage: `/join-link <https://chat.whatsapp.com/...>`")
		return
	}
	jid, err := h.waclient.JoinGroupWithLink(context.Background(), link)
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to join group: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Joined group `%s`", jid))
}

func (h *Agents) AntiLinkCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	groupJID := args.Evt.Info.Chat.ToNonAD().String()
	if !h.ensureBotIsGroupAdmin(args, groupJID) {
		return
	}
	val, ok := parseOnOffFlag(h.extractCommandArg(args, "/antilink"))
	if !ok {
		h.sendCommandText(args, "Usage: `/antilink <on|off>`")
		return
	}
	policy := cfg_struct.GetGroupPolicy(groupJID)
	policy.AntiLinkEnabled = val
	if _, err := cfg_struct.UpsertGroupPolicy(policy); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Anti-link auto-revoke set to *%v*", val))
}

func (h *Agents) TimeoutMemberCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	groupJID := args.Evt.Info.Chat.ToNonAD().String()
	if !h.ensureBotIsGroupAdmin(args, groupJID) {
		return
	}
	raw := h.extractCommandArg(args, "/timeout")
	fields := strings.Fields(raw)
	mentions := h.getMention(args.Evt)
	if len(fields) == 0 {
		h.sendCommandText(args, "Usage: `/timeout <@mention or number> <duration>` (e.g. `/timeout @user 10m`)")
		return
	}
	target := ""
	durStr := "10m"
	if len(mentions) > 0 {
		target = mentions[0]
		if len(fields) >= 2 {
			durStr = fields[len(fields)-1]
		}
	} else {
		target = strings.TrimPrefix(fields[0], "@")
		if len(fields) >= 2 {
			durStr = fields[1]
		}
	}
	dur, err := cfg_struct.ParseNaturalDuration(durStr)
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ %v", err))
		return
	}
	policy := cfg_struct.GetGroupPolicy(args.Evt.Info.Chat.ToNonAD().String())
	policy.Timeouts = append(policy.Timeouts, cfg_struct.GroupTimeoutEntry{
		UserJID:   target,
		ExpiresAt: time.Now().Add(dur).Unix(),
	})
	if _, err := cfg_struct.UpsertGroupPolicy(policy); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Timed out `%s` for %s.", target, durStr))
}

func (h *Agents) UntimeoutMemberCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	groupJID := args.Evt.Info.Chat.ToNonAD().String()
	if !h.ensureBotIsGroupAdmin(args, groupJID) {
		return
	}
	mentions := h.getMention(args.Evt)
	target := h.extractCommandArg(args, "/untimeout")
	if len(mentions) > 0 {
		target = mentions[0]
	}
	if target == "" {
		h.sendCommandText(args, "Usage: `/untimeout <@mention | number | all>`")
		return
	}
	policy := cfg_struct.GetGroupPolicy(args.Evt.Info.Chat.ToNonAD().String())
	if strings.EqualFold(target, "all") {
		policy.Timeouts = []cfg_struct.GroupTimeoutEntry{}
	} else {
		key := strings.Split(strings.TrimPrefix(target, "@"), "@")[0]
		filtered := make([]cfg_struct.GroupTimeoutEntry, 0, len(policy.Timeouts))
		for _, item := range policy.Timeouts {
			itemKey := strings.Split(item.UserJID, "@")[0]
			if !strings.EqualFold(item.UserJID, target) && itemKey != key {
				filtered = append(filtered, item)
			}
		}
		policy.Timeouts = filtered
	}
	if _, err := cfg_struct.UpsertGroupPolicy(policy); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Removed timeout for `%s`.", target))
}

func (h *Agents) TagAllCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	detail, err := h.waclient.GetGroupInfo(context.Background(), args.Evt.Info.Chat.ToNonAD().String())
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to fetch group members: %v", err))
		return
	}
	note := h.extractCommandArg(args, "/tagall")
	mentions := make([]string, 0, len(detail.Participants))
	var sb strings.Builder
	if note != "" {
		sb.WriteString(note)
		sb.WriteString("\n\n")
	} else {
		sb.WriteString("📣 *Attention Everyone*\n")
	}
	for _, p := range detail.Participants {
		mentions = append(mentions, p.JID)
		userPart := strings.Split(p.JID, "@")[0]
		sb.WriteString(fmt.Sprintf("@%s ", userPart))
	}
	_, _ = h.waclient.SendMessageWithOptions(context.Background(), ports.SendMessageOptions{
		To:       args.Evt.Info.Chat.ToNonAD().String(),
		Message:  strings.TrimSpace(sb.String()),
		Mentions: mentions,
	})
}

func (h *Agents) BlockContactCmd(args CommandArgs) {
	target := h.resolveTargetFromCommandOrMention(args, "/block")
	if err := h.waclient.BlockContact(context.Background(), target); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to block `%s`: %v", target, err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Blocked `%s`.", target))
}

func (h *Agents) UnblockContactCmd(args CommandArgs) {
	target := h.resolveTargetFromCommandOrMention(args, "/unblock")
	if err := h.waclient.UnblockContact(context.Background(), target); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to unblock `%s`: %v", target, err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Unblocked `%s`.", target))
}

func (h *Agents) MuteChatCmd(args CommandArgs) {
	raw := strings.ToLower(h.extractCommandArg(args, "/mute"))
	chatJID := args.Evt.Info.Chat.ToNonAD().String()
	if raw == "off" || raw == "unmute" {
		if err := h.waclient.MuteChat(context.Background(), chatJID, false, 0); err != nil {
			h.sendCommandText(args, fmt.Sprintf("❌ Failed to unmute: %v", err))
			return
		}
		h.sendCommandText(args, "✅ Chat unmuted.")
		return
	}
	var dur time.Duration
	if raw != "" && raw != "forever" && raw != "on" {
		parsed, err := cfg_struct.ParseNaturalDuration(raw)
		if err != nil {
			h.sendCommandText(args, fmt.Sprintf("❌ %v", err))
			return
		}
		dur = parsed
	}
	if err := h.waclient.MuteChat(context.Background(), chatJID, true, dur); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to mute: %v", err))
		return
	}
	h.sendCommandText(args, "✅ Chat muted.")
}

func (h *Agents) GroupHITLCmd(args CommandArgs) {
	if args.Evt.Info.Chat.Server != types.GroupServer {
		h.sendCommandText(args, "Group chat only.")
		return
	}
	groupJID := args.Evt.Info.Chat.ToNonAD().String()
	if !h.ensureBotIsGroupAdmin(args, groupJID) {
		return
	}
	fields := strings.Fields(strings.ToLower(h.extractCommandArg(args, "/group-hitl")))
	if len(fields) != 2 || (fields[0] != "member" && fields[0] != "settings") || (fields[1] != "auto" && fields[1] != "manual") {
		h.sendCommandText(args, "Usage: `/group-hitl <member|settings> <auto|manual>`")
		return
	}
	policy := cfg_struct.GetGroupPolicy(groupJID)
	if fields[0] == "member" {
		policy.MemberManagementHITL = fields[1]
	} else {
		policy.GroupSettingsHITL = fields[1]
	}
	if _, err := cfg_struct.UpsertGroupPolicy(policy); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Group `%s` HITL mode set to *%s*", fields[0], fields[1]))
}
