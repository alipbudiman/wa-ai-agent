from datetime import datetime, timezone
from glob import glob
import hashlib
import logging
import os
from pathlib import Path
import shutil
from typing import Any, List

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_community.document_loaders import (
    CSVLoader,
    JSONLoader,
    PyPDFLoader,
    UnstructuredExcelLoader,
    UnstructuredPowerPointLoader,
    UnstructuredWordDocumentLoader,
    WebBaseLoader,
)
from langchain_mongodb import MongoDBAtlasVectorSearch
from langchain_text_splitters import RecursiveCharacterTextSplitter
from pydantic import BaseModel, Field

from backend.application.ai.models import MAIN_AGENT, CODE_AGENT, REASEARCH_AGENT, REPLY_AGENT
from backend.application.ingestion.kb_index import (
    KBChunkIndex,
    KBIndexWorker,
    compute_chunk_key,
)
from backend.application.ingestion.text_embedding import (
    OLLAMA_DEFAULT_DIMENSIONS,
    OLLAMA_DEFAULT_MODEL,
    PROVIDER_OLLAMA,
    PROVIDER_OPENAI,
    EmbeddingNotReadyError,
    check_embed_readiness,
    default_text_embedders,
    resolve_provider_order,
)
from backend.infrastructure.database.database import MongoDB
from config.config import Config

logger = logging.getLogger("uvicorn.error")


class MissingEmbeddingsConfig(Embeddings):
    """Keeps the API online while vector features wait for an embedding provider."""

    def _raise_missing_key(self):
        raise EmbeddingNotReadyError(
            "Belum ada model embedding yang siap (Ollama/OpenAI/NVIDIA). "
            "Unduh model Ollama default dengan `ollama pull embeddinggemma-2:latest` "
            "atau atur provider via `/ollama-config`, `/openai-config`, `/nvidia-config`, "
            "atau `/agent-model-config embed`."
        )

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self._raise_missing_key()

    def embed_query(self, text: str) -> list[float]:
        self._raise_missing_key()


class DocumentInfo(BaseModel):
    source: str
    display_name: str = ""
    file_type: str = "unknown"
    category: str = "general"
    total_chunks: int = 0
    total_chars: int = 0
    document_key: str | None = None
    content_hash: str | None = None
    ingested_at: str | None = None


class DocumentListResponse(BaseModel):
    documents: List[DocumentInfo] = Field(default_factory=list)
    total_docs: int = 0

    @property
    def sources(self) -> List[str]:
        """Shortcut kalau hanya butuh list nama file."""
        return [d.source for d in self.documents]


class SupportedDocumentType(BaseModel):
    file_type: list[str]
    urls: list[str]


class IngestedDocumentInfo(BaseModel):
    source: str
    display_name: str = ""
    file_type: str = "unknown"
    category: str = "general"
    total_chunks: int = 0
    total_chars: int = 0
    document_key: str | None = None
    content_hash: str | None = None


class DocumentIngestResult(BaseModel):
    status: str = "success"
    message: str = "documents ingested to MongoDB vector store"
    total_sources: int = 0
    total_chunks: int = 0
    total_chars: int = 0
    replaced_chunks: int = 0
    embedding_provider: str | None = None
    embedding_model: str | None = None
    sources: List[IngestedDocumentInfo] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class DocumentDeleteResult(BaseModel):
    source: str
    deleted: bool
    deleted_vectors: int = 0
    hard_deleted: bool = False
    hard_delete_error: str | None = None
    warning: str | None = None


class DocumentLoader:
    SUPPORTED_AGENT_COLLECTIONS = (MAIN_AGENT, CODE_AGENT, REASEARCH_AGENT, REPLY_AGENT)
    DEFAULT_COLLECTION_NAME = REPLY_AGENT
    EMBEDDING_PROVIDER = PROVIDER_OLLAMA
    EMBEDDING_MODEL = OLLAMA_DEFAULT_MODEL
    EMBEDDING_DIMENSIONS = OLLAMA_DEFAULT_DIMENSIONS
    VECTOR_INDEX_NAME = "vector_index"
    CHUNK_SIZE = 900
    CHUNK_OVERLAP = 120
    TEXT_ENCODINGS = ("utf-8-sig", "utf-8", "latin-1")
    SUPPORTED_EXT = ("*.pdf", "*.txt", "*.md", "*.csv", "*.docx", "*.xlsx", "*.pptx")
    SUPPORTED_URLS = ("any web",)

    def __init__(self, collection_name: str = DEFAULT_COLLECTION_NAME):
        self.collection_name = self.resolve_collection_name(collection_name)
        self.db = MongoDB()
        self.documents_collection = self.db.get_collection(self.collection_name)
        self.config = Config()
        self.open_ai_config = self.config.get_openai_config()
        self.embedders = default_text_embedders(config=self.config)
        self.kb_index = KBChunkIndex(
            collection_name=self.collection_name,
            config=self.config,
            embedders=self.embedders,
        )
        KBIndexWorker.get_instance().register_index(self.kb_index)
        self.embeddings = self.create_embeddings()
        self.supported_ext = list(self.SUPPORTED_EXT)
        self.supported_urls = list(self.SUPPORTED_URLS)
        self.vector_store = MongoDBAtlasVectorSearch(
            collection=self.documents_collection,
            embedding=self.embeddings,
            index_name=self.VECTOR_INDEX_NAME,
        )
        self.create_vector_index(self.vector_store)

    @classmethod
    def list_models(cls) -> list[str]:
        """List supported agent vector collections."""
        return list(cls.SUPPORTED_AGENT_COLLECTIONS)

    @classmethod
    def resolve_collection_name(cls, collection_name: str | None) -> str:
        clean_collection_name = str(collection_name or "").strip()
        if not clean_collection_name:
            clean_collection_name = cls.DEFAULT_COLLECTION_NAME

        if clean_collection_name not in cls.SUPPORTED_AGENT_COLLECTIONS:
            supported = ", ".join(cls.SUPPORTED_AGENT_COLLECTIONS)
            raise ValueError(f"Unsupported vector agent '{clean_collection_name}'. Supported agents: {supported}")

        return clean_collection_name

    def get_embed_readiness(self, *, force: bool = True) -> dict[str, Any]:
        """Return live readiness status across Ollama, OpenAI, and NVIDIA."""
        return check_embed_readiness(self.embedders, config=self.config, force=force)

    def create_embeddings(self) -> Embeddings:
        """Select the highest-priority ready embedder (Ollama default -> OpenAI -> NVIDIA)."""
        self.open_ai_config = self.config.get_openai_config()
        order = resolve_provider_order(config=self.config)
        for provider in order:
            embedder = self.embedders.get(provider)
            if embedder is not None and embedder.is_configured():
                return embedder
        return MissingEmbeddingsConfig()

    def refresh_vector_store(self):
        """Refresh embedding client caches from the latest DB config."""
        for embedder in self.embedders.values():
            invalidate = getattr(embedder, "invalidate_cache", None)
            if callable(invalidate):
                invalidate()
        self.embeddings = self.create_embeddings()
        self.vector_store = MongoDBAtlasVectorSearch(
            collection=self.documents_collection,
            embedding=self.embeddings,
            index_name=self.VECTOR_INDEX_NAME,
        )
        return self.vector_store

    def get_retriever(self, k: int = 4, filter: dict = None):
        """Get retriever for RAG."""
        self.refresh_vector_store()
        search_kwargs = {"k": k}
        if filter:
            search_kwargs["filter"] = filter
        return self.vector_store.as_retriever(search_kwargs=search_kwargs)

    def similarity_search_with_relevance_scores(
        self,
        query: str,
        k: int = 4,
        score_threshold: float = 0.7,
        filter: dict = None,
    ) -> list[tuple[Document, float]]:
        """Search documents across multi-provider spaces with RRF fusion + fallback."""
        results = self.kb_index.search_hybrid(
            query=query,
            k=k,
            score_threshold=score_threshold,
            pre_filter=filter,
        )
        if results:
            return results

        # Graceful fallback to legacy Atlas vector search when configured with OpenAI
        openai_embedder = self.embedders.get(PROVIDER_OPENAI)
        if openai_embedder is not None and openai_embedder.is_configured():
            try:
                atlas_store = MongoDBAtlasVectorSearch(
                    collection=self.documents_collection,
                    embedding=openai_embedder,
                    index_name=self.VECTOR_INDEX_NAME,
                )
                atlas_results = atlas_store.similarity_search_with_relevance_scores(
                    query,
                    k=k,
                    pre_filter=filter,
                )
                return [
                    (doc, score)
                    for doc, score in atlas_results
                    if score is not None and score >= score_threshold
                ]
            except Exception as exc:
                logger.debug("Legacy Atlas vector search fallback skipped (%s): %s", self.collection_name, exc)

        return []

    def grep_chunks(
        self,
        patterns: list[str],
        *,
        category: str = "",
        source: str = "",
        limit: int = 6,
    ) -> list[dict[str, Any]]:
        """Exact/regex chunk grep for Agentic Search (works even without embeddings)."""
        pre_filter: dict[str, Any] = {}
        if category and str(category).strip():
            pre_filter["category"] = str(category).strip()
        if source and str(source).strip():
            pre_filter["source"] = str(source).strip()
        return self.kb_index.grep_chunks(
            patterns,
            pre_filter=pre_filter or None,
            limit=limit,
        )

    def read_chunk_window(
        self,
        source: str,
        chunk_index: int,
        *,
        radius: int = 1,
    ) -> list[dict[str, Any]]:
        """Read neighboring chunks around a hit for complete context."""
        return self.kb_index.read_chunk_window(source, chunk_index, radius=radius)

    def get_supported_document_type(self) -> SupportedDocumentType:
        return self.supported_document_type()

    @classmethod
    def supported_document_type(cls) -> SupportedDocumentType:
        return SupportedDocumentType(
            file_type=list(cls.SUPPORTED_EXT),
            urls=list(cls.SUPPORTED_URLS),
        )

    def _document_storage_root(self) -> Path:
        return Path(os.getenv("DOCUMENT_STORAGE_DIR", "uploads/documents")).expanduser().resolve()

    def _is_url(self, source: str) -> bool:
        return str(source or "").lower().startswith(("http://", "https://"))

    def _source_id(self, source: str) -> str:
        return hashlib.sha256(str(source or "").encode("utf-8")).hexdigest()

    def _document_key(self, source: str, content_hash: str | None = None) -> str:
        key_material = content_hash or str(source or "").strip()
        return hashlib.sha256(key_material.encode("utf-8")).hexdigest()

    def _display_name_from_source(self, source: str) -> str:
        source_text = str(source or "").strip()
        if not source_text:
            return ""
        if self._is_url(source_text):
            clean_source = source_text.rstrip("/")
            return clean_source.rsplit("/", 1)[-1] or clean_source
        return Path(source_text).name or source_text

    def _resolve_stored_path(self, raw_path: str, *, require_file: bool = False, require_dir: bool = False) -> Path:
        source_text = str(raw_path or "").strip()
        if not source_text:
            raise ValueError("Document path is required")

        source_path = Path(source_text).expanduser().resolve()
        storage_root = self._document_storage_root()

        try:
            source_path.relative_to(storage_root)
        except ValueError as exc:
            raise ValueError(f"Document path is outside storage root: {source_text}") from exc

        if require_file and not source_path.is_file():
            raise ValueError(f"Document file not found: {source_text}")

        if require_dir and not source_path.is_dir():
            raise ValueError(f"Document folder not found: {source_text}")

        return source_path

    def _resolve_deletable_document_path(self, source: str) -> Path | None:
        """Return source as a safe local document path, or None for URLs/unsupported paths."""
        source_text = str(source or "").strip()
        if not source_text or self._is_url(source_text):
            return None

        try:
            return self._resolve_stored_path(source_text)
        except ValueError:
            return None

    def _file_content_hash(self, file_path: Path) -> str:
        digest = hashlib.sha256()
        with file_path.open("rb") as file:
            for block in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest()

    def _load_text_document(self, file_path: Path) -> list[Document]:
        last_error: UnicodeDecodeError | None = None

        for encoding in self.TEXT_ENCODINGS:
            try:
                content = file_path.read_text(encoding=encoding)
                return [Document(page_content=content, metadata={"source": str(file_path)})]
            except UnicodeDecodeError as exc:
                last_error = exc

        raise RuntimeError(f"Error loading {file_path}: unsupported text encoding") from last_error

    def load_document(self, file_path: str) -> list[Document]:
        """Load document from a file path inside DOCUMENT_STORAGE_DIR."""
        source_path = self._resolve_stored_path(file_path, require_file=True)
        ext = source_path.suffix.lower()
        content_hash = self._file_content_hash(source_path)
        source = str(source_path)

        loaders = {
            ".pdf": lambda: PyPDFLoader(source).load(),
            ".txt": lambda: self._load_text_document(source_path),
            ".md": lambda: self._load_text_document(source_path),
            ".csv": lambda: CSVLoader(source).load(),
            ".docx": lambda: UnstructuredWordDocumentLoader(source).load(),
            ".xlsx": lambda: UnstructuredExcelLoader(source).load(),
            ".pptx": lambda: UnstructuredPowerPointLoader(source).load(),
            ".json": lambda: JSONLoader(source, jq_schema=".[]", text_content=False).load(),
        }

        loader_fn = loaders.get(ext)
        if not loader_fn:
            raise ValueError(f"Tipe file tidak didukung: {ext}")

        docs = loader_fn()
        base_metadata = {
            "file_type": ext.replace(".", ""),
            "source": source,
            "display_name": source_path.name,
            "stored_path": source,
            "content_hash": content_hash,
            "document_key": self._document_key(source, content_hash),
        }

        for doc in docs:
            doc.metadata.update(base_metadata)

        return docs

    def _primary_listing_collection(self):
        if self.kb_index.chunks_collection.find_one({}, {"_id": 1}) is not None:
            return self.kb_index.chunks_collection
        return self.documents_collection

    def get_list_saved_docs(self) -> DocumentListResponse:
        """Get list of saved documents with detail info."""
        pipeline = [
            {"$match": {"source": {"$ne": None}}},
            {
                "$group": {
                    "_id": "$source",
                    "display_name": {"$first": "$display_name"},
                    "file_type": {"$first": "$file_type"},
                    "category": {"$first": "$category"},
                    "total_chunks": {"$sum": 1},
                    "total_chars": {"$sum": "$char_count"},
                    "document_key": {"$first": "$document_key"},
                    "content_hash": {"$first": "$content_hash"},
                    "ingested_at": {"$max": "$ingested_at"},
                }
            },
            {"$sort": {"display_name": 1, "_id": 1}},
        ]

        documents = []
        listing_col = self._primary_listing_collection()
        for row in listing_col.aggregate(pipeline):
            source = row["_id"]
            documents.append(
                DocumentInfo(
                    source=source,
                    display_name=row.get("display_name") or self._display_name_from_source(source),
                    file_type=row.get("file_type", "unknown"),
                    category=row.get("category", "general"),
                    total_chunks=row.get("total_chunks", 0),
                    total_chars=row.get("total_chars", 0),
                    document_key=row.get("document_key"),
                    content_hash=row.get("content_hash"),
                    ingested_at=row.get("ingested_at"),
                )
            )

        return DocumentListResponse(
            documents=documents,
            total_docs=len(documents),
        )

    def count_document_by_source(self, source: str) -> int:
        """Count chunks for a document source across neutral/legacy store."""
        neutral_count = self.kb_index.chunks_collection.count_documents({"source": source})
        if neutral_count > 0:
            return neutral_count
        return self.documents_collection.count_documents({"source": source})

    def delete_document_vectors_by_source(self, source: str) -> int:
        """Delete chunks & vectors for a source across all provider spaces."""
        return self.kb_index.delete_by_filter({"source": source})

    def delete_stale_document_vectors_by_source(self, source: str, keep_batch_id: str) -> int:
        """Delete old chunks/vectors for a source after a replacement batch succeeds."""
        return self.kb_index.delete_by_filter({
            "source": source,
            "ingest_batch_id": {"$ne": keep_batch_id},
        })

    def delete_stale_document_vectors_by_document_key(self, document_key: str, keep_batch_id: str) -> int:
        """Delete old chunks/vectors for a stable document key after replacement."""
        return self.kb_index.delete_by_filter({
            "document_key": document_key,
            "ingest_batch_id": {"$ne": keep_batch_id},
        })

    def _existing_sources_by_document_key(self, document_keys: set[str]) -> dict[str, set[str]]:
        if not document_keys:
            return {}

        pipeline = [
            {"$match": {"document_key": {"$in": list(document_keys)}}},
            {"$group": {"_id": "$document_key", "sources": {"$addToSet": "$source"}}},
        ]

        existing: dict[str, set[str]] = {}
        for col in (self.kb_index.chunks_collection, self.documents_collection):
            for row in col.aggregate(pipeline):
                bucket = existing.setdefault(row["_id"], set())
                for source in row.get("sources", []):
                    if source:
                        bucket.add(source)
        return existing

    def _delete_hard_document_by_source(self, source: str) -> tuple[bool, str | None]:
        source_path = self._resolve_deletable_document_path(source)
        if source_path is None or not source_path.exists():
            return False, None

        try:
            if source_path.is_dir():
                shutil.rmtree(source_path)
            else:
                source_path.unlink()

                parent = source_path.parent
                storage_root = self._document_storage_root()
                try:
                    parent.relative_to(storage_root)
                    if parent != storage_root and not any(parent.iterdir()):
                        parent.rmdir()
                except (OSError, ValueError):
                    pass
        except OSError as exc:
            return False, str(exc)

        return True, None

    def delete_document_by_source(self, source: str) -> DocumentDeleteResult:
        """Delete document vectors across all spaces and the stored hard document."""
        deleted_count = self.kb_index.delete_by_filter({"source": source})
        hard_deleted, hard_delete_error = self._delete_hard_document_by_source(source)
        warning = None

        if hard_delete_error:
            warning = f"Vector chunks deleted, but hard document cleanup failed: {hard_delete_error}"

        return DocumentDeleteResult(
            source=source,
            deleted=deleted_count > 0 or hard_deleted,
            deleted_vectors=deleted_count,
            hard_deleted=hard_deleted,
            hard_delete_error=hard_delete_error,
            warning=warning,
        )

    def load_directory(self, folder_path: str) -> list[Document]:
        """Load semua dokumen dalam satu folder."""
        directory = self._resolve_stored_path(folder_path, require_dir=True)
        all_docs = []
        failed = []

        for pattern in self.supported_ext:
            files = glob(str(directory / "**" / pattern), recursive=True)
            for file in files:
                try:
                    docs = self.load_document(file)
                    all_docs.extend(docs)
                    print(f"Loaded {os.path.basename(file)} -> {len(docs)} pages")
                except Exception as exc:
                    failed.append(file)
                    print(f"Failed loading {os.path.basename(file)}: {exc}")

        print(f"Total loaded documents: {len(all_docs)} | failed files: {len(failed)}")
        return all_docs

    def load_urls(self, urls: list[str]) -> list[Document]:
        """Load dari banyak URL sekaligus."""
        clean_urls = [url.strip() for url in urls if str(url or "").strip()]
        loader = WebBaseLoader(clean_urls)
        docs = loader.load()

        for doc in docs:
            source = str(doc.metadata.get("source") or doc.metadata.get("url") or "").strip()
            if not source and len(clean_urls) == 1:
                source = clean_urls[0]

            doc.metadata.update({
                "file_type": "web",
                "source": source,
                "display_name": self._display_name_from_source(source),
                "stored_path": None,
                "content_hash": None,
                "document_key": self._document_key(source),
            })

        return docs

    def ingest_to_mongodb(
        self,
        folder_path: str = None,
        urls: list = None,
        file_paths: list = None,
        category: str = "general",
    ) -> DocumentIngestResult | None:
        """Ingest documents using multi-provider embeddings (Ollama default -> OpenAI -> NVIDIA)."""
        self.refresh_vector_store()
        readiness = self.get_embed_readiness(force=True)
        if not readiness["any_ready"]:
            raise EmbeddingNotReadyError(
                readiness["prompt_message"],
                readiness=readiness,
                ollama_model=readiness["ollama_model"],
                ollama_reachable=readiness["ollama_reachable"],
            )

        clean_category = (category or "").strip() or "general"
        all_docs = []

        if folder_path:
            all_docs += self.load_directory(folder_path)

        if urls:
            all_docs += self.load_urls(urls)

        if file_paths:
            for file_path in file_paths:
                all_docs += self.load_document(file_path)

        if not all_docs:
            print("Tidak ada dokumen yang dimuat")
            return None

        splitter = RecursiveCharacterTextSplitter(
            chunk_size=self.CHUNK_SIZE,
            chunk_overlap=self.CHUNK_OVERLAP,
        )
        chunks = splitter.split_documents(all_docs)
        if not chunks:
            print("Tidak ada chunk yang dibuat")
            return None

        source_chunk_counters: dict[str, int] = {}
        source_stats: dict[str, dict] = {}
        document_keys: set[str] = set()
        sources_by_document_key: dict[str, set[str]] = {}
        ingested_at = datetime.now(timezone.utc).isoformat()
        ingest_batch_id = self._source_id(f"{ingested_at}:{clean_category}")

        for chunk_index, chunk in enumerate(chunks):
            source = str(chunk.metadata.get("source", "")).strip()
            if not source:
                source = f"unknown:{ingest_batch_id}:{chunk_index}"

            content_hash = chunk.metadata.get("content_hash")
            document_key = chunk.metadata.get("document_key") or self._document_key(source, content_hash)
            display_name = chunk.metadata.get("display_name") or self._display_name_from_source(source)
            file_type = chunk.metadata.get("file_type", "unknown")

            source_chunk_index = source_chunk_counters.get(source, 0)
            source_chunk_counters[source] = source_chunk_index + 1
            document_keys.add(document_key)
            sources_by_document_key.setdefault(document_key, set()).add(source)
            chunk_key = compute_chunk_key(ingest_batch_id, source, source_chunk_index)

            chunk.metadata.update({
                "chunk_key": chunk_key,
                "chunk_id": chunk_index,
                "chunk_index": source_chunk_index,
                "document_id": document_key,
                "document_key": document_key,
                "display_name": display_name,
                "source": source,
                "file_type": file_type,
                "category": clean_category,
                "char_count": len(chunk.page_content),
                "ingested_at": ingested_at,
                "ingest_batch_id": ingest_batch_id,
            })

            stats = source_stats.setdefault(
                source,
                {
                    "source": source,
                    "display_name": display_name,
                    "file_type": file_type,
                    "category": clean_category,
                    "total_chunks": 0,
                    "total_chars": 0,
                    "document_key": document_key,
                    "content_hash": content_hash,
                },
            )
            stats["total_chunks"] += 1
            stats["total_chars"] += len(chunk.page_content)

        existing_sources_by_key = self._existing_sources_by_document_key(document_keys)

        provider_used, model_used, _dims, embed_warnings = self.kb_index.embed_with_fallback(chunks)

        replaced_chunks = 0
        for source in source_chunk_counters:
            replaced_chunks += self.delete_stale_document_vectors_by_source(source, ingest_batch_id)

        for document_key in document_keys:
            replaced_chunks += self.delete_stale_document_vectors_by_document_key(document_key, ingest_batch_id)

        warnings = list(embed_warnings)
        for document_key, old_sources in existing_sources_by_key.items():
            current_sources = sources_by_document_key.get(document_key, set())
            for old_source in old_sources - current_sources:
                _, cleanup_error = self._delete_hard_document_by_source(old_source)
                if cleanup_error:
                    warnings.append(f"Failed to cleanup replaced document {old_source}: {cleanup_error}")

        sources = [
            IngestedDocumentInfo(**stats)
            for stats in sorted(source_stats.values(), key=lambda item: (item["display_name"], item["source"]))
        ]

        print(f"Berhasil simpan {len(chunks)} chunks ke MongoDB via {provider_used} ({model_used})")
        return DocumentIngestResult(
            message=f"documents ingested to MongoDB vector store via {provider_used} ({model_used})",
            total_sources=len(sources),
            total_chunks=len(chunks),
            total_chars=sum(item.total_chars for item in sources),
            replaced_chunks=replaced_chunks,
            embedding_provider=provider_used,
            embedding_model=model_used,
            sources=sources,
            warnings=warnings,
        )

    def create_vector_index(self, v_store):
        """Best-effort Atlas vector search index creation (safe no-op on Community Edition)."""
        index_name = self.VECTOR_INDEX_NAME

        try:
            existing_indexes = list(self.documents_collection.list_search_indexes())
            index_exists = any(idx.get("name") == index_name for idx in existing_indexes)

            if index_exists:
                return

            logger.info("Membuat Atlas vector search index '%s'...", index_name)
            v_store.create_vector_search_index(
                dimensions=1536,
                wait_until_complete=30,
            )
        except Exception as exc:
            # MongoDB Community Edition does not support $listSearchIndexes /
            # Atlas Vector Search; LocalVectorSpace handles cosine search natively.
            logger.debug("Skipping Atlas vector index creation on '%s': %s", self.collection_name, exc)
