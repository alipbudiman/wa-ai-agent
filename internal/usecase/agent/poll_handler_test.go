package rulebase

import (
	"testing"
	"time"
)

func TestParseApprovalIntent(t *testing.T) {
	cases := []struct {
		text       string
		wantIntent string
		wantDelay  time.Duration
	}{
		{"oke approve", "approve", 0},
		{"setuju", "approve", 0},
		{"approve dalam 5 menit", "delayed_approve", 5 * time.Minute},
		{"acc in 30 sec", "delayed_approve", 30 * time.Second},
		{"approve dalam 2 jam", "delayed_approve", 2 * time.Hour},
		{"tolak", "veto", 0},
		{"cancel approve", "veto", 0},
		{"halo apa kabar", "", 0},
	}

	for _, tc := range cases {
		intent, delay := parseApprovalIntent(tc.text)
		if intent != tc.wantIntent || delay != tc.wantDelay {
			t.Fatalf("parseApprovalIntent(%q) = (%q, %v), want (%q, %v)", tc.text, intent, delay, tc.wantIntent, tc.wantDelay)
		}
	}
}
