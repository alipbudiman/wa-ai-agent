package ports

import (
	"context"
	"time"

	"github.com/sashabaranov/go-openai"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

const (
	DEBUG   LogLevel = "DEBUG"
	INFO    LogLevel = "INFO"
	WARNING LogLevel = "WARNING"
	ERROR   LogLevel = "ERROR"
	HISTORY LogLevel = "HISTORY"
	NONE    LogLevel = "NONE"
)

type LogLevel string

type ContactCard struct {
	Name     string
	FullName string
	Number   string
}

type RichLinkPreview struct {
	Title         string `json:"title"`
	Body          string `json:"body,omitempty"`
	MediaURL      string `json:"media_url,omitempty"`
	SourceURL     string `json:"source_url,omitempty"`
	ThumbnailPath string `json:"thumbnail_path,omitempty"`
}

type SendMessageOptions struct {
	To                 string           `json:"to"`
	Message            string           `json:"message"`
	ReplyToMessageID   string           `json:"reply_to_message_id,omitempty"`
	ReplyToParticipant string           `json:"reply_to_participant,omitempty"`
	QuotedText         string           `json:"quoted_text,omitempty"`
	Mentions           []string         `json:"mentions,omitempty"`
	IsForwarded        bool             `json:"is_forwarded,omitempty"`
	ForwardingScore    uint32           `json:"forwarding_score,omitempty"`
	RichLink           *RichLinkPreview `json:"rich_link,omitempty"`
}

type SendFileOptions struct {
	To                 string   `json:"to"`
	FilePath           string   `json:"file_path"`
	Caption            string   `json:"caption,omitempty"`
	Mode               string   `json:"mode,omitempty"` // auto, sticker, voice_note, gif, document
	ViewOnce           bool     `json:"view_once,omitempty"`
	IsAnimated         bool     `json:"is_animated,omitempty"`
	AudioSeconds       uint32   `json:"audio_seconds,omitempty"`
	ReplyToMessageID   string   `json:"reply_to_message_id,omitempty"`
	ReplyToParticipant string   `json:"reply_to_participant,omitempty"`
	QuotedText         string   `json:"quoted_text,omitempty"`
	Mentions           []string `json:"mentions,omitempty"`
}

type WhatsAppNumberCheck struct {
	Query        string `json:"query"`
	IsIn         bool   `json:"is_in"`
	JID          string `json:"jid"`
	VerifiedName string `json:"verified_name,omitempty"`
}

type ProfilePictureResult struct {
	Target string `json:"target"`
	URL    string `json:"url"`
	ID     string `json:"id"`
	Type   string `json:"type"`
	Direct string `json:"direct_path,omitempty"`
}

type UserInfoResult struct {
	JID          string `json:"jid"`
	Status       string `json:"status,omitempty"`
	PictureID    string `json:"picture_id,omitempty"`
	VerifiedName string `json:"verified_name,omitempty"`
	DeviceCount  int    `json:"device_count"`
}

type GroupSummary struct {
	JID              string `json:"jid"`
	Name             string `json:"name"`
	Topic            string `json:"topic,omitempty"`
	ParticipantCount int    `json:"participant_count"`
	IsCommunity      bool   `json:"is_community"`
	IsAnnounce       bool   `json:"is_announce"`
	IsLocked         bool   `json:"is_locked"`
	BotIsAdmin       bool   `json:"bot_is_admin"`
}

type GroupParticipantInfo struct {
	JID          string `json:"jid"`
	PhoneNumber  string `json:"phone_number,omitempty"`
	DisplayName  string `json:"display_name,omitempty"`
	IsAdmin      bool   `json:"is_admin"`
	IsSuperAdmin bool   `json:"is_super_admin"`
}

type GroupDetail struct {
	GroupSummary
	OwnerJID     string                 `json:"owner_jid,omitempty"`
	Participants []GroupParticipantInfo `json:"participants"`
}

type ParticipantUpdateReport struct {
	GroupJID      string   `json:"group_jid"`
	Action        string   `json:"action"`
	Succeeded     []string `json:"succeeded"`
	AlreadyIn     []string `json:"already_in,omitempty"`
	PrivateInvite []string `json:"private_invite,omitempty"`
	Failed        []string `json:"failed,omitempty"`
}

type BotRunner interface {
	Run(ctx context.Context) error
}

type MessageHandler interface {
	HandleMessageEvent(v *events.Message)
}

type GroupEventHandler interface {
	HandleGroupInfoEvent(v *events.GroupInfo)
	HandleJoinedGroupEvent(v *events.JoinedGroup)
}

type AgentResponder interface {
	Reply(ctx context.Context, prompt []openai.ChatCompletionMessage, is_system bool, log_level LogLevel, jid types.JID, routing ...string) (string, error)
}

type WhatsAppClient interface {
	GetContact(ctx context.Context, number string) (types.ContactInfo, error)
	GetAllContacts(ctx context.Context) (map[types.JID]types.ContactInfo, error)
	SendText(ctx context.Context, to string, message *waE2E.Message) error
	SendMessageWithOptions(ctx context.Context, opts SendMessageOptions) (string, error)
	SendFile(ctx context.Context, to string, filePath string, caption string) error
	SendFileWithOptions(ctx context.Context, opts SendFileOptions) (string, error)
	SendContact(ctx context.Context, to string, target ContactCard, context_info *waE2E.ContextInfo) error
	ParseJID(target string) (types.JID, error)
	SendQuoteMessage(ctx context.Context, to, text, quote_msg string) error
	SendReaction(ctx context.Context, chatJID, senderJID, messageID, emoji string, fromMe bool) (string, error)
	EditMessage(ctx context.Context, chatJID, messageID, newText string) (string, error)
	RevokeMessage(ctx context.Context, chatJID, senderJID, messageID string) (string, error)
	SendChatPresence(ctx context.Context, chatJID string, composing bool) error
	SendPoll(ctx context.Context, chatJID, question string, options []string, selectableCount int) (string, error)
	DecryptPollVote(ctx context.Context, vote *events.Message) ([]string, error)
	IsOnWhatsApp(ctx context.Context, numbers []string) ([]WhatsAppNumberCheck, error)
	GetProfilePicture(ctx context.Context, target string, preview bool) (*ProfilePictureResult, error)
	GetUserInfo(ctx context.Context, targets []string) (map[string]UserInfoResult, error)
	DownloadMedia(ctx context.Context, msg whatsmeow.DownloadableMessage) ([]byte, error)
	GetJoinedGroups(ctx context.Context) ([]GroupSummary, error)
	GetGroupInfo(ctx context.Context, groupJID string) (*GroupDetail, error)
	UpdateGroupParticipants(ctx context.Context, groupJID string, targets []string, action string) (*ParticipantUpdateReport, error)
	SetGroupName(ctx context.Context, groupJID, name string) error
	SetGroupTopic(ctx context.Context, groupJID, topic string) error
	SetGroupPhoto(ctx context.Context, groupJID, filePath string) (string, error)
	SetGroupAnnounce(ctx context.Context, groupJID string, announce bool) error
	SetGroupLocked(ctx context.Context, groupJID string, locked bool) error
	GetGroupInviteLink(ctx context.Context, groupJID string, reset bool) (string, error)
	GetGroupInfoFromLink(ctx context.Context, linkOrCode string) (*GroupSummary, error)
	JoinGroupWithLink(ctx context.Context, linkOrCode string) (string, error)
	LeaveGroup(ctx context.Context, groupJID string) error
	BlockContact(ctx context.Context, target string) error
	UnblockContact(ctx context.Context, target string) error
	GetBlocklist(ctx context.Context) ([]string, error)
	MuteChat(ctx context.Context, chatJID string, mute bool, duration time.Duration) error
	DeleteChat(ctx context.Context, chatJID string) error
	SetBotPushName(ctx context.Context, name string) error
	GetSelfJID(ctx context.Context) (types.JID, error)
	// GetAltJID resolves the alternate JID (LID <-> phone-number) for the given
	// JID from the device's mapping store. Used to recognize the bot when a
	// group addresses it in the @lid space instead of @s.whatsapp.net.
	GetAltJID(ctx context.Context, jid types.JID) (types.JID, error)
}

type ChatCompleter interface {
	ChatCompletion(ctx context.Context, messages []openai.ChatCompletionMessage, user_id string, is_system bool, log_level LogLevel, routing ...string) (string, error)
	GetLangSmithRuns(ctx context.Context) ([]LangSmithRunReport, error)
	GetLangSmithSelectRun(ctx context.Context, runID string) (*LangSmithLogReport, error)
	GetAIDataStatus(ctx context.Context) (*AIDataStatus, error)
	InjectAIConversation(ctx context.Context, conversation string, senderNumber string) (bool, error)
	GetAgentScore(ctx context.Context, agentName string, count int) (*AgentScoreReport, error)
	ClearAgentScore(ctx context.Context, agentSpec string) (int, error)
	GetAgentScoreRaw(ctx context.Context, agentSpec string, count int) ([]byte, error)
}

// AgentScoreAverages holds the mean RAGAS Faithfulness and cosine-similarity
// scores across the evaluated logs (nil when no log could be scored), plus the
// aspect pass-rates and the cheap indicators (latency, length, tool calls).
type AgentScoreAverages struct {
	RAGASFaithfulness *float64            `json:"ragas_faithfulness"`
	CosineSimilarity  *float64            `json:"cosine_similarity"`
	Aspects           map[string]*float64 `json:"aspects"`
	LatencyMs         *float64            `json:"latency_ms"`
	ResponseLength    *float64            `json:"response_length"`
	ToolCallCount     *float64            `json:"tool_call_count"`
}

// AgentScoreLog is one evaluated agent response.
type AgentScoreLog struct {
	Timestamp         string          `json:"timestamp"`
	Question          string          `json:"question"`
	Response          string          `json:"response"`
	RAGASFaithfulness *float64        `json:"ragas_faithfulness"`
	CosineSimilarity  *float64        `json:"cosine_similarity"`
	Aspects           map[string]*int `json:"aspects"`
	LatencyMs         *float64        `json:"latency_ms"`
	ResponseLength    *float64        `json:"response_length"`
	ToolCallCount     *float64        `json:"tool_call_count"`
}

// AgentScoreReport is the scoring payload returned by the brain /scoring endpoint.
type AgentScoreReport struct {
	AgentName string             `json:"agent_name"`
	Count     int                `json:"count"`
	Logs      []AgentScoreLog    `json:"logs"`
	Averages  AgentScoreAverages `json:"averages"`
}
