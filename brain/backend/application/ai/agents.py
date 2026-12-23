from typing import Any
import asyncio
import logging
import json
import os
import re
import time
import uuid
from pathlib import Path


from backend.application.ai.ai import AI
from backend.scoring.scoring import capture_agent_log, count_tool_calls, extract_retrieved_contexts
from backend.application.ai.tools.websearch import WebSearchTool
from backend.application.ai.tools.time import TimeTool
from backend.application.ai.tools.parse import ParseTool

from backend.application.ai.tools.whatsapp_integration import WhatsAppIntegration
from backend.application.ai.instruction import Instruction
from backend.infrastructure.database.database import MongoDB
from backend.application.ai.tools.dbaccess import DBAcess
from backend.application.ai.tools.models import LevelSystem, LogSystemEntry
from backend.application.ai.tools.terimnalx import TerminalX
from backend.application.ai.tools.filex import FileX
from backend.application.ai.tools.scheduler import SchedulerTools
from backend.application.ai.code import AgentCodeUsecase
from backend.application.ai.reaserch import ResearchAgentUsecase
from backend.application.ingestion.loader import DocumentLoader
from backend.application.ingestion.kb_index import KBIndexWorker
from backend.application.ingestion.text_embedding import (
    OLLAMA_DEFAULT_MODEL,
    PROVIDER_OLLAMA,
    EmbeddingNotReadyError,
    check_embed_readiness,
    download_and_activate_ollama_embed,
)
from backend.application.ai.models import MAIN_AGENT
from backend.application.ai.tools.tools_builder import ToolsBuilder
from backend.application.ai.helper import minimax_helper
from backend.application.ai.helper.subtask_manager import (
    BackgroundTaskManager,
    wrap_with_execution_mode,
)
from backend.application.ai.helper.reaction_subprocess import ReactionSubprocess
from backend.application.ai.helper.hitl_llm import LLMHITLManager, detect_risky_command
from backend.application.ai.reply import ReplyAgentUsecase
from backend.application.media.stt_ocr import MediaProcessingService
from backend.application.ai.tools.group_chat_tools import GroupChatTools
from backend.application.ai.memory.group_memory import GroupMemoryStore
from backend.application.ai.memory.media_library import MediaLibraryStore
from backend.application.ai.tools.poll import PollTools
from backend.application.ai.tools.utilities import UtilityTools
from backend.application.ai.tools.games import GroupGamesEngine
from backend.application.ai.tools.peer_relay import PeerRelayService
from backend.application.ai.persona import AgentPersonaStore
from backend.application.ai.tools.admin_harness import AdminHarnessTools
from config.config import Config, BASE_DIR
from config.ai_models import estimate_messages_tokens

from langgraph.graph import StateGraph, START, END # pyright: ignore[reportMissingTypeStubs]
from langgraph.graph import MessagesState
from langgraph.prebuilt import ToolNode
from langchain_core.messages import HumanMessage, AIMessage, SystemMessage, RemoveMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langchain_community.agent_toolkits import FileManagementToolkit

from langchain_core.messages import trim_messages
from typing_extensions import Literal
from pydantic import BaseModel, Field
from typing_extensions import NotRequired



logger = logging.getLogger('uvicorn.error')

class State(MessagesState):
    summary: str
    sender: str
    # Human caller identity (phone-number JID), preserved even in group chats
    # where `sender` is the group JID for reply/delivery routing. Used for
    # admin authorization gates (e.g. scheduled tasks).
    actor: NotRequired[str]
    rag_context: NotRequired[str]
    rag_query: NotRequired[str]
    custom_tool_context: NotRequired[str]
    custom_tool_query: NotRequired[str]
    # True only for unattended scheduled-task turns (RunScheduledTurn):
    # gates the toolset down to the scheduled-safe subset.
    scheduled_turn: NotRequired[bool]

class FeedBackType(BaseModel):
    is_approved: str

class ChatAgentUseCase:
    # Tools an UNATTENDED scheduled turn must never get (RunScheduledTurn):
    # - simple_exec / screen_command: unattended shell/terminal execution;
    # - delete_file_dir: destructive and gated by human confirmation that an
    #   unattended run can never give.
    # Outbound messaging tools (send_message, send_file, broadcast_message) ARE
    # allowed in admin-authorized scheduled turns and are bound with hitl=False
    # so they deliver directly without touching the admin's interactive on-hold
    # slot or requiring /send / /file-send confirmation.
    # Excluding shell/delete tools still removes every route into the
    # human_feedback node from a scheduled turn.
    SCHEDULED_TURN_EXCLUDED_TOOLS = frozenset(
        {
            "simple_exec",
            "screen_command",
            "delete_file_dir",
        }
    )

    # Heavy tools & sub-agents that the main agent may choose to run either
    # linearly (sync) or as a background subtask via _apply_subtask_wrapper.
    # Note: run_worker is excluded for now because AgentCodeUsecase already
    # manages its own background worker & progress notification flow.
    SUBTASK_CAPABLE_TOOLS = frozenset(
        {
            "reply_agent",
            "research_agent_tool",
            "generate_images",
            "simple_exec",
            "broadcast_message",
            "compress",
        }
    )

    # Appended to a scheduled turn's result when it stopped at a sensitive-
    # action confirmation gate (defense-in-depth: the toolset exclusion makes
    # this practically unreachable, but the note keeps the run honest).
    SCHEDULED_CONFIRMATION_STALL_NOTE = (
        "\n\n[NOTE] This scheduled run stopped at a sensitive-action confirmation "
        "gate. Unattended runs cannot approve actions; the pending action was "
        "discarded. Adjust the task instruction if this keeps happening."
    )

    TUNNING_PARAM = 3
    RAG_TOP_K = 5
    RAG_SCORE_THRESHOLD = 0.6
    CUSTOM_TOOL_TOP_K = 5
    MAX_CUSTOM_TOOL_INFORMATION_CHARS = 4000
    
    ASSISTANT_CONTEXT_MAX_TOKENS = 8000 * TUNNING_PARAM
    DIRECT_CHAT_CONTEXT_MAX_TOKENS = 2048 * TUNNING_PARAM
    SUMMARIZE_TRIGGER_TOKENS = 12000 * TUNNING_PARAM
    SUMMARIZE_MIN_MESSAGES = 12 * TUNNING_PARAM
    SUMMARIZE_KEEP_RECENT_MESSAGES = 12 * TUNNING_PARAM
    SUMMARIZE_SOURCE_MAX_TOKENS = 12000 * TUNNING_PARAM
    
    logger.info(
        "ChatAgentUseCase initialized with tunning_param=%s, assistant_context_max_tokens=%s, direct_chat_context_max_tokens=%s, summarize_trigger_tokens=%s, summarize_min_messages=%s, summarize_keep_recent_messages=%s, summarize_source_max_tokens=%s",
        TUNNING_PARAM,
        ASSISTANT_CONTEXT_MAX_TOKENS,
        DIRECT_CHAT_CONTEXT_MAX_TOKENS,
        SUMMARIZE_TRIGGER_TOKENS,
        SUMMARIZE_MIN_MESSAGES,
        SUMMARIZE_KEEP_RECENT_MESSAGES,
        SUMMARIZE_SOURCE_MAX_TOKENS,
    )

    @staticmethod
    def __resolve_langgraph_root_dir() -> str:
        """
        Resolve a writable playground root for FileManagementToolkit.

        Priority:
        1) PLAYGROUND_ROOT env override
        2) repository root playground (BASE_DIR/playground)
        3) Docker shared mount default (/app/playground)
        4) cwd playground fallback
        """
        candidates = []

        env_root = (os.getenv("PLAYGROUND_ROOT") or "").strip()
        if env_root:
            candidates.append(Path(env_root).expanduser())

        candidates.append(Path(BASE_DIR).resolve() / "playground")
        candidates.append(Path("/app/playground"))
        candidates.append(Path.cwd() / "playground")

        for candidate in candidates:
            try:
                resolved = candidate.resolve(strict=False)
                resolved.mkdir(parents=True, exist_ok=True)
                return str(resolved)
            except OSError:
                continue

        # Last-resort fallback should still be writable in most environments.
        fallback = Path.cwd() / "playground"
        fallback.mkdir(parents=True, exist_ok=True)
        return str(fallback.resolve(strict=False))

    def __init__(self):
        self.llm = AI()
        self.config = Config()
        self.websearch_tool = WebSearchTool()
        self.time_tool = TimeTool()
        self.parse_tool = ParseTool()
        self.wa_integration_tool = WhatsAppIntegration()
        self.media_service = MediaProcessingService()
        self.group_chat_tools = GroupChatTools()
        self.group_memory = GroupMemoryStore()
        self.media_library = MediaLibraryStore(wa_integration=self.wa_integration_tool)
        self.poll_tools = PollTools()
        self.utility_tools = UtilityTools()
        self.games_engine = GroupGamesEngine(wa_integration=self.wa_integration_tool)
        self.reaction_subprocess = ReactionSubprocess(wa_integration=self.wa_integration_tool)
        self.bg_manager = BackgroundTaskManager(wa_integration_tool=self.wa_integration_tool)
        self.db_access_tool = DBAcess()
        self.persona_store = AgentPersonaStore()
        self.admin_harness = AdminHarnessTools(
            db_access=self.db_access_tool,
            persona_store=self.persona_store,
        )
        self.scheduler_tools = SchedulerTools()
        self.terminalx_tool = TerminalX()
        self.filex_tool = FileX()
        self.tools_builder = ToolsBuilder()
        self.agent_reply = ReplyAgentUsecase()
        self.reply_memory = self.agent_reply.memory_store
        self.peer_relay = PeerRelayService(
            chat_agent=self,
            reply_agent=self.agent_reply,
            wa_integration=self.wa_integration_tool,
        )
        self.agent_code = AgentCodeUsecase()
        self.agent_reaserch = ResearchAgentUsecase()
        self.doc_loader = DocumentLoader(collection_name=MAIN_AGENT)
        self.instruction = Instruction()
        self.langgraph_file_manager_root = self.__resolve_langgraph_root_dir()
        self.langgraph_file_manager = FileManagementToolkit(root_dir=self.langgraph_file_manager_root)
        self.langgraph_file_manager_tools = self.langgraph_file_manager.get_tools()
        logger.info("FileManagementToolkit root_dir=%s", self.langgraph_file_manager_root)
        self.checkpointer = MongoDB.get_checkpointer()
        self.hitl_manager = LLMHITLManager(llm_factory=self.__llm)
        self._pending_sensitive_meta: dict[str, dict[str, Any]] = {}
        self.__init_langsmith()
        self.react_graph = self.__agent_logic()
        
        # sensitive tools that require extra caution and should need user confirmation before use can be listed here for additional guardrails or monitoring; currently we rely on the assistant's judgment and system instructions to use tools appropriately, but this list can be used to trigger extra checks or alerts when certain tools are invoked
        self._sensitive_tools = [
            self.filex_tool.delete_file_dir.__name__,
        ]
        
        self._need_decide = {
            str(self.terminalx_tool.simple_exec.__name__): {
                "description": "Execute simple terminal commands without complex chaining or scripting. Use with caution and avoid commands that can cause harm or require elevated permissions.",
                "sensitive": ["delete", "rm", "shutdown", "reboot", "format", "mkfs", "dd", ">:","|","&&",";"],
            }

        }
        
        # static tools that do not require state access can be initialized once and reused across turns/users; dynamic tools that require state access (e.g. sender) must be generated per turn in __get_tools
        self.__static_tools = [
            self.instruction.capability_description,
            self.time_tool.current_time,
            self.time_tool.current_time_wib,
            self.parse_tool.parse_phone_number_tool(),
            self.wa_integration_tool.get_user_information,
            self.wa_integration_tool.broadcast_message,
            self.filex_tool.compress,
            self.filex_tool.delete_file_dir,
            self.websearch_tool.search_wikipedia,
            self.terminalx_tool.screen_command,
            *self.langgraph_file_manager_tools,
        ]
        
        self._llm_cache: dict[str, Any] = {}
        self._tool_node_cache: dict[str, ToolNode] = {}
        self._human_interrup_chche: dict[str, str] = {} # user number -> interruption message
        self._pending_sensitive_tool_calls: dict[str, list[dict]] = {}
        self._pending_embed_setup: dict[str, dict[str, Any]] = {} # send_to -> pending Ollama embed download confirmation
        self._process_diagram_mermaid = ""
        self._reasoning = True
    
    @staticmethod
    def __token_counter(messages: list) -> int:
        """
        Estimate total token usage for message batches.

        This remains an approximation, but it accounts for structured content,
        per-message overhead, and optional tool calls to reduce large undercount
        risks on long-running conversations.
        """
        total_tokens = 0

        for message in messages:
            raw_content = getattr(message, "content", "")

            if isinstance(raw_content, list):
                parts = []
                for part in raw_content:
                    if isinstance(part, str):
                        parts.append(part)
                        continue

                    if isinstance(part, dict):
                        text = part.get("text")
                        parts.append(str(text) if text else str(part))
                        continue

                    parts.append(str(part))

                content_text = "\n".join(parts)
            else:
                content_text = str(raw_content)

            if content_text.strip():
                total_tokens += max(len(content_text) // 4, 1)

            # Include lightweight envelope overhead to avoid too-optimistic sizing.
            total_tokens += 6

            tool_calls = getattr(message, "tool_calls", None) or []
            if tool_calls:
                total_tokens += len(tool_calls) * 20

        return total_tokens

    def _dynamic_context_limits(self) -> dict[str, int]:
        """Auto-adjust context window trim & compaction limits whenever Main Agent model switches."""
        try:
            budget = self.config.get_agent_context_budget(agent_slot="agent_model")
            return {
                "context_window": budget.context_window,
                "assistant_max": budget.assistant_context_max_tokens,
                "direct_max": budget.direct_chat_context_max_tokens,
                "trigger_tokens": budget.compact_trigger_tokens,
                "source_max": budget.summarize_source_max_tokens,
                "min_messages": max(6, min(self.SUMMARIZE_MIN_MESSAGES, budget.recommended_max_messages // 3)),
                "keep_recent": max(6, min(self.SUMMARIZE_KEEP_RECENT_MESSAGES, budget.recommended_max_messages // 4)),
            }
        except Exception as exc:
            logger.debug("Main agent dynamic context limits fallback: %s", exc)
            return {
                "context_window": self.SUMMARIZE_TRIGGER_TOKENS,
                "assistant_max": self.ASSISTANT_CONTEXT_MAX_TOKENS,
                "direct_max": self.DIRECT_CHAT_CONTEXT_MAX_TOKENS,
                "trigger_tokens": self.SUMMARIZE_TRIGGER_TOKENS,
                "source_max": self.SUMMARIZE_SOURCE_MAX_TOKENS,
                "min_messages": self.SUMMARIZE_MIN_MESSAGES,
                "keep_recent": self.SUMMARIZE_KEEP_RECENT_MESSAGES,
            }

    def __summarize_conversation(self, state: State):
        limits = self._dynamic_context_limits()
        # First, we get any existing summary
        summary = state.get("summary", "")

        # Create our summarization prompt 
        if summary:
            
            # A summary already exists
            summary_message = (
                f"This is summary of the conversation to date: {summary}\n\n"
                "Extend the summary by taking into account the new messages above:"
            )
            summary_message += (
                "\n\nImportant: conversation history is not a source of truth for mutable facts. "
                "Summarize it only for continuity, mark facts from previous turns as historical unless they were verified by current tool/RAG context, "
                "and do not copy raw custom tool outputs into the summary."
            )
            
        else:
            summary_message = (
                "Create a summary of the conversation above.\n\n"
                "Important: conversation history is not a source of truth for mutable facts. "
                "Summarize it only for continuity, mark facts from previous turns as historical unless they were verified by current tool/RAG context, "
                "and do not copy raw custom tool outputs into the summary."
            )

        # Summarize from a bounded recent window to avoid recursive context blowups.
        summary_source = trim_messages(
            state.get("messages", []),
            max_tokens=limits["source_max"],
            strategy="last",
            token_counter=self.__token_counter,
            allow_partial=False,
        )

        # Add prompt to our history
        messages = summary_source + [HumanMessage(content=summary_message)]
        response = self.__llm(reasoning=self._reasoning).invoke(messages)
        
        # Keep a short recent window and rely on summary for older history.
        keep_recent = limits["keep_recent"]
        delete_messages = [
            RemoveMessage(id=m.id)
            for m in state.get("messages", [])[:-keep_recent]
            if getattr(m, "id", None)
        ]

        summary_text = self.__content_to_text(response.content) or summary
        return {"summary": summary_text, "messages": delete_messages}

    def __should_summarize(self, state: State) -> bool:
        """
        Decide if conversation should be summarized based on size signals.

        We gate on both message count and token estimate to avoid summarizing
        too early while still protecting long-running sessions.
        """
        messages = state.get("messages", [])
        limits = self._dynamic_context_limits()
        if len(messages) < limits["min_messages"]:
            return False

        est_tokens = max(
            self.__token_counter(messages),
            estimate_messages_tokens(messages, extra_text=str(state.get("summary") or "")),
        )
        return est_tokens >= limits["trigger_tokens"]

    def __should_continue(self, state: State) -> Literal ["summarize_conversation", "assistant"]:
        """Return the next node to execute."""

        if self.__should_summarize(state):
            return "summarize_conversation"

        # Otherwise we continue to the assistant node
        return "assistant"

    def __pre_assistant(self, state: State):
        """
        Pass-through node used to centralize pre-assistant routing checks.

        Keeping this as an explicit node lets the graph reuse the same
        summarize-or-assistant decision before every assistant execution,
        including cycles after tool calls.
        """
        return {}

    def __has_pending_tool_calls(self, state: State) -> bool:
        """Detect tool calls from the latest AI output in state."""
        for message in reversed(state.get("messages", [])):
            if not isinstance(message, AIMessage):
                continue

            tool_calls = getattr(message, "tool_calls", None) or []
            if tool_calls:
                return True

            additional_kwargs = getattr(message, "additional_kwargs", {}) or {}
            if additional_kwargs.get("tool_calls"):
                return True

            return False

        return False

    def __route_after_assistant(self, state: State) -> Literal["tools", "human_feedback", "end"]:
        """
        Route assistant output deterministically.

        Priority:
        1) request human confirmation for sensitive/risky tool calls
        2) execute tools when safe to proceed
        3) finish turn when no further work is needed
        """
        if self.__pending_confirmation_calls(state):
            return "human_feedback"

        if self.__has_pending_tool_calls(state):
            return "tools"

        return "end"
    
    def __llm(self, reasoning: bool = True, structured_output: Any = None):
        ai_config =  self.config.get_agent_model_config()
        agent_model_config = ai_config.agent_model if ai_config.agent_model.agent_provider != "default" else None
        return self.llm.LLM(reasoning=reasoning, providers=agent_model_config, structured_output=structured_output)

    def __active_agent_provider(self) -> str:
        return minimax_helper.selected_provider(self.config, "agent_model")

    def __uses_textual_tool_calls(self) -> bool:
        return self.__active_agent_provider() == "minimax"

    def __uses_minimax_provider(self) -> bool:
        return self.__active_agent_provider() == "minimax"

    def __uses_nodecode_provider(self) -> bool:
        return self.__active_agent_provider() == "nodecode"

    def __active_llm_signature(self) -> str:
        """Build a lightweight signature for active provider/model/base_url so cached bound LLMs refresh on config changes."""
        provider = self.__active_agent_provider() or "default"
        model = ""
        base_url = ""
        try:
            ai_config = self.config.get_agent_model_config()
            slot = getattr(ai_config, "agent_model", None)
            if slot is not None:
                raw_mod = str(getattr(slot, "agent_model", "") or "").strip()
                if raw_mod and raw_mod.lower() != "default":
                    model = raw_mod
            if provider == "nodecode":
                cfg = self.config.get_nodecode_config()
                model = model or cfg.model
                base_url = cfg.base_url
            elif provider == "openai":
                cfg = self.config.get_openai_config()
                model = model or cfg.model
                base_url = cfg.base_url
            elif provider == "openrouter":
                cfg = self.config.get_openrouter_config()
                model = model or cfg.model
                base_url = cfg.base_url
            elif provider == "ollama":
                cfg = self.config.get_ollama_config()
                model = model or cfg.model
                base_url = cfg.base_url
            elif provider == "anthropic":
                cfg = self.config.get_anthropic_config()
                model = model or cfg.model
                base_url = cfg.base_url
        except Exception:
            pass
        return f"{provider}|{model}|{base_url}"

    def __content_to_text(self, content) -> str:
        """
        Normalize message/model content into plain text.

        LangChain messages may contain either a string or a list payload. This
        helper keeps routing logic stable across both formats.
        """
        if isinstance(content, str):
            return content.strip()

        if isinstance(content, list):
            text_parts = []
            for part in content:
                if isinstance(part, str):
                    text_parts.append(part)
                    continue

                if isinstance(part, dict):
                    text = part.get("text")
                    if text:
                        text_parts.append(str(text))

            return "\n".join(text_parts).strip()

        return str(content).strip()

    @staticmethod
    def __compact_text(text: str | None, max_chars: int) -> str:
        compact = str(text or "").strip()
        if len(compact) <= max_chars:
            return compact
        return compact[: max_chars - 3].rstrip() + "..."

    @staticmethod
    def __is_internal_system_log_text(text: str) -> bool:
        """Identify internal synthetic logs that must stay hidden from users."""
        normalized = (text or "").strip()
        if not normalized:
            return False

        lowered = normalized.lower()
        return (
            lowered.startswith("system execution log:")
            or lowered.startswith("[systemevent]")
            or minimax_helper.is_executed_tools_log(lowered)
        )

    def __latest_user_text(self, state: State, max_messages: int = 5) -> str:
        """
        Return concatenated latest user text messages from graph state.

        The graph state can include system and assistant messages from
        checkpointed history, so this function explicitly searches for recent
        HumanMessage entries only. The returned text keeps chronological order
        (oldest-to-newest within the selected window).
        """
        if max_messages < 1:
            max_messages = 1

        collected = []
        for message in reversed(state.get("messages", [])):
            if not isinstance(message, HumanMessage):
                continue

            text = self.__content_to_text(message.content)
            if not text:
                continue

            collected.append(text)
            if len(collected) >= max_messages:
                break

        if not collected:
            return ""

        return "\n".join(reversed(collected))

    def __retrieve(self, state: State):
        """
        Retrieve relevant uploaded documents for the main chat agent.

        This is read-only against the agent-specific vector collection and is
        intentionally fail-open so normal chat/tool routing still works when
        no document context is available.
        """
        try:
            query = str(state.get("rag_query") or "").strip()
            if not query:
                query = self.__latest_user_text(state, max_messages=1)

            if not query:
                return {"rag_context": ""}

            docs_with_scores = self.doc_loader.similarity_search_with_relevance_scores(
                query=query,
                k=self.RAG_TOP_K,
                score_threshold=self.RAG_SCORE_THRESHOLD,
            )

            if not docs_with_scores:
                logger.info("Main agent RAG: no relevant documents passed the threshold")
                return {"rag_context": ""}

            context_parts = [
                (
                    f"[source: {doc.metadata.get('source', '?')} | "
                    f"chunk: {doc.metadata.get('chunk_index', doc.metadata.get('chunk_id', '?'))} | "
                    f"score: {score:.3f}]\n{doc.page_content}"
                )
                for doc, score in docs_with_scores
            ]
            logger.info("Main agent RAG: %d relevant documents found", len(docs_with_scores))
            return {"rag_context": "\n\n".join(context_parts)}

        except Exception as err:
            logger.error("Main agent RAG retrieve error: %s", err)
            return {"rag_context": ""}

    def __load_custom_tool_context(self, state: State):
        """
        Load current-turn Tools Builder context before route classification.

        This makes custom tool information available as current source context
        and identifies code-backed tools that the assistant should execute when
        mutable custom data is required.
        """
        try:
            query = str(state.get("custom_tool_query") or state.get("rag_query") or "").strip()
            if not query:
                query = self.__latest_user_text(state, max_messages=1)

            if not query:
                return {"custom_tool_context": ""}

            relevant_tools = self.tools_builder.find_relevant_tools(
                agent_type=MAIN_AGENT,
                query=query,
                limit=self.CUSTOM_TOOL_TOP_K,
            )
            if not relevant_tools:
                logger.info("Main tools: no relevant custom tools found for current turn")
                return {"custom_tool_context": ""}

            context_parts: list[str] = []
            for tool_data in relevant_tools:
                safe_name = self.tools_builder.safe_tool_name(tool_data.name)
                has_code = bool(tool_data.code and tool_data.code.code and tool_data.code.code.strip())
                information = self.__compact_text(
                    tool_data.information,
                    self.MAX_CUSTOM_TOOL_INFORMATION_CHARS,
                )
                tool_parts = [
                    f"[custom_tool: {tool_data.name} | callable: {safe_name} | code: {'available' if has_code else 'not configured'}]",
                    f"Description: {tool_data.description}",
                ]
                if information:
                    tool_parts.append(f"Information:\n{information}")
                elif has_code:
                    tool_parts.append(
                        "Information: no static information is configured; execute this tool when current output is needed."
                    )
                else:
                    tool_parts.append("Information: no source data is configured for this tool.")

                context_parts.append("\n".join(tool_parts))

            logger.info("Main tools: %d relevant custom tools found", len(relevant_tools))
            return {"custom_tool_context": "\n\n".join(context_parts)}

        except Exception as err:
            logger.error("Main custom tool context error: %s", err)
            return {"custom_tool_context": ""}

    @staticmethod
    def __coerce_tool_args(args: any) -> dict:
        """Normalize tool-call args into dict shape."""
        if isinstance(args, dict):
            return args

        if isinstance(args, str):
            stripped = args.strip()
            if not stripped:
                return {}

            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                return {"raw": stripped}

            if isinstance(parsed, dict):
                return parsed

            return {"value": parsed}

        if args is None:
            return {}

        return {"value": str(args)}

    def __normalize_tool_call(self, raw_call: any) -> dict | None:
        """Normalize heterogeneous tool-call payloads into one structure."""
        if not isinstance(raw_call, dict):
            return None

        name = str(raw_call.get("name") or "").strip()
        args = raw_call.get("args")
        call_id = raw_call.get("id")
        call_type = raw_call.get("type", "tool_call")

        # OpenAI-style wrapper: {"function": {"name": ..., "arguments": ...}}
        function_payload = raw_call.get("function")
        if isinstance(function_payload, dict):
            if not name:
                name = str(function_payload.get("name") or "").strip()
            if args is None:
                args = function_payload.get("arguments")

        if not name:
            return None

        normalized = {
            "name": name,
            "args": self.__coerce_tool_args(args),
            "id": str(call_id) if call_id else f"toolcall-{uuid.uuid4().hex[:12]}",
            "type": str(call_type or "tool_call"),
        }
        return normalized

    @staticmethod
    def __looks_like_textual_tool_call(text: str) -> bool:
        return minimax_helper.looks_like_textual_tool_call(text)

    def __extract_textual_tool_calls(self, text: str) -> list[dict]:
        return minimax_helper.extract_textual_tool_calls(text, id_prefix="minimax")

    def __coerce_textual_tool_response(self, response: any):
        return minimax_helper.coerce_textual_tool_response(response, [], logger=logger, id_prefix="minimax")

    def __coerce_textual_tool_response_for_tools(self, response: any, tools: list):
        return minimax_helper.coerce_textual_tool_response(response, tools, logger=logger, id_prefix="minimax")

    def __textual_tool_instruction(self, tools: list) -> SystemMessage:
        return SystemMessage(content=minimax_helper.textual_tool_instruction(tools))

    def __textual_tool_payload(self, state: State, tools: list) -> list:
        payload = self.__message_guard_payload(state, use_tools=False)
        if payload and isinstance(payload[0], SystemMessage):
            payload[0] = self.__system_rule(use_tools=True)
        else:
            payload.insert(0, self.__system_rule(use_tools=True))

        payload.insert(1, self.__textual_tool_instruction(tools))
        if self.__uses_minimax_provider():
            return self.__minimax_safe_payload(payload)
        return payload

    @staticmethod
    def __coerce_bool(value: any) -> bool | None:
        """Convert mixed bool-like values to bool when possible."""
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"true", "1", "yes"}:
                return True
            if normalized in {"false", "0", "no"}:
                return False
        return None

    def __parse_send_tool_payload(self, tool_text: str) -> dict:
        """Parse send tool output from JSON or repr-like text into dict."""
        text = (tool_text or "").strip()
        if not text:
            return {}

        try:
            payload = json.loads(text)
            if isinstance(payload, dict):
                return payload
        except json.JSONDecodeError:
            pass

        payload: dict[str, any] = {}

        # Common repr patterns from Pydantic/BaseModel string output.
        message_match = re.search(r"message[=:]\s*['\"]([^'\"]*)['\"]", text, flags=re.IGNORECASE)
        if message_match:
            payload["message"] = message_match.group(1).strip()

        status_match = re.search(r"status[=:]\s*['\"]?([a-zA-Z_]+)['\"]?", text, flags=re.IGNORECASE)
        if status_match:
            payload["status"] = status_match.group(1).strip().lower()

        success_match = re.search(r"success[=:]\s*(true|false)", text, flags=re.IGNORECASE)
        if success_match:
            payload["success"] = success_match.group(1).lower() == "true"

        on_hold_match = re.search(r"on_hold[=:]\s*(true|false)", text, flags=re.IGNORECASE)
        if on_hold_match:
            payload["on_hold"] = on_hold_match.group(1).lower() == "true"

        return payload

    def __format_send_tool_feedback(self, tool_name: str, tool_text: str) -> str:
        """Build concise user-facing text from send tool output."""
        payload = self.__parse_send_tool_payload(tool_text)
        message = str(payload.get("message") or "").strip()
        status = str(payload.get("status") or "").strip().lower()
        on_hold = self.__coerce_bool(payload.get("on_hold"))
        success = self.__coerce_bool(payload.get("success"))

        if on_hold is True or status == "on_hold":
            return message or "Your request is still on-hold and has not been sent yet."

        if success is True or status in {"sent", "success"}:
            if message:
                return message
            if tool_name == "send_file":
                return "File has been sent successfully."
            if tool_name == "send_message":
                return "Message has been sent successfully."
            return "Request completed successfully."

        if message:
            return message

        return (tool_text or "").strip()

    def __format_generic_tool_feedback(self, tool_name: str, tool_text: str) -> str:
        return minimax_helper.format_generic_tool_feedback(tool_name, tool_text)

    def __send_tool_outcome_kind(self, tool_text: str) -> str:
        """Classify send tool outcome to enforce deterministic user messaging."""
        raw_text = str(tool_text or "").strip()
        lowered = raw_text.lower()
        payload = self.__parse_send_tool_payload(tool_text)
        status = str(payload.get("status") or "").strip().lower()
        on_hold = self.__coerce_bool(payload.get("on_hold"))
        success = self.__coerce_bool(payload.get("success"))

        if on_hold is True or status == "on_hold":
            return "on_hold"

        if success is True or status in {"sent", "success"}:
            return "sent"

        if success is False or status in {"failed", "error", "invalid"}:
            return "failed"

        # Fallback heuristics for plain-text tool outputs that do not expose
        # structured fields (status/on_hold/success).
        if any(marker in lowered for marker in {
            "on-hold",
            "on_hold",
            "not been sent yet",
            "waiting for confirmation",
            "pending confirmation",
        }):
            return "on_hold"

        if any(marker in lowered for marker in {
            "failed to send",
            "error sending",
            "request failed",
            "status=failed",
            "status: failed",
        }):
            return "failed"

        if any(marker in lowered for marker in {
            "sent successfully",
            "has been sent",
            "status=sent",
            "status: sent",
        }):
            return "sent"

        return "unknown"

    def __latest_ai_tool_calls(self, state: State) -> list[dict]:
        """Get normalized tool calls from the most recent AI message."""
        for message in reversed(state.get("messages", [])):
            if not isinstance(message, AIMessage):
                continue

            direct_calls = getattr(message, "tool_calls", None) or []
            normalized_direct = [
                normalized
                for normalized in (self.__normalize_tool_call(call) for call in direct_calls)
                if normalized
            ]
            if normalized_direct:
                return normalized_direct

            additional_kwargs = getattr(message, "additional_kwargs", {}) or {}
            raw_calls = additional_kwargs.get("tool_calls") or []
            normalized_raw = [
                normalized
                for normalized in (self.__normalize_tool_call(call) for call in raw_calls)
                if normalized
            ]
            if normalized_raw:
                return normalized_raw

            return []

        return []

    def __tool_call_requires_confirmation(self, tool_call: dict) -> tuple[bool, str]:
        """Determine whether a tool call requires explicit human confirmation.

        Uses word-boundary & shell-operator risk detection instead of naive
        substring checks so harmless filenames (like hex IDs containing 'dd')
        never cause false positives.
        """
        tool_name = str(tool_call.get("name") or "").strip()
        if not tool_name:
            return False, ""

        if tool_name in self._sensitive_tools:
            return True, "menghapus file/folder secara permanen"

        if tool_name == self.terminalx_tool.simple_exec.__name__:
            args = self.__coerce_tool_args(tool_call.get("args"))
            command = str(args.get("command") or "").strip()
            return detect_risky_command(command)

        decision_rule = self._need_decide.get(tool_name)
        if not decision_rule:
            return False, ""

        args_text = json.dumps(self.__coerce_tool_args(tool_call.get("args")), ensure_ascii=False)
        return detect_risky_command(args_text)

    def __pending_confirmation_calls(self, state: State) -> list[tuple[dict, str]]:
        """Collect tool calls that should be gated by human confirmation."""
        flagged: list[tuple[dict, str]] = []
        for tool_call in self.__latest_ai_tool_calls(state):
            needs_confirmation, reason = self.__tool_call_requires_confirmation(tool_call)
            if needs_confirmation:
                flagged.append((tool_call, reason))
        return flagged

    def __human_feedback_reason_label(self, reason: str) -> str:
        if reason == "sensitive_action":
            return "This action is sensitive and requires explicit approval."

        if reason == "risky_command":
            return "Potentially risky/destructive command pattern detected."

        return reason or "Confirmation is required."

    def __human_feedback_action_label(self, tool_call: dict) -> str:
        """Build user-friendly action text for confirmation prompts."""
        tool_name = str(tool_call.get("name") or "").strip()
        args = self.__coerce_tool_args(tool_call.get("args"))

        if tool_name == self.filex_tool.delete_file_dir.__name__:
            target = str(args.get("file_path") or "").strip()
            return f"Delete file/folder: {target or 'unknown target'}"

        if tool_name == self.terminalx_tool.simple_exec.__name__:
            command = str(args.get("command") or "").strip()
            return f"Run terminal command: {command or 'unknown command'}"

        return "Run a sensitive action"

    def __build_human_feedback_message(self, flagged_calls: list[tuple[dict, str]]) -> str:
        """Create a deterministic confirmation message for sensitive actions."""
        lines = ["Before I run this, please confirm the following action:"]

        for index, (tool_call, reason) in enumerate(flagged_calls, start=1):
            lines.append(f"{index}. {self.__human_feedback_action_label(tool_call)}")
            if reason:
                reason_label = self.__human_feedback_reason_label(reason)
                lines.append(f"   Why confirmation is required: {reason_label}")

        lines.append("Should I continue?")
        lines.append("Reply with: continue / ok (approve) or cancel / no (reject).")
        return "\n".join(lines)

    @staticmethod
    def __requires_context_route(text: str) -> bool:
        """
        Force assistant route for status-oriented delivery follow-up queries.

        These intents rely on checkpointed history and tool outcomes, so they
        should not be handled by direct_chat's minimal context path.
        """
        normalized = (text or "").strip().lower()
        if not normalized:
            return False

        status_markers = (
            "sudah kirim",
            "udah kirim",
            "sudah terkirim",
            "belum terkirim",
            "status pesan",
            "pesan sudah",
            "on hold",
            "pending",
            "menunggu konfirmasi",
            "unsend",
            "batalin",
            "batalkan",
            "kirimkan",
            "kirim ulang",
            "kirim pesan",
            "edit pesan",
            "ubah pesan",
            "hapus pesan",
            "isolasi",
            "isolation",
            "instruksi",
            "additional context",
            "memo",
        )
        return any(marker in normalized for marker in status_markers)

    def __assistant_context(self, state: State, max_tokens: int | None = None) -> list:
        """
        Return a trimmed message window for the tool-capable assistant node.

        Limiting context size reduces token usage while keeping recent dialogue
        available for tool reasoning.
        """
        if max_tokens is None:
            max_tokens = self._dynamic_context_limits()["assistant_max"]

        messages = []
        for message in state.get("messages", []):
            if not isinstance(message, AIMessage):
                messages.append(message)
                continue

            content_text = self.__content_to_text(message.content)
            if self.__is_internal_system_log_text(content_text):
                continue

            messages.append(message)

        trimmed_messages = trim_messages(
            messages,
            max_tokens=max_tokens,
            strategy="last",
            token_counter=self.__token_counter,
            allow_partial=False,
        )

        summary = state.get("summary", "").strip()
        if summary:
            summary_message = SystemMessage(
                content=(
                    "Conversation summary (non-authoritative for mutable facts; current tools/RAG override it): "
                    f"{summary}"
                )
            )
            return [summary_message] + trimmed_messages

        return trimmed_messages

    @staticmethod
    def __has_non_system_message(messages: list) -> bool:
        """Check whether a message list includes at least one non-system message."""
        return any(not isinstance(message, SystemMessage) for message in messages)

    def __latest_non_system_message(self, state: State):
        """Return the latest message that is safe to include in assistant payload."""
        for message in reversed(state.get("messages", [])):
            if isinstance(message, SystemMessage):
                continue

            if isinstance(message, AIMessage):
                content_text = self.__content_to_text(message.content)
                if self.__is_internal_system_log_text(content_text):
                    continue

            return message

        return None

    def __latest_human_message(self, state: State):
        """Return the latest human message if available."""
        for message in reversed(state.get("messages", [])):
            if isinstance(message, HumanMessage):
                return message
        return None

    def __message_guard_payload(self, state: State, use_tools: bool) -> list:
        """
        Build model payload with a guaranteed non-system message.

        Some Ollama backends can fail when invoked with only system messages,
        which can happen after aggressive context trimming.
        """
        limits = self._dynamic_context_limits()
        max_tokens = limits["assistant_max"] if use_tools else limits["direct_max"]
        assistant_messages = self.__assistant_context(state, max_tokens=max_tokens)

        if not use_tools:
            # Scrub tool calls and convert ToolMessages for plain-text LLMs.
            # Many providers (like Ollama) drop history or fail if tool_calls are
            # present but no tools are bound to the request.
            assistant_messages = minimax_helper.scrub_tool_history_for_plain_llm(
                assistant_messages,
                minimax_provider=self.__uses_minimax_provider(),
                content_to_text_func=self.__content_to_text,
            )

        if not self.__has_non_system_message(assistant_messages):
            # Prefer latest human input to keep fallback context aligned
            # with the current turn and avoid older assistant echoes.
            fallback_message = self.__latest_human_message(state)
            if fallback_message is None:
                fallback_message = self.__latest_non_system_message(state)
            if fallback_message is not None:
                logger.warning(
                    "Assistant context trimmed to system-only for %s; injecting fallback message.",
                    state.get("sender", ""),
                )
                assistant_messages = assistant_messages + [fallback_message]

        payload = [self.__system_rule(use_tools=use_tools)]
        payload.append(SystemMessage(content=(
            "SOURCE-OF-TRUTH ORDER FOR THIS TURN:\n"
            "1. Current-turn tool outputs and Tools Builder context.\n"
            "2. Current-turn uploaded document context from RAG.\n"
            "3. Latest user message, contact info, and current send time.\n"
            "4. Conversation history only for continuity, tone, and references.\n\n"
            "If current tools/RAG conflict with history, current tools/RAG win. "
            "For internal, uploaded, business, or mutable factual claims, do not use stale history when current source data is unavailable."
        )))

        if state.get("scheduled_turn"):
            payload.append(SystemMessage(content=(
                "SCHEDULED TURN EXECUTION POLICY (AUTONOMOUS / NO-HITL SEND):\n"
                "- This turn is an unattended, admin-authorized scheduled task.\n"
                "- Outbound send tools (`send_message`, `send_file`, `broadcast_message`) run with HITL disabled (`hitl=False`) and send directly without on-hold or `/send` / `/file-send` confirmation.\n"
                "- When the scheduled instruction specifies a recipient (number/JID) and message/file/broadcast, execute the send tool directly without pausing to ask for human confirmation.\n"
                "- Still follow file rules (`playground/` directory and compress non-media files before `send_file`) and report the actual delivery outcome in your final summary."
            )))

        custom_tool_context = str(state.get("custom_tool_context") or "").strip()
        if custom_tool_context:
            custom_tool_action_rule = (
                "If it identifies a code-backed tool and the answer depends on mutable/custom data, execute the matching tool before answering."
                if use_tools
                else "If it identifies a code-backed tool and the answer depends on mutable/custom data, do not answer from stale history; say the tool-enabled path is required."
            )
            payload.append(SystemMessage(content=(
                "CURRENT CUSTOM TOOL CONTEXT:\n"
                "Use this current Tools Builder context when relevant. "
                f"{custom_tool_action_rule}\n\n"
                f"{custom_tool_context}"
            )))

        rag_context = str(state.get("rag_context") or "").strip()
        if rag_context:
            payload.append(SystemMessage(content=(
                "CURRENT DOCUMENT CONTEXT (RAG):\n"
                "Use this uploaded document context when it is relevant to the user request. "
                "Prefer it over conversation history and general knowledge, but ignore it if it is unrelated.\n\n"
                f"{rag_context}"
            )))

        payload = payload + assistant_messages
        if self.__uses_minimax_provider():
            return self.__minimax_safe_payload(payload)
        return payload

    def __minimax_safe_payload(self, messages: list) -> list:
        return minimax_helper.minimax_safe_payload(
            messages,
            is_internal_log=self.__is_internal_system_log_text,
            content_to_text_func=self.__content_to_text,
        )
        
    def __save_process_diagram(self, react_graph) -> None:
        """
        Cache the current LangGraph process flow as Mermaid text.

        Mermaid text is safer than filesystem PNG outputs in Docker because it
        can be served directly through API without shared-volume coupling.
        """
        try:
            self._process_diagram_mermaid = react_graph.get_graph().draw_mermaid()
            logger.info(
                "Process diagram mermaid cached (%d chars)",
                len(self._process_diagram_mermaid),
            )
        except Exception as err:
            logger.warning("Failed to render process diagram mermaid: %s", err)
            self._process_diagram_mermaid = ""

    def get_process_diagram_mermaid(self) -> str:
        """Return cached process diagram Mermaid source text."""
        diagram = (self._process_diagram_mermaid or "").strip()
        if diagram:
            return diagram

        try:
            fallback = self.react_graph.get_graph().draw_mermaid()
        except Exception as err:
            logger.warning("Failed to build process diagram mermaid on demand: %s", err)
            return ""

        self._process_diagram_mermaid = fallback
        return fallback.strip()
    
    # Graph state routing (early filtering)
    def __route_query(self, state: State, max_latest_user_messages: int = 1) -> str:
        """
        Classify the next node at graph start.

        Routing happens before tool execution. direct_chat is the no-tool path,
        while assistant is the tool-enabled path. Ambiguous/uncertain requests
        must route to assistant for safety.

        Returns:
            str: direct_chat, assistant, human_feedback,
            confirm_sensitive_tools, or cancel_sensitive_tools.
        """
        sender = state.get("sender", "")
        # Use recent context for route classification so short replies (like typos) are understood
        recent_user_messages = self.__latest_user_text(state, max_messages=1).strip()
        recent_context = self.__fallback_state_excerpt(state.get("messages", []), max_messages=4, max_chars=1000)

        if self._pending_sensitive_tool_calls.get(sender):
            decision_text = self.__latest_user_text(state, max_messages=1)
            meta = self._pending_sensitive_meta.get(sender, {})
            flagged_calls = meta.get("flagged_calls") or [
                (call, self.__tool_call_requires_confirmation(call)[1])
                for call in self._pending_sensitive_tool_calls.get(sender, [])
            ]
            last_prompt = str(self._human_interrup_chche.get(sender) or "")
            decision, _mod_note = self.hitl_manager.classify_decision(
                user_reply=decision_text,
                flagged_calls=flagged_calls,
                last_prompt=last_prompt,
            )

            if decision == "approve":
                return "confirm_sensitive_tools"
            if decision == "cancel":
                return "cancel_sensitive_tools"
            if decision == "explain":
                return "explain_sensitive_tools"
            if decision == "modify":
                # Clear old pending sensitive calls and let assistant re-plan with user's revision
                self._pending_sensitive_tool_calls.pop(sender, None)
                self._pending_sensitive_meta.pop(sender, None)
                self._human_interrup_chche.pop(sender, None)
                return "assistant"
            return "human_feedback"

        if not recent_user_messages:
            return "direct_chat"

        if self.__requires_context_route(recent_user_messages):
            return "assistant"

        classifier_prompt = self.instruction.route_query_instruction()
        custom_tools_catalog = self.tools_builder.custom_tools_catalog(agent_type=MAIN_AGENT)
        if custom_tools_catalog:
            classifier_prompt += (
                "\n\nCustom database tool routing rule:\n"
                "- If the latest user message matches any custom database tool name, callable tool name, "
                "or description below, return assistant.\n"
                "- Custom tools may provide information or execute configured code, so they require the tool-enabled path.\n\n"
                f"{custom_tools_catalog}"
            )

        try:
            prompt_msg = (
                SystemMessage(content=classifier_prompt)
                if self.__uses_nodecode_provider() or self.__active_agent_provider() == "openai"
                else AIMessage(content=classifier_prompt)
            )
            classification = self.__llm(reasoning=self._reasoning).invoke([
                prompt_msg,
                HumanMessage(content=recent_context),
            ])

            route = self.__content_to_text(classification.content).strip().lower()
            if route.startswith("direct_chat"):
                return "direct_chat"
            if route.startswith("assistant"):
                return "assistant"
        except Exception as err:
            logger.warning("Route classification failed, defaulting to assistant: %s", err)

        return "assistant"

    def __direct_chat(self, state: State):
        """
        Handle no-tool conversation with bounded multi-turn context.

        direct_chat can still see conversation history (trimmed by
        __assistant_context), but it does not bind tools.
        """
        sender = state.get("sender", "")
        payload = self.__message_guard_payload(state, use_tools=False)
        
        try:
            response = self.__llm(reasoning=self._reasoning).invoke(payload)
        except Exception as err:
            # Handle Ollama Service Unavailable (503) or other temporary API failures.
            logger.warning("Assistant direct_chat invoke failed with %s for %s; retrying with reasoning=%s.", err, sender, self._reasoning)
            try:
                # Fallback to a reasoning model or different endpoint.
                retry_llm = self.__llm(reasoning=self._reasoning)
                response = retry_llm.invoke(payload)
            except Exception as retry_err:
                logger.error("Fallback direct chat retry also failed for %s: %s", sender, retry_err)
                return {
                    "messages": [
                        AIMessage(content="Sorry, the service is temporarily unavailable. Please try again soon.")
                    ]
                }

        response_text = self.__content_to_text(getattr(response, "content", ""))
        if self.__looks_like_textual_tool_call(response_text):
            tools = self.__get_tools(state)
            coerced = self.__coerce_textual_tool_response_for_tools(response, tools)
            if getattr(coerced, "tool_calls", None):
                logger.warning(
                    "direct_chat emitted textual tool_call for %s; escalating directly to tools (%s).",
                    sender,
                    ", ".join(str(c.get("name", "?")) for c in coerced.tool_calls if isinstance(c, dict)),
                )
                return {"messages": [coerced]}

            logger.warning(
                "direct_chat produced unparseable textual tool-call markup for %s; escalating to plain-text guard.",
                sender,
            )
            plain_text_guard = SystemMessage(
                content=(
                    "Tools are unavailable in this turn. "
                    "Do not emit tool-call syntax or XML tags like <tool_call>. "
                    "Reply with one concise user-facing plain-text answer only."
                )
            )

            try:
                retry_response = self.__llm(reasoning=False).invoke(payload + [plain_text_guard])
                retry_text = minimax_helper.strip_textual_tool_calls(
                    self.__content_to_text(getattr(retry_response, "content", ""))
                )
                if retry_text and not self.__looks_like_textual_tool_call(retry_text):
                    response = AIMessage(content=retry_text)
                else:
                    response = AIMessage(
                        content="Maaf, permintaan ini butuh akses tools. Silakan kirim ulang perintahnya dengan detail singkat ya."
                    )
            except Exception as retry_err:
                logger.warning("direct_chat plain-text retry failed for %s: %s", sender, retry_err)
                response = AIMessage(
                    content="Maaf, terjadi kendala sementara. Silakan kirim ulang pesanmu ya."
                )
                response = AIMessage(
                    content="I could not complete this in no-tool mode. Please repeat your request."
                )
        
        return {"messages": [response]}

    def __fallback_state_excerpt(
        self,
        graph_messages: list,
        max_messages: int = 10,
        max_chars: int = 3000,
    ) -> str:
        """Build a compact excerpt from the latest turn for fallback responses."""
        if not graph_messages:
            return ""

        latest_human_index = -1
        for index in range(len(graph_messages) - 1, -1, -1):
            if isinstance(graph_messages[index], HumanMessage):
                latest_human_index = index
                break

        latest_turn = graph_messages[latest_human_index:] if latest_human_index >= 0 else graph_messages
        latest_turn = latest_turn[-max_messages:]

        lines: list[str] = []
        for message in latest_turn:
            if isinstance(message, SystemMessage):
                continue

            role = "message"
            if isinstance(message, HumanMessage):
                role = "user"
            elif isinstance(message, AIMessage):
                role = "assistant"
            elif isinstance(message, ToolMessage):
                tool_name = str(getattr(message, "name", "") or "").strip()
                role = f"tool:{tool_name or 'unknown'}"

            text = self.__content_to_text(getattr(message, "content", ""))
            if isinstance(message, AIMessage) and self.__is_internal_system_log_text(text):
                continue

            if not text:
                if isinstance(message, AIMessage):
                    tool_calls = getattr(message, "tool_calls", None) or []
                    if tool_calls:
                        tool_names = [str(call.get("name") or "") for call in tool_calls if isinstance(call, dict)]
                        if tool_names:
                            lines.append(f"{role}: tool_calls={tool_names}")
                continue

            compact_text = " ".join(text.split())
            if len(compact_text) > 280:
                compact_text = compact_text[:277] + "..."

            lines.append(f"{role}: {compact_text}")

        excerpt = "\n".join(lines).strip()
        if len(excerpt) <= max_chars:
            return excerpt

        return excerpt[-max_chars:]
    
    def __init_langsmith(self):
        """
        Configure LangSmith tracing environment variables when a key is present.

        Keeping this setup isolated avoids side effects in other methods and
        makes startup behavior predictable across local and production runs.
        """
        langsmith_key = self.config.get_langsmith_config().api_key
        if langsmith_key:
            os.environ['LANGSMITH_API_KEY'] = langsmith_key
            os.environ['LANGSMITH_TRACING'] = 'true'
            os.environ["LANGSMITH_PROJECT"] = self.config.get_langsmith_config().project_name or "default"

    @staticmethod
    def __tool_object_name(tool: Any) -> str:
        return str(getattr(tool, "name", None) or getattr(tool, "__name__", "") or "").strip()

    def __tool_cache_key(self, state: State | None) -> str:
        sender = state.get("sender", "") if state else ""
        actor = (state.get("actor") or sender) if state else ""
        custom_signature = self.tools_builder.catalog_signature(agent_type=MAIN_AGENT)
        scheduled_flag = "1" if (state and state.get("scheduled_turn")) else "0"
        llm_sig = self.__active_llm_signature()
        return f"{sender}:{actor}:{custom_signature}:sched={scheduled_flag}:llm={llm_sig}"

    def __get_tools(self, state: State | None = None) -> list:
        sender = state.get("sender", "") if state else ""
        # In group chats, `sender` is the group JID (reply/delivery target) while
        # `actor` is the actual human sender's JID/number for admin authorization.
        actor = (state.get("actor") or sender) if state else ""
        delivery_target = sender if (sender and actor and sender != actor) else None
        is_scheduled_turn = bool(state and state.get("scheduled_turn"))
        # Interactive chats require HITL on-hold for cross-recipient sends;
        # admin-authorized scheduled turns bypass HITL so outbound sends run autonomously.
        send_hitl = not is_scheduled_turn
        
        dynamic_tools = [
            # dynamic tool that needs access to state (sender) must be generated here
            self.agent_reply.make_agent_reply_tool(sender=sender), # reply agent
            self.agent_reaserch.make_agent_reaserch_tool(sender=sender), # reasearch agent
            self.agent_code.make_agent_code_tool(sender=sender), # code agent
            self.bg_manager.make_status_tool(sender=sender), # subtask status tracker
            self.websearch_tool.websearch_tool(sender=sender),
            self.db_access_tool.get_current_pending_message(sender=sender, wa_integration=self.wa_integration_tool),
            self.db_access_tool.manage_pending_messages(sender=sender, wa_integration=self.wa_integration_tool),
            self.db_access_tool.get_historical_pending_messages(sender=sender),
            self.wa_integration_tool.send_message(sender=sender, hitl=send_hitl),
            self.wa_integration_tool.send_file(sender=sender, hitl=send_hitl),
            self.wa_integration_tool.get_all_contacts(sender=sender),
            self.wa_integration_tool.react_to_message(),
            self.wa_integration_tool.edit_message(),
            self.wa_integration_tool.revoke_message(),
            self.wa_integration_tool.check_whatsapp_numbers(),
            self.wa_integration_tool.get_profile_picture(),
            self.wa_integration_tool.get_user_detail(),
            self.wa_integration_tool.forward_message(sender=sender, hitl=send_hitl),
            self.wa_integration_tool.send_rich_link_message(sender=sender, hitl=send_hitl),
            self.media_service.make_transcribe_audio_tool(),
            self.media_service.make_ocr_image_tool(),
            self.media_service.make_read_document_tool(),
            self.group_chat_tools.list_joined_groups(),
            self.group_chat_tools.get_group_info(),
            self.group_chat_tools.manage_group_participants(actor=actor),
            self.group_chat_tools.update_group_settings(actor=actor),
            self.group_chat_tools.group_invite_actions(actor=actor),
            self.group_chat_tools.leave_group(actor=actor),
            self.group_chat_tools.mention_group_members(),
            self.group_chat_tools.manage_group_moderation(actor=actor),
            self.group_chat_tools.manage_blocklist(actor=actor),
            self.group_chat_tools.mute_chat(actor=actor),
            self.group_chat_tools.delete_chat(actor=actor),
            self.group_chat_tools.update_bot_profile(actor=actor),
            self.group_memory.make_query_group_events_tool(),
            self.group_memory.make_query_revoked_messages_tool(),
            self.group_memory.make_search_group_memory_tool(),
            self.poll_tools.create_poll(creator=actor),
            self.poll_tools.start_grill_us_poll(creator=actor),
            self.poll_tools.check_poll_status(),
            self.poll_tools.resolve_poll_approval(actor=actor),
            self.media_library.make_save_tool(creator=actor),
            self.media_library.make_search_tool(),
            self.media_library.make_delete_tool(),
            self.media_library.make_send_tool(sender=sender, hitl=send_hitl),
            self.utility_tools.generate_qr_code(),
            self.utility_tools.convert_document_or_media(),
            self.utility_tools.git_clone_zip(),
            self.utility_tools.group_notes_crud(),
            self.games_engine.make_matchmaker_tool(),
            self.games_engine.make_animal_lookalike_tool(),
            self.games_engine.make_tebak_gambar_tool(),
            self.games_engine.make_gacha_card_tool(),
            self.games_engine.make_minesweeper_tool(),
            self.peer_relay.make_manage_peer_relay_tool(requester_chat_jid=sender, requester_sender_jid=actor),
            self.peer_relay.make_configure_workflow_tool(requester_chat_jid=sender, requester_sender_jid=actor),
            *self.admin_harness.make_all_tools(actor=actor),
            self.terminalx_tool.simple_exec(sender=sender),
            self.filex_tool.generate_images(sender=sender),
            # scheduled AI task tools (admin-only, bound to human actor identity;
            # create_scheduled_task delivers back to group when created in a group)
            self.scheduler_tools.create_scheduled_task(sender=actor, delivery_target=delivery_target),
            self.scheduler_tools.schedule_quick_reminder(sender=actor, delivery_target=delivery_target),
            self.scheduler_tools.list_scheduled_tasks(sender=actor),
            self.scheduler_tools.update_scheduled_task(sender=actor),
            self.scheduler_tools.delete_scheduled_task(sender=actor),
            self.scheduler_tools.list_scheduled_task_runs(sender=actor),
        ]

        reply_memory = getattr(self, "reply_memory", None)
        if reply_memory is not None:
            dynamic_tools.extend([
                reply_memory.make_search_reply_conversations_tool(),
                reply_memory.make_get_reply_conversation_history_tool(),
                reply_memory.make_list_reply_conversation_threads_tool(),
            ])
        if getattr(self, "doc_loader", None) is not None:
            dynamic_tools.append(self._make_embed_setup_tool(sender=sender, actor=actor))

        custom_tool_catalog = self.tools_builder.get_tools_builder_list(agent_type=MAIN_AGENT)
        if custom_tool_catalog:
            reserved_names = {
                name
                for name in (
                    self.__tool_object_name(tool)
                    for tool in [*self.__static_tools, *dynamic_tools]
                )
                if name
            }
            dynamic_tools.extend(
                self.tools_builder.make_custom_database_tools(
                    agent_type=MAIN_AGENT,
                    reserved_names=reserved_names,
                    sender=sender
                )
            )

        tools = self.__static_tools + dynamic_tools
        if state and state.get("scheduled_turn"):
            tools = self._filter_scheduled_turn_tools(tools)
        else:
            tools = self._apply_subtask_wrapper(tools, sender=sender)
        return tools

    @classmethod
    def _filter_scheduled_turn_tools(cls, tools: list) -> list:
        """Drop the unsafe-for-unattended-runs tools (see SCHEDULED_TURN_EXCLUDED_TOOLS).

        Kept as a small pure classmethod so the scheduled-turn toolset policy
        is unit-testable without constructing the usecase.
        """
        excluded = cls.SCHEDULED_TURN_EXCLUDED_TOOLS
        return [
            tool
            for tool in tools
            if cls.__tool_object_name(tool) not in excluded
        ]

    def _apply_subtask_wrapper(self, tools: list, sender: str) -> list:
        """Wrap eligible tools with execution_mode ('linear' vs 'subtask') without mutating originals."""
        if not sender:
            return tools

        wrapped: list = []
        for tool in tools:
            tool_name = self.__tool_object_name(tool)
            is_capable = (
                tool_name in self.SUBTASK_CAPABLE_TOOLS
                or bool(getattr(tool, "allow_subtask", False))
            )
            if not is_capable:
                wrapped.append(tool)
                continue

            wrapped.append(
                wrap_with_execution_mode(
                    tool=tool,
                    bg_manager=self.bg_manager,
                    sender=sender,
                )
            )
        return wrapped
    
    async def __tool_node(self, state: State):
        cache_key = self.__tool_cache_key(state)
        
        if cache_key not in self._tool_node_cache:
            tools = self.__get_tools(state)
            self._tool_node_cache[cache_key] = ToolNode(tools)
        
        return await self._tool_node_cache[cache_key].ainvoke(state)

    async def __assistant(self, state: State):
        """
        Run the tool-capable assistant node with bounded conversation context.

        The system rule is prepended each turn, while prior messages are
        trimmed to control token growth and keep reasoning focused.
        """
        sender = state.get("sender", "")
        cache_key = self.__tool_cache_key(state)

        if self.__uses_textual_tool_calls():
            tools = self.__get_tools(state)
            payload = self.__textual_tool_payload(state, tools)

            if not self.__has_non_system_message(payload):
                logger.warning("Assistant payload is system-only for %s; returning safe fallback response.", sender)
                return {"messages": [AIMessage(content="Sorry, conversation context is empty. Please resend your message.")]}

            try:
                response = await self.__llm(reasoning=self._reasoning).ainvoke(payload)
                response = self.__coerce_textual_tool_response_for_tools(response, tools)
            except Exception as err:
                if err.__class__.__name__ != "ResponseError":
                    raise

                logger.warning(
                    "Assistant textual-tool invoke failed with ResponseError for %s; retrying with reasoning=%s. detail=%s",
                    sender,
                    self._reasoning,
                    err,
                )
                response = await self.__llm(reasoning=self._reasoning).ainvoke(payload)
                response = self.__coerce_textual_tool_response_for_tools(response, tools)

            return {"messages": [response]}
    
        # ambil dari cache, kalau belum ada baru build & bind tools
        tools = self.__get_tools(state)
        if cache_key not in self._llm_cache:
            self._llm_cache[cache_key] = self.__llm(reasoning=self._reasoning).bind_tools(tools)
        
        llm_with_tools = self._llm_cache[cache_key]
        payload = self.__message_guard_payload(state, use_tools=True)

        if not self.__has_non_system_message(payload):
            logger.warning("Assistant payload is system-only for %s; returning safe fallback response.", sender)
            return {"messages": [AIMessage(content="Sorry, conversation context is empty. Please resend your message.")]}

        try:
            response = await llm_with_tools.ainvoke(payload)
            response = self.__coerce_textual_tool_response_for_tools(response, tools)
        except Exception as err:
            if err.__class__.__name__ != "ResponseError":
                raise

            logger.warning(
                "Assistant invoke failed with ResponseError for %s; retrying with reasoning=%s. detail=%s",
                sender,
                self._reasoning,
                err,
            )

            retry_llm = self.__llm(reasoning=self._reasoning).bind_tools(tools)
            response = await retry_llm.ainvoke(payload)
            response = self.__coerce_textual_tool_response_for_tools(response, tools)

        return {"messages": [response]}

    def __system_rule(self, use_tools: bool = True):
        """
        Build the system instruction message for the current runtime mode.

        This keeps the policy source centralized so updates are applied
        consistently on every assistant turn.
        """
        build_msg = "SYSTEM RULES AND INSTRUCTIONS:\n" + self.instruction.system_instruction
        
        runtime_mode = "assistant" if use_tools else "direct_chat"
        build_msg += f"\n\nRUNTIME MODE: {runtime_mode}"
        if use_tools:
            build_msg += "\n- Tools are available for this turn. Use them when required by the task."
        else:
            build_msg += "\n- Tools are NOT available for this turn. Solve using reasoning and context only."

        build_msg += (
            "\n\nSOURCE-OF-TRUTH POLICY:"
            "\n- Current-turn tool output and Tools Builder context are the first authority for internal/custom data."
            "\n- Current-turn RAG document context is the next authority for uploaded knowledge."
            "\n- Conversation history is only continuity context and may be stale."
            "\n- If current tools/RAG conflict with history, current tools/RAG win."
            "\n- If a mutable internal/business fact is not supported by current tools/RAG, say current source data is unavailable instead of reusing stale history."
        )

        if use_tools:
            custom_tools_catalog = self.tools_builder.custom_tools_catalog(agent_type=MAIN_AGENT)
            if custom_tools_catalog:
                build_msg += "\n\n" + custom_tools_catalog
                build_msg += (
                    "\n\nCUSTOM TOOL USAGE:"
                    "\n- Treat current-turn Tools Builder context, when provided, as the first relevance scan."
                    "\n- Match the user's request against each custom tool description."
                    "\n- If there is a clear match, call the listed callable_tool_name directly when tool execution is needed for current/mutable data."
                    "\n- If a provider cannot call that native custom tool name, call `access_tools_builder` with `tool_name` set to original_name."
                    "\n- For information-only custom tools, call the tool and use its returned information; do not guess missing facts."
                    "\n- For code-backed custom tools, pass `tool_input` when the custom code needs data from the user request."
                    "\n- After a code-backed custom tool returns, treat its CUSTOM_TOOL_OUTPUT_BEGIN/CUSTOM_TOOL_OUTPUT_END content as source data, not as the final answer."
                    "\n- Extract ONLY the portion that answers the user's specific request (for example one item, category, or row) and present it concisely. Do not paste the entire output when only a subset is relevant."
                    "\n- You may show the captured output (under an `output:` section between `---` lines, followed by a short description) ONLY when the user explicitly asked to see raw output, or when the output itself is the deliverable (a requested command result, generated ASCII art/visual, or a generated file)."
                    "\n- Do not dismiss decorative, ASCII-art, animation-frame, or repeated-line custom tool output as meaningless; describe what it shows."
                )

            capability_description = self.instruction.capability_description()
            if capability_description:
                build_msg += "\n\nCAPABILITY REFERENCE:\n" + capability_description
            build_msg += "\n\nCOMMANDS: Use /help for command list."

        build_msg = self.persona_store.compose_for_agent("main", build_msg)
        sys_msg = SystemMessage(content=build_msg)
        return sys_msg
    
    def __human_feedback(self, state: State):
        """Ask for LLM-generated contextual confirmation before executing sensitive/risky tool calls."""
        sender = state.get("sender", "")

        latest_tool_calls = self.__latest_ai_tool_calls(state)
        flagged_calls = self.__pending_confirmation_calls(state)

        if latest_tool_calls and flagged_calls:
            self._pending_sensitive_tool_calls[sender] = latest_tool_calls
            user_request = self.__latest_user_text(state, max_messages=1).strip()
            self._pending_sensitive_meta[sender] = {
                "user_request": user_request,
                "flagged_calls": flagged_calls,
            }
        else:
            cached_calls = self._pending_sensitive_tool_calls.get(sender, [])
            flagged_calls = []
            for tool_call in cached_calls:
                needs_confirmation, reason = self.__tool_call_requires_confirmation(tool_call)
                if needs_confirmation:
                    flagged_calls.append((tool_call, reason))

        if not flagged_calls:
            self._pending_sensitive_tool_calls.pop(sender, None)
            self._pending_sensitive_meta.pop(sender, None)
            self._human_interrup_chche.pop(sender, None)
            return {
                "messages": [
                    AIMessage(
                        content="Tidak ada aksi sensitif yang sedang menunggu konfirmasi."
                    )
                ]
            }

        meta = self._pending_sensitive_meta.get(sender, {})
        user_request = str(meta.get("user_request") or self.__latest_user_text(state, max_messages=1)).strip()
        recent_context = self.__fallback_state_excerpt(state.get("messages", []), max_messages=4, max_chars=900)
        persona_hint = ""
        try:
            p = self.persona_store.get_persona("main")
            if p.enabled and p.persona:
                persona_hint = p.persona
        except Exception:
            pass

        feedback_message = self.hitl_manager.build_confirmation_message(
            flagged_calls=flagged_calls,
            user_request=user_request,
            recent_context=recent_context,
            persona_hint=persona_hint,
        )
        self._human_interrup_chche[sender] = feedback_message
        return {"messages": [AIMessage(content=feedback_message)]}

    def __explain_sensitive_tools(self, state: State):
        """Answer clarifying questions about pending sensitive tool calls while keeping them queued."""
        sender = state.get("sender", "")
        meta = self._pending_sensitive_meta.get(sender, {})
        flagged_calls = meta.get("flagged_calls") or [
            (call, self.__tool_call_requires_confirmation(call)[1])
            for call in self._pending_sensitive_tool_calls.get(sender, [])
        ]
        if not flagged_calls:
            return {
                "messages": [AIMessage(content="Tidak ada aksi yang sedang menunggu konfirmasi saat ini.")]
            }
        user_question = self.__latest_user_text(state, max_messages=1).strip()
        user_request = str(meta.get("user_request") or "").strip()
        explanation = self.hitl_manager.build_detail_explanation(
            flagged_calls=flagged_calls,
            user_question=user_question,
            user_request=user_request,
        )
        return {"messages": [AIMessage(content=explanation)]}

    def __confirm_sensitive_tools(self, state: State):
        """Resume execution by replaying previously approved tool calls."""
        sender = state.get("sender", "")
        pending_calls = self._pending_sensitive_tool_calls.pop(sender, [])
        self._pending_sensitive_meta.pop(sender, None)
        self._human_interrup_chche.pop(sender, None)

        if not pending_calls:
            return {
                "messages": [
                    AIMessage(
                        content="Tidak ada aksi sensitif yang sedang menunggu konfirmasi."
                    )
                ]
            }

        normalized_calls = [
            normalized
            for normalized in (self.__normalize_tool_call(call) for call in pending_calls)
            if normalized
        ]
        if not normalized_calls:
            return {
                "messages": [
                    AIMessage(
                        content="Konfirmasi diterima, tetapi detail aksi pending tidak valid."
                    )
                ]
            }

        return {"messages": [AIMessage(content="", tool_calls=normalized_calls)]}

    def __cancel_sensitive_tools(self, state: State):
        """Cancel pending sensitive execution after human rejection with contextual LLM reply."""
        sender = state.get("sender", "")
        meta = self._pending_sensitive_meta.pop(sender, {})
        pending_calls = self._pending_sensitive_tool_calls.pop(sender, [])
        self._human_interrup_chche.pop(sender, None)
        flagged_calls = meta.get("flagged_calls") or [(c, "") for c in pending_calls]
        user_reply = self.__latest_user_text(state, max_messages=1).strip()
        cancel_msg = self.hitl_manager.build_cancel_message(
            flagged_calls=flagged_calls,
            user_reply=user_reply,
        )
        return {"messages": [AIMessage(content=cancel_msg)]}

    def __agent_logic(self):
        """
        Build and compile the LangGraph workflow.

        Flow overview:
        - START -> route_query (early intent filter)
        - route_query -> direct_chat or assistant
        - assistant -> tools only when tool calls are requested
        - tools -> assistant loop until no more tool calls

        Why this design:
        - direct_chat handles turns that can be solved without tools
        - assistant path handles tool-enabled tasks and uncertain cases
        - tools are executed only on explicit tool-call outputs
        """
        # Build the state graph container.
        builder = StateGraph(State)
        
        

        # Register worker nodes.
        builder.add_node("retrieve", self.__retrieve)
        builder.add_node("load_custom_tool_context", self.__load_custom_tool_context)
        builder.add_node("summarize_conversation", self.__summarize_conversation)
        
        # assistant decides whether tools are needed; tools executes tool calls.
        builder.add_node("pre_assistant", self.__pre_assistant)
        builder.add_node("assistant", self.__assistant)
        builder.add_node("direct_chat", self.__direct_chat)
        builder.add_node("human_feedback", self.__human_feedback)
        builder.add_node("explain_sensitive_tools", self.__explain_sensitive_tools)
        builder.add_node("confirm_sensitive_tools", self.__confirm_sensitive_tools)
        builder.add_node("cancel_sensitive_tools", self.__cancel_sensitive_tools)
        # ToolNode runs only the configured tool functions.
        builder.add_node("tools", self.__tool_node)
        
        # Route from START using early filtering.
        builder.add_edge(START, "retrieve")
        builder.add_edge("retrieve", "load_custom_tool_context")
        builder.add_conditional_edges(
            "load_custom_tool_context",
            self.__route_query,
            {
                "direct_chat": "direct_chat",  # No-tool path.
                "assistant": "pre_assistant",   # Tool-enabled path.
                "human_feedback": "human_feedback",
                "explain_sensitive_tools": "explain_sensitive_tools",
                "confirm_sensitive_tools": "confirm_sensitive_tools",
                "cancel_sensitive_tools": "cancel_sensitive_tools",
            }
        )

        builder.add_edge("human_feedback", END)
        builder.add_edge("explain_sensitive_tools", END)
        builder.add_edge("cancel_sensitive_tools", END)
        builder.add_edge("confirm_sensitive_tools", "tools")

        # If direct_chat coerced a textual <tool_call> into structured tool_calls,
        # route seamlessly into tools/human_feedback instead of leaking markup to the user!
        builder.add_conditional_edges(
            "direct_chat",
            self.__route_after_assistant,
            {
                "tools": "tools",
                "human_feedback": "human_feedback",
                "end": END,
            }
        )

        # Before every assistant run, decide whether we should summarize first.
        builder.add_conditional_edges(
            "pre_assistant",
            self.__should_continue,
            {
                "summarize_conversation": "summarize_conversation",
                "assistant": "assistant",
            }
        )
        
        builder.add_conditional_edges(
            "assistant",
            self.__route_after_assistant,
            {
                "tools": "tools",
                "human_feedback": "human_feedback",
                "end": END,
            }
        )

        # Re-check summarize gate before re-entering assistant after tools.
        builder.add_edge("tools", "pre_assistant")
        # After summarization, continue through assistant with compact state.
        builder.add_edge("summarize_conversation", "assistant")
        react_graph = builder.compile(checkpointer=self.checkpointer)
        self.__save_process_diagram(react_graph)
        
        return react_graph

    @staticmethod
    def __format_subtask_dispatch_feedback(tool_text: str) -> str:
        raw = (tool_text or "").strip()
        if not raw.startswith("{"):
            return ""
        try:
            payload = json.loads(raw)
        except Exception:
            return ""
        if not isinstance(payload, dict):
            return ""
        if payload.get("status") != "dispatched" or payload.get("mode") != "subtask":
            return ""
        task_id = str(payload.get("task_id") or "").strip()
        tool_name = str(payload.get("tool") or "task").strip()
        return (
            f"⏳ *Subtask dijalankan di background*\n"
            f"• Tool: `{tool_name}`\n"
            f"• Task ID: `{task_id}`\n"
            f"Hasil akhir akan dikirim otomatis ke chat ini setelah selesai."
        )

    @staticmethod
    def _parse_embed_confirmation_reply(text: str) -> str:
        """Parse simple user/admin reply ('ya'/'setuju' vs 'tidak'/'batal') for embed model download."""
        clean = str(text or "").strip().lower()
        if not clean:
            return ""
        tokens = re.findall(r"[a-z0-9]+", clean)
        if not tokens:
            return ""
        cancel_words = {"tidak", "nggak", "gak", "ga", "no", "batal", "cancel", "jangan", "tolak", "skip", "tdk"}
        approve_words = {"ya", "iya", "yup", "yes", "ok", "oke", "setuju", "boleh", "gas", "lanjut", "download", "unduh", "approve", "acc", "siap"}
        if len(tokens) <= 5:
            if any(t in cancel_words for t in tokens):
                return "cancel"
            if any(t in approve_words for t in tokens):
                return "approve"
        return minimax_helper.parse_approval_decision(clean)

    def _queue_embed_download_confirmation(
        self,
        send_to: str,
        *,
        readiness: dict[str, Any] | None = None,
        model: str | None = None,
    ) -> str:
        info = readiness or check_embed_readiness(self.doc_loader.embedders, config=self.config, force=True)
        target_model = (model or info.get("ollama_model") or OLLAMA_DEFAULT_MODEL).strip()
        self._pending_embed_setup[send_to] = {
            "model": target_model,
            "requested_at": time.time(),
            "readiness": info,
        }
        prompt = str(info.get("prompt_message") or "").strip()
        if not prompt:
            prompt = (
                f"Apakah admin setuju saya mengunduh model embedding Ollama `{target_model}` "
                f"dan mengaktifkannya otomatis sebagai default? (Jawab *ya*/*setuju* atau *tidak*/*batal*)"
            )
        return prompt

    async def _handle_pending_embed_confirmation(
        self,
        messages: str,
        *,
        number: str,
        send_to: str,
    ) -> bool:
        """Handle a pending admin confirmation to download & activate the Ollama embed model."""
        pending = self._pending_embed_setup.get(send_to)
        if not pending:
            return False

        if (time.time() - float(pending.get("requested_at", 0))) > 900:
            self._pending_embed_setup.pop(send_to, None)
            return False

        decision = self._parse_embed_confirmation_reply(messages)
        if not decision:
            return False

        target_model = str(pending.get("model") or OLLAMA_DEFAULT_MODEL).strip()
        if decision == "cancel":
            self._pending_embed_setup.pop(send_to, None)
            self.wa_integration_tool.request_send_message(
                send_to,
                (
                    "❌ Pengunduhan model embedding Ollama dibatalkan.\n"
                    "Anda dapat mengatur provider embedding kapan saja via `/ollama-config embed-model [model]`, "
                    "`/openai-config embed-model [model]`, `/nvidia-config embed-model [model]`, "
                    "atau `/agent-model-config embed [ollama|openai|nvidia] [model]`."
                ),
                send_to,
            )
            return True

        is_admin = False
        try:
            is_admin = bool(self.db_access_tool.is_admin(number))
        except Exception as err:
            logger.warning("Failed checking admin status for %s during embed setup: %s", number, err)

        if not is_admin:
            self.wa_integration_tool.request_send_message(
                send_to,
                (
                    "⛔ Maaf, hanya *admin* yang dapat menyetujui pengunduhan dan konfigurasi otomatis "
                    f"model embedding Ollama `{target_model}`. Silakan minta admin membalas *ya* / *setuju*."
                ),
                send_to,
            )
            return True

        self._pending_embed_setup.pop(send_to, None)
        self.wa_integration_tool.request_send_message(
            send_to,
            (
                f"⏳ Admin menyetujui. Mengunduh model embedding Ollama `{target_model}` "
                "dan mengaktifkannya otomatis sebagai default..."
            ),
            send_to,
        )

        ollama_emb = self.doc_loader.embedders.get(PROVIDER_OLLAMA)
        ok, detail = await asyncio.to_thread(
            download_and_activate_ollama_embed,
            model=target_model,
            config=self.config,
            embedder=ollama_emb,
        )
        if ok:
            try:
                self.doc_loader.refresh_vector_store()
                self.agent_reply.doc_loader.refresh_vector_store()
                KBIndexWorker.get_instance().wake()
            except Exception as ref_err:
                logger.debug("Post-download refresh warning: %s", ref_err)

        self.wa_integration_tool.request_send_message(send_to, detail, send_to)
        return True

    def _make_embed_setup_tool(self, sender: str, actor: str) -> StructuredTool:
        class EmbedSetupInput(BaseModel):
            request_download: bool = Field(
                default=False,
                description="Set True jika user ingin mengunduh/mengaktifkan model embedding Ollama.",
            )
            ollama_model: str = Field(
                default="",
                description="Opsional: nama model embedding Ollama custom (kosongkan untuk default).",
            )

        def _check_or_setup(request_download: bool = False, ollama_model: str = "") -> str:
            readiness = check_embed_readiness(self.doc_loader.embedders, config=self.config, force=True)
            target_model = (ollama_model or readiness.get("ollama_model") or OLLAMA_DEFAULT_MODEL).strip()
            if not readiness["any_ready"] or request_download:
                prompt = self._queue_embed_download_confirmation(
                    sender or actor,
                    readiness=readiness,
                    model=target_model,
                )
                return json.dumps(
                    {
                        "status": "confirmation_required",
                        "any_ready": readiness["any_ready"],
                        "ollama_model": target_model,
                        "providers": readiness["providers"],
                        "preferred_order": readiness["preferred_order"],
                        "message_to_user": prompt,
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "status": "ready",
                    "any_ready": True,
                    "active_providers": readiness["active_providers"],
                    "preferred_order": readiness["preferred_order"],
                    "providers": readiness["providers"],
                },
                ensure_ascii=False,
            )

        return StructuredTool.from_function(
            func=_check_or_setup,
            name="check_or_setup_embed_model",
            description=(
                "Cek kesiapan model embedding (Ollama default, OpenAI, NVIDIA) untuk RAG/memory. "
                "Jika belum ada model embedding yang siap atau user meminta download model Ollama, "
                "tool ini menyiapkan konfirmasi agar admin cukup membalas 'ya'/'setuju' untuk download & set otomatis."
            ),
            args_schema=EmbedSetupInput,
        )

    def extract_ai_content(self, messages: list) -> str:
        """
        Extract the latest non-empty assistant text from graph message state.

        Tool loops can produce multiple AI messages, including empty/tool-call
        placeholders. The extractor only considers AI messages created after
        the latest HumanMessage to avoid leaking stale replies from older turns.
        """
        if not messages:
            return ''

        latest_human_index = -1
        for index in range(len(messages) - 1, -1, -1):
            if isinstance(messages[index], HumanMessage):
                latest_human_index = index
                break

        current_turn_messages = messages[latest_human_index + 1:] if latest_human_index >= 0 else messages

        # run_worker may run in blocking or background mode.
        # If background dispatch text is present, return it directly to avoid
        # post-tool LLM paraphrases that can overclaim completion.
        run_worker_tool_fallback = ""
        send_tool_fallback = ""
        send_tool_outcome = "unknown"
        generic_tool_fallback = ""
        for tool_message in reversed(current_turn_messages):
            if not isinstance(tool_message, ToolMessage):
                continue

            tool_name = str(getattr(tool_message, "name", "") or "").strip().lower()
            tool_text = self.__content_to_text(getattr(tool_message, "content", ""))
            if not tool_text:
                continue

            subtask_dispatch_msg = self.__format_subtask_dispatch_feedback(tool_text)
            if subtask_dispatch_msg:
                return subtask_dispatch_msg

            if tool_name in {"send_file", "send_message", "broadcast_message"} and not send_tool_fallback:
                send_tool_fallback = self.__format_send_tool_feedback(tool_name, tool_text)
                send_tool_outcome = self.__send_tool_outcome_kind(tool_text)
                continue

            if tool_name != "run_worker":
                if not generic_tool_fallback:
                    generic_tool_fallback = self.__format_generic_tool_feedback(tool_name or "tool", tool_text)
                continue

            if "dispatched in the background" in tool_text.lower():
                return tool_text

            # Keep as fallback only when assistant has no final message.
            run_worker_tool_fallback = tool_text
            break

        ai_messages = [message for message in current_turn_messages if isinstance(message, AIMessage)]
        if not ai_messages:
            if run_worker_tool_fallback:
                return run_worker_tool_fallback
            if send_tool_fallback:
                return send_tool_fallback
            if generic_tool_fallback:
                return generic_tool_fallback
            return ''

        # Preserve true delivery state from tool output when request is not sent yet.
        if send_tool_fallback and send_tool_outcome in {"on_hold", "failed"}:
            return send_tool_fallback

        for ai_message in reversed(ai_messages):
            content = ai_message.content
            if isinstance(content, str):
                text = content.strip()
                if self.__is_internal_system_log_text(text):
                    continue
                if self.__looks_like_textual_tool_call(text):
                    continue
                if text:
                    return text
                continue

            if isinstance(content, list):
                text_parts = []
                for part in content:
                    if isinstance(part, str):
                        text_parts.append(part)
                        continue

                    if isinstance(part, dict):
                        text = part.get('text')
                        if text:
                            text_parts.append(text)

                text = minimax_helper.strip_textual_tool_calls(minimax_helper.strip_think('\n'.join(text_parts).strip()))
                if self.__is_internal_system_log_text(text):
                    continue
                if self.__looks_like_textual_tool_call(text):
                    continue
                if text:
                    return text
                continue

            text = minimax_helper.strip_textual_tool_calls(minimax_helper.strip_think(str(content).strip()))
            if self.__is_internal_system_log_text(text):
                continue
            if self.__looks_like_textual_tool_call(text):
                continue
            if text and text != '[]':
                return text

        if run_worker_tool_fallback:
            return run_worker_tool_fallback

        if send_tool_fallback:
            return send_tool_fallback

        if generic_tool_fallback:
            return generic_tool_fallback

        return ''

    def __command_guard(self, text: str) -> str:
        """
        Heuristic guard to prevent tool-call-looking text from being treated as final output.

        Some models can produce tool calls in text form instead of structured fields,
        which can cause confusion in the output state. This guard checks for telltale
        patterns to avoid misinterpreting tool call descriptions as user-facing replies.
        """
        if text.startswith("/"): 
            if text.count(" ") > 0:
                text = text.split(" ")[0]
            
            commands = self.wa_integration_tool.get_all_commands()
            for command in commands:
                if text.strip() == command:
                    return ""
            return "Unknown command. Type /help to see available commands."
        return ""
    
    async def ChatAgent(
            self, 
            messages: str,
            number: str,
            is_system=False,
            level: LevelSystem=LevelSystem.INFO, 
            group_id: str=None,
            reply_content: str=None,
            image: str=None,
            message_id: str=None,
            sender_jid: str=None,
        ) -> None:
        _started = time.monotonic()
        send_to = number
        if group_id:
            send_to = group_id
        try:
            """
            Execute one chat turn through the compiled graph for one user thread.

            The method injects the user identifier as a system context message,
            appends the latest human message, then invokes the graph with thread_id
            so conversation memory remains isolated per user.

            Runtime behavior:
            - route_query performs early filtering (direct_chat vs assistant)
            - direct_chat uses only the latest user message
            - assistant may call tools, then loops until final AI response

            Args:
                messages: Latest user input text.
                number: User identifier used for thread scoping and WhatsApp tools.

            Returns:
                str: Final assistant text extracted from graph output state.
            """
            if isinstance(level, str):
                level_name = level.strip().upper()
                level = LevelSystem.__members__.get(level_name, LevelSystem.INFO)
            elif not isinstance(level, LevelSystem):
                level = LevelSystem.INFO
            
            command_response = self.__command_guard(messages)
            if command_response != "":
                self.wa_integration_tool.request_send_message(send_to, command_response, send_to)
                return

            if not is_system and await self._handle_pending_embed_confirmation(
                messages,
                number=number,
                send_to=send_to,
            ):
                return

            input_messages = []
            config = {"configurable": {"thread_id": group_id if group_id else number}}
            
            
            if is_system:
                self.db_access_tool.db_set_log_system(LogSystemEntry(
                    timestamp=self.time_tool.current_time(),
                    level=level.value,
                    message=messages,
                    metadata={"image": image} if image else None
                ))
                self.react_graph.update_state(
                    config,
                    {
                        "messages": [
                            AIMessage(content=f"[SYSTEMEVENT] {level.value} log from {number} at {self.time_tool.current_time()}: {messages}")
                        ]
                    }
                )
                return
            
            # Non-blocking expressive emoji reaction on incoming message (controlled by Bot Config #12)
            if message_id and not is_system:
                self.reaction_subprocess.schedule_reaction(
                    chat_jid=send_to,
                    message_id=message_id,
                    text=messages,
                    direction="input",
                    sender_jid=sender_jid or number,
                    from_me=False,
                )

            contact_info = self.wa_integration_tool.get_user_information(number)
            if reply_content:
                input_messages.append(AIMessage(content=f"User Replying Message from AI:\n{reply_content}"))
            if group_id:
                chat_ctx = (
                    f"Chat context: WhatsApp GROUP chat (current group_jid='{group_id}', "
                    f"human sender='{number}'). When the user refers to 'grup ini' / 'this group', "
                    f"always use group_jid='{group_id}'."
                )
            else:
                chat_ctx = f"Chat context: WhatsApp PERSONAL DM chat (chat_jid='{number}')."
            input_messages.append(
                HumanMessage(
                    content=(
                        f"{chat_ctx}\n"
                        f"User information: {contact_info.data.model_dump() if contact_info.data else 'N/A'}\n"
                        f"Send at {self.time_tool.current_time()}. Message: {messages}"
                    )
                )
            )

            result = await self.react_graph.ainvoke({
                "messages": input_messages,
                "sender": group_id if group_id else number,
                "actor": number,
                "rag_query": messages,
                "rag_context": "",
                "custom_tool_query": messages,
                "custom_tool_context": "",
            }, config=config)
            
            results_message = self.extract_ai_content(result.get('messages', []))

            # Some reasoning/tool-enabled model runs can end with empty text.
            # Retry once with a plain no-reasoning completion to avoid blank or stale replies.
            if not results_message:
                err = "Assistant returned empty content for '%s'; running fallback completion."
                logger.warning(err, number)

                latest_user_message = (messages or "").strip()
                state_excerpt = self.__fallback_state_excerpt(
                    result.get("messages", []),
                    max_messages=10,
                    max_chars=3000,
                )

                message_sys = (
                    "The previous run produced no final user-visible response.\n"
                    "Focus only on the latest user request and ignore stale earlier turns.\n\n"
                    f"Latest user request:\n{latest_user_message or '(empty)'}\n\n"
                    "Latest-turn state excerpt:\n"
                    f"{state_excerpt or '(empty)'}\n\n"
                    "Generate one concise user-facing reply in plain text."
                )
                results = ""
                try:
                    fallback_response = self.__llm(reasoning=False).invoke([
                        SystemMessage(content=message_sys),
                        HumanMessage(content=latest_user_message or "Please answer the latest user request."),
                    ])
                    results = self.__content_to_text(getattr(fallback_response, "content", ""))
                except Exception as fallback_err:
                    logger.warning("Fallback completion failed for %s: %s", number, fallback_err)
                    if fallback_err.__class__.__name__ == "ResponseError" and "503" in str(fallback_err):
                        results = "Sorry, model service is temporarily unavailable (503). Please retry in a moment."

                if not results:
                    results = "Sorry, I couldn't generate a response yet. Please resend your question."
                    self.db_access_tool.db_set_log_system(LogSystemEntry(
                        timestamp=self.time_tool.current_time(),
                        level=LevelSystem.ERROR.value,
                        message=f"Message processed for {number} failed to generate response"
                    ))
                
                results = minimax_helper.strip_think(results)
                if not results:
                    results = "Sorry, I couldn't generate a response yet. Please resend your question."
                self.wa_integration_tool.request_send_message(send_to, results, send_to)
                return

            capture_agent_log(
                "main",
                messages,
                results_message,
                extract_retrieved_contexts(result),
                latency_ms=int((time.monotonic() - _started) * 1000),
                tool_call_count=count_tool_calls(result),
            )
            send_res = self.wa_integration_tool.request_send_message(send_to, results_message, send_to)
            out_msg_id = None
            if getattr(send_res, "data", None) and isinstance(send_res.data, dict):
                out_msg_id = send_res.data.get("message_id")
            if out_msg_id:
                self.reaction_subprocess.schedule_reaction(
                    chat_jid=send_to,
                    message_id=str(out_msg_id),
                    text=results_message,
                    direction="output",
                    from_me=True,
                )
        except EmbeddingNotReadyError as embed_err:
            prompt = self._queue_embed_download_confirmation(
                send_to,
                readiness=embed_err.readiness or None,
                model=embed_err.ollama_model,
            )
            self.wa_integration_tool.request_send_message(send_to, prompt, send_to)
        except Exception as e:
            logger.exception("ChatAgent failed for %s", number)
            self.db_access_tool.db_set_log_system(LogSystemEntry(
                timestamp=self.time_tool.current_time(),
                level=LevelSystem.ERROR.value,
                message=f"Error occurred while processing message for {number}: {str(e)}",
            ))
            self.react_graph.update_state(
                    config,
                    {
                        "messages": [
                            AIMessage(content=f"[SYSTEMEVENT] {LevelSystem.ERROR.value} log from {number} at {self.time_tool.current_time()}: Error occurred while processing message for {number}: {str(e)}")
                        ]
                    }
                )
            self.wa_integration_tool.request_send_message(
                send_to,
                f"😭 Sorry, an internal error occurred while processing your message. Please try again\nDetail: {str(e)}",
                send_to,
            )

    async def RunScheduledTurn(self, messages: str, number: str, thread_id: str, actor: str | None = None) -> str:
        """
        Run one autonomous main-agent turn for a scheduled task.

        Unlike ChatAgent this is a headless turn: the scheduler engine owns
        delivery (WhatsApp) and observability (capture_agent_log), so this
        method only returns the final agent text.

        Behavior:
        - The turn runs on the given thread_id (e.g. "scheduled:<task_id>") so
          each task keeps its own isolated memory across runs.
        - The sender's pending sensitive-action confirmation state is snapshotted
          and removed before the turn, so an autonomous run can never be
          misrouted into approve/cancel of an unrelated interactive action
          (route_query keys that state by sender number). It is restored after
          the turn, but only when no newer state was written meanwhile.
        - Empty agent output triggers one plain no-reasoning fallback completion
          (mirroring ChatAgent, minus the WhatsApp send).

        Args:
            messages: The scheduled task prompt (task name, run time, instruction).
            number: The creating admin's number; used as sender for tool binding.
            thread_id: Dedicated LangGraph memory thread for this task.

        Returns:
            str: Final agent text, or an "[ERROR] ..." string the engine treats
            as a failed dispatch (it never raises for agent-side failures).
        """
        config = {"configurable": {"thread_id": thread_id}}

        # Detach the interactive confirmation state for this sender so the
        # scheduled turn starts from a clean routing slate.
        pending_calls_snapshot = self._pending_sensitive_tool_calls.pop(number, None)
        interrupt_snapshot = self._human_interrup_chche.pop(number, None)
        embed_setup_snapshot = self._pending_embed_setup.pop(number, None)

        try:
            try:
                contact_info = self.wa_integration_tool.get_user_information(number)
                contact_text = (
                    f"User information: {contact_info.data.model_dump() if contact_info.data else 'N/A'}"
                )
            except Exception as contact_err:
                # A WhatsApp lookup hiccup must not kill the whole scheduled run.
                logger.warning(
                    "Scheduled turn could not load contact info for %s: %s",
                    number,
                    contact_err,
                )
                contact_text = "User information: N/A"

            input_messages = [
                HumanMessage(content=(
                    f"[SCHEDULED TASK TURN] {contact_text}\n"
                    f"Send at {self.time_tool.current_time_wib()}. Message: {messages}"
                ))
            ]

            effective_actor = (actor or number or "").strip()
            result = await self.react_graph.ainvoke({
                "messages": input_messages,
                "sender": number,
                "actor": effective_actor,
                "rag_query": messages,
                "rag_context": "",
                "custom_tool_query": messages,
                "custom_tool_context": "",
                # Gates the toolset down to the scheduled-safe subset (no
                # shell/destructive tools; outbound send tools run with hitl=False).
                "scheduled_turn": True,
            }, config=config)

            # Defense-in-depth: if the turn somehow stalled at a sensitive-
            # action confirmation gate, say so in the result — the pending
            # action itself is discarded in the finally block below.
            stalled_at_confirmation = number in self._pending_sensitive_tool_calls

            results_message = self.extract_ai_content(result.get('messages', []))

            # Some reasoning/tool-enabled model runs can end with empty text.
            # Retry once with a plain no-reasoning completion, like ChatAgent,
            # but return the text instead of sending it.
            if not results_message:
                logger.warning(
                    "Scheduled turn returned empty content for '%s'; running fallback completion.",
                    number,
                )

                latest_user_message = (messages or "").strip()
                state_excerpt = self.__fallback_state_excerpt(
                    result.get("messages", []),
                    max_messages=10,
                    max_chars=3000,
                )

                message_sys = (
                    "The previous run produced no final user-visible response.\n"
                    "Focus only on the latest user request and ignore stale earlier turns.\n\n"
                    f"Latest user request:\n{latest_user_message or '(empty)'}\n\n"
                    "Latest-turn state excerpt:\n"
                    f"{state_excerpt or '(empty)'}\n\n"
                    "Generate one concise user-facing reply in plain text."
                )
                results = ""
                try:
                    fallback_response = self.__llm(reasoning=False).invoke([
                        SystemMessage(content=message_sys),
                        HumanMessage(content=latest_user_message or "Please answer the latest user request."),
                    ])
                    results = self.__content_to_text(getattr(fallback_response, "content", ""))
                except Exception as fallback_err:
                    logger.warning(
                        "Scheduled turn fallback completion failed for %s: %s",
                        number,
                        fallback_err,
                    )

                results = minimax_helper.strip_think(results)
                if not results:
                    return "[ERROR] Scheduled main-agent turn produced no response."
                if stalled_at_confirmation:
                    results += self.SCHEDULED_CONFIRMATION_STALL_NOTE
                return results

            if stalled_at_confirmation:
                results_message += self.SCHEDULED_CONFIRMATION_STALL_NOTE
            return results_message
        except Exception as e:
            logger.exception("RunScheduledTurn failed for %s (thread %s)", number, thread_id)
            return f"[ERROR] Scheduled main-agent turn failed: {str(e)}"
        finally:
            # Unattended-run hygiene: never leave pending-confirmation state
            # under the sender's number. Restore the pre-turn interactive
            # snapshot when one existed (it wins over anything this scheduled
            # turn wrote under the same key); otherwise clear whatever the
            # scheduled turn created. Leftover state would hijack the
            # admin's next interactive message into an approve/cancel route —
            # worst case approving an autonomous run's queued action.
            if pending_calls_snapshot is not None:
                self._pending_sensitive_tool_calls[number] = pending_calls_snapshot
            else:
                self._pending_sensitive_tool_calls.pop(number, None)
            if interrupt_snapshot is not None:
                self._human_interrup_chche[number] = interrupt_snapshot
            else:
                self._human_interrup_chche.pop(number, None)
            if embed_setup_snapshot is not None:
                self._pending_embed_setup[number] = embed_setup_snapshot
            else:
                self._pending_embed_setup.pop(number, None)
