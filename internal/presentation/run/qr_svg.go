package eventsrunner

import (
	"encoding/base64"
	"fmt"
	"strings"

	"rsc.io/qr"
)

// encodeQRToSVGDataURI encodes a raw WhatsApp QR payload (including 270+ byte
// https://wa.me/settings/linked_devices#2@... strings) into a crisp, spec-compliant
// SVG data URI with a 4-module pure white quiet zone and zero sub-pixel blur.
func encodeQRToSVGDataURI(text string) (string, error) {
	if strings.TrimSpace(text) == "" {
		return "", nil
	}

	code, err := qr.Encode(text, qr.L)
	if err != nil {
		return "", fmt.Errorf("encode qr: %w", err)
	}

	const quietZone = 4
	total := code.Size + quietZone*2

	var path strings.Builder
	path.Grow(code.Size * code.Size * 4)
	for y := 0; y < code.Size; y++ {
		for x := 0; x < code.Size; x++ {
			if code.Black(x, y) {
				fmt.Fprintf(&path, "M%d,%dh1v1h-1z", x+quietZone, y+quietZone)
			}
		}
	}

	svg := fmt.Sprintf(
		`<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 %d %d" shape-rendering="crispEdges"><rect width="%d" height="%d" fill="#ffffff"/><path fill="#000000" d="%s"/></svg>`,
		total, total, total, total, path.String(),
	)

	return "data:image/svg+xml;base64," + base64.StdEncoding.EncodeToString([]byte(svg)), nil
}
