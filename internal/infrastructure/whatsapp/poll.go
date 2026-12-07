package whatsapp

import (
	"context"
	"encoding/hex"
	"fmt"
	"strings"

	"go.mau.fi/whatsmeow/types/events"
)

func (s *BotClient) SendPoll(ctx context.Context, chatJID, question string, options []string, selectableCount int) (string, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return "", err
	}
	chat, err := s.ParseJID(chatJID)
	if err != nil {
		return "", fmt.Errorf("invalid chat jid: %w", err)
	}
	question = strings.TrimSpace(question)
	cleaned := make([]string, 0, len(options))
	for _, o := range options {
		if t := strings.TrimSpace(o); t != "" {
			cleaned = append(cleaned, t)
		}
	}
	if question == "" || len(cleaned) < 2 {
		return "", fmt.Errorf("poll requires a question and at least 2 options")
	}
	if selectableCount <= 0 || selectableCount > len(cleaned) {
		selectableCount = 1
	}

	pollMsg := s.client.BuildPollCreation(question, cleaned, selectableCount)
	resp, err := s.client.SendMessage(ctx, chat, pollMsg)
	if err != nil {
		return "", fmt.Errorf("send poll: %w", err)
	}
	return string(resp.ID), nil
}

// DecryptPollVote decrypts an incoming PollUpdateMessage and returns the selected
// option SHA-256 hashes encoded as lowercase hex strings.
func (s *BotClient) DecryptPollVote(ctx context.Context, vote *events.Message) ([]string, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return nil, err
	}
	if vote == nil {
		return nil, fmt.Errorf("poll vote event is nil")
	}
	decrypted, err := s.client.DecryptPollVote(ctx, vote)
	if err != nil {
		return nil, fmt.Errorf("decrypt poll vote: %w", err)
	}
	if decrypted == nil {
		return []string{}, nil
	}
	hashes := make([]string, 0, len(decrypted.GetSelectedOptions()))
	for _, raw := range decrypted.GetSelectedOptions() {
		hashes = append(hashes, hex.EncodeToString(raw))
	}
	return hashes, nil
}
