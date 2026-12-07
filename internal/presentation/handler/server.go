package handler

import (
	"context"
	"fmt"
	"log"
	"strings"
	"time"

	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	"github.com/alipbudiman/wa-ai-agent.git/pkg"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
	"google.golang.org/protobuf/proto"
)

func GetSelfInformation(waClient ports.WhatsAppClient) (types.JID, error) {
	self_jid, err := waClient.GetSelfJID(context.Background())
	if err != nil {
		log.Printf("failed to get self jid: %v", err)
		return types.JID{}, err
	}
	log.Printf("self jid: %s", self_jid)
	return self_jid, nil
}

func GetContactInfo(waClient ports.WhatsAppClient, number string) (types.ContactInfo, error) {
	contact, err := waClient.GetContact(context.Background(), number)
	if err != nil {
		log.Printf("failed to get contact info for %s: %v", number, err)
		return types.ContactInfo{}, err
	}
	log.Printf("contact info for %s: %+v", number, contact)
	return contact, nil

}

func SendMessage(waClient ports.WhatsAppClient, manager ports.Manager, number string, message string, store bool) error {
	_, err := SendMessageWithOptions(waClient, manager, ports.SendMessageOptions{
		To:      number,
		Message: message,
	}, store)
	return err
}

func SendMessageWithOptions(waClient ports.WhatsAppClient, manager ports.Manager, opts ports.SendMessageOptions, store bool) (string, error) {
	msgID, err := waClient.SendMessageWithOptions(context.Background(), opts)
	if err != nil {
		log.Printf("failed to send message to %s: %v", opts.To, err)
		return "", err
	}

	if store {
		contact_info, contactErr := waClient.GetContact(context.Background(), opts.To)
		new_jid, jidErr := waClient.ParseJID(opts.To)
		if contactErr == nil && jidErr == nil {
			storeID := msgID
			if storeID == "" {
				storeID = pkg.GenerateUID()
			}
			err = manager.StoreInboxMessage(ports.InboxMessage{
				JID:        new_jid,
				MsgID:      storeID,
				FullName:   contact_info.FullName,
				PushName:   contact_info.PushName,
				Number:     new_jid.User,
				Message:    opts.Message,
				FromMe:     true,
				ReceivedAt: time.Now().Unix(),
				Read:       true,
			})
			if err != nil {
				log.Printf("failed to store sent message to inbox: %v", err)
			}
		}
	}
	log.Printf("message sent to %s successfully (id=%s)", opts.To, msgID)
	return msgID, nil
}

func SendFile(waClient ports.WhatsAppClient, manager ports.Manager, number string, filePath string, caption string) error {
	_, err := SendFileWithOptions(waClient, manager, ports.SendFileOptions{
		To:       number,
		FilePath: filePath,
		Caption:  caption,
	})
	return err
}

func SendFileWithOptions(waClient ports.WhatsAppClient, manager ports.Manager, opts ports.SendFileOptions) (string, error) {
	msgID, err := waClient.SendFileWithOptions(context.Background(), opts)
	if err != nil {
		log.Printf("failed to send file to %s: %v", opts.To, err)
		return "", err
	}
	log.Printf("file sent to %s successfully (id=%s)", opts.To, msgID)
	return msgID, nil
}

func SendReaction(waClient ports.WhatsAppClient, chatJID, senderJID, messageID, emoji string, fromMe bool) (string, error) {
	return waClient.SendReaction(context.Background(), chatJID, senderJID, messageID, emoji, fromMe)
}

func EditMessage(waClient ports.WhatsAppClient, chatJID, messageID, newText string) (string, error) {
	return waClient.EditMessage(context.Background(), chatJID, messageID, newText)
}

func RevokeMessage(waClient ports.WhatsAppClient, chatJID, senderJID, messageID string) (string, error) {
	return waClient.RevokeMessage(context.Background(), chatJID, senderJID, messageID)
}

func SendChatPresence(waClient ports.WhatsAppClient, chatJID string, composing bool) error {
	return waClient.SendChatPresence(context.Background(), chatJID, composing)
}

func CheckWhatsAppNumbers(waClient ports.WhatsAppClient, numbers []string) ([]ports.WhatsAppNumberCheck, error) {
	return waClient.IsOnWhatsApp(context.Background(), numbers)
}

func GetProfilePicture(waClient ports.WhatsAppClient, target string, preview bool) (*ports.ProfilePictureResult, error) {
	return waClient.GetProfilePicture(context.Background(), target, preview)
}

func GetUserInfo(waClient ports.WhatsAppClient, targets []string) (map[string]ports.UserInfoResult, error) {
	return waClient.GetUserInfo(context.Background(), targets)
}

func BroadcastMessage(waClient ports.WhatsAppClient, message string) error {
	err := waClient.SendText(context.Background(), types.StatusBroadcastJID.String(), &waE2E.Message{
		Conversation: proto.String(message),
	})
	if err != nil {
		log.Printf("failed to broadcast message: %v", err)
		return err
	}
	log.Printf("message broadcast successfully")
	return nil
}

func GetAllContacts(waClient ports.WhatsAppClient) (string, error) {
	contacts, err := waClient.GetAllContacts(context.Background())
	if err != nil {
		log.Printf("failed to get all contacts: %v", err)
		return "", err
	}

	if len(contacts) == 0 {
		return "No contacts found. ask user to send contact", nil
	}

	var contactListBuilder strings.Builder
	contactListBuilder.WriteString("Contact List:\n")
	for jid, contact := range contacts {
		if contact.Found {
			fmt.Fprintf(&contactListBuilder, "  - First Name: %s\n", contact.FirstName)
			fmt.Fprintf(&contactListBuilder, "  - Full Name: %s\n", contact.FullName)
			fmt.Fprintf(&contactListBuilder, "  - Push Name: %s\n", contact.PushName)
			fmt.Fprintf(&contactListBuilder, "  - JID/ID/Number: %s\n", jid)
			contactListBuilder.WriteString("\n---\n")
		}
	}
	return contactListBuilder.String(), nil
}
