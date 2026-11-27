package eventsrunner

import (
	"context"
	"errors"
	"fmt"
	"log"

	appconfig "github.com/alipbudiman/wa-ai-agent.git/internal/config"
	"google.golang.org/protobuf/proto"
	_ "modernc.org/sqlite"

	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"github.com/alipbudiman/wa-ai-agent.git/internal/infrastructure/whatsapp"
	eventshandler "github.com/alipbudiman/wa-ai-agent.git/internal/presentation/handler"
	rulebase "github.com/alipbudiman/wa-ai-agent.git/internal/usecase/agent"
	"github.com/alipbudiman/wa-ai-agent.git/internal/usecase/chat"
	"github.com/alipbudiman/wa-ai-agent.git/internal/usecase/manager"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waCompanionReg"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/store/sqlstore"
	waLog "go.mau.fi/whatsmeow/util/log"
)

type Config struct {
	ChatCompleter ports.ChatCompleter
	AppConfig     *appconfig.Config
}

type Runner struct {
	client          *whatsmeow.Client
	container       *sqlstore.Container
	responder       ports.AgentResponder
	waclient        ports.WhatsAppClient
	manager         ports.Manager
	chatCompleter   ports.ChatCompleter
	appConfig       *appconfig.Config
	versionFallback *whatsapp.VersionFallback
	qrManager       *qrSessionManager
}

func ClientRunner(cfg Config) (*Runner, error) {
	if cfg.AppConfig.WhatsApp.Dialect == "" {
		cfg.AppConfig.WhatsApp.Dialect = "sqlite"
	}
	if cfg.AppConfig.WhatsApp.SessionDSN == "" {
		cfg.AppConfig.WhatsApp.SessionDSN = "file:wa_session.db?_pragma=foreign_keys(1)"
	}
	if cfg.AppConfig.WhatsApp.DBLogLevel == "" {
		cfg.AppConfig.WhatsApp.DBLogLevel = "INFO"
	}
	if cfg.AppConfig.WhatsApp.ClientLogLevel == "" {
		cfg.AppConfig.WhatsApp.ClientLogLevel = "INFO"
	}

	dbLogger := waLog.Stdout("Database", cfg.AppConfig.WhatsApp.DBLogLevel, true)
	ctx := context.Background()
	container, err := sqlstore.New(ctx, cfg.AppConfig.WhatsApp.Dialect, cfg.AppConfig.WhatsApp.SessionDSN, dbLogger)
	if err != nil {
		return nil, fmt.Errorf("init sqlstore: %w", err)
	}

	deviceStore, err := container.GetFirstDevice(ctx)
	if err != nil {
		_ = container.Close()
		return nil, fmt.Errorf("get device store: %w", err)
	}

	log.Printf("device store: %+v", deviceStore.GetJID().String())

	clientLogger := waLog.Stdout("Client", cfg.AppConfig.WhatsApp.ClientLogLevel, true)
	client := whatsmeow.NewClient(deviceStore, clientLogger)

	runner := &Runner{
		client:    client,
		container: container,
		appConfig: cfg.AppConfig,
	}

	waclient, err := whatsapp.NewBotClient(client)
	if err != nil {
		_ = container.Close()
		return nil, fmt.Errorf("init message sender: %w", err)
	}

	runner.waclient = waclient
	runner.chatCompleter = cfg.ChatCompleter
	if cfg.ChatCompleter != nil {
		runner.responder = chat.NewService(waclient, cfg.ChatCompleter)
	}

	manager, err := manager.NewManager(client, waclient, *cfg.AppConfig)
	if err != nil {
		_ = container.Close()
		return nil, fmt.Errorf("init manager: %w", err)
	}
	runner.manager = manager

	var messageHandler ports.MessageHandler
	if runner.responder != nil {
		messageHandler, err = rulebase.NewAgents(runner.waclient, runner.responder, runner.manager, runner.chatCompleter, *cfg.AppConfig)
		if err != nil {
			_ = container.Close()
			return nil, fmt.Errorf("init message handler: %w", err)
		}
	}

	runner.client.AddEventHandler(eventshandler.EventTrace(cfg.AppConfig, runner.waclient, messageHandler, manager))

	// Self-healing for the "Client outdated (405)" connect failure: when
	// WhatsApp rotates the accepted web client version, fetch the current one
	// from web.whatsapp.com, apply it at runtime, and reconnect so QR login
	// keeps working until the library is properly bumped and rebuilt.
	runner.versionFallback = whatsapp.NewVersionFallback(client)
	runner.client.AddEventHandler(runner.versionFallback.HandleEvent)

	runner.qrManager = newQRSessionManager(whatsmeowQRAdapter{client: client}, true)
	runner.client.AddEventHandler(runner.qrManager.HandleLifecycleEvent)

	return runner, nil
}

func (r *Runner) Run(ctx context.Context) error {
	store.DeviceProps.Os = proto.String(deviceOSName())
	store.DeviceProps.PlatformType = waCompanionReg.DeviceProps_CHROME.Enum()
	store.DeviceProps.RequireFullSync = proto.Bool(r.appConfig.WhatsApp.RequireFullSync())
	setQRLoginState(QRStateInitializing, "", "starting WhatsApp connection")

	if r == nil || r.client == nil {
		setQRLoginState(QRStateError, "", "whatsapp client is not initialized")
		return errors.New("whatsapp client is not initialized")
	}

	if r.qrManager == nil {
		r.qrManager = newQRSessionManager(whatsmeowQRAdapter{client: r.client}, true)
		r.client.AddEventHandler(r.qrManager.HandleLifecycleEvent)
	}

	// Apply a manual WA_WEB_VERSION pin (if configured) before the very first
	// handshake so it participates in the initial connect attempt.
	if r.versionFallback != nil {
		r.versionFallback.ApplyStartupVersionOverride()
	}

	registerQRController(r.qrManager.Refresh, r.qrManager.PairPhone, r.qrManager.NotifyViewerActive)
	defer clearQRController()

	if err := r.qrManager.Start(ctx); err != nil {
		if r.container != nil {
			_ = r.container.Close()
		}
		return err
	}

	<-ctx.Done()
	setQRLoginState(QRStateDisconnecting, "", "shutting down WhatsApp client")
	r.qrManager.Stop()
	r.client.Disconnect()

	if r.container != nil {
		if err := r.container.Close(); err != nil {
			log.Printf("failed to close sqlstore: %v", err)
		}
	}

	setQRLoginState(QRStateDisconnected, "", "WhatsApp client disconnected")

	return nil
}

func (r *Runner) Client() *whatsmeow.Client {
	if r == nil {
		return nil
	}

	return r.client
}

func (r *Runner) WhatsAppClient() ports.WhatsAppClient {
	if r == nil {
		return nil
	}

	return r.waclient
}

func (r *Runner) Manager() ports.Manager {
	if r == nil {
		return nil
	}

	return r.manager
}

func (r *Runner) ChatCompleter() ports.ChatCompleter {
	if r == nil {
		return nil
	}

	return r.chatCompleter
}
