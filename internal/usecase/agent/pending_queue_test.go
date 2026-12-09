package rulebase

import (
	"strings"
	"testing"
)

func TestParsePendingRefArgAndSelectItems(t *testing.T) {
	items := []AgentPendingItem{
		{
			PendingID:     "pm_1111aaaa",
			Parameter:     "send_message",
			PendingNumber: "628136701199",
			RecipientName: "Admin Spa",
			Message:       "Halo min mau booking",
		},
		{
			PendingID:      "pm_2222bbbb",
			Parameter:      "send_file",
			PendingNumber:  "6285892572172",
			RecipientName:  "Riffat",
			PendingFile:    "playground/laporan.zip",
			PendingCaption: "Ini laporannya bro",
		},
	}

	// Bare /send with 2 pending items must ask user to choose instead of guessing.
	_, _, needChoice, errMsg := selectPendingItems(items, "")
	if !needChoice || errMsg != "" {
		t.Fatalf("expected needChoice=true for multiple items with empty ref, got needChoice=%v err=%q", needChoice, errMsg)
	}

	// /send 1 selects item #1
	sel, idxs, needChoice, errMsg := selectPendingItems(items, "1")
	if needChoice || errMsg != "" || len(sel) != 1 || idxs[0] != 1 || sel[0].PendingNumber != "628136701199" {
		t.Fatalf("unexpected select #1 result: sel=%+v idxs=%v err=%q", sel, idxs, errMsg)
	}

	// /send #2 selects item #2
	sel, idxs, _, errMsg = selectPendingItems(items, "#2")
	if errMsg != "" || len(sel) != 1 || idxs[0] != 2 || sel[0].PendingNumber != "6285892572172" {
		t.Fatalf("unexpected select #2 result: sel=%+v idxs=%v err=%q", sel, idxs, errMsg)
	}

	// /send pm_2222bbbb selects by pending_id
	sel, idxs, _, errMsg = selectPendingItems(items, "pm_2222bbbb")
	if errMsg != "" || len(sel) != 1 || idxs[0] != 2 {
		t.Fatalf("unexpected select by id: sel=%+v idxs=%v err=%q", sel, idxs, errMsg)
	}

	// /send all selects both
	sel, idxs, _, errMsg = selectPendingItems(items, "all")
	if errMsg != "" || len(sel) != 2 || len(idxs) != 2 {
		t.Fatalf("unexpected select all: sel=%+v idxs=%v err=%q", sel, idxs, errMsg)
	}

	// Non-ref argument like "/send 628111 halo" parses as "other"
	if kind, _, _ := parsePendingRefArg("628111 halo apa kabar"); kind != "other" {
		t.Fatalf("expected kind=other for freeform /send text, got %q", kind)
	}

	// Formatted list MUST always contain recipient name + number for every item
	formatted := formatPendingListMessage(items, "")
	for _, mustContain := range []string{"[1]", "[2]", "Admin Spa", "628136701199", "Riffat", "6285892572172", "Penerima:"} {
		if !strings.Contains(formatted, mustContain) {
			t.Fatalf("formatted pending list missing %q:\n%s", mustContain, formatted)
		}
	}
}
