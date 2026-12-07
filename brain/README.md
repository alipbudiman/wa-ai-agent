# WaNexus: Brain Intelligence API

> **The cognitive engine and reasoning backend for the WaNexus AI Agent.**

This FastAPI-based Python backend acts as the core "brain" of the system. While the Go-based WhatsApp bot functions as the gateway and message dispatcher, this service handles all the heavy lifting: interpreting intents, orchestrating multi-step reasoning, executing specialized tools, and structuring intelligent responses.

## 🏗️ Clean Architecture Structure

The codebase is organized adhering to the principles of Clean Architecture, ensuring separation of concerns, high testability, and a robust microservice design.

- **`backend/domain/`**
  - Contains pure domain entities, models, and interfaces. This layer is independent of any external frameworks or libraries.
- **`backend/application/`**
  - Houses the core business logic and Use Cases (e.g., `CheckHealthUseCase`, agent routing handlers). It dictates the application's unique workflows.
- **`backend/interface/api/`**
  - The HTTP adapter layer. Contains FastAPI routers, controllers, and Pydantic response schemas to interpret and serialize external network requests.
- **`backend/bootstrap/`**
  - Responsible for Dependency Injection (DI) construction and core FastAPI app initialization, effectively bridging the application layers.
- **`app.py`**
  - The primary entry point for kicking off the FastAPI server.

## 🔌 API Reference & Usage

Once deployed, the Brain API exposes a comprehensive auto-generated Swagger UI.

- **Interactive API Documentation:** [http://localhost:8000/docs](http://localhost:8000/docs)

### Example Endpoint Usage

**Health Check endpoint:**
`GET /api/v1/checkhealth`

**Expected Response Payload:**
```json
{
  "status": "ok",
  "service": "brain-agent-api",
  "timestamp": "2026-04-01T12:34:56.789012+00:00"
}
```

## 🧠 Embedding Model Setup (Ollama Default, OpenAI & NVIDIA Fallback)

Brain API menggunakan arsitektur **multi-provider embedding** dengan vector space terisolasi per provider/model, RRF dual-space retrieval, dan fallback otomatis untuk RAG dokumen maupun memori percakapan Reply Agent (`reply_conversation_memory`).

### Urutan Prioritas Default
1. **Ollama (Default — Lokal & Ringan):** `embeddinggemma-2:latest` (768-d, env `OLLAMA_EMBED_MODEL`)
2. **OpenAI (Fallback Cloud):** `text-embedding-3-small` (1536-d, env `OPENAI_EMBED_MODEL`)
3. **NVIDIA NIM (Fallback Cloud):** `nvidia/nemotron-3.5-embed-1b` (768-d, env `NVIDIA_EMBED_MODEL`)

### Download Model Embedding Ollama (Wajib / Direkomendasikan)

Karena model embedding Ollama berukuran kecil dan menjadi provider default, **pastikan model embedding Ollama diunduh terlebih dahulu**. Brain API juga akan mencoba mengunduhnya otomatis di latar belakang saat startup (`OLLAMA_AUTO_PULL_EMBED=true`), namun Anda tetap disarankan menjalankan pull manual saat setup awal:

**Jika Ollama berjalan lokal:**
```bash
ollama pull embeddinggemma-2:latest
```

**Jika Ollama berjalan di Docker Compose:**
```bash
docker compose exec ollama ollama pull embeddinggemma-2:latest
```

**Alternatif model embedding ringan lainnya (opsional):**
```bash
ollama pull nomic-embed-text
# atau
ollama pull all-minilm
```

### Konfirmasi Otomatis Admin di WhatsApp
Jika **tidak ada provider embedding yang tersedia** (misalnya OpenAI/NVIDIA API key belum diisi dan model embedding Ollama belum terunduh), bot akan mengirim konfirmasi ke chat WhatsApp untuk menanyakan apakah model embedding Ollama boleh diunduh.
- User/Admin cukup membalas **`ya`** / **`setuju`** (atau **`tidak`** / **`batal`**).
- Jika **Admin** menyetujui, Brain API otomatis mengunduh model embedding Ollama dan menyetelnya sebagai provider embedding aktif.

### Perintah Konfigurasi Embed Model via WhatsApp
- `/ollama-config embed-model [nama_model]` — ubah model embedding Ollama (default: `embeddinggemma-2:latest`)
- `/openai-config embed-model [nama_model]` — ubah model embedding OpenAI (default: `text-embedding-3-small`)
- `/nvidia-config embed-model [nama_model]` — ubah model embedding NVIDIA (default: `nvidia/nemotron-3.5-embed-1b`)
- `/agent-model-config embed [ollama|openai|nvidia|default] [nama_model|default]` — pilih provider & model embedding utama

### Cek Status Embedding via API
```bash
GET /api/v1/vector-store/embed-status
```

## 💻 Local Development Setup

If you wish to run the Brain API independently of the Docker ecosystem (e.g., for local debugging or feature development), follow these instructions:

1. Create and activate a virtual environment (recommended).
2. Install the necessary Python dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Start the FastAPI development server using Uvicorn:
   ```bash
   uvicorn app:app --reload --host 0.0.0.0 --port 8000
   ```

*Note: The Brain API requires connections to MongoDB and Redis instances as defined in your `.env` to operate fully.*
