package eventsrunner

import (
	"context"
	"errors"
	"fmt"
	"log"
	"sync"
	"time"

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

type qrSessionManager struct {
	client qrSessionClient

	mu                       sync.Mutex
	runCtx                   context.Context
	qrCancel                 context.CancelFunc
	qrGen                    uint64
	lastRefreshAt            time.Time
	lastViewerPollAt         time.Time
	autoRetryTimer           *time.Timer
	printTerminalQR          bool
	manualRefreshCooldown    time.Duration
	autoRetryDelay           time.Duration
	clientOutdatedRetryDelay time.Duration
	viewerActiveWindow       time.Duration
	autoWakeCooldown         time.Duration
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
	}
}

func (m *qrSessionManager) Start(ctx context.Context) error {
	m.mu.Lock()
	defer m.mu.Unlock()

	if m.client == nil {
		setQRLoginState(QRStateError, "", "whatsapp client is not initialized")
		return errors.New("whatsapp client is not initialized")
	}

	m.runCtx = ctx

	if !m.client.HasSession() {
		return m.startQRSessionLocked()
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
	m.mu.Lock()
	defer m.mu.Unlock()

	m.stopTimersLocked()
	if m.qrCancel != nil {
		m.qrCancel()
		m.qrCancel = nil
	}
	m.qrGen++
	m.runCtx = nil
}

// Refresh starts a brand-new QR login session (or reports connected if already
// authenticated). Manual clicks pass force=true; background auto-recovery
// passes force=false.
func (m *qrSessionManager) Refresh(_ context.Context, force bool) (QRLoginState, error) {
	m.mu.Lock()
	defer m.mu.Unlock()

	if m.client == nil || m.runCtx == nil || m.runCtx.Err() != nil {
		return GetQRLoginState(), errQRRunnerUnavailable
	}

	if force {
		m.lastViewerPollAt = time.Now()
	}

	if m.client.HasSession() {
		if m.client.IsLoggedIn() || m.client.IsConnected() {
			m.stopTimersLocked()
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
		if current.State == QRStateScanRequired || current.State == QRStateAwaitingScan {
			return current, nil
		}
		if !m.lastRefreshAt.IsZero() && now.Sub(m.lastRefreshAt) < m.autoWakeCooldown {
			return current, nil
		}
	} else {
		if current.State == QRStateAwaitingScan && !m.lastRefreshAt.IsZero() && now.Sub(m.lastRefreshAt) < m.manualRefreshCooldown {
			return current, nil
		}
	}

	if err := m.startQRSessionLocked(); err != nil {
		return GetQRLoginState(), err
	}

	return GetQRLoginState(), nil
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
		m.mu.Unlock()
		setQRLoginState(QRStateConnected, "", "WhatsApp paired and connected")

	case *events.Connected:
		// Only transition to connected when a real authenticated session exists;
		// unauthenticated QR handshakes also emit websocket connections.
		if m.client != nil && m.client.HasSession() {
			m.mu.Lock()
			m.stopTimersLocked()
			m.mu.Unlock()
			setQRLoginState(QRStateConnected, "", "WhatsApp client connected")
		}

	case *events.LoggedOut:
		m.mu.Lock()
		m.stopTimersLocked()
		if m.qrCancel != nil {
			m.qrCancel()
			m.qrCancel = nil
		}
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

func (m *qrSessionManager) startQRSessionLocked() error {
	if m.runCtx == nil || m.runCtx.Err() != nil {
		return errQRRunnerUnavailable
	}

	m.stopTimersLocked()
	if m.qrCancel != nil {
		m.qrCancel()
		m.qrCancel = nil
	}

	// GetQRChannel requires the websocket to be disconnected first.
	if m.client.IsConnected() {
		m.client.Disconnect()
	}

	m.qrGen++
	gen := m.qrGen
	m.lastRefreshAt = time.Now()

	qrCtx, cancel := context.WithCancel(m.runCtx)
	m.qrCancel = cancel

	setQRLoginState(QRStateAwaitingScan, "", "waiting for QR code from WhatsApp")

	qrChan, err := m.client.GetQRChannel(qrCtx)
	if errors.Is(err, whatsmeow.ErrQRAlreadyConnected) {
		m.client.Disconnect()
		qrChan, err = m.client.GetQRChannel(qrCtx)
	}
	if errors.Is(err, whatsmeow.ErrQRStoreContainsID) {
		cancel()
		m.qrCancel = nil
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
		m.qrCancel = nil
		setQRLoginState(QRStateError, "", fmt.Sprintf("failed to create QR channel: %v", err))
		return fmt.Errorf("get QR channel: %w", err)
	}

	go m.consumeQR(qrCtx, gen, qrChan)

	if err := m.client.Connect(); err != nil && !errors.Is(err, whatsmeow.ErrAlreadyConnected) {
		cancel()
		m.qrCancel = nil
		m.qrGen++
		setQRLoginState(QRStateError, "", fmt.Sprintf("failed to connect WhatsApp client: %v", err))
		return fmt.Errorf("connect whatsapp client: %w", err)
	}

	return nil
}

func (m *qrSessionManager) consumeQR(qrCtx context.Context, gen uint64, qrChan <-chan whatsmeow.QRChannelItem) {
	terminalEventSeen := false

	for evt := range qrChan {
		if !m.isCurrentGen(gen) {
			return
		}

		switch evt.Event {
		case whatsmeow.QRChannelEventCode:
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
			setQRLoginState(QRStateConnected, "", "WhatsApp QR login succeeded")
			log.Printf("QR event: success")
			return

		case whatsmeow.QRChannelTimeout.Event:
			terminalEventSeen = true
			log.Printf("QR event: timeout")
			if m.isViewerActive() {
				setQRLoginState(QRStateTimeout, "", "QR code expired. Generating a new QR code...")
				m.scheduleAutoRefresh(gen, m.autoRetryDelay)
			} else {
				setQRLoginState(QRStateTimeout, "", "QR code expired. Click Refresh QR to generate a new code.")
			}
			return

		case whatsmeow.QRChannelClientOutdated.Event:
			terminalEventSeen = true
			log.Printf("QR event: %s", evt.Event)
			setQRLoginState(QRStateError, "", "WhatsApp client version outdated. Refreshing QR automatically...")
			m.scheduleAutoRefresh(gen, m.clientOutdatedRetryDelay)
			return

		case whatsmeow.QRChannelScannedWithoutMultidevice.Event:
			terminalEventSeen = true
			log.Printf("QR event: %s", evt.Event)
			setQRLoginState(QRStateError, "", "Enable Linked Devices (multi-device) on your phone, then click Refresh QR.")
			return

		case whatsmeow.QRChannelErrUnexpectedEvent.Event:
			terminalEventSeen = true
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
