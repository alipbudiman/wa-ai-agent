"""Async non-blocking LLM subprocess for expressive WhatsApp emoji reactions.

Reads configuration from ``Config().get_bot_behavior_config()`` (Dashboard #12):
- Only runs when ``ai_reaction_enabled`` is True.
- Respects ``ai_reaction_scope`` (``both`` | ``input_only`` | ``output_only``).
- Uses a lightweight non-reasoning LLM call (``reasoning=False``) in a daemon
  thread so it never blocks or adds latency to the primary AI response.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from typing import Optional

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from backend.application.ai.ai import AI
from backend.application.ai.helper import minimax_helper
from config.ai_models import AgentProvidersAndModel
from config.config import Config

logger = logging.getLogger("uvicorn.error")


class ReactionDecision(BaseModel):
    should_react: bool = Field(
        default=False,
        description="True only if an emoji reaction feels natural and helpful for this message.",
    )
    emoji: str = Field(
        default="",
        description="Single Unicode emoji (e.g. '👍', '😄', '🙏', '🔥', '🎉', '❤️') or empty string if should_react is False.",
    )


class ReactionSubprocess:
    SYSTEM_PROMPT = (
        "You decide whether a WhatsApp assistant should add a single subtle emoji reaction "
        "to a chat message. React naturally like a human teammate when the message expresses "
        "a question, request, greeting, emotional tone, gratitude, celebration, agreement, humor, "
        "or acknowledgment (e.g. 👍, 👀, 😄, 🙏, 🔥, 🎉, ❤️, 🤖). "
        "Respond with ONLY a single Unicode emoji character, or the word NONE if no reaction is appropriate. "
        "Do NOT output explanations or JSON."
    )

    def __init__(self, wa_integration=None):
        self.config = Config()
        self.ai = AI()
        self.wa_integration = wa_integration

    def _build_llm(self, provider: str, model: str):
        provider_clean = (provider or "").strip().lower()
        model_clean = (model or "").strip()
        providers_override: Optional[AgentProvidersAndModel] = None
        if provider_clean and provider_clean != "default":
            providers_override = AgentProvidersAndModel(
                agent_provider=provider_clean,
                agent_model=model_clean if model_clean else "default",
            )
        return self.ai.LLM(
            temperature=0.2,
            reasoning=False,
            providers=providers_override,
        )

    @staticmethod
    def _parse_emoji_output(raw_output: str) -> ReactionDecision:
        cleaned = minimax_helper.strip_think(str(raw_output or "")).strip()
        if not cleaned:
            return ReactionDecision(should_react=False, emoji="")

        # Handle JSON output gracefully if a model still replies with JSON.
        if cleaned.startswith("{"):
            try:
                parsed = json.loads(cleaned)
                if isinstance(parsed, dict):
                    if not parsed.get("should_react", True):
                        return ReactionDecision(should_react=False, emoji="")
                    cleaned = str(parsed.get("emoji") or "").strip()
            except Exception:
                pass

        upper = cleaned.upper()
        if upper in {"NONE", "NO", "FALSE", "NULL", "EMPTY", "-"}:
            return ReactionDecision(should_react=False, emoji="")

        # Extract the first non-ASCII emoji token (supports ZWJ sequences & variation selectors).
        tokens = re.findall(r"[^\x00-\x7F\s]+", cleaned)
        for tok in tokens:
            if 1 <= len(tok) <= 8:
                return ReactionDecision(should_react=True, emoji=tok)
        return ReactionDecision(should_react=False, emoji="")

    def decide_reaction(self, text: str, direction: str) -> ReactionDecision:
        cfg = self.config.get_bot_behavior_config()
        if not cfg.ai_reaction_enabled:
            return ReactionDecision(should_react=False, emoji="")

        scope = (cfg.ai_reaction_scope or "both").lower()
        if direction == "input" and scope == "output_only":
            return ReactionDecision(should_react=False, emoji="")
        if direction == "output" and scope == "input_only":
            return ReactionDecision(should_react=False, emoji="")

        clean_text = (text or "").strip()
        if not clean_text or len(clean_text) < 2:
            return ReactionDecision(should_react=False, emoji="")

        try:
            llm = self._build_llm(cfg.ai_reaction_provider, cfg.ai_reaction_model)
            result = llm.invoke(
                [
                    SystemMessage(content=self.SYSTEM_PROMPT),
                    HumanMessage(
                        content=f"Direction: {direction}\nMessage: {clean_text[:500]}"
                    ),
                ]
            )
            content = getattr(result, "content", result)
            if isinstance(content, list):
                content = " ".join(
                    part.get("text", "") if isinstance(part, dict) else str(part)
                    for part in content
                )
            return self._parse_emoji_output(str(content or ""))
        except Exception as exc:
            logger.warning("ReactionSubprocess LLM decision failed (non-blocking): %s", exc)
        return ReactionDecision(should_react=False, emoji="")

    def schedule_reaction(
        self,
        *,
        chat_jid: str,
        message_id: str,
        text: str,
        direction: str = "input",
        sender_jid: str | None = None,
        from_me: bool = False,
    ) -> bool:
        """Fire-and-forget expressive reaction in a background daemon thread."""
        if not chat_jid or not message_id or not (text or "").strip():
            return False

        cfg = self.config.get_bot_behavior_config()
        if not cfg.ai_reaction_enabled:
            return False

        scope = (cfg.ai_reaction_scope or "both").lower()
        if direction == "input" and scope == "output_only":
            return False
        if direction == "output" and scope == "input_only":
            return False

        def _worker():
            try:
                decision = self.decide_reaction(text=text, direction=direction)
                if decision.should_react and decision.emoji and self.wa_integration is not None:
                    res = self.wa_integration.request_react_to_message(
                        chat_jid=chat_jid,
                        message_id=message_id,
                        emoji=decision.emoji,
                        sender_jid=sender_jid,
                        from_me=from_me,
                    )
                    logger.info(
                        "ReactionSubprocess sent %s (%s) on msg=%s chat=%s success=%s",
                        decision.emoji,
                        direction,
                        message_id,
                        chat_jid,
                        getattr(res, "success", None),
                    )
            except Exception as exc:
                logger.warning("ReactionSubprocess worker error: %s", exc)

        t = threading.Thread(target=_worker, name="wa-reaction-subprocess", daemon=True)
        t.start()
        return True
