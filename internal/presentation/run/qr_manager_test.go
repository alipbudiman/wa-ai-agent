package eventsrunner

import (
	"context"
	"sync"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types/events"
)

type fakeQRClient struct {
	mu              sync.Mutex
	hasSession      bool
	connected       bool
	loggedIn        bool
	connectCalls    int
	disconnectCalls int
	qrChannels      []chan whatsmeow.QRChannelItem
}

func (f *fakeQRClient) HasSession() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.hasSession
}

func (f *fakeQRClient) IsConnected() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.connected
}

func (f *fakeQRClient) IsLoggedIn() bool {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.loggedIn
}

func (f *fakeQRClient) GetQRChannel(_ context.Context) (<-chan whatsmeow.QRChannelItem, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.connected {
		return nil, whatsmeow.ErrQRAlreadyConnected
	}
	if f.hasSession {
		return nil, whatsmeow.ErrQRStoreContainsID
	}
	ch := make(chan whatsmeow.QRChannelItem, 8)
	f.qrChannels = append(f.qrChannels, ch)
	return ch, nil
}

func (f *fakeQRClient) Connect() error {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.connectCalls++
	f.connected = true
	return nil
}

func (f *fakeQRClient) Disconnect() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.disconnectCalls++
	f.connected = false
}

func (f *fakeQRClient) channelCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.qrChannels)
}

func (f *fakeQRClient) channel(index int) chan whatsmeow.QRChannelItem {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.qrChannels[index]
}

func waitForCondition(t *testing.T, timeout time.Duration, check func() bool, desc string) {
	t.Helper()
	deadline := time.Now().Add(timeout)
	for time.Now().Before(deadline) {
		if check() {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for: %s (state=%+v)", desc, GetQRLoginState())
}

func newTestQRManager(client qrSessionClient) *qrSessionManager {
	m := newQRSessionManager(client, false)
	m.manualRefreshCooldown = 20 * time.Millisecond
	m.autoRetryDelay = 40 * time.Millisecond
	m.clientOutdatedRetryDelay = 40 * time.Millisecond
	m.viewerActiveWindow = 2 * time.Second
	m.autoWakeCooldown = 20 * time.Millisecond
	return m
}

func TestQRManager_DoesNotMarkConnectedPrematurelyAndHandlesSuccess(t *testing.T) {
	client := &fakeQRClient{}
	mgr := newTestQRManager(client)
	ctx, cancel := context.WithCancel(context.Background())
	defer func() {
		mgr.Stop()
		cancel()
	}()

	if err := mgr.Start(ctx); err != nil {
		t.Fatalf("Start failed: %v", err)
	}

	// Connecting without Store.ID must remain awaiting_scan (not prematurely connected).
	if st := GetQRLoginState(); st.State != QRStateAwaitingScan {
		t.Fatalf("expected state %q right after Start, got %q", QRStateAwaitingScan, st.State)
	}

	// Unauthenticated Connected event must NOT flip state to connected.
	mgr.HandleLifecycleEvent(&events.Connected{})
	if st := GetQRLoginState(); st.State == QRStateConnected {
		t.Fatalf("unauthenticated Connected event must not set state=connected")
	}

	// Receive QR code.
	ch := client.channel(0)
	ch <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "QR-CODE-1", Timeout: 30 * time.Second}
	waitForCondition(t, time.Second, func() bool {
		st := GetQRLoginState()
		return st.State == QRStateScanRequired && st.Code == "QR-CODE-1" && st.CanRefresh
	}, "scan_required with QR-CODE-1")

	// Pairing succeeds.
	ch <- whatsmeow.QRChannelSuccess
	close(ch)
	waitForCondition(t, time.Second, func() bool {
		st := GetQRLoginState()
		return st.State == QRStateConnected && !st.CanRefresh && st.Code == ""
	}, "connected after QRChannelSuccess")
}

func TestQRManager_TimeoutAutoRefreshesWhenViewerIsActive(t *testing.T) {
	client := &fakeQRClient{}
	mgr := newTestQRManager(client)
	ctx, cancel := context.WithCancel(context.Background())
	defer func() {
		mgr.Stop()
		cancel()
	}()

	if err := mgr.Start(ctx); err != nil {
		t.Fatalf("Start failed: %v", err)
	}

	// Simulate user actively viewing the QR page.
	mgr.NotifyViewerActive()

	// Emit initial QR, then timeout.
	ch0 := client.channel(0)
	ch0 <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "QR-1"}
	waitForCondition(t, time.Second, func() bool {
		return GetQRLoginState().Code == "QR-1"
	}, "QR-1 shown")

	ch0 <- whatsmeow.QRChannelTimeout
	close(ch0)

	// Because viewer is active, manager must automatically open a 2nd QR channel.
	waitForCondition(t, time.Second, func() bool {
		return client.channelCount() >= 2
	}, "auto-refresh opens second QR channel after timeout")

	ch1 := client.channel(1)
	ch1 <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "QR-2"}
	waitForCondition(t, time.Second, func() bool {
		st := GetQRLoginState()
		return st.State == QRStateScanRequired && st.Code == "QR-2"
	}, "fresh QR-2 displayed after auto-refresh")
}

func TestQRManager_TimeoutWhenIdleWakesUpWhenViewerOpensPage(t *testing.T) {
	client := &fakeQRClient{}
	mgr := newTestQRManager(client)
	ctx, cancel := context.WithCancel(context.Background())
	defer func() {
		mgr.Stop()
		cancel()
	}()

	if err := mgr.Start(ctx); err != nil {
		t.Fatalf("Start failed: %v", err)
	}

	// No viewer has polled /api/bot/qr/status -> timeout should stay idle (no reconnect spam).
	ch0 := client.channel(0)
	ch0 <- whatsmeow.QRChannelTimeout
	close(ch0)

	waitForCondition(t, time.Second, func() bool {
		st := GetQRLoginState()
		return st.State == QRStateTimeout && st.CanRefresh
	}, "timeout state while idle")

	time.Sleep(100 * time.Millisecond)
	if got := client.channelCount(); got != 1 {
		t.Fatalf("expected no background reconnect while idle, got %d channels", got)
	}

	// Now user opens dashboard -> NotifyViewerActive wakes up a fresh QR session.
	mgr.NotifyViewerActive()
	waitForCondition(t, time.Second, func() bool {
		return client.channelCount() >= 2
	}, "viewer poll wakes up fresh QR session from timeout")

	ch1 := client.channel(1)
	ch1 <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "QR-WAKE"}
	waitForCondition(t, time.Second, func() bool {
		st := GetQRLoginState()
		return st.State == QRStateScanRequired && st.Code == "QR-WAKE"
	}, "QR-WAKE shown after viewer wakes up idle timeout")
}

func TestQRManager_ManualRefreshReplacesStuckQRAndIgnoresStaleChannel(t *testing.T) {
	client := &fakeQRClient{}
	mgr := newTestQRManager(client)
	ctx, cancel := context.WithCancel(context.Background())
	defer func() {
		mgr.Stop()
		cancel()
	}()

	if err := mgr.Start(ctx); err != nil {
		t.Fatalf("Start failed: %v", err)
	}

	ch0 := client.channel(0)
	ch0 <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "QR-OLD"}
	waitForCondition(t, time.Second, func() bool {
		return GetQRLoginState().Code == "QR-OLD"
	}, "QR-OLD shown")

	// User clicks Refresh QR while QR-OLD is displayed.
	time.Sleep(30 * time.Millisecond)
	if _, err := mgr.Refresh(ctx, true); err != nil {
		t.Fatalf("manual Refresh failed: %v", err)
	}
	if client.channelCount() != 2 {
		t.Fatalf("expected 2 QR channels after manual refresh, got %d", client.channelCount())
	}

	// Stale timeout from old channel must NOT overwrite new session state.
	ch0 <- whatsmeow.QRChannelTimeout
	close(ch0)
	time.Sleep(50 * time.Millisecond)

	ch1 := client.channel(1)
	ch1 <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "QR-FRESH"}
	waitForCondition(t, time.Second, func() bool {
		st := GetQRLoginState()
		return st.State == QRStateScanRequired && st.Code == "QR-FRESH"
	}, "QR-FRESH replaces QR-OLD without stale timeout interference")
}

func TestQRManager_LoggedOutTransitionsAndRecovers(t *testing.T) {
	client := &fakeQRClient{hasSession: true, loggedIn: true}
	mgr := newTestQRManager(client)
	ctx, cancel := context.WithCancel(context.Background())
	defer func() {
		mgr.Stop()
		cancel()
	}()

	if err := mgr.Start(ctx); err != nil {
		t.Fatalf("Start failed: %v", err)
	}
	if st := GetQRLoginState(); st.State != QRStateConnected {
		t.Fatalf("expected connected for existing session, got %q", st.State)
	}

	// Simulate remote logout from phone (whatsmeow clears session ID).
	client.mu.Lock()
	client.hasSession = false
	client.loggedIn = false
	client.connected = false
	client.mu.Unlock()

	mgr.NotifyViewerActive()
	mgr.HandleLifecycleEvent(&events.LoggedOut{})

	// Manager should auto-generate a new QR session.
	waitForCondition(t, time.Second, func() bool {
		return client.channelCount() >= 1
	}, "new QR session started after LoggedOut")
}
