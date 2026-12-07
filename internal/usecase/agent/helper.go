package rulebase

import (
	"context"
	"fmt"
	"log"
	"slices"
	"strings"

	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	ai_providers_api "github.com/alipbudiman/wa-ai-agent.git/internal/infrastructure/ai/api"
	"github.com/sashabaranov/go-openai"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

func (h *Agents) handleMessageEventGuard() bool {
	if h == nil {
		log.Printf("rule base is not initialized")
		return false
	}

	if h.responder == nil {
		log.Printf("responder is not initialized")
		return false
	}

	if h.waclient == nil {
		log.Printf("whatsapp client is not initialized")
		return false
	}

	return true
}

func (h *Agents) throwToAgent(args CommandArgs, Command string) (bool, error) {
	selected := strings.TrimSpace(strings.TrimPrefix(args.Text, Command))
	if selected != "" {
		// resolveSender: pass the phone-number JID to the brain (LID-space
		// senders are unrecognized by its admin allowlists otherwise).
		replyStatus, err := h.responder.Reply(
			context.Background(),
			[]openai.ChatCompletionMessage{
				{
					Role:    h.isFromGroup(args.Evt),
					Content: args.Text,
				},
			},
			false,
			ports.NONE,
			h.resolveSender(args.Evt),
		)
		if err != nil {
			return false, err
		}

		if replyStatus == ai_providers_api.SUCCESS {
			return true, nil
		}

		return false, ErrFailToProcessMessage
	}

	return false, nil
}

func (h *Agents) recordAgentHistory(ctx context.Context, jid types.JID, groupID string, content string) (string, error) {
	threadID := jid.ToNonAD().String()
	if groupID != "" {
		threadID = groupID
	}

	if h.chatCompleter != nil {
		success, err := h.chatCompleter.InjectAIConversation(ctx, content, threadID)
		if err != nil {
			return "", err
		}
		if success {
			return ai_providers_api.SUCCESS, nil
		}

		return "", ErrFailToProcessMessage
	}

	return h.responder.Reply(
		ctx,
		[]openai.ChatCompletionMessage{
			{
				Role:    groupID,
				Content: content,
			},
		},
		true,
		ports.HISTORY,
		jid,
	)
}

func recipientThreadGroupID(jid types.JID) string {
	if jid.Server == types.GroupServer {
		return jid.String()
	}

	return ""
}

func (h *Agents) isFromGroup(v *events.Message) string {
	sender := v.Info.Chat.Server
	if sender == types.GroupServer {
		return v.Info.Chat.String() // using Chat ID as group identifier
	}
	return ""
}

func (h *Agents) getReplyMessage(v *events.Message) string {
	if v == nil {
		return ""
	}

	var contextInfo *waE2E.ContextInfo
	if v.Message != nil {
		contextInfo = getMessageContextInfo(v.Message)
	}
	if contextInfo == nil && v.RawMessage != nil {
		contextInfo = getMessageContextInfo(v.RawMessage)
	}
	if contextInfo == nil {
		return ""
	}

	quoted := contextInfo.GetQuotedMessage()
	if quoted == nil {
		return ""
	}

	var baseText string
	if conversation := strings.TrimSpace(quoted.GetConversation()); conversation != "" {
		baseText = conversation
	} else if quotedExtended := quoted.GetExtendedTextMessage(); quotedExtended != nil {
		baseText = strings.TrimSpace(quotedExtended.GetText())
	} else if quotedImage := quoted.GetImageMessage(); quotedImage != nil {
		baseText = strings.TrimSpace(quotedImage.GetCaption())
	} else if quotedVideo := quoted.GetVideoMessage(); quotedVideo != nil {
		baseText = strings.TrimSpace(quotedVideo.GetCaption())
	} else if quotedDoc := quoted.GetDocumentMessage(); quotedDoc != nil {
		baseText = strings.TrimSpace(quotedDoc.GetCaption())
	}

	var parts []string
	if baseText != "" {
		parts = append(parts, baseText)
	}

	// If the quoted message contains media, download it so the AI can inspect/process it.
	if h != nil && h.waclient != nil {
		if quotedMedia, err := h.DownloadQuotedMedia(context.Background(), v); err == nil && quotedMedia != nil {
			parts = append(parts, fmt.Sprintf("[quoted_media: kind=%s | path=%s | mime=%s]", quotedMedia.Kind, quotedMedia.FilePath, quotedMedia.MimeType))
		}
	}

	if stanzaID := strings.TrimSpace(contextInfo.GetStanzaID()); stanzaID != "" {
		participant := strings.TrimSpace(contextInfo.GetParticipant())
		if participant != "" {
			parts = append(parts, fmt.Sprintf("[quoted_message_id=%s | quoted_sender=%s]", stanzaID, participant))
		} else {
			parts = append(parts, fmt.Sprintf("[quoted_message_id=%s]", stanzaID))
		}
	}

	return strings.Join(parts, "\n")
}

func (h *Agents) getMention(v *events.Message) []string {
	newArry := []string{}
	Vm := v.Message
	if IsExtendedTextMessage := Vm.GetExtendedTextMessage(); IsExtendedTextMessage != nil {
		if IsContextInfo := IsExtendedTextMessage.GetContextInfo(); IsContextInfo != nil {
			if IsMentionedJid := IsContextInfo.GetMentionedJID(); IsMentionedJid != nil {
				if len(IsMentionedJid) > 0 {
					for _, x := range IsMentionedJid {
						if !slices.Contains(newArry, x) {
							newArry = append(newArry, x)
						}
					}
				}
			}
		}
	}
	return newArry
}

func (h *Agents) getReply(v *events.Message) *GetReplyResponse {
	Vm := v.Message
	if IsExtendedTextMessage := Vm.GetExtendedTextMessage(); IsExtendedTextMessage != nil {
		if IsContextInfo := IsExtendedTextMessage.GetContextInfo(); IsContextInfo != nil {
			if IsQuotedMessage := IsContextInfo.GetQuotedMessage(); IsQuotedMessage != nil {
				var Chat string
				if IsConversation := IsQuotedMessage.GetConversation(); IsConversation != "" {
					Chat = IsConversation
				} else {
					Chat = IsQuotedMessage.ExtendedTextMessage.GetText()
				}
				ret := &GetReplyResponse{
					StanzaId:     IsContextInfo.GetStanzaID(),
					Participant:  IsContextInfo.GetParticipant(),
					Conversation: Chat,
					Message:      Vm,
				}
				return ret
			}
		}
	}
	return nil
}

func (h *Agents) resolveSender(v *events.Message) types.JID {
	if v == nil {
		return types.JID{}
	}
	resolvedSender := v.Info.Sender.ToNonAD()
	if !v.Info.SenderAlt.IsEmpty() && v.Info.SenderAlt.Server == types.DefaultUserServer {
		resolvedSender = v.Info.SenderAlt.ToNonAD()
	}
	// Fallback for LID-addressed groups where SenderAlt is omitted: consult the
	// local LID<->PN store so admin allowlists and scheduler identity still match
	// the human phone number rather than a raw @lid JID.
	if resolvedSender.Server == types.HiddenUserServer && h != nil && h.waclient != nil {
		if alt, err := h.waclient.GetAltJID(context.Background(), resolvedSender); err == nil && !alt.IsEmpty() && alt.Server == types.DefaultUserServer {
			resolvedSender = alt.ToNonAD()
		}
	}
	return resolvedSender
}

// resolveBotJID returns the bot's own JID. It prefers the connected client's
// self JID and falls back to parsing the configured bot phone number.
func (h *Agents) resolveBotJID() (types.JID, error) {
	botJID, err := h.waclient.GetSelfJID(context.Background())
	if err == nil && !botJID.IsEmpty() {
		return botJID, nil
	}
	if err != nil {
		log.Printf("error getting bot self JID: %v", err)
	}

	botJID, err = h.waclient.ParseJID(h.config.BotInfo.Number)
	if err != nil {
		return types.JID{}, err
	}
	return botJID, nil
}

// botAddressSet returns the set of JID strings (in ToNonAD form) that identify
// the bot: its primary JID plus its alternate JID from the device's LID<->PN
// store when a mapping is known. WhatsApp groups may address users in either
// the phone-number space (@s.whatsapp.net) or the linked-identity space (@lid),
// so a mention or reply can reference the bot by either form.
func (h *Agents) botAddressSet(ctx context.Context, botJID types.JID) map[string]bool {
	primary := botJID.ToNonAD()
	addrs := map[string]bool{primary.String(): true}

	if alt, err := h.waclient.GetAltJID(ctx, primary); err != nil {
		log.Printf("error resolving alternate JID for bot %s: %v", primary.String(), err)
	} else if !alt.IsEmpty() {
		addrs[alt.ToNonAD().String()] = true
	}

	return addrs
}

// groupMessageAddressesBot reports whether an incoming message is directed at
// the bot, which decides whether the bot should respond:
//   - Non-group (DM) chats always return true.
//   - Group chats return true only when the bot is @mentioned or the message
//     quotes/replies to the bot.
//   - It fails open (returns true) if the bot JID cannot be resolved, so a
//     resolution error never silently mutes the bot.
//
// Mentions and reply participants are matched against the bot's address set
// (phone-number and LID forms), so the bot is recognized in both PN- and
// LID-addressed groups. Comparisons use the ToNonAD form so a device suffix
// cannot cause a mismatch.
func (h *Agents) groupMessageAddressesBot(v *events.Message) bool {
	if v == nil || v.Info.Chat.Server != types.GroupServer {
		return true
	}

	botJID, err := h.resolveBotJID()
	if err != nil {
		log.Printf("failed to resolve bot JID; failing open (will respond): %v", err)
		return true
	}

	botAddrs := h.botAddressSet(context.Background(), botJID)

	for _, mention := range h.getMention(v) {
		if botAddrs[mention] {
			return true
		}
	}

	if replyData := h.getReply(v); replyData != nil && replyData.Participant != "" {
		participant, err := h.waclient.ParseJID(replyData.Participant)
		if err != nil {
			log.Printf("error parsing reply participant JID %q: %v", replyData.Participant, err)
		} else if botAddrs[participant.ToNonAD().String()] {
			return true
		}
	}

	return false
}

// botMentionLabels returns the text labels a group mention of this bot can
// render as in the raw message text, longest first. The group UI inserts the
// tag as "@<saved name>" (configured name or contact name) or, in
// LID-addressed groups, as a bare "@<lid digits>" token.
func (h *Agents) botMentionLabels(ctx context.Context) []string {
	labels := make([]string, 0, 6)
	addLabel := func(label string) {
		label = strings.TrimSpace(label)
		if label != "" && !slices.Contains(labels, label) {
			labels = append(labels, label)
		}
	}

	if name := strings.TrimSpace(h.config.BotInfo.Name); name != "" {
		addLabel(name)
	}

	if h.waclient != nil {
		if botJID, err := h.resolveBotJID(); err == nil && !botJID.IsEmpty() {
			primary := botJID.ToNonAD()
			addLabel(primary.User) // phone-number digits form
			if alt, err := h.waclient.GetAltJID(ctx, primary); err == nil && !alt.IsEmpty() {
				addLabel(alt.ToNonAD().User) // LID digits form
			}
			// The mention usually renders the bot's SAVED contact name, which
			// can differ from the configured name; try to resolve it too.
			if contact, err := h.waclient.GetContact(ctx, primary.String()); err == nil {
				addLabel(contact.FullName)
				addLabel(contact.PushName)
				addLabel(contact.BusinessName)
				addLabel(contact.FirstName)
			}
		}
	}

	// Longest first so a full multi-word name always wins over a shorter
	// label that happens to share its prefix.
	slices.SortFunc(labels, func(a, b string) int { return len(b) - len(a) })
	return labels
}

// stripBotMentionPrefix removes the bot's own leading mention tag from a
// group message so only the user's text is forwarded to the AI brain.
// Without this, the brain receives "@Nexus Bot 1 hallo" and misreads the
// bot's own tag as a send target (parking an on-hold message to the bot's
// LID) instead of treating "hallo" as plain user input.
//
// Only a prefix matching one of the bot's own labels (name or digits) is
// removed; a leading mention of another participant is preserved untouched,
// and DM text is never modified.
func (h *Agents) stripBotMentionPrefix(v *events.Message, text string) string {
	if v == nil || text == "" || v.Info.Chat.Server != types.GroupServer {
		return text
	}

	trimmed := strings.TrimLeft(text, " \t\r\n")
	if !strings.HasPrefix(trimmed, "@") {
		return text
	}

	for _, label := range h.botMentionLabels(context.Background()) {
		if label == "" {
			continue
		}
		prefix := "@" + label
		if len(trimmed) < len(prefix) {
			continue
		}
		if strings.EqualFold(trimmed[:len(prefix)], prefix) {
			// Drop separators (colon/comma/dot/dash) the sender may have
			// typed straight after the tag: "@bot: hallo".
			rest := strings.TrimLeft(trimmed[len(prefix):], " \t\r\n:,.-")
			return strings.TrimLeft(rest, " \t\r\n")
		}
	}

	return text
}
