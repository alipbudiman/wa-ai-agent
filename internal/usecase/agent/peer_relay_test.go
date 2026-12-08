package rulebase

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"testing"
	"time"

	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

type stubPeerRelayWAClient struct {
	ports.WhatsAppClient
	mu       sync.Mutex
	sentOpts []ports.SendMessageOptions
}

func (s *stubPeerRelayWAClient) GetContact(_ context.Context, _ string) (types.ContactInfo, error) {
	return types.ContactInfo{Found: true, FullName: "Budi Receiver", PushName: "Budi"}, nil
}

func (s *stubPeerRelayWAClient) SendMessageWithOptions(_ context.Context, opts ports.SendMessageOptions) (string, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.sentOpts = append(s.sentOpts, opts)
	return "OUT_MSG_1", nil
}

func TestNormalizePhoneKey(t *testing.T) {
	cases := map[string]string{
		"081234567890":                 "6281234567890",
		"6281234567890@s.whatsapp.net": "6281234567890",
		"6281234567890:4@s.whatsapp.net": "6281234567890",
		"+62 812-3456-7890":            "6281234567890",
	}
	for input, want := range cases {
		if got := cfg_struct.NormalizePhoneKey(input); got != want {
			t.Fatalf("NormalizePhoneKey(%q) = %q, want %q", input, got, want)
		}
	}
}

func TestRecordPassiveIncomingContextWhenAutoReplyOff(t *testing.T) {
	var mu sync.Mutex
	var received passiveContextPayload
	hit := make(chan struct{}, 1)

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/relay/passive-context" {
			http.NotFound(w, r)
			return
		}
		mu.Lock()
		_ = json.NewDecoder(r.Body).Decode(&received)
		mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"success":true,"persisted_memory":true,"updated_graph":true}`))
		select {
		case hit <- struct{}{}:
		default:
		}
	}))
	defer srv.Close()

	t.Setenv("BRAIN_API_BASE_URL", srv.URL)

	waStub := &stubPeerRelayWAClient{}
	ag := &Agents{waclient: waStub}
	sender := types.NewJID("628222333444", types.DefaultUserServer)
	evt := &events.Message{
		Info: types.MessageInfo{
			MessageSource: types.MessageSource{
				Chat:   sender,
				Sender: sender,
			},
			PushName: "Budi",
		},
	}

	ag.recordPassiveIncomingContext(evt, sender, "628222333444", "Halo, pesan ini dikirim saat auto-reply mati")

	select {
	case <-hit:
	case <-time.After(2 * time.Second):
		t.Fatal("expected passive-context endpoint to be called")
	}

	mu.Lock()
	defer mu.Unlock()
	if received.UserNumber != "628222333444@s.whatsapp.net" {
		t.Fatalf("unexpected user_number: %q", received.UserNumber)
	}
	if received.Message != "Halo, pesan ini dikirim saat auto-reply mati" {
		t.Fatalf("unexpected message: %q", received.Message)
	}
	if len(waStub.sentOpts) != 0 {
		t.Fatalf("expected ZERO outbound auto-replies when recording passive context, got %d", len(waStub.sentOpts))
	}
}

func TestPeerRelayProactiveAndFallbackDelivery(t *testing.T) {
	// 1) Brain proactive-notify succeeds -> returns true without fallback duplicate
	var gotNotify proactiveRelayNotifyPayload
	okSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/v1/relay/proactive-notify" {
			http.NotFound(w, r)
			return
		}
		_ = json.NewDecoder(r.Body).Decode(&gotNotify)
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"success":true,"delivered":true,"message":"ok"}`))
	}))
	defer okSrv.Close()
	t.Setenv("BRAIN_API_BASE_URL", okSrv.URL)

	waStub := &stubPeerRelayWAClient{}
	ag := &Agents{waclient: waStub}
	sess := cfg_struct.PeerRelaySession{
		SessionID:          "relay_test_1",
		RequesterChatJID:   "1203630001@g.us",
		RequesterSenderJID: "628111111111@s.whatsapp.net",
		ReceiverJID:        "628222222222@s.whatsapp.net",
		ReceiverName:       "Budi",
		OriginalMessage:    "Jadi meeting jam 2?",
		ReplyCount:         1,
	}

	if !ag.notifyPeerRelayProactively(sess, "Budi", "Siap, geser jam 3 ya") {
		t.Fatal("expected proactive notify to report delivered=true")
	}
	if gotNotify.RequesterChatJID != sess.RequesterChatJID || gotNotify.ReplyText != "Siap, geser jam 3 ya" {
		t.Fatalf("unexpected proactive payload: %+v", gotNotify)
	}

	// 2) Fallback sends peer-to-peer ONLY to RequesterChatJID with group mention of RequesterSenderJID
	ag.sendFallbackPeerRelayNotification(sess, "Budi", "Siap, geser jam 3 ya")
	if len(waStub.sentOpts) != 1 {
		t.Fatalf("expected 1 fallback message, got %d", len(waStub.sentOpts))
	}
	if waStub.sentOpts[0].To != "1203630001@g.us" {
		t.Fatalf("expected fallback routed strictly to requester chat, got %q", waStub.sentOpts[0].To)
	}
	if len(waStub.sentOpts[0].Mentions) != 1 || waStub.sentOpts[0].Mentions[0] != "628111111111@s.whatsapp.net" {
		t.Fatalf("expected requester mention in group fallback, got %+v", waStub.sentOpts[0].Mentions)
	}
}

func TestPendingUserCandidatesIncludesResolvedPNForLIDPersonalChat(t *testing.T) {
	ag := &Agents{}
	lid := types.NewJID("112417094811899", types.HiddenUserServer)
	pn := types.NewJID("6285156001234", types.DefaultUserServer)
	args := CommandArgs{
		Evt: &events.Message{
			Info: types.MessageInfo{
				MessageSource: types.MessageSource{
					Chat:      lid,
					Sender:    lid,
					SenderAlt: pn,
				},
			},
		},
	}

	candidates := ag.pendingUserCandidates(args)
	foundPN := false
	foundLID := false
	for _, c := range candidates {
		if c == "6285156001234@s.whatsapp.net" {
			foundPN = true
		}
		if c == "112417094811899@lid" {
			foundLID = true
		}
	}
	if !foundPN || !foundLID {
		t.Fatalf("expected both resolved PN and raw LID in pending candidates, got %v", candidates)
	}
}
