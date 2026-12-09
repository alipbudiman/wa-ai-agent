package route

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/alipbudiman/wa-ai-agent.git/internal/config"
	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"github.com/gin-gonic/gin"
	"go.mau.fi/whatsmeow/types"
)

type stubChatHistoryManager struct {
	ports.Manager
	messages []ports.InboxMessage
}

func (m *stubChatHistoryManager) GetInboxMessages() ([]ports.InboxMessage, error) {
	return m.messages, nil
}

func TestGetChatHistoryV1HandlerChronologicalAndNormalized(t *testing.T) {
	gin.SetMode(gin.TestMode)
	mgr := &stubChatHistoryManager{
		messages: []ports.InboxMessage{
			{
				JID:        types.NewJID("628555123456", types.DefaultUserServer),
				MsgID:      "m2",
				FullName:   "Riffat",
				Number:     "628555123456",
				Message:    "jam 7 bang",
				FromMe:     false,
				ReceivedAt: 2000,
			},
			{
				JID:        types.NewJID("628555123456", types.DefaultUserServer),
				MsgID:      "m1",
				FullName:   "Riffat",
				Number:     "628555123456",
				Message:    "Bro main futsal jam berapa?",
				FromMe:     true,
				ReceivedAt: 1000,
			},
			{
				JID:        types.NewJID("628999888777", types.DefaultUserServer),
				MsgID:      "m_other",
				FullName:   "Other Contact",
				Number:     "628999888777",
				Message:    "unrelated chat",
				FromMe:     false,
				ReceivedAt: 1500,
			},
		},
	}

	engine := gin.New()
	RouterV1(nil, mgr, nil, &config.Config{}, engine)

	req := httptest.NewRequest(http.MethodGet, "/v1/chat/history/08555123456?limit=10", nil)
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200, got %d: %s", rec.Code, rec.Body.String())
	}

	var resp struct {
		Success bool `json:"success"`
		Data    []struct {
			MsgID     string `json:"msg_id"`
			Direction string `json:"direction"`
			Message   string `json:"message"`
		} `json:"data"`
	}
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("unmarshal response: %v", err)
	}
	if !resp.Success || len(resp.Data) != 2 {
		t.Fatalf("expected 2 matched messages, got %+v", resp)
	}
	if resp.Data[0].MsgID != "m1" || resp.Data[0].Direction != "outgoing" {
		t.Fatalf("expected m1 outgoing first, got %+v", resp.Data[0])
	}
	if resp.Data[1].MsgID != "m2" || resp.Data[1].Direction != "incoming" {
		t.Fatalf("expected m2 incoming second, got %+v", resp.Data[1])
	}
}
