package route

import (
	"bytes"
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"github.com/gin-gonic/gin"
)

type stubGroupWhatsAppClient struct {
	ports.WhatsAppClient
	botIsAdmin         bool
	participantsCalled bool
	settingsCalled     bool
	inviteLinkCalled   bool
	leaveCalled        bool
}

func (s *stubGroupWhatsAppClient) GetGroupInfo(_ context.Context, groupJID string) (*ports.GroupDetail, error) {
	return &ports.GroupDetail{
		GroupSummary: ports.GroupSummary{
			JID:        groupJID,
			Name:       "Test Group",
			BotIsAdmin: s.botIsAdmin,
		},
	}, nil
}

func (s *stubGroupWhatsAppClient) UpdateGroupParticipants(_ context.Context, groupJID string, targets []string, action string) (*ports.ParticipantUpdateReport, error) {
	s.participantsCalled = true
	return &ports.ParticipantUpdateReport{GroupJID: groupJID, Action: action, Succeeded: targets}, nil
}

func (s *stubGroupWhatsAppClient) SetGroupName(_ context.Context, _, _ string) error {
	s.settingsCalled = true
	return nil
}

func (s *stubGroupWhatsAppClient) GetGroupInviteLink(_ context.Context, _ string, _ bool) (string, error) {
	s.inviteLinkCalled = true
	return "https://chat.whatsapp.com/ABC", nil
}

func (s *stubGroupWhatsAppClient) LeaveGroup(_ context.Context, _ string) error {
	s.leaveCalled = true
	return nil
}

func TestGroupManagementCRUDBlockedWhenBotNotAdmin(t *testing.T) {
	gin.SetMode(gin.TestMode)
	stub := &stubGroupWhatsAppClient{botIsAdmin: false}
	r := gin.New()
	registerGroupAndChatRoutes(r.Group("/v1"), stub)

	blockedCases := []struct {
		name   string
		method string
		path   string
		body   string
	}{
		{"participants", http.MethodPost, "/v1/group/participants", `{"group_jid":"120363@g.us","targets":["628111@s.whatsapp.net"],"action":"add"}`},
		{"settings", http.MethodPatch, "/v1/group/settings", `{"group_jid":"120363@g.us","name":"New Name"}`},
		{"invite_link", http.MethodPost, "/v1/group/invite-link", `{"group_jid":"120363@g.us","reset":false}`},
		{"policy_put", http.MethodPut, "/v1/group/policy/120363@g.us", `{"anti_link_enabled":true}`},
		{"timeout_add", http.MethodPost, "/v1/group/timeout", `{"group_jid":"120363@g.us","user_jid":"628111@s.whatsapp.net","duration":"10m"}`},
		{"timeout_del", http.MethodDelete, "/v1/group/timeout", `{"group_jid":"120363@g.us","user_jid":"all"}`},
	}

	for _, tc := range blockedCases {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(tc.method, tc.path, bytes.NewBufferString(tc.body))
			req.Header.Set("Content-Type", "application/json")
			rec := httptest.NewRecorder()
			r.ServeHTTP(rec, req)
			if rec.Code != http.StatusForbidden {
				t.Fatalf("expected 403 Forbidden when bot is not group admin, got %d (%s)", rec.Code, rec.Body.String())
			}
		})
	}

	if stub.participantsCalled || stub.settingsCalled || stub.inviteLinkCalled {
		t.Fatalf("expected no WhatsApp CRUD methods to be invoked when bot is not admin")
	}

	// Leaving a group must still be allowed even when the bot is not an admin.
	leaveReq := httptest.NewRequest(http.MethodPost, "/v1/group/leave", bytes.NewBufferString(`{"group_jid":"120363@g.us"}`))
	leaveReq.Header.Set("Content-Type", "application/json")
	leaveRec := httptest.NewRecorder()
	r.ServeHTTP(leaveRec, leaveReq)
	if leaveRec.Code != http.StatusOK || !stub.leaveCalled {
		t.Fatalf("expected LeaveGroup to remain allowed (200), got %d (called=%v)", leaveRec.Code, stub.leaveCalled)
	}
}

func TestGroupManagementCRUDAllowedWhenBotIsAdmin(t *testing.T) {
	gin.SetMode(gin.TestMode)
	stub := &stubGroupWhatsAppClient{botIsAdmin: true}
	r := gin.New()
	registerGroupAndChatRoutes(r.Group("/v1"), stub)

	req := httptest.NewRequest(http.MethodPatch, "/v1/group/settings", bytes.NewBufferString(`{"group_jid":"120363@g.us","name":"Admin Group"}`))
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	r.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK || !stub.settingsCalled {
		t.Fatalf("expected 200 OK when bot is group admin, got %d (%s)", rec.Code, rec.Body.String())
	}
}
