# syntax=docker/dockerfile:1.7

# ==============================================================================
# Stage 1: Python Dependency Builder (isolated venv + BuildKit pip cache)
# ==============================================================================
FROM python:3.13-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY requirements.txt /tmp/requirements.txt
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --upgrade pip \
    && pip install -r /tmp/requirements.txt

# ==============================================================================
# Stage 2: Runtime (Python 3.13 slim + Node.js/skills + cloudflared + tmux)
# ==============================================================================
FROM python:3.13-slim AS runtime

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DISABLE_TELEMETRY=1 \
    DOCUMENT_STORAGE_DIR=/app/uploads/documents \
    MONGODB_URI=mongodb://host.docker.internal:27017 \
    PATH="/opt/venv/bin:$PATH"

ARG CLOUDFLARED_REPO_URL=https://pkg.cloudflare.com/cloudflared
ARG CLOUDFLARED_DIST=any

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    gnupg \
    git \
    tmux \
    ffmpeg \
    tesseract-ocr \
    tesseract-ocr-eng \
    tesseract-ocr-ind \
    fonts-dejavu-core \
    ca-certificates \
    apt-transport-https \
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

WORKDIR /app/brain

# Symlink global skills dir to volume-backed path and ensure runtime directories exist
RUN mkdir -p /app/.agents /app/playground/runSubagent /app/uploads/documents \
    && ln -sf /app/.agents /root/.agents \
    && echo 'export PATH="/opt/venv/bin:$PATH"' >> /root/.bashrc \
    && npx --yes skills add https://github.com/vercel-labs/skills --skill find-skills -g -a universal -y \
    && npx --yes skills add https://github.com/juliusbrussee/caveman --skill caveman -g -a universal -y \
    && npx --yes skills list -g --json > /dev/null \
    && skills --version > /dev/null

# Copy pre-built virtual environment from builder stage
COPY --from=builder /opt/venv /opt/venv

# Copy application source and runtime skill/instruction docs last for optimal cache hits
COPY .claude /app/.claude
COPY skills /app/skills
COPY AGENTS.md /app/AGENTS.md
COPY brain /app/brain

# Build-time guard: fail early if core Python imports, media binaries, or required runtime docs are missing
RUN test -f /app/brain/app.py \
    && test -f /app/skills/CAPABILITY.md \
    && test -f /app/skills/COMMAND_LISTS.md \
    && command -v ffmpeg > /dev/null \
    && command -v tesseract > /dev/null \
    && /opt/venv/bin/python -c "import fastapi, uvicorn, langgraph, pymongo, PIL, qrcode, pytesseract, faster_whisper"

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD curl -fsS http://localhost:8000/api/v1/checkhealth || exit 1

CMD ["uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000"]
