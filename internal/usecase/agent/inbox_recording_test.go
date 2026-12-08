package rulebase

import (
	"context"
	"errors"
	"sync"
	"testing"

	"github.com/alipbudiman/wa-ai-agent.git/internal/config"
	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

type stubInboxWAClient struct {
	ports.WhatsAppClient
	contactInfo types.ContactInfo
	contactErr  error
}

func (s *stubInboxWAClient) GetContact(_ context.Context, _ string) (types.ContactInfo, error) {
	return s.contactInfo, s.contactErr
}

type stubInboxManager struct {
	ports.Manager
	mu         sync.Mutex
	allowed    bool
	stored     []ports.InboxMessage
	inboxAddr  types.JID
	inboxErr   error
}

func (m *stubInboxManager) CheckAccess(_ string) (bool, error) {
	return m.allowed, nil
}

func (m *stubInboxManager) GetInboxAddress() (types.JID, error) {
	return m.inboxAddr, m.inboxErr
}

func (m *stubInboxManager) StoreInboxMessage(msg ports.InboxMessage) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.stored = append(m.stored, msg)
	return nil
}

func TestStoreMessageToInboxPersistsUnsavedContactWhenAutoReplyOff(t *testing.T) {
	mgr := &stubInboxManager{
		allowed:  false,
		inboxErr: errors.New("inbox address not configured"),
	}
	wa := &stubInboxWAClient{
		contactInfo: types.ContactInfo{Found: false},
	}

	ag := &Agents{
		waclient: wa,
		manager:  mgr,
		config: config.Config{
			App: cfg_struct.AppConfig{
				AIReply: cfg_struct.AIReplyConfig{
					Enable: func() bool { return false },
				},
			},
		},
	}

	sender := types.JID{User: "6289911223344", Device: 2, Server: types.DefaultUserServer}
	evt := &events.Message{
		Info: types.MessageInfo{
			MessageSource: types.MessageSource{
				Chat:   sender.ToNonAD(),
				Sender: sender,
			},
			PushName: "Pelanggan Baru",
		},
	}

	handled := ag.wrapNoAccessHandler(evt, InboxContent{Message: "Halo kak, ini pesan saat auto-reply mati"})
	if !handled {
		t.Fatalf("expected wrapNoAccessHandler to handle unauthorized sender")
	}

	mgr.mu.Lock()
	defer mgr.mu.Unlock()
	if len(mgr.stored) != 1 {
		t.Fatalf("expected 1 stored inbox message, got %d", len(mgr.stored))
	}
	msg := mgr.stored[0]
	if msg.Number != "6289911223344" {
		t.Fatalf("expected number 6289911223344, got %q", msg.Number)
	}
	if msg.PushName != "Pelanggan Baru" || msg.FullName != "Pelanggan Baru" {
		t.Fatalf("expected fallback PushName/FullName 'Pelanggan Baru', got push=%q full=%q", msg.PushName, msg.FullName)
	}
	if msg.JID.String() != "6289911223344@s.whatsapp.net" {
		t.Fatalf("expected canonical non-AD JID, got %q", msg.JID.String())
	}
	if msg.Message != "Halo kak, ini pesan saat auto-reply mati" {
		t.Fatalf("unexpected message content: %q", msg.Message)
	}
}

func TestStoreMessageToInboxPersistsEvenWhenGetContactErrors(t *testing.T) {
	mgr := &stubInboxManager{allowed: false}
	wa := &stubInboxWAClient{contactErr: errors.New("contact store unavailable")}

	ag := &Agents{waclient: wa, manager: mgr}
	sender := types.NewJID("628777000111", types.DefaultUserServer)
	evt := &events.Message{
		Info: types.MessageInfo{
			MessageSource: types.MessageSource{
				Chat:   sender,
				Sender: sender,
			},
		},
	}

	if err := ag.storeMessageToInbox(evt, InboxContent{Message: "Tes kontak error"}, sender, "628777000111"); err != nil {
		t.Fatalf("expected nil error, got %v", err)
	}
	if len(mgr.stored) != 1 {
		t.Fatalf("expected 1 stored message, got %d", len(mgr.stored))
	}
	if mgr.stored[0].FullName != "628777000111" {
		t.Fatalf("expected number fallback FullName, got %q", mgr.stored[0].FullName)
	}
}
