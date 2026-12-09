"""Unit tests for textual <tool_call> leak fix and multi-item pending message CRUD+Send."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

BRAIN_DIR = Path(__file__).resolve().parents[1]
if str(BRAIN_DIR) not in sys.path:
    sys.path.insert(0, str(BRAIN_DIR))

from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from backend.application.ai.helper import minimax_helper
from backend.application.ai.tools.dbaccess import DBAcess
from backend.application.ai.tools.models import SendMessageResponse
from backend.application.ai.tools.whatsapp_integration import WhatsAppIntegration


class _MemPendingCol:
    def __init__(self):
        self.rows: list[dict] = []
        self._seq = 0

    def _matches(self, doc: dict, query: dict) -> bool:
        for k, v in (query or {}).items():
            if isinstance(v, dict):
                if "$in" in v:
                    if doc.get(k) not in v["$in"]:
                        return False
                continue
            if doc.get(k) != v:
                return False
        return True

    def insert_one(self, doc: dict):
        self._seq += 1
        d = dict(doc)
        d.setdefault("_id", f"oid_{self._seq:04d}")
        self.rows.append(d)
        return SimpleNamespace(inserted_id=d["_id"])

    def find(self, query: dict):
        return [dict(r) for r in self.rows if self._matches(r, query)]

    def count_documents(self, query: dict) -> int:
        return len(self.find(query))

    def update_one(self, query: dict, update: dict):
        for r in self.rows:
            if self._matches(r, query):
                if "$set" in update:
                    r.update(update["$set"])
                return SimpleNamespace(modified_count=1)
        return SimpleNamespace(modified_count=0)

    def delete_one(self, query: dict):
        for i, r in enumerate(self.rows):
            if self._matches(r, query):
                self.rows.pop(i)
                return SimpleNamespace(deleted_count=1)
        return SimpleNamespace(deleted_count=0)


def test_textual_tool_call_coercion_and_anti_leak():
    class _IsoArgs(BaseModel):
        action: str = Field(...)
        guest_identifier: str = Field(...)
        instruction: str = Field(default="")
        follow_main: bool | None = Field(default=None)
        confirmed: bool = Field(default=False)

    iso_tool = StructuredTool.from_function(
        func=lambda **_kw: "ok",
        name="manage_reply_isolation_instruction",
        description="test",
        args_schema=_IsoArgs,
    )
    pend_tool = StructuredTool.from_function(
        func=lambda: "ok",
        name="get_current_pending_message",
        description="test",
    )
    tools = [iso_tool, pend_tool]

    # Exact leak from Screenshot 1: <tool_call> with "parameters" and alias "operation" -> "action"
    raw_1 = (
        '<tool_call>\n'
        '{"name": "manage_reply_isolation_instruction", "parameters": '
        '{"operation": "set", "guest_identifier": "628136701199", '
        '"instruction": "Singkat padat jelas 1 pesan", "follow_main": false, "confirmed": true}}\n'
        '</tool_call>'
    )
    assert minimax_helper.looks_like_textual_tool_call(raw_1) is True
    coerced_1 = minimax_helper.coerce_textual_tool_response(AIMessage(content=raw_1), tools)
    assert len(coerced_1.tool_calls) == 1
    tc1 = coerced_1.tool_calls[0]
    assert tc1["name"] == "manage_reply_isolation_instruction"
    assert tc1["args"]["action"] == "set"  # remapped from "operation"!
    assert tc1["args"]["guest_identifier"] == "628136701199"
    assert tc1["args"]["follow_main"] is False
    assert tc1["args"]["confirmed"] is True

    # Exact leak from Screenshot 2: <tool_call> get_current_pending_message
    raw_2 = '<tool_call>\n{"name": "get_current_pending_message", "parameters": {}}\n</tool_call>'
    coerced_2 = minimax_helper.coerce_textual_tool_response(AIMessage(content=raw_2), tools)
    assert len(coerced_2.tool_calls) == 1
    assert coerced_2.tool_calls[0]["name"] == "get_current_pending_message"
    assert coerced_2.tool_calls[0]["args"] == {}

    # Anti-leak strip removes both closed and truncated tool_call blocks
    mixed = 'Oke bentar ya.\n<tool_call>\n{"name": "foo", "parameters": {}}\n</tool_call>'
    assert minimax_helper.strip_textual_tool_calls(mixed) == "Oke bentar ya."
    truncated = 'Halo\n<tool_call>\n{"name": "foo", "parameters": {"x": "unclosed'
    assert minimax_helper.strip_textual_tool_calls(truncated) == "Halo"


def test_multi_pending_queue_crud_send_and_mandatory_recipient():
    col = _MemPendingCol()
    db_stub = SimpleNamespace(get_collection=lambda _name: col)

    dba = DBAcess.__new__(DBAcess)
    dba.db = db_stub
    dba.tmp_msg_collection = "tmp_messages"

    sent_log: list[tuple[str, str]] = []
    wa = WhatsAppIntegration.__new__(WhatsAppIntegration)
    wa.db = db_stub
    wa.tmp_msg_collection = "tmp_messages"
    wa._resolve_recipient_display_name = lambda num: {"628136701199": "Admin Spa", "6285892572172": "Riffat"}.get(num, num)
    wa.request_send_message = lambda number, message, sender=None, hitl=True, **_kw: (
        sent_log.append((number, message)) or SendMessageResponse(success=True, message="sent", status="sent", on_hold=False)
    )
    wa.request_send_file = lambda number, path, caption="", sender=None, hitl=True, **_kw: (
        sent_log.append((number, f"FILE:{path}:{caption}")) or SendMessageResponse(success=True, message="sent", status="sent", on_hold=False)
    )

    sender = "6282113791904@s.whatsapp.net"
    manage_tool = dba.manage_pending_messages(sender=sender, wa_integration=wa)
    get_tool = dba.get_current_pending_message(sender=sender, wa_integration=wa)

    # 1. Create TWO pending messages (must coexist without overwriting!)
    c1 = json.loads(manage_tool.invoke({"action": "create", "recipient": "628136701199", "message": "Halo mau booking"}))
    c2 = json.loads(manage_tool.invoke({"action": "create", "recipient": "6285892572172", "message": "Bro futsal jam berapa?"}))
    assert c1["ok"] is True and c1["item"]["index"] == 1 and c1["item"]["recipient_name"] == "Admin Spa"
    assert c2["ok"] is True and c2["item"]["index"] == 2 and c2["item"]["recipient_name"] == "Riffat"

    # 2. List & get_current_pending_message show BOTH with mandatory recipient info
    listed = json.loads(manage_tool.invoke({"action": "list"}))
    assert listed["total_pending"] == 2
    assert listed["items"][0]["recipient_number"] == "628136701199" and listed["items"][0]["recipient_name"] == "Admin Spa"
    assert listed["items"][1]["recipient_number"] == "6285892572172" and listed["items"][1]["recipient_name"] == "Riffat"

    status_text = get_tool.invoke({})
    assert "ON_HOLD_EXISTS" in status_text and "Admin Spa" in status_text and "Riffat" in status_text

    # 3. Update pending message #1 in-place (no need to /unsend!)
    upd = json.loads(manage_tool.invoke({"action": "update", "ref": "1", "message": "Halo min, mau booking massage"}))
    assert upd["ok"] is True and upd["item"]["message"] == "Halo min, mau booking massage"
    assert upd["item"]["recipient_name"] == "Admin Spa"

    # 4. Send pending message #1 ("pending message 1 kirim")
    sent = json.loads(manage_tool.invoke({"action": "send", "ref": "1"}))
    assert sent["ok"] is True and len(sent["sent"]) == 1
    assert sent["sent"][0]["recipient_number"] == "628136701199"
    assert sent["sent"][0]["recipient_name"] == "Admin Spa"
    assert sent["remaining_count"] == 1
    assert sent_log == [("628136701199", "Halo min, mau booking massage")]

    # 5. Delete remaining item (#1 now = Riffat)
    deleted = json.loads(manage_tool.invoke({"action": "delete", "ref": "1"}))
    assert deleted["ok"] is True and deleted["deleted"][0]["recipient_name"] == "Riffat"
    assert deleted["remaining_count"] == 0
    assert "NO_ON_HOLD_MESSAGE" in get_tool.invoke({})


if __name__ == "__main__":
    test_textual_tool_call_coercion_and_anti_leak()
    test_multi_pending_queue_crud_send_and_mandatory_recipient()
    print("ALL TOOL-CALL LEAK & MULTI-PENDING QUEUE TESTS PASSED!")
