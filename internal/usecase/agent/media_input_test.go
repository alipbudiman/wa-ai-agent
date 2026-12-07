package rulebase

import (
	"testing"

	"github.com/alipbudiman/wa-ai-agent.git/internal/config"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

func buildAudioMsg(chat types.JID, replyParticipant string) *events.Message {
	aud := &waE2E.AudioMessage{
		Mimetype: proto.String("audio/ogg; codecs=opus"),
		PTT:      proto.Bool(true),
	}
	if replyParticipant != "" {
		aud.ContextInfo = &waE2E.ContextInfo{
			StanzaID:      proto.String("BOT_MSG_1"),
			Participant:   proto.String(replyParticipant),
			QuotedMessage: &waE2E.Message{Conversation: proto.String("previous bot reply")},
		}
	}
	return &events.Message{
		Info: types.MessageInfo{
			ID: "AUD_1",
			MessageSource: types.MessageSource{
				Chat:   chat,
				Sender: types.JID{User: "628000000000", Server: types.DefaultUserServer},
			},
		},
		Message: &waE2E.Message{AudioMessage: aud},
	}
}

func TestShouldTranscribeAudioGating(t *testing.T) {
	botJID := types.JID{User: "628111222333", Server: types.DefaultUserServer}
	botAddr := botJID.ToNonAD().String()
	botLID := "112417094811836@lid"
	otherAddr := "628999888777@s.whatsapp.net"

	group := types.JID{User: "120363group", Server: types.GroupServer}
	dm := types.JID{User: "628000000000", Server: types.DefaultUserServer}

	agent := &Agents{
		waclient: &fakeWhatsAppClient{
			self:   botJID,
			lidMap: map[string]string{botAddr: botLID},
		},
		config: config.Config{},
	}

	cases := []struct {
		name string
		msg  *events.Message
		want bool
	}{
		{"DM voice note is always transcribed", buildAudioMsg(dm, ""), true},
		{"Group voice note without reply is ignored", buildAudioMsg(group, ""), false},
		{"Group voice note replying to another member is ignored", buildAudioMsg(group, otherAddr), false},
		{"Group voice note replying to bot (PN) is transcribed", buildAudioMsg(group, botAddr), true},
		{"Group voice note replying to bot (LID) is transcribed", buildAudioMsg(group, botLID), true},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := agent.shouldTranscribeAudio(tc.msg); got != tc.want {
				t.Fatalf("shouldTranscribeAudio() = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestProcContactsArrayMessage(t *testing.T) {
	agent := &Agents{}
	v := &events.Message{
		Message: &waE2E.Message{
			ContactsArrayMessage: &waE2E.ContactsArrayMessage{
				DisplayName: proto.String("2 Contacts"),
				Contacts: []*waE2E.ContactMessage{
					{
						DisplayName: proto.String("Alice"),
						Vcard:       proto.String("BEGIN:VCARD\nVERSION:3.0\nFN:Alice Smith\nTEL;type=CELL;waid=628111111111:+62 811-1111-111\nEND:VCARD"),
					},
					{
						DisplayName: proto.String("Bob"),
						Vcard:       proto.String("BEGIN:VCARD\nVERSION:3.0\nFN:Bob Jones\nTEL;type=CELL;waid=628222222222:+62 822-2222-222\nEND:VCARD"),
					},
				},
			},
		},
	}
	contacts := agent.procContactsArrayMessage(v)
	if len(contacts) != 2 {
		t.Fatalf("expected 2 parsed contacts, got %d", len(contacts))
	}
	if contacts[0].WAID != "628111111111" || contacts[1].WAID != "628222222222" {
		t.Fatalf("unexpected WAIDs: %+v", contacts)
	}
}
