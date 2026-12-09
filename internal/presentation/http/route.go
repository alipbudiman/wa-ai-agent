package route

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"runtime"
	"sort"
	"strconv"
	"strings"

	"github.com/alipbudiman/wa-ai-agent.git/internal/config"
	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"github.com/alipbudiman/wa-ai-agent.git/internal/presentation/handler"
	"github.com/gin-gonic/gin"
	"google.golang.org/protobuf/proto"
)

const (
	BOT_ROUTE_BASE string = "/v1"
)

// meHandler godoc
// @Summary Get self information
// @Description Return WhatsApp account information of the connected bot
// @Tags system
// @Produce json
// @Success 200 {object} SuccessResponse
// @Failure 500 {object} ErrorResponse
// @Router /v1/me [get]
func meHandler(waClient ports.WhatsAppClient) gin.HandlerFunc {
	return func(c *gin.Context) {
		self_information, err := handler.GetSelfInformation(waClient)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, "failed to get self information")
			return
		}
		os_profile := proto.String(fmt.Sprintf("Chrome (%v)", runtime.GOOS))
		contact_info, err := handler.GetContactInfo(waClient, self_information.String())
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, "failed to get contact info")
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "", gin.H{
			"bot_jid":          self_information,
			"os_profile":       os_profile,
			"bot_contact_info": contact_info,
		})
	}
}

// contactInfoHandler godoc
// @Summary Get WhatsApp contact info
// @Description Resolve contact details from a WhatsApp number or full JID (e.g. 6281234567890, 867051314767696@lid)
// @Tags contact
// @Produce json
// @Param number path string true "WhatsApp Number or JID"
// @Success 200 {object} SuccessResponse
// @Failure 400 {object} ErrorResponse
// @Failure 404 {object} ErrorResponse
// @Failure 500 {object} ErrorResponse
// @Router /v1/contact/info/{number} [get]
func contactInfoHandler(waClient ports.WhatsAppClient) gin.HandlerFunc {
	return func(c *gin.Context) {
		number, err := url.PathUnescape(c.Param("number"))
		if err != nil || number == "" {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid number or jid parameter")
			return
		}

		contact_info, err := handler.GetContactInfo(waClient, number)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, "failed to get contact info")
			return
		}

		if !contact_info.Found {
			ErrorHTTPResp(c, http.StatusNotFound, "contact not found")
			return
		}

		SuccessHTTPResp(c, http.StatusOK, "", contact_info)
	}
}

// sendMessageHandler godoc
// @Summary Send a WhatsApp message
// @Description Send a text message to a specific WhatsApp number
// @Tags message
// @Accept json
// @Produce json
// @Param request body SendMessageRequest true "Send message payload"
// @Success 200 {object} SuccessResponse
// @Failure 400 {object} ErrorResponse
// @Failure 500 {object} ErrorResponse
// @Router /v1/message/send [post]
func sendMessageHandler(waClient ports.WhatsAppClient, manager ports.Manager, chatCompleter ports.ChatCompleter) gin.HandlerFunc {
	return func(c *gin.Context) {
		var req SendMessageRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		var richLink *ports.RichLinkPreview
		if req.RichLink != nil {
			richLink = &ports.RichLinkPreview{
				Title:         req.RichLink.Title,
				Body:          req.RichLink.Body,
				MediaURL:      req.RichLink.MediaURL,
				SourceURL:     req.RichLink.SourceURL,
				ThumbnailPath: req.RichLink.ThumbnailPath,
			}
		}
		msgID, err := handler.SendMessageWithOptions(waClient, manager, ports.SendMessageOptions{
			To:                 req.Number,
			Message:            req.Message,
			ReplyToMessageID:   req.ReplyToMessageID,
			ReplyToParticipant: req.ReplyToParticipant,
			QuotedText:         req.QuotedText,
			Mentions:           req.Mentions,
			IsForwarded:        req.IsForwarded,
			ForwardingScore:    req.ForwardingScore,
			RichLink:           richLink,
		}, req.Store)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, "failed to send message")
			return
		}

		// Automatically register Peer-to-Peer Relay when an authorized requester asks the agent to message another target.
		if strings.TrimSpace(req.RequesterChatJID) != "" {
			receiverJID := strings.TrimSpace(req.Number)
			if parsed, pErr := waClient.ParseJID(receiverJID); pErr == nil {
				receiverJID = parsed.ToNonAD().String()
			}
			receiverName := ""
			if contact, cErr := waClient.GetContact(context.Background(), receiverJID); cErr == nil {
				if contact.FullName != "" {
					receiverName = contact.FullName
				} else if contact.PushName != "" {
					receiverName = contact.PushName
				}
			}
			_, _ = cfg_struct.UpsertPeerRelaySession(cfg_struct.PeerRelaySession{
				RequesterChatJID:   strings.TrimSpace(req.RequesterChatJID),
				RequesterSenderJID: strings.TrimSpace(req.RequesterSenderJID),
				ReceiverJID:        receiverJID,
				ReceiverPhoneKey:   cfg_struct.NormalizePhoneKey(receiverJID),
				ReceiverName:       receiverName,
				OriginalMessage:    req.Message,
				OutboundMessageID:  msgID,
			})
			// Keep recipient's Reply Agent conversation history synchronized naturally
			// so replies to remotely-sent messages never lose context.
			if chatCompleter != nil && strings.TrimSpace(req.Message) != "" {
				go func(targetJID, outboundText string) {
					_, _ = chatCompleter.InjectAIConversation(context.Background(), outboundText, targetJID)
				}(receiverJID, req.Message)
			}
		}

		SuccessHTTPResp(c, http.StatusOK, "message sent successfully", gin.H{"message_id": msgID})
	}
}

// sendFileHandler godoc
// @Summary Send a WhatsApp file
// @Description Send a file message to a specific WhatsApp number
// @Tags message
// @Accept json
// @Produce json
// @Param request body SendFileRequest true "Send file payload"
// @Success 200 {object} SuccessResponse
// @Failure 400 {object} ErrorResponse
// @Failure 500 {object} ErrorResponse
// @Router /v1/message/send-file [post]
func sendFileHandler(waClient ports.WhatsAppClient, manager ports.Manager, chatCompleter ports.ChatCompleter) gin.HandlerFunc {
	return func(c *gin.Context) {
		var req SendFileRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		req.FilePath = cleanFilePathOrURL(req.FilePath)

		if isHTTPFileURL(req.FilePath) {
			filePath, err := downloadFileToTemp(c.Request.Context(), req.FilePath)
			if err != nil {
				ErrorHTTPResp(c, http.StatusBadRequest, err.Error())
				return
			}
			defer os.Remove(filePath)
			req.FilePath = filePath
		}

		msgID, err := handler.SendFileWithOptions(waClient, manager, ports.SendFileOptions{
			To:                 req.Number,
			FilePath:           req.FilePath,
			Caption:            req.Caption,
			Mode:               req.Mode,
			ViewOnce:           req.ViewOnce,
			IsAnimated:         req.IsAnimated,
			AudioSeconds:       req.AudioSeconds,
			ReplyToMessageID:   req.ReplyToMessageID,
			ReplyToParticipant: req.ReplyToParticipant,
			QuotedText:         req.QuotedText,
			Mentions:           req.Mentions,
		})
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, "failed to send file")
			return
		}

		// Automatically register Peer-to-Peer Relay for cross-recipient file sends.
		if strings.TrimSpace(req.RequesterChatJID) != "" {
			receiverJID := strings.TrimSpace(req.Number)
			if parsed, pErr := waClient.ParseJID(receiverJID); pErr == nil {
				receiverJID = parsed.ToNonAD().String()
			}
			receiverName := ""
			if contact, cErr := waClient.GetContact(context.Background(), receiverJID); cErr == nil {
				if contact.FullName != "" {
					receiverName = contact.FullName
				} else if contact.PushName != "" {
					receiverName = contact.PushName
				}
			}
			summary := strings.TrimSpace(req.Caption)
			if summary == "" {
				summary = fmt.Sprintf("[File sent: %s]", req.FilePath)
			}
			_, _ = cfg_struct.UpsertPeerRelaySession(cfg_struct.PeerRelaySession{
				RequesterChatJID:   strings.TrimSpace(req.RequesterChatJID),
				RequesterSenderJID: strings.TrimSpace(req.RequesterSenderJID),
				ReceiverJID:        receiverJID,
				ReceiverPhoneKey:   cfg_struct.NormalizePhoneKey(receiverJID),
				ReceiverName:       receiverName,
				OriginalMessage:    summary,
				OutboundMessageID:  msgID,
			})
			if chatCompleter != nil && summary != "" {
				go func(targetJID, outboundSummary string) {
					_, _ = chatCompleter.InjectAIConversation(context.Background(), outboundSummary, targetJID)
				}(receiverJID, summary)
			}
		}

		SuccessHTTPResp(c, http.StatusOK, "file sent successfully", gin.H{"message_id": msgID})
	}
}

func cleanFilePathOrURL(filePath string) string {
	cleanPath := strings.TrimSpace(filePath)
	if strings.HasPrefix(cleanPath, "[") {
		if closeBracket := strings.Index(cleanPath, "]("); closeBracket > 0 && strings.HasSuffix(cleanPath, ")") {
			cleanPath = strings.TrimSuffix(cleanPath[closeBracket+2:], ")")
		}
	}

	if isHTTPFileURL(cleanPath) {
		cleanPath = strings.TrimRight(cleanPath, ".,;:")
	}

	return cleanPath
}

func isHTTPFileURL(filePath string) bool {
	parsed, err := url.Parse(filePath)
	if err != nil {
		return false
	}

	return parsed.Scheme == "http" || parsed.Scheme == "https"
}

func downloadFileToTemp(ctx context.Context, rawURL string) (string, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, rawURL, nil)
	if err != nil {
		return "", fmt.Errorf("invalid file URL")
	}

	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return "", fmt.Errorf("failed to download file")
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("failed to download file")
	}

	ext := ".tmp"
	if parsed, err := url.Parse(rawURL); err == nil {
		if urlExt := filepath.Ext(parsed.Path); urlExt != "" {
			ext = urlExt
		}
	}

	file, err := os.CreateTemp(os.TempDir(), "wa-file-*"+ext)
	if err != nil {
		return "", fmt.Errorf("failed to create temporary file")
	}

	tempPath := file.Name()
	removeOnError := true
	defer func() {
		if file != nil {
			file.Close()
		}
		if removeOnError {
			os.Remove(tempPath)
		}
	}()

	if _, err = io.Copy(file, resp.Body); err != nil {
		return "", fmt.Errorf("failed to save file")
	}

	if err = file.Close(); err != nil {
		return "", fmt.Errorf("failed to save file")
	}
	file = nil

	removeOnError = false
	return tempPath, nil
}

// broadcastMessageHandler godoc
// @Summary Broadcast a WhatsApp message
// @Description Send a text message to all saved contacts
// @Tags message
// @Accept json
// @Produce json
// @Param request body BroadcastMessageRequest true "Broadcast message payload"
// @Success 200 {object} SuccessResponse
// @Failure 400 {object} ErrorResponse
// @Failure 500 {object} ErrorResponse
// @Router /v1/message/broadcast [post]
func broadcastMessageHandler(waClient ports.WhatsAppClient) gin.HandlerFunc {
	return func(c *gin.Context) {
		var req BroadcastMessageRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}

		err := handler.BroadcastMessage(waClient, req.Message)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, "failed to send message")
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "message sent successfully", nil)
	}
}

func getAllCommandsHandler(manager ports.Manager) gin.HandlerFunc {
	return func(c *gin.Context) {
		commands, err := handler.GetAllCommands(manager)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, "failed to get commands")
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "commands retrieved successfully", commands)
	}
}

func storeAIMessageHandler(manager ports.Manager) gin.HandlerFunc {
	return func(c *gin.Context) {
		var req StoreAIMessageRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}

		err := handler.StoreAIMessageToInbox(manager, req.Message, req.Number)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, "failed to store AI message")
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "AI message stored successfully", nil)
	}
}

func showAllContactsHandler(waClient ports.WhatsAppClient) gin.HandlerFunc {
	return func(c *gin.Context) {
		contacts, err := handler.GetAllContacts(waClient)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, "failed to get contacts")
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "contacts retrieved successfully", contacts)
	}
}

func injectAIConversationHandler(waClient ports.WhatsAppClient, chatCompleter ports.ChatCompleter) gin.HandlerFunc {
	return func(c *gin.Context) {
		var req StoreAIMessageRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}

		normalizedJID, err := waClient.ParseJID(req.Number)
		if err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid number or jid")
			return
		}

		success, err := handler.InjectAIConversation(chatCompleter, req.Message, normalizedJID.ToNonAD().String())
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, "failed to inject AI conversation")
			return
		}

		if !success {
			ErrorHTTPResp(c, http.StatusBadGateway, "failed to inject AI conversation")
			return
		}

		SuccessHTTPResp(c, http.StatusOK, "AI conversation injected successfully", nil)
	}
}

func reactMessageHandler(waClient ports.WhatsAppClient) gin.HandlerFunc {
	return func(c *gin.Context) {
		var req ReactMessageRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		msgID, err := handler.SendReaction(waClient, req.ChatJID, req.SenderJID, req.MessageID, req.Emoji, req.FromMe)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to send reaction: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "reaction sent successfully", gin.H{"message_id": msgID})
	}
}

func editMessageHandler(waClient ports.WhatsAppClient) gin.HandlerFunc {
	return func(c *gin.Context) {
		var req EditMessageRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		msgID, err := handler.EditMessage(waClient, req.ChatJID, req.MessageID, req.NewText)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to edit message: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "message edited successfully", gin.H{"message_id": msgID})
	}
}

func revokeMessageHandler(waClient ports.WhatsAppClient) gin.HandlerFunc {
	return func(c *gin.Context) {
		var req RevokeMessageRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		msgID, err := handler.RevokeMessage(waClient, req.ChatJID, req.SenderJID, req.MessageID)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to revoke message: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "message revoked successfully", gin.H{"message_id": msgID})
	}
}

func chatPresenceHandler(waClient ports.WhatsAppClient) gin.HandlerFunc {
	return func(c *gin.Context) {
		var req ChatPresenceRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		if err := handler.SendChatPresence(waClient, req.ChatJID, req.Composing); err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to update chat presence: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "chat presence updated", nil)
	}
}

func checkNumbersHandler(waClient ports.WhatsAppClient) gin.HandlerFunc {
	return func(c *gin.Context) {
		var req CheckNumbersRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		results, err := handler.CheckWhatsAppNumbers(waClient, req.Numbers)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to check numbers: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "numbers checked", results)
	}
}

func profilePictureHandler(waClient ports.WhatsAppClient) gin.HandlerFunc {
	return func(c *gin.Context) {
		number, err := url.PathUnescape(c.Param("number"))
		if err != nil || strings.TrimSpace(number) == "" {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid number or jid parameter")
			return
		}
		preview := strings.EqualFold(c.DefaultQuery("preview", "false"), "true")
		pic, err := handler.GetProfilePicture(waClient, number, preview)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to get profile picture: %v", err))
			return
		}
		if pic == nil {
			ErrorHTTPResp(c, http.StatusNotFound, "profile picture not found or hidden")
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "profile picture retrieved", pic)
	}
}

func userInfoHandler(waClient ports.WhatsAppClient) gin.HandlerFunc {
	return func(c *gin.Context) {
		var req UserInfoRequest
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		results, err := handler.GetUserInfo(waClient, req.Targets)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to get user info: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "user info retrieved", results)
	}
}

func getBotBehaviorConfigV1Handler() gin.HandlerFunc {
	return func(c *gin.Context) {
		SuccessHTTPResp(c, http.StatusOK, "bot behavior config retrieved", cfg_struct.GetBotBehaviorConfig())
	}
}

func updateBotBehaviorConfigV1Handler() gin.HandlerFunc {
	return func(c *gin.Context) {
		var req cfg_struct.BotBehaviorConfigDB
		if err := c.ShouldBindJSON(&req); err != nil {
			ErrorHTTPResp(c, http.StatusBadRequest, "invalid request body")
			return
		}
		updated, err := cfg_struct.UpdateBotBehaviorConfig(req)
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to update bot behavior config: %v", err))
			return
		}
		SuccessHTTPResp(c, http.StatusOK, "bot behavior config updated", updated)
	}
}

func getChatHistoryV1Handler(manager ports.Manager) gin.HandlerFunc {
	return func(c *gin.Context) {
		rawNumber := strings.TrimSpace(c.Param("number"))
		if rawNumber == "" {
			ErrorHTTPResp(c, http.StatusBadRequest, "number is required")
			return
		}
		limit := 25
		if rawLimit := strings.TrimSpace(c.Query("limit")); rawLimit != "" {
			if parsed, err := strconv.Atoi(rawLimit); err == nil && parsed > 0 {
				if parsed > 100 {
					parsed = 100
				}
				limit = parsed
			}
		}

		if manager == nil {
			SuccessHTTPResp(c, http.StatusOK, "chat history retrieved", []any{})
			return
		}

		allMsgs, err := manager.GetInboxMessages()
		if err != nil {
			ErrorHTTPResp(c, http.StatusInternalServerError, fmt.Sprintf("failed to load chat history: %v", err))
			return
		}

		targetKey := cfg_struct.NormalizePhoneKey(rawNumber)
		lowerRaw := strings.ToLower(rawNumber)
		matched := make([]ports.InboxMessage, 0, limit)
		for _, m := range allMsgs {
			jidStr := strings.ToLower(strings.TrimSpace(m.JID.ToNonAD().String()))
			numStr := strings.ToLower(strings.TrimSpace(m.Number))
			msgKey := cfg_struct.NormalizePhoneKey(m.Number)
			if msgKey == "" {
				msgKey = cfg_struct.NormalizePhoneKey(jidStr)
			}
			if (targetKey != "" && msgKey == targetKey) || jidStr == lowerRaw || numStr == lowerRaw {
				matched = append(matched, m)
			}
		}

		sort.Slice(matched, func(i, j int) bool {
			return matched[i].ReceivedAt < matched[j].ReceivedAt
		})
		if len(matched) > limit {
			matched = matched[len(matched)-limit:]
		}

		items := make([]gin.H, 0, len(matched))
		for _, m := range matched {
			dir := "incoming"
			if m.FromMe {
				dir = "outgoing"
			}
			senderName := strings.TrimSpace(m.FullName)
			if senderName == "" {
				senderName = strings.TrimSpace(m.PushName)
			}
			if senderName == "" {
				senderName = strings.TrimSpace(m.Number)
			}
			items = append(items, gin.H{
				"msg_id":      m.MsgID,
				"direction":   dir,
				"from_me":     m.FromMe,
				"sender_name": senderName,
				"number":      m.Number,
				"jid":         m.JID.ToNonAD().String(),
				"message":     m.Message,
				"received_at": m.ReceivedAt,
			})
		}

		SuccessHTTPResp(c, http.StatusOK, "chat history retrieved", items)
	}
}

func RouterV1(waClient ports.WhatsAppClient, manager ports.Manager, chatCompleter ports.ChatCompleter, cfg *config.Config, router *gin.Engine) *gin.Engine {
	v1 := router.Group(BOT_ROUTE_BASE)
	{
		v1.GET("/me", meHandler(waClient))
		v1.GET("/contact/info/:number", contactInfoHandler(waClient))
		v1.POST("/contact/check", checkNumbersHandler(waClient))
		v1.GET("/contact/picture/:number", profilePictureHandler(waClient))
		v1.POST("/contact/user-info", userInfoHandler(waClient))
		v1.GET("/chat/history/:number", getChatHistoryV1Handler(manager))
		v1.POST("/message/send", sendMessageHandler(waClient, manager, chatCompleter))
		v1.POST("/message/broadcast", broadcastMessageHandler(waClient))
		v1.POST("/message/send-file", sendFileHandler(waClient, manager, chatCompleter))
		v1.POST("/message/react", reactMessageHandler(waClient))
		v1.POST("/message/edit", editMessageHandler(waClient))
		v1.POST("/message/revoke", revokeMessageHandler(waClient))
		v1.POST("/message/presence", chatPresenceHandler(waClient))
		v1.GET("/bot-config", getBotBehaviorConfigV1Handler())
		v1.PUT("/bot-config", updateBotBehaviorConfigV1Handler())
		v1.GET("/commands", getAllCommandsHandler(manager))
		v1.POST("/store-ai-message", storeAIMessageHandler(manager))
		v1.GET("/show-contacts", showAllContactsHandler(waClient))
		v1.POST("/inject-conversation", injectAIConversationHandler(waClient, chatCompleter))
		registerGroupAndChatRoutes(v1, waClient)
	}

	return router
}
