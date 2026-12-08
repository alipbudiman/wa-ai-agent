package cfg_struct

import (
	"fmt"
	"strings"
	"time"
	"unicode"

	"github.com/alipbudiman/wa-ai-agent.git/internal/infrastructure/databases"
	"go.mongodb.org/mongo-driver/v2/bson"
	"go.mongodb.org/mongo-driver/v2/mongo/options"
)

const (
	PeerRelaySessionsCollection = "peer_relay_sessions"
	DefaultPeerRelayTTL         = 72 * time.Hour
	MaxPeerRelayTurns           = 20
)

type PeerRelayTurn struct {
	Direction string    `bson:"direction" json:"direction"` // "outbound_to_receiver" | "inbound_from_receiver"
	ActorJID  string    `bson:"actor_jid" json:"actor_jid"`
	Message   string    `bson:"message" json:"message"`
	CreatedAt time.Time `bson:"created_at" json:"created_at"`
}

// PeerRelaySession tracks a peer-to-peer conversation link between an authorized
// requester (who asked the AI agent to message someone) and a target receiver.
// Unlike Reply Agent escalation (which broadcasts to Reply Admin Dashboard),
// replies from Receiver are proactively reported ONLY back to RequesterChatJID,
// and remain active by default even when auto-reply-config is turned OFF.
type PeerRelaySession struct {
	SessionID          string          `bson:"session_id" json:"session_id"`
	RequesterChatJID   string          `bson:"requester_chat_jid" json:"requester_chat_jid"`
	RequesterSenderJID string          `bson:"requester_sender_jid" json:"requester_sender_jid"`
	RequesterName      string          `bson:"requester_name,omitempty" json:"requester_name,omitempty"`
	ReceiverJID        string          `bson:"receiver_jid" json:"receiver_jid"`
	ReceiverPhoneKey   string          `bson:"receiver_phone_key" json:"receiver_phone_key"`
	ReceiverName       string          `bson:"receiver_name,omitempty" json:"receiver_name,omitempty"`
	OriginalMessage    string          `bson:"original_message" json:"original_message"`
	OutboundMessageID  string          `bson:"outbound_message_id,omitempty" json:"outbound_message_id,omitempty"`
	Status             string          `bson:"status" json:"status"` // "active" | "closed"
	AutoRelayEnabled   bool            `bson:"auto_relay_enabled" json:"auto_relay_enabled"`
	ReplyCount         int             `bson:"reply_count" json:"reply_count"`
	LastReplyText      string          `bson:"last_reply_text,omitempty" json:"last_reply_text,omitempty"`
	LastReplyAt        time.Time       `bson:"last_reply_at,omitempty" json:"last_reply_at,omitempty"`
	Turns              []PeerRelayTurn `bson:"turns,omitempty" json:"turns,omitempty"`
	Workflow           bson.M          `bson:"workflow,omitempty" json:"workflow,omitempty"`
	CreatedAt          time.Time       `bson:"created_at" json:"created_at"`
	UpdatedAt          time.Time       `bson:"updated_at" json:"updated_at"`
	ExpiresAt          time.Time       `bson:"expires_at" json:"expires_at"`
}

// NormalizePhoneKey extracts canonical phone digits (Indonesian 08 -> 628) from a JID or raw phone string.
func NormalizePhoneKey(raw string) string {
	s := strings.TrimSpace(raw)
	if s == "" {
		return ""
	}
	if idx := strings.Index(s, "@"); idx >= 0 {
		s = s[:idx]
	}
	if idx := strings.Index(s, ":"); idx >= 0 {
		s = s[:idx]
	}
	var digits strings.Builder
	for _, r := range s {
		if unicode.IsDigit(r) {
			digits.WriteRune(r)
		}
	}
	d := digits.String()
	if len(d) >= 6 && strings.HasPrefix(d, "0") {
		return "62" + d[1:]
	}
	return d
}

// UpsertPeerRelaySession opens or refreshes an active peer-to-peer relay between requester and receiver.
func UpsertPeerRelaySession(session PeerRelaySession) (*PeerRelaySession, error) {
	if databases.MongoManager == nil {
		return nil, fmt.Errorf("mongodb manager unavailable")
	}
	now := time.Now().UTC()
	session.RequesterChatJID = strings.TrimSpace(session.RequesterChatJID)
	session.RequesterSenderJID = strings.TrimSpace(session.RequesterSenderJID)
	session.ReceiverJID = strings.TrimSpace(session.ReceiverJID)
	if session.RequesterChatJID == "" || session.ReceiverJID == "" {
		return nil, fmt.Errorf("requester_chat_jid and receiver_jid are required")
	}
	if session.RequesterSenderJID == "" {
		session.RequesterSenderJID = session.RequesterChatJID
	}
	if session.ReceiverPhoneKey == "" {
		session.ReceiverPhoneKey = NormalizePhoneKey(session.ReceiverJID)
	}

	// Do not create a self-relay when sender == receiver.
	reqKey := NormalizePhoneKey(session.RequesterSenderJID)
	if strings.EqualFold(session.RequesterChatJID, session.ReceiverJID) ||
		strings.EqualFold(session.RequesterSenderJID, session.ReceiverJID) ||
		(reqKey != "" && reqKey == session.ReceiverPhoneKey && !strings.HasSuffix(session.ReceiverJID, "@g.us")) {
		return nil, nil
	}

	// Reuse existing active session for the same (requester_chat_jid, receiver) pair if present.
	matchReceiver := bson.A{bson.M{"receiver_jid": session.ReceiverJID}}
	if session.ReceiverPhoneKey != "" {
		matchReceiver = append(matchReceiver, bson.M{"receiver_phone_key": session.ReceiverPhoneKey})
	}
	filter := bson.M{
		"requester_chat_jid": session.RequesterChatJID,
		"status":             "active",
		"$or":                matchReceiver,
	}

	var existing PeerRelaySession
	err := databases.MongoManager.FindOne(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		PeerRelaySessionsCollection,
		filter,
		&existing,
	)

	turn := PeerRelayTurn{
		Direction: "outbound_to_receiver",
		ActorJID:  session.RequesterSenderJID,
		Message:   strings.TrimSpace(session.OriginalMessage),
		CreatedAt: now,
	}

	if err == nil && existing.SessionID != "" {
		existing.ReceiverJID = session.ReceiverJID
		if session.ReceiverPhoneKey != "" {
			existing.ReceiverPhoneKey = session.ReceiverPhoneKey
		}
		if session.ReceiverName != "" {
			existing.ReceiverName = session.ReceiverName
		}
		if session.RequesterName != "" {
			existing.RequesterName = session.RequesterName
		}
		if session.OriginalMessage != "" {
			existing.OriginalMessage = session.OriginalMessage
		}
		if session.OutboundMessageID != "" {
			existing.OutboundMessageID = session.OutboundMessageID
		}
		if len(session.Workflow) > 0 {
			existing.Workflow = session.Workflow
		}
		existing.AutoRelayEnabled = true
		existing.Status = "active"
		existing.UpdatedAt = now
		existing.ExpiresAt = now.Add(DefaultPeerRelayTTL)
		existing.Turns = append(existing.Turns, turn)
		if len(existing.Turns) > MaxPeerRelayTurns {
			existing.Turns = existing.Turns[len(existing.Turns)-MaxPeerRelayTurns:]
		}
		_, uErr := databases.MongoManager.UpdateOne(
			Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
			Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
			PeerRelaySessionsCollection,
			bson.M{"session_id": existing.SessionID},
			bson.M{"$set": existing},
		)
		return &existing, uErr
	}

	if session.SessionID == "" {
		session.SessionID = fmt.Sprintf("relay_%d", now.UnixNano())
	}
	session.Status = "active"
	session.AutoRelayEnabled = true
	session.CreatedAt = now
	session.UpdatedAt = now
	session.ExpiresAt = now.Add(DefaultPeerRelayTTL)
	session.Turns = []PeerRelayTurn{turn}

	_, insErr := databases.MongoManager.InsertOne(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		PeerRelaySessionsCollection,
		session,
	)
	if insErr != nil {
		return nil, insErr
	}
	return &session, nil
}

// FindActivePeerRelaysByReceiver returns active, non-expired relay sessions where the incoming
// sender (by JID, normalized phone key, or quoted outbound message ID) matches the target receiver.
func FindActivePeerRelaysByReceiver(chatJID, senderJID, senderPhoneKey, quotedMsgID string) ([]PeerRelaySession, error) {
	if databases.MongoManager == nil {
		return nil, nil
	}
	orConds := bson.A{}
	if strings.TrimSpace(senderJID) != "" {
		orConds = append(orConds, bson.M{"receiver_jid": strings.TrimSpace(senderJID)})
	}
	if strings.TrimSpace(chatJID) != "" && !strings.EqualFold(chatJID, senderJID) {
		orConds = append(orConds, bson.M{"receiver_jid": strings.TrimSpace(chatJID)})
	}
	if strings.TrimSpace(senderPhoneKey) != "" {
		orConds = append(orConds, bson.M{"receiver_phone_key": strings.TrimSpace(senderPhoneKey)})
	}
	if strings.TrimSpace(quotedMsgID) != "" {
		orConds = append(orConds, bson.M{"outbound_message_id": strings.TrimSpace(quotedMsgID)})
	}
	if len(orConds) == 0 {
		return nil, nil
	}

	now := time.Now().UTC()
	filter := bson.M{
		"status":             "active",
		"auto_relay_enabled": true,
		"expires_at":         bson.M{"$gt": now},
		"$or":                orConds,
	}
	var sessions []PeerRelaySession
	err := databases.MongoManager.FindAll(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		PeerRelaySessionsCollection,
		filter,
		&sessions,
		options.Find().SetSort(bson.D{{Key: "updated_at", Value: -1}}).SetLimit(5),
	)
	if err != nil {
		return nil, err
	}
	return sessions, nil
}

// SessionHasActiveWorkflow reports whether a peer relay session has an active
// autonomous data-gathering / follow-up workflow harness attached.
func SessionHasActiveWorkflow(sess PeerRelaySession) bool {
	if len(sess.Workflow) == 0 {
		return false
	}
	enabled, _ := sess.Workflow["enabled"].(bool)
	if !enabled {
		return false
	}
	status, _ := sess.Workflow["status"].(string)
	switch strings.ToLower(strings.TrimSpace(status)) {
	case "", "awaiting_reply", "clarifying":
		return true
	default:
		return false
	}
}

// RecordPeerRelayReply appends a reply from the receiver and extends session TTL.
func RecordPeerRelayReply(sessionID, actorJID, replyText string) (*PeerRelaySession, error) {
	if databases.MongoManager == nil {
		return nil, fmt.Errorf("mongodb manager unavailable")
	}
	var sess PeerRelaySession
	if err := databases.MongoManager.FindOne(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		PeerRelaySessionsCollection,
		bson.M{"session_id": sessionID},
		&sess,
	); err != nil {
		return nil, err
	}
	now := time.Now().UTC()
	sess.ReplyCount++
	sess.LastReplyText = strings.TrimSpace(replyText)
	sess.LastReplyAt = now
	sess.UpdatedAt = now
	sess.ExpiresAt = now.Add(DefaultPeerRelayTTL)
	sess.Turns = append(sess.Turns, PeerRelayTurn{
		Direction: "inbound_from_receiver",
		ActorJID:  strings.TrimSpace(actorJID),
		Message:   strings.TrimSpace(replyText),
		CreatedAt: now,
	})
	if len(sess.Turns) > MaxPeerRelayTurns {
		sess.Turns = sess.Turns[len(sess.Turns)-MaxPeerRelayTurns:]
	}
	_, err := databases.MongoManager.UpdateOne(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		PeerRelaySessionsCollection,
		bson.M{"session_id": sessionID},
		bson.M{"$set": sess},
	)
	return &sess, err
}

func ListPeerRelaySessionsByRequester(requesterChatJID, requesterSenderJID string, includeClosed bool) ([]PeerRelaySession, error) {
	if databases.MongoManager == nil {
		return nil, nil
	}
	orReq := bson.A{}
	if strings.TrimSpace(requesterChatJID) != "" {
		orReq = append(orReq, bson.M{"requester_chat_jid": strings.TrimSpace(requesterChatJID)})
	}
	if strings.TrimSpace(requesterSenderJID) != "" {
		orReq = append(orReq, bson.M{"requester_sender_jid": strings.TrimSpace(requesterSenderJID)})
	}
	if len(orReq) == 0 {
		return nil, nil
	}
	filter := bson.M{"$or": orReq}
	if !includeClosed {
		filter["status"] = "active"
		filter["expires_at"] = bson.M{"$gt": time.Now().UTC()}
	}
	var sessions []PeerRelaySession
	err := databases.MongoManager.FindAll(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		PeerRelaySessionsCollection,
		filter,
		&sessions,
		options.Find().SetSort(bson.D{{Key: "updated_at", Value: -1}}).SetLimit(20),
	)
	return sessions, err
}

func ClosePeerRelaySession(requesterChatJID, requesterSenderJID, target string) (int64, error) {
	if databases.MongoManager == nil {
		return 0, fmt.Errorf("mongodb manager unavailable")
	}
	target = strings.TrimSpace(target)
	orReq := bson.A{}
	if strings.TrimSpace(requesterChatJID) != "" {
		orReq = append(orReq, bson.M{"requester_chat_jid": strings.TrimSpace(requesterChatJID)})
	}
	if strings.TrimSpace(requesterSenderJID) != "" {
		orReq = append(orReq, bson.M{"requester_sender_jid": strings.TrimSpace(requesterSenderJID)})
	}
	filter := bson.M{
		"status": "active",
		"$or":    orReq,
	}
	if target != "" && !strings.EqualFold(target, "all") {
		phoneKey := NormalizePhoneKey(target)
		targetConds := bson.A{
			bson.M{"session_id": target},
			bson.M{"receiver_jid": target},
		}
		if phoneKey != "" {
			targetConds = append(targetConds, bson.M{"receiver_phone_key": phoneKey})
		}
		filter = bson.M{
			"$and": bson.A{
				bson.M{"status": "active"},
				bson.M{"$or": orReq},
				bson.M{"$or": targetConds},
			},
		}
	}
	res, err := databases.MongoManager.UpdateOne(
		Env("MONGODB_DB_ALIAS", "wa_ai_agent"),
		Env("MONGODB_DB_NAME", "wa_ai_agent_db"),
		PeerRelaySessionsCollection,
		filter,
		bson.M{"$set": bson.M{"status": "closed", "auto_relay_enabled": false, "updated_at": time.Now().UTC()}},
	)
	if err != nil {
		return 0, err
	}
	if res == nil {
		return 0, nil
	}
	return res.ModifiedCount, nil
}
