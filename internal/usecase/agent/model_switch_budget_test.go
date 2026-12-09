package rulebase

import (
	"context"
	"strings"
	"testing"

	ai_providers_api "github.com/alipbudiman/wa-ai-agent.git/internal/infrastructure/ai/api"
	ports "github.com/alipbudiman/wa-ai-agent.git/internal/domain"
	openai "github.com/sashabaranov/go-openai"
)

type fakeBudgetRefresherCompleter struct {
	resp *ai_providers_api.ContextBudgetRefreshResponse
	err  error
}

func (f *fakeBudgetRefresherCompleter) ChatCompletion(context.Context, []openai.ChatCompletionMessage, string, bool, ports.LogLevel, ...string) (string, error) {
	return "", nil
}
func (f *fakeBudgetRefresherCompleter) GetLangSmithRuns(context.Context) ([]ports.LangSmithRunReport, error) {
	return nil, nil
}
func (f *fakeBudgetRefresherCompleter) GetLangSmithSelectRun(context.Context, string) (*ports.LangSmithLogReport, error) {
	return nil, nil
}
func (f *fakeBudgetRefresherCompleter) GetAIDataStatus(context.Context) (*ports.AIDataStatus, error) {
	return nil, nil
}
func (f *fakeBudgetRefresherCompleter) InjectAIConversation(context.Context, string, string) (bool, error) {
	return true, nil
}
func (f *fakeBudgetRefresherCompleter) GetAgentScore(context.Context, string, int) (*ports.AgentScoreReport, error) {
	return nil, nil
}
func (f *fakeBudgetRefresherCompleter) ClearAgentScore(context.Context, string) (int, error) {
	return 0, nil
}
func (f *fakeBudgetRefresherCompleter) GetAgentScoreRaw(context.Context, string, int) ([]byte, error) {
	return nil, nil
}
func (f *fakeBudgetRefresherCompleter) RefreshContextBudget(context.Context) (*ai_providers_api.ContextBudgetRefreshResponse, error) {
	return f.resp, f.err
}

func TestAppendAutoAdjustedContextSummaryOnModelSwitch(t *testing.T) {
	a := &Agents{
		chatCompleter: &fakeBudgetRefresherCompleter{
			resp: &ai_providers_api.ContextBudgetRefreshResponse{
				Status: "success",
				Budgets: map[string]ai_providers_api.ContextWindowBudgetEntry{
					"reply_model": {
						Provider:             "google",
						Model:                "gemini-2.5-flash",
						ContextWindow:        1048576,
						ReserveRatio:         0.25,
						CompactTriggerTokens: 786432,
						Source:               "live:google",
					},
					"agent_model": {
						Provider:             "ollama",
						Model:                "llama3:8b",
						ContextWindow:        8192,
						ReserveRatio:         0.25,
						CompactTriggerTokens: 6144,
						Source:               "live:ollama",
					},
				},
			},
		},
	}

	gotSingle := a.appendAutoAdjustedContextSummary("Reply agent model updated.", "reply_model")
	if !strings.Contains(gotSingle, "Auto Context Window Adjusted") || !strings.Contains(gotSingle, "1048576 tok") || !strings.Contains(gotSingle, "786432 tok") {
		t.Fatalf("unexpected single-slot summary: %s", gotSingle)
	}
	if strings.Contains(gotSingle, "llama3:8b") {
		t.Fatalf("single-slot summary should only contain requested slot, got: %s", gotSingle)
	}

	gotAll := a.appendAutoAdjustedContextSummary("Provider switched.")
	if !strings.Contains(gotAll, "gemini-2.5-flash") || !strings.Contains(gotAll, "llama3:8b") {
		t.Fatalf("all-slot summary missing expected models: %s", gotAll)
	}
}
