package eventsrunner

import (
	"context"
	"errors"
	"sync"
	"time"
)

const (
	QRStateIdle            = "idle"
	QRStateInitializing    = "initializing"
	QRStateAwaitingScan    = "awaiting_scan"
	QRStateScanRequired    = "scan_required"
	QRStateTimeout         = "timeout"
	QRStateLoggedOut       = "logged_out"
	QRStateConnected       = "connected"
	QRStateAlreadyLoggedIn = "already_logged_in"
	QRStateError           = "error"
	QRStateQREvent         = "qr_event"
	QRStateDisconnecting   = "disconnecting"
	QRStateDisconnected    = "disconnected"
)

var errQRRunnerUnavailable = errors.New("whatsapp runner is not active yet")

type QRLoginState struct {
	State      string `json:"state"`
	Code       string `json:"code,omitempty"`
	Message    string `json:"message,omitempty"`
	CanRefresh bool   `json:"can_refresh"`
	ExpiresAt  string `json:"expires_at,omitempty"`
	UpdatedAt  string `json:"updated_at"`
}

type qrRefreshFunc func(ctx context.Context, force bool) (QRLoginState, error)
type qrViewerActiveFunc func()

type qrLoginStateStore struct {
	mu             sync.RWMutex
	state          QRLoginState
	refreshFn      qrRefreshFunc
	viewerActiveFn qrViewerActiveFunc
}

var globalQRLoginState = &qrLoginStateStore{
	state: QRLoginState{
		State:      QRStateIdle,
		Message:    "bot runner is not started yet",
		CanRefresh: false,
		UpdatedAt:  time.Now().UTC().Format(time.RFC3339),
	},
}

func isQRStateRefreshable(state string) bool {
	switch state {
	case QRStateScanRequired, QRStateAwaitingScan, QRStateTimeout, QRStateLoggedOut, QRStateError, QRStateQREvent, QRStateDisconnected:
		return true
	default:
		return false
	}
}

func setQRLoginState(state, code, message string) {
	setQRLoginStateWithExpiry(state, code, message, time.Time{})
}

func setQRLoginStateWithExpiry(state, code, message string, expiresAt time.Time) {
	globalQRLoginState.mu.Lock()
	defer globalQRLoginState.mu.Unlock()

	expiresStr := ""
	if !expiresAt.IsZero() {
		expiresStr = expiresAt.UTC().Format(time.RFC3339)
	}

	globalQRLoginState.state = QRLoginState{
		State:      state,
		Code:       code,
		Message:    message,
		CanRefresh: isQRStateRefreshable(state),
		ExpiresAt:  expiresStr,
		UpdatedAt:  time.Now().UTC().Format(time.RFC3339),
	}
}

func GetQRLoginState() QRLoginState {
	globalQRLoginState.mu.RLock()
	defer globalQRLoginState.mu.RUnlock()

	return globalQRLoginState.state
}

func registerQRController(refreshFn qrRefreshFunc, viewerActiveFn qrViewerActiveFunc) {
	globalQRLoginState.mu.Lock()
	defer globalQRLoginState.mu.Unlock()

	globalQRLoginState.refreshFn = refreshFn
	globalQRLoginState.viewerActiveFn = viewerActiveFn
}

func clearQRController() {
	registerQRController(nil, nil)
}

// RefreshQRLogin triggers a fresh WhatsApp QR login session on demand (used by
// POST /api/bot/qr/refresh). If the bot is already authenticated, it returns
// the current connected state without disconnecting.
func RefreshQRLogin(ctx context.Context) (QRLoginState, error) {
	globalQRLoginState.mu.RLock()
	fn := globalQRLoginState.refreshFn
	globalQRLoginState.mu.RUnlock()

	if fn == nil {
		return GetQRLoginState(), errQRRunnerUnavailable
	}

	return fn(ctx, true)
}

// NotifyQRViewerActive records that a dashboard viewer is actively polling
// /api/bot/qr/status. When the QR session previously timed out while idle,
// this automatically wakes up a fresh QR session so the user never sees a
// permanently stuck timeout screen.
func NotifyQRViewerActive() {
	globalQRLoginState.mu.RLock()
	fn := globalQRLoginState.viewerActiveFn
	globalQRLoginState.mu.RUnlock()

	if fn != nil {
		fn()
	}
}
