package route

import "github.com/gin-gonic/gin"

type SuccessResponse struct {
	Success bool   `json:"success" example:"true"`
	Message string `json:"message" example:"Request succeeded"`
	Data    any    `json:"data,omitempty"`
}

// route.go

type ErrorResponse struct {
	Success bool   `json:"success" example:"false"`
	Message string `json:"message" example:"Request failed"`
}

type RichLinkPreviewRequest struct {
	Title         string `json:"title"`
	Body          string `json:"body,omitempty"`
	MediaURL      string `json:"media_url,omitempty"`
	SourceURL     string `json:"source_url,omitempty"`
	ThumbnailPath string `json:"thumbnail_path,omitempty"`
}

type SendMessageRequest struct {
	Number             string                  `json:"number" binding:"required"`
	Message            string                  `json:"message" binding:"required"`
	Store              bool                    `json:"store,omitempty"`
	ReplyToMessageID   string                  `json:"reply_to_message_id,omitempty"`
	ReplyToParticipant string                  `json:"reply_to_participant,omitempty"`
	QuotedText         string                  `json:"quoted_text,omitempty"`
	Mentions           []string                `json:"mentions,omitempty"`
	IsForwarded        bool                    `json:"is_forwarded,omitempty"`
	ForwardingScore    uint32                  `json:"forwarding_score,omitempty"`
	RichLink           *RichLinkPreviewRequest `json:"rich_link,omitempty"`
	RequesterChatJID   string                  `json:"requester_chat_jid,omitempty"`
	RequesterSenderJID string                  `json:"requester_sender_jid,omitempty"`
}

type SendFileRequest struct {
	Number             string   `json:"number" binding:"required"`
	FilePath           string   `json:"file_path" binding:"required"`
	Caption            string   `json:"caption,omitempty"`
	Mode               string   `json:"mode,omitempty"`
	ViewOnce           bool     `json:"view_once,omitempty"`
	IsAnimated         bool     `json:"is_animated,omitempty"`
	AudioSeconds       uint32   `json:"audio_seconds,omitempty"`
	ReplyToMessageID   string   `json:"reply_to_message_id,omitempty"`
	ReplyToParticipant string   `json:"reply_to_participant,omitempty"`
	QuotedText         string   `json:"quoted_text,omitempty"`
	Mentions           []string `json:"mentions,omitempty"`
	RequesterChatJID   string   `json:"requester_chat_jid,omitempty"`
	RequesterSenderJID string   `json:"requester_sender_jid,omitempty"`
}

type ReactMessageRequest struct {
	ChatJID   string `json:"chat_jid" binding:"required"`
	SenderJID string `json:"sender_jid,omitempty"`
	MessageID string `json:"message_id" binding:"required"`
	Emoji     string `json:"emoji"`
	FromMe    bool   `json:"from_me,omitempty"`
}

type EditMessageRequest struct {
	ChatJID   string `json:"chat_jid" binding:"required"`
	MessageID string `json:"message_id" binding:"required"`
	NewText   string `json:"new_text" binding:"required"`
}

type RevokeMessageRequest struct {
	ChatJID   string `json:"chat_jid" binding:"required"`
	SenderJID string `json:"sender_jid,omitempty"`
	MessageID string `json:"message_id" binding:"required"`
}

type ChatPresenceRequest struct {
	ChatJID   string `json:"chat_jid" binding:"required"`
	Composing bool   `json:"composing"`
}

type CheckNumbersRequest struct {
	Numbers []string `json:"numbers" binding:"required"`
}

type UserInfoRequest struct {
	Targets []string `json:"targets" binding:"required"`
}

type BroadcastMessageRequest struct {
	Message string `json:"message" binding:"required"`
}

type StoreAIMessageRequest struct {
	Message string `json:"message" binding:"required"`
	Number  string `json:"number" binding:"required"`
}

func SuccessHTTPResp(c *gin.Context, statusCode int, message string, data any) {
	c.JSON(statusCode, SuccessResponse{
		Success: true,
		Message: message,
		Data:    data,
	})
}

func ErrorHTTPResp(c *gin.Context, statusCode int, message string) {
	c.JSON(statusCode, ErrorResponse{
		Success: false,
		Message: message,
	})
}

// route_manager.go

type AddAccessRequest struct {
	Name      string `json:"name" binding:"required"`
	Number    string `json:"number" binding:"required"`
	ExpiredAt int64  `json:"expired_at" binding:"required"`
}

type DeleteAccessRequest struct {
	Number string `json:"number" binding:"required"`
}

type SetInboxAddressRequest struct {
	Number string `json:"number" binding:"required"`
}

type DeleteMessageRequest struct {
	MsgID string `json:"msg_id" binding:"required"`
}

type DeleteInboxMessageRequest struct {
	JID string `json:"jid" binding:"required"`
}

type ToolDataCodeRequest struct {
	Package []string `json:"package"`
	Code    string   `json:"code"`
}

type ToolBuilderRequest struct {
	Name         string               `json:"name" binding:"required"`
	Description  string               `json:"description" binding:"required"`
	AgentType    string               `json:"agent_type" binding:"required"`
	Information  string               `json:"information,omitempty"`
	Code         *ToolDataCodeRequest `json:"code"`
	OriginalName string               `json:"original_name,omitempty"`
}

type DeleteToolBuilderRequest struct {
	AgentType string `json:"agent_type" binding:"required"`
	Name      string `json:"name" binding:"required"`
}

type CatalogImageURLRequest struct {
	URL string `json:"url" binding:"required"`
}

type ReplyAdminRequest struct {
	Name   string `json:"name" binding:"required"`
	Number string `json:"number" binding:"required"`
}

type EscalationRequest struct {
	Identifier string `json:"identifier" binding:"required"`
}

