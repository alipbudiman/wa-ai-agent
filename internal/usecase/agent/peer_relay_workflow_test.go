package rulebase

import (
	"testing"

	cfg_struct "github.com/alipbudiman/wa-ai-agent.git/internal/config/struct"
	"go.mongodb.org/mongo-driver/v2/bson"
)

func TestSessionHasActiveWorkflow(t *testing.T) {
	cases := []struct {
		name string
		sess cfg_struct.PeerRelaySession
		want bool
	}{
		{
			name: "no workflow",
			sess: cfg_struct.PeerRelaySession{SessionID: "s1"},
			want: false,
		},
		{
			name: "disabled workflow",
			sess: cfg_struct.PeerRelaySession{
				SessionID: "s2",
				Workflow:  bson.M{"enabled": false, "status": "awaiting_reply"},
			},
			want: false,
		},
		{
			name: "awaiting reply workflow",
			sess: cfg_struct.PeerRelaySession{
				SessionID: "s3",
				Workflow:  bson.M{"enabled": true, "status": "awaiting_reply"},
			},
			want: true,
		},
		{
			name: "clarifying workflow",
			sess: cfg_struct.PeerRelaySession{
				SessionID: "s4",
				Workflow:  bson.M{"enabled": true, "status": "clarifying"},
			},
			want: true,
		},
		{
			name: "completed workflow",
			sess: cfg_struct.PeerRelaySession{
				SessionID: "s5",
				Workflow:  bson.M{"enabled": true, "status": "completed"},
			},
			want: false,
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := cfg_struct.SessionHasActiveWorkflow(tc.sess); got != tc.want {
				t.Fatalf("SessionHasActiveWorkflow(%s) = %v, want %v", tc.name, got, tc.want)
			}
		})
	}
}
