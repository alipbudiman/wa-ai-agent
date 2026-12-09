# WaNexus AI Agent

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Security Policy](https://img.shields.io/badge/Security-Policy-blue.svg)](SECURITY.md)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)
[![Go Version](https://img.shields.io/badge/Go-1.26+-00ADD8?logo=go)](go.mod)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](requirements.txt)

> **An intelligent, containerized WhatsApp AI agent bridging a Go-based WhatsApp runtime with a powerful Python-based reasoning engine.**

WaNexus is a state-of-the-art AI-powered WhatsApp bot system. It leverages a modern microservice architecture, separating the high-concurrency WhatsApp connection handling (written in Go) from the heavy, stateful LLM orchestration (written in Python using FastAPI and LangGraph/LangChain).

## 🚀 Key Features

* **Multi-Agent Reasoning Engine (`LangGraph`):** Orchestrates 4 specialized AI agents (**Main**, **Reply**, **Research**, and **Code**) with MongoDB state checkpointing, automated tool routing, and per-agent **Persona & Playground Studio** customization.
* **Reply Agent v2 Stateful Conversational Workflow:**
  * **Native Multi-Turn History & WA Sync:** Preserves natural `HumanMessage`/`AIMessage` pairs (no single-turn flattening), strips noisy system wrappers on remote sends, and fetches recent threads via the Go `GET /v1/chat/history/:number` harness.
  * **Hybrid Memory Stack:** Combines Knowledge Base RAG, a **Living Short-Term Memo** (`topic_arc`, `user_understanding`, `user_mood`, `relationship_tone`, `open_commitments`, `ai_stance`), and a **Dynamic Long-Term Memory** curated automatically by an LLM **Memory Curator Subagent** (`ADD`/`UPDATE`/`DELETE`/`NOOP`).
  * **Per-Guest Context & HITL Isolation Instruction:** Supports per-chat `additional_context` (behavioral + tool directives) and `isolation_instruction` (`follow_main=true|false`) with mandatory Human-in-the-Loop confirmation before activation.
  * **Dual-Mode Delayed Reply Timer (`ReplyTimerService`):** Supports human-like delayed follow-ups (`suppress_immediate_reply=false|true`) via `schedule_delayed_reply` backed by a persistent MongoDB background worker.
  * **Isolated `chat_storage` & Multimodal Vision:** Per-chat sandboxed directory (`playground/chat_storage/<hash>/`, 20 MB cap, magic-bytes executable blocking, SHA-256 deduplication) with automatic Vision/document inspection, chat-scoped file send-back (`send_file_from_chat_storage`), and dynamic attachment forwarding to Reply Admins / Peer-Relay.
* **Dynamic Context Window Budgeting & Auto Model-Switch Probe:** Automatically resolves each provider/model's true context capacity (`Ollama /api/show`, `OpenRouter /api/v1/models`, `Google Gemini inputTokenLimit`, and 7-provider fallback registry up to 1M–2M tokens), reserves **20–30% (default 25%)** compaction headroom, and immediately re-probes + auto-adjusts all 4 agents when switching providers or models via `/select-providers`, `/agent-model-config`, or provider config commands.
* **Bulk Receive (Per-Chat Message Batching):** Collects rapid message bursts per chat (and per `chat|sender` in groups) over a configurable window (**default 7s**, range `1–30s`, scope `all`/`reply_only`/`authorized_only`) before invoking the AI in one unified turn, while letting slash commands bypass instantaneously.
* **Multi-Item Pending Queue, LLM HITL & Anti-Leak Runtime:**
  * **Context-Aware LLM HITL:** Supports `approve`, `cancel`, `modify`, and `explain` flows plus server-verified Admin Access Harnesses for controlling Reply Admins, Vector DB CRUD, Bot Config, Personas, and Guest Controls directly in chat.
  * **Numbered Multi-Pending Queue (`#1, #2, ...`):** Queues multiple on-hold messages and files concurrently without overwriting, always displays mandatory recipient info (`recipient_name` + `recipient_number`), exposes full AI CRUD + Send (`manage_pending_messages`: e.g. `"pending message 1 kirim"` or in-place edits), supports `/message-pending`, `/send [1|all|id]`, `/unsend [1|all|id]`, `/file-pending`, `/file-send`, `/file-unsend`, and delivers **instant (<1s)** WhatsApp confirmations with background history sync.
  * **Textual Tool-Call Coercion & Anti-Leak Guard:** Automatically normalizes inline `<tool_call>`, `<function_call>`, `<minimax:tool_call>`, and `[TOOL_CALL]` markup across all providers, escalates leaked calls from `direct_chat` to `tools`, and strips residual markup before replying.
* **Multimodal Pipeline (STT + LLM Vision + Document Reader):** Voice note Speech-to-Text (`local` / `api`), Vision-first image/sticker understanding with Tesseract OCR fallback, and unified extraction for PDF, DOCX, XLSX, PPTX, TXT, CSV, and JSON.
* **Always-On Inbox, Peer-to-Peer Proactive Relay & Admin Scheduler:**
  * Records external chats into **Inbox Control** even when `/auto-reply-config` is `off`.
  * Maintains **Peer-to-Peer Proactive Relay** sessions (keeping sender ↔ receiver context + dynamic WIB time-aware workflow follow-ups) regardless of auto-reply state.
  * Built-in **WIB (`Asia/Jakarta`) Scheduled Task Engine** (`SchedulerEngine`) with CAS locking and automatic retries for cron/one-shot AI tasks (`main`, `research`, `code`).
* **Group Governance, Native WhatsApp Tools & Games:** Bot-admin guard before group CRUD, opt-in Group Event Memory & Anti-Unsend tracking, Anti-Link moderation, member timeouts, native Polls & Grill-Us approval workflows (`/poll`, `/grill-us`, `/approve`, `/veto`), AI Expressive Reactions, Sticker/GIF/View-Once toggles, and local group mini-games (`/jodoh`, `/saya-mirip`, `/dia-mirip`, `/tebak-gambar`, `/gacha-card`, `/minesweeper`).
* **Multi-Provider Embeddings, RAGAS Scoring & Container Security:** Supports Ollama, OpenAI, and NVIDIA NIM embeddings, RAGAS Faithfulness + Cosine Similarity evaluation (`/show-agent-score`), `ADMIN_SECRET_KEY` certificate-based UI login, and multi-stage Docker builds (`golang:1.26-bookworm` → `debian:bookworm-slim`, `python:3.13-slim`).

---

## 🧠 Architecture & Recent Feature Deep-Dive

### 1. Dual-Core Microservice Architecture
* **`wa-agent` (Go + WhatsMeow + Gin, port `8001`):** Manages WhatsApp Multi-Device sessions (QR SVG + Phone Pairing), per-chat Bulk Receive batching, slash commands, multi-item pending queue dispatch, group moderation/event tracking, inbound media download + analysis triggers, Manager UI templates, and `ADMIN_SECRET_KEY` authentication.
* **`brain` (Python + FastAPI + LangGraph + MongoDB, port `8000`):** Runs the 4 LangGraph/SDK agents (**Main**, **Reply v2**, **Research**, **Code Worker**), auto context-window probing, vector indexing & hybrid retrieval, **Memory Curator Subagent**, **ReplyTimerService**, and **SchedulerEngine**.

### 2. Pending Queue & Remote Messaging Workflow
1. When outbound `send_message` / `send_file` uses HITL (`hitl=true` to another contact), it appends a new item (`pm_...`) to the sender's queue instead of overwriting prior holds and resolves the contact's display name + number.
2. Users or AI agents can inspect (`get_current_pending_message` / `/message-pending`), edit text/recipient in place without `/unsend` (`manage_pending_messages action="update"`), cancel specific items (`/unsend 1`, `/unsend all`), or send specific items (`/send 1`, `/send all`, or natural chat *"pending message 1 kirim"*).
3. Confirmed sends execute delivery + queue cleanup synchronously for sub-second confirmation replies, while Inbox persistence, Peer-Relay registration, and Brain conversation sync complete asynchronously.

### 3. Manager Web UI & Auth (`http://localhost:8001`)
Protected globally by `ADMIN_SECRET_KEY` HMAC-signed certificate sessions (`/login` & `/logout`; `/v1/*` service-to-service routes remain accessible to the internal `brain` container):

| Route | Module | Key Capabilities |
| :--- | :--- | :--- |
| `/` | **Hub & WA Auth** | Live SVG QR Login + Phone Pairing Code (`/api/bot/qr/pair-phone`) |
| `/access` | **01 Access Manager** | Manage allowed WhatsApp numbers & JIDs (`manager_access`) |
| `/access/replyadmin` | **Reply Admins & Escalation** | Manage escalated guest notifications & pause/resume AI auto-reply per contact |
| `/reports` | **02 Reports** | View LangSmith execution runs & agent traces |
| `/inbox` | **03 Inbox Control** | Always-on incoming/outbound message recorder (works even when auto-reply is OFF) |
| `/management` | **04 Group, Chat & Contact** | Direct WhatsApp sends, group inspection, and contact lookups |
| `/artifacts` | **08 Artifacts & Playground** | View cached Mermaid agent flow diagrams & manage `/app/playground` files |
| `/toolsbuilder` | **09 Tool Builder** | Build custom HTTP & Python-backed AI tools dynamically |
| `/database` | **10 Vector Database** | Multi-agent RAG ingestion (files/URLs), inspect chunks, and configure embedding providers |
| `/catalog` | **11 Catalog** | Product CRUD, image uploads, and global catalog AI instructions |
| `/bot-config` | **12 Bot Config & Personas** | Configure notifications, AI reactions, Sticker/GIF/View-Once, STT/OCR engines, Bulk Receive (window/scope), and Per-Agent Personas + Playground Studio |

### 4. Essential WhatsApp Commands Reference
Use `/help` in WhatsApp to list all registered commands. Common categories:
* **Pending & Messaging:** `/message-pending`, `/send [idx|all|id]`, `/unsend [idx|all|id]`, `/file-pending`, `/file-send [idx|all]`, `/file-unsend [idx|all]`, `/relays`, `/relay-close`, `/contact-info`, `/show-contacts`, `/checkwa`, `/userinfo`, `/getpict`
* **Models & Providers (Auto Context-Window Adjust):** `/select-providers`, `/agent-model-config [main|code|research|reply|embed] [provider] [model]`, `/ollama-config`, `/openrouter-config`, `/openai-config`, `/google-config`, `/anthropic-config`, `/nvidia-config`, `/minimax-config`
* **Behavior & Media Toggles:** `/auto-reply-config`, `/ai-group-interaction-config`, `/bot-notif`, `/stt-mode`, `/ocr-mode`, `/sticker-mode`, `/gif-mode`, `/viewonce-mode`
* **Direct Agents & Quality:** `/reply`, `/research`, `/code`, `/show-agent-score`, `/tavily-config`, `/langsmith-config`
* **Groups, Polls & Games:** `/groups`, `/group-info`, `/kick`, `/add`, `/promote`, `/demote`, `/group-name`, `/group-topic`, `/group-announce`, `/group-lock`, `/group-link`, `/join-link`, `/antilink`, `/timeout`, `/untimeout`, `/tagall`, `/group-hitl`, `/group-memory`, `/group-events`, `/anti-unsend`, `/revoked-log`, `/poll`, `/grill-us`, `/approve`, `/veto`, `/jodoh`, `/saya-mirip`, `/dia-mirip`, `/tebak-gambar`, `/gacha-card`, `/my-gacha`, `/minesweeper`

## 📸 Application Preview

Click any screenshot to view it at full size:

<p>
  <a href="doc/imgs/IMG_20261116_235241_461.jpg"><img src="doc/imgs/IMG_20261116_235241_461.jpg" alt="Application preview 1" width="180"></a>
  <a href="doc/imgs/IMG_20261116_235245_141.jpg"><img src="doc/imgs/IMG_20261116_235245_141.jpg" alt="Application preview 2" width="180"></a>
  <a href="doc/imgs/IMG_20261116_235248_065.jpg"><img src="doc/imgs/IMG_20261116_235248_065.jpg" alt="Application preview 3" width="180"></a>
  <a href="doc/imgs/IMG_20261116_235251_176.jpg"><img src="doc/imgs/IMG_20261116_235251_176.jpg" alt="Application preview 4" width="180"></a>
  <a href="doc/imgs/IMG_20261116_235255_303.jpg"><img src="doc/imgs/IMG_20261116_235255_303.jpg" alt="Application preview 5" width="180"></a>
  <a href="doc/imgs/IMG_20261116_235259_978.jpg"><img src="doc/imgs/IMG_20261116_235259_978.jpg" alt="Application preview 6" width="180"></a>
  <a href="doc/imgs/IMG_20261116_235302_830.jpg"><img src="doc/imgs/IMG_20261116_235302_830.jpg" alt="Application preview 7" width="180"></a>
</p>

## 🔗 Quick Links

Once the system is running, you can access the following services locally:
- **Manager UI Hub (Login with `ADMIN_SECRET_KEY`):** [http://localhost:8001](http://localhost:8001/) ([`/bot-config`](http://localhost:8001/bot-config), [`/inbox`](http://localhost:8001/inbox), [`/database`](http://localhost:8001/database), [`/access/replyadmin`](http://localhost:8001/access/replyadmin))
- **WhatsApp Bot Server Docs (Go):** [http://localhost:8001/swagger/index.html](http://localhost:8001/swagger/index.html)
- **Brain API Docs (Python):** [http://localhost:8000/docs](http://localhost:8000/docs)
- **Ollama API:** [http://localhost:11434](http://localhost:11434)

---

## 🛠️ Docker Quick Start (Go + Brain + MongoDB + Redis + Ollama)

### Prerequisites
- [Docker Desktop](https://www.docker.com/products/docker-desktop/) installed and running.
- Execute all commands from the repository root (where `docker-compose.yml` resides).

Verify available services:
```bash
docker compose config --services
```
*Expected output: `mongo` (Atlas Local), `redis`, `ollama`, `brain`, `wa-agent`*

### 1. Initial Setup Sequence
Before starting the full stack, you must prepare your LLM backend (Ollama, Anthropic, or OpenRouter). The recommended path is to begin with Ollama.

**Environment Configurations:**
Copy `.env.example` to `.env` and fill in your secrets (`ADMIN_SECRET_KEY` is required to unlock the Manager UI):
```bash
cp .env.example .env
```
Example `.env` configuration:
```env
ADMIN_SECRET_KEY=change_me_to_a_strong_secret
# MONGODB_URI=mongodb+srv://...  # Leave commented to use bundled Docker MongoDB (mongodb://mongo:27017)
MONGODB_DB_NAME=wa_ai_agent_db
REDIS_PASSWORD=change_me_redis_password
APP_MODE=release

# Optional: override host ports or bind addresses if needed on your VPS
# Internal services (mongo, redis, redisinsight, ollama, brain) default to 127.0.0.1
# WA_AGENT_HOST_BIND=0.0.0.0
# WA_AGENT_HOST_PORT=8001
# BRAIN_HOST_PORT=8002
```

> **Pro Tip:** If you want to use **MongoDB Atlas Cloud**, simply set your connection string in the `MONGODB_URI` variable inside `.env`. Docker will automatically prioritize your cloud database over the local container.
>
> **VPS Security Note:** By default, Docker Compose binds `mongo` (`27017`), `redis` (`6379`), `redisinsight` (`5540`), `ollama` (`11434`), and `brain` (`8000`) to `127.0.0.1` so Docker port publishing does not bypass host firewalls (such as UFW) and expose internal services to the public internet. Always set a strong `REDIS_PASSWORD` in `.env` on VPS deployments. Use an SSH tunnel (`ssh -L 5540:127.0.0.1:5540 user@vps`) if you need remote access to internal tools like RedisInsight.

### 2. Start Core Data Services (MongoDB + Redis)
```bash
docker compose up -d mongo redis
```

Verify database services are running:
```bash
docker compose ps mongo redis
docker compose logs --tail=50 redis
```

### 3. Start the Ollama Service
```bash
docker compose up -d ollama
```

Verify that Ollama is up and running:
```bash
docker compose ps ollama
docker compose logs --tail=50 ollama
```

### 4. Ollama Authentication (Required for Cloud Models)
Sign in to Ollama Cloud to access powerful external models. Open the linked provided in the terminal to complete your login:
```bash
docker compose exec ollama ollama signin
```
> **Why Ollama Cloud?** It integrates automatically with our AI agent SDKs without requiring independent Anthropic or OpenAI API keys out of the box, offering highly capable models for intensive coding and debugging tasks.

### 5. Provision Primary AI Models
Pull your desired model into the container. For first-time setups, we recommend the `gemma4:cloud` model:
```bash
docker compose exec ollama ollama pull gemma4:cloud
```
*Note: You can configure other providers like OpenRouter, Anthropic, or Nvidia API via the Manager UI, or by utilizing the `/select-providers` command within WhatsApp once the bot is active.*

Verify model installation:
```bash
docker compose exec ollama ollama list
```

### 6. Launch the Full Stack
Start the remaining application stack (Docker BuildKit is enabled automatically via `# syntax=docker/dockerfile:1.7` for fast Go module and pip caching):
```bash
docker compose up -d --build
```
Ensure all services are running and healthy (`mongo`, `redis`, `brain`, and `wa-agent` all include Docker healthchecks):
```bash
docker compose ps
```

> **Faster Targeted Rebuilds:** Because the Go (`wa-agent`) and Python (`brain`) Dockerfiles use multi-stage builds with isolated source copies, you only need to rebuild the service you changed:
> ```bash
> # After editing Go code
> docker compose up -d --build wa-agent
>
> # After editing Python code in brain/
> docker compose up -d --build brain
> ```
> Healthcheck endpoints:
> - `wa-agent`: `http://localhost:8001/healthz`
> - `brain`: `http://localhost:8000/api/v1/checkhealth`

### 7. Verify `npx skills` Inside Containers
Both `wa-agent` and `brain` images automatically install Node.js 22, the `skills` CLI, and the global skills (`find-skills` and `caveman`) during `docker build` — **you do not need to install Node.js/npm or run `npx skills` on your host/VPS**.

To verify that everything is installed properly **inside the running containers**, run:
```bash
docker compose exec wa-agent sh -lc "node -v && npm -v && npx --yes skills --version && npx --yes skills list -g --json"
docker compose exec brain sh -lc "node -v && npm -v && npx --yes skills --version && npx --yes skills list -g --json"
```
Expected: Node.js v22.x, npm, and CLI versions are printed, and `find-skills` + `caveman` appear in the global skills list.

To stop the entire stack cleanly:
```bash
docker compose down
```

---

## 🛟 Troubleshooting & Notes

- **"401 Unauthorized" from Brain Logs:** Re-run the `ollama signin` sequence inside the `ollama` container.
- **`wa-agent-redis` is `unhealthy` (`Health check exceeded timeout`) and `brain` / `wa-agent` stay `Created`:**
  This happens if Redis is blocked by a runaway script or corrupted/abused AOF state (for example if port `6379` was previously exposed without `REDIS_PASSWORD`). To recover cleanly without deleting WhatsApp sessions or MongoDB data:
  1. Ensure `REDIS_PASSWORD` is set in `.env` and internal binds remain `127.0.0.1`.
  2. Recreate Redis and wipe only the Redis volume:
     ```bash
     docker compose stop redis brain wa-agent redisinsight
     docker compose rm -f redis
     docker volume rm wa-ai-agent_redis_data
     docker compose up -d --build
     ```
- **Service "ollama" is not running:** Run the following recovery sequence:
  ```bash
  docker compose up -d ollama
  docker compose ps ollama
  docker compose exec ollama ollama pull gpt-oss:20b-cloud
  ```
- **Data Persistence:**
  - Authentication data is persisted within the `ollama_data` Docker volume.
  - **MongoDB Atlas Local**, Redis data, and WA Sessions are similarly volume-backed.
  - Shared playground files are kept in `playground_data` (mapped to `/app/playground`).
- **Resetting the Environment:**
  Running `docker compose down` will stop containers but retain data. If you intend to completely wipe the system state (requiring a re-login and model re-download), use `docker compose down -v`.

---

## 🤝 Contributing

Contributions are what make the open-source community such an amazing place to learn, inspire, and create. Any contributions you make are **greatly appreciated**.

1. Fork the Project
2. Create your Feature Branch (`git checkout -b feat/AmazingFeature`)
3. Commit your Changes (`git commit -m 'feat: add some AmazingFeature'`)
4. Push to the Branch (`git push origin feat/AmazingFeature`)
5. Open a Pull Request

Please read [CONTRIBUTING.md](CONTRIBUTING.md) for detailed guidelines on our development workflow, coding standards, and pull request process.

### 👥 Contributors

Thanks goes to these wonderful people who have contributed to **WaNexus AI Agent**:

<a href="https://github.com/alipbudiman/wa-ai-agent/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=alipbudiman/wa-ai-agent" alt="WaNexus Contributors" />
</a>

*Maintained by **[Alif Budiman](https://github.com/alipbudiman)** — View the full list of [contributors](https://github.com/alipbudiman/wa-ai-agent/graphs/contributors).*

---

## 🌟 Credits & Acknowledgments

**WaNexus AI Agent** is built upon the work of outstanding open-source projects, frameworks, and community skills:

### 🟢 Go Runtime & WhatsApp Core
- [**WhatsMeow (`tulir/whatsmeow`)**](https://github.com/tulir/whatsmeow) — Go library for the WhatsApp Web multidevice API.
- [**Gin Web Framework (`gin-gonic/gin`)**](https://github.com/gin-gonic/gin) — High-performance HTTP web framework powering the bot server and Manager UI endpoints.
- [**Swaggo (`swaggo/swag` & `gin-swagger`)**](https://github.com/swaggo/swag) — Automated Swagger 2.0 API documentation generator for Go.
- [**Modernc SQLite (`modernc.org/sqlite`)**](https://gitlab.com/cznic/sqlite) — Pure-Go (CGO-free) SQLite driver used for WhatsApp session persistence.
- [**MongoDB Go Driver**](https://github.com/mongodb/mongo-go-driver) & [**go-openai (`sashabaranov/go-openai`)**](https://github.com/sashabaranov/go-openai) — Database and LLM client integrations in Go.

### 🧠 Python Brain & AI Orchestration
- [**LangGraph**](https://github.com/langchain-ai/langgraph) & [**LangChain**](https://github.com/langchain-ai/langchain) — Stateful agent orchestration, tool routing, and MongoDB checkpointing (`langgraph-checkpoint-mongodb`).
- [**FastAPI**](https://github.com/fastapi/fastapi) & [**Uvicorn**](https://github.com/encode/uvicorn) — High-performance async Python API framework for the cognitive backend.
- [**Model Context Protocol (MCP)**](https://github.com/modelcontextprotocol/python-sdk) & [**Claude Agent SDK**](https://github.com/anthropics/claude-agent-sdk-python) — Standardized tool/context protocols and autonomous agent SDKs.
- [**Ragas (`explodinggradients/ragas`)**](https://github.com/explodinggradients/ragas) — Agent response evaluation and faithfulness scoring.
- [**Tavily (`langchain-tavily`)**](https://tavily.com/) — Real-time web search and factual grounding for AI agents.

### 🧩 Agent Skills & Plugins Ecosystem
- [**Vercel Labs Skills (`vercel-labs/skills`)**](https://github.com/vercel-labs/skills) — The `npx skills` CLI and `find-skills` discovery system integrated into the containers.
- [**Caveman (`juliusbrussee/caveman`)**](https://github.com/juliusbrussee/caveman) — Ultra-compressed, token-efficient communication skill and plugin.
- [**LangGraph DeepAgents (`langchain-ai/deepagents`)**](https://github.com/langchain-ai/deepagents) — `langgraph-docs` skill for stateful multi-agent architecture reference.
- [**Anthropic Skills (`anthropics/skills`)**](https://github.com/anthropics/skills) — `frontend-design` skill for crafting production-grade web interfaces.

### 🐳 Infrastructure & Model Providers
- [**Ollama (`ollama/ollama`)**](https://github.com/ollama/ollama) — Local and cloud LLM model runner.
- [**MongoDB Atlas Local**](https://www.mongodb.com/docs/atlas/cli/current/atlas-cli-deploy-local/) & [**Redis**](https://github.com/redis/redis) — Vector search database, persistent memory store, and caching layer.
- [**Cloudflare Tunnel (`cloudflare/cloudflared`)**](https://github.com/cloudflare/cloudflared) — Secure ingress tunneling bundled in the container runtime.
- **Supported AI Providers:** [Anthropic](https://www.anthropic.com/), [OpenAI](https://openai.com/), [Google Gemini (`google-genai`)](https://ai.google.dev/), [OpenRouter](https://openrouter.ai/), [NVIDIA NIM](https://build.nvidia.com/), [MiniMax](https://www.minimax.io/), and [Ollama](https://ollama.com/).

---

## 🔒 Security

Because **WaNexus AI Agent** manages WhatsApp session credentials (`whatsmeow`), LLM provider keys, and autonomous container execution tools, please **do not** report security vulnerabilities through public GitHub issues.

Refer to our [Security Policy (SECURITY.md)](SECURITY.md) for instructions on privately reporting vulnerabilities and best practices for securing self-hosted deployments.

---

## 📄 License

Distributed under the **MIT License**. See [LICENSE](LICENSE) for more information.
