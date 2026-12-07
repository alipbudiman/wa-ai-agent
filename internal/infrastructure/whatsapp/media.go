package whatsapp

import (
	"context"
	"fmt"

	"go.mau.fi/whatsmeow"
)

func (s *BotClient) DownloadMedia(ctx context.Context, msg whatsmeow.DownloadableMessage) ([]byte, error) {
	if err := s.guardClientReady(ctx); err != nil {
		return nil, err
	}
	if msg == nil {
		return nil, fmt.Errorf("downloadable message is nil")
	}
	data, err := s.client.Download(ctx, msg)
	if err != nil {
		return nil, fmt.Errorf("download whatsapp media: %w", err)
	}
	return data, nil
}
