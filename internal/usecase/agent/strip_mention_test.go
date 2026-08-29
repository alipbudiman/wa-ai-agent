package rulebase

import (
	"context"
	"testing"

	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	"github.com/alipbudiman/wa-ai-agent.git/internal/config"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

// contactWhatsAppClient extends fakeWhatsAppClient with a canned contact
// lookup so mention-label resolution can be exercised for the saved-contact
// name path.
type contactWhatsAppClient struct {
	fakeWhatsAppClient
	contact    types.ContactInfo
	contactErr error
}

func (f *contactWhatsAppClient) GetContact(_ context.Context, _ string) (types.ContactInfo, error) {
	if f.contactErr != nil {
		return types.ContactInfo{}, f.contactErr
	}
	return f.contact, nil
}

// GetContact satisfies the ports interface for the base fake (mention-label
// resolution calls it): report "not found" with no names so only explicitly
// configured contacts contribute labels.
func (f *fakeWhatsAppClient) GetContact(context.Context, string) (types.ContactInfo, error) {
	return types.ContactInfo{}, nil
}

// buildTextMsg builds an incoming group/DM text message with explicit text
// and an optional bot mention attached.
func buildTextMsg(chat types.JID, text string, mentions []string) *events.Message {
	ext := &waE2E.ExtendedTextMessage{Text: proto.String(text)}
	ci := &waE2E.ContextInfo{}
	if len(mentions) > 0 {
		ci.MentionedJID = mentions
	}
	ext.ContextInfo = ci

	return &events.Message{
		Info: types.MessageInfo{
			MessageSource: types.MessageSource{
				Chat:   chat,
				Sender: types.JID{User: "628000000000", Server: types.DefaultUserServer},
			},
		},
		Message: &waE2E.Message{ExtendedTextMessage: ext},
	}
}

func TestStripBotMentionPrefix(t *testing.T) {
	botJID := types.JID{User: "628111222333", Server: types.DefaultUserServer}
	botAddr := botJID.ToNonAD().String()
	botLID := "112417094811836@lid"

	group := types.JID{User: "120363group", Server: types.GroupServer}
	dm := types.JID{User: "628000000000", Server: types.DefaultUserServer}

	newAgent := func() *Agents {
		return &Agents{
			waclient: &fakeWhatsAppClient{
				self:   botJID,
				lidMap: map[string]string{botAddr: botLID},
			},
			config: config.Config{
				BotInfo: cfg_struct.BotInfoConfig{
					Name:   "Nexus Bot 1",
					Number: botJID.User,
				},
			},
		}
	}

	cases := []struct {
		name     string
		chat     types.JID
		text     string
		mentions []string
		want     string
	}{
		{
			name:     "configured name tag is stripped",
			chat:     group,
			text:     "@Nexus Bot 1 hallo",
			mentions: []string{botAddr},
			want:     "hallo",
		},
		{
			name:     "name tag with colon separator is stripped",
			chat:     group,
			text:     "@Nexus Bot 1: hallo",
			mentions: []string{botAddr},
			want:     "hallo",
		},
		{
			name:     "case-insensitive name match",
			chat:     group,
			text:     "@nexus bot 1 hallo",
			mentions: []string{botAddr},
			want:     "hallo",
		},
		{
			name:     "bare LID digits tag is stripped",
			chat:     group,
			text:     "@112417094811836 hallo",
			mentions: []string{botAddr},
			want:     "hallo",
		},
		{
			name:     "bare phone-number digits tag is stripped",
			chat:     group,
			text:     "@628111222333 hallo",
			mentions: []string{botAddr},
			want:     "hallo",
		},
		{
			name:     "leading whitespace before tag is tolerated",
			chat:     group,
			text: "  @Nexus Bot 1 hallo",
			mentions: []string{botAddr},
			want:     "hallo",
		},
		{
			name:     "bare tag with no message becomes empty",
			chat:     group,
			text:     "@Nexus Bot 1",
			mentions: []string{botAddr},
			want:     "",
		},
		{
			name:     "other participant mention is preserved",
			chat:     group,
			text:     "@Someone Else hallo bot",
			mentions: []string{"628999888777@s.whatsapp.net"},
			want:     "@Someone Else hallo bot",
		},
		{
			name: "DM text starting with @ is never modified",
			chat: dm,
			text: "@Nexus Bot 1 hallo",
			want: "@Nexus Bot 1 hallo",
		},
		{
			name: "group text without leading @ is never modified",
			chat: group,
			text: "hallo @Nexus Bot 1",
			want: "hallo @Nexus Bot 1",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			agent := newAgent()
			got := agent.stripBotMentionPrefix(buildTextMsg(tc.chat, tc.text, tc.mentions), tc.text)
			if got != tc.want {
				t.Fatalf("stripBotMentionPrefix(%q) = %q, want %q", tc.text, got, tc.want)
			}
		})
	}
}

func TestStripBotMentionPrefixUsesSavedContactName(t *testing.T) {
	botJID := types.JID{User: "628111222333", Server: types.DefaultUserServer}
	group := types.JID{User: "120363group", Server: types.GroupServer}

	// The configured name does NOT match the rendered tag; only the saved
	// contact name does (the common production case: the group shows the
	// push/saved name, not the configured bot name).
	agent := &Agents{
		waclient: &contactWhatsAppClient{
			fakeWhatsAppClient: fakeWhatsAppClient{self: botJID},
			contact: types.ContactInfo{
				Found:    true,
				FullName: "Nexus WaAgent",
			},
		},
		config: config.Config{
			BotInfo: cfg_struct.BotInfoConfig{Name: "WA AI Agent", Number: botJID.User},
		},
	}

	text := "@Nexus WaAgent tolong rangkum ini"
	got := agent.stripBotMentionPrefix(buildTextMsg(group, text, []string{botJID.ToNonAD().String()}), text)
	if got != "tolong rangkum ini" {
		t.Fatalf("contact-name strip failed: got %q", got)
	}
}

func TestStripBotMentionPrefixWithoutBotIdentity(t *testing.T) {
	// No self JID, no LID map, no configured name: nothing to match against,
	// so the text must pass through untouched (never strip a wrong prefix).
	group := types.JID{User: "120363group", Server: types.GroupServer}
	agent := &Agents{
		waclient: &fakeWhatsAppClient{}, // empty self JID
		config:   config.Config{},
	}

	text := "@Nexus Bot 1 hallo"
	got := agent.stripBotMentionPrefix(buildTextMsg(group, text, nil), text)
	if got != text {
		t.Fatalf("expected passthrough when bot identity is unresolvable, got %q", got)
	}
}
