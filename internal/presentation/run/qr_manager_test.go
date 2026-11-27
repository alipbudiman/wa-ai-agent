package eventsrunner

import (
	"context"
	"errors"
	"sync"
	"testing"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types/events"
)

type fakeQRClient struct {
	mu                     sync.Mutex
	hasSession             bool
	connected              bool
	loggedIn               bool
	connectCalls           int
	disconnectCalls        int
	pairPhoneCalls         int
	lastPairedPhone        string
	pairCodeToEmit         string
	pairErr                error
	failFirstPairNotConn   bool
	simulateAsyncCtxCancel bool
	qrChannels             []chan whatsmeow.QRChannelItem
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

func (f *fakeQRClient) GetQRChannel(ctx context.Context) (<-chan whatsmeow.QRChannelItem, error) {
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

	// Reproduce whatsmeow/qrchan.go:L125-L131 where canceling qrCtx closes ch
	// and calls cli.Disconnect() asynchronously in another goroutine.
	if f.simulateAsyncCtxCancel {
		go func(c chan whatsmeow.QRChannelItem) {
			<-ctx.Done()
			time.Sleep(15 * time.Millisecond)
			func() {
				defer func() { _ = recover() }()
				close(c)
			}()
			f.Disconnect()
		}(ch)
	}

	return ch, nil
}

func (f *fakeQRClient) PairPhone(_ context.Context, phone string, _ bool, _ whatsmeow.PairClientType, _ string) (string, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.pairPhoneCalls++
	f.lastPairedPhone = phone
	if !f.connected {
		return "", whatsmeow.ErrNotConnected
	}
	if f.failFirstPairNotConn && f.pairPhoneCalls == 1 {
		f.connected = false
		return "", whatsmeow.ErrNotConnected
	}
	if f.pairErr != nil {
		return "", f.pairErr
	}
	if f.pairCodeToEmit != "" {
		return f.pairCodeToEmit, nil
	}
	return "ABCD1234", nil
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
	m.pairReadyTimeout = 2 * time.Second
	m.pairReuseWindow = 45 * time.Second
	m.teardownWait = 250 * time.Millisecond
	m.teardownSettle = 30 * time.Millisecond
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

	if st := GetQRLoginState(); st.State != QRStateAwaitingScan {
		t.Fatalf("expected state %q right after Start, got %q", QRStateAwaitingScan, st.State)
	}

	mgr.HandleLifecycleEvent(&events.Connected{})
	if st := GetQRLoginState(); st.State == QRStateConnected {
		t.Fatalf("unauthenticated Connected event must not set state=connected")
	}

	ch := client.channel(0)
	ch <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "QR-CODE-1", Timeout: 30 * time.Second}
	waitForCondition(t, time.Second, func() bool {
		st := GetQRLoginState()
		return st.State == QRStateScanRequired && st.Code == "QR-CODE-1" && st.CanRefresh
	}, "scan_required with QR-CODE-1")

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

	mgr.NotifyViewerActive()

	ch0 := client.channel(0)
	ch0 <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "QR-1"}
	waitForCondition(t, time.Second, func() bool {
		return GetQRLoginState().Code == "QR-1"
	}, "QR-1 shown")

	ch0 <- whatsmeow.QRChannelTimeout
	close(ch0)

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

func TestQRManager_ManualRefreshWaitsForOldAsyncDisconnectSoNewSocketStaysAlive(t *testing.T) {
	client := &fakeQRClient{simulateAsyncCtxCancel: true}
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

	// Manual refresh cancels old qrCtx (which triggers async Disconnect in 15ms).
	// Teardown must wait for it BEFORE opening socket #2, so socket #2 remains connected!
	time.Sleep(30 * time.Millisecond)
	if _, err := mgr.Refresh(ctx, true); err != nil {
		t.Fatalf("manual Refresh failed: %v", err)
	}
	if client.channelCount() != 2 {
		t.Fatalf("expected 2 QR channels after manual refresh, got %d", client.channelCount())
	}

	// Wait past old goroutine's async delay and verify new socket was NOT disconnected!
	time.Sleep(60 * time.Millisecond)
	if !client.IsConnected() {
		t.Fatalf("new socket was disconnected by stale QR channel teardown race!")
	}

	ch1 := client.channel(1)
	ch1 <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "QR-FRESH"}
	waitForCondition(t, time.Second, func() bool {
		st := GetQRLoginState()
		return st.State == QRStateScanRequired && st.Code == "QR-FRESH"
	}, "QR-FRESH replaces QR-OLD cleanly")
}

func TestQRManager_PairPhoneReusesLiveSocketAndPreservesCodeAcrossQRRotation(t *testing.T) {
	client := &fakeQRClient{pairCodeToEmit: "WXYZ9876", simulateAsyncCtxCancel: true}
	mgr := newTestQRManager(client)
	ctx, cancel := context.WithCancel(context.Background())
	defer func() {
		mgr.Stop()
		cancel()
	}()

	if err := mgr.Start(ctx); err != nil {
		t.Fatalf("Start failed: %v", err)
	}

	// Deliver initial QR code so socket #1 is live and ready.
	ch0 := client.channel(0)
	ch0 <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "LIVE-QR-1"}
	waitForCondition(t, time.Second, func() bool {
		return GetQRLoginState().Code == "LIVE-QR-1"
	}, "LIVE-QR-1 ready")

	// Reject local number starting with 0 or too short.
	if _, err := mgr.PairPhone(ctx, "08123456789"); !errors.Is(err, ErrInvalidPairingPhone) {
		t.Fatalf("expected ErrInvalidPairingPhone for leading 0, got %v", err)
	}
	if _, err := mgr.PairPhone(ctx, "123"); !errors.Is(err, ErrInvalidPairingPhone) {
		t.Fatalf("expected ErrInvalidPairingPhone for short number, got %v", err)
	}

	// PairPhone should reuse the ALREADY-CONNECTED live socket #1 without disconnecting!
	st, err := mgr.PairPhone(ctx, "+62 812-3456-7890")
	if err != nil {
		t.Fatalf("PairPhone on live socket failed: %v", err)
	}
	if client.channelCount() != 1 {
		t.Fatalf("expected PairPhone to reuse live socket (1 channel), got %d channels", client.channelCount())
	}
	if st.State != QRStatePairingCode || st.PairingCode != "WXYZ-9876" || st.PairingPhone != "6281234567890" {
		t.Fatalf("unexpected pairing state: %+v", st)
	}

	// Subsequent QR code rotation must NOT clobber the displayed pairing code!
	ch0 <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "LIVE-QR-2"}
	time.Sleep(50 * time.Millisecond)
	if st := GetQRLoginState(); st.State != QRStatePairingCode || st.PairingCode != "WXYZ-9876" {
		t.Fatalf("pairing code was overwritten by background QR rotation: %+v", st)
	}

	// Pairing succeeds -> connected.
	ch0 <- whatsmeow.QRChannelSuccess
	close(ch0)
	waitForCondition(t, time.Second, func() bool {
		st := GetQRLoginState()
		return st.State == QRStateConnected && st.PairingCode == ""
	}, "connected after phone pairing succeeds")
}

func TestQRManager_PairPhoneRetriesOnceOnErrNotConnected(t *testing.T) {
	client := &fakeQRClient{
		pairCodeToEmit:         "RETRY123",
		failFirstPairNotConn:   true,
		simulateAsyncCtxCancel: true,
	}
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
	ch0 <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "QR-1"}
	waitForCondition(t, time.Second, func() bool {
		return GetQRLoginState().Code == "QR-1"
	}, "QR-1 ready")

	// Background responder for the retry channel (#2) opened after ErrNotConnected.
	go func() {
		deadline := time.Now().Add(2 * time.Second)
		for time.Now().Before(deadline) {
			if client.channelCount() >= 2 {
				client.channel(1) <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "QR-RETRY"}
				return
			}
			time.Sleep(10 * time.Millisecond)
		}
	}()

	st, err := mgr.PairPhone(ctx, "6281234567890")
	if err != nil {
		t.Fatalf("PairPhone should recover via automatic retry on ErrNotConnected, got: %v", err)
	}
	if st.State != QRStatePairingCode || st.PairingCode != "RETR-Y123" {
		t.Fatalf("unexpected pairing state after retry: %+v", st)
	}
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

	client.mu.Lock()
	client.hasSession = false
	client.loggedIn = false
	client.connected = false
	client.mu.Unlock()

	mgr.NotifyViewerActive()
	mgr.HandleLifecycleEvent(&events.LoggedOut{})

	waitForCondition(t, time.Second, func() bool {
		return client.channelCount() >= 1
	}, "new QR session started after LoggedOut")
}

func TestEncodeQRToSVGDataURI_Handles274ByteWhatsAppQR(t *testing.T) {
	waPayload := "https://wa.me/settings/linked_devices#2@Os/ejdgAnbC3RgZzd6kRzbN9dzZwpnLsnK48Yax2Zy1unyI0z/B04kVdc7zA3SDY1uZmYs+LgJOB/10FYftXNBd+8UiiNeXVUWo=,Nr1ubMtnizZOa7XGif90B1yT6NSjrfZUlArUuIhyVGs=,Cw2d+Ks31t06vv5MKnMw5JT7uh83oZphTtY7l9uefgA=,rLetZoN8o1owfj7eAwnNCjBZ/ipzmuXt9FxjaJrtgxs=,1"
	dataURI, err := encodeQRToSVGDataURI(waPayload)
	if err != nil {
		t.Fatalf("encodeQRToSVGDataURI failed on 274-byte WA QR: %v", err)
	}
	if len(dataURI) < 200 || dataURI[:26] != "data:image/svg+xml;base64," {
		t.Fatalf("unexpected SVG data URI prefix/length: len=%d", len(dataURI))
	}
}

func TestQRManager_TeardownCancelsBeforeDisconnectPreventingZombieHandler(t *testing.T) {
	// Track whether Disconnect was called before ctx cancel (the exact bug that leaves
	// whatsmeow's qrChannel handler alive as a zombie).
	var mu sync.Mutex
	var eventsOrder []string

	client := &fakeQRClient{simulateAsyncCtxCancel: true}
	mgr := newTestQRManager(client)
	ctx, cancel := context.WithCancel(context.Background())
	defer func() {
		mgr.Stop()
		cancel()
	}()

	if err := mgr.Start(ctx); err != nil {
		t.Fatalf("Start failed: %v", err)
	}
	client.channel(0) <- whatsmeow.QRChannelItem{Event: whatsmeow.QRChannelEventCode, Code: "QR-Z1"}
	waitForCondition(t, time.Second, func() bool {
		st := GetQRLoginState()
		return st.Code == "QR-Z1" && st.QRImageData != ""
	}, "QR-Z1 with SVG image data")

	// Wrap qrCancel to observe ordering: oldCancel must fire while client is STILL connected!
	mgr.mu.Lock()
	origCancel := mgr.qrCancel
	mgr.qrCancel = func() {
		mu.Lock()
		if client.IsConnected() {
			eventsOrder = append(eventsOrder, "cancel_while_connected")
		} else {
			eventsOrder = append(eventsOrder, "cancel_after_disconnect")
		}
		mu.Unlock()
		origCancel()
	}
	mgr.mu.Unlock()

	time.Sleep(30 * time.Millisecond)
	if _, err := mgr.Refresh(ctx, true); err != nil {
		t.Fatalf("Refresh failed: %v", err)
	}

	mu.Lock()
	got := append([]string(nil), eventsOrder...)
	mu.Unlock()
	if len(got) != 1 || got[0] != "cancel_while_connected" {
		t.Fatalf("expected oldCancel to run BEFORE Disconnect so whatsmeow closes qrc cleanly, got: %v", got)
	}
	if !client.IsConnected() {
		t.Fatalf("new socket must stay connected after clean teardown")
	}
}

