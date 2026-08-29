package rulebase

import (
	"context"
	"testing"

	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"github.com/sashabaranov/go-openai"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

// recordingResponder captures the sender JID handed to the brain. Returning
// "" (not ai_providers_api.SUCCESS) keeps ChatHandler off its SendText
// branches so no WhatsApp client is needed.
type recordingResponder struct {
	ports.AgentResponder
	jid    types.JID
	called int
}

func (r *recordingResponder) Reply(_ context.Context, _ []openai.ChatCompletionMessage, _ bool, _ ports.LogLevel, jid types.JID, _ ...string) (string, error) {
	r.called++
	r.jid = jid
	return "", nil
}

// lidDirectMessage simulates a DM arriving in LID space: Info.Sender is the
// sender's @lid JID and Info.SenderAlt carries the phone-number mapping.
func lidDirectMessage() *events.Message {
	return &events.Message{
		Info: types.MessageInfo{
			MessageSource: types.MessageSource{
				Chat:      types.JID{User: "112417094811899", Server: types.HiddenUserServer},
				Sender:    types.JID{User: "112417094811899", Server: types.HiddenUserServer},
				SenderAlt: types.JID{User: "6282113791904", Server: types.DefaultUserServer},
			},
		},
	}
}

func TestChatHandlerResolvesLIDSenderToPhoneNumber(t *testing.T) {
	responder := &recordingResponder{}
	agent := &Agents{responder: responder}

	agent.ChatHandler(lidDirectMessage(), "halo")

	if responder.called != 1 {
		t.Fatalf("expected exactly one Reply call, got %d", responder.called)
	}
	if got, want := responder.jid.ToNonAD().String(), "6282113791904@s.whatsapp.net"; got != want {
		t.Fatalf("brain received sender %q, want phone-number JID %q (LID senders are unrecognized by the brain admin allowlists)", got, want)
	}
}

func TestThrowToAgentResolvesLIDSenderToPhoneNumber(t *testing.T) {
	responder := &recordingResponder{}
	agent := &Agents{responder: responder}

	// A non-SUCCESS reply yields ErrFailToProcessMessage; the sender JID the
	// brain received is what this test asserts.
	if _, err := agent.throwToAgent(CommandArgs{Text: "/ai halo", Evt: lidDirectMessage()}, "/ai"); err != ErrFailToProcessMessage {
		t.Fatalf("throwToAgent error = %v, want ErrFailToProcessMessage", err)
	}
	if got, want := responder.jid.ToNonAD().String(), "6282113791904@s.whatsapp.net"; got != want {
		t.Fatalf("brain received sender %q, want phone-number JID %q", got, want)
	}
}
