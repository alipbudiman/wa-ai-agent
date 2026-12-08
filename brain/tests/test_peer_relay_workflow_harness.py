"""Unit tests for Dynamic Peer-Relay Reply-Data Workflow Harness."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

BRAIN_DIR = Path(__file__).resolve().parents[1]
if str(BRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(BRAIN_DIR))

from backend.application.ai.tools.models import SendMessageResponse
from backend.application.ai.tools.peer_relay import (
    PeerRelayService,
    build_wib_time_context,
)


class _InMemoryRelayCollection:
    def __init__(self):
        self.docs: dict[str, dict] = {}

    def insert_one(self, doc: dict):
        self.docs[doc["session_id"]] = dict(doc)
        return SimpleNamespace(inserted_id=doc["session_id"])

    def find_one(self, query: dict, _proj=None, sort=None):
        if "session_id" in query:
            doc = self.docs.get(query["session_id"])
            return dict(doc) if doc else None
        for doc in reversed(list(self.docs.values())):
            if query.get("requester_chat_jid") and doc.get("requester_chat_jid") != query["requester_chat_jid"]:
                continue
            if query.get("status") and doc.get("status") != query["status"]:
                continue
            return dict(doc)
        return None

    def update_one(self, query: dict, update: dict, upsert: bool = False):
        sid = query.get("session_id")
        doc = self.docs.get(sid)
        if doc is None and upsert:
            doc = {"session_id": sid}
        if doc is not None:
            if "$set" in update:
                doc.update(update["$set"])
            if "$push" in update and "turns" in update["$push"]:
                push_val = update["$push"]["turns"]
                turns = list(doc.get("turns") or [])
                if isinstance(push_val, dict) and "$each" in push_val:
                    turns.extend(push_val["$each"])
                else:
                    turns.append(push_val)
                doc["turns"] = turns[-20:]
            self.docs[sid] = doc
        return SimpleNamespace(modified_count=1 if doc is not None else 0)


class _FakeLLM:
    def __init__(self, responses: list[str]):
        self.responses = list(responses)
        self.prompts: list[str] = []
        self.idx = 0

    def invoke(self, messages):
        self.prompts.append("\n".join(str(getattr(m, "content", m)) for m in messages))
        out = self.responses[min(self.idx, len(self.responses) - 1)]
        self.idx += 1
        return SimpleNamespace(content=out)


class _FakeAI:
    def __init__(self, responses: list[str]):
        self.llm = _FakeLLM(responses)

    def LLM(self, **_kwargs):
        return self.llm


class _FakeDBAccess:
    def __init__(self, allowed: set[str]):
        self.allowed = allowed

    def is_admin(self, actor: str) -> bool:
        return actor in self.allowed


class _FakeWA:
    def __init__(self):
        self.sent: list[dict] = []

    def request_send_message(self, number: str, message: str, sender=None, hitl=True, mentions=None):
        self.sent.append({"to": number, "message": message, "sender": sender, "hitl": hitl, "mentions": mentions})
        return SendMessageResponse(success=True, message="sent", status="sent", on_hold=False)


class _FakeChatAgent:
    def __init__(self):
        self.state_updates: list[tuple[str, str]] = []
        self.scheduled_calls: list[dict] = []
        self.react_graph = SimpleNamespace(
            update_state=lambda cfg, payload: self.state_updates.append(
                (cfg["configurable"]["thread_id"], payload["messages"][0].content)
            )
        )

    async def RunScheduledTurn(self, messages: str, number: str, thread_id: str, actor: str | None = None) -> str:
        self.scheduled_calls.append(
            {"messages": messages, "number": number, "thread_id": thread_id, "actor": actor}
        )
        return "Reminder 'Main Futsal bareng Riffat' berhasil dijadwalkan (task_id=task_futsal_01)."


async def _run_all_async_tests():
    # 1. Verify WIB time context helper
    utc_1330_wib = datetime(2026, 12, 8, 6, 30, 0, tzinfo=timezone.utc)  # 13:30 WIB (siang)
    tctx = build_wib_time_context(utc_1330_wib)
    assert tctx["time_wib"] == "13:30" and tctx["period_id"] == "siang" and tctx["hour_24"] == 13

    # 2. Unauthorized actor denied from configuring workflow (fail-closed)
    col = _InMemoryRelayCollection()
    svc_unauth = PeerRelayService(
        db_access=_FakeDBAccess(allowed={"628111@s.whatsapp.net"}),
        collection=col,
        ai_factory=_FakeAI(["{}"]),
    )
    tool_unauth = svc_unauth.make_configure_workflow_tool("628999@s.whatsapp.net", "628999@s.whatsapp.net")
    denied = tool_unauth.invoke(
        {
            "receiver": "628222",
            "goal": "Tanya futsal",
            "completion_instruction": "Set reminder",
        }
    )
    assert denied["success"] is False and denied["authorized"] is False

    # 3. Exact User Scenario: Multi-turn clarification ("jam 7 bang" -> AI asks "siang apa malem?" -> "siang" -> autonomous reminder!)
    col = _InMemoryRelayCollection()
    wa = _FakeWA()
    chat_agent = _FakeChatAgent()
    ai = _FakeAI(
        [
            json.dumps(
                {
                    "decision": "ask_clarification",
                    "reasoning": "Jam 7 masih ambigu tanpa keterangan siang/malam sesuai policy requester.",
                    "collected_data": {"jam_raw": "jam 7", "topik": "main futsal"},
                    "missing_fields": ["periode_waktu"],
                    "clarification_question": "Siap bang, jam 7 siang atau jam 7 malem nih?",
                    "requester_update": "Riffat balas jam 7, sedang ditanyakan siang atau malam.",
                }
            ),
            json.dumps(
                {
                    "decision": "complete_and_execute",
                    "reasoning": "Riffat sudah memperjelas 'siang' untuk jam 7.",
                    "collected_data": {
                        "jam_raw": "jam 7",
                        "periode": "siang",
                        "resolved_time_label": "jam 7 siang",
                        "resolved_datetime_iso": "2026-12-08T07:00:00+07:00",
                    },
                    "missing_fields": [],
                    "clarification_question": "",
                    "requester_update": "Riffat konfirmasi futsal jam 7 siang.",
                }
            ),
        ]
    )
    svc = PeerRelayService(
        chat_agent=chat_agent,
        wa_integration=wa,
        db_access=_FakeDBAccess(allowed={"628111@s.whatsapp.net"}),
        collection=col,
        ai_factory=ai,
    )

    cfg_tool = svc.make_configure_workflow_tool("628111@s.whatsapp.net", "628111@s.whatsapp.net")
    armed = cfg_tool.invoke(
        {
            "receiver": "628222",
            "receiver_name": "Riffat",
            "initial_message": "Bro, main futsal jam berapa?",
            "goal": "Tanyakan ke Riffat main futsal jam berapa, lalu set jadwal reminder untuk requester.",
            "required_fields": ["waktu_futsal_wib"],
            "clarification_policy": "Jika jam kurang jelas, tanyakan siang apa malem.",
            "completion_instruction": "Set reminder jadwal futsal untuk requester menggunakan waktu hasil konfirmasi Riffat.",
        }
    )
    assert armed["success"] is True
    sid = armed["session_id"]

    # Turn 1: Riffat replies "jam 7 bang"
    r1 = await svc.proactive_notify(
        session_id=sid,
        requester_chat_jid="628111@s.whatsapp.net",
        requester_sender_jid="628111@s.whatsapp.net",
        receiver_jid="628222@s.whatsapp.net",
        receiver_name="Riffat",
        original_message="Bro, main futsal jam berapa?",
        reply_text="jam 7 bang",
        turns=[
            {"direction": "outbound_to_receiver", "message": "Bro, main futsal jam berapa?"},
            {"direction": "inbound_from_receiver", "message": "jam 7 bang"},
        ],
        now_utc=datetime(2026, 12, 8, 3, 0, 0, tzinfo=timezone.utc),  # 10:00 WIB
    )
    assert r1["workflow_handled"] is True
    assert r1["action_taken"] == "ask_clarification"
    assert r1["clarification_sent"] is True
    # Confirm direct message was sent to Riffat (hitl=False) AND progress sent to requester
    assert any(m["to"] == "628222@s.whatsapp.net" and "siang atau jam 7 malem" in m["message"] and m["hitl"] is False for m in wa.sent)
    assert any(m["to"] == "628111@s.whatsapp.net" and "Progres Workflow" in m["message"] for m in wa.sent)
    assert col.docs[sid]["workflow"]["clarification_count"] == 1
    assert col.docs[sid]["workflow"]["status"] == "clarifying"

    # Turn 2: Riffat replies "siang"
    r2 = await svc.proactive_notify(
        session_id=sid,
        requester_chat_jid="628111@s.whatsapp.net",
        requester_sender_jid="628111@s.whatsapp.net",
        receiver_jid="628222@s.whatsapp.net",
        receiver_name="Riffat",
        original_message="Bro, main futsal jam berapa?",
        reply_text="siang",
        turns=[
            {"direction": "outbound_to_receiver", "message": "Bro, main futsal jam berapa?"},
            {"direction": "inbound_from_receiver", "message": "jam 7 bang"},
            {"direction": "outbound_to_receiver", "message": "Siap bang, jam 7 siang atau jam 7 malem nih?"},
            {"direction": "inbound_from_receiver", "message": "siang"},
        ],
        now_utc=datetime(2026, 12, 8, 3, 2, 0, tzinfo=timezone.utc),
    )
    assert r2["workflow_handled"] is True
    assert r2["action_taken"] == "complete_and_execute"
    assert r2["workflow_status"] == "completed"
    assert len(chat_agent.scheduled_calls) == 1
    assert "task_futsal_01" in r2["execution_result"]
    assert col.docs[sid]["status"] == "closed"
    assert col.docs[sid]["workflow"]["collected_data"]["periode"] == "siang"

    # 4. Contextual Time Inference Test: It's 13:30 WIB (siang), peer says "jam 5" -> resolves directly to 17:00 WIB without clarifying!
    col2 = _InMemoryRelayCollection()
    wa2 = _FakeWA()
    chat2 = _FakeChatAgent()
    ai2 = _FakeAI(
        [
            json.dumps(
                {
                    "decision": "complete_and_execute",
                    "reasoning": "Sekarang sudah 13:30 WIB (siang), sehingga 'jam 5' pasti 17:00 WIB sore hari ini.",
                    "collected_data": {
                        "jam_raw": "jam 5",
                        "resolved_time_wib": "17:00 WIB",
                        "resolved_datetime_iso": "2026-12-08T17:00:00+07:00",
                    },
                    "missing_fields": [],
                    "clarification_question": "",
                    "requester_update": "Riffat balas jam 5 (17:00 WIB sore hari ini).",
                }
            )
        ]
    )
    svc2 = PeerRelayService(
        chat_agent=chat2,
        wa_integration=wa2,
        db_access=_FakeDBAccess(allowed={"628111@s.whatsapp.net"}),
        collection=col2,
        ai_factory=ai2,
    )
    sid2 = svc2.make_configure_workflow_tool("628111@s.whatsapp.net", "628111@s.whatsapp.net").invoke(
        {
            "receiver": "628222",
            "receiver_name": "Riffat",
            "goal": "Tanya jam futsal dan set reminder",
            "completion_instruction": "Set reminder futsal",
        }
    )["session_id"]

    r_ctx = await svc2.proactive_notify(
        session_id=sid2,
        requester_chat_jid="628111@s.whatsapp.net",
        requester_sender_jid="628111@s.whatsapp.net",
        receiver_jid="628222@s.whatsapp.net",
        receiver_name="Riffat",
        original_message="Main futsal jam berapa?",
        reply_text="jam 5",
        now_utc=utc_1330_wib,
    )
    assert r_ctx["action_taken"] == "complete_and_execute"
    assert "hour_24=13, period=siang" in ai2.llm.prompts[0]
    # Zero messages sent back to Riffat (no unnecessary question!)
    assert not any(m["to"] == "628222@s.whatsapp.net" for m in wa2.sent)
    assert len(chat2.scheduled_calls) == 1

    # 5. Max clarification safety cap: stops looping and escalates to requester
    col3 = _InMemoryRelayCollection()
    wa3 = _FakeWA()
    ai3 = _FakeAI(
        [
            json.dumps(
                {
                    "decision": "ask_clarification",
                    "reasoning": "Masih belum jelas",
                    "collected_data": {},
                    "missing_fields": ["jam"],
                    "clarification_question": "Jam berapa pastinya?",
                    "requester_update": "Riffat belum kasih jam pasti.",
                }
            )
        ]
    )
    svc3 = PeerRelayService(
        chat_agent=_FakeChatAgent(),
        wa_integration=wa3,
        db_access=_FakeDBAccess(allowed={"628111@s.whatsapp.net"}),
        collection=col3,
        ai_factory=ai3,
    )
    sid3 = svc3.make_configure_workflow_tool("628111@s.whatsapp.net", "628111@s.whatsapp.net").invoke(
        {
            "receiver": "628222",
            "goal": "Tanya jam",
            "completion_instruction": "Set reminder",
            "max_clarifications": 1,
        }
    )["session_id"]
    col3.docs[sid3]["workflow"]["clarification_count"] = 1  # already hit limit

    r_cap = await svc3.proactive_notify(
        session_id=sid3,
        requester_chat_jid="628111@s.whatsapp.net",
        requester_sender_jid="628111@s.whatsapp.net",
        receiver_jid="628222@s.whatsapp.net",
        receiver_name="Riffat",
        original_message="Jam berapa?",
        reply_text="ntar deh liat dulu",
    )
    assert r_cap["action_taken"] == "report_to_requester"
    assert not any(m["to"] == "628222@s.whatsapp.net" for m in wa3.sent)

    print("ALL PEER RELAY WORKFLOW HARNESS TESTS PASSED!")


if __name__ == "__main__":
    asyncio.run(_run_all_async_tests())
