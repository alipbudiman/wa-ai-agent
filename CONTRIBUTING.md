# Contributing to WaNexus AI Agent

Thank you for your interest in contributing to **WaNexus AI Agent**! Whether you are fixing a bug, adding a new agent skill/tool, improving documentation, or proposing a new feature, your contributions are welcome.

---

## 📋 Table of Contents

- [Code of Conduct](#-code-of-conduct)
- [Ways to Contribute](#-ways-to-contribute)
- [Development Setup](#-development-setup)
- [Project Architecture Overview](#-project-architecture-overview)
- [Workflow & Pull Request Process](#-workflow--pull-request-process)
- [Commit Message Conventions](#-commit-message-conventions)
- [Coding Standards](#-coding-standards)

---

## 🤝 Code of Conduct

Be respectful, constructive, and collaborative. Harassment, exclusionary behavior, or spam will not be tolerated. Keep technical discussions focused on code quality, security, and user experience.

---

## 💡 Ways to Contribute

- **Report Bugs:** Open an issue describing the bug, reproduction steps, environment details, and relevant logs from `wa-agent` or `brain`.
- **Suggest Enhancements:** Propose new LangGraph workflows, WhatsApp commands, or Manager UI improvements via GitHub Issues.
- **Add Agent Tools & Skills:** Extend the Python Brain (`brain/`) or modular skills (`skills/`).
- **Improve Documentation:** Clarify setup steps, architecture diagrams, or API references.

> [!IMPORTANT]
> If you discover a security vulnerability, **do not** open a public issue. Please refer to our [Security Policy](SECURITY.md).

---

## 🛠️ Development Setup

### Prerequisites

- **Go** `1.26+` (for the WhatsApp runtime & HTTP server)
- **Python** `3.11+` (for the FastAPI + LangGraph Brain service)
- **Docker & Docker Compose** (for MongoDB Atlas Local, Redis, Ollama, and containerized verification)

### 1. Fork & Clone the Repository

```bash
git clone https://github.com/<your-username>/wa-ai-agent.git
cd wa-ai-agent
cp .env.example .env
```

### 2. Run Supporting Services

```bash
docker compose up -d mongo redis ollama
```

### 3. Run or Build Locally

- **Go Service (`wa-agent`):**
  ```bash
  go mod download
  go build -o wa-ai-agent .
  ```
- **Python Brain (`brain`):**
  ```bash
  python -m venv .venv
  source .venv/bin/activate  # On Windows: .venv\Scripts\activate
  pip install -r requirements.txt
  ```

---

## 🏗️ Project Architecture Overview

- `main.go`, `internal/`, `pkg/` — Go service managing WhatsApp sessions (`whatsmeow`), REST APIs (`gin`), cron schedules, and Manager UI (`static/`).
- `brain/` — Python FastAPI & LangGraph service responsible for LLM reasoning, memory management, vector search, and tool execution.
- `skills/` & `plugins/` — Modular capabilities and prompt/tool extensions.

---

## 🔄 Workflow & Pull Request Process

1. **Create a Feature Branch** from `main`:
   ```bash
   git checkout -b feat/your-feature-name
   ```
   *(Use prefixes like `feat/`, `fix/`, `docs/`, `refactor/`, `chore/`)*
2. **Make Your Changes:** Keep pull requests focused on a single concern.
3. **Verify Your Changes:**
   - Ensure Go code compiles cleanly (`go build ./...` and `go vet ./...`).
   - Ensure Python code has valid syntax and imports (`python -m py_compile ...`).
   - Never commit `.env`, `wa_session.db`, or private API keys.
4. **Open a Pull Request:**
   - Provide a clear summary of **what** changed and **why**.
   - Link any related issues (e.g., `Closes #12`).

---

## 📝 Commit Message Conventions

We follow [Conventional Commits](https://www.conventionalcommits.org/):

- `feat: add vector search filter to brain memory`
- `fix: handle WhatsApp reconnection timeout gracefully`
- `docs: update Docker quick start guide`
- `refactor: simplify command router in Go agent usecase`
- `chore: update dependencies`

---

## 🧹 Coding Standards

- **Go:** Follow standard `gofmt` formatting, idiomatic error handling, and clean architecture boundaries (`presentation` → `usecase` → `infrastructure`).
- **Python:** Follow PEP 8, use type hints (`typing` / `pydantic`) for all API schemas and LangGraph state definitions, and prefer async I/O where applicable.
- **Security:** Redact sensitive tokens in logs and never hardcode secrets.
