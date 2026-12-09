"""Comprehensive unit tests for Reply Agent v2 upgrade (Task 4)."""

from __future__ import annotations

import json
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

BRAIN_DIR = Path(__file__).resolve().parents[1]
if str(BRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(BRAIN_DIR))

from langchain_core.messages import AIMessage, HumanMessage

from config.ai_models import (
    _live_context_cache,
    estimate_messages_tokens,
    resolve_model_context_window,
)
from backend.application.ai.memory.reply_memory_v2 import (
    GuestControlStore,
    LongTermMemoryStore,
    MemoryCuratorSubagent,
    ShortTermMemoStore,
)
from backend.application.media.chat_storage import (
    IsolatedChatStorage,
    parse_incoming_media_markers,
    strip_incoming_media_markers,
)
from backend.application.ai.tools.models import AdminData, AdminDataOutput, SendMessageResponse
from backend.application.ai.tools.reply_timer import ReplyTimerService
from backend.application.ai.tools.whatsapp_integration import WhatsAppIntegration


class _MemCol:
    def __init__(self):
        self.rows: list[dict] = []

    def _matches(self, doc: dict, query: dict) -> bool:
        for k, v in (query or {}).items():
            if isinstance(v, dict):
                if "$lte" in v:
                    val = doc.get(k)
                    if val is None or not (val <= v["$lte"]):
                        return False
                continue
            if doc.get(k) != v:
                return False
        return True

    def find_one(self, query: dict, proj=None):
        for r in reversed(self.rows):
            if self._matches(r, query):
                out = dict(r)
                if proj and proj.get("_id") == 0:
                    out.pop("_id", None)
                return out
        return None

    def find(self, query: dict, proj=None):
        out = []
        for r in self.rows:
            if self._matches(r, query):
                d = dict(r)
                if proj and proj.get("_id") == 0:
                    d.pop("_id", None)
                out.append(d)
        return out

    def count_documents(self, query: dict) -> int:
        return len(self.find(query))

    def insert_one(self, doc: dict):
        self.rows.append(dict(doc))
        return SimpleNamespace(inserted_id=len(self.rows))

    def update_one(self, query: dict, update: dict, upsert: bool = False):
        for r in self.rows:
            if self._matches(r, query):
                if "$set" in update:
                    r.update(update["$set"])
                return SimpleNamespace(modified_count=1, matched_count=1)
        if upsert:
            new_doc = dict(query)
            if "$set" in update:
                new_doc.update(update["$set"])
            self.rows.append(new_doc)
            return SimpleNamespace(modified_count=0, matched_count=0, upserted_id=len(self.rows))
        return SimpleNamespace(modified_count=0, matched_count=0)

    def delete_one(self, query: dict):
        for idx, r in enumerate(self.rows):
            if self._matches(r, query):
                self.rows.pop(idx)
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)


class _FakeLLM:
    def __init__(self, responses: list[str]):
        self.responses = list(responses)
        self.idx = 0

    def invoke(self, _messages):
        out = self.responses[min(self.idx, len(self.responses) - 1)]
        self.idx += 1
        return SimpleNamespace(content=out)


def test_dynamic_context_window_resolver():
    _live_context_cache.clear()

    # Google Gemini 2.5 Flash -> 1M with 25% compaction headroom
    gem = resolve_model_context_window("google", "gemini-2.5-flash", allow_live_probe=False)
    assert gem.context_window == 1_048_576
    assert gem.reserve_ratio == 0.25
    assert gem.reserved_tokens == 262_144
    assert gem.compact_trigger_tokens == 786_432

    # Claude Sonnet 4 -> 200K with 30% reserve ratio
    claude = resolve_model_context_window("anthropic", "claude-sonnet-4-5-20250929", reserve_ratio=0.30, allow_live_probe=False)
    assert claude.context_window == 200_000
    assert claude.reserve_ratio == 0.30
    assert claude.compact_trigger_tokens == 140_000

    # Reserve ratio clamping outside [0.20, 0.30]
    clamped_low = resolve_model_context_window("openai", "gpt-5", reserve_ratio=0.05, allow_live_probe=False)
    assert clamped_low.context_window == 400_000
    assert clamped_low.reserve_ratio == 0.20

    # MiniMax M2.7 & small Llama-3-8b
    mm = resolve_model_context_window("minimax", "MiniMax-M2.7", allow_live_probe=False)
    assert mm.context_window == 204_800
    small = resolve_model_context_window("nvidia", "meta/llama-3-8b-instruct", allow_live_probe=False)
    assert small.context_window == 8_192
    assert small.compact_trigger_tokens == 6_144

    # Live Ollama /api/show probe respecting num_ctx override
    _live_context_cache.clear()
    fake_resp = SimpleNamespace(
        ok=True,
        content=b"ok",
        json=lambda: {
            "parameters": "num_ctx 65536\ntemperature 0.7",
            "model_info": {"gemma4.context_length": 131072},
        },
    )
    with patch("config.ai_models.requests.post", return_value=fake_resp):
        ol = resolve_model_context_window("ollama", "gemma4:31b-cloud", ollama_base_url="http://ollama:11434", allow_live_probe=True)
        assert ol.context_window == 65_536
        assert ol.source == "live:ollama"
        assert ol.compact_trigger_tokens == 49_152

    # Token estimator sanity
    tok = estimate_messages_tokens([HumanMessage(content="Halo dunia " * 100)])
    assert tok > 200


def test_short_term_memo_long_term_curator_and_guest_controls():
    cols: dict[str, _MemCol] = {}
    getter = lambda name: cols.setdefault(name, _MemCol())

    # 1. Short-Term Memo Store
    memo_store = ShortTermMemoStore(db_getter=getter)
    llm_memo = _FakeLLM(
        [
            json.dumps(
                {
                    "should_update": True,
                    "topic_arc": "Diskusi jadwal main futsal malam ini",
                    "user_understanding": "Riffat teman dekat owner",
                    "user_mood": "Santai dan antusias",
                    "relationship_tone": "Akrab bro/gw-lu",
                    "open_commitments": "Konfirmasi lapangan",
                    "ai_stance": "Tetap santai seperti owner",
                }
            ),
            json.dumps({"should_update": False}),
        ]
    )
    m1 = memo_store.maybe_rewrite_memo(
        llm=llm_memo,
        thread_id="628555@s.whatsapp.net",
        latest_user_msg="Bro jadi futsal jam 7 malem ya",
        latest_ai_msg="Gas bro!",
    )
    assert "futsal" in m1["topic_arc"] and m1["turn_count"] == 1
    m2 = memo_store.maybe_rewrite_memo(
        llm=llm_memo,
        thread_id="628555@s.whatsapp.net",
        latest_user_msg="oke",
        latest_ai_msg="sip",
    )
    assert m2["turn_count"] == 1  # unchanged when should_update=False

    # 2. Long-Term Memory + Curator Subagent (ADD -> UPDATE -> DELETE)
    ltm = LongTermMemoryStore(db_getter=getter)
    curator = MemoryCuratorSubagent(store=ltm)
    cur_llm = _FakeLLM(
        [
            json.dumps(
                {
                    "operations": [
                        {"op": "ADD", "fact": "Riffat rutin futsal hari Selasa malam", "category": "preference", "importance": "high"},
                        {"op": "ADD", "fact": "Riffat tinggal di Jakarta Barat", "category": "profile", "importance": "medium"},
                    ]
                }
            )
        ]
    )
    res_add = curator.curate(llm=cur_llm, thread_id="628555@s.whatsapp.net", conversation_excerpt="Futsal selasa malam, rumah Jakbar")
    assert len(res_add["added"]) == 2
    id1, id2 = res_add["added"]

    cur_llm2 = _FakeLLM(
        [
            json.dumps(
                {
                    "operations": [
                        {"op": "UPDATE", "memory_id": id1, "fact": "Riffat rutin futsal hari Rabu malam", "category": "preference", "importance": "high"},
                        {"op": "DELETE", "memory_id": id2, "reason": "Pindah rumah, info lama tidak valid"},
                    ]
                }
            )
        ]
    )
    res_upd = curator.curate(llm=cur_llm2, thread_id="628555@s.whatsapp.net", conversation_excerpt="Sekarang pindah ke Rabu, bukan di Jakbar lagi")
    assert res_upd["updated"] == [id1] and res_upd["deleted"] == [id2]
    hits = ltm.retrieve("628555@s.whatsapp.net", "futsal", limit=5)
    assert len(hits) == 1 and "Rabu malam" in hits[0]["fact"]

    # 3. Guest Controls: Additional Context & HITL Isolation Instruction
    gc = GuestControlStore(db_getter=getter)
    gc.set_additional_context(
        guest_identifier="628555@s.whatsapp.net",
        context="Riffat sedang menanyakan progres proyek web; arahkan ke meeting besok.",
        tool_directives="Boleh gunakan schedule_delayed_reply 30 detik agar natural.",
    )
    loaded = gc.get_guest_controls("08555")
    assert loaded == {}  # different number
    loaded_ok = gc.get_guest_controls("628555")
    assert "proyek web" in loaded_ok["additional_context"]["context"]

    # HITL step 1: follow_main=None must block and ask!
    h1 = gc.set_isolation_instruction_with_hitl(
        guest_identifier="628555@s.whatsapp.net",
        instruction="Jawab super formal sebagai asisten kantor.",
        follow_main=None,
        confirmed=False,
    )
    assert h1["ok"] is False and h1["missing_parameter"] == "follow_main"

    # HITL step 2: follow_main provided, confirmed=False must ask confirmation!
    h2 = gc.set_isolation_instruction_with_hitl(
        guest_identifier="628555@s.whatsapp.net",
        instruction="Jawab super formal sebagai asisten kantor.",
        follow_main=False,
        confirmed=False,
    )
    assert h2["ok"] is False and h2["awaiting_user_confirm"] is True

    # HITL step 3: confirmed=True persists!
    h3 = gc.set_isolation_instruction_with_hitl(
        guest_identifier="628555@s.whatsapp.net",
        instruction="Jawab super formal sebagai asisten kantor.",
        follow_main=False,
        confirmed=True,
    )
    assert h3["ok"] is True and h3["isolation_instruction"]["follow_main"] is False


def test_isolated_chat_storage_security_vision_and_send_back():
    cols: dict[str, _MemCol] = {}
    getter = lambda name: cols.setdefault(name, _MemCol())

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        incoming = root / "incoming"
        incoming.mkdir()
        storage_root = root / "chat_storage"

        # Valid PNG bytes
        png_file = incoming / "bukti.png"
        png_file.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)

        # Fake disguised Windows EXE named .jpg
        fake_jpg = incoming / "trojan.jpg"
        fake_jpg.write_bytes(b"MZ" + b"\x90" * 32)

        # Blocked extension
        bat_file = incoming / "run.bat"
        bat_file.write_text("@echo off\n", encoding="utf-8")

        fake_media = SimpleNamespace(
            ocr_image=lambda _p: {"success": True, "engine": "vision:test", "text": "Struk transfer Rp 500.000 berhasil"},
            read_document=lambda _p: {"success": True, "text": "Isi dokumen"},
        )
        cs = IsolatedChatStorage(
            db_getter=getter,
            storage_root=storage_root,
            allowed_source_roots=[incoming, storage_root],
            media_service=fake_media,
        )

        # 1. Store valid PNG + Vision analysis
        rec = cs.store_incoming_file(chat_id="628111@s.whatsapp.net", source_path=str(png_file), kind_hint="image")
        assert rec["file_id"].startswith("cs_")
        assert "Rp 500.000" in rec["vision_summary"]

        # 2. Deduplication returns same file_id
        rec_dup = cs.store_incoming_file(chat_id="628111@s.whatsapp.net", source_path=str(png_file), kind_hint="image")
        assert rec_dup["file_id"] == rec["file_id"]

        # 3. Cross-chat isolation: guest 628222 CANNOT access guest 628111's file!
        assert cs.get_chat_file("628222@s.whatsapp.net", rec["file_id"]) is None
        assert cs.get_chat_file("628111@s.whatsapp.net", rec["file_id"]) is not None

        # 4. Security checks reject disguised EXE, blocked .bat, and traversal
        for bad_path in (str(fake_jpg), str(bat_file), str(root.parent / "outside.png")):
            try:
                cs.store_incoming_file(chat_id="628111@s.whatsapp.net", source_path=bad_path)
                raise AssertionError(f"Expected security rejection for {bad_path}")
            except (ValueError, FileNotFoundError):
                pass

        # 5. Send back from chat_storage tool works ONLY for owner chat
        sent_files = []
        fake_wa = SimpleNamespace(
            request_send_file=lambda to, path, caption="", sender=None, hitl=True: (
                sent_files.append((to, path, caption))
                or SendMessageResponse(success=True, message="sent", status="sent", on_hold=False)
            )
        )
        send_tool = cs.make_send_file_tool("628111@s.whatsapp.net", fake_wa)
        out = send_tool.invoke({"file_id": rec["file_id"], "caption": "Ini fotonya ya"})
        assert out["success"] is True and len(sent_files) == 1

        # Marker parser helper
        markers = parse_incoming_media_markers("Tolong cek [incoming_media: kind=image | path=playground/incoming/a.jpg | mime=image/jpeg]")
        assert len(markers) == 1 and markers[0]["path"] == "playground/incoming/a.jpg"
        assert strip_incoming_media_markers("Tolong cek [incoming_media: kind=image | path=a.jpg]") == "Tolong cek"


def test_reply_timer_dual_mode_and_reply_v2_flow():
    from backend.application.ai.persona import AgentPersonaStore
    from backend.application.ai.reply import ReplyAgentUsecase

    cols: dict[str, _MemCol] = {}
    getter = lambda name: cols.setdefault(name, _MemCol())

    # 1. Dual-mode Timer Service
    sent_texts: list[tuple[str, str]] = []
    fake_wa = SimpleNamespace(
        request_send_message=lambda to, msg, sender=None, hitl=True: (
            sent_texts.append((to, msg))
            or SendMessageResponse(success=True, message="sent", status="sent", on_hold=False)
        ),
        store_ai_message_to_inbox=lambda _m, _n: None,
    )
    timer = ReplyTimerService(db_getter=getter, wa_integration=fake_wa)
    t0 = datetime(2026, 12, 9, 5, 0, 0, tzinfo=timezone.utc)
    job = timer.schedule_job(
        chat_jid="628555@s.whatsapp.net",
        message="Oke udah aku cek ya, jadwalnya aman!",
        delay_seconds=60,
        suppress_immediate_reply=True,
        now_utc=t0,
    )
    assert job["success"] is True and job["suppress_immediate_reply"] is True
    assert timer.dispatch_due_jobs(now_utc=t0 + timedelta(seconds=30)) == 0
    assert timer.dispatch_due_jobs(now_utc=t0 + timedelta(seconds=65)) == 1
    assert len(sent_texts) == 1 and "jadwalnya aman" in sent_texts[0][1]

    # 2. ReplyAgentUsecase isolation branching (n28 -> n29 vs n30) + native multi-turn cleaner
    r = ReplyAgentUsecase.__new__(ReplyAgentUsecase)
    r.persona_store = AgentPersonaStore(collection=_MemCol())
    r.sys_msg = "BASE DEFAULT"
    r.persona_store.upsert_persona("reply", enabled=True, persona="Alif santai", roleplay="Owner", instruction="Santai aja")

    merged = r._active_sys_msg({"isolation_instruction_text": "Selalu tutup dengan salam.", "isolation_follow_main": True})
    assert "Alif santai" in merged and "Selalu tutup dengan salam." in merged

    isolated = r._active_sys_msg({"isolation_instruction_text": "Hanya bicara Bahasa Inggris formal.", "isolation_follow_main": False})
    assert "Alif santai" not in isolated and "Bahasa Inggris formal" in isolated

    # Legacy remote-send & verbose HumanMessage cleaning
    cleaned_sys = r._ReplyAgentUsecase__clean_legacy_message_text(
        "[Operator] SYSTEM EVENT: The AI agent sent this WhatsApp message to this thread on behalf of 628111.\nSent message:\nBro main futsal jam berapa?"
    )
    assert cleaned_sys == "Bro main futsal jam berapa?"
    cleaned_hm = r._ReplyAgentUsecase__clean_legacy_message_text(
        "Current user identifier: 628555, contact info: {'full_name': 'Riffat'} send at 2026-12-09. Message: jam 7 bang"
    )
    assert cleaned_hm == "jam 7 bang"

    native = r._ReplyAgentUsecase__build_native_multi_turn_messages(
        [
            AIMessage(content="[Operator] Bro main futsal jam berapa?"),
            HumanMessage(content="jam 7 bang"),
            AIMessage(content="Siap, jam 7 malem ya?"),
            HumanMessage(content="iya malem"),
        ]
    )
    assert len(native) == 4 and native[0].content == "Bro main futsal jam berapa?" and native[-1].content == "iya malem"

    # 3. broadcast_to_admins with file forwarding
    wa = WhatsAppIntegration.__new__(WhatsAppIntegration)
    fake_db = SimpleNamespace(
        get_admins_data=lambda: AdminDataOutput(parameter="admins", numbers=[AdminData(name="Owner", number="628111")]),
        disable_ai_reply=lambda _n: True,
    )
    wa.access_db = fake_db
    forwarded_files = []
    wa.request_send_message = lambda to, message, sender=None, hitl=True: SendMessageResponse(success=True, message="sent", status="sent", on_hold=False)
    wa.request_send_file = lambda to, path, caption="", sender=None, hitl=True: (
        forwarded_files.append((to, path)) or SendMessageResponse(success=True, message="sent", status="sent", on_hold=False)
    )
    res_fwd = wa.requests_broadcast_to_admins(
        "628555",
        "Guest kirim bukti transfer",
        pause_ai_reply=False,
        notify_type="important_info",
        file_paths=["playground/chat_storage/abc/bukti.png"],
    )
    assert res_fwd.success is True and forwarded_files == [("628111", "playground/chat_storage/abc/bukti.png")]

    # 4. Dynamic context-window compaction trigger (small 8K window compacts at 75%, 1M Gemini does not)
    from langgraph.graph import END
    big_msgs = [
        HumanMessage(content="x " * 1500) if i % 2 == 0 else AIMessage(content="y " * 1500)
        for i in range(10)
    ]
    small_budget = resolve_model_context_window("ollama", "llama3:8b", allow_live_probe=False)
    large_budget = resolve_model_context_window("google", "gemini-2.5-flash", allow_live_probe=False)

    r.config = SimpleNamespace(get_agent_context_budget=lambda *_a, **_k: small_budget)
    assert r.should_continue({"messages": big_msgs, "summary": ""}) == "summarize_conversation"

    r.config = SimpleNamespace(get_agent_context_budget=lambda *_a, **_k: large_budget)
    assert r.should_continue({"messages": big_msgs, "summary": ""}) == END


def test_model_switch_auto_probes_and_adjusts_all_agents():
    from config.ai_models import (
        AIModelConfigManager,
        _last_resolved_slot_models,
        invalidate_context_window_cache,
    )
    from backend.application.ai.agents import ChatAgentUseCase
    from backend.application.ai.reaserch import ResearchAgentUsecase
    from langgraph.graph import END

    invalidate_context_window_cache()
    _last_resolved_slot_models.clear()

    col = _MemCol()
    col.insert_one({"config_name": "providers", "providers": "google"})
    col.insert_one({"config_name": "google", "api_key": "", "img_model": "", "model": "gemini-2.5-flash"})
    col.insert_one({"config_name": "ollama", "base_url": "http://localhost:11434", "model": "llama3:8b", "embed_model": "embeddinggemma-2:latest"})
    col.insert_one(
        {
            "config_name": "agent_config",
            "agent_model": {"agent_provider": "default", "agent_model": "default"},
            "reply_model": {"agent_provider": "default", "agent_model": "default"},
            "research_model": {"agent_provider": "default", "agent_model": "default"},
            "agent_code_model": {"agent_provider": "default", "agent_model": "default"},
            "embed_model": {"agent_provider": "ollama", "agent_model": "default"},
        }
    )

    mgr = AIModelConfigManager.__new__(AIModelConfigManager)
    mgr.collection = col

    # 1. Initial model = google/gemini-2.5-flash (1M window)
    b1 = mgr.get_agent_context_budget("agent_model", allow_live_probe=False)
    assert b1.provider == "google" and b1.context_window == 1_048_576
    assert b1.compact_trigger_tokens == 786_432

    # Main agent & Research agent dynamically adapt to 1M window
    main_agent = ChatAgentUseCase.__new__(ChatAgentUseCase)
    main_agent.config = mgr
    lim_1m = main_agent._dynamic_context_limits()
    assert lim_1m["context_window"] == 1_048_576 and lim_1m["trigger_tokens"] == 786_432

    research_agent = ResearchAgentUsecase.__new__(ResearchAgentUsecase)
    research_agent.config = mgr
    medium_msgs = [HumanMessage(content="x " * 1500) for _ in range(10)]
    assert research_agent.should_continue({"messages": medium_msgs, "summary": ""}) == END

    # 2. Switch model to ollama/llama3:8b (8K window) -> MUST detect switch, re-probe, persist & shrink limits!
    col.update_one({"config_name": "providers"}, {"$set": {"providers": "ollama"}})
    probe_calls = []

    def _fake_probe(_base_url: str, model_name: str, timeout: float = 3.0):
        probe_calls.append(model_name)
        return 8_192

    with patch("config.ai_models._probe_ollama_context_window", side_effect=_fake_probe):
        b2 = mgr.get_agent_context_budget("agent_model", allow_live_probe=True)
        assert b2.provider == "ollama" and b2.model == "llama3:8b"
        assert b2.context_window == 8_192 and b2.compact_trigger_tokens == 6_144
        assert b2.source == "live:ollama"
        assert probe_calls == ["llama3:8b"]

        # Verify persisted into agent_config.context_budgets
        saved_cfg = col.find_one({"config_name": "agent_config"})
        assert saved_cfg["context_budgets.agent_model"]["context_window"] == 8_192

        # Main Agent & Research Agent immediately shrink their dynamic thresholds!
        lim_8k = main_agent._dynamic_context_limits()
        assert lim_8k["context_window"] == 8_192 and lim_8k["trigger_tokens"] == 6_144
        assert lim_8k["assistant_max"] < 6_144
        assert research_agent.should_continue({"messages": medium_msgs, "summary": ""}) == "summarize_conversation"

        # 3. Full refresh across all 4 slots (simulating POST /aidata/context-budget/refresh)
        all_budgets = mgr.refresh_all_agent_context_budgets(allow_live_probe=True, force_refresh=True)
        assert set(all_budgets.keys()) == {"agent_model", "reply_model", "research_model", "agent_code_model"}
        assert all_budgets["reply_model"]["context_window"] == 8_192


if __name__ == "__main__":
    test_dynamic_context_window_resolver()
    test_short_term_memo_long_term_curator_and_guest_controls()
    test_isolated_chat_storage_security_vision_and_send_back()
    test_reply_timer_dual_mode_and_reply_v2_flow()
    test_model_switch_auto_probes_and_adjusts_all_agents()
    print("ALL REPLY AGENT V2 TESTS PASSED!")
