package rulebase

import (
	"sync"
	"testing"
	"time"

	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	"google.golang.org/protobuf/proto"
)

func makeTestMessageEvent(chatUser, senderUser, msgID, text string, isGroup bool) *events.Message {
	server := types.DefaultUserServer
	if isGroup {
		server = types.GroupServer
	}
	return &events.Message{
		Info: types.MessageInfo{
			MessageSource: types.MessageSource{
				Chat:   types.JID{User: chatUser, Server: server},
				Sender: types.JID{User: senderUser, Server: types.DefaultUserServer},
			},
			ID: types.MessageID(msgID),
		},
		Message: &waE2E.Message{
			Conversation: proto.String(text),
		},
	}
}

func TestBulkReceiveAggregatesRapidBurstIntoSingleTurn(t *testing.T) {
	var mu sync.Mutex
	var received []string
	var lastIDs []string
	done := make(chan struct{}, 4)

	a := &Agents{
		bulkCollectWindowOverride: 90 * time.Millisecond,
		bulkIdleTimeoutOverride:   400 * time.Millisecond,
		bulkConfigProvider: func() cfg_struct.BotBehaviorConfigDB {
			cfg := cfg_struct.DefaultBotBehaviorConfig()
			cfg.BulkReceiveEnabled = true
			cfg.BulkReceiveScope = cfg_struct.BulkReceiveScopeAll
			return cfg
		},
		bulkAuthorizedDispatch: func(v *events.Message, text string) {
			mu.Lock()
			received = append(received, text)
			lastIDs = append(lastIDs, string(v.Info.ID))
			mu.Unlock()
			done <- struct{}{}
		},
	}
	defer a.ShutdownBulkPipelines()

	// Send 3 rapid messages within the 90ms collect window.
	a.enqueueAuthorizedTurn(makeTestMessageEvent("628111", "628111", "m1", "halo", false), "halo")
	time.Sleep(15 * time.Millisecond)
	a.enqueueAuthorizedTurn(makeTestMessageEvent("628111", "628111", "m2", "mau tanya", false), "mau tanya")
	time.Sleep(15 * time.Millisecond)
	a.enqueueAuthorizedTurn(makeTestMessageEvent("628111", "628111", "m3", "paket A berapa ya?", false), "paket A berapa ya?")

	select {
	case <-done:
	case <-time.After(1 * time.Second):
		t.Fatal("timed out waiting for batched AI dispatch")
	}

	// Ensure no duplicate dispatch arrives.
	select {
	case <-done:
		t.Fatal("expected exactly 1 batched dispatch, got a second one")
	case <-time.After(150 * time.Millisecond):
	}

	mu.Lock()
	defer mu.Unlock()
	if len(received) != 1 {
		t.Fatalf("expected 1 merged turn, got %d: %#v", len(received), received)
	}
	want := "halo\nmau tanya\npaket A berapa ya?"
	if received[0] != want {
		t.Fatalf("merged text = %q, want %q", received[0], want)
	}
	if lastIDs[0] != "m3" {
		t.Fatalf("expected latest event ID m3 to be carried, got %q", lastIDs[0])
	}
}

func TestBulkReceiveConcurrentChatsAndInFlightQueuing(t *testing.T) {
	chatAStarted := make(chan struct{})
	releaseChatA := make(chan struct{})
	chatBDone := make(chan string, 2)
	chatABatches := make(chan string, 4)

	a := &Agents{
		bulkCollectWindowOverride: 40 * time.Millisecond,
		bulkIdleTimeoutOverride:   500 * time.Millisecond,
		bulkConfigProvider: func() cfg_struct.BotBehaviorConfigDB {
			cfg := cfg_struct.DefaultBotBehaviorConfig()
			cfg.BulkReceiveEnabled = true
			return cfg
		},
		bulkAutoReplyDispatch: func(v *events.Message, _ types.JID, text string) error {
			switch v.Info.Chat.User {
			case "628AAA":
				select {
				case chatAStarted <- struct{}{}:
				default:
				}
				<-releaseChatA
				chatABatches <- text
			case "628BBB":
				chatBDone <- text
			}
			return nil
		},
	}
	defer a.ShutdownBulkPipelines()

	senderA := types.JID{User: "628AAA", Server: types.DefaultUserServer}
	senderB := types.JID{User: "628BBB", Server: types.DefaultUserServer}

	// Start Chat A turn and wait until its worker is blocked inside the AI call.
	_ = a.enqueueAutoReplyTurn(makeTestMessageEvent("628AAA", "628AAA", "a1", "batch 1", false), senderA, "batch 1")
	select {
	case <-chatAStarted:
	case <-time.After(1 * time.Second):
		t.Fatal("chat A did not start processing")
	}

	// While Chat A is still busy:
	// 1) Chat B must process independently without being blocked by Chat A.
	_ = a.enqueueAutoReplyTurn(makeTestMessageEvent("628BBB", "628BBB", "b1", "halo B", false), senderB, "halo B")
	select {
	case gotB := <-chatBDone:
		if gotB != "halo B" {
			t.Fatalf("chat B text = %q, want %q", gotB, "halo B")
		}
	case <-time.After(1 * time.Second):
		t.Fatal("chat B was blocked by chat A")
	}

	// 2) Two new messages arriving for Chat A while batch 1 is in flight must queue into batch 2.
	_ = a.enqueueAutoReplyTurn(makeTestMessageEvent("628AAA", "628AAA", "a2", "susulan 1", false), senderA, "susulan 1")
	_ = a.enqueueAutoReplyTurn(makeTestMessageEvent("628AAA", "628AAA", "a3", "susulan 2", false), senderA, "susulan 2")

	// Release batch 1 and batch 2.
	close(releaseChatA)

	first := <-chatABatches
	second := <-chatABatches
	if first != "batch 1" {
		t.Fatalf("chat A batch 1 = %q, want %q", first, "batch 1")
	}
	if second != "susulan 1\nsusulan 2" {
		t.Fatalf("chat A batch 2 = %q, want %q", second, "susulan 1\nsusulan 2")
	}
}

func TestBulkReceiveIdleCleanupAndRespawnAndScopeBypass(t *testing.T) {
	var mu sync.Mutex
	var hits []string
	hitCh := make(chan string, 4)

	cfgVal := cfg_struct.DefaultBotBehaviorConfig()
	cfgVal.BulkReceiveEnabled = true
	cfgVal.BulkReceiveScope = cfg_struct.BulkReceiveScopeReplyOnly

	a := &Agents{
		bulkCollectWindowOverride: 25 * time.Millisecond,
		bulkIdleTimeoutOverride:   70 * time.Millisecond,
		bulkConfigProvider: func() cfg_struct.BotBehaviorConfigDB {
			return cfgVal
		},
		bulkAuthorizedDispatch: func(_ *events.Message, text string) {
			mu.Lock()
			hits = append(hits, "auth:"+text)
			mu.Unlock()
			hitCh <- "auth:" + text
		},
		bulkAutoReplyDispatch: func(_ *events.Message, _ types.JID, text string) error {
			mu.Lock()
			hits = append(hits, "reply:"+text)
			mu.Unlock()
			hitCh <- "reply:" + text
			return nil
		},
	}
	defer a.ShutdownBulkPipelines()

	// Scope is reply_only -> authorized turn executes immediately without creating a pipeline.
	a.enqueueAuthorizedTurn(makeTestMessageEvent("628999", "628999", "x1", "instant", false), "instant")
	if got := <-hitCh; got != "auth:instant" {
		t.Fatalf("got %q, want auth:instant", got)
	}

	// Reply turn uses bulk pipeline, then idles out and self-cleans.
	sender := types.JID{User: "628777", Server: types.DefaultUserServer}
	_ = a.enqueueAutoReplyTurn(makeTestMessageEvent("628777", "628777", "r1", "satu", false), sender, "satu")
	if got := <-hitCh; got != "reply:satu" {
		t.Fatalf("got %q, want reply:satu", got)
	}

	// Wait past idle timeout so worker self-terminates.
	time.Sleep(130 * time.Millisecond)
	a.bulkMu.Lock()
	remaining := len(a.bulkPipelines)
	a.bulkMu.Unlock()
	if remaining != 0 {
		t.Fatalf("expected idle worker cleanup (0 pipelines), found %d", remaining)
	}

	// Sending a new message after idle cleanup cleanly spawns a fresh worker.
	_ = a.enqueueAutoReplyTurn(makeTestMessageEvent("628777", "628777", "r2", "dua", false), sender, "dua")
	select {
	case got := <-hitCh:
		if got != "reply:dua" {
			t.Fatalf("got %q, want reply:dua", got)
		}
	case <-time.After(1 * time.Second):
		t.Fatal("fresh worker failed to spawn after idle cleanup")
	}
}
