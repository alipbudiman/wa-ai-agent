"""Async non-blocking LLM subprocess for expressive WhatsApp emoji reactions.

Reads configuration from ``Config().get_bot_behavior_config()`` (Dashboard #12):
- Only runs when ``ai_reaction_enabled`` is True.
- Respects ``ai_reaction_scope`` (``both`` | ``input_only`` | ``output_only``).
- Uses a lightweight non-reasoning LLM call (``reasoning=False``) in a daemon
  thread so it never blocks or adds latency to the primary AI response.
"""

from __future__ import annotations

import logging
import threading
from typing import Optional

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from backend.application.ai.ai import AI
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
        "or acknowledgment (e.g. '👍', '👀', '😄', '🙏', '🔥', '🎉', '❤️', '🤖'). "
        "Return a single Unicode emoji (never text or multiple emojis), or should_react=False for spam/empty noise."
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
            structured_output=ReactionDecision,
        )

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
            if isinstance(result, ReactionDecision):
                emoji = (result.emoji or "").strip()
                if result.should_react and emoji and len(emoji) <= 8:
                    return ReactionDecision(should_react=True, emoji=emoji)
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
