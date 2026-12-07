# WaNexus AI Agent

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Security Policy](https://img.shields.io/badge/Security-Policy-blue.svg)](SECURITY.md)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-brightgreen.svg)](CONTRIBUTING.md)
[![Go Version](https://img.shields.io/badge/Go-1.26+-00ADD8?logo=go)](go.mod)
[![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)](requirements.txt)

> **An intelligent, containerized WhatsApp AI agent bridging a Go-based WhatsApp runtime with a powerful Python-based reasoning engine.**

WaNexus is a state-of-the-art AI-powered WhatsApp bot system. It leverages a modern microservice architecture, separating the high-concurrency WhatsApp connection handling (written in Go) from the heavy, stateful LLM orchestration (written in Python using FastAPI and LangGraph/LangChain).

## 🚀 Key Features

* **Advanced AI Reasoning:** Integrated Large Language Models (LLMs) capabilities using LangChain and LangGraph for routing, tool usage, and memory-aware conversation flows.
* **Autonomous Agent Capabilities:** The agent is equipped with a versatile toolset allowing it to:
  * **Execute Actions Natively:** Run terminal commands, deploy background workers, and perform complex iterative scripting directly on the host system.
  * **Manage Files:** Read, manipulate, and compress files into archives seamlessly.
  * **Search the Web:** Perform real-time internet searches for factual lookups.
  * **Interact with Databases:** Safely execute localized queries and perform high-performance **Vector Search** using MongoDB Atlas integration.
  * **WhatsApp Automation:** Send rich texts, files, broadcast messages, and manage contacts autonomously via WhatsApp.
* **Dual-Core Architecture:** A robust Go-based WhatsApp client (using WhatsMeow) securely handles message streams and interfaces with a Python (FastAPI) Brain backend for cognitive tasks.
* **Automated Task Pipelines:** Consistent and repeatable workflows capable of handling complex multi-step chains (e.g., lookup → enrich → summarize → send).
* **Cron-Ready Scheduler:** Built-in support for reminders, periodic checks, and automated notifications.
* **Container-Native Multi-Stage Architecture:** Built with optimized multi-stage Docker images (`golang:1.26-bookworm` → `debian:bookworm-slim` for `wa-agent`, and `python:3.13-slim` builder → runtime for `brain`) with BuildKit cache mounts and built-in healthchecks for faster rebuilds and smaller image footprints.
* **Observability & Tracing:** Out-of-the-box support for deep debugging, tracing, and performance optimization.
* **Extensive API Support:** Multiple API handlers for WhatsApp operations including message sending, contact lookups, dynamic help menus, and targeted broadcasts.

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
- **Manager UI:** [http://localhost:8001](http://localhost:8001/access)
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
- **Supported AI Providers:** [Anthropic](https://www.anthropic.com/), [OpenAI](https://openai.com/), [Google Gemini (`google-genai`)](https://ai.google.dev/), [OpenRouter](https://openrouter.ai/), [NVIDIA NIM](https://build.nvidia.com/), and [Groq](https://groq.com/).

---

## 🔒 Security

Because **WaNexus AI Agent** manages WhatsApp session credentials (`whatsmeow`), LLM provider keys, and autonomous container execution tools, please **do not** report security vulnerabilities through public GitHub issues.

Refer to our [Security Policy (SECURITY.md)](SECURITY.md) for instructions on privately reporting vulnerabilities and best practices for securing self-hosted deployments.

---

## 📄 License

Distributed under the **MIT License**. See [LICENSE](LICENSE) for more information.
