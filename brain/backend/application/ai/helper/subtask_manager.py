import asyncio
import json
import logging
import time
import uuid
from typing import Any, Awaitable, Callable, Literal

from langchain_core.tools import BaseTool, StructuredTool
from pydantic import BaseModel, Field, create_model

logger = logging.getLogger("uvicorn.error")


class BackgroundTaskManager:
    """Manage background subtask execution and deliver results back via WhatsApp."""

    def __init__(self, wa_integration_tool: Any, max_history: int = 100):
        self.wa_integration_tool = wa_integration_tool
        self._tasks: dict[str, dict[str, Any]] = {}
        self._max_history = max_history

    def _cleanup_old_tasks(self) -> None:
        if len(self._tasks) <= self._max_history:
            return
        finished = [
            (tid, meta["updated_at"])
            for tid, meta in self._tasks.items()
            if meta["status"] in {"completed", "failed", "cancelled"}
        ]
        finished.sort(key=lambda item: item[1])
        overflow = len(self._tasks) - self._max_history
        for tid, _ in finished[:overflow]:
            self._tasks.pop(tid, None)

    def dispatch(
        self,
        sender: str,
        tool_name: str,
        coro_factory: Callable[[], Awaitable[Any]],
    ) -> str:
        task_id = uuid.uuid4().hex[:8]
        now = time.time()

        async def _runner() -> None:
            try:
                output = await coro_factory()
                output_text = str(output or "(No output produced)")
                self._tasks[task_id].update(
                    status="completed",
                    result=output_text,
                    updated_at=time.time(),
                )
                msg = f"✅ *Subtask selesai* (`{tool_name}` | ID: `{task_id}`)\n\n{output_text}"
                if self.wa_integration_tool is not None and sender:
                    await asyncio.to_thread(
                        self.wa_integration_tool.request_send_message,
                        sender,
                        msg,
                        sender,
                    )
            except asyncio.CancelledError:
                self._tasks[task_id].update(status="cancelled", updated_at=time.time())
                logger.warning("[Subtask:%s] Cancelled for %s", task_id, sender)
            except Exception as exc:
                self._tasks[task_id].update(
                    status="failed",
                    error=str(exc),
                    updated_at=time.time(),
                )
                logger.exception("[Subtask:%s] Failed for %s", task_id, sender)
                err_msg = f"❌ *Subtask gagal* (`{tool_name}` | ID: `{task_id}`)\nDetail: {exc}"
                if self.wa_integration_tool is not None and sender:
                    await asyncio.to_thread(
                        self.wa_integration_tool.request_send_message,
                        sender,
                        err_msg,
                        sender,
                    )
            finally:
                self._cleanup_old_tasks()

        task = asyncio.create_task(_runner())
        self._tasks[task_id] = {
            "task_id": task_id,
            "sender": sender,
            "tool": tool_name,
            "status": "running",
            "result": None,
            "error": None,
            "created_at": now,
            "updated_at": now,
            "asyncio_task": task,
        }
        return task_id

    def get_status(self, sender: str, task_id: str | None = None) -> str:
        if task_id:
            meta = self._tasks.get(task_id)
            if not meta or meta["sender"] != sender:
                return json.dumps({"error": f"Task '{task_id}' tidak ditemukan."}, ensure_ascii=False)
            return json.dumps(
                {
                    "task_id": meta["task_id"],
                    "tool": meta["tool"],
                    "status": meta["status"],
                    "error": meta["error"],
                },
                ensure_ascii=False,
            )

        user_tasks = [
            {
                "task_id": m["task_id"],
                "tool": m["tool"],
                "status": m["status"],
            }
            for m in self._tasks.values()
            if m["sender"] == sender
        ]
        return json.dumps({"tasks": user_tasks}, ensure_ascii=False)

    def make_status_tool(self, sender: str) -> StructuredTool:
        class StatusInput(BaseModel):
            task_id: str | None = Field(
                default=None,
                description="ID subtask yang ingin dicek. Kosongkan untuk melihat semua subtask milik user.",
            )

        async def _check(task_id: str | None = None) -> str:
            return self.get_status(sender=sender, task_id=task_id)

        def _check_sync(task_id: str | None = None) -> str:
            return self.get_status(sender=sender, task_id=task_id)

        return StructuredTool.from_function(
            func=_check_sync,
            coroutine=_check,
            name="check_subtask_status",
            description="Cek status subtask/background task yang sedang atau sudah dijalankan untuk user ini.",
            args_schema=StatusInput,
        )


def wrap_with_execution_mode(
    tool: Any,
    bg_manager: BackgroundTaskManager,
    sender: str,
) -> StructuredTool:
    """Wrap a tool so the LLM can choose 'linear' (sync) or 'subtask' (background) execution."""
    if isinstance(tool, BaseTool):
        base_tool: BaseTool = tool
    else:
        fallback_desc = (
            (getattr(tool, "__doc__", None) or "").strip()
            or f"Execute {getattr(tool, '__name__', 'tool')}."
        )
        base_tool = StructuredTool.from_function(tool, description=fallback_desc)

    base_schema = base_tool.args_schema
    if isinstance(base_schema, type) and issubclass(base_schema, BaseModel):
        wrapped_schema = create_model(
            f"{base_tool.name}_ExecutionModeInput",
            __base__=base_schema,
            execution_mode=(
                Literal["linear", "subtask"],
                Field(
                    default="linear",
                    description=(
                        "Gunakan 'linear' jika hasil dibutuhkan langsung di turn ini. "
                        "Gunakan 'subtask' untuk menjalankan proses lama di background tanpa menahan chat."
                    ),
                ),
            ),
        )
    else:
        wrapped_schema = None

    async def _wrapped_coro(execution_mode: str = "linear", **kwargs: Any) -> Any:
        if execution_mode == "subtask":
            task_id = bg_manager.dispatch(
                sender=sender,
                tool_name=base_tool.name,
                coro_factory=lambda: base_tool.ainvoke(kwargs),
            )
            return json.dumps(
                {
                    "status": "dispatched",
                    "mode": "subtask",
                    "task_id": task_id,
                    "tool": base_tool.name,
                    "message": f"Task '{base_tool.name}' dispatched in background (ID: {task_id}).",
                },
                ensure_ascii=False,
            )
        return await base_tool.ainvoke(kwargs)

    def _wrapped_sync(*args: Any, **kwargs: Any) -> str:
        return "[ERROR] Must be called async."

    return StructuredTool.from_function(
        func=_wrapped_sync,
        coroutine=_wrapped_coro,
        name=base_tool.name,
        description=(
            f"{base_tool.description}\n"
            "Execution mode: set `execution_mode='subtask'` for long-running background execution, "
            "or `'linear'` (default) to wait for the result in this turn."
        ),
        args_schema=wrapped_schema,
    )
