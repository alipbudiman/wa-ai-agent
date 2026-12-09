package rulebase

import (
	"bytes"
	"context"
	"crypto/sha1"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"log"
	"mime"
	"net/http"
	"os"
	"path/filepath"
	"strings"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

type IncomingMediaArtifact struct {
	Kind       string `json:"kind"` // image, video, audio, document, sticker
	FilePath   string `json:"file_path"`
	MimeType   string `json:"mime_type"`
	Caption    string `json:"caption,omitempty"`
	FileName   string `json:"file_name,omitempty"`
	IsPTT      bool   `json:"is_ptt,omitempty"`
	IsAnimated bool   `json:"is_animated,omitempty"`
	IsGIF      bool   `json:"is_gif,omitempty"`
	Seconds    uint32 `json:"seconds,omitempty"`
}

func safeIncomingDir(chatJID string) string {
	sum := sha1.Sum([]byte(chatJID))
	dir := filepath.Join("playground", "incoming", hex.EncodeToString(sum[:8]))
	_ = os.MkdirAll(dir, 0o755)
	return dir
}

func extensionForMedia(mimeType, fallbackName, defaultExt string) string {
	if fallbackName != "" {
		if ext := strings.ToLower(filepath.Ext(fallbackName)); ext != "" && len(ext) <= 10 {
			return ext
		}
	}
	cleanMime := strings.ToLower(strings.TrimSpace(mimeType))
	if idx := strings.Index(cleanMime, ";"); idx >= 0 {
		cleanMime = strings.TrimSpace(cleanMime[:idx])
	}
	switch cleanMime {
	case "image/jpeg":
		return ".jpg"
	case "image/png":
		return ".png"
	case "image/webp":
		return ".webp"
	case "video/mp4":
		return ".mp4"
	case "audio/ogg", "audio/opus":
		return ".ogg"
	case "audio/mpeg":
		return ".mp3"
	case "application/pdf":
		return ".pdf"
	case "application/vnd.openxmlformats-officedocument.wordprocessingml.document":
		return ".docx"
	}
	if exts, err := mime.ExtensionsByType(cleanMime); err == nil && len(exts) > 0 {
		ext := exts[0]
		if ext == ".jpe" {
			return ".jpg"
		}
		if ext == ".oga" {
			return ".ogg"
		}
		return ext
	}
	return defaultExt
}

func (h *Agents) downloadMediaPayload(
	ctx context.Context,
	chatJID string,
	msgID string,
	kind string,
	downloadable whatsmeow.DownloadableMessage,
	mimeType string,
	caption string,
	origName string,
	defaultExt string,
) (*IncomingMediaArtifact, error) {
	if h == nil || h.waclient == nil || downloadable == nil {
		return nil, fmt.Errorf("media client or payload unavailable")
	}
	data, err := h.waclient.DownloadMedia(ctx, downloadable)
	if err != nil {
		return nil, err
	}
	ext := extensionForMedia(mimeType, origName, defaultExt)
	safeID := strings.Map(func(r rune) rune {
		if (r >= 'a' && r <= 'z') || (r >= 'A' && r <= 'Z') || (r >= '0' && r <= '9') || r == '_' || r == '-' {
			return r
		}
		return '_'
	}, msgID)
	if safeID == "" {
		safeID = fmt.Sprintf("media_%d", time.Now().UnixNano())
	}
	targetPath := filepath.Join(safeIncomingDir(chatJID), fmt.Sprintf("%s_%s%s", kind, safeID, ext))
	if err := os.WriteFile(targetPath, data, 0o600); err != nil {
		return nil, fmt.Errorf("write incoming media: %w", err)
	}
	return &IncomingMediaArtifact{
		Kind:     kind,
		FilePath: filepath.ToSlash(targetPath),
		MimeType: mimeType,
		Caption:  strings.TrimSpace(caption),
		FileName: strings.TrimSpace(origName),
	}, nil
}

func (h *Agents) extractMediaFromProtoMessage(ctx context.Context, chatJID, msgID string, msg *waE2E.Message) (*IncomingMediaArtifact, error) {
	if msg == nil {
		return nil, nil
	}
	if img := msg.GetImageMessage(); img != nil {
		return h.downloadMediaPayload(ctx, chatJID, msgID, "image", img, img.GetMimetype(), img.GetCaption(), "", ".jpg")
	}
	if vid := msg.GetVideoMessage(); vid != nil {
		art, err := h.downloadMediaPayload(ctx, chatJID, msgID, "video", vid, vid.GetMimetype(), vid.GetCaption(), "", ".mp4")
		if art != nil {
			art.IsGIF = vid.GetGifPlayback()
			art.Seconds = vid.GetSeconds()
		}
		return art, err
	}
	if aud := msg.GetAudioMessage(); aud != nil {
		art, err := h.downloadMediaPayload(ctx, chatJID, msgID, "audio", aud, aud.GetMimetype(), "", "", ".ogg")
		if art != nil {
			art.IsPTT = aud.GetPTT()
			art.Seconds = aud.GetSeconds()
		}
		return art, err
	}
	if doc := msg.GetDocumentMessage(); doc != nil {
		return h.downloadMediaPayload(ctx, chatJID, msgID, "document", doc, doc.GetMimetype(), doc.GetCaption(), doc.GetFileName(), ".bin")
	}
	if stk := msg.GetStickerMessage(); stk != nil {
		art, err := h.downloadMediaPayload(ctx, chatJID, msgID, "sticker", stk, stk.GetMimetype(), "", "", ".webp")
		if art != nil {
			art.IsAnimated = stk.GetIsAnimated()
		}
		return art, err
	}
	return nil, nil
}

func (h *Agents) DownloadIncomingMedia(ctx context.Context, v *events.Message) (*IncomingMediaArtifact, error) {
	if v == nil || v.Message == nil {
		return nil, nil
	}
	return h.extractMediaFromProtoMessage(ctx, v.Info.Chat.String(), string(v.Info.ID), v.Message)
}

func getMessageContextInfo(msg *waE2E.Message) *waE2E.ContextInfo {
	if msg == nil {
		return nil
	}
	if ext := msg.GetExtendedTextMessage(); ext != nil && ext.GetContextInfo() != nil {
		return ext.GetContextInfo()
	}
	if img := msg.GetImageMessage(); img != nil && img.GetContextInfo() != nil {
		return img.GetContextInfo()
	}
	if vid := msg.GetVideoMessage(); vid != nil && vid.GetContextInfo() != nil {
		return vid.GetContextInfo()
	}
	if aud := msg.GetAudioMessage(); aud != nil && aud.GetContextInfo() != nil {
		return aud.GetContextInfo()
	}
	if doc := msg.GetDocumentMessage(); doc != nil && doc.GetContextInfo() != nil {
		return doc.GetContextInfo()
	}
	if stk := msg.GetStickerMessage(); stk != nil && stk.GetContextInfo() != nil {
		return stk.GetContextInfo()
	}
	return nil
}

func (h *Agents) DownloadQuotedMedia(ctx context.Context, v *events.Message) (*IncomingMediaArtifact, error) {
	if v == nil || v.Message == nil {
		return nil, nil
	}
	ci := getMessageContextInfo(v.Message)
	if ci == nil || ci.GetQuotedMessage() == nil {
		return nil, nil
	}
	stanzaID := ci.GetStanzaID()
	if stanzaID == "" {
		stanzaID = "quoted_" + string(v.Info.ID)
	}
	return h.extractMediaFromProtoMessage(ctx, v.Info.Chat.String(), stanzaID, ci.GetQuotedMessage())
}

// isReplyQuotingBot reports whether the incoming message (any type: text, audio,
// image, etc.) is a direct reply quoting a message sent by this bot.
func (h *Agents) isReplyQuotingBot(v *events.Message) bool {
	if v == nil || v.Message == nil {
		return false
	}
	ci := getMessageContextInfo(v.Message)
	if ci == nil || ci.GetParticipant() == "" {
		return false
	}
	botJID, err := h.resolveBotJID()
	if err != nil {
		return false
	}
	botAddrs := h.botAddressSet(context.Background(), botJID)
	participant, err := h.waclient.ParseJID(ci.GetParticipant())
	if err != nil {
		return false
	}
	return botAddrs[participant.ToNonAD().String()]
}

// shouldTranscribeAudio enforces the Voice Note STT gating rule:
// - In DM: always transcribe voice notes / audio messages.
// - In Group: ONLY transcribe when the user explicitly replies to the bot's message with audio.
func (h *Agents) shouldTranscribeAudio(v *events.Message) bool {
	if v == nil || v.Message == nil || v.Message.GetAudioMessage() == nil {
		return false
	}
	if v.Info.Chat.Server != types.GroupServer {
		return true
	}
	return h.isReplyQuotingBot(v)
}

func (h *Agents) requestBrainAudioTranscription(filePath string) (string, error) {
	brainURL := strings.TrimRight(strings.TrimSpace(os.Getenv("BRAIN_API_BASE_URL")), "/")
	if brainURL == "" {
		brainURL = strings.TrimRight(strings.TrimSpace(os.Getenv("BRAIN_API_URL")), "/")
	}
	if brainURL == "" {
		brainURL = "http://127.0.0.1:8000"
	}
	endpoint := brainURL + "/api/v1/media/transcribe"
	if strings.HasSuffix(brainURL, "/api/v1") {
		endpoint = brainURL + "/media/transcribe"
	}

	bodyBytes, _ := json.Marshal(map[string]string{"file_path": filePath})
	req, err := http.NewRequest(http.MethodPost, endpoint, bytes.NewReader(bodyBytes))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/json")

	client := &http.Client{Timeout: 120 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()

	var payload struct {
		Success bool   `json:"success"`
		Text    string `json:"text"`
		Message string `json:"message"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		return "", err
	}
	if !payload.Success {
		return "", fmt.Errorf("transcription failed: %s", payload.Message)
	}
	return strings.TrimSpace(payload.Text), nil
}

func (h *Agents) requestBrainMediaAnalysis(filePath, kind, prompt string) (string, string, error) {
	brainURL := strings.TrimRight(strings.TrimSpace(os.Getenv("BRAIN_API_BASE_URL")), "/")
	if brainURL == "" {
		brainURL = strings.TrimRight(strings.TrimSpace(os.Getenv("BRAIN_API_URL")), "/")
	}
	if brainURL == "" {
		brainURL = "http://127.0.0.1:8000"
	}
	endpoint := brainURL + "/api/v1/media/analyze"
	if strings.HasSuffix(brainURL, "/api/v1") {
		endpoint = brainURL + "/media/analyze"
	}

	reqBody := map[string]string{
		"file_path": filePath,
		"kind":      kind,
	}
	if strings.TrimSpace(prompt) != "" {
		reqBody["prompt"] = strings.TrimSpace(prompt)
	}
	bodyBytes, _ := json.Marshal(reqBody)
	req, err := http.NewRequest(http.MethodPost, endpoint, bytes.NewReader(bodyBytes))
	if err != nil {
		return "", "", err
	}
	req.Header.Set("Content-Type", "application/json")

	client := &http.Client{Timeout: 120 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return "", "", err
	}
	defer resp.Body.Close()

	var payload struct {
		Success bool   `json:"success"`
		Text    string `json:"text"`
		Engine  string `json:"engine"`
		Message string `json:"message"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&payload); err != nil {
		return "", "", err
	}
	if !payload.Success {
		return "", payload.Engine, fmt.Errorf("media analysis failed: %s", payload.Message)
	}
	return strings.TrimSpace(payload.Text), strings.TrimSpace(payload.Engine), nil
}

func formatMediaPrompt(media *IncomingMediaArtifact, extraText string) string {
	if media == nil {
		return extraText
	}
	var sb strings.Builder
	if strings.TrimSpace(extraText) != "" {
		sb.WriteString(strings.TrimSpace(extraText))
		sb.WriteString("\n\n")
	} else if media.Caption != "" {
		sb.WriteString(media.Caption)
		sb.WriteString("\n\n")
	} else {
		sb.WriteString(fmt.Sprintf("[User sent a %s attachment]\n", media.Kind))
	}
	sb.WriteString(fmt.Sprintf("[incoming_media: kind=%s | path=%s | mime=%s", media.Kind, media.FilePath, media.MimeType))
	if media.FileName != "" {
		sb.WriteString(fmt.Sprintf(" | filename=%s", media.FileName))
	}
	if media.IsPTT {
		sb.WriteString(" | voice_note=true")
	}
	if media.IsAnimated {
		sb.WriteString(" | animated=true")
	}
	sb.WriteString("]")
	return sb.String()
}

func (h *Agents) handleIncomingMediaEvent(v *events.Message) bool {
	if v == nil || v.Message == nil {
		return false
	}
	hasMedia := v.Message.GetImageMessage() != nil ||
		v.Message.GetVideoMessage() != nil ||
		v.Message.GetAudioMessage() != nil ||
		v.Message.GetDocumentMessage() != nil ||
		v.Message.GetStickerMessage() != nil
	if !hasMedia {
		return false
	}

	// Audio gating: ignore unaddressed audio in group chats without downloading or transcribing.
	if v.Message.GetAudioMessage() != nil && !h.shouldTranscribeAudio(v) {
		log.Printf("ignoring unaddressed group audio message in %s", v.Info.Chat.String())
		return true
	}

	// For non-audio media in groups, only process when the bot is addressed (caption @mention or reply to bot).
	if v.Info.Chat.Server == types.GroupServer && v.Message.GetAudioMessage() == nil {
		if !h.isReplyQuotingBot(v) {
			ci := getMessageContextInfo(v.Message)
			addressed := false
			if ci != nil && len(ci.GetMentionedJID()) > 0 {
				if botJID, err := h.resolveBotJID(); err == nil {
					botAddrs := h.botAddressSet(context.Background(), botJID)
					for _, m := range ci.GetMentionedJID() {
						if botAddrs[m] {
							addressed = true
							break
						}
					}
				}
			}
			if !addressed {
				log.Printf("group media message from %s does not address the bot; skipping", v.Info.Chat.String())
				return true
			}
		}
	}

	artifact, err := h.DownloadIncomingMedia(context.Background(), v)
	if err != nil || artifact == nil {
		log.Printf("failed to download incoming media from %s: %v", v.Info.Chat.String(), err)
		return true
	}

	// Voice Note STT path: transcribe and route through procTextMessage so voice commands & AI prompts work.
	if artifact.Kind == "audio" {
		transcript, sttErr := h.requestBrainAudioTranscription(artifact.FilePath)
		if sttErr != nil || transcript == "" {
			log.Printf("voice note transcription failed for %s: %v", artifact.FilePath, sttErr)
			prompt := formatMediaPrompt(artifact, "[User sent an audio/voice note, automatic transcription unavailable]")
			if !h.wrapNoAccessHandler(v, InboxContent{Message: prompt}) {
				h.enqueueAuthorizedTurn(v, prompt)
			}
			return true
		}
		log.Printf("transcribed voice note from %s: %s", v.Info.Chat.String(), transcript)
		h.enqueuePeerRelayTurn(v, "[Voice Note] "+transcript)
		if !h.wrapNoAccessHandler(v, InboxContent{Message: transcript}) {
			h.procTextMessage(v, transcript)
		}
		return true
	}

	// Automatic LLM Vision & Document Text Extraction so BOTH Main Agent and Reply Agent
	// immediately understand images, stickers, and documents (PDF, DOCX, XLSX, PPTX, TXT, etc.)
	extraContext := ""
	if artifact.Kind == "image" || (artifact.Kind == "sticker" && !artifact.IsAnimated) {
		visionPrompt := ""
		if artifact.Caption != "" {
			visionPrompt = fmt.Sprintf(
				"Pengguna mengirim gambar ini dengan pesan/pertanyaan: %q. Deskripsikan isi visual gambar ini secara jelas & akurat untuk menjawab pertanyaan pengguna, dan transkripsikan semua teks jika ada.",
				artifact.Caption,
			)
		}
		analyzed, engine, anaErr := h.requestBrainMediaAnalysis(artifact.FilePath, artifact.Kind, visionPrompt)
		if anaErr != nil {
			log.Printf("image vision analysis warning for %s: %v", artifact.FilePath, anaErr)
		} else if analyzed != "" {
			if artifact.Caption != "" {
				extraContext = fmt.Sprintf("%s\n\n[Image Vision Analysis (%s)]:\n%s", artifact.Caption, engine, analyzed)
			} else {
				extraContext = fmt.Sprintf("[User sent an %s]\n[Image Vision Analysis (%s)]:\n%s", artifact.Kind, engine, analyzed)
			}
		}
	} else if artifact.Kind == "document" {
		analyzed, engine, anaErr := h.requestBrainMediaAnalysis(artifact.FilePath, "document", artifact.Caption)
		if anaErr != nil {
			log.Printf("document text extraction warning for %s: %v", artifact.FilePath, anaErr)
		} else if analyzed != "" {
			docLabel := artifact.FileName
			if docLabel == "" {
				docLabel = filepath.Base(artifact.FilePath)
			}
			if artifact.Caption != "" {
				extraContext = fmt.Sprintf("%s\n\n[Extracted Document Content (%s | %s)]:\n%s", artifact.Caption, docLabel, engine, analyzed)
			} else {
				extraContext = fmt.Sprintf("[User sent document %s]\n[Extracted Document Content (%s)]:\n%s", docLabel, engine, analyzed)
			}
		}
	}

	prompt := formatMediaPrompt(artifact, extraContext)
	h.enqueuePeerRelayTurn(v, prompt)
	if !h.wrapNoAccessHandler(v, InboxContent{Message: prompt}) {
		h.enqueueAuthorizedTurn(v, prompt)
	}
	return true
}
