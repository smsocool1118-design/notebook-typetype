"""Server-side hybrid retrieval shared by notebook and source chat."""

from __future__ import annotations

import asyncio
import hashlib
import re
from collections import defaultdict
from typing import Any

from loguru import logger
from pydantic import BaseModel, Field

from open_notebook.database.repository import ensure_record_id, repo_query
from open_notebook.domain.notebook import Note, Source
from open_notebook.utils import token_count
from open_notebook.utils.chunking import chunk_text
from open_notebook.utils.embedding import generate_embedding


class RetrievalCitation(BaseModel):
    citation_id: str
    source_id: str
    source_title: str
    chunk_id: str | None = None
    chunk_index: int | None = None
    page: int | None = None
    char_start: int | None = None
    char_end: int | None = None
    snippet: str
    relevance: float


class RetrievalResult(BaseModel):
    context: str
    citations: list[RetrievalCitation] = Field(default_factory=list)
    source_revisions: dict[str, str] = Field(default_factory=dict)
    retrieval_mode: str = "none"
    fallback_reason: str | None = None
    token_count: int = 0
    char_count: int = 0


class RetrievalContextService:
    def __init__(
        self,
        *,
        max_tokens: int = 24_000,
        vector_candidates: int = 24,
        text_candidates: int = 24,
    ) -> None:
        self.max_tokens = max_tokens
        self.vector_candidates = vector_candidates
        self.text_candidates = text_candidates

    async def for_source(self, source_id: str, query: str) -> RetrievalResult:
        return await self.build(query=query, source_ids=[source_id])

    async def for_notebook(
        self,
        notebook_id: str,
        query: str,
        context_selection: dict[str, Any] | None = None,
    ) -> RetrievalResult:
        linked = await repo_query(
            "SELECT VALUE in FROM reference WHERE out = $notebook_id",
            {"notebook_id": ensure_record_id(notebook_id)},
        )
        linked_ids = {str(source_id) for source_id in linked}
        selected = (context_selection or {}).get("sources", {})
        if selected:
            source_ids = [
                source_id
                for source_id, mode in selected.items()
                if source_id in linked_ids
                and mode not in {"not in", "exclude", "off", None}
            ]
        else:
            source_ids = sorted(linked_ids)

        note_ids: list[str] = []
        selected_notes = (context_selection or {}).get("notes", {})
        if selected_notes:
            linked_notes = await repo_query(
                "SELECT VALUE in FROM artifact WHERE out = $notebook_id",
                {"notebook_id": ensure_record_id(notebook_id)},
            )
            allowed_notes = {str(note_id) for note_id in linked_notes}
            note_ids = [
                note_id
                for note_id, mode in selected_notes.items()
                if note_id in allowed_notes
                and mode not in {"not in", "exclude", "off", None}
            ]
        return await self.build(query=query, source_ids=source_ids, note_ids=note_ids)

    async def build(
        self,
        *,
        query: str,
        source_ids: list[str],
        note_ids: list[str] | None = None,
    ) -> RetrievalResult:
        fetched_sources = await asyncio.gather(
            *(Source.get(source_id) for source_id in source_ids)
        )
        sources = [source for source in fetched_sources if source]
        if not sources and not note_ids:
            return RetrievalResult(
                context="No source content was selected.",
                fallback_reason="no_sources_selected",
            )

        source_records = [ensure_record_id(source.id) for source in sources if source.id]
        title_by_id = {str(source.id): source.title or "Untitled source" for source in sources}
        revisions = {
            str(source.id): hashlib.sha256((source.full_text or "").encode("utf-8")).hexdigest()
            for source in sources
            if source.full_text
        }

        vector_rows: list[dict[str, Any]] = []
        vector_error: str | None = None
        if source_records:
            try:
                query_embedding = await generate_embedding(query)
                vector_rows = await repo_query(
                    """
                    SELECT id, source, order, chunk_index, char_start, char_end,
                           page, content, content_hash,
                           vector::similarity::cosine(embedding, $embedding) AS relevance
                    FROM source_embedding
                    WHERE source IN $source_ids AND (stale IS NONE OR stale = false)
                    ORDER BY relevance DESC
                    LIMIT $limit
                    """,
                    {
                        "embedding": query_embedding,
                        "source_ids": source_records,
                        "limit": self.vector_candidates,
                    },
                )
            except Exception as exc:
                vector_error = str(exc)
                logger.warning("Vector retrieval unavailable: {}", exc)

        text_rows: list[dict[str, Any]] = []
        if source_records:
            try:
                text_rows = await repo_query(
                    """
                    SELECT id, source, order, chunk_index, char_start, char_end,
                           page, content, content_hash, search::score(1) AS relevance
                    FROM source_embedding
                    WHERE source IN $source_ids AND content @1@ $query
                    ORDER BY relevance DESC
                    LIMIT $limit
                    """,
                    {
                        "source_ids": source_records,
                        "query": query,
                        "limit": self.text_candidates,
                    },
                )
            except Exception as exc:
                logger.warning("BM25 retrieval unavailable: {}", exc)

        fused = self._rrf(vector_rows, text_rows)
        if fused:
            fused = await self._expand_neighbors(fused, source_records)
            mode = "hybrid" if vector_rows and text_rows else "vector" if vector_rows else "bm25"
            fallback_reason = vector_error if not vector_rows and vector_error else None
        else:
            fused = self._fallback_full_text(sources, query)
            mode = "full_text" if fused else "none"
            fallback_reason = vector_error or "no_matching_embeddings"

        context_parts = [
            "Use only the retrieved material below. Cite supporting passages with "
            "their labels such as [C1]. If the material is insufficient, say so."
        ]
        citations: list[RetrievalCitation] = []
        used_tokens = token_count(context_parts[0])
        seen_content: set[str] = set()

        for row in fused:
            if len(citations) >= 24:
                break
            content = str(row.get("content") or "").strip()
            if not content:
                continue
            content_key = str(row.get("content_hash") or hashlib.sha256(content.encode()).hexdigest())
            if content_key in seen_content:
                continue
            source_id = str(row.get("source"))
            citation_id = f"C{len(citations) + 1}"
            block = f"[{citation_id}] {title_by_id.get(source_id, 'Source')}\n{content}"
            block_tokens = token_count(block)
            if used_tokens + block_tokens > self.max_tokens:
                break
            used_tokens += block_tokens
            seen_content.add(content_key)
            context_parts.append(block)
            citations.append(
                RetrievalCitation(
                    citation_id=citation_id,
                    source_id=source_id,
                    source_title=title_by_id.get(source_id, "Untitled source"),
                    chunk_id=str(row.get("id")) if row.get("id") else None,
                    chunk_index=(
                        row.get("chunk_index")
                        if row.get("chunk_index") is not None
                        else row.get("order")
                    ),
                    page=row.get("page"),
                    char_start=row.get("char_start"),
                    char_end=row.get("char_end"),
                    snippet=content[:500],
                    relevance=float(row.get("rrf_score") or row.get("relevance") or 0),
                )
            )

        await self._append_insights_and_notes(
            context_parts, source_records, note_ids or [], used_tokens
        )
        context = "\n\n".join(context_parts)
        has_text = any(source.full_text for source in sources)
        if not citations and not has_text:
            fallback_reason = "source_text_not_loaded"
            context = "The selected sources do not contain loaded document text."

        return RetrievalResult(
            context=context,
            citations=citations,
            source_revisions=revisions,
            retrieval_mode=mode,
            fallback_reason=fallback_reason,
            token_count=token_count(context),
            char_count=len(context),
        )

    @staticmethod
    def _rrf(*ranked_lists: list[dict[str, Any]]) -> list[dict[str, Any]]:
        scores: dict[str, float] = defaultdict(float)
        rows: dict[str, dict[str, Any]] = {}
        for ranked in ranked_lists:
            for rank, row in enumerate(ranked, start=1):
                row_id = str(row.get("id"))
                if not row_id:
                    continue
                scores[row_id] += 1 / (60 + rank)
                rows[row_id] = row
        for row_id, score in scores.items():
            rows[row_id]["rrf_score"] = score
        return sorted(rows.values(), key=lambda row: row.get("rrf_score", 0), reverse=True)

    async def _expand_neighbors(
        self, ranked: list[dict[str, Any]], source_ids: list[Any]
    ) -> list[dict[str, Any]]:
        # Only the immediate neighbours (order ± 1) of already-ranked chunks are
        # needed, so fetch just those instead of loading every chunk of every
        # selected source (which, for a notebook of large documents, pulls the
        # entire embedding table minus vectors into memory on each query).
        wanted_sources = {row.get("source") for row in ranked if row.get("source")}
        wanted_orders: set[int] = set()
        for row in ranked:
            order = int(row.get("order", 0))
            wanted_orders.update((order - 1, order + 1))
        neighbor_rows: list[dict[str, Any]] = []
        if wanted_sources and wanted_orders:
            neighbor_rows = await repo_query(
                """
                SELECT id, source, order, chunk_index, char_start, char_end,
                       page, content, content_hash
                FROM source_embedding
                WHERE source IN $source_ids AND order IN $orders
                """,
                {
                    "source_ids": list(wanted_sources),
                    "orders": list(wanted_orders),
                },
            )
        by_position = {
            (str(row.get("source")), int(row.get("order", 0))): row
            for row in neighbor_rows
        }
        expanded: list[dict[str, Any]] = []
        seen: set[str] = set()
        for row in ranked:
            source_id = str(row.get("source"))
            order = int(row.get("order", 0))
            for position in (order, order - 1, order + 1):
                neighbor = row if position == order else by_position.get((source_id, position))
                if not neighbor:
                    continue
                row_id = str(neighbor.get("id"))
                if row_id in seen:
                    continue
                seen.add(row_id)
                if position != order:
                    neighbor["rrf_score"] = float(row.get("rrf_score", 0)) * 0.85
                expanded.append(neighbor)
        return expanded

    @staticmethod
    def _query_terms(query: str) -> set[str]:
        normalized = query.lower()
        terms = set(re.findall(r"[a-z0-9]{2,}|[\u4e00-\u9fff]{2,}", normalized))
        for segment in re.findall(r"[\u4e00-\u9fff]{2,}", normalized):
            terms.update(segment[index : index + 2] for index in range(len(segment) - 1))
        return terms

    def _fallback_full_text(self, sources: list[Source], query: str) -> list[dict[str, Any]]:
        terms = self._query_terms(query)
        rows = []
        for source in sources:
            for index, content in enumerate(chunk_text(source.full_text or "")):
                lowered = content.lower()
                score = sum(lowered.count(term) for term in terms)
                if score:
                    rows.append(
                        {
                            "source": source.id,
                            "order": index,
                            "chunk_index": index,
                            "content": content,
                            "relevance": score,
                        }
                    )
        return sorted(rows, key=lambda row: row["relevance"], reverse=True)[:24]

    async def _append_insights_and_notes(
        self,
        context_parts: list[str],
        source_ids: list[Any],
        note_ids: list[str],
        used_tokens: int,
    ) -> None:
        extras: list[str] = []
        if source_ids:
            insights = await repo_query(
                "SELECT insight_type, content FROM source_insight "
                "WHERE source IN $source_ids",
                {"source_ids": source_ids},
            )
            dense = [
                row for row in insights if "dense" in str(row.get("insight_type", "")).lower()
            ]
            for row in (dense or insights)[:6]:
                extras.append(f"Source insight ({row.get('insight_type')}):\n{row.get('content', '')}")
        if note_ids:
            notes = await asyncio.gather(*(Note.get(note_id) for note_id in note_ids))
            for note in notes:
                if note and note.content:
                    extras.append(
                        f"Selected note ({note.title or 'Untitled'}):\n{note.content}"
                    )
        for extra in extras:
            extra_tokens = token_count(extra)
            if used_tokens + extra_tokens > self.max_tokens:
                break
            context_parts.append(extra)
            used_tokens += extra_tokens
