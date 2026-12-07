package rulebase

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"

	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
)

type gameExecuteResponse struct {
	Success  bool     `json:"success"`
	Message  string   `json:"message"`
	Caption  string   `json:"caption"`
	FilePath string   `json:"file_path"`
	Mentions []string `json:"mentions"`
}

func (h *Agents) callBrainGameAPI(game string, payload map[string]any) (*gameExecuteResponse, error) {
	brainURL := strings.TrimRight(strings.TrimSpace(os.Getenv("BRAIN_API_BASE_URL")), "/")
	if brainURL == "" {
		brainURL = strings.TrimRight(strings.TrimSpace(os.Getenv("BRAIN_API_URL")), "/")
	}
	if brainURL == "" {
		brainURL = "http://127.0.0.1:8000"
	}
	endpoint := brainURL + "/api/v1/games/execute"
	if strings.HasSuffix(brainURL, "/api/v1") {
		endpoint = brainURL + "/games/execute"
	}

	reqBody, err := json.Marshal(map[string]any{
		"game":    game,
		"payload": payload,
	})
	if err != nil {
		return nil, err
	}
	req, err := http.NewRequest(http.MethodPost, endpoint, bytes.NewReader(reqBody))
	if err != nil {
		return nil, err
	}
	req.Header.Set("Content-Type", "application/json")

	client := &http.Client{Timeout: 45 * time.Second}
	resp, err := client.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()

	var out gameExecuteResponse
	if err := json.NewDecoder(resp.Body).Decode(&out); err != nil {
		return nil, err
	}
	return &out, nil
}

func (h *Agents) deliverGameResult(chatJID string, res *gameExecuteResponse) {
	if h == nil || h.waclient == nil || res == nil {
		return
	}
	ctx := context.Background()
	text := strings.TrimSpace(res.Caption)
	if text == "" {
		text = strings.TrimSpace(res.Message)
	}
	if strings.TrimSpace(res.FilePath) != "" {
		_, err := h.waclient.SendFileWithOptions(ctx, ports.SendFileOptions{
			To:       chatJID,
			FilePath: res.FilePath,
			Caption:  text,
			Mode:     "auto",
			Mentions: res.Mentions,
		})
		if err == nil {
			return
		}
		text = fmt.Sprintf("%s\n(Gagal kirim gambar: %v)", text, err)
	}
	if text == "" {
		text = "Game selesai dijalankan."
	}
	_, _ = h.waclient.SendMessageWithOptions(ctx, ports.SendMessageOptions{
		To:       chatJID,
		Message:  text,
		Mentions: res.Mentions,
	})
}

func extractTargetFromMentionOrReply(args CommandArgs) string {
	if args.Evt != nil && args.Evt.Message != nil {
		if ci := getMessageContextInfo(args.Evt.Message); ci != nil {
			if len(ci.GetMentionedJID()) > 0 {
				return ci.GetMentionedJID()[0]
			}
			if p := strings.TrimSpace(ci.GetParticipant()); p != "" {
				return p
			}
		}
	}
	return ""
}

// /jodoh [@user1 @user2]
func (h *Agents) JodohGameCmd(args CommandArgs) {
	chatJID := args.Evt.Info.Chat.String()
	payload := map[string]any{
		"chat_jid":     chatJID,
		"send_to_chat": false,
	}
	if args.Evt != nil && args.Evt.Message != nil {
		if ci := getMessageContextInfo(args.Evt.Message); ci != nil {
			mentions := ci.GetMentionedJID()
			if len(mentions) >= 1 {
				payload["member1"] = mentions[0]
			}
			if len(mentions) >= 2 {
				payload["member2"] = mentions[1]
			}
		}
	}
	res, err := h.callBrainGameAPI("jodoh", payload)
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Gagal menjalankan game jodoh: %v", err))
		return
	}
	h.deliverGameResult(chatJID, res)
}

// /saya-mirip
func (h *Agents) SayaMiripGameCmd(args CommandArgs) {
	chatJID := args.Evt.Info.Chat.String()
	senderJID := args.Evt.Info.Sender.ToNonAD().String()
	res, err := h.callBrainGameAPI("saya_mirip", map[string]any{
		"chat_jid":     chatJID,
		"target_user":  senderJID,
		"target_name":  args.Evt.Info.PushName,
		"send_to_chat": false,
	})
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Gagal menjalankan game saya mirip: %v", err))
		return
	}
	h.deliverGameResult(chatJID, res)
}

// /dia-mirip [@user or reply]
func (h *Agents) DiaMiripGameCmd(args CommandArgs) {
	chatJID := args.Evt.Info.Chat.String()
	target := extractTargetFromMentionOrReply(args)
	if target == "" {
		raw := strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(args.Text), "/dia-mirip"))
		target = raw
	}
	if target == "" {
		h.sendCommandText(args, "Gunakan: `/dia-mirip @user` atau reply pesan seseorang dengan `/dia-mirip`.")
		return
	}
	res, err := h.callBrainGameAPI("dia_mirip", map[string]any{
		"chat_jid":     chatJID,
		"target_user":  target,
		"send_to_chat": false,
	})
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Gagal menjalankan game dia mirip: %v", err))
		return
	}
	h.deliverGameResult(chatJID, res)
}

// /tebak-gambar [start|jawab <teks>|hint|stop|top]
func (h *Agents) TebakGambarGameCmd(args CommandArgs) {
	chatJID := args.Evt.Info.Chat.String()
	senderJID := args.Evt.Info.Sender.ToNonAD().String()
	rest := strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(args.Text), "/tebak-gambar"))
	fields := strings.Fields(rest)

	action := "start"
	guess := ""
	if len(fields) > 0 {
		sub := strings.ToLower(fields[0])
		switch sub {
		case "start", "mulai":
			action = "start"
		case "hint", "bantuan":
			action = "hint"
		case "stop", "nyerah":
			action = "stop"
		case "top", "leaderboard", "skor":
			action = "leaderboard"
		case "jawab", "answer":
			action = "answer"
			if len(fields) > 1 {
				guess = strings.TrimSpace(strings.Join(fields[1:], " "))
			}
		default:
			action = "answer"
			guess = rest
		}
	}

	res, err := h.callBrainGameAPI("tebak_gambar", map[string]any{
		"chat_jid":     chatJID,
		"action":       action,
		"guess":        guess,
		"player_jid":   senderJID,
		"player_name":  args.Evt.Info.PushName,
		"send_to_chat": false,
	})
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Gagal menjalankan Tebak Gambar: %v", err))
		return
	}
	h.deliverGameResult(chatJID, res)
}

// /gacha-card
func (h *Agents) GachaCardGameCmd(args CommandArgs) {
	chatJID := args.Evt.Info.Chat.String()
	senderJID := args.Evt.Info.Sender.ToNonAD().String()
	res, err := h.callBrainGameAPI("gacha_card", map[string]any{
		"chat_jid":     chatJID,
		"player_jid":   senderJID,
		"player_name":  args.Evt.Info.PushName,
		"action":       "draw",
		"send_to_chat": false,
	})
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Gagal menjalankan Gacha Card: %v", err))
		return
	}
	h.deliverGameResult(chatJID, res)
}

// /my-gacha
func (h *Agents) MyGachaGameCmd(args CommandArgs) {
	chatJID := args.Evt.Info.Chat.String()
	senderJID := args.Evt.Info.Sender.ToNonAD().String()
	res, err := h.callBrainGameAPI("gacha_card", map[string]any{
		"chat_jid":     chatJID,
		"player_jid":   senderJID,
		"player_name":  args.Evt.Info.PushName,
		"action":       "inventory",
		"send_to_chat": false,
	})
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Gagal mengambil koleksi gacha: %v", err))
		return
	}
	h.deliverGameResult(chatJID, res)
}

// /minesweeper [start [size] [mines] | open <row> <col> | flag <row> <col> | status | stop]
func (h *Agents) MinesweeperGameCmd(args CommandArgs) {
	chatJID := args.Evt.Info.Chat.String()
	rest := strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(args.Text), "/minesweeper"))
	fields := strings.Fields(rest)

	payload := map[string]any{
		"chat_jid": chatJID,
		"action":   "start",
	}
	if len(fields) > 0 {
		sub := strings.ToLower(fields[0])
		switch sub {
		case "start", "mulai":
			payload["action"] = "start"
			if len(fields) >= 2 {
				if sz, err := strconv.Atoi(fields[1]); err == nil {
					payload["size"] = sz
				}
			}
			if len(fields) >= 3 {
				if mn, err := strconv.Atoi(fields[2]); err == nil {
					payload["mines"] = mn
				}
			}
		case "open", "reveal", "buka":
			payload["action"] = "reveal"
			if len(fields) >= 3 {
				if r, err := strconv.Atoi(fields[1]); err == nil {
					payload["row"] = r
				}
				if c, err := strconv.Atoi(fields[2]); err == nil {
					payload["col"] = c
				}
			}
		case "flag", "tandai":
			payload["action"] = "flag"
			if len(fields) >= 3 {
				if r, err := strconv.Atoi(fields[1]); err == nil {
					payload["row"] = r
				}
				if c, err := strconv.Atoi(fields[2]); err == nil {
					payload["col"] = c
				}
			}
		case "status":
			payload["action"] = "status"
		case "stop":
			payload["action"] = "stop"
		default:
			if len(fields) >= 2 {
				if r, err1 := strconv.Atoi(fields[0]); err1 == nil {
					if c, err2 := strconv.Atoi(fields[1]); err2 == nil {
						payload["action"] = "reveal"
						payload["row"] = r
						payload["col"] = c
					}
				}
			}
		}
	}

	res, err := h.callBrainGameAPI("minesweeper", payload)
	if err != nil {
		h.sendCommandText(args, fmt.Sprintf("❌ Gagal menjalankan Minesweeper: %v", err))
		return
	}
	h.deliverGameResult(chatJID, res)
}
