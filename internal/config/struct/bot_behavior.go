package cfg_struct

import (
	"fmt"
	"strings"

	"github.com/alipbudiman/wa-ai-agent.git/internal/infrastructure/databases"
	"go.mongodb.org/mongo-driver/v2/bson"
)

const (
	BOT_BEHAVIOR_CONFIG_NAME string = "bot_behavior_config"

	ProcessNotifMessage  string = "message"
	ProcessNotifReaction string = "reaction"
	ProcessNotifOff      string = "off"

	ReactionScopeBoth       string = "both"
	ReactionScopeInputOnly  string = "input_only"
	ReactionScopeOutputOnly string = "output_only"

	MediaEngineLocal     string = "local"
	MediaEngineAPI       string = "api"
	MediaEngineTesseract string = "tesseract"

	HITLModeManual string = "manual"
	HITLModeAuto   string = "auto"

	BulkReceiveScopeAll            string = "all"
	BulkReceiveScopeReplyOnly      string = "reply_only"
	BulkReceiveScopeAuthorizedOnly string = "authorized_only"
	DefaultBulkReceiveWindowSec    int    = 7
)

type BotBehaviorConfigDB struct {
	ConfigName                string `bson:"config_name" json:"config_name"`
	ProcessNotificationMode   string `bson:"process_notification_mode" json:"process_notification_mode"`
	AIReactionEnabled         bool   `bson:"ai_reaction_enabled" json:"ai_reaction_enabled"`
	AIReactionProvider        string `bson:"ai_reaction_provider" json:"ai_reaction_provider"`
	AIReactionModel           string `bson:"ai_reaction_model" json:"ai_reaction_model"`
	AIReactionScope           string `bson:"ai_reaction_scope" json:"ai_reaction_scope"`
	StickerFeatureEnabled     bool   `bson:"sticker_feature_enabled" json:"sticker_feature_enabled"`
	GifFeatureEnabled         bool   `bson:"gif_feature_enabled" json:"gif_feature_enabled"`
	ViewOnceFeatureEnabled    bool   `bson:"view_once_feature_enabled" json:"view_once_feature_enabled"`
	STTMode                   string `bson:"stt_mode" json:"stt_mode"`
	OCRVisionMode             string `bson:"ocr_vision_mode" json:"ocr_vision_mode"`
	AntiUnsendMediaTTLDays    int    `bson:"anti_unsend_media_ttl_days" json:"anti_unsend_media_ttl_days"`
	GroupMemoryTTLDays        int    `bson:"group_memory_ttl_days" json:"group_memory_ttl_days"`
	PollDefaultTimeoutMinutes int    `bson:"poll_default_timeout_minutes" json:"poll_default_timeout_minutes"`
	DefaultGroupMemberHITL    string `bson:"default_group_member_hitl" json:"default_group_member_hitl"`
	DefaultGroupSettingsHITL  string `bson:"default_group_settings_hitl" json:"default_group_settings_hitl"`
	BulkReceiveEnabled        bool   `bson:"bulk_receive_enabled" json:"bulk_receive_enabled"`
	BulkReceiveWindowSeconds  int    `bson:"bulk_receive_window_seconds" json:"bulk_receive_window_seconds"`
	BulkReceiveScope          string `bson:"bulk_receive_scope" json:"bulk_receive_scope"`
}

func DefaultBotBehaviorConfig() BotBehaviorConfigDB {
	return BotBehaviorConfigDB{
		ConfigName:                BOT_BEHAVIOR_CONFIG_NAME,
		ProcessNotificationMode:   ProcessNotifMessage,
		AIReactionEnabled:         false,
		AIReactionProvider:        "default",
		AIReactionModel:           "default",
		AIReactionScope:           ReactionScopeBoth,
		StickerFeatureEnabled:     false,
		GifFeatureEnabled:         false,
		ViewOnceFeatureEnabled:    false,
		STTMode:                   MediaEngineLocal,
		OCRVisionMode:             MediaEngineLocal,
		AntiUnsendMediaTTLDays:    7,
		GroupMemoryTTLDays:        30,
		PollDefaultTimeoutMinutes: 5,
		DefaultGroupMemberHITL:    HITLModeManual,
		DefaultGroupSettingsHITL:  HITLModeManual,
		BulkReceiveEnabled:        true,
		BulkReceiveWindowSeconds:  DefaultBulkReceiveWindowSec,
		BulkReceiveScope:          BulkReceiveScopeAll,
	}
}

func NormalizeBotBehaviorConfig(cfg BotBehaviorConfigDB) BotBehaviorConfigDB {
	def := DefaultBotBehaviorConfig()
	cfg.ConfigName = BOT_BEHAVIOR_CONFIG_NAME

	switch strings.ToLower(strings.TrimSpace(cfg.ProcessNotificationMode)) {
	case ProcessNotifMessage, ProcessNotifReaction, ProcessNotifOff:
		cfg.ProcessNotificationMode = strings.ToLower(strings.TrimSpace(cfg.ProcessNotificationMode))
	default:
		cfg.ProcessNotificationMode = def.ProcessNotificationMode
	}

	if strings.TrimSpace(cfg.AIReactionProvider) == "" {
		cfg.AIReactionProvider = def.AIReactionProvider
	} else {
		cfg.AIReactionProvider = strings.ToLower(strings.TrimSpace(cfg.AIReactionProvider))
	}

	if strings.TrimSpace(cfg.AIReactionModel) == "" {
		cfg.AIReactionModel = def.AIReactionModel
	} else {
		cfg.AIReactionModel = strings.TrimSpace(cfg.AIReactionModel)
	}

	switch strings.ToLower(strings.TrimSpace(cfg.AIReactionScope)) {
	case ReactionScopeBoth, ReactionScopeInputOnly, ReactionScopeOutputOnly:
		cfg.AIReactionScope = strings.ToLower(strings.TrimSpace(cfg.AIReactionScope))
	default:
		cfg.AIReactionScope = def.AIReactionScope
	}

	switch strings.ToLower(strings.TrimSpace(cfg.STTMode)) {
	case MediaEngineLocal, MediaEngineAPI:
		cfg.STTMode = strings.ToLower(strings.TrimSpace(cfg.STTMode))
	default:
		cfg.STTMode = def.STTMode
	}

	switch strings.ToLower(strings.TrimSpace(cfg.OCRVisionMode)) {
	case MediaEngineLocal, MediaEngineAPI, MediaEngineTesseract:
		cfg.OCRVisionMode = strings.ToLower(strings.TrimSpace(cfg.OCRVisionMode))
	default:
		cfg.OCRVisionMode = def.OCRVisionMode
	}

	if cfg.AntiUnsendMediaTTLDays <= 0 || cfg.AntiUnsendMediaTTLDays > 365 {
		cfg.AntiUnsendMediaTTLDays = def.AntiUnsendMediaTTLDays
	}
	if cfg.GroupMemoryTTLDays <= 0 || cfg.GroupMemoryTTLDays > 365 {
		cfg.GroupMemoryTTLDays = def.GroupMemoryTTLDays
	}
	if cfg.PollDefaultTimeoutMinutes <= 0 || cfg.PollDefaultTimeoutMinutes > 1440 {
		cfg.PollDefaultTimeoutMinutes = def.PollDefaultTimeoutMinutes
	}

	switch strings.ToLower(strings.TrimSpace(cfg.DefaultGroupMemberHITL)) {
	case HITLModeManual, HITLModeAuto:
		cfg.DefaultGroupMemberHITL = strings.ToLower(strings.TrimSpace(cfg.DefaultGroupMemberHITL))
	default:
		cfg.DefaultGroupMemberHITL = def.DefaultGroupMemberHITL
	}

	switch strings.ToLower(strings.TrimSpace(cfg.DefaultGroupSettingsHITL)) {
	case HITLModeManual, HITLModeAuto:
		cfg.DefaultGroupSettingsHITL = strings.ToLower(strings.TrimSpace(cfg.DefaultGroupSettingsHITL))
	default:
		cfg.DefaultGroupSettingsHITL = def.DefaultGroupSettingsHITL
	}

	if cfg.BulkReceiveWindowSeconds <= 0 || cfg.BulkReceiveWindowSeconds > 30 {
		cfg.BulkReceiveWindowSeconds = def.BulkReceiveWindowSeconds
	}
	switch strings.ToLower(strings.TrimSpace(cfg.BulkReceiveScope)) {
	case BulkReceiveScopeAll, BulkReceiveScopeReplyOnly, BulkReceiveScopeAuthorizedOnly:
		cfg.BulkReceiveScope = strings.ToLower(strings.TrimSpace(cfg.BulkReceiveScope))
	default:
		cfg.BulkReceiveScope = def.BulkReceiveScope
	}

	return cfg
}

func GetBotBehaviorConfig() BotBehaviorConfigDB {
	def := DefaultBotBehaviorConfig()
	if databases.MongoManager == nil {
		return def
	}

	var cfg BotBehaviorConfigDB
	err := databases.MongoManager.FindOne(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		BOT_CONFIG_COLLECTION_NAME,
		bson.M{"config_name": BOT_BEHAVIOR_CONFIG_NAME},
		&cfg,
	)
	if err != nil {
		if err == databases.ErrDocumentNotFound {
			_, _ = databases.MongoManager.InsertOne(
				Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
				Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
				BOT_CONFIG_COLLECTION_NAME,
				def,
			)
		}
		return def
	}
	// Seamless migration for legacy docs saved before bulk_receive fields existed:
	// when both window and scope are zero/empty, enable bulk receive by default.
	if cfg.BulkReceiveWindowSeconds == 0 && strings.TrimSpace(cfg.BulkReceiveScope) == "" {
		cfg.BulkReceiveEnabled = def.BulkReceiveEnabled
		cfg.BulkReceiveWindowSeconds = def.BulkReceiveWindowSeconds
		cfg.BulkReceiveScope = def.BulkReceiveScope
	}
	return NormalizeBotBehaviorConfig(cfg)
}

func UpdateBotBehaviorConfig(cfg BotBehaviorConfigDB) (BotBehaviorConfigDB, error) {
	normalized := NormalizeBotBehaviorConfig(cfg)
	if databases.MongoManager == nil {
		return normalized, fmt.Errorf("mongodb manager is not initialized")
	}

	alias := Env("MONGODB_DB_ALIAS", "wa_ai_agent")
	dbName := Env("MONGODB_DB_NAME", "wa_ai_agent_db")
	filter := bson.M{"config_name": BOT_BEHAVIOR_CONFIG_NAME}

	updateFields := bson.M{
		"config_name":                  normalized.ConfigName,
		"process_notification_mode":    normalized.ProcessNotificationMode,
		"ai_reaction_enabled":          normalized.AIReactionEnabled,
		"ai_reaction_provider":         normalized.AIReactionProvider,
		"ai_reaction_model":            normalized.AIReactionModel,
		"ai_reaction_scope":            normalized.AIReactionScope,
		"sticker_feature_enabled":      normalized.StickerFeatureEnabled,
		"gif_feature_enabled":          normalized.GifFeatureEnabled,
		"view_once_feature_enabled":    normalized.ViewOnceFeatureEnabled,
		"stt_mode":                     normalized.STTMode,
		"ocr_vision_mode":              normalized.OCRVisionMode,
		"anti_unsend_media_ttl_days":   normalized.AntiUnsendMediaTTLDays,
		"group_memory_ttl_days":        normalized.GroupMemoryTTLDays,
		"poll_default_timeout_minutes": normalized.PollDefaultTimeoutMinutes,
		"default_group_member_hitl":    normalized.DefaultGroupMemberHITL,
		"default_group_settings_hitl":  normalized.DefaultGroupSettingsHITL,
		"bulk_receive_enabled":         normalized.BulkReceiveEnabled,
		"bulk_receive_window_seconds":  normalized.BulkReceiveWindowSeconds,
		"bulk_receive_scope":           normalized.BulkReceiveScope,
	}

	res, err := databases.MongoManager.UpdateOne(alias, dbName, BOT_CONFIG_COLLECTION_NAME, filter, bson.M{"$set": updateFields})
	if err != nil {
		return normalized, err
	}
	if res.MatchedCount == 0 {
		if _, insErr := databases.MongoManager.InsertOne(alias, dbName, BOT_CONFIG_COLLECTION_NAME, normalized); insErr != nil {
			return normalized, insErr
		}
	}
	return normalized, nil
}
