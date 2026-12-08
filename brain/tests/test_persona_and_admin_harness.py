"""Unit tests for per-agent Persona Engine, KO DELVIN Skill JSON, and Access-Control Admin Harness."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

BRAIN_DIR = Path(__file__).resolve().parents[1]
if str(BRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(BRAIN_DIR))

from backend.application.ai.persona import (
    AgentPersona,
    AgentPersonaStore,
    PersonaSkillEngine,
    compose_system_message,
    validate_skill_json,
)
from backend.application.ai.tools.admin_harness import AdminHarnessTools
from backend.application.ai.tools.models import AdminData, AdminDataOutput


class _InMemoryCollection:
    def __init__(self):
        self.docs: dict[str, dict] = {}

    def find_one(self, query: dict, _proj=None):
        key = query.get("agent_type") or query.get("config_name")
        doc = self.docs.get(key)
        return dict(doc) if doc else None

    def update_one(self, query: dict, update: dict, upsert: bool = False):
        key = query.get("agent_type") or query.get("config_name")
        existing = self.docs.get(key, {})
        if "$set" in update:
            existing.update(update["$set"])
        if existing or upsert:
            self.docs[key] = existing
        return SimpleNamespace(modified_count=1, upserted_id=key)


class _FakeLLM:
    def __init__(self, responses: list[str]):
        self._responses = list(responses)
        self.calls = 0

    def invoke(self, _messages):
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        return SimpleNamespace(content=self._responses[idx])


class _FakeAI:
    def __init__(self, responses: list[str]):
        self.llm = _FakeLLM(responses)

    def LLM(self, **_kwargs):
        return self.llm


class _FakeDBAcess:
    def __init__(self, allowed_actors: set[str]):
        self.allowed_actors = allowed_actors
        self.admins: list[AdminData] = []
        self.waiting: set[str] = set()

    def is_admin(self, actor: str) -> bool:
        return actor in self.allowed_actors

    def get_admins_data(self) -> AdminDataOutput:
        return AdminDataOutput(
            parameter="admins",
            numbers=list(self.admins),
            waiting_for_admins=sorted(self.waiting),
        )

    def set_admins_data(self, numbers: list[AdminData]) -> bool:
        by_num = {a.number: a for a in self.admins}
        for a in numbers:
            by_num[a.number] = a
        self.admins = list(by_num.values())
        return True

    def remove_admins_data(self, numbers: list[AdminData]) -> bool:
        to_remove = {a.number for a in numbers}
        before = len(self.admins)
        self.admins = [a for a in self.admins if a.number not in to_remove]
        return len(self.admins) < before

    def get_waiting_for_admin_list(self) -> list[str]:
        return sorted(self.waiting)

    def disable_ai_reply(self, identifier: str) -> bool:
        self.waiting.add(identifier)
        return True

    def enable_ai_reply(self, identifier: str) -> bool:
        if identifier in self.waiting:
            self.waiting.remove(identifier)
            return True
        return False


def test_compose_system_message_and_skill_json():
    base = "BASE SYSTEM PROMPT"
    assert compose_system_message(base, None) == base
    assert compose_system_message(base, AgentPersona(agent_type="reply", enabled=False, persona="CS")) == base

    active = AgentPersona(
        agent_type="reply",
        enabled=True,
        persona="CS ramah",
        roleplay="Asisten toko",
        instruction="1. Jawab singkat",
    )
    composed = compose_system_message(base, active)
    assert "BASE SYSTEM PROMPT" in composed
    assert "# Persona\nCS ramah" in composed
    assert "# Peran & Roleplay\nAsisten toko" in composed
    assert "# Instruksi\n1. Jawab singkat" in composed

    # KO DELVIN v1 Skill JSON validation
    v1 = validate_skill_json({"version": 1, "persona": "A", "roleplay": "B", "value": "C"})
    assert v1["instruction"] == "C" and v1["value"] == "C"

    try:
        validate_skill_json({"version": 2, "persona": "A"})
        raise AssertionError("Expected ValueError on unsupported version")
    except ValueError:
        pass

    try:
        validate_skill_json({"version": 1, "unknown_key": "boom"})
        raise AssertionError("Expected ValueError on unknown key")
    except ValueError:
        pass


def test_persona_store_crud_and_transfer():
    col = _InMemoryCollection()
    store = AgentPersonaStore(collection=col)

    applied = store.apply_preset("reply", "customer_service", updated_by="tester")
    assert applied.enabled is True
    assert "Customer Service" in applied.persona

    transferred = store.transfer_persona("reply", "main", updated_by="tester")
    assert transferred.agent_type == "main"
    assert transferred.persona == applied.persona

    exported = store.export_skill_json("main")
    assert exported["version"] == 1
    assert exported["value"] == applied.instruction

    imported = store.import_skill_json(
        "research",
        {"version": 1, "persona": "Analis", "roleplay": "Peneliti", "value": "1. Pakai sumber"},
        updated_by="tester",
    )
    assert imported.agent_type == "research"
    assert imported.instruction == "1. Pakai sumber"

    reset = store.reset_persona("research")
    assert reset.enabled is False and reset.persona == ""


def test_persona_assist_with_repair_and_sandbox():
    col = _InMemoryCollection()
    store = AgentPersonaStore(collection=col)

    # First call returns non-JSON, second call repairs into valid JSON
    ai = _FakeAI(
        [
            "Maaf ini bukan json",
            json.dumps(
                {
                    "reply": "Berikut rancangan persona klinik.",
                    "questions": [{"id": "q1", "text": "Jam operasional?", "options": ["08-17", "24 Jam"]}],
                    "skill": {
                        "persona": "CS klinik ramah",
                        "roleplay": "Resepsionis klinik gigi",
                        "instruction": "1. Jawab jadwal sesuai RAG.",
                    },
                }
            ),
        ]
    )
    engine = PersonaSkillEngine(store=store, ai_factory=ai)
    res = engine.assist_persona(agent_type="reply", messages=[{"role": "user", "content": "Buat CS klinik gigi"}])
    assert ai.llm.calls == 2
    assert res["skill"]["persona"] == "CS klinik ramah"
    assert len(res["questions"]) == 1

    # Sandbox chat with fake LLM
    ai2 = _FakeAI(["Halo Kak! Selamat datang di klinik gigi kami."])
    engine2 = PersonaSkillEngine(store=store, ai_factory=ai2)
    sb = engine2.sandbox_chat(
        agent_type="reply",
        message="Halo",
        draft_persona={"enabled": True, "persona": "CS klinik ramah", "roleplay": "", "instruction": ""},
        use_rag=False,
    )
    assert "klinik gigi" in sb["reply"]


def test_admin_harness_fail_closed_and_crud():
    col = _InMemoryCollection()
    store = AgentPersonaStore(collection=col)
    ai = _FakeAI(
        [
            json.dumps(
                {
                    "reply": "Persona siap dipakai!",
                    "questions": [],
                    "skill": {
                        "persona": "Asisten proaktif",
                        "roleplay": "Admin operasional",
                        "instruction": "1. Ringkas dan akurat.",
                    },
                }
            )
        ]
    )
    engine = PersonaSkillEngine(store=store, ai_factory=ai)
    db = _FakeDBAcess(allowed_actors={"6281111111111"})

    with tempfile.TemporaryDirectory() as tmpdir:
        harness = AdminHarnessTools(
            db_access=db,
            persona_store=store,
            persona_engine=engine,
            wa_api_base_url="http://127.0.0.1:1",  # forces fallback check in mock
            repo_root=Path(tmpdir),
        )

        # 1. Fail-closed check for unauthorized actor
        unauth_tools = {t.name: t for t in harness.make_all_tools(actor="6289999999999")}
        for name, call_args in [
            ("manage_reply_admins", {"action": "list"}),
            ("manage_vector_database", {"action": "list_agents"}),
            ("manage_bot_config", {"action": "get"}),
            ("manage_agent_persona", {"action": "list"}),
            ("recommend_and_build_persona", {"agent": "reply", "brief": "CS toko"}),
        ]:
            out = json.loads(unauth_tools[name].invoke(call_args))
            assert out["ok"] is False and out["authorized"] is False, f"{name} must deny unauthorized actor"

        # 2. Authorized actor: // REPLY ADMIN CRUD
        auth_tools = {t.name: t for t in harness.make_all_tools(actor="6281111111111")}
        add_res = json.loads(auth_tools["manage_reply_admins"].invoke({"action": "add", "number": "081234567890", "name": "Admin Budi"}))
        assert add_res["ok"] is True and add_res["added"]["number"] == "6281234567890"

        upd_res = json.loads(auth_tools["manage_reply_admins"].invoke({"action": "update", "number": "6281234567890", "name": "Budi Senior"}))
        assert upd_res["ok"] is True and upd_res["after"]["name"] == "Budi Senior"

        dis_res = json.loads(auth_tools["manage_reply_admins"].invoke({"action": "disable_ai_reply", "number": "628555"}))
        assert dis_res["ok"] is True
        en_res = json.loads(auth_tools["manage_reply_admins"].invoke({"action": "enable_ai_reply", "number": "628555"}))
        assert en_res["ok"] is True

        del_res = json.loads(auth_tools["manage_reply_admins"].invoke({"action": "delete", "number": "6281234567890"}))
        assert del_res["ok"] is True

        # 3. Authorized actor: Bot Config #12 validation & update (with mocked storage)
        cfg_state = {"process_notification_mode": "message", "sticker_feature_enabled": False}
        harness._get_bot_config_doc = lambda: dict(cfg_state)
        def _fake_put(merged):
            cfg_state.update(merged)
            return dict(cfg_state)
        harness._put_bot_config_doc = _fake_put

        bad_cfg = json.loads(auth_tools["manage_bot_config"].invoke({"action": "update", "updates": {"process_notification_mode": "invalid"}}))
        assert bad_cfg["ok"] is False

        ok_cfg = json.loads(auth_tools["manage_bot_config"].invoke({"action": "update", "updates": {"process_notification_mode": "reaction", "sticker_feature_enabled": True}}))
        assert ok_cfg["ok"] is True
        assert ok_cfg["changes"]["process_notification_mode"]["after"] == "reaction"
        assert ok_cfg["changes"]["sticker_feature_enabled"]["after"] is True

        # 4. Authorized actor: Vector DB CRUD (with real Pydantic return models) + path traversal rejection
        from backend.application.ingestion.loader import DocumentDeleteResult, DocumentInfo, DocumentListResponse

        saved_sources: dict[str, int] = {}

        class _FakeLoader:
            def get_embed_readiness(self, *, force: bool = True):
                return {"ready": True, "active_provider": "ollama"}

            def get_list_saved_docs(self):
                items = [
                    DocumentInfo(
                        source=s,
                        display_name=Path(s).name,
                        file_type="md",
                        category="pricing",
                        total_chunks=c,
                        total_chars=120,
                    )
                    for s, c in saved_sources.items()
                ]
                return DocumentListResponse(total_documents=len(items), documents=items)

            def count_document_by_source(self, source: str):
                return saved_sources.get(source, 0)

            def delete_document_by_source(self, source: str):
                removed = saved_sources.pop(source, 0)
                return DocumentDeleteResult(
                    source=source,
                    deleted=removed > 0,
                    deleted_vectors=removed,
                    deleted_hard_document=removed > 0,
                )

            def ingest_to_mongodb(self, file_paths=None, urls=None, category="general"):
                for fp in (file_paths or []):
                    saved_sources[fp] = 3
                for u in (urls or []):
                    saved_sources[u] = 2

        harness._loader_factory = lambda _col: _FakeLoader()

        agents_res = json.loads(auth_tools["manage_vector_database"].invoke({"action": "list_agents"}))
        assert agents_res["ok"] is True and isinstance(agents_res["supported_document_types"], dict)

        emb_res = json.loads(auth_tools["manage_vector_database"].invoke({"action": "embed_status"}))
        assert emb_res["ok"] is True and emb_res["embed_readiness"]["ready"] is True

        trav = json.loads(auth_tools["manage_vector_database"].invoke({"action": "ingest_files", "agent": "reply", "file_paths": ["../../etc/passwd"]}))
        assert trav["ok"] is False and "ditolak" in trav["error"].lower()

        ing = json.loads(auth_tools["manage_vector_database"].invoke({
            "action": "ingest_text",
            "agent": "reply",
            "title": "Harga Paket",
            "content": "Paket Basic Rp 99.000/bulan.",
            "category": "pricing",
        }))
        assert ing["ok"] is True and ing["chunk_count"] == 3
        saved_file = ing["saved_file"]
        assert Path(saved_file).exists()

        lst = json.loads(auth_tools["manage_vector_database"].invoke({"action": "list_documents", "agent": "reply"}))
        assert lst["ok"] is True and lst["count"] == 1

        fnd = json.loads(auth_tools["manage_vector_database"].invoke({"action": "find_document", "agent": "reply", "source": saved_file}))
        assert fnd["ok"] is True and fnd["exists"] is True and fnd["chunk_count"] == 3

        dlt = json.loads(auth_tools["manage_vector_database"].invoke({"action": "delete_document", "agent": "reply", "source": saved_file}))
        assert dlt["ok"] is True and dlt["deleted_chunks"] == 3

        # 5. Authorized actor: Persona recommend & auto-apply
        rec = json.loads(auth_tools["recommend_and_build_persona"].invoke({"agent": "main", "brief": "Buat asisten operasional", "auto_apply": True}))
        assert rec["ok"] is True and rec["auto_applied"] is True
        assert store.get_persona("main").persona == "Asisten proaktif"


def test_dynamic_reply_persona_and_broadcast_modes():
    from backend.application.ai.reply import ReplyAgentUsecase
    from backend.application.ai.tools.models import SendMessageResponse
    from backend.application.ai.tools.whatsapp_integration import WhatsAppIntegration

    # 1. Verify _active_sys_msg replaces legacy Sofia identity when custom persona is active
    col = _InMemoryCollection()
    store = AgentPersonaStore(collection=col)
    reply_obj = ReplyAgentUsecase.__new__(ReplyAgentUsecase)
    reply_obj.persona_store = store
    reply_obj.sys_msg = "LEGACY SOFIA UNIVERSITAS METAMEDIA"

    assert reply_obj._has_active_custom_persona() is False
    assert "UNIVERSITAS METAMEDIA" in reply_obj._active_sys_msg()

    store.upsert_persona(
        "reply",
        enabled=True,
        persona="Kamu adalah Alip (pemilik nomor ini), ngobrol santai seperti manusia biasa.",
        roleplay="Membalas chat teman/kolega sebagai Alip secara natural.",
        instruction="1. Jangan pernah bilang kamu AI atau admin.",
    )
    assert reply_obj._has_active_custom_persona() is True
    active_prompt = reply_obj._active_sys_msg()
    assert "UNIVERSITAS METAMEDIA" not in active_prompt
    assert "Alip" in active_prompt

    # 2. Verify rigid scope filter is bypassed when custom persona is active
    raw_draft = "Ini contoh script python print('hello')"
    assert reply_obj._ReplyAgentUsecase__scope_filter_response("tolong buatkan kode python", raw_draft) == raw_draft

    # 3. Verify broadcast_to_admins supports silent important_info (pause_ai_reply=False) & handoff (pause_ai_reply=True)
    wa = WhatsAppIntegration.__new__(WhatsAppIntegration)
    fake_db = _FakeDBAcess(allowed_actors=set())
    fake_db.set_admins_data([AdminData(name="Owner", number="628111")])
    wa.access_db = fake_db
    sent_messages: list[tuple[str, str]] = []

    def _fake_send(number: str, message: str, sender=None, hitl=True, reply_to_message_id=None):
        sent_messages.append((number, message))
        return SendMessageResponse(success=True, message="sent", status="sent", on_hold=False)

    wa.request_send_message = _fake_send

    silent_res = wa.requests_broadcast_to_admins(
        "628999",
        "Teman tanya jadwal ketemu jam 7 malam",
        pause_ai_reply=False,
        notify_type="important_info",
    )
    assert silent_res.success is True
    assert silent_res.data["paused_ai_reply"] is False
    assert silent_res.data["notify_type"] == "important_info"
    assert "628999" not in fake_db.waiting
    assert "Important Update" in sent_messages[-1][1]
    assert "ACTIVE — silent notification" in sent_messages[-1][1]

    handoff_res = wa.requests_broadcast_to_admins(
        "628999",
        "Butuh persetujuan transfer langsung",
        pause_ai_reply=True,
        notify_type="handoff",
    )
    assert handoff_res.success is True
    assert handoff_res.data["paused_ai_reply"] is True
    assert "628999" in fake_db.waiting
    assert "PAUSED" in sent_messages[-1][1]


def test_multimodal_vision_first_and_document_reader():
    from unittest.mock import patch
    from backend.application.media.stt_ocr import MediaProcessingService
    from config.config import BASE_DIR

    pg_dir = Path(BASE_DIR) / "playground" / "_test_vision_tmp"
    pg_dir.mkdir(parents=True, exist_ok=True)
    img_file = pg_dir / "geese.jpg"
    txt_file = pg_dir / "notes.md"
    try:
        img_file.write_bytes(b"\xff\xd8\xff\xe0FAKEJPEG")
        txt_file.write_text("# Laporan\nTotal omzet: Rp 25.000.000", encoding="utf-8")

        class _FakeConfig:
            def __init__(self, mode="local"):
                self._mode = mode

            def get_bot_behavior_config(self):
                return SimpleNamespace(stt_mode="local", ocr_vision_mode=self._mode)

            def get_provider_config(self):
                return SimpleNamespace(providers="ollama")

            def get_ollama_config(self):
                return SimpleNamespace(base_url="http://fake-ollama:11434", model="deepseek-v4.1-flash")

            def get_agent_model_config(self):
                return SimpleNamespace(agent_model=SimpleNamespace(agent_provider="default", agent_model="default"))

        svc = MediaProcessingService(config=_FakeConfig(mode="local"), ai=_FakeAI([]))

        # 1. Even with ocr_vision_mode="local", Ollama Vision LLM (deepseek-v4.1-flash) runs FIRST!
        fake_resp = SimpleNamespace(
            ok=True,
            status_code=200,
            json=lambda: {"message": {"content": "<think>checking</think>Terlihat tiga ekor angsa putih di tepi kolam."}},
        )
        with patch("backend.application.media.stt_ocr.requests.post", return_value=fake_resp) as mock_post:
            res = svc.ocr_image(str(img_file), prompt="Bisa liat gambar ini?")
            assert res["success"] is True
            assert res["engine"] == "vision:ollama(deepseek-v4.1-flash)"
            assert "angsa" in res["text"]
            assert "<think>" not in res["text"]
            assert mock_post.called

        # 2. Automatic fallback to Tesseract when Vision LLM fails
        svc._ocr_local = lambda _p: ("TEKS OCR FALLBACK", "local:tesseract")
        with patch("backend.application.media.stt_ocr.requests.post", side_effect=RuntimeError("vision offline")):
            svc._vision_via_langchain = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("lc offline"))
            res_fb = svc.ocr_image(str(img_file))
            assert res_fb["success"] is True
            assert res_fb["engine"] == "local:tesseract"
            assert res_fb["text"] == "TEKS OCR FALLBACK"

        # 3. Unified document reader (Markdown/Text)
        doc_res = svc.analyze_media(str(txt_file), kind="document")
        assert doc_res["success"] is True
        assert "25.000.000" in doc_res["text"]
    finally:
        img_file.unlink(missing_ok=True)
        txt_file.unlink(missing_ok=True)
        try:
            pg_dir.rmdir()
        except OSError:
            pass


def test_llm_hitl_risk_detection_and_multi_option_flow():
    from backend.application.ai.helper.hitl_llm import LLMHITLManager, detect_risky_command

    # 1. Regression from screenshot: 'dd' inside hex filename ADD6B... MUST NOT false-positive!
    safe_cmd = "python3 /app/playground/decode_qr.py /app/playground/incoming/e268c44a925b4f96/image_AC9ACCF8E8624793ADD6B694721EA498.jpg"
    risky, _ = detect_risky_command(safe_cmd)
    assert risky is False, "Harmless QR decode command with hex ADD6B must NOT trigger HITL"

    assert detect_risky_command("python3 format_report.py --normal")[0] is False

    # 2. Genuine destructive / chained commands MUST be flagged
    for bad_cmd in [
        "rm -rf /app/playground/tmp",
        "dd if=/dev/zero of=out.bin bs=1M count=1",
        "ls /app/playground && rm old.txt",
        "docker compose down -v",
        "echo hacked > /tmp/x",
    ]:
        flag, reason = detect_risky_command(bad_cmd)
        assert flag is True and reason, f"Expected risky flag for: {bad_cmd}"

    # 3. Contextual LLM confirmation prompt + 4-way decision classification
    fake_ai = _FakeAI([
        "Sebelum saya hapus folder sementara `/app/playground/tmp`, konfirmasi dulu ya:\n• 1 / ok → Jalankan\n• 2 / batal → Batalkan\n• 3 / ubah → Revisi\n• 4 / detail → Penjelasan",
        json.dumps({"decision": "modify", "modification_note": "hapus file .log saja jangan seluruh folder"}),
        "Penjelasan detail: perintah ini akan menghapus folder secara permanen dan tidak bisa di-undo.",
        "Siap, penghapusan sudah dibatalkan ya.",
    ])
    mgr = LLMHITLManager(llm_factory=lambda **_kw: fake_ai.LLM())
    flagged = [({"name": "delete_file_dir", "args": {"file_path": "/app/playground/tmp"}}, "menghapus file/folder secara permanen")]

    msg = mgr.build_confirmation_message(flagged_calls=flagged, user_request="Bersihkan folder tmp dong")
    assert "konfirmasi" in msg.lower() and "1" in msg and "4" in msg

    # Fast-path shortcuts
    assert mgr.classify_decision(user_reply="1", flagged_calls=flagged)[0] == "approve"
    assert mgr.classify_decision(user_reply="ok gas", flagged_calls=flagged)[0] == "approve"
    assert mgr.classify_decision(user_reply="2", flagged_calls=flagged)[0] == "cancel"
    assert mgr.classify_decision(user_reply="gausah deh", flagged_calls=flagged)[0] == "cancel"
    assert mgr.classify_decision(user_reply="4", flagged_calls=flagged)[0] == "explain"
    assert mgr.classify_decision(user_reply="kenapa?", flagged_calls=flagged)[0] == "explain"
    assert mgr.classify_decision(user_reply="3 hapus log aja", flagged_calls=flagged)[0] == "modify"

    # Natural-language LLM classification -> modify
    dec, note = mgr.classify_decision(
        user_reply="tunggu, jangan hapus seluruh foldernya, bersihkan file log yang lama saja ya",
        flagged_calls=flagged,
        last_prompt=msg,
    )
    assert dec == "modify" and "log" in note

    # Detail explanation & cancel message
    exp = mgr.build_detail_explanation(flagged_calls=flagged, user_question="bisa di undo ga?", user_request="Bersihkan tmp")
    assert "permanen" in exp.lower()
    cnl = mgr.build_cancel_message(flagged_calls=flagged, user_reply="batal aja")
    assert "batal" in cnl.lower()


if __name__ == "__main__":
    test_compose_system_message_and_skill_json()
    test_persona_store_crud_and_transfer()
    test_persona_assist_with_repair_and_sandbox()
    test_admin_harness_fail_closed_and_crud()
    test_dynamic_reply_persona_and_broadcast_modes()
    test_multimodal_vision_first_and_document_reader()
    test_llm_hitl_risk_detection_and_multi_option_flow()
    print("ALL PERSONA & ADMIN HARNESS TESTS PASSED!")
