package cfg_struct

import (
	"strings"
	"time"

	"github.com/alipbudiman/wa-ai-agent.git/internal/infrastructure/databases"
	"go.mongodb.org/mongo-driver/v2/bson"
)

const (
	GROUP_EVENT_MEMORY_COLLECTION string = "group_event_memory"
	ANTI_UNSEND_COLLECTION        string = "anti_unsend_messages"
)

type GroupEventRecord struct {
	GroupJID    string    `bson:"group_jid" json:"group_jid"`
	GroupName   string    `bson:"group_name,omitempty" json:"group_name,omitempty"`
	EventType   string    `bson:"event_type" json:"event_type"`
	ActorJID    string    `bson:"actor_jid,omitempty" json:"actor_jid,omitempty"`
	TargetJIDs  []string  `bson:"target_jids,omitempty" json:"target_jids,omitempty"`
	OldValue    string    `bson:"old_value,omitempty" json:"old_value,omitempty"`
	NewValue    string    `bson:"new_value,omitempty" json:"new_value,omitempty"`
	SummaryText string    `bson:"summary_text" json:"summary_text"`
	CreatedAt   time.Time `bson:"created_at" json:"created_at"`
	ExpiresAt   time.Time `bson:"expires_at" json:"expires_at"`
}

type AntiUnsendRecord struct {
	GroupJID       string     `bson:"group_jid" json:"group_jid"`
	MessageID      string     `bson:"message_id" json:"message_id"`
	SenderJID      string     `bson:"sender_jid" json:"sender_jid"`
	MsgType        string     `bson:"msg_type" json:"msg_type"` // text, image, video, audio, document, sticker
	TextOrCaption  string     `bson:"text_or_caption,omitempty" json:"text_or_caption,omitempty"`
	MediaPath      string     `bson:"media_path,omitempty" json:"media_path,omitempty"`
	MimeType       string     `bson:"mime_type,omitempty" json:"mime_type,omitempty"`
	IsRevoked      bool       `bson:"is_revoked" json:"is_revoked"`
	RevokedBy      string     `bson:"revoked_by,omitempty" json:"revoked_by,omitempty"`
	RevokedAt      *time.Time `bson:"revoked_at,omitempty" json:"revoked_at,omitempty"`
	CreatedAt      time.Time  `bson:"created_at" json:"created_at"`
	MediaExpiresAt *time.Time `bson:"media_expires_at,omitempty" json:"media_expires_at,omitempty"`
	ExpiresAt      time.Time  `bson:"expires_at" json:"expires_at"`
}

func InsertGroupEvent(rec GroupEventRecord) error {
	if databases.MongoManager == nil || strings.TrimSpace(rec.GroupJID) == "" {
		return nil
	}
	now := time.Now().UTC()
	if rec.CreatedAt.IsZero() {
		rec.CreatedAt = now
	}
	if rec.ExpiresAt.IsZero() {
		ttlDays := GetBotBehaviorConfig().GroupMemoryTTLDays
		if ttlDays <= 0 {
			ttlDays = 30
		}
		rec.ExpiresAt = now.Add(time.Duration(ttlDays) * 24 * time.Hour)
	}
	_, err := databases.MongoManager.InsertOne(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		GROUP_EVENT_MEMORY_COLLECTION,
		rec,
	)
	return err
}

func ListRecentGroupEvents(groupJID string, limit int) ([]GroupEventRecord, error) {
	if databases.MongoManager == nil {
		return []GroupEventRecord{}, nil
	}
	if limit <= 0 || limit > 50 {
		limit = 15
	}
	var all []GroupEventRecord
	err := databases.MongoManager.FindAll(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		GROUP_EVENT_MEMORY_COLLECTION,
		bson.M{"group_jid": strings.TrimSpace(groupJID)},
		&all,
	)
	if err != nil {
		return nil, err
	}
	if len(all) > limit {
		all = all[len(all)-limit:]
	}
	return all, nil
}

func RecordAntiUnsendSnapshot(rec AntiUnsendRecord) error {
	if databases.MongoManager == nil || strings.TrimSpace(rec.GroupJID) == "" || strings.TrimSpace(rec.MessageID) == "" {
		return nil
	}
	now := time.Now().UTC()
	cfg := GetBotBehaviorConfig()
	if rec.CreatedAt.IsZero() {
		rec.CreatedAt = now
	}
	if rec.ExpiresAt.IsZero() {
		ttlDays := cfg.GroupMemoryTTLDays
		if ttlDays <= 0 {
			ttlDays = 30
		}
		rec.ExpiresAt = now.Add(time.Duration(ttlDays) * 24 * time.Hour)
	}
	if rec.MediaPath != "" && rec.MediaExpiresAt == nil {
		mediaDays := cfg.AntiUnsendMediaTTLDays
		if mediaDays <= 0 {
			mediaDays = 7
		}
		exp := now.Add(time.Duration(mediaDays) * 24 * time.Hour)
		rec.MediaExpiresAt = &exp
	}
	_, err := databases.MongoManager.InsertOne(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		ANTI_UNSEND_COLLECTION,
		rec,
	)
	return err
}

func MarkAntiUnsendRevoked(groupJID, messageID, revokedBy string) (*AntiUnsendRecord, error) {
	if databases.MongoManager == nil {
		return nil, nil
	}
	alias := Env("MONGODB_DB_ALIAS", "wa_ai_agent")
	dbName := Env("MONGODB_DB_NAME", "wa_ai_agent_db")
	filter := bson.M{
		"group_jid":  strings.TrimSpace(groupJID),
		"message_id": strings.TrimSpace(messageID),
	}
	var rec AntiUnsendRecord
	if err := databases.MongoManager.FindOne(alias, dbName, ANTI_UNSEND_COLLECTION, filter, &rec); err != nil {
		return nil, err
	}
	now := time.Now().UTC()
	rec.IsRevoked = true
	rec.RevokedBy = strings.TrimSpace(revokedBy)
	rec.RevokedAt = &now
	_, err := databases.MongoManager.UpdateOne(alias, dbName, ANTI_UNSEND_COLLECTION, filter, bson.M{
		"$set": bson.M{
			"is_revoked": true,
			"revoked_by": rec.RevokedBy,
			"revoked_at": now,
		},
	})
	return &rec, err
}

func ListRevokedMessages(groupJID string, limit int) ([]AntiUnsendRecord, error) {
	if databases.MongoManager == nil {
		return []AntiUnsendRecord{}, nil
	}
	if limit <= 0 || limit > 50 {
		limit = 15
	}
	var all []AntiUnsendRecord
	err := databases.MongoManager.FindAll(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		ANTI_UNSEND_COLLECTION,
		bson.M{"group_jid": strings.TrimSpace(groupJID), "is_revoked": true},
		&all,
	)
	if err != nil {
		return nil, err
	}
	if len(all) > limit {
		all = all[len(all)-limit:]
	}
	return all, nil
}
