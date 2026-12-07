package whatsapp

import (
	"context"
	"errors"
	"fmt"
	"os"
	"strings"
	"time"

	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/appstate"
	"go.mau.fi/whatsmeow/proto/waSyncAction"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

func extractInviteCode(linkOrCode string) string {
	s := strings.TrimSpace(linkOrCode)
	s = strings.TrimPrefix(s, "https://chat.whatsapp.com/")
	s = strings.TrimPrefix(s, "http://chat.whatsapp.com/")
	s = strings.TrimPrefix(s, "chat.whatsapp.com/")
	if idx := strings.Index(s, "?"); idx >= 0 {
		s = s[:idx]
	}
	return strings.Trim(s, "/")
}

var ErrBotNotGroupAdmin = errors.New("bot/AI agent is not an admin in this group; group management CRUD is forbidden")

func (s *BotClient) botAddressMatches(ctx context.Context, participant types.JID) bool {
	if participant.IsEmpty() {
		return false
	}
	selfJID, err := s.GetSelfJID(ctx)
	if err != nil || selfJID.IsEmpty() {
		return false
	}
	target := participant.ToNonAD().String()
	if selfJID.ToNonAD().String() == target {
		return true
	}
	if s.client != nil && s.client.Store != nil && !s.client.Store.LID.IsEmpty() {
		if s.client.Store.LID.ToNonAD().String() == target {
			return true
		}
	}
	if alt, err := s.GetAltJID(ctx, selfJID.ToNonAD()); err == nil && !alt.IsEmpty() {
		if alt.ToNonAD().String() == target {
			return true
		}
	}
	return false
}

func (s *BotClient) summarizeGroup(ctx context.Context, g *types.GroupInfo) ports.GroupSummary {
	botAdmin := false
	for _, p := range g.Participants {
		if (p.IsAdmin || p.IsSuperAdmin) && (s.botAddressMatches(ctx, p.JID) || s.botAddressMatches(ctx, p.PhoneNumber) || s.botAddressMatches(ctx, p.LID)) {
			botAdmin = true
			break
		}
	}
	return ports.GroupSummary{
		JID:              g.JID.ToNonAD().String(),
		Name:             g.GroupName.Name,
		Topic:            g.GroupTopic.Topic,
		ParticipantCount: len(g.Participants),
		IsCommunity:      g.GroupParent.IsParent,
		IsAnnounce:       g.GroupAnnounce.IsAnnounce,
		IsLocked:         g.GroupLocked.IsLocked,
		BotIsAdmin:       botAdmin,
	}
}

func (s *BotClient) ensureBotGroupAdmin(ctx context.Context, jid types.JID) (*types.GroupInfo, error) {
	g, err := s.client.GetGroupInfo(ctx, jid)
	if err != nil {
		return nil, fmt.Errorf("verify bot group admin status: %w", err)
	}
	if g == nil {
		return nil, fmt.Errorf("group not found")
	}
	if !s.summarizeGroup(ctx, g).BotIsAdmin {
		return nil, ErrBotNotGroupAdmin
	}
	return g, nil
}

func (s *BotClient) GetJoinedGroups(ctx context.Context) ([]ports.GroupSummary, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return nil, err
	}
	groups, err := s.client.GetJoinedGroups(ctx)
	if err != nil {
		return nil, fmt.Errorf("get joined groups: %w", err)
	}
	out := make([]ports.GroupSummary, 0, len(groups))
	for _, g := range groups {
		if g == nil {
			continue
		}
		out = append(out, s.summarizeGroup(ctx, g))
	}
	return out, nil
}

func (s *BotClient) GetGroupInfo(ctx context.Context, groupJID string) (*ports.GroupDetail, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return nil, err
	}
	jid, err := s.ParseJID(groupJID)
	if err != nil {
		return nil, fmt.Errorf("invalid group jid: %w", err)
	}
	g, err := s.client.GetGroupInfo(ctx, jid)
	if err != nil {
		return nil, fmt.Errorf("get group info: %w", err)
	}
	if g == nil {
		return nil, fmt.Errorf("group not found")
	}

	participants := make([]ports.GroupParticipantInfo, 0, len(g.Participants))
	for _, p := range g.Participants {
		displayName := ""
		if contact, cErr := s.GetContact(ctx, p.JID.ToNonAD().String()); cErr == nil && contact.Found {
			if contact.FullName != "" {
				displayName = contact.FullName
			} else if contact.PushName != "" {
				displayName = contact.PushName
			} else if contact.BusinessName != "" {
				displayName = contact.BusinessName
			}
		}
		phone := ""
		if !p.PhoneNumber.IsEmpty() {
			phone = p.PhoneNumber.User
		} else if p.JID.Server == types.DefaultUserServer {
			phone = p.JID.User
		}
		participants = append(participants, ports.GroupParticipantInfo{
			JID:          p.JID.ToNonAD().String(),
			PhoneNumber:  phone,
			DisplayName:  displayName,
			IsAdmin:      p.IsAdmin,
			IsSuperAdmin: p.IsSuperAdmin,
		})
	}

	return &ports.GroupDetail{
		GroupSummary: s.summarizeGroup(ctx, g),
		OwnerJID:     g.OwnerJID.ToNonAD().String(),
		Participants: participants,
	}, nil
}

func (s *BotClient) UpdateGroupParticipants(ctx context.Context, groupJID string, targets []string, action string) (*ports.ParticipantUpdateReport, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return nil, err
	}
	jid, err := s.ParseJID(groupJID)
	if err != nil {
		return nil, fmt.Errorf("invalid group jid: %w", err)
	}
	if _, err := s.ensureBotGroupAdmin(ctx, jid); err != nil {
		return nil, err
	}

	act := whatsmeow.ParticipantChange(strings.ToLower(strings.TrimSpace(action)))
	switch act {
	case whatsmeow.ParticipantChangeAdd, whatsmeow.ParticipantChangeRemove, whatsmeow.ParticipantChangePromote, whatsmeow.ParticipantChangeDemote:
	default:
		return nil, fmt.Errorf("invalid action %q (valid: add, remove, promote, demote)", action)
	}

	jids := make([]types.JID, 0, len(targets))
	for _, t := range targets {
		parsed, pErr := s.ParseJID(t)
		if pErr == nil {
			jids = append(jids, parsed.ToNonAD())
		}
	}
	if len(jids) == 0 {
		return nil, fmt.Errorf("no valid participant JIDs provided")
	}

	changes, err := s.client.UpdateGroupParticipants(ctx, jid, jids, act)
	if err != nil {
		return nil, fmt.Errorf("update group participants: %w", err)
	}

	report := &ports.ParticipantUpdateReport{
		GroupJID: jid.ToNonAD().String(),
		Action:   string(act),
	}
	for _, item := range changes {
		u := item.JID.ToNonAD().String()
		switch item.Error {
		case 0:
			report.Succeeded = append(report.Succeeded, u)
		case 409:
			report.AlreadyIn = append(report.AlreadyIn, u)
		case 403:
			report.PrivateInvite = append(report.PrivateInvite, u)
		default:
			report.Failed = append(report.Failed, fmt.Sprintf("%s (err=%d)", u, item.Error))
		}
	}
	return report, nil
}

func (s *BotClient) SetGroupName(ctx context.Context, groupJID, name string) error {
	if err := s.guardClientReady(ctx); err != nil {
		return err
	}
	jid, err := s.ParseJID(groupJID)
	if err != nil {
		return err
	}
	if _, err := s.ensureBotGroupAdmin(ctx, jid); err != nil {
		return err
	}
	return s.client.SetGroupName(ctx, jid, strings.TrimSpace(name))
}

func (s *BotClient) SetGroupTopic(ctx context.Context, groupJID, topic string) error {
	if err := s.guardClientReady(ctx); err != nil {
		return err
	}
	jid, err := s.ParseJID(groupJID)
	if err != nil {
		return err
	}
	info, err := s.ensureBotGroupAdmin(ctx, jid)
	if err != nil {
		return err
	}
	prevID := ""
	if info != nil {
		prevID = info.TopicID
	}
	return s.client.SetGroupTopic(ctx, jid, prevID, "", strings.TrimSpace(topic))
}

func (s *BotClient) SetGroupPhoto(ctx context.Context, groupJID, filePath string) (string, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return "", err
	}
	jid, err := s.ParseJID(groupJID)
	if err != nil {
		return "", err
	}
	if _, err := s.ensureBotGroupAdmin(ctx, jid); err != nil {
		return "", err
	}
	if strings.TrimSpace(filePath) == "" {
		return s.client.SetGroupPhoto(ctx, jid, nil)
	}
	avatar, err := os.ReadFile(filePath)
	if err != nil {
		return "", fmt.Errorf("read group photo: %w", err)
	}
	return s.client.SetGroupPhoto(ctx, jid, avatar)
}

func (s *BotClient) SetGroupAnnounce(ctx context.Context, groupJID string, announce bool) error {
	if err := s.guardClientReady(ctx); err != nil {
		return err
	}
	jid, err := s.ParseJID(groupJID)
	if err != nil {
		return err
	}
	if _, err := s.ensureBotGroupAdmin(ctx, jid); err != nil {
		return err
	}
	return s.client.SetGroupAnnounce(ctx, jid, announce)
}

func (s *BotClient) SetGroupLocked(ctx context.Context, groupJID string, locked bool) error {
	if err := s.guardClientReady(ctx); err != nil {
		return err
	}
	jid, err := s.ParseJID(groupJID)
	if err != nil {
		return err
	}
	if _, err := s.ensureBotGroupAdmin(ctx, jid); err != nil {
		return err
	}
	return s.client.SetGroupLocked(ctx, jid, locked)
}

func (s *BotClient) GetGroupInviteLink(ctx context.Context, groupJID string, reset bool) (string, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return "", err
	}
	jid, err := s.ParseJID(groupJID)
	if err != nil {
		return "", err
	}
	if _, err := s.ensureBotGroupAdmin(ctx, jid); err != nil {
		return "", err
	}
	return s.client.GetGroupInviteLink(ctx, jid, reset)
}

func (s *BotClient) GetGroupInfoFromLink(ctx context.Context, linkOrCode string) (*ports.GroupSummary, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return nil, err
	}
	code := extractInviteCode(linkOrCode)
	if code == "" {
		return nil, fmt.Errorf("invite code or link is required")
	}
	g, err := s.client.GetGroupInfoFromLink(ctx, code)
	if err != nil {
		return nil, fmt.Errorf("get group info from link: %w", err)
	}
	summary := s.summarizeGroup(ctx, g)
	return &summary, nil
}

func (s *BotClient) JoinGroupWithLink(ctx context.Context, linkOrCode string) (string, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return "", err
	}
	code := extractInviteCode(linkOrCode)
	if code == "" {
		return "", fmt.Errorf("invite code or link is required")
	}
	jid, err := s.client.JoinGroupWithLink(ctx, code)
	if err != nil {
		return "", fmt.Errorf("join group with link: %w", err)
	}
	return jid.ToNonAD().String(), nil
}

func (s *BotClient) LeaveGroup(ctx context.Context, groupJID string) error {
	if err := s.guardClientReady(ctx); err != nil {
		return err
	}
	jid, err := s.ParseJID(groupJID)
	if err != nil {
		return err
	}
	if info, infoErr := s.client.GetGroupInfo(ctx, jid); infoErr == nil && info != nil && info.GroupParent.IsParent {
		if subGroups, sgErr := s.client.GetSubGroups(ctx, jid); sgErr == nil {
			for _, sg := range subGroups {
				if sg.IsDefaultSubGroup {
					return s.client.LeaveGroup(ctx, sg.JID)
				}
			}
		}
	}
	return s.client.LeaveGroup(ctx, jid)
}

func (s *BotClient) BlockContact(ctx context.Context, target string) error {
	if err := s.guardClientReady(ctx); err != nil {
		return err
	}
	jid, err := s.ParseJID(target)
	if err != nil {
		return err
	}
	_, err = s.client.UpdateBlocklist(ctx, jid.ToNonAD(), events.BlocklistChangeActionBlock, "")
	return err
}

func (s *BotClient) UnblockContact(ctx context.Context, target string) error {
	if err := s.guardClientReady(ctx); err != nil {
		return err
	}
	jid, err := s.ParseJID(target)
	if err != nil {
		return err
	}
	_, err = s.client.UpdateBlocklist(ctx, jid.ToNonAD(), events.BlocklistChangeActionUnblock, "")
	return err
}

func (s *BotClient) GetBlocklist(ctx context.Context) ([]string, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return nil, err
	}
	bl, err := s.client.GetBlocklist(ctx, "")
	if err != nil {
		return nil, err
	}
	if bl == nil {
		return []string{}, nil
	}
	out := make([]string, 0, len(bl.Items))
	for _, item := range bl.Items {
		if !item.PN.IsEmpty() {
			out = append(out, item.PN.ToNonAD().String())
		} else if !item.LID.IsEmpty() {
			out = append(out, item.LID.ToNonAD().String())
		}
	}
	return out, nil
}

func (s *BotClient) MuteChat(ctx context.Context, chatJID string, mute bool, duration time.Duration) error {
	if err := s.guardClientReady(ctx); err != nil {
		return err
	}
	jid, err := s.ParseJID(chatJID)
	if err != nil {
		return err
	}
	return s.client.SendAppState(ctx, appstate.BuildMute(jid.ToNonAD(), mute, duration))
}

func (s *BotClient) DeleteChat(ctx context.Context, chatJID string) error {
	if err := s.guardClientReady(ctx); err != nil {
		return err
	}
	jid, err := s.ParseJID(chatJID)
	if err != nil {
		return err
	}
	patch := appstate.PatchInfo{
		Type: appstate.WAPatchRegularHigh,
		Mutations: []appstate.MutationInfo{
			{
				Index:   []string{appstate.IndexDeleteChat, jid.ToNonAD().String(), "1"},
				Version: 6,
				Value: &waSyncAction.SyncActionValue{
					DeleteChatAction: &waSyncAction.DeleteChatAction{
						MessageRange: &waSyncAction.SyncActionMessageRange{
							LastMessageTimestamp: proto.Int64(time.Now().Unix()),
						},
					},
				},
			},
		},
	}
	return s.client.SendAppState(ctx, patch)
}

func (s *BotClient) SetBotPushName(ctx context.Context, name string) error {
	if err := s.guardClientReady(ctx); err != nil {
		return err
	}
	clean := strings.TrimSpace(name)
	if clean == "" || len([]rune(clean)) > 25 {
		return fmt.Errorf("push name must be between 1 and 25 characters")
	}
	return s.client.SendAppState(ctx, appstate.BuildSettingPushName(clean))
}
