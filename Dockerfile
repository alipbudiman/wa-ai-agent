# syntax=docker/dockerfile:1.7

# ==============================================================================
# Stage 1: Builder (Go 1.26 + Swagger generation + static binary compilation)
# ==============================================================================
FROM golang:1.26-bookworm AS builder

WORKDIR /src

# Download dependencies first for optimal layer caching
COPY go.mod go.sum ./
RUN --mount=type=cache,target=/go/pkg/mod \
    go mod download

# Copy only Go source files so edits in brain/ or docs never invalidate Go cache
COPY main.go ./
COPY internal ./internal
COPY pkg ./pkg
COPY skilldev ./skilldev

# Pre-generate Swagger docs at build time so runtime does not need the Go toolchain
RUN --mount=type=cache,target=/go/pkg/mod \
    --mount=type=cache,target=/root/.cache/go-build \
    go run github.com/swaggo/swag/cmd/swag@v1.16.4 init \
        -g main.go \
        -o internal/presentation/http/docs \
        --parseInternal

# Compile stripped, CGO-free binary (modernc.org/sqlite is pure Go)
RUN --mount=type=cache,target=/go/pkg/mod \
    --mount=type=cache,target=/root/.cache/go-build \
    CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/wa-ai-agent ./main.go

# ==============================================================================
# Stage 2: Runtime (minimal Debian slim + Node.js/skills + cloudflared)
# ==============================================================================
FROM debian:bookworm-slim AS runtime

ENV DEBIAN_FRONTEND=noninteractive

ARG CLOUDFLARED_REPO_URL=https://pkg.cloudflare.com/cloudflared
ARG CLOUDFLARED_DIST=bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    git \
    gnupg \
    ca-certificates \
    && mkdir -p --mode=0755 /usr/share/keyrings /etc/apt/keyrings \
    && curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg -o /usr/share/keyrings/cloudflare-main.gpg \
    && echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] ${CLOUDFLARED_REPO_URL} ${CLOUDFLARED_DIST} main" > /etc/apt/sources.list.d/cloudflared.list \
    && curl -fsSL https://deb.nodesource.com/gpgkey/nodesource-repo.gpg.key | gpg --dearmor -o /etc/apt/keyrings/nodesource.gpg \
    && echo "deb [signed-by=/etc/apt/keyrings/nodesource.gpg] https://deb.nodesource.com/node_22.x nodistro main" > /etc/apt/sources.list.d/nodesource.list \
    && apt-get update && apt-get install -y --no-install-recommends \
        nodejs \
        cloudflared \
    && npm install -g skills@latest \
    && npm cache clean --force \
    && cloudflared --version \
    && rm -rf /var/lib/apt/lists/*

ENV DISABLE_TELEMETRY=1 \
    DOCUMENT_STORAGE_DIR=/app/uploads/documents \
    MONGODB_URI=mongodb://host.docker.internal:27017 \
    GIN_SERVER_HOST=0.0.0.0 \
    GIN_SERVER_PORT=8001

WORKDIR /app

# Symlink global skills dir to volume-backed path so skills persist across restarts
RUN mkdir -p /app/.agents /app/data /app/uploads/documents /app/playground \
    && ln -sf /app/.agents /root/.agents \
    && npx --yes skills add https://github.com/vercel-labs/skills --skill find-skills -g -a universal -y \
    && npx --yes skills add https://github.com/juliusbrussee/caveman --skill caveman -g -a universal -y \
    && npx --yes skills list -g --json > /dev/null \
    && skills --version > /dev/null

# Copy compiled binary and only the runtime assets needed by Gin/Swagger
COPY --from=builder /out/wa-ai-agent /usr/local/bin/wa-ai-agent
COPY --from=builder /src/internal/presentation/http/docs/swagger.json /app/internal/presentation/http/docs/swagger.json
COPY internal/presentation/templates /app/internal/presentation/templates
COPY assets /app/assets
COPY skills /app/skills

# Build-time guard: fail early if any required runtime binary or asset is missing
RUN test -x /usr/local/bin/wa-ai-agent \
    && test -s /app/internal/presentation/http/docs/swagger.json \
    && test -f /app/skills/COMMAND_LISTS.md \
    && test -f /app/skills/CAPABILITY.md \
    && test -d /app/internal/presentation/templates \
    && test -f /app/internal/presentation/templates/botconfig.gohtml \
    && test -f /app/internal/presentation/templates/management.gohtml \
    && test -d /app/assets

EXPOSE 8001

# Container liveness: the Gin server must answer /healthz (always 200 while
# the process is up; the JSON payload surfaces the WhatsApp login state).
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -fsS "http://localhost:${GIN_SERVER_PORT}/healthz" || exit 1

CMD ["/usr/local/bin/wa-ai-agent"]
