package rulebase

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"

	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"google.golang.org/protobuf/proto"
)

func (h *Agents) sendCommandText(args CommandArgs, msg string) {
	if args.Evt == nil {
		return
	}
	_ = h.waclient.SendText(context.Background(), args.Evt.Info.Chat.String(), &waE2E.Message{
		Conversation: proto.String(msg),
	})
}

func (h *Agents) extractCommandArg(args CommandArgs, prefix string) string {
	return strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(args.Text), prefix))
}

func parseOnOffFlag(raw string) (bool, bool) {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "on", "true", "1", "enable", "enabled":
		return true, true
	case "off", "false", "0", "disable", "disabled":
		return false, true
	default:
		return false, false
	}
}

func (h *Agents) BotNotifConfig(args CommandArgs) {
	arg := strings.ToLower(h.extractCommandArg(args, "/bot-notif"))
	cfg := cfg_struct.GetBotBehaviorConfig()
	if arg == "" {
		h.sendCommandText(args, fmt.Sprintf("Current process notification mode: *%s*\nUsage: `/bot-notif <message|reaction|off>`", cfg.ProcessNotificationMode))
		return
	}
	switch arg {
	case cfg_struct.ProcessNotifMessage, cfg_struct.ProcessNotifReaction, cfg_struct.ProcessNotifOff:
		cfg.ProcessNotificationMode = arg
		updated, err := cfg_struct.UpdateBotBehaviorConfig(cfg)
		if err != nil {
			h.sendCommandText(args, fmt.Sprintf("❌ Failed to update notification mode: %v", err))
			return
		}
		h.sendCommandText(args, fmt.Sprintf("✅ Process notification mode set to *%s*", updated.ProcessNotificationMode))
	default:
		h.sendCommandText(args, "Invalid mode. Usage: `/bot-notif <message|reaction|off>`")
	}
}

func (h *Agents) StickerModeConfig(args CommandArgs) {
	arg := h.extractCommandArg(args, "/sticker-mode")
	cfg := cfg_struct.GetBotBehaviorConfig()
	if arg == "" {
		h.sendCommandText(args, fmt.Sprintf("Sticker feature & context memory is currently *%v*.\nUsage: `/sticker-mode <on|off>`", cfg.StickerFeatureEnabled))
		return
	}
	val, ok := parseOnOffFlag(arg)
	if !ok {
		h.sendCommandText(args, "Invalid value. Usage: `/sticker-mode <on|off>`")
		return
	}
	cfg.StickerFeatureEnabled = val
	if _, err := cfg_struct.UpdateBotBehaviorConfig(cfg); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to update sticker mode: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Sticker CRUD & Context Memory set to *%v*", val))
}

func (h *Agents) GifModeConfig(args CommandArgs) {
	arg := h.extractCommandArg(args, "/gif-mode")
	cfg := cfg_struct.GetBotBehaviorConfig()
	if arg == "" {
		h.sendCommandText(args, fmt.Sprintf("GIF feature & context memory is currently *%v*.\nUsage: `/gif-mode <on|off>`", cfg.GifFeatureEnabled))
		return
	}
	val, ok := parseOnOffFlag(arg)
	if !ok {
		h.sendCommandText(args, "Invalid value. Usage: `/gif-mode <on|off>`")
		return
	}
	cfg.GifFeatureEnabled = val
	if _, err := cfg_struct.UpdateBotBehaviorConfig(cfg); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to update GIF mode: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ GIF Playback & Context Memory set to *%v*", val))
}

func (h *Agents) ViewOnceModeConfig(args CommandArgs) {
	arg := h.extractCommandArg(args, "/viewonce-mode")
	cfg := cfg_struct.GetBotBehaviorConfig()
	if arg == "" {
		h.sendCommandText(args, fmt.Sprintf("View-Once media feature is currently *%v*.\nUsage: `/viewonce-mode <on|off>`", cfg.ViewOnceFeatureEnabled))
		return
	}
	val, ok := parseOnOffFlag(arg)
	if !ok {
		h.sendCommandText(args, "Invalid value. Usage: `/viewonce-mode <on|off>`")
		return
	}
	cfg.ViewOnceFeatureEnabled = val
	if _, err := cfg_struct.UpdateBotBehaviorConfig(cfg); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to update View-Once mode: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ View-Once media feature set to *%v*", val))
}

func (h *Agents) STTModeConfig(args CommandArgs) {
	arg := strings.ToLower(h.extractCommandArg(args, "/stt-mode"))
	cfg := cfg_struct.GetBotBehaviorConfig()
	if arg == "" {
		h.sendCommandText(args, fmt.Sprintf("Current STT (Voice Note) mode: *%s*\nUsage: `/stt-mode <local|api>`", cfg.STTMode))
		return
	}
	if arg != cfg_struct.MediaEngineLocal && arg != cfg_struct.MediaEngineAPI {
		h.sendCommandText(args, "Invalid value. Usage: `/stt-mode <local|api>`")
		return
	}
	cfg.STTMode = arg
	if _, err := cfg_struct.UpdateBotBehaviorConfig(cfg); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to update STT mode: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ Voice Note STT engine set to *%s*", arg))
}

func (h *Agents) OCRModeConfig(args CommandArgs) {
	arg := strings.ToLower(h.extractCommandArg(args, "/ocr-mode"))
	cfg := cfg_struct.GetBotBehaviorConfig()
	if arg == "" {
		h.sendCommandText(args, fmt.Sprintf("Current OCR/Vision mode: *%s*\nUsage: `/ocr-mode <local|api>`", cfg.OCRVisionMode))
		return
	}
	if arg != cfg_struct.MediaEngineLocal && arg != cfg_struct.MediaEngineAPI {
		h.sendCommandText(args, "Invalid value. Usage: `/ocr-mode <local|api>`")
		return
	}
	cfg.OCRVisionMode = arg
	if _, err := cfg_struct.UpdateBotBehaviorConfig(cfg); err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to update OCR/Vision mode: %v", err))
		return
	}
	h.sendCommandText(args, fmt.Sprintf("✅ OCR/Vision engine set to *%s*", arg))
}

func (h *Agents) resolveTargetFromCommandOrMention(args CommandArgs, prefix string) string {
	mentions := h.getMention(args.Evt)
	if len(mentions) > 0 {
		return mentions[0]
	}
	arg := h.extractCommandArg(args, prefix)
	if arg != "" {
		return strings.TrimPrefix(arg, "@")
	}
	if reply := h.getReply(args.Evt); reply != nil && reply.Participant != "" {
		return reply.Participant
	}
	return args.Evt.Info.Chat.ToNonAD().String()
}

func (h *Agents) GetProfilePict(args CommandArgs) {
	target := h.resolveTargetFromCommandOrMention(args, "/getpict")
	pic, err := h.waclient.GetProfilePicture(context.Background(), target, false)
	if err != nil || pic == nil || pic.URL == "" {
		h.sendCommandText(args, fmt.Sprintf("Profile picture not found or hidden for `%s`.", target))
		return
	}

	tmpDir := filepath.Join("playground", "tmp")
	_ = os.MkdirAll(tmpDir, 0o755)
	tmpFile := filepath.Join(tmpDir, fmt.Sprintf("pp_%d.jpg", time.Now().UnixNano()))

	resp, httpErr := http.Get(pic.URL)
	if httpErr != nil {
		h.sendCommandText(args, fmt.Sprintf("Profile picture URL for `%s`:\n%s", pic.Target, pic.URL))
		return
	}
	defer resp.Body.Close()

	out, createErr := os.Create(tmpFile)
	if createErr != nil {
		h.sendCommandText(args, fmt.Sprintf("Profile picture URL for `%s`:\n%s", pic.Target, pic.URL))
		return
	}
	_, copyErr := io.Copy(out, resp.Body)
	_ = out.Close()
	defer os.Remove(tmpFile)

	if copyErr != nil {
		h.sendCommandText(args, fmt.Sprintf("Profile picture URL for `%s`:\n%s", pic.Target, pic.URL))
		return
	}

	if err := h.waclient.SendFile(context.Background(), args.Evt.Info.Chat.String(), tmpFile, fmt.Sprintf("Profile Picture: %s", pic.Target)); err != nil {
		h.sendCommandText(args, fmt.Sprintf("Profile picture URL for `%s`:\n%s", pic.Target, pic.URL))
	}
}

func (h *Agents) CheckWhatsAppNumber(args CommandArgs) {
	raw := h.extractCommandArg(args, "/checkwa")
	if raw == "" {
		h.sendCommandText(args, "Usage: `/checkwa <number1,number2,...>` (e.g. `/checkwa 6281234567890`)")
		return
	}
	parts := strings.FieldsFunc(raw, func(r rune) bool {
		return r == ',' || r == ' ' || r == '\n'
	})
	results, err := h.waclient.IsOnWhatsApp(context.Background(), parts)
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to check WhatsApp numbers: %v", err))
		return
	}
	var sb strings.Builder
	sb.WriteString("*WhatsApp Number Check:*\n")
	for _, r := range results {
		status := "❌ Not registered"
		if r.IsIn {
			status = fmt.Sprintf("✅ Registered (`%s`)", r.JID)
			if r.VerifiedName != "" {
				status += fmt.Sprintf(" • Business: %s", r.VerifiedName)
			}
		}
		sb.WriteString(fmt.Sprintf("- `%s`: %s\n", r.Query, status))
	}
	h.sendCommandText(args, sb.String())
}

func (h *Agents) GetUserDetail(args CommandArgs) {
	target := h.resolveTargetFromCommandOrMention(args, "/userinfo")
	infoMap, err := h.waclient.GetUserInfo(context.Background(), []string{target})
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Failed to get user detail for `%s`: %v", target, err))
		return
	}
	contact, _ := h.waclient.GetContact(context.Background(), target)
	var sb strings.Builder
	sb.WriteString("*WhatsApp User Detail:*\n")
	for jid, info := range infoMap {
		sb.WriteString(fmt.Sprintf("- JID: `%s`\n", jid))
		if contact.FullName != "" {
			sb.WriteString(fmt.Sprintf("- Full Name: %s\n", contact.FullName))
		}
		if contact.PushName != "" {
			sb.WriteString(fmt.Sprintf("- Push Name: %s\n", contact.PushName))
		}
		if info.VerifiedName != "" {
			sb.WriteString(fmt.Sprintf("- Business Name: %s\n", info.VerifiedName))
		}
		if info.Status != "" {
			sb.WriteString(fmt.Sprintf("- About/Status: %s\n", info.Status))
		}
		sb.WriteString(fmt.Sprintf("- Devices: %d\n", info.DeviceCount))
	}
	h.sendCommandText(args, sb.String())
}
