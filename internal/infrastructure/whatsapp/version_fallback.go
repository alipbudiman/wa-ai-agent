package whatsapp

import (
	"context"
	"fmt"
	"log"
	"net/http"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types/events"
)

// VersionFallback self-heals the "Client outdated (405)" connect failure.
//
// WhatsApp rotates the accepted WA web client version frequently (upstream
// whatsmeow bumped its pin four times in August 2026 alone). When the version
// compiled into the library ages out, the server rejects the handshake with
// HTTP 405 and closes the socket — the websocket "frame header: EOF" error is
// the downstream symptom — and QR login can never complete.
//
// whatsmeow dispatches events.ClientOutdated for exactly this case and ships
// the remediation primitives: whatsmeow.GetLatestVersion (fetches the current
// client_revision from web.whatsapp.com) and store.SetWAVersion (runtime
// override of the pin, including the build hash and user agent payload).
// On the event, the fallback fetches the latest version, applies it, and
// reconnects — keeping QR login alive without a rebuild.
//
// This is a BRIDGE, not a replacement for dependency updates: upstream notes
// that protobuf/schema changes may also be required for very old pins. A
// successful fallback logs a reminder to bump go.mau.fi/whatsmeow properly.
//
// Environment knobs (all optional):
//
//	WA_VERSION_FALLBACK_ENABLED  enable self-healing on ClientOutdated (default true)
//	WA_VERSION_FETCH_TIMEOUT     timeout for the web.whatsapp.com fetch (default 15s)
//	WA_VERSION_FALLBACK_COOLDOWN minimum spacing between fallback attempts (default 10m)
//	WA_WEB_VERSION               manual pin applied at startup, e.g. "2.3000.1045649367".
//	                             Escape hatch for when web.whatsapp.com is unreachable.
type VersionFallback struct {
	client ReconnectClient

	// fetchLatest is injectable for tests; production uses whatsmeow.GetLatestVersion.
	fetchLatest func(ctx context.Context, httpClient *http.Client) (*store.WAVersionContainer, error)

	enabled      bool
	fetchTimeout time.Duration
	cooldown     time.Duration

	mu          sync.Mutex
	lastAttempt time.Time
	attempts    int
}

// ReconnectClient is the subset of *whatsmeow.Client the fallback drives.
// whatsmeow.Client satisfies it, tests supply a fake.
type ReconnectClient interface {
	Connect() error
	Disconnect()
	IsConnected() bool
}

func envBool(name string, fallback bool) bool {
	raw := strings.TrimSpace(os.Getenv(name))
	if raw == "" {
		return fallback
	}
	parsed, err := strconv.ParseBool(raw)
	if err != nil {
		log.Printf("[version-fallback] ignoring invalid %s=%q: %v", name, raw, err)
		return fallback
	}
	return parsed
}

func envDuration(name string, fallback time.Duration) time.Duration {
	raw := strings.TrimSpace(os.Getenv(name))
	if raw == "" {
		return fallback
	}
	parsed, err := time.ParseDuration(raw)
	if err != nil || parsed <= 0 {
		log.Printf("[version-fallback] ignoring invalid %s=%q: %v", name, raw, err)
		return fallback
	}
	return parsed
}

// NewVersionFallback builds the fallback around a connected-or-connecting client.
func NewVersionFallback(client ReconnectClient) *VersionFallback {
	return &VersionFallback{
		client:       client,
		fetchLatest:  whatsmeow.GetLatestVersion,
		enabled:      envBool("WA_VERSION_FALLBACK_ENABLED", true),
		fetchTimeout: envDuration("WA_VERSION_FETCH_TIMEOUT", 15*time.Second),
		cooldown:     envDuration("WA_VERSION_FALLBACK_COOLDOWN", 10*time.Minute),
	}
}

// ApplyStartupVersionOverride pins WA_WEB_VERSION when the variable is set.
// Called once before the first connect attempt so a manual pin participates
// in the very first handshake; invalid values are logged and ignored.
func (f *VersionFallback) ApplyStartupVersionOverride() {
	raw := strings.TrimSpace(os.Getenv("WA_WEB_VERSION"))
	if raw == "" {
		return
	}
	parsed, err := store.ParseVersion(raw)
	if err != nil {
		log.Printf("[version-fallback] ignoring invalid WA_WEB_VERSION=%q: %v", raw, err)
		return
	}
	store.SetWAVersion(parsed)
	log.Printf("[version-fallback] WA web client version pinned to %s via WA_WEB_VERSION", parsed.String())
}

// HandleEvent routes whatsmeow events; only ClientOutdated triggers the
// self-healing path (as a goroutine so the event loop is never blocked).
func (f *VersionFallback) HandleEvent(evt any) {
	if _, ok := evt.(*events.ClientOutdated); !ok {
		return
	}
	go func() {
		defer func() {
			if recovered := recover(); recovered != nil {
				log.Printf("[version-fallback] panic during outdated-version recovery: %v", recovered)
			}
		}()
		f.RecoverOutdatedVersion()
	}()
}

// RecoverOutdatedVersion applies the latest WA web client version and
// reconnects. Exported for tests; production entry point is HandleEvent.
func (f *VersionFallback) RecoverOutdatedVersion() {
	if !f.enabled {
		log.Printf(
			"[version-fallback] client outdated (current pin %s) but fallback is disabled (WA_VERSION_FALLBACK_ENABLED=false); bump go.mau.fi/whatsmeow and rebuild",
			store.GetWAVersion().String(),
		)
		return
	}

	f.mu.Lock()
	if !f.lastAttempt.IsZero() && time.Since(f.lastAttempt) < f.cooldown {
		remaining := f.cooldown - time.Since(f.lastAttempt)
		f.mu.Unlock()
		log.Printf(
			"[version-fallback] client outdated again; cooldown active, next attempt in %s (pin %s)",
			remaining.Truncate(time.Second), store.GetWAVersion().String(),
		)
		return
	}
	f.lastAttempt = time.Now()
	f.attempts++
	attempt := f.attempts
	f.mu.Unlock()

	log.Printf(
		"[version-fallback] client outdated (405) with pin %s (attempt %d); fetching current version from web.whatsapp.com",
		store.GetWAVersion().String(), attempt,
	)

	ctx, cancel := context.WithTimeout(context.Background(), f.fetchTimeout)
	defer cancel()
	latest, err := f.fetchLatest(ctx, &http.Client{Timeout: f.fetchTimeout})
	if err != nil {
		log.Printf("[version-fallback] could not fetch latest version: %v; pin WA_WEB_VERSION manually or rebuild with an updated go.mau.fi/whatsmeow", err)
		return
	}
	if latest == nil || latest.IsZero() {
		log.Printf("[version-fallback] fetch returned no usable version; keeping pin %s", store.GetWAVersion().String())
		return
	}

	current := store.GetWAVersion()
	if !current.LessThan(*latest) {
		log.Printf(
			"[version-fallback] fetched version %s is not newer than pin %s; server rejection likely needs a library update — bump go.mau.fi/whatsmeow and rebuild",
			latest.String(), current.String(),
		)
		return
	}

	store.SetWAVersion(*latest)
	log.Printf("[version-fallback] applied WA web client version %s (was %s); reconnecting", latest.String(), current.String())

	if f.client == nil {
		log.Printf("[version-fallback] no client wired; version applied, next connect attempt will use it")
		return
	}
	if f.client.IsConnected() {
		f.client.Disconnect()
	}
	if err := f.client.Connect(); err != nil {
		log.Printf("[version-fallback] reconnect with version %s failed: %v", latest.String(), err)
		return
	}
	log.Printf(
		"[version-fallback] reconnected with version %s — QR login should proceed; remember to bump go.mau.fi/whatsmeow and rebuild for protocol changes",
		latest.String(),
	)
}

// Describe returns the fallback's current state for health/status surfaces.
func (f *VersionFallback) Describe() string {
	f.mu.Lock()
	defer f.mu.Unlock()
	return fmt.Sprintf(
		"enabled=%t pin=%s attempts=%d last_attempt=%s",
		f.enabled, store.GetWAVersion().String(), f.attempts,
		f.lastAttempt.Format(time.RFC3339),
	)
}
