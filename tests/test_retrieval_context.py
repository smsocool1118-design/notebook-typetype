from unittest.mock import AsyncMock, patch

import pytest

from open_notebook.domain.notebook import Source
from open_notebook.utils.retrieval_context import RetrievalContextService


def test_rrf_combines_vector_and_text_rankings():
    vector = [{"id": "source_embedding:1"}, {"id": "source_embedding:2"}]
    text = [{"id": "source_embedding:2"}, {"id": "source_embedding:3"}]

    fused = RetrievalContextService._rrf(vector, text)

    assert fused[0]["id"] == "source_embedding:2"
    assert len(fused) == 3


def test_full_text_fallback_searches_beyond_document_start():
    service = RetrievalContextService()
    source = Source(
        id="source:1",
        title="Long document",
        full_text=("unrelated material " * 1000) + "伏吟反吟用于判断岁运吉凶。",
    )

    rows = service._fallback_full_text([source], "伏吟反吟如何判断")

    assert rows
    assert "伏吟反吟" in rows[0]["content"]
    assert rows[0]["order"] > 0


@pytest.mark.asyncio
async def test_build_returns_citations_and_source_revision():
    source = Source(id="source:1", title="Test source", full_text="relevant text")
    vector_row = {
        "id": "source_embedding:1",
        "source": "source:1",
        "order": 7,
        "content": "Relevant passage from the document.",
        "relevance": 0.91,
    }

    with (
        patch.object(Source, "get", AsyncMock(return_value=source)),
        patch(
            "open_notebook.utils.retrieval_context.generate_embedding",
            AsyncMock(return_value=[0.1, 0.2]),
        ),
        patch(
            "open_notebook.utils.retrieval_context.repo_query",
            AsyncMock(side_effect=[[vector_row], [], [vector_row], []]),
        ),
    ):
        result = await RetrievalContextService(max_tokens=1000).for_source(
            "source:1", "relevant question"
        )

    assert result.retrieval_mode == "vector"
    assert result.citations[0].citation_id == "C1"
    assert result.citations[0].chunk_index == 7
    assert "[C1]" in result.context
    assert result.source_revisions["source:1"]
