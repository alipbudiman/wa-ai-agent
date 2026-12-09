"""Application factory: builds the FastAPI app and its lifespan wiring."""

import logging
from contextlib import asynccontextmanager

from backend.interface.api.router import create_escalation_router, create_games_router, create_media_processing_router, create_peer_relay_router, create_persona_playground_router, create_scoring_agent
from fastapi import FastAPI

from backend.application.health import CheckHealthUseCase
from backend.application.ai.agents import ChatAgentUseCase
from backend.application.report import ReportUseCase
from backend.application.aidata import CheckAIData
from backend.application.ai.code import AgentCodeUsecase
from backend.application.ai.reaserch import ResearchAgentUsecase
from backend.application.ai.reply import ReplyAgentUsecase
from backend.application.ai.tools.catalog import Catalog
from backend.application.ai.tools.dbaccess import DBAcess
from backend.scoring.scoring import ScoringAgent
from backend.interface.api.router import create_admin_number_store_router, create_ai_data_router, create_catalog_store_router, create_health_router
from backend.interface.api.router import create_langsmith_getlist_router
from backend.interface.api.router import create_langsmith_select_run_router
from backend.interface.api.router import create_chat_agent_router
from backend.interface.api.router import create_chat_agent_code_router
from backend.interface.api.router import create_chat_agent_research_router
from backend.interface.api.router import create_chat_agent_reply_router
from backend.interface.api.router import create_vector_store_router
from backend.interface.api.router import create_escalation_router

logger = logging.getLogger("uvicorn.error")


def _build_lifespan(
    chat_agent_usecase: ChatAgentUseCase,
    code_agent_usecase: AgentCodeUsecase,
    research_agent_usecase: ResearchAgentUsecase,
    reply_agent_usecase: ReplyAgentUsecase | None = None,
):
    """Builds the FastAPI lifespan that owns the scheduled-tasks engine.

    The SchedulerEngine (plan Task 8) fires due scheduled tasks against the
    SAME main/code/research usecases the HTTP routers serve, so the shared
    instances built in ``create_app`` are handed to both. The engine is
    imported by its full path inside the lifespan: the scheduler package
    ``__init__`` deliberately never exports it (circular-import guard), and
    the deferred import keeps importing this module cheap and cycle-free.

    Every lifecycle step is defensive — scheduling is background work, so a
    failure degrades to "no scheduling" while the API keeps serving.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        import threading
        from backend.application.ai.scheduler.engine import SchedulerEngine

        engine = None
        kb_worker = None
        try:
            engine = SchedulerEngine(
                chat_agent=chat_agent_usecase,
                research_agent=research_agent_usecase,
                code_agent=code_agent_usecase,
            )
            engine.start()
        except Exception as exc:
            logger.error("SchedulerEngine could not start; scheduling disabled: %s", exc)

        # Ensure default Ollama embed model is auto-downloaded in the background
        # and start the multi-provider KB backfill worker (both defensive/non-blocking).
        try:
            from backend.application.ingestion.kb_index import KBIndexWorker
            from backend.application.ingestion.text_embedding import ensure_default_ollama_embed_model

            kb_worker = KBIndexWorker.get_instance()
            kb_worker.start()

            def _startup_pull():
                try:
                    ensure_default_ollama_embed_model(blocking=False)
                except Exception as pull_exc:
                    logger.debug("Background Ollama embed auto-pull skipped: %s", pull_exc)

            threading.Thread(
                target=_startup_pull,
                name="ollama-embed-startup-check",
                daemon=True,
            ).start()
        except Exception as exc:
            logger.debug("KB embed startup wiring skipped: %s", exc)

        # Start Reply Agent v2 delayed-message timer sub-processing worker
        reply_timer = getattr(reply_agent_usecase, "timer_service", None)
        if reply_timer is not None:
            try:
                reply_timer.start()
            except Exception as exc:
                logger.warning("ReplyTimerService could not start: %s", exc)

        try:
            yield
        finally:
            if reply_timer is not None:
                try:
                    await reply_timer.stop()
                except Exception as exc:
                    logger.warning("ReplyTimerService stop error: %s", exc)
            if kb_worker is not None:
                try:
                    kb_worker.stop(timeout=1.0)
                except Exception as exc:
                    logger.debug("KBIndexWorker stop error: %s", exc)
            if engine is not None:
                try:
                    await engine.stop()
                except Exception as exc:
                    logger.error("SchedulerEngine could not stop cleanly: %s", exc)

    return lifespan


def create_app() -> FastAPI:

    # Shared agent usecases: the three agent routers below AND the scheduler
    # engine run on one agent graph (one per-task memory thread), so they are
    # built once and passed to both.
    chat_agent_usecase = ChatAgentUseCase()
    code_agent_usecase = AgentCodeUsecase()
    research_agent_usecase = ResearchAgentUsecase()
    # Share a single ReplyAgentUsecase instance across chat_agent, reply router,
    # CheckAIData (inject-conversation), peer relay, and the delayed-reply timer worker.
    reply_agent_usecase = getattr(chat_agent_usecase, "agent_reply", None) or ReplyAgentUsecase()

    app = FastAPI(
        title="Brain AI Agent API",
        description="FastAPI backend sebagai otak AI Agent."
                    " WA bot bertindak sebagai kurir pesan.",
        version="0.1.0",
        lifespan=_build_lifespan(
            chat_agent_usecase=chat_agent_usecase,
            code_agent_usecase=code_agent_usecase,
            research_agent_usecase=research_agent_usecase,
            reply_agent_usecase=reply_agent_usecase,
        ),
    )

    app.include_router(create_health_router(CheckHealthUseCase()), prefix="/api/v1")
    app.include_router(create_ai_data_router(CheckAIData(reply_agent=reply_agent_usecase)), prefix="/api/v1")
    app.include_router(create_chat_agent_router(chat_agent_usecase), prefix="/api/v1")
    app.include_router(create_chat_agent_code_router(code_agent_usecase), prefix="/api/v1")
    app.include_router(create_chat_agent_research_router(research_agent_usecase), prefix="/api/v1")
    app.include_router(create_chat_agent_reply_router(reply_agent_usecase), prefix="/api/v1")
    app.include_router(create_langsmith_getlist_router(ReportUseCase()), prefix="/api/v1")
    app.include_router(create_langsmith_select_run_router(ReportUseCase()), prefix="/api/v1")
    app.include_router(create_vector_store_router(), prefix="/api/v1")
    app.include_router(create_catalog_store_router(Catalog()), prefix="/api/v1")
    app.include_router(create_admin_number_store_router(DBAcess()), prefix="/api/v1")
    app.include_router(create_escalation_router(DBAcess()), prefix="/api/v1")
    app.include_router(create_scoring_agent(ScoringAgent()), prefix="/api/v1")
    app.include_router(create_media_processing_router(), prefix="/api/v1")
    app.include_router(create_games_router(), prefix="/api/v1")
    app.include_router(create_peer_relay_router(chat_agent_usecase, reply_agent_usecase), prefix="/api/v1")
    app.include_router(create_persona_playground_router(), prefix="/api/v1")




    return app
