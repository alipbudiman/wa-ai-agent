package rulebase

import (
	"context"
	"errors"
	"fmt"
	"log"
	"strings"
	"sync"
	"time"

	"github.com/alipbudiman/wa-ai-agent.git/internal/config"
	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	ai_providers_api "github.com/alipbudiman/wa-ai-agent.git/internal/infrastructure/ai/api"
	"github.com/alipbudiman/wa-ai-agent.git/pkg"
	"github.com/sashabaranov/go-openai"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

var (
	errNilMessageEvent  = errors.New("message event is nil")
	errIgnoreOwnMessage = errors.New("ignore own message")
	errEmptyTextMessage = errors.New("message does not contain text content")
	waitingMessage      = "⏳ _Processing your request..._"
	EmptyJID            = types.JID{}
)

type Agents struct {
	waclient      ports.WhatsAppClient
	responder     ports.AgentResponder
	manager       ports.Manager
	config        config.Config
	chatCompleter ports.ChatCompleter
	chatLocks     sync.Map

	// Bulk Receive (per-chat message batching pipeline, modeled after reference channel/wa/bot.py)
	bulkMu                    sync.Mutex
	bulkPipelines             map[string]*bulkChatPipeline
	bulkCollectWindowOverride time.Duration
	bulkIdleTimeoutOverride   time.Duration
	bulkConfigProvider        func() cfg_struct.BotBehaviorConfigDB
	bulkAuthorizedDispatch    func(v *events.Message, text string)
	bulkAutoReplyDispatch     func(v *events.Message, resolvedSender types.JID, text string) error
	bulkPeerRelayDispatch     func(v *events.Message, text string)
}

func NewAgents(waclient ports.WhatsAppClient, responder ports.AgentResponder, manager ports.Manager, chatCompleter ports.ChatCompleter, config config.Config) (*Agents, error) {
	if responder == nil {
		return nil, errors.New("agent responder is required")
	}

	return &Agents{
		waclient:      waclient,
		responder:     responder,
		manager:       manager,
		chatCompleter: chatCompleter,
		config:        config,
	}, nil
}

func (h *Agents) withChatLock(chatID string, fn func()) {
	if fn == nil {
		return
	}

	if chatID == "" {
		fn()
		return
	}

	value, _ := h.chatLocks.LoadOrStore(chatID, &sync.Mutex{})
	chatLock, ok := value.(*sync.Mutex)
	if !ok || chatLock == nil {
		fn()
		return
	}

	chatLock.Lock()
	defer chatLock.Unlock()
	fn()
}

func (r *Agents) handleMessage(v *events.Message) (string, error) {
	if v == nil || v.Message == nil || v.Message.GetConversation() == "" && v.Message.GetExtendedTextMessage() == nil {
		return "", errNilMessageEvent
	}

	conversationText := strings.TrimSpace(v.Message.GetConversation())
	if conversationText != "" {
		return conversationText, nil
	}

	extendedText := strings.TrimSpace(v.Message.GetExtendedTextMessage().GetText())
	if extendedText != "" {
		return extendedText, nil
	}

	return "", errEmptyTextMessage
}

func (n *Agents) langSmithMessage() string {
	strips := "_"
	base_message := "See Process on https://smith.langchain.com/ ."
	base_message += fmt.Sprintf(" (LangSmith > Tracing > %s)", n.config.LangSmith.ProjectName())
	return strips + base_message + strips
}

func (h *Agents) isCommand(text string) bool {
	return strings.HasPrefix(text, "/")
}

func (h *Agents) CommandHandler(v *events.Message, text string) bool {
	text = strings.TrimSpace(text)
	commands := RegisteredCommands()
	args := CommandArgs{
		Text: text,
		Evt:  v,
	}
	for _, cmd := range commands.All() {
		if strings.HasPrefix(text, cmd.Command) {
			if cmd.Function == nil {
				log.Printf("command '%s' has no handler", cmd.Command)
				return false
			}
			cmd.Function(h, args)
			return true
		}
	}

	return false
}

func (h *Agents) ChatHandler(v *events.Message, text string) {
	behaviorCfg := cfg_struct.GetBotBehaviorConfig()
	chatID := v.Info.Chat.String()
	senderRaw := v.Info.Sender.ToNonAD().String()

	// Send typing presence indicator (best-effort) so user sees live progress.
	if h.waclient != nil {
		_ = h.waclient.SendChatPresence(context.Background(), chatID, true)
		defer func() {
			_ = h.waclient.SendChatPresence(context.Background(), chatID, false)
		}()

		if behaviorCfg.ProcessNotificationMode == cfg_struct.ProcessNotifReaction && v.Info.ID != "" {
			_, _ = h.waclient.SendReaction(context.Background(), chatID, senderRaw, string(v.Info.ID), "⏳", v.Info.IsFromMe)
		}
	}

	// resolveSender maps LID-space senders to their phone-number JID when
	// known (Info.SenderAlt). The brain's per-user features (admin
	// allowlists, thread ids, delivery targets) are keyed by phone number,
	// so passing a raw @lid sender makes an authorized admin unrecognized.
	replyStatus, err := h.responder.Reply(
		context.Background(),
		[]openai.ChatCompletionMessage{
			{
				ReasoningContent: h.getReplyMessage(v),
				Role:             h.isFromGroup(v),
				Content:          text,
				Name:             string(v.Info.ID),
				ToolCallID:       senderRaw,
			},
		},
		false,
		ports.NONE,
		h.resolveSender(v),
	)
	if err != nil {
		if behaviorCfg.ProcessNotificationMode == cfg_struct.ProcessNotifReaction && v.Info.ID != "" {
			_, _ = h.waclient.SendReaction(context.Background(), chatID, senderRaw, string(v.Info.ID), "❌", v.Info.IsFromMe)
		}
		if err := h.waclient.SendText(context.Background(), chatID, &waE2E.Message{
			Conversation: proto.String(fmt.Sprintf("🤖_Sorry, I encountered an error while processing your request._\nError Details: %s", err.Error())),
		}); err != nil {
			log.Printf("failed to send reply message: %v", err)
			return
		}
		return
	}

	if replyStatus == ai_providers_api.SUCCESS {
		switch behaviorCfg.ProcessNotificationMode {
		case cfg_struct.ProcessNotifReaction:
			if v.Info.ID != "" {
				_, _ = h.waclient.SendReaction(context.Background(), chatID, senderRaw, string(v.Info.ID), "✅", v.Info.IsFromMe)
			}
		case cfg_struct.ProcessNotifOff:
			// Silent mode: no extra waiting message or reaction.
		default:
			if err := h.waclient.SendText(context.Background(), chatID, &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("%s\n%s", waitingMessage, h.langSmithMessage())),
			}); err != nil {
				log.Printf("failed to send reply message: %v", err)
				return
			}
		}
	}

	log.Printf("success process message to ai from %s", chatID)
}

func (h *Agents) wrapNoAccessHandler(v *events.Message, content InboxContent) bool {
	type Result struct {
		Value string
		Err   error
	}

	resolvedSender := h.resolveSender(v)

	senderNumber := resolvedSender.User
	if senderNumber == "" {
		log.Printf("sender user is empty, raw sender=%s sender_alt=%s", v.Info.Sender.String(), v.Info.SenderAlt.String())
		return false
	}

	isAllowed, err := h.manager.CheckAccess(senderNumber)
	log.Printf("is allowed %v for user: %s (raw sender=%s sender_alt=%s)", isAllowed, senderNumber, v.Info.Sender.String(), v.Info.SenderAlt.String())
	if err != nil {
		log.Printf("error checking access for number %s: %v", senderNumber, err)
		return false
	}

	if isAllowed {
		return false
	}

	// store ke inbox jalan paralel, channel dibuat buffered (capacity 1)
	// supaya goroutine pengirim gak pernah ke-block walau receiver belum siap.
	storeDone := make(chan Result, 1)
	go func() {
		err := h.storeMessageToInbox(v, content, resolvedSender, senderNumber)
		if err != nil {
			storeDone <- Result{Err: err}
			return
		}
		storeDone <- Result{Value: "message stored to inbox successfully"}
	}()

	workflowOwnsReply := h.HasActivePeerRelayWorkflow(v)
	if h.config.App.AIReply.Enable != nil && h.config.App.AIReply.Enable() && !workflowOwnsReply {
		// In a group the bot only auto-replies when addressed (@mention or a
		// reply quoting the bot); DMs always proceed. See groupMessageAddressesBot.
		continueAutoReply := h.groupMessageAddressesBot(v)

		var replyResult Result
		if continueAutoReply {
			replyDone := make(chan Result, 1)
			go func() {
				err := h.enqueueAutoReplyTurn(v, resolvedSender, content.String())
				if err != nil {
					replyDone <- Result{Err: err}
					return
				}
				replyDone <- Result{Value: "auto-reply process completed"}
			}()
			replyResult = <-replyDone
		} else {
			replyResult = Result{Value: "auto-reply skipped due to group message without mention"}
		}

		if replyResult.Err != nil {
			h.waclient.SendText(context.Background(), v.Info.Chat.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("🤖_Sorry, I encountered an error while processing your request._\nError Details: %s", replyResult.Err.Error())),
			})
			log.Printf("failed to process auto-reply for user %s: %v", senderNumber, replyResult.Err)
		} else {
			log.Printf("successfully processed auto-reply for user %s", senderNumber)
		}
	} else {
		// Even when auto-reply-config is OFF, still capture incoming message into
		// passive AI conversation memory (without sending any automatic reply) so
		// the agent retains full context of received messages.
		if v.Info.Chat.Server != types.GroupServer || h.groupMessageAddressesBot(v) {
			go h.recordPassiveIncomingContext(v, resolvedSender, senderNumber, content.String())
		}
	}

	storeResult := <-storeDone
	if storeResult.Err != nil {
		log.Printf("failed to store message to inbox for user %s: %v", senderNumber, storeResult.Err)
	} else {
		log.Printf("successfully stored message to inbox for user %s", senderNumber)
	}

	return true
}

func (h *Agents) autoReplyAIHandler(v *events.Message, resolvedSender types.JID, text string) error {

	if v.Info.Chat.Server == types.GroupServer {
		if !h.config.App.AIGroupInterraction.Enable() {
			return nil
		}
	}

	replyStatus, err := h.responder.Reply(
		context.Background(),
		[]openai.ChatCompletionMessage{
			{
				ReasoningContent: h.getReplyMessage(v),
				Role:             h.isFromGroup(v),
				Content:          text,
			},
		},
		false,
		ports.NONE,
		resolvedSender,
		REPLY_AGENT_ROUTE,
	)
	if err != nil {
		log.Printf("error in auto-reply handler: %v", err)
		return err
	}

	if replyStatus == ai_providers_api.SUCCESS {
		log.Printf("success process message to ai from %s", v.Info.Chat.String())
	}
	return nil
}

func (h *Agents) storeMessageToInbox(v *events.Message, content InboxContent, resolvedSender types.JID, senderNumber string) error {
	if v == nil || v.Info.Chat.Server == types.GroupServer {
		return nil
	}

	var contactFullName, contactPushName string
	if h.waclient != nil {
		contactInfo, err := h.waclient.GetContact(context.Background(), resolvedSender.String())
		if err != nil {
			log.Printf("warning getting contact info for sender %s (continuing inbox store): %v", resolvedSender.String(), err)
		} else if contactInfo.Found {
			contactFullName = strings.TrimSpace(contactInfo.FullName)
			contactPushName = strings.TrimSpace(contactInfo.PushName)
		}
	}
	if contactPushName == "" {
		contactPushName = strings.TrimSpace(v.Info.PushName)
	}
	if contactFullName == "" {
		if contactPushName != "" {
			contactFullName = contactPushName
		} else {
			contactFullName = senderNumber
		}
	}

	canonicalJID := resolvedSender.ToNonAD()
	if canonicalJID.User == "" {
		canonicalJID = v.Info.Chat.ToNonAD()
	}

	// Always persist incoming message to // INBOX CONTROL first, regardless of
	// auto-reply-config state, contact book presence, or inbox forwarding address.
	genMsgID := pkg.GenerateUID()
	storeErr := h.manager.StoreInboxMessage(ports.InboxMessage{
		JID:        canonicalJID,
		MsgID:      genMsgID,
		FullName:   contactFullName,
		PushName:   contactPushName,
		Number:     senderNumber,
		Message:    content.String(),
		FromMe:     v.Info.IsFromMe,
		ReceivedAt: time.Now().Unix(),
		Read:       false,
	})

	address, addrErr := h.manager.GetInboxAddress()
	if addrErr != nil {
		log.Printf("warning getting inbox address (message already persisted): %v", addrErr)
		address = EmptyJID
	}

	if storeErr != nil {
		if address != EmptyJID && h.waclient != nil {
			time.Sleep(2 * time.Second)
			if err := h.waclient.SendText(context.Background(), address.String(), &waE2E.Message{
				Conversation: proto.String(fmt.Sprintf("🤖_Sorry, I encountered an error while storing your message to inbox._\nError Details: %s", storeErr.Error())),
			}); err != nil {
				log.Printf("error sending inbox store error notification: %v", err)
			}
		}
		return storeErr
	}

	if address != EmptyJID && h.waclient != nil {
		contentMsg := "*Message Received Notification*"
		name := contactPushName
		if name == "" {
			name = contactFullName
		}
		if name != "" {
			contentMsg += fmt.Sprintf("\nFrom: %s", name)
		}
		contentMsg += fmt.Sprintf("\nNumber: %s (%s)", senderNumber, contactFullName)
		contentMsg += fmt.Sprintf("\nMessage:\n%s", content.String())

		if err := h.waclient.SendText(context.Background(), address.String(), &waE2E.Message{
			Conversation: proto.String(contentMsg),
		}); err != nil {
			log.Printf("error sending text message to inbox address: %v", err)
		}

		if content.IsContact() {
			time.Sleep(2 * time.Second)

			n := content.ContactInfo.N
			if n == "" {
				n = content.ContactInfo.FN
			}
			if err := h.waclient.SendContact(context.Background(), address.String(), ports.ContactCard{
				FullName: n,
				Number:   content.ContactInfo.WAID,
			}, &waE2E.ContextInfo{
				IsForwarded:     proto.Bool(true),
				ForwardingScore: proto.Uint32(1),
			},
			); err != nil {
				log.Printf("error sending contact message to inbox address: %v", err)
			}
		}
	}

	return nil
}

func (h *Agents) HandleMessageEvent(v *events.Message) {
	if v == nil || v.Message == nil {
		return
	}

	h.withChatLock(v.Info.Chat.String(), func() {
		if v.Info.Chat.Server == types.BroadcastServer {
			return
		}
		if !h.handleMessageEventGuard() {
			return
		}
		rawText, _ := h.handleMessage(v)
		if h.TrackAntiUnsendMessage(v, rawText) {
			return
		}
		if h.HandlePollUpdateMessage(v) {
			return
		}
		if rawText != "" && h.handleNaturalPollApproval(v, rawText) {
			return
		}
		if contacts := h.procContactsArrayMessage(v); len(contacts) > 0 {
			formatted := contactCardsArrayStringFormat(contacts)
			h.enqueuePeerRelayTurn(v, formatted)
			if !h.wrapNoAccessHandler(v, InboxContent{
				Message: formatted,
			}) {
				h.enqueueAuthorizedTurn(v, formatted)
				log.Printf("processed contacts array (%d) from %s", len(contacts), v.Info.Chat.String())
			}
			return
		}
		if contact_info := h.procContactMessage(v); contact_info != nil {
			formattedContact := contactCardStringFormat(contact_info)
			h.enqueuePeerRelayTurn(v, formattedContact)
			if !h.wrapNoAccessHandler(v, InboxContent{
				ContactInfo: *contact_info,
			}) {
				h.enqueueAuthorizedTurn(v, formattedContact)
				log.Printf("processed contact message from %s", v.Info.Chat.String())
			}
			return
		}

		if h.handleIncomingMediaEvent(v) {
			return
		}

		if text, err := h.handleMessage(v); err == nil {
			if err != nil {
				log.Printf("error handling message event: %v", err)
			}
			if h.enforceGroupModeration(v, text) {
				log.Printf("group moderation blocked/revoked message %s in %s", v.Info.ID, v.Info.Chat.String())
				return
			}
			// Peer-to-Peer Proactive Relay: runs BY DEFAULT even when auto-reply-config is OFF.
			h.enqueuePeerRelayTurn(v, text)
			if !h.wrapNoAccessHandler(v, InboxContent{
				Message: text,
			}) {
				h.procTextMessage(v, text)
				log.Printf("processed text message from %s", v.Info.Chat.String())
			}
			return
		}

		log.Printf("received message with unsupported type from %s; ignoring", v.Info.Chat.String())
	})
}
