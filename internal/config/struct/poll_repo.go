package cfg_struct

import (
	"crypto/sha256"
	"encoding/hex"
	"fmt"
	"strings"
	"time"

	"github.com/alipbudiman/wa-ai-agent.git/internal/infrastructure/databases"
	"go.mongodb.org/mongo-driver/v2/bson"
)

const POLL_SESSIONS_COLLECTION string = "poll_sessions"

type PollSessionDB struct {
	PollID        string              `bson:"poll_id" json:"poll_id"`
	MessageID     string              `bson:"message_id" json:"message_id"`
	ChatJID       string              `bson:"chat_jid" json:"chat_jid"`
	CreatorJID    string              `bson:"creator_jid" json:"creator_jid"`
	Kind          string              `bson:"kind" json:"kind"` // standard, grill_us, approval
	Question      string              `bson:"question" json:"question"`
	Options       []string            `bson:"options" json:"options"`
	OptionHashes  map[string]string   `bson:"option_hashes" json:"option_hashes"` // sha256 hex -> option text
	Votes         map[string][]string `bson:"votes" json:"votes"`                 // voter_jid -> selected option texts
	Quorum        int                 `bson:"quorum" json:"quorum"`
	Status        string              `bson:"status" json:"status"` // open, approved, rejected, resolved, expired
	WinningOption string              `bson:"winning_option,omitempty" json:"winning_option,omitempty"`
	ActionSummary string              `bson:"action_summary,omitempty" json:"action_summary,omitempty"`
	ApprovedBy    string              `bson:"approved_by,omitempty" json:"approved_by,omitempty"`
	VetoedBy      string              `bson:"vetoed_by,omitempty" json:"vetoed_by,omitempty"`
	AutoApproveAt *time.Time          `bson:"auto_approve_at,omitempty" json:"auto_approve_at,omitempty"`
	DeadlineAt    *time.Time          `bson:"deadline_at,omitempty" json:"deadline_at,omitempty"`
	CreatedAt     time.Time           `bson:"created_at" json:"created_at"`
}

func BuildOptionHashMap(options []string) map[string]string {
	m := make(map[string]string, len(options))
	for _, opt := range options {
		sum := sha256.Sum256([]byte(opt))
		m[hex.EncodeToString(sum[:])] = opt
	}
	return m
}

func CreatePollSession(s PollSessionDB) error {
	if databases.MongoManager == nil {
		return nil
	}
	if s.CreatedAt.IsZero() {
		s.CreatedAt = time.Now().UTC()
	}
	if s.OptionHashes == nil {
		s.OptionHashes = BuildOptionHashMap(s.Options)
	}
	if s.Votes == nil {
		s.Votes = map[string][]string{}
	}
	if s.Status == "" {
		s.Status = "open"
	}
	_, err := databases.MongoManager.InsertOne(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		POLL_SESSIONS_COLLECTION,
		s,
	)
	return err
}

func FindPollByMessageID(messageID string) (*PollSessionDB, error) {
	if databases.MongoManager == nil {
		return nil, fmt.Errorf("db unavailable")
	}
	var out PollSessionDB
	err := databases.MongoManager.FindOne(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		POLL_SESSIONS_COLLECTION,
		bson.M{"message_id": strings.TrimSpace(messageID)},
		&out,
	)
	if err != nil {
		return nil, err
	}
	return &out, nil
}

func FindLatestOpenPollInChat(chatJID string) (*PollSessionDB, error) {
	if databases.MongoManager == nil {
		return nil, fmt.Errorf("db unavailable")
	}
	var all []PollSessionDB
	err := databases.MongoManager.FindAll(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		POLL_SESSIONS_COLLECTION,
		bson.M{"chat_jid": strings.TrimSpace(chatJID), "status": "open"},
		&all,
	)
	if err != nil || len(all) == 0 {
		return nil, fmt.Errorf("no open poll found")
	}
	latest := all[len(all)-1]
	return &latest, nil
}

func UpdatePollSession(pollID string, setFields bson.M) error {
	if databases.MongoManager == nil {
		return nil
	}
	_, err := databases.MongoManager.UpdateOne(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		POLL_SESSIONS_COLLECTION,
		bson.M{"poll_id": strings.TrimSpace(pollID)},
		bson.M{"$set": setFields},
	)
	return err
}
