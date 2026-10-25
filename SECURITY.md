# Security Policy

## Supported Versions

Only the latest release and the `main` branch of **WaNexus AI Agent** are actively supported with security updates.

| Version / Branch | Supported          |
| ---------------- | ------------------ |
| `main` (latest)  | :white_check_mark: |
| `< latest`       | :x:                |

## Reporting a Vulnerability

We take the security of **WaNexus AI Agent** seriously. Because this project bridges WhatsApp session credentials (`whatsmeow`), LLM provider keys, and autonomous host/container execution tools, security vulnerabilities should **never** be reported via public GitHub issues.

### How to Report

Please report suspected security vulnerabilities through one of the following private channels:

1. **GitHub Private Vulnerability Reporting (Recommended):**
   Navigate to the [**Security Advisories**](https://github.com/alipbudiman/wa-ai-agent/security/advisories/new) tab of this repository and submit a private report.
2. **Direct Email:**
   Send a detailed report to **alifbudimanwahabbi@gmail.com** with the subject line `[SECURITY] WaNexus Vulnerability Report`.

### What to Include in Your Report

To help us triage and resolve the issue quickly, please include:
- A clear description of the vulnerability and the affected component (`wa-agent` Go server, `brain` Python service, Manager UI, or Docker configuration).
- Step-by-step instructions or a minimal proof-of-concept (PoC) to reproduce the issue.
- Potential impact (e.g., unauthorized WhatsApp message dispatch, credential exposure, container escape, prompt injection escalation).
- Any suggested mitigations or fixes, if available.

### Response Timeline

- **Acknowledgment:** Within **48 hours** of receiving the report.
- **Triage & Assessment:** Within **5 business days**.
- **Resolution & Disclosure:** Coordinated disclosure once a patch is verified and released.

## Security Best Practices for Self-Hosting

When deploying WaNexus in production or local environments, follow these essential hardening steps:

- **Protect WhatsApp Session Files:** Never commit `wa_session.db` or `.env` files to version control. Treat `wa_session.db` with the same sensitivity as an active authentication token.
- **Run Inside Containers:** Always run the agent stack inside Docker (`docker compose up -d`) so autonomous shell/file tools execute within an isolated container workspace (`/app/playground`) rather than directly on your host OS.
- **Restrict Network Exposure:** Do not expose the Go Manager UI (`8001`), Python Brain API (`8000`), MongoDB (`27017`), or Redis (`6379`) ports directly to the public internet without a reverse proxy, TLS termination, and authentication.
- **Rotate API Keys Regularly:** Periodically rotate LLM provider keys (OpenRouter, Anthropic, OpenAI, Nvidia, Tavily) and database credentials.
