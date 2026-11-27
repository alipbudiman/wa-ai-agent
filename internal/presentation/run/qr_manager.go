package eventsrunner

import (
	"context"
	"errors"
	"fmt"
	"log"
	"runtime"
	"strings"
	"sync"
	"time"
	"unicode"

	"github.com/mdp/qrterminal/v3"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types/events"
)

// qrSessionClient is the subset of *whatsmeow.Client driven by qrSessionManager.
// Using an interface allows deterministic unit tests without live WhatsApp sockets.
type qrSessionClient interface {
	HasSession() bool
	IsConnected() bool
	IsLoggedIn() bool
	GetQRChannel(ctx context.Context) (<-chan whatsmeow.QRChannelItem, error)
	PairPhone(ctx context.Context, phone string, showPushNotification bool, clientType whatsmeow.PairClientType, clientDisplayName string) (string, error)
	Connect() error
	Disconnect()
}

type whatsmeowQRAdapter struct {
	client *whatsmeow.Client
}

func (a whatsmeowQRAdapter) HasSession() bool {
	return a.client != nil && a.client.Store != nil && a.client.Store.ID != nil
}

func (a whatsmeowQRAdapter) IsConnected() bool {
	return a.client != nil && a.client.IsConnected()
}

func (a whatsmeowQRAdapter) IsLoggedIn() bool {
	return a.client != nil && a.client.IsLoggedIn()
}

func (a whatsmeowQRAdapter) GetQRChannel(ctx context.Context) (<-chan whatsmeow.QRChannelItem, error) {
	if a.client == nil {
		return nil, whatsmeow.ErrClientIsNil
	}
	return a.client.GetQRChannel(ctx)
}

func (a whatsmeowQRAdapter) PairPhone(ctx context.Context, phone string, showPushNotification bool, clientType whatsmeow.PairClientType, clientDisplayName string) (string, error) {
	if a.client == nil {
		return "", whatsmeow.ErrClientIsNil
	}
	return a.client.PairPhone(ctx, phone, showPushNotification, clientType, clientDisplayName)
}

func (a whatsmeowQRAdapter) Connect() error {
	if a.client == nil {
		return whatsmeow.ErrClientIsNil
	}
	return a.client.Connect()
}

func (a whatsmeowQRAdapter) Disconnect() {
	if a.client != nil {
		a.client.Disconnect()
	}
}

func deviceOSName() string {
	switch runtime.GOOS {
	case "windows":
		return "Windows"
	case "darwin":
		return "Mac OS"
	default:
		return "Linux"
	}
}

// pairClientDisplayName returns a WhatsApp-accepted "Browser (OS)" string.
// WhatsApp validates this string on PairPhone and rejects unknown OS names like "Darwin".
func pairClientDisplayName() string {
	return fmt.Sprintf("Chrome (%s)", deviceOSName())
}

// normalizePairingPhone strips formatting characters and validates international format
// required by whatsmeow.Client.PairPhone (digits only, no leading 0, 8-15 digits).
func normalizePairingPhone(raw string) (string, error) {
	var b strings.Builder
	for _, r := range strings.TrimSpace(raw) {
		if unicode.IsDigit(r) {
			b.WriteRune(r)
		}
	}
	cleaned := b.String()
	if len(cleaned) < 8 || len(cleaned) > 15 || strings.HasPrefix(cleaned, "0") {
		return "", ErrInvalidPairingPhone
	}
	return cleaned, nil
}

func formatPairingCode(code string) string {
	trimmed := strings.TrimSpace(code)
	if len(trimmed) == 8 && !strings.Contains(trimmed, "-") {
		return trimmed[:4] + "-" + trimmed[4:]
	}
	return trimmed
}

type qrSessionManager struct {
	client qrSessionClient

	// opMu serializes blocking lifecycle operations (Start, Refresh, PairPhone, Stop)
	// so disconnect/connect cycles never overlap across goroutines.
	opMu sync.Mutex

	// mu protects lightweight in-memory state accessed by consumeQR and HTTP polls.
	mu                       sync.Mutex
	runCtx                   context.Context
	qrCancel                 context.CancelFunc
	qrDoneCh                 chan struct{}
	qrGen                    uint64
	qrReadyCh                chan struct{}
	qrReadyGen               uint64
	qrReady                  bool
	sessionStartedAt         time.Time
	pairingGen               uint64
	pairingCode              string
	pairingPhone             string
	lastRefreshAt            time.Time
	lastViewerPollAt         time.Time
	autoRetryTimer           *time.Timer
	printTerminalQR          bool
	manualRefreshCooldown    time.Duration
	autoRetryDelay           time.Duration
	clientOutdatedRetryDelay time.Duration
	viewerActiveWindow       time.Duration
	autoWakeCooldown         time.Duration
	pairReadyTimeout         time.Duration
	pairReuseWindow          time.Duration
	teardownWait             time.Duration
	teardownSettle           time.Duration
}

func newQRSessionManager(client qrSessionClient, printTerminalQR bool) *qrSessionManager {
	return &qrSessionManager{
		client:                   client,
		printTerminalQR:          printTerminalQR,
		manualRefreshCooldown:    2 * time.Second,
		autoRetryDelay:           2 * time.Second,
		clientOutdatedRetryDelay: 4 * time.Second,
		viewerActiveWindow:       30 * time.Second,
		autoWakeCooldown:         4 * time.Second,
		pairReadyTimeout:         15 * time.Second,
		pairReuseWindow:          45 * time.Second,
		teardownWait:             1 * time.Second,
		teardownSettle:           200 * time.Millisecond,
	}
}

func (m *qrSessionManager) Start(ctx context.Context) error {
	m.opMu.Lock()
	defer m.opMu.Unlock()

	if m.client == nil {
		setQRLoginState(QRStateError, "", "whatsapp client is not initialized")
		return errors.New("whatsapp client is not initialized")
	}

	m.mu.Lock()
	m.runCtx = ctx
	m.mu.Unlock()

	if !m.client.HasSession() {
		return m.startQRSessionOp()
	}

	setQRLoginState(QRStateAlreadyLoggedIn, "", "session already authenticated, connecting...")
	if err := m.client.Connect(); err != nil && !errors.Is(err, whatsmeow.ErrAlreadyConnected) {
		setQRLoginState(QRStateError, "", fmt.Sprintf("failed to connect WhatsApp client: %v", err))
		return fmt.Errorf("connect whatsapp client: %w", err)
	}

	setQRLoginState(QRStateConnected, "", "WhatsApp client connected")
	return nil
}

func (m *qrSessionManager) Stop() {
	m.opMu.Lock()
	defer m.opMu.Unlock()

	m.teardownQRSessionOp()

	m.mu.Lock()
	m.runCtx = nil
	m.mu.Unlock()
}

// Refresh starts a brand-new QR login session (or reports connected if already
// authenticated). Manual clicks pass force=true; background auto-recovery
// passes force=false.
func (m *qrSessionManager) Refresh(_ context.Context, force bool) (QRLoginState, error) {
	m.opMu.Lock()
	defer m.opMu.Unlock()

	m.mu.Lock()
	runCtx := m.runCtx
	if force {
		m.lastViewerPollAt = time.Now()
	}
	lastRefreshAt := m.lastRefreshAt
	m.mu.Unlock()

	if m.client == nil || runCtx == nil || runCtx.Err() != nil {
		return GetQRLoginState(), ErrQRRunnerUnavailable
	}

	if m.client.HasSession() {
		if m.client.IsLoggedIn() || m.client.IsConnected() {
			m.mu.Lock()
			m.stopTimersLocked()
			m.clearPairingLocked()
			m.mu.Unlock()
			setQRLoginState(QRStateConnected, "", "WhatsApp client connected")
			return GetQRLoginState(), nil
		}

		setQRLoginState(QRStateAlreadyLoggedIn, "", "restoring authenticated WhatsApp session...")
		if err := m.client.Connect(); err != nil && !errors.Is(err, whatsmeow.ErrAlreadyConnected) {
			setQRLoginState(QRStateError, "", fmt.Sprintf("failed to reconnect WhatsApp client: %v", err))
			return GetQRLoginState(), err
		}
		setQRLoginState(QRStateConnected, "", "WhatsApp client connected")
		return GetQRLoginState(), nil
	}

	current := GetQRLoginState()
	now := time.Now()
	if !force {
		if current.State == QRStateScanRequired || current.State == QRStatePairingCode || current.State == QRStateAwaitingScan {
			return current, nil
		}
		if !lastRefreshAt.IsZero() && now.Sub(lastRefreshAt) < m.autoWakeCooldown {
			return current, nil
		}
	} else {
		if current.State == QRStateAwaitingScan && !lastRefreshAt.IsZero() && now.Sub(lastRefreshAt) < m.manualRefreshCooldown {
			return current, nil
		}
	}

	if err := m.startQRSessionOp(); err != nil {
		return GetQRLoginState(), err
	}

	return GetQRLoginState(), nil
}

// PairPhone obtains an 8-character WhatsApp companion pairing code.
// If a fresh, connected QR websocket is already live, it pairs directly on that
// socket to avoid unnecessary disconnect/reconnect races. Otherwise it cleanly
// tears down any stale session, opens a fresh login socket, waits for QR/handshake
// readiness, and calls PairPhone (with one automatic retry on ErrNotConnected).
func (m *qrSessionManager) PairPhone(reqCtx context.Context, rawPhone string) (QRLoginState, error) {
	phone, err := normalizePairingPhone(rawPhone)
	if err != nil {
		return GetQRLoginState(), err
	}

	m.opMu.Lock()
	defer m.opMu.Unlock()

	m.mu.Lock()
	runCtx := m.runCtx
	m.lastViewerPollAt = time.Now()
	m.mu.Unlock()

	if m.client == nil || runCtx == nil || runCtx.Err() != nil {
		return GetQRLoginState(), ErrQRRunnerUnavailable
	}

	if m.client.HasSession() {
		if m.client.IsLoggedIn() || m.client.IsConnected() {
			m.mu.Lock()
			m.stopTimersLocked()
			m.clearPairingLocked()
			m.mu.Unlock()
			setQRLoginState(QRStateConnected, "", "WhatsApp client connected")
			return GetQRLoginState(), nil
		}
		if connErr := m.client.Connect(); connErr != nil && !errors.Is(connErr, whatsmeow.ErrAlreadyConnected) {
			setQRLoginState(QRStateError, "", fmt.Sprintf("failed to reconnect WhatsApp client: %v", connErr))
			return GetQRLoginState(), connErr
		}
		setQRLoginState(QRStateConnected, "", "WhatsApp client connected")
		return GetQRLoginState(), nil
	}

	const maxAttempts = 2
	var lastErr error
	for attempt := 1; attempt <= maxAttempts; attempt++ {
		forceFresh := attempt > 1
		gen, err := m.ensureLiveLoginSocketOp(reqCtx, runCtx, forceFresh)
		if err != nil {
			lastErr = err
			continue
		}

		pairCtx, cancelPair := context.WithTimeout(runCtx, 25*time.Second)
		code, err := m.client.PairPhone(pairCtx, phone, true, whatsmeow.PairClientChrome, pairClientDisplayName())
		cancelPair()
		if err != nil {
			lastErr = err
			log.Printf("[qr-manager] PairPhone attempt %d/%d for %s failed: %v", attempt, maxAttempts, phone, err)
			if errors.Is(err, whatsmeow.ErrNotConnected) && attempt < maxAttempts {
				continue
			}
			setQRLoginState(QRStateError, "", fmt.Sprintf("Pairing code failed: %v", err))
			return GetQRLoginState(), fmt.Errorf("pair phone: %w", err)
		}

		formatted := formatPairingCode(code)

		m.mu.Lock()
		if m.qrGen != gen {
			m.mu.Unlock()
			return GetQRLoginState(), nil
		}
		m.pairingGen = gen
		m.pairingCode = formatted
		m.pairingPhone = phone
		m.mu.Unlock()

		expiresAt := time.Now().Add(150 * time.Second)
		setQRLoginStateFull(
			QRStatePairingCode,
			"",
			formatted,
			phone,
			fmt.Sprintf("Enter pairing code %s on WhatsApp (%s) > Linked Devices > Link with phone number", formatted, phone),
			expiresAt,
		)
		log.Printf("[qr-manager] generated pairing code for %s (attempt %d)", phone, attempt)

		return GetQRLoginState(), nil
	}

	setQRLoginState(QRStateError, "", fmt.Sprintf("Pairing code failed: %v", lastErr))
	return GetQRLoginState(), fmt.Errorf("pair phone: %w", lastErr)
}

func (m *qrSessionManager) ensureLiveLoginSocketOp(reqCtx, runCtx context.Context, forceFresh bool) (uint64, error) {
	if !forceFresh {
		m.mu.Lock()
		canReuse := m.qrReady &&
			m.qrGen > 0 &&
			!m.sessionStartedAt.IsZero() &&
			time.Since(m.sessionStartedAt) < m.pairReuseWindow &&
			m.client.IsConnected()
		gen := m.qrGen
		m.mu.Unlock()

		if canReuse {
			log.Printf("[qr-manager] reusing live connected QR socket (gen=%d) for PairPhone", gen)
			return gen, nil
		}
	}

	if err := m.startQRSessionOp(); err != nil {
		return 0, err
	}

	m.mu.Lock()
	gen := m.qrGen
	readyCh := m.qrReadyCh
	readyTimeout := m.pairReadyTimeout
	m.mu.Unlock()

	waitCtx, cancelWait := context.WithTimeout(runCtx, readyTimeout)
	defer cancelWait()

	select {
	case <-readyCh:
	case <-reqCtx.Done():
		return 0, reqCtx.Err()
	case <-waitCtx.Done():
		return 0, errors.New("timed out waiting for WhatsApp login socket to become ready")
	}

	if !m.isCurrentGen(gen) {
		return 0, errors.New("pairing session superseded by a newer refresh")
	}
	if !m.client.IsConnected() {
		return 0, whatsmeow.ErrNotConnected
	}

	return gen, nil
}

// NotifyViewerActive marks dashboard viewer presence and wakes up an expired
// or logged-out QR session in the background without blocking the HTTP poll.
func (m *qrSessionManager) NotifyViewerActive() {
	m.mu.Lock()
	m.lastViewerPollAt = time.Now()
	runCtx := m.runCtx
	client := m.client
	lastRefresh := m.lastRefreshAt
	cooldown := m.autoWakeCooldown
	m.mu.Unlock()

	if client == nil || runCtx == nil || runCtx.Err() != nil || client.HasSession() {
		return
	}

	current := GetQRLoginState()
	switch current.State {
	case QRStateTimeout, QRStateLoggedOut, QRStateQREvent, QRStateDisconnected:
		if !lastRefresh.IsZero() && time.Since(lastRefresh) < cooldown {
			return
		}
		go func() {
			if _, err := m.Refresh(runCtx, false); err != nil {
				log.Printf("[qr-manager] auto-wake refresh failed: %v", err)
			}
		}()
	}
}

// HandleLifecycleEvent keeps QR login state synchronized with whatsmeow runtime
// connection and logout events.
func (m *qrSessionManager) HandleLifecycleEvent(evt any) {
	switch evt.(type) {
	case *events.PairSuccess:
		m.mu.Lock()
		m.stopTimersLocked()
		m.clearPairingLocked()
		m.mu.Unlock()
		setQRLoginState(QRStateConnected, "", "WhatsApp paired and connected")

	case *events.Connected:
		// Only transition to connected when a real authenticated session exists;
		// unauthenticated QR handshakes also emit websocket connections.
		if m.client != nil && m.client.HasSession() {
			m.mu.Lock()
			m.stopTimersLocked()
			m.clearPairingLocked()
			m.mu.Unlock()
			setQRLoginState(QRStateConnected, "", "WhatsApp client connected")
		}

	case *events.LoggedOut:
		m.mu.Lock()
		m.stopTimersLocked()
		m.clearPairingLocked()
		m.qrGen++
		gen := m.qrGen
		viewerActive := m.isViewerActiveLocked()
		m.mu.Unlock()

		setQRLoginState(QRStateLoggedOut, "", "WhatsApp session logged out. Generating new QR code...")
		if viewerActive {
			m.scheduleAutoRefresh(gen, m.autoRetryDelay)
		}
	}
}

// teardownQRSessionOp cleanly stops any previous GetQRChannel goroutine BEFORE
// opening a new websocket.
//
// Order matters critically because of whatsmeow/qrchan.go:
//   - If client.Disconnect() is called FIRST, qrchan's emitQRs exits via
//     expectedDisconnect WITHOUT marking qrc.closed=true or removing its event
//     handler. That leaves a zombie handler registered on client that later
//     fires on the NEW socket's *events.QR and immediately disconnects the NEW
//     socket!
//   - Calling oldCancel() FIRST wakes emitQRs on <-qrc.ctx.Done(), which sets
//     qrc.closed=true, closes qrc.output (waking oldDone), removes qrc.handlerID,
//     and disconnects the OLD socket cleanly BEFORE we ever open a new socket.
//
// Caller must hold m.opMu (and NOT m.mu).
func (m *qrSessionManager) teardownQRSessionOp() {
	m.mu.Lock()
	m.stopTimersLocked()
	m.clearPairingLocked()

	oldCancel := m.qrCancel
	oldDone := m.qrDoneCh
	m.qrCancel = nil
	m.qrDoneCh = nil
	m.qrReady = false
	m.qrGen++
	m.mu.Unlock()

	// Step 1: Cancel old QR context FIRST while client is still connected so
	// whatsmeow's qrChannel enters ctx.Done(), marks closed=true, removes its
	// event handler, closes output, and disconnects the OLD socket.
	if oldCancel != nil {
		oldCancel()
	}

	// Step 2: Wait for consumeQR to observe the closed channel, and wait for
	// qrChannel's Disconnect() call to finish turning IsConnected() false.
	if oldDone != nil {
		select {
		case <-oldDone:
		case <-time.After(m.teardownWait):
		}

		if m.client != nil && m.teardownWait > 0 {
			deadline := time.Now().Add(m.teardownWait)
			for m.client.IsConnected() && time.Now().Before(deadline) {
				time.Sleep(15 * time.Millisecond)
			}
		}

		if m.teardownSettle > 0 {
			time.Sleep(m.teardownSettle)
		}
	}

	// Step 3: Fallback disconnect if emitQRs was not running yet (e.g. still awaiting first QR).
	if m.client != nil && m.client.IsConnected() {
		m.client.Disconnect()
	}
}

// startQRSessionOp tears down any previous QR session and starts a fresh
// GetQRChannel + Connect cycle. Caller must hold m.opMu (and NOT m.mu).
func (m *qrSessionManager) startQRSessionOp() error {
	m.mu.Lock()
	runCtx := m.runCtx
	m.mu.Unlock()

	if runCtx == nil || runCtx.Err() != nil {
		return ErrQRRunnerUnavailable
	}

	m.teardownQRSessionOp()

	qrCtx, cancel := context.WithCancel(runCtx)
	doneCh := make(chan struct{})
	readyCh := make(chan struct{})

	m.mu.Lock()
	m.qrGen++
	gen := m.qrGen
	m.qrCancel = cancel
	m.qrDoneCh = doneCh
	m.qrReadyCh = readyCh
	m.qrReadyGen = gen
	m.qrReady = false
	m.sessionStartedAt = time.Now()
	m.lastRefreshAt = m.sessionStartedAt
	m.mu.Unlock()

	setQRLoginState(QRStateAwaitingScan, "", "waiting for QR code from WhatsApp")

	qrChan, err := m.client.GetQRChannel(qrCtx)
	if errors.Is(err, whatsmeow.ErrQRAlreadyConnected) {
		m.client.Disconnect()
		qrChan, err = m.client.GetQRChannel(qrCtx)
	}
	if errors.Is(err, whatsmeow.ErrQRStoreContainsID) {
		cancel()
		close(doneCh)
		m.mu.Lock()
		if m.qrGen == gen {
			m.qrCancel = nil
			m.qrDoneCh = nil
		}
		m.mu.Unlock()
		setQRLoginState(QRStateAlreadyLoggedIn, "", "session already authenticated")
		if connErr := m.client.Connect(); connErr != nil && !errors.Is(connErr, whatsmeow.ErrAlreadyConnected) {
			setQRLoginState(QRStateError, "", fmt.Sprintf("failed to connect WhatsApp client: %v", connErr))
			return fmt.Errorf("connect whatsapp client: %w", connErr)
		}
		setQRLoginState(QRStateConnected, "", "WhatsApp client connected")
		return nil
	}
	if err != nil {
		cancel()
		close(doneCh)
		m.mu.Lock()
		if m.qrGen == gen {
			m.qrCancel = nil
			m.qrDoneCh = nil
		}
		m.mu.Unlock()
		setQRLoginState(QRStateError, "", fmt.Sprintf("failed to create QR channel: %v", err))
		return fmt.Errorf("get QR channel: %w", err)
	}

	go m.consumeQR(qrCtx, gen, qrChan, doneCh)

	if err := m.client.Connect(); err != nil && !errors.Is(err, whatsmeow.ErrAlreadyConnected) {
		cancel()
		m.mu.Lock()
		m.qrGen++
		m.qrCancel = nil
		m.mu.Unlock()
		setQRLoginState(QRStateError, "", fmt.Sprintf("failed to connect WhatsApp client: %v", err))
		return fmt.Errorf("connect whatsapp client: %w", err)
	}

	return nil
}

func (m *qrSessionManager) signalQRReady(gen uint64) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.qrReadyGen == gen && m.qrReadyCh != nil {
		m.qrReady = true
		select {
		case <-m.qrReadyCh:
		default:
			close(m.qrReadyCh)
		}
	}
}

func (m *qrSessionManager) isPairingActiveForGen(gen uint64) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.pairingGen == gen && m.pairingCode != ""
}

func (m *qrSessionManager) clearPairingLocked() {
	m.pairingGen = 0
	m.pairingCode = ""
	m.pairingPhone = ""
}

func (m *qrSessionManager) consumeQR(qrCtx context.Context, gen uint64, qrChan <-chan whatsmeow.QRChannelItem, doneCh chan struct{}) {
	defer close(doneCh)

	terminalEventSeen := false

	for evt := range qrChan {
		if !m.isCurrentGen(gen) {
			return
		}

		switch evt.Event {
		case whatsmeow.QRChannelEventCode:
			m.signalQRReady(gen)
			// While a phone pairing code is active on this same websocket session,
			// keep displaying the pairing code instead of clobbering it every 20s
			// when WhatsApp rotates background QR frames.
			if m.isPairingActiveForGen(gen) {
				continue
			}

			var expiresAt time.Time
			if evt.Timeout > 0 {
				expiresAt = time.Now().Add(evt.Timeout)
			}
			setQRLoginStateWithExpiry(QRStateScanRequired, evt.Code, "Scan QR code with WhatsApp mobile app", expiresAt)
			if m.printTerminalQR {
				qrterminal.GenerateHalfBlock(evt.Code, qrterminal.L, log.Writer())
				fmt.Println("Scan the QR code above to log in to WhatsApp")
			}

		case whatsmeow.QRChannelSuccess.Event:
			terminalEventSeen = true
			m.mu.Lock()
			m.clearPairingLocked()
			m.mu.Unlock()
			setQRLoginState(QRStateConnected, "", "WhatsApp login succeeded")
			log.Printf("QR event: success")
			return

		case whatsmeow.QRChannelTimeout.Event:
			terminalEventSeen = true
			wasPairing := m.isPairingActiveForGen(gen)
			m.mu.Lock()
			m.clearPairingLocked()
			m.qrReady = false
			m.mu.Unlock()
			log.Printf("QR event: timeout")
			if wasPairing {
				setQRLoginState(QRStateTimeout, "", "Pairing code expired. Request a new Pair Code or click Refresh QR.")
				return
			}
			if m.isViewerActive() {
				setQRLoginState(QRStateTimeout, "", "QR code expired. Generating a new QR code...")
				m.scheduleAutoRefresh(gen, m.autoRetryDelay)
			} else {
				setQRLoginState(QRStateTimeout, "", "QR code expired. Click Refresh QR to generate a new code.")
			}
			return

		case whatsmeow.QRChannelClientOutdated.Event:
			terminalEventSeen = true
			m.mu.Lock()
			m.clearPairingLocked()
			m.qrReady = false
			m.mu.Unlock()
			log.Printf("QR event: %s", evt.Event)
			setQRLoginState(QRStateError, "", "WhatsApp client version outdated. Refreshing QR automatically...")
			m.scheduleAutoRefresh(gen, m.clientOutdatedRetryDelay)
			return

		case whatsmeow.QRChannelScannedWithoutMultidevice.Event:
			terminalEventSeen = true
			m.mu.Lock()
			m.clearPairingLocked()
			m.qrReady = false
			m.mu.Unlock()
			log.Printf("QR event: %s", evt.Event)
			setQRLoginState(QRStateError, "", "Enable Linked Devices (multi-device) on your phone, then click Refresh QR.")
			return

		case whatsmeow.QRChannelErrUnexpectedEvent.Event:
			terminalEventSeen = true
			m.mu.Lock()
			m.clearPairingLocked()
			m.qrReady = false
			m.mu.Unlock()
			log.Printf("QR event: %s", evt.Event)
			if m.client.HasSession() && (m.client.IsLoggedIn() || m.client.IsConnected()) {
				setQRLoginState(QRStateConnected, "", "WhatsApp client connected")
				return
			}
			if m.isViewerActive() {
				setQRLoginState(QRStateTimeout, "", "QR session interrupted. Generating a new QR code...")
				m.scheduleAutoRefresh(gen, m.autoRetryDelay)
			} else {
				setQRLoginState(QRStateTimeout, "", "QR session interrupted. Click Refresh QR to generate a new code.")
			}
			return

		case whatsmeow.QRChannelEventError:
			terminalEventSeen = true
			m.mu.Lock()
			m.clearPairingLocked()
			m.qrReady = false
			m.mu.Unlock()
			setQRLoginState(QRStateError, "", fmt.Sprintf("QR error: %v. Click Refresh QR to retry.", evt.Error))
			log.Printf("QR error: %v", evt.Error)
			return

		default:
			setQRLoginState(QRStateQREvent, "", fmt.Sprintf("QR event: %s", evt.Event))
			log.Printf("QR event: %s", evt.Event)
		}
	}

	// Channel closed without an explicit terminal event (e.g. abrupt socket close).
	if !terminalEventSeen && m.isCurrentGen(gen) && qrCtx.Err() == nil && !m.client.HasSession() {
		m.mu.Lock()
		m.clearPairingLocked()
		m.qrReady = false
		m.mu.Unlock()
		if m.isViewerActive() {
			setQRLoginState(QRStateTimeout, "", "QR connection closed. Generating a new QR code...")
			m.scheduleAutoRefresh(gen, m.autoRetryDelay)
		} else {
			setQRLoginState(QRStateTimeout, "", "QR connection closed. Click Refresh QR to generate a new code.")
		}
	}
}

func (m *qrSessionManager) scheduleAutoRefresh(expectedGen uint64, delay time.Duration) {
	m.mu.Lock()
	defer m.mu.Unlock()

	if m.qrGen != expectedGen || m.runCtx == nil || m.runCtx.Err() != nil {
		return
	}

	m.stopTimersLocked()
	runCtx := m.runCtx
	m.autoRetryTimer = time.AfterFunc(delay, func() {
		if !m.isCurrentGen(expectedGen) || runCtx.Err() != nil {
			return
		}
		if _, err := m.Refresh(runCtx, false); err != nil {
			log.Printf("[qr-manager] scheduled auto-refresh failed: %v", err)
		}
	})
}

func (m *qrSessionManager) stopTimersLocked() {
	if m.autoRetryTimer != nil {
		m.autoRetryTimer.Stop()
		m.autoRetryTimer = nil
	}
}

func (m *qrSessionManager) isCurrentGen(gen uint64) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.qrGen == gen
}

func (m *qrSessionManager) isViewerActive() bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.isViewerActiveLocked()
}

func (m *qrSessionManager) isViewerActiveLocked() bool {
	return !m.lastViewerPollAt.IsZero() && time.Since(m.lastViewerPollAt) <= m.viewerActiveWindow
}
