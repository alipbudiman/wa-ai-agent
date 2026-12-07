package whatsapp

import (
	"context"
	"errors"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"time"

	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waCommon"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

func (s *BotClient) guardClientReady(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	if s == nil || s.client == nil {
		return errors.New("whatsapp client is not initialized")
	}
	return nil
}

func (s *BotClient) normalizeMentionList(raw []string) []string {
	if len(raw) == 0 {
		return nil
	}
	out := make([]string, 0, len(raw))
	seen := make(map[string]struct{}, len(raw))
	for _, item := range raw {
		trimmed := strings.TrimSpace(item)
		if trimmed == "" {
			continue
		}
		jid, err := s.ParseJID(trimmed)
		val := trimmed
		if err == nil {
			val = jid.ToNonAD().String()
		}
		if _, exists := seen[val]; exists {
			continue
		}
		seen[val] = struct{}{}
		out = append(out, val)
	}
	return out
}

func (s *BotClient) buildContextInfo(
	replyToID string,
	replyParticipant string,
	quotedText string,
	mentions []string,
	isForwarded bool,
	forwardingScore uint32,
	richLink *ports.RichLinkPreview,
) *waE2E.ContextInfo {
	hasReply := strings.TrimSpace(replyToID) != ""
	normalizedMentions := s.normalizeMentionList(mentions)
	hasMentions := len(normalizedMentions) > 0
	hasRichLink := richLink != nil && (strings.TrimSpace(richLink.Title) != "" || strings.TrimSpace(richLink.SourceURL) != "" || strings.TrimSpace(richLink.MediaURL) != "")

	if !hasReply && !hasMentions && !isForwarded && !hasRichLink {
		return nil
	}

	ci := &waE2E.ContextInfo{}
	if hasReply {
		ci.StanzaID = proto.String(strings.TrimSpace(replyToID))
		if p := strings.TrimSpace(replyParticipant); p != "" {
			if pJID, err := s.ParseJID(p); err == nil {
				ci.Participant = proto.String(pJID.ToNonAD().String())
			} else {
				ci.Participant = proto.String(p)
			}
		}
		qt := strings.TrimSpace(quotedText)
		if qt == "" {
			qt = " "
		}
		ci.QuotedMessage = &waE2E.Message{
			Conversation: proto.String(qt),
		}
	}

	if hasMentions {
		ci.MentionedJID = normalizedMentions
	}

	if isForwarded {
		score := forwardingScore
		if score == 0 {
			score = 1
		}
		ci.IsForwarded = proto.Bool(true)
		ci.ForwardingScore = proto.Uint32(score)
	}

	if hasRichLink {
		ad := &waE2E.ContextInfo_ExternalAdReplyInfo{
			MediaType:             waE2E.ContextInfo_ExternalAdReplyInfo_IMAGE.Enum(),
			ContainsAutoReply:     proto.Bool(true),
			RenderLargerThumbnail: proto.Bool(true),
		}
		if title := strings.TrimSpace(richLink.Title); title != "" {
			ad.Title = proto.String(title)
		}
		if body := strings.TrimSpace(richLink.Body); body != "" {
			ad.Body = proto.String(body)
		}
		if mediaURL := strings.TrimSpace(richLink.MediaURL); mediaURL != "" {
			ad.MediaURL = proto.String(mediaURL)
		}
		if sourceURL := strings.TrimSpace(richLink.SourceURL); sourceURL != "" {
			ad.SourceURL = proto.String(sourceURL)
		}
		if thumbPath := strings.TrimSpace(richLink.ThumbnailPath); thumbPath != "" {
			if imgBytes, err := os.ReadFile(thumbPath); err == nil && len(imgBytes) > 0 {
				ad.Thumbnail = imgBytes
			}
		}
		ci.ExternalAdReply = ad
	}

	return ci
}

func (s *BotClient) SendMessageWithOptions(ctx context.Context, opts ports.SendMessageOptions) (string, error) {
	jid, err := s.guardSenderInitialized(ctx, opts.To, opts.Message)
	if err != nil {
		return "", err
	}

	ci := s.buildContextInfo(
		opts.ReplyToMessageID,
		opts.ReplyToParticipant,
		opts.QuotedText,
		opts.Mentions,
		opts.IsForwarded,
		opts.ForwardingScore,
		opts.RichLink,
	)

	chunks := s.splitLongMessage(opts.Message, MAX_MESSAGE_LENGTH)
	var lastMsgID string
	for idx, chunk := range chunks {
		var msg *waE2E.Message
		if ci != nil && idx == 0 {
			msg = &waE2E.Message{
				ExtendedTextMessage: &waE2E.ExtendedTextMessage{
					Text:        proto.String(chunk),
					ContextInfo: ci,
				},
			}
		} else if ci != nil && opts.IsForwarded {
			msg = &waE2E.Message{
				ExtendedTextMessage: &waE2E.ExtendedTextMessage{
					Text: proto.String(chunk),
					ContextInfo: &waE2E.ContextInfo{
						IsForwarded:     ci.IsForwarded,
						ForwardingScore: ci.ForwardingScore,
					},
				},
			}
		} else {
			msg = &waE2E.Message{
				Conversation: proto.String(chunk),
			}
		}

		resp, sendErr := s.client.SendMessage(ctx, *jid, msg)
		if sendErr != nil {
			return lastMsgID, fmt.Errorf("send message chunk: %w", sendErr)
		}
		lastMsgID = string(resp.ID)
		if len(chunks) > 1 {
			time.Sleep(500 * time.Millisecond)
		}
	}

	return lastMsgID, nil
}

func (s *BotClient) SendFileWithOptions(ctx context.Context, opts ports.SendFileOptions) (string, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return "", err
	}
	to := strings.TrimSpace(opts.To)
	if to == "" {
		return "", fmt.Errorf("recipient is required")
	}
	jid, err := s.ParseJID(to)
	if err != nil {
		return "", err
	}

	data, err := os.ReadFile(opts.FilePath)
	if err != nil {
		return "", fmt.Errorf("read file: %w", err)
	}

	mediaType, mimeType, err := s.detectMediaTypeFromFilePath(opts.FilePath)
	if err != nil {
		return "", fmt.Errorf("detect media type: %w", err)
	}

	mode := strings.ToLower(strings.TrimSpace(opts.Mode))
	if mode == "" {
		mode = "auto"
	}

	uploadType := mediaType
	switch mode {
	case "sticker":
		uploadType = whatsmeow.MediaImage
	case "voice_note":
		uploadType = whatsmeow.MediaAudio
	case "gif":
		uploadType = whatsmeow.MediaVideo
	case "document":
		uploadType = whatsmeow.MediaDocument
	}

	uploaded, err := s.client.Upload(ctx, data, uploadType)
	if err != nil {
		return "", fmt.Errorf("upload file: %w", err)
	}

	ci := s.buildContextInfo(
		opts.ReplyToMessageID,
		opts.ReplyToParticipant,
		opts.QuotedText,
		opts.Mentions,
		false,
		0,
		nil,
	)

	msg := &waE2E.Message{}
	fileName := filepath.Base(opts.FilePath)

	switch mode {
	case "sticker":
		stkMime := mimeType
		if !strings.Contains(stkMime, "webp") {
			stkMime = "image/webp"
		}
		msg.StickerMessage = &waE2E.StickerMessage{
			URL:           proto.String(uploaded.URL),
			DirectPath:    proto.String(uploaded.DirectPath),
			MediaKey:      uploaded.MediaKey,
			Mimetype:      proto.String(stkMime),
			FileEncSHA256: uploaded.FileEncSHA256,
			FileSHA256:    uploaded.FileSHA256,
			FileLength:    proto.Uint64(uploaded.FileLength),
			IsAnimated:    proto.Bool(opts.IsAnimated),
			ContextInfo:   ci,
		}
	case "voice_note":
		audMime := "audio/ogg; codecs=opus"
		if strings.HasPrefix(mimeType, "audio/") && !strings.Contains(mimeType, "ogg") && !strings.Contains(mimeType, "opus") {
			audMime = mimeType
		}
		audMsg := &waE2E.AudioMessage{
			URL:           proto.String(uploaded.URL),
			DirectPath:    proto.String(uploaded.DirectPath),
			MediaKey:      uploaded.MediaKey,
			Mimetype:      proto.String(audMime),
			FileEncSHA256: uploaded.FileEncSHA256,
			FileSHA256:    uploaded.FileSHA256,
			FileLength:    proto.Uint64(uploaded.FileLength),
			PTT:           proto.Bool(true),
			ContextInfo:   ci,
		}
		if opts.AudioSeconds > 0 {
			audMsg.Seconds = proto.Uint32(opts.AudioSeconds)
		}
		msg.AudioMessage = audMsg
	case "gif":
		vidMsg := &waE2E.VideoMessage{
			URL:           proto.String(uploaded.URL),
			DirectPath:    proto.String(uploaded.DirectPath),
			MediaKey:      uploaded.MediaKey,
			Mimetype:      proto.String(mimeType),
			FileEncSHA256: uploaded.FileEncSHA256,
			FileSHA256:    uploaded.FileSHA256,
			FileLength:    proto.Uint64(uploaded.FileLength),
			Caption:       proto.String(opts.Caption),
			GifPlayback:   proto.Bool(true),
			ContextInfo:   ci,
		}
		if opts.ViewOnce {
			vidMsg.ViewOnce = proto.Bool(true)
		}
		msg.VideoMessage = vidMsg
	case "document":
		msg.DocumentMessage = &waE2E.DocumentMessage{
			URL:           proto.String(uploaded.URL),
			DirectPath:    proto.String(uploaded.DirectPath),
			MediaKey:      uploaded.MediaKey,
			Mimetype:      proto.String(mimeType),
			FileEncSHA256: uploaded.FileEncSHA256,
			FileSHA256:    uploaded.FileSHA256,
			FileLength:    proto.Uint64(uploaded.FileLength),
			Title:         proto.String(fileName),
			FileName:      proto.String(fileName),
			Caption:       proto.String(opts.Caption),
			ContextInfo:   ci,
		}
	default:
		switch mediaType {
		case whatsmeow.MediaImage:
			imgMsg := &waE2E.ImageMessage{
				URL:           proto.String(uploaded.URL),
				DirectPath:    proto.String(uploaded.DirectPath),
				MediaKey:      uploaded.MediaKey,
				Mimetype:      proto.String(mimeType),
				FileEncSHA256: uploaded.FileEncSHA256,
				FileSHA256:    uploaded.FileSHA256,
				FileLength:    proto.Uint64(uploaded.FileLength),
				Caption:       proto.String(opts.Caption),
				ContextInfo:   ci,
			}
			if opts.ViewOnce {
				imgMsg.ViewOnce = proto.Bool(true)
			}
			msg.ImageMessage = imgMsg
		case whatsmeow.MediaVideo:
			vidMsg := &waE2E.VideoMessage{
				URL:           proto.String(uploaded.URL),
				DirectPath:    proto.String(uploaded.DirectPath),
				MediaKey:      uploaded.MediaKey,
				Mimetype:      proto.String(mimeType),
				FileEncSHA256: uploaded.FileEncSHA256,
				FileSHA256:    uploaded.FileSHA256,
				FileLength:    proto.Uint64(uploaded.FileLength),
				Caption:       proto.String(opts.Caption),
				ContextInfo:   ci,
			}
			if opts.ViewOnce {
				vidMsg.ViewOnce = proto.Bool(true)
			}
			msg.VideoMessage = vidMsg
		case whatsmeow.MediaAudio:
			msg.AudioMessage = &waE2E.AudioMessage{
				URL:           proto.String(uploaded.URL),
				DirectPath:    proto.String(uploaded.DirectPath),
				MediaKey:      uploaded.MediaKey,
				Mimetype:      proto.String(mimeType),
				FileEncSHA256: uploaded.FileEncSHA256,
				FileSHA256:    uploaded.FileSHA256,
				FileLength:    proto.Uint64(uploaded.FileLength),
				ContextInfo:   ci,
			}
		default:
			msg.DocumentMessage = &waE2E.DocumentMessage{
				URL:           proto.String(uploaded.URL),
				DirectPath:    proto.String(uploaded.DirectPath),
				MediaKey:      uploaded.MediaKey,
				Mimetype:      proto.String(mimeType),
				FileEncSHA256: uploaded.FileEncSHA256,
				FileSHA256:    uploaded.FileSHA256,
				FileLength:    proto.Uint64(uploaded.FileLength),
				Title:         proto.String(fileName),
				FileName:      proto.String(fileName),
				Caption:       proto.String(opts.Caption),
				ContextInfo:   ci,
			}
		}
	}

	resp, err := s.client.SendMessage(ctx, jid, msg)
	if err != nil {
		return "", fmt.Errorf("send file message: %w", err)
	}
	return string(resp.ID), nil
}

func (s *BotClient) SendReaction(ctx context.Context, chatJID, senderJID, messageID, emoji string, fromMe bool) (string, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return "", err
	}
	chat, err := s.ParseJID(chatJID)
	if err != nil {
		return "", fmt.Errorf("invalid chat jid: %w", err)
	}
	messageID = strings.TrimSpace(messageID)
	if messageID == "" {
		return "", fmt.Errorf("message_id is required")
	}

	cleanEmoji := strings.TrimSpace(emoji)
	if strings.EqualFold(cleanEmoji, "remove") || strings.EqualFold(cleanEmoji, "none") {
		cleanEmoji = ""
	}

	key := &waCommon.MessageKey{
		RemoteJID: proto.String(chat.ToNonAD().String()),
		FromMe:    proto.Bool(fromMe),
		ID:        proto.String(messageID),
	}
	if chat.Server == types.GroupServer && strings.TrimSpace(senderJID) != "" && !fromMe {
		if pJID, parseErr := s.ParseJID(senderJID); parseErr == nil {
			key.Participant = proto.String(pJID.ToNonAD().String())
		} else {
			key.Participant = proto.String(strings.TrimSpace(senderJID))
		}
	}

	msg := &waE2E.Message{
		ReactionMessage: &waE2E.ReactionMessage{
			Key:               key,
			Text:              proto.String(cleanEmoji),
			SenderTimestampMS: proto.Int64(time.Now().UnixMilli()),
		},
	}

	resp, err := s.client.SendMessage(ctx, chat, msg)
	if err != nil {
		return "", fmt.Errorf("send reaction: %w", err)
	}
	return string(resp.ID), nil
}

func (s *BotClient) EditMessage(ctx context.Context, chatJID, messageID, newText string) (string, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return "", err
	}
	chat, err := s.ParseJID(chatJID)
	if err != nil {
		return "", fmt.Errorf("invalid chat jid: %w", err)
	}
	messageID = strings.TrimSpace(messageID)
	newText = strings.TrimSpace(newText)
	if messageID == "" || newText == "" {
		return "", fmt.Errorf("message_id and new_text are required")
	}

	editMsg := s.client.BuildEdit(chat, types.MessageID(messageID), &waE2E.Message{
		Conversation: proto.String(newText),
	})
	resp, err := s.client.SendMessage(ctx, chat, editMsg)
	if err != nil {
		return "", fmt.Errorf("edit message: %w", err)
	}
	return string(resp.ID), nil
}

func (s *BotClient) RevokeMessage(ctx context.Context, chatJID, senderJID, messageID string) (string, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return "", err
	}
	chat, err := s.ParseJID(chatJID)
	if err != nil {
		return "", fmt.Errorf("invalid chat jid: %w", err)
	}
	messageID = strings.TrimSpace(messageID)
	if messageID == "" {
		return "", fmt.Errorf("message_id is required")
	}

	sender := types.EmptyJID
	if strings.TrimSpace(senderJID) != "" {
		if parsed, parseErr := s.ParseJID(senderJID); parseErr == nil {
			sender = parsed.ToNonAD()
		}
	}

	revokeMsg := s.client.BuildRevoke(chat, sender, types.MessageID(messageID))
	resp, err := s.client.SendMessage(ctx, chat, revokeMsg)
	if err != nil {
		return "", fmt.Errorf("revoke message: %w", err)
	}
	return string(resp.ID), nil
}

func (s *BotClient) SendChatPresence(ctx context.Context, chatJID string, composing bool) error {
	if err := s.guardClientReady(ctx); err != nil {
		return err
	}
	chat, err := s.ParseJID(chatJID)
	if err != nil {
		return fmt.Errorf("invalid chat jid: %w", err)
	}
	state := types.ChatPresencePaused
	if composing {
		state = types.ChatPresenceComposing
	}
	return s.client.SendChatPresence(ctx, chat, state, types.ChatPresenceMediaText)
}

func (s *BotClient) IsOnWhatsApp(ctx context.Context, numbers []string) ([]ports.WhatsAppNumberCheck, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return nil, err
	}
	cleaned := make([]string, 0, len(numbers))
	for _, n := range numbers {
		t := strings.TrimSpace(n)
		if t != "" {
			cleaned = append(cleaned, t)
		}
	}
	if len(cleaned) == 0 {
		return nil, fmt.Errorf("at least one phone number is required")
	}

	resps, err := s.client.IsOnWhatsApp(ctx, cleaned)
	if err != nil {
		return nil, fmt.Errorf("check whatsapp numbers: %w", err)
	}

	out := make([]ports.WhatsAppNumberCheck, 0, len(resps))
	for _, r := range resps {
		verified := ""
		if r.VerifiedName != nil && r.VerifiedName.Details != nil {
			verified = r.VerifiedName.Details.GetVerifiedName()
		}
		out = append(out, ports.WhatsAppNumberCheck{
			Query:        r.Query,
			IsIn:         r.IsIn,
			JID:          r.JID.ToNonAD().String(),
			VerifiedName: verified,
		})
	}
	return out, nil
}

func (s *BotClient) GetProfilePicture(ctx context.Context, target string, preview bool) (*ports.ProfilePictureResult, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return nil, err
	}
	jid, err := s.ParseJID(target)
	if err != nil {
		return nil, fmt.Errorf("invalid target jid: %w", err)
	}
	params := &whatsmeow.GetProfilePictureParams{
		Preview:     preview,
		ExistingID:  "",
		IsCommunity: false,
	}
	info, err := s.client.GetProfilePictureInfo(ctx, jid.ToNonAD(), params)
	if err != nil {
		return nil, fmt.Errorf("get profile picture: %w", err)
	}
	if info == nil {
		return nil, nil
	}
	return &ports.ProfilePictureResult{
		Target: jid.ToNonAD().String(),
		URL:    info.URL,
		ID:     info.ID,
		Type:   info.Type,
		Direct: info.DirectPath,
	}, nil
}

func (s *BotClient) GetUserInfo(ctx context.Context, targets []string) (map[string]ports.UserInfoResult, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return nil, err
	}
	jids := make([]types.JID, 0, len(targets))
	for _, raw := range targets {
		t := strings.TrimSpace(raw)
		if t == "" {
			continue
		}
		parsed, err := s.ParseJID(t)
		if err != nil {
			continue
		}
		jids = append(jids, parsed.ToNonAD())
	}
	if len(jids) == 0 {
		return nil, fmt.Errorf("no valid target JIDs provided")
	}

	infoMap, err := s.client.GetUserInfo(ctx, jids)
	if err != nil {
		return nil, fmt.Errorf("get user info: %w", err)
	}

	out := make(map[string]ports.UserInfoResult, len(infoMap))
	for jid, info := range infoMap {
		verified := ""
		if info.VerifiedName != nil && info.VerifiedName.Details != nil {
			verified = info.VerifiedName.Details.GetVerifiedName()
		}
		key := jid.ToNonAD().String()
		out[key] = ports.UserInfoResult{
			JID:          key,
			Status:       info.Status,
			PictureID:    info.PictureID,
			VerifiedName: verified,
			DeviceCount:  len(info.Devices),
		}
	}
	return out, nil
}
