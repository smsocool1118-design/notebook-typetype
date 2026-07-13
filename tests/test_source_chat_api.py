import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from api.routers.source_chat import stream_source_chat_response
from open_notebook.utils.retrieval_context import RetrievalResult


@pytest.mark.asyncio
async def test_stream_source_chat_response_only_emits_new_ai_message():
    prior_messages = [
        HumanMessage(content="old question"),
        AIMessage(content="old answer"),
    ]
    new_human = HumanMessage(content="new question")
    new_ai = AIMessage(content="new answer")

    fake_state = SimpleNamespace(values={"messages": prior_messages.copy()})
    fake_result = {
        "messages": prior_messages + [new_human, new_ai],
        "context_indicators": {"sources": ["source:1"], "insights": [], "notes": []},
    }
    invoke_mock = AsyncMock(return_value=fake_result)

    with patch(
        "api.routers.source_chat.source_chat_graph.aget_state",
        AsyncMock(return_value=fake_state),
    ), patch(
        "api.routers.source_chat.ensure_source_chat_graph_ready",
        AsyncMock(),
    ), patch(
        "api.routers.source_chat.source_chat_graph.ainvoke",
        invoke_mock,
    ), patch(
        "api.routers.source_chat.RetrievalContextService.for_source",
        AsyncMock(
            return_value=RetrievalResult(
                context="[C1] retrieved content",
                retrieval_mode="hybrid",
            )
        ),
    ):
        chunks = []
        async for chunk in stream_source_chat_response(
            session_id="chat_session:1",
            source_id="source:1",
            message="new question",
            locale="zh-CN",
        ):
            chunks.append(chunk)

    events = [
        json.loads(chunk.removeprefix("data: ").strip())
        for chunk in chunks
        if chunk.startswith("data: ")
    ]
    ai_events = [event for event in events if event["type"] == "ai_message"]

    assert len(ai_events) == 1
    assert ai_events[0]["content"] == "new answer"
    assert any(event["type"] == "retrieval" for event in events)
    assert invoke_mock.await_args.kwargs["input"]["locale"] == "zh-CN"
