package whatsapp

import (
	"context"
	"errors"
	"net/http"
	"sync"
	"testing"
	"time"

	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types/events"
)

// fakeReconnectClient records the reconnect lifecycle the fallback drives.
type fakeReconnectClient struct {
	mu              sync.Mutex
	connected       bool
	connectCalls    int
	disconnectCalls int
}

func (f *fakeReconnectClient) Connect() error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.connectCalls++
	f.connected = true
	return nil
}

func (f *fakeReconnectClient) Disconnect() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.disconnectCalls++
	f.connected = false
}

func (f *fakeReconnectClient) IsConnected() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.connected
}

func (f *fakeReconnectClient) stats() (int, int) {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.connectCalls, f.disconnectCalls
}

// withPinnedVersion snapshots the global library pin and restores it after
// the test: store.SetWAVersion mutates package-level whatsmeow state.
func withPinnedVersion(t *testing.T) {
	t.Helper()
	original := store.GetWAVersion()
	t.Cleanup(func() {
		store.SetWAVersion(original)
	})
}

type fetchResult struct {
	version *store.WAVersionContainer
	err     error
}

func newFallbackForTest(t *testing.T, client ReconnectClient, results chan fetchResult) *VersionFallback {
	t.Helper()
	t.Setenv("WA_VERSION_FALLBACK_ENABLED", "true")
	t.Setenv("WA_VERSION_FETCH_TIMEOUT", "5s")
	t.Setenv("WA_VERSION_FALLBACK_COOLDOWN", "10m")

	fallback := NewVersionFallback(client)
	fallback.fetchLatest = func(ctx context.Context, httpClient *http.Client) (*store.WAVersionContainer, error) {
		result := <-results
		return result.version, result.err
	}
	return fallback
}

func TestRecoverAppliesNewerVersionAndReconnects(t *testing.T) {
	withPinnedVersion(t)
	store.SetWAVersion(store.WAVersionContainer{2, 3000, 1000000001})

	client := &fakeReconnectClient{connected: true}
	results := make(chan fetchResult, 1)
	results <- fetchResult{version: &store.WAVersionContainer{2, 3000, 1000000002}}

	fallback := newFallbackForTest(t, client, results)
	fallback.RecoverOutdatedVersion()

	if got := store.GetWAVersion(); got.String() != "2.3000.1000000002" {
		t.Fatalf("pin not updated: %s", got.String())
	}
	connectCalls, disconnectCalls := client.stats()
	if connectCalls != 1 {
		t.Fatalf("expected 1 connect, got %d", connectCalls)
	}
	if disconnectCalls != 1 {
		t.Fatalf("connected client must be disconnected before reconnect, got %d", disconnectCalls)
	}
}

func TestRecoverSkippedWhileCooldownActive(t *testing.T) {
	withPinnedVersion(t)
	store.SetWAVersion(store.WAVersionContainer{2, 3000, 1000000001})

	client := &fakeReconnectClient{}
	results := make(chan fetchResult, 1)
	results <- fetchResult{version: &store.WAVersionContainer{2, 3000, 1000000002}}

	fallback := newFallbackForTest(t, client, results)
	fallback.RecoverOutdatedVersion()

	// Second call within the 10m cooldown must not fetch or reconnect.
	fallback.RecoverOutdatedVersion()

	connectCalls, _ := client.stats()
	if connectCalls != 1 {
		t.Fatalf("cooldown must block the second attempt, connect calls = %d", connectCalls)
	}
}

func TestRecoverFetchErrorKeepsPinAndReconnect(t *testing.T) {
	withPinnedVersion(t)
	store.SetWAVersion(store.WAVersionContainer{2, 3000, 1000000001})

	client := &fakeReconnectClient{connected: true}
	results := make(chan fetchResult, 1)
	results <- fetchResult{err: errors.New("simulated network down")}

	fallback := newFallbackForTest(t, client, results)
	fallback.RecoverOutdatedVersion() // must not panic

	if got := store.GetWAVersion(); got.String() != "2.3000.1000000001" {
		t.Fatalf("pin must stay unchanged on fetch error, got %s", got.String())
	}
	connectCalls, disconnectCalls := client.stats()
	if connectCalls != 0 || disconnectCalls != 0 {
		t.Fatalf("no reconnect expected on fetch error (connect=%d disconnect=%d)", connectCalls, disconnectCalls)
	}
}

func TestRecoverKeepsPinWhenFetchedNotNewer(t *testing.T) {
	withPinnedVersion(t)
	store.SetWAVersion(store.WAVersionContainer{2, 3000, 1000000002})

	client := &fakeReconnectClient{}
	results := make(chan fetchResult, 1)
	results <- fetchResult{version: &store.WAVersionContainer{2, 3000, 1000000001}} // older

	fallback := newFallbackForTest(t, client, results)
	fallback.RecoverOutdatedVersion()

	if got := store.GetWAVersion(); got.String() != "2.3000.1000000002" {
		t.Fatalf("older fetched version must not replace the pin, got %s", got.String())
	}
	connectCalls, _ := client.stats()
	if connectCalls != 0 {
		t.Fatalf("no reconnect expected for non-newer version, got %d", connectCalls)
	}
}

func TestRecoverDisabledByEnv(t *testing.T) {
	withPinnedVersion(t)
	t.Setenv("WA_VERSION_FALLBACK_ENABLED", "false")
	t.Setenv("WA_VERSION_FETCH_TIMEOUT", "5s")
	t.Setenv("WA_VERSION_FALLBACK_COOLDOWN", "10m")

	client := &fakeReconnectClient{}
	fallback := NewVersionFallback(client)
	fetchCalled := false
	fallback.fetchLatest = func(ctx context.Context, httpClient *http.Client) (*store.WAVersionContainer, error) {
		fetchCalled = true
		return nil, nil
	}

	fallback.RecoverOutdatedVersion()

	if fetchCalled {
		t.Fatal("disabled fallback must not fetch")
	}
}

func TestClientOutdatedEventRouting(t *testing.T) {
	withPinnedVersion(t)
	client := &fakeReconnectClient{}
	fetched := make(chan struct{}, 1)

	fallback := NewVersionFallback(client)
	fallback.fetchLatest = func(ctx context.Context, httpClient *http.Client) (*store.WAVersionContainer, error) {
		fetched <- struct{}{}
		return nil, errors.New("stop here")
	}

	// Unrelated events must not trigger the fallback path.
	fallback.HandleEvent(&events.Connected{})
	fallback.HandleEvent(&events.Disconnected{})
	select {
	case <-fetched:
		t.Fatal("non-outdated events must not trigger a fetch")
	case <-time.After(200 * time.Millisecond):
	}

	// The ClientOutdated event must reach the fetch (via HandleEvent's goroutine).
	fallback.HandleEvent(&events.ClientOutdated{})
	select {
	case <-fetched:
	case <-time.After(2 * time.Second):
		t.Fatal("ClientOutdated event did not trigger the fetch")
	}
}

func TestStartupVersionOverride(t *testing.T) {
	withPinnedVersion(t)
	client := &fakeReconnectClient{}
	fallback := NewVersionFallback(client)

	t.Setenv("WA_WEB_VERSION", "2.3000.1045649367")
	fallback.ApplyStartupVersionOverride()
	if got := store.GetWAVersion(); got.String() != "2.3000.1045649367" {
		t.Fatalf("startup pin not applied: %s", got.String())
	}

	t.Setenv("WA_WEB_VERSION", "not-a-version")
	fallback.ApplyStartupVersionOverride() // must not panic nor change the pin
	if got := store.GetWAVersion(); got.String() != "2.3000.1045649367" {
		t.Fatalf("invalid pin must be ignored, got %s", got.String())
	}
}
