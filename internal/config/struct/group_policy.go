package cfg_struct

import (
	"fmt"
	"strings"
	"time"

	"github.com/alipbudiman/wa-ai-agent.git/internal/infrastructure/databases"
	"go.mongodb.org/mongo-driver/v2/bson"
)

const (
	GROUP_POLICIES_COLLECTION_NAME string = "group_policies"
)

type GroupTimeoutEntry struct {
	UserJID   string `bson:"user_jid" json:"user_jid"`
	ExpiresAt int64  `bson:"expires_at" json:"expires_at"`
	Reason    string `bson:"reason,omitempty" json:"reason,omitempty"`
}

type GroupPolicyDB struct {
	GroupJID                string              `bson:"group_jid" json:"group_jid"`
	GroupEventMemoryEnabled bool                `bson:"group_event_memory_enabled" json:"group_event_memory_enabled"`
	AntiUnsendEnabled       bool                `bson:"anti_unsend_enabled" json:"anti_unsend_enabled"`
	AntiLinkEnabled         bool                `bson:"anti_link_enabled" json:"anti_link_enabled"`
	WelcomeMsgEnabled       bool                `bson:"welcome_msg_enabled" json:"welcome_msg_enabled"`
	WelcomeTemplate         string              `bson:"welcome_template" json:"welcome_template"`
	LeaveMsgEnabled         bool                `bson:"leave_msg_enabled" json:"leave_msg_enabled"`
	LeaveTemplate           string              `bson:"leave_template" json:"leave_template"`
	MemberManagementHITL    string              `bson:"member_management_hitl" json:"member_management_hitl"` // "" | "manual" | "auto"
	GroupSettingsHITL       string              `bson:"group_settings_hitl" json:"group_settings_hitl"`       // "" | "manual" | "auto"
	Timeouts                []GroupTimeoutEntry `bson:"timeouts" json:"timeouts"`
}

func DefaultGroupPolicy(groupJID string) GroupPolicyDB {
	return GroupPolicyDB{
		GroupJID:                strings.TrimSpace(groupJID),
		GroupEventMemoryEnabled: false,
		AntiUnsendEnabled:       false,
		AntiLinkEnabled:         false,
		WelcomeMsgEnabled:       false,
		WelcomeTemplate:         "Selamat datang {{user}} di {{group}}!",
		LeaveMsgEnabled:         false,
		LeaveTemplate:           "Sampai jumpa {{user}} dari {{group}}.",
		MemberManagementHITL:    "",
		GroupSettingsHITL:       "",
		Timeouts:                []GroupTimeoutEntry{},
	}
}

func NormalizeGroupPolicy(p GroupPolicyDB) GroupPolicyDB {
	def := DefaultGroupPolicy(p.GroupJID)
	p.GroupJID = strings.TrimSpace(p.GroupJID)
	if strings.TrimSpace(p.WelcomeTemplate) == "" {
		p.WelcomeTemplate = def.WelcomeTemplate
	}
	if strings.TrimSpace(p.LeaveTemplate) == "" {
		p.LeaveTemplate = def.LeaveTemplate
	}
	switch strings.ToLower(strings.TrimSpace(p.MemberManagementHITL)) {
	case HITLModeManual, HITLModeAuto, "":
		p.MemberManagementHITL = strings.ToLower(strings.TrimSpace(p.MemberManagementHITL))
	default:
		p.MemberManagementHITL = ""
	}
	switch strings.ToLower(strings.TrimSpace(p.GroupSettingsHITL)) {
	case HITLModeManual, HITLModeAuto, "":
		p.GroupSettingsHITL = strings.ToLower(strings.TrimSpace(p.GroupSettingsHITL))
	default:
		p.GroupSettingsHITL = ""
	}
	now := time.Now().Unix()
	activeTimeouts := make([]GroupTimeoutEntry, 0, len(p.Timeouts))
	for _, entry := range p.Timeouts {
		if strings.TrimSpace(entry.UserJID) != "" && entry.ExpiresAt > now {
			activeTimeouts = append(activeTimeouts, entry)
		}
	}
	p.Timeouts = activeTimeouts
	return p
}

func (p GroupPolicyDB) EffectiveMemberHITL() string {
	if p.MemberManagementHITL == HITLModeAuto || p.MemberManagementHITL == HITLModeManual {
		return p.MemberManagementHITL
	}
	return GetBotBehaviorConfig().DefaultGroupMemberHITL
}

func (p GroupPolicyDB) EffectiveSettingsHITL() string {
	if p.GroupSettingsHITL == HITLModeAuto || p.GroupSettingsHITL == HITLModeManual {
		return p.GroupSettingsHITL
	}
	return GetBotBehaviorConfig().DefaultGroupSettingsHITL
}

func GetGroupPolicy(groupJID string) GroupPolicyDB {
	groupJID = strings.TrimSpace(groupJID)
	def := DefaultGroupPolicy(groupJID)
	if groupJID == "" || databases.MongoManager == nil {
		return def
	}

	var policy GroupPolicyDB
	err := databases.MongoManager.FindOne(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		GROUP_POLICIES_COLLECTION_NAME,
		bson.M{"group_jid": groupJID},
		&policy,
	)
	if err != nil {
		return def
	}
	return NormalizeGroupPolicy(policy)
}

func UpsertGroupPolicy(policy GroupPolicyDB) (GroupPolicyDB, error) {
	normalized := NormalizeGroupPolicy(policy)
	if normalized.GroupJID == "" {
		return normalized, fmt.Errorf("group_jid is required")
	}
	if databases.MongoManager == nil {
		return normalized, fmt.Errorf("mongodb manager is not initialized")
	}

	alias := Env("MONGODB_DB_ALIAS", "wa_ai_agent")
	dbName := Env("MONGODB_DB_NAME", "wa_ai_agent_db")
	filter := bson.M{"group_jid": normalized.GroupJID}

	res, err := databases.MongoManager.UpdateOne(alias, dbName, GROUP_POLICIES_COLLECTION_NAME, filter, bson.M{"$set": normalized})
	if err != nil {
		return normalized, err
	}
	if res.MatchedCount == 0 {
		if _, insErr := databases.MongoManager.InsertOne(alias, dbName, GROUP_POLICIES_COLLECTION_NAME, normalized); insErr != nil {
			return normalized, insErr
		}
	}
	return normalized, nil
}

func IsUserTimedOutInGroup(groupJID, userJID string) (bool, int64) {
	policy := GetGroupPolicy(groupJID)
	now := time.Now().Unix()
	userKey := strings.Split(strings.TrimSpace(userJID), "@")[0]
	for _, entry := range policy.Timeouts {
		entryKey := strings.Split(strings.TrimSpace(entry.UserJID), "@")[0]
		if entry.ExpiresAt > now && (strings.EqualFold(entry.UserJID, userJID) || (userKey != "" && entryKey == userKey)) {
			return true, entry.ExpiresAt - now
		}
	}
	return false, 0
}

func ParseNaturalDuration(raw string) (time.Duration, error) {
	s := strings.ToLower(strings.TrimSpace(raw))
	if s == "" {
		return 0, fmt.Errorf("empty duration")
	}
	if strings.HasSuffix(s, "mo") {
		var val int
		if _, err := fmt.Sscanf(strings.TrimSuffix(s, "mo"), "%d", &val); err != nil || val <= 0 {
			return 0, fmt.Errorf("invalid month duration: %s", raw)
		}
		return time.Duration(val) * 30 * 24 * time.Hour, nil
	}
	if strings.HasSuffix(s, "w") {
		var val int
		if _, err := fmt.Sscanf(strings.TrimSuffix(s, "w"), "%d", &val); err != nil || val <= 0 {
			return 0, fmt.Errorf("invalid week duration: %s", raw)
		}
		return time.Duration(val) * 7 * 24 * time.Hour, nil
	}
	if strings.HasSuffix(s, "d") {
		var val int
		if _, err := fmt.Sscanf(strings.TrimSuffix(s, "d"), "%d", &val); err != nil || val <= 0 {
			return 0, fmt.Errorf("invalid day duration: %s", raw)
		}
		return time.Duration(val) * 24 * time.Hour, nil
	}
	if strings.HasSuffix(s, "h") || strings.HasSuffix(s, "m") || strings.HasSuffix(s, "s") {
		d, err := time.ParseDuration(s)
		if err != nil || d <= 0 {
			return 0, fmt.Errorf("invalid duration: %s", raw)
		}
		return d, nil
	}
	// Bare integer -> seconds
	var secs int
	if _, err := fmt.Sscanf(s, "%d", &secs); err != nil || secs <= 0 {
		return 0, fmt.Errorf("invalid duration format: %s (use e.g. 30s, 5m, 3h, 1d, 1w, 1mo)", raw)
	}
	return time.Duration(secs) * time.Second, nil
}
