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
	QRStatePairingCode     = "pairing_code"
	QRStateTimeout         = "timeout"
	QRStateLoggedOut       = "logged_out"
	QRStateConnected       = "connected"
	QRStateAlreadyLoggedIn = "already_logged_in"
	QRStateError           = "error"
	QRStateQREvent         = "qr_event"
	QRStateDisconnecting   = "disconnecting"
	QRStateDisconnected    = "disconnected"
)

var (
	ErrQRRunnerUnavailable = errors.New("whatsapp runner is not active yet")
	ErrInvalidPairingPhone = errors.New("phone number must use international format without leading 0 or + (e.g. 6281234567890)")
)

type QRLoginState struct {
	State        string `json:"state"`
	Code         string `json:"code,omitempty"`
	QRImageData  string `json:"qr_image_data,omitempty"`
	PairingCode  string `json:"pairing_code,omitempty"`
	PairingPhone string `json:"pairing_phone,omitempty"`
	Message      string `json:"message,omitempty"`
	CanRefresh   bool   `json:"can_refresh"`
	ExpiresAt    string `json:"expires_at,omitempty"`
	UpdatedAt    string `json:"updated_at"`
}

type qrRefreshFunc func(ctx context.Context, force bool) (QRLoginState, error)
type qrPairPhoneFunc func(ctx context.Context, phone string) (QRLoginState, error)
type qrViewerActiveFunc func()

type qrLoginStateStore struct {
	mu             sync.RWMutex
	state          QRLoginState
	refreshFn      qrRefreshFunc
	pairPhoneFn    qrPairPhoneFunc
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
	case QRStateScanRequired, QRStatePairingCode, QRStateAwaitingScan, QRStateTimeout, QRStateLoggedOut, QRStateError, QRStateQREvent, QRStateDisconnected:
		return true
	default:
		return false
	}
}

func setQRLoginState(state, code, message string) {
	setQRLoginStateFull(state, code, "", "", message, time.Time{})
}

func setQRLoginStateWithExpiry(state, code, message string, expiresAt time.Time) {
	setQRLoginStateFull(state, code, "", "", message, expiresAt)
}

func setQRLoginStateFull(state, code, pairingCode, pairingPhone, message string, expiresAt time.Time) {
	qrImageData := ""
	if code != "" {
		if dataURI, err := encodeQRToSVGDataURI(code); err == nil {
			qrImageData = dataURI
		}
	}

	globalQRLoginState.mu.Lock()
	defer globalQRLoginState.mu.Unlock()

	expiresStr := ""
	if !expiresAt.IsZero() {
		expiresStr = expiresAt.UTC().Format(time.RFC3339)
	}

	globalQRLoginState.state = QRLoginState{
		State:        state,
		Code:         code,
		QRImageData:  qrImageData,
		PairingCode:  pairingCode,
		PairingPhone: pairingPhone,
		Message:      message,
		CanRefresh:   isQRStateRefreshable(state),
		ExpiresAt:    expiresStr,
		UpdatedAt:    time.Now().UTC().Format(time.RFC3339),
	}
}

func GetQRLoginState() QRLoginState {
	globalQRLoginState.mu.RLock()
	defer globalQRLoginState.mu.RUnlock()

	return globalQRLoginState.state
}

func registerQRController(refreshFn qrRefreshFunc, pairPhoneFn qrPairPhoneFunc, viewerActiveFn qrViewerActiveFunc) {
	globalQRLoginState.mu.Lock()
	defer globalQRLoginState.mu.Unlock()

	globalQRLoginState.refreshFn = refreshFn
	globalQRLoginState.pairPhoneFn = pairPhoneFn
	globalQRLoginState.viewerActiveFn = viewerActiveFn
}

func clearQRController() {
	registerQRController(nil, nil, nil)
}

// RefreshQRLogin triggers a fresh WhatsApp QR login session on demand (used by
// POST /api/bot/qr/refresh). If the bot is already authenticated, it returns
// the current connected state without disconnecting.
func RefreshQRLogin(ctx context.Context) (QRLoginState, error) {
	globalQRLoginState.mu.RLock()
	fn := globalQRLoginState.refreshFn
	globalQRLoginState.mu.RUnlock()

	if fn == nil {
		return GetQRLoginState(), ErrQRRunnerUnavailable
	}

	return fn(ctx, true)
}

// PairPhoneLogin requests an 8-character WhatsApp companion pairing code for
// the provided international phone number (used by POST /api/bot/qr/pair-phone).
func PairPhoneLogin(ctx context.Context, phone string) (QRLoginState, error) {
	globalQRLoginState.mu.RLock()
	fn := globalQRLoginState.pairPhoneFn
	globalQRLoginState.mu.RUnlock()

	if fn == nil {
		return GetQRLoginState(), ErrQRRunnerUnavailable
	}

	return fn(ctx, phone)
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
