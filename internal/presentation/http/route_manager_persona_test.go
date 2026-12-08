package route

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/alipbudiman/wa-ai-agent.git/internal/config"
	"github.com/gin-gonic/gin"
)

func TestManagerRouterRegistersBotConfigPersonaRoutesWithoutConflict(t *testing.T) {
	gin.SetMode(gin.TestMode)
	engine := gin.New()
	ManagerRouter(nil, nil, nil, &config.Config{}, engine)

	brainStub := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"agents":[],"ok":true}`))
	}))
	defer brainStub.Close()
	t.Setenv("BRAIN_API_BASE_URL", brainStub.URL)

	req := httptest.NewRequest(http.MethodGet, "/api/bot-config/personas", nil)
	rec := httptest.NewRecorder()
	engine.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 for GET /api/bot-config/personas, got %d: %s", rec.Code, rec.Body.String())
	}
}
