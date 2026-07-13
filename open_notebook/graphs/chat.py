import asyncio
from typing import Annotated, Any, Optional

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
from open_notebook.exceptions import OpenNotebookError
from open_notebook.utils import clean_thinking_content
from open_notebook.utils.error_classifier import classify_error
from open_notebook.utils.text_utils import extract_text_content


class ThreadState(TypedDict):
    messages: Annotated[list, add_messages]
    notebook: Optional[dict[str, Any]]
    context: Optional[str]
    context_config: Optional[dict]
    model_override: Optional[str]
    citations: Optional[list[dict[str, Any]]]
    source_revisions: Optional[dict[str, str]]
    retrieval_mode: Optional[str]
    fallback_reason: Optional[str]


async def call_model_with_messages(state: ThreadState, config: RunnableConfig) -> dict:
    try:
        system_prompt = Prompter(prompt_template="chat/system").render(data=state)  # type: ignore[arg-type]
        payload = [SystemMessage(content=system_prompt)] + state.get("messages", [])
        model_id = config.get("configurable", {}).get("model_id") or state.get(
            "model_override"
        )

        model = await provision_langchain_model(
            str(payload), model_id, "chat", max_tokens=8192
        )
        ai_message = await model.ainvoke(payload)

        # Clean thinking content from AI response (e.g., <think>...</think> tags)
        content = extract_text_content(ai_message.content)
        cleaned_content = clean_thinking_content(content)
        cleaned_message = ai_message.model_copy(update={"content": cleaned_content})

        return {
            "messages": cleaned_message,
            "citations": state.get("citations", []),
            "source_revisions": state.get("source_revisions", {}),
            "retrieval_mode": state.get("retrieval_mode"),
            "fallback_reason": state.get("fallback_reason"),
        }
    except OpenNotebookError:
        raise
    except Exception as e:
        error_class, user_message = classify_error(e)
        raise error_class(user_message) from e


connection: aiosqlite.Connection | None = None
memory: AsyncSqliteSaver | None = None
_ready = False
_ready_lock = asyncio.Lock()


async def ensure_chat_graph_ready() -> None:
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
            graph.checkpointer = memory
            _ready = True


async def close_chat_graph() -> None:
    global _ready, connection, memory
    if _ready and connection:
        await connection.close()
        graph.checkpointer = None
        connection = None
        memory = None
        _ready = False

agent_state = StateGraph(ThreadState)
agent_state.add_node("agent", call_model_with_messages)
agent_state.add_edge(START, "agent")
agent_state.add_edge("agent", END)
graph = agent_state.compile()
