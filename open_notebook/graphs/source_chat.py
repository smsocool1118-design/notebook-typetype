import asyncio
from typing import Annotated, Any, Dict, List, Optional

import aiosqlite
from ai_prompter import Prompter
from langchain_core.messages import SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from typing_extensions import TypedDict

from open_notebook.ai.provision import provision_langchain_model
from open_notebook.config import LANGGRAPH_CHECKPOINT_FILE
from open_notebook.domain.notebook import Source, SourceInsight
from open_notebook.exceptions import OpenNotebookError
from open_notebook.utils import clean_thinking_content
from open_notebook.utils.error_classifier import classify_error
from open_notebook.utils.text_utils import extract_text_content


class SourceChatState(TypedDict):
    messages: Annotated[list, add_messages]
    source_id: str
    source: Optional[Dict[str, Any]]
    insights: Optional[List[SourceInsight]]
    context: Optional[str]
    model_override: Optional[str]
    locale: str
    context_indicators: Optional[Dict[str, List[str]]]
    citations: Optional[List[Dict[str, Any]]]
    source_revisions: Optional[Dict[str, str]]
    retrieval_mode: Optional[str]
    fallback_reason: Optional[str]


async def call_model_with_source_context(
    state: SourceChatState, config: RunnableConfig
) -> dict:
    try:
        source_id = state.get("source_id")
        if not source_id:
            raise ValueError("source_id is required in state")
        source_data = state.get("source")
        if not source_data:
            source_record = await Source.get(source_id)
            if not source_record:
                raise ValueError(f"Source '{source_id}' not found")
            source_data = {"id": source_record.id, "title": source_record.title}

        context = state.get("context") or "No document passages were retrieved."
        context_indicators = state.get("context_indicators") or {
            "sources": [str(source_data.get("id") or source_id)],
            "insights": [],
            "notes": [],
        }
        prompt_data = {
            "source": source_data,
            "insights": [],
            "context": context,
            "context_indicators": context_indicators,
            "locale": state.get("locale", "en-US"),
        }
        system_prompt = Prompter(prompt_template="source_chat/system").render(
            data=prompt_data
        )
        payload = [SystemMessage(content=system_prompt)] + state.get("messages", [])
        model_id = config.get("configurable", {}).get("model_id") or state.get(
            "model_override"
        )
        model = await provision_langchain_model(
            str(payload), model_id, "chat", max_tokens=8192
        )
        ai_message = await model.ainvoke(payload)
        content = extract_text_content(ai_message.content)
        cleaned = clean_thinking_content(content)
        cleaned_message = ai_message.model_copy(update={"content": cleaned})
        return {
            "messages": cleaned_message,
            "context": context,
            "context_indicators": context_indicators,
            "citations": state.get("citations", []),
            "source_revisions": state.get("source_revisions", {}),
            "retrieval_mode": state.get("retrieval_mode"),
            "fallback_reason": state.get("fallback_reason"),
        }
    except OpenNotebookError:
        raise
    except Exception as exc:
        error_class, user_message = classify_error(exc)
        raise error_class(user_message) from exc


connection: aiosqlite.Connection | None = None
memory: AsyncSqliteSaver | None = None
_ready = False
_ready_lock = asyncio.Lock()


async def ensure_source_chat_graph_ready() -> None:
    global _ready, connection, memory
    if _ready:
        return
    async with _ready_lock:
        if not _ready:
            connection = await aiosqlite.connect(LANGGRAPH_CHECKPOINT_FILE)
            await connection.execute("PRAGMA journal_mode=WAL")
            await connection.execute("PRAGMA busy_timeout=5000")
            memory = AsyncSqliteSaver(connection)
            await memory.setup()
            source_chat_graph.checkpointer = memory
            _ready = True


async def close_source_chat_graph() -> None:
    global _ready, connection, memory
    if _ready and connection:
        await connection.close()
        source_chat_graph.checkpointer = None
        connection = None
        memory = None
        _ready = False

source_chat_state = StateGraph(SourceChatState)
source_chat_state.add_node("source_chat_agent", call_model_with_source_context)
source_chat_state.add_edge(START, "source_chat_agent")
source_chat_state.add_edge("source_chat_agent", END)
source_chat_graph = source_chat_state.compile()
