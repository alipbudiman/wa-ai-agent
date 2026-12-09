package rulebase

import (
	"context"
	"fmt"
	"log"
	"os"
	"sort"
	"strconv"
	"strings"
	"time"

	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"github.com/alipbudiman/wa-ai-agent.git/internal/infrastructure/databases"
	"github.com/alipbudiman/wa-ai-agent.git/pkg"
	"github.com/sashabaranov/go-openai"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mongodb.org/mongo-driver/v2/bson"
	"google.golang.org/protobuf/proto"
)

func (h *Agents) pendingQueueFilter(args CommandArgs, parameterFilter string) bson.M {
	candidates := h.pendingUserCandidates(args)
	filter := bson.M{}
	if len(candidates) == 1 {
		filter["user"] = candidates[0]
	} else if len(candidates) > 1 {
		filter["user"] = bson.M{"$in": candidates}
	} else {
		filter["user"] = ""
	}
	if strings.TrimSpace(parameterFilter) != "" {
		filter["parameter"] = strings.TrimSpace(parameterFilter)
	} else {
		filter["parameter"] = bson.M{"$in": []string{"send_message", "send_file"}}
	}
	return filter
}

func (h *Agents) listPendingItems(args CommandArgs, parameterFilter string) ([]AgentPendingItem, error) {
	if databases.MongoManager == nil {
		return nil, fmt.Errorf("mongodb manager is not initialized")
	}
	var items []AgentPendingItem
	err := databases.MongoManager.FindAll(
		h.config.Databases.MongoDB.DBAlias,
		h.config.Databases.MongoDB.DBName,
		h.pendingCollectionName(),
		h.pendingQueueFilter(args, parameterFilter),
		&items,
	)
	if err != nil {
		if err == databases.ErrDocumentNotFound {
			return nil, nil
		}
		return nil, err
	}

	sort.SliceStable(items, func(i, j int) bool {
		ci := strings.TrimSpace(items[i].CreatedAt)
		cj := strings.TrimSpace(items[j].CreatedAt)
		if ci != "" && cj != "" && ci != cj {
			return ci < cj
		}
		return items[i].ID.Hex() < items[j].ID.Hex()
	})

	for idx := range items {
		if strings.TrimSpace(items[idx].PendingID) == "" && !items[idx].ID.IsZero() {
			items[idx].PendingID = items[idx].ID.Hex()
		}
		items[idx].RecipientName = h.resolvePendingRecipientName(items[idx])
	}
	return items, nil
}

func (h *Agents) resolvePendingRecipientName(item AgentPendingItem) string {
	stored := strings.TrimSpace(item.RecipientName)
	if stored != "" && stored != strings.TrimSpace(item.PendingNumber) {
		return stored
	}
	if h != nil && h.waclient != nil && strings.TrimSpace(item.PendingNumber) != "" {
		contactInfo, err := h.waclient.GetContact(context.Background(), item.PendingNumber)
		if err == nil {
			if strings.TrimSpace(contactInfo.FullName) != "" {
				return strings.TrimSpace(contactInfo.FullName)
			}
			if strings.TrimSpace(contactInfo.PushName) != "" {
				return strings.TrimSpace(contactInfo.PushName)
			}
		}
	}
	return strings.TrimSpace(item.PendingNumber)
}

func formatRecipientLabel(name, number string) string {
	cleanNum := strings.TrimSpace(number)
	cleanName := strings.TrimSpace(name)
	if cleanName != "" && cleanName != cleanNum {
		return fmt.Sprintf("*%s* (%s)", cleanName, cleanNum)
	}
	if cleanNum != "" {
		return fmt.Sprintf("*%s*", cleanNum)
	}
	return "*unknown*"
}

// parsePendingRefArg parses command arguments like "", "1", "#2", "all", "semua", "pm_abc123".
// Returns kind in {"empty", "all", "index", "id", "other"}.
func parsePendingRefArg(raw string) (kind string, idx int, id string) {
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return "empty", 0, ""
	}
	lower := strings.ToLower(trimmed)
	if lower == "all" || lower == "semua" || lower == "*" {
		return "all", 0, ""
	}
	numToken := strings.TrimPrefix(lower, "#")
	if n, err := strconv.Atoi(numToken); err == nil && n > 0 {
		return "index", n, ""
	}
	if strings.HasPrefix(lower, "pm_") && !strings.ContainsAny(trimmed, " \t\n") {
		return "id", 0, trimmed
	}
	if len(trimmed) == 24 && !strings.ContainsAny(trimmed, " \t\n") {
		if _, err := bson.ObjectIDFromHex(trimmed); err == nil {
			return "id", 0, trimmed
		}
	}
	return "other", 0, ""
}

func selectPendingItems(items []AgentPendingItem, rawRef string) (selected []AgentPendingItem, selectedIndexes []int, needChoice bool, errMsg string) {
	if len(items) == 0 {
		return nil, nil, false, "No pending messages found."
	}
	kind, idx, id := parsePendingRefArg(rawRef)
	switch kind {
	case "empty":
		if len(items) == 1 {
			return []AgentPendingItem{items[0]}, []int{1}, false, ""
		}
		return nil, nil, true, ""
	case "all":
		idxs := make([]int, len(items))
		for i := range items {
			idxs[i] = i + 1
		}
		return items, idxs, false, ""
	case "index":
		if idx < 1 || idx > len(items) {
			return nil, nil, false, fmt.Sprintf("Pending message #%d tidak ditemukan (total pending saat ini: %d).", idx, len(items))
		}
		return []AgentPendingItem{items[idx-1]}, []int{idx}, false, ""
	case "id":
		for i, item := range items {
			if strings.EqualFold(item.PendingID, id) || (!item.ID.IsZero() && strings.EqualFold(item.ID.Hex(), id)) {
				return []AgentPendingItem{item}, []int{i + 1}, false, ""
			}
		}
		return nil, nil, false, fmt.Sprintf("Pending message dengan ID '%s' tidak ditemukan.", id)
	default:
		return nil, nil, false, ""
	}
}

func formatPendingListMessage(items []AgentPendingItem, header string) string {
	if len(items) == 0 {
		return "No pending messages found."
	}
	var b strings.Builder
	if strings.TrimSpace(header) != "" {
		b.WriteString(header)
		b.WriteString("\n\n")
	} else {
		fmt.Fprintf(&b, "📋 *Daftar Pending Messages (%d)*\n\n", len(items))
	}
	for i, item := range items {
		recipient := formatRecipientLabel(item.RecipientName, item.PendingNumber)
		if item.Parameter == "send_file" {
			fmt.Fprintf(&b, "*[%d]* 📎 *File* → Penerima: %s\n", i+1, recipient)
			fmt.Fprintf(&b, "File: `%s`\n", item.PendingFile)
			if strings.TrimSpace(item.PendingCaption) != "" {
				fmt.Fprintf(&b, "Caption: %s\n", item.PendingCaption)
			}
		} else {
			preview := strings.TrimSpace(item.Message)
			if len(preview) > 220 {
				preview = preview[:217] + "..."
			}
			fmt.Fprintf(&b, "*[%d]* 💬 *Pesan* → Penerima: %s\n", i+1, recipient)
			fmt.Fprintf(&b, "```\n%s\n```\n", preview)
		}
		if i < len(items)-1 {
			b.WriteString("\n")
		}
	}
	b.WriteString("\n*Aksi cepat:* `/send 1` | `/send all` | `/unsend 1` | `/unsend all` (atau chat: _\"pending message 1 kirim\"_)")
	return b.String()
}

func (h *Agents) deletePendingItem(item AgentPendingItem) error {
	var filter bson.M
	switch {
	case !item.ID.IsZero():
		filter = bson.M{"_id": item.ID}
	case strings.TrimSpace(item.PendingID) != "":
		filter = bson.M{"pending_id": item.PendingID}
	default:
		filter = bson.M{
			"user":           item.User,
			"parameter":      item.Parameter,
			"pending_number": item.PendingNumber,
		}
	}
	res, err := databases.MongoManager.DeleteOne(
		h.config.Databases.MongoDB.DBAlias,
		h.config.Databases.MongoDB.DBName,
		h.pendingCollectionName(),
		filter,
	)
	if err != nil {
		return err
	}
	if res.DeletedCount == 0 {
		return fmt.Errorf("pending record already cleared")
	}
	return nil
}

// deliverPendingItemFast sends the pending message/file and deletes it from MongoDB immediately,
// then runs inbox persistence, peer-relay registration, and Brain history sync asynchronously
// so the user receives confirmation in <1s instead of waiting for Brain LLM round-trips.
func (h *Agents) deliverPendingItemFast(args CommandArgs, item AgentPendingItem) (string, error) {
	newJID, err := h.waclient.ParseJID(item.PendingNumber)
	if err != nil {
		return "", fmt.Errorf("invalid pending number format (%s): %w", item.PendingNumber, err)
	}

	isFile := item.Parameter == "send_file"
	if isFile {
		caption := strings.TrimSpace(item.PendingCaption)
		if caption == "" {
			caption = "File attached"
		}
		if err := h.waclient.SendFile(context.Background(), newJID.String(), item.PendingFile, caption); err != nil {
			return "", fmt.Errorf("failed to send pending file to %s: %w", item.PendingNumber, err)
		}
		if err := os.Remove(item.PendingFile); err != nil {
			log.Printf("warning: failed to remove sent pending file %s: %v", item.PendingFile, err)
		}
	} else {
		if err := h.waclient.SendText(context.Background(), newJID.String(), &waE2E.Message{
			Conversation: proto.String(item.Message),
		}); err != nil {
			return "", fmt.Errorf("failed to send pending message to %s: %w", item.PendingNumber, err)
		}
	}

	if err := h.deletePendingItem(item); err != nil {
		log.Printf("warning: pending item sent to %s but clear returned: %v", item.PendingNumber, err)
	}

	recipientName := h.resolvePendingRecipientName(item)
	recipientLabel := formatRecipientLabel(recipientName, item.PendingNumber)
	resolvedSender := h.resolveSender(args.Evt)
	requesterChat := h.requesterThreadChatJID(args, resolvedSender)
	groupFlag := h.isFromGroup(args.Evt)
	pushName := ""
	if args.Evt != nil {
		pushName = args.Evt.Info.PushName
	}

	// Background post-delivery bookkeeping (non-blocking -> instant /send notification!).
	go func() {
		contactInfo, cErr := h.waclient.GetContact(context.Background(), item.PendingNumber)
		if cErr != nil {
			log.Printf("warning: contact lookup for %s failed: %v", item.PendingNumber, cErr)
		}
		fullName := contactInfo.FullName
		cPushName := contactInfo.PushName
		displayName := recipientName
		if strings.TrimSpace(fullName) != "" {
			displayName = strings.TrimSpace(fullName)
		} else if strings.TrimSpace(cPushName) != "" {
			displayName = strings.TrimSpace(cPushName)
		}

		inboxMsg := item.Message
		if isFile {
			inboxMsg = fmt.Sprintf("[File Attached] %s", item.PendingCaption)
		}
		if err := h.manager.StoreInboxMessage(ports.InboxMessage{
			JID:        newJID,
			MsgID:      pkg.GenerateUID(),
			FullName:   fullName,
			PushName:   cPushName,
			Number:     item.PendingNumber,
			Message:    inboxMsg,
			FromMe:     true,
			ReceivedAt: time.Now().Unix(),
			Read:       false,
		}); err != nil {
			log.Printf("warning: StoreInboxMessage failed for %s: %v", item.PendingNumber, err)
		}

		relaySummary := strings.TrimSpace(item.Message)
		if isFile {
			relaySummary = strings.TrimSpace(item.PendingCaption)
			if relaySummary == "" {
				relaySummary = fmt.Sprintf("[File sent: %s]", item.PendingFile)
			}
		}
		h.registerPeerRelayOutbound(
			requesterChat,
			resolvedSender.ToNonAD().String(),
			pushName,
			newJID.ToNonAD().String(),
			displayName,
			relaySummary,
			"",
		)

		var senderHistoryMsg, recipientHistoryMsg string
		if isFile {
			senderHistoryMsg = fmt.Sprintf(
				"SYSTEM EVENT: The pending WhatsApp file to %s (%s) has been confirmed and sent successfully.\nFile: %s\nCaption: %s",
				displayName, item.PendingNumber, item.PendingFile, item.PendingCaption,
			)
			recipientHistoryMsg = relaySummary
		} else {
			senderHistoryMsg = fmt.Sprintf(
				"SYSTEM EVENT: The pending WhatsApp message to %s (%s) has been confirmed and sent successfully.\nSent message:\n%s",
				displayName, item.PendingNumber, item.Message,
			)
			recipientHistoryMsg = strings.TrimSpace(item.Message)
			if recipientHistoryMsg == "" {
				recipientHistoryMsg = fmt.Sprintf("[Sent message to %s]", item.PendingNumber)
			}
		}

		if _, err := h.recordAgentHistory(context.Background(), resolvedSender, groupFlag, senderHistoryMsg); err != nil {
			log.Printf("warning: async sender history sync failed for %s: %v", resolvedSender.String(), err)
		}
		if _, err := h.recordAgentHistory(context.Background(), newJID, recipientThreadGroupID(newJID), recipientHistoryMsg); err != nil {
			log.Printf("warning: async recipient history sync failed for %s: %v", newJID.String(), err)
		}
	}()

	return recipientLabel, nil
}

func (h *Agents) notifyAsyncUnsendHistory(args CommandArgs, item AgentPendingItem) {
	resolvedSender := h.resolveSender(args.Evt)
	groupFlag := h.isFromGroup(args.Evt)
	displayName := h.resolvePendingRecipientName(item)
	kind := "message"
	if item.Parameter == "send_file" {
		kind = "file"
	}
	go func() {
		_, err := h.responder.Reply(
			context.Background(),
			[]openai.ChatCompletionMessage{
				{
					Role:    groupFlag,
					Content: fmt.Sprintf("Send %s to %s (%s) has been canceled.", kind, displayName, item.PendingNumber),
				},
			},
			true,
			ports.HISTORY,
			resolvedSender,
		)
		if err != nil {
			log.Printf("warning: async unsend history sync failed: %v", err)
		}
	}()
}
