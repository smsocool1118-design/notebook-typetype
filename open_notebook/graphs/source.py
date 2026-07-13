import operator
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from content_core import extract_content
from content_core.common import ProcessSourceState
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.types import Send
from loguru import logger
from typing_extensions import Annotated, TypedDict

from open_notebook.ai.models import Model, ModelManager
from open_notebook.domain.content_settings import ContentSettings
from open_notebook.domain.notebook import Asset, Source
from open_notebook.domain.transformation import Transformation
from open_notebook.graphs.transformation import graph as transform_graph

TEXT_FALLBACK_ENCODINGS = (
    "utf-8-sig",
    "gb18030",
    "gbk",
    "utf-16",
    "utf-16-le",
    "utf-16-be",
    "big5",
)


def _should_fallback_text_extraction(
    content_state: Dict[str, Any], error: Exception
) -> bool:
    file_path = str(content_state.get("file_path") or "")
    if Path(file_path).suffix.lower() != ".txt":
        return False

    message = str(error).lower()
    error_name = type(error).__name__.lower()
    return "codec can't decode" in message or "unicode" in error_name


def _read_text_file_with_fallbacks(file_path: str) -> tuple[str, str]:
    errors: list[str] = []
    for encoding in TEXT_FALLBACK_ENCODINGS:
        try:
            with open(file_path, "r", encoding=encoding) as file:
                return file.read(), encoding
        except UnicodeDecodeError as exc:
            errors.append(f"{encoding}: {exc}")

    tried = ", ".join(TEXT_FALLBACK_ENCODINGS)
    raise ValueError(
        f"Could not decode text file '{file_path}' using supported encodings: {tried}"
    )


def _extract_text_file_with_fallback(content_state: Dict[str, Any]) -> ProcessSourceState:
    file_path = str(content_state.get("file_path") or "")
    if not file_path:
        raise ValueError("Text file fallback requires a file_path")

    content, encoding = _read_text_file_with_fallbacks(file_path)
    path = Path(file_path)
    return ProcessSourceState(
        file_path=file_path,
        url=str(content_state.get("url") or ""),
        delete_source=bool(content_state.get("delete_source", False)),
        title=path.stem,
        source_type="upload",
        identified_type="text/plain",
        identified_provider="local_fallback",
        metadata={"encoding": encoding},
        content=content,
        document_engine=content_state.get("document_engine"),
        url_engine=content_state.get("url_engine"),
        output_format=content_state.get("output_format"),
        audio_provider=content_state.get("audio_provider"),
        audio_model=content_state.get("audio_model"),
    )


class SourceState(TypedDict):
    content_state: ProcessSourceState
    apply_transformations: List[Transformation]
    source_id: str
    notebook_ids: List[str]
    source: Source
    transformation: Annotated[list, operator.add]
    locale: str
    embed: bool
    embedding_command_id: str


class TransformationState(TypedDict):
    source: Source
    transformation: Transformation
    locale: str


def _transformation_chunks(content: str) -> list[str]:
    chunk_size = int(os.getenv("TRANSFORMATION_CHUNK_CHARS", "20000"))
    overlap = min(1000, chunk_size // 10)
    if len(content) <= chunk_size:
        return [content]
    chunks = []
    start = 0
    while start < len(content):
        end = min(len(content), start + chunk_size)
        chunks.append(content[start:end])
        if end >= len(content):
            break
        start = end - overlap
    return chunks


async def _run_transformation_map_reduce(
    content: str,
    transformation: Transformation,
    locale: str,
) -> str:
    chunks = _transformation_chunks(content)
    if len(chunks) == 1:
        result = await transform_graph.ainvoke(
            {
                "input_text": content,
                "transformation": transformation,
                "locale": locale,
            }
        )
        return result["output"]

    mapped_outputs = []
    for index, chunk in enumerate(chunks, start=1):
        result = await transform_graph.ainvoke(
            {
                "input_text": (
                    f"Document part {index} of {len(chunks)}:\n\n{chunk}"
                ),
                "transformation": transformation,
                "locale": locale,
            }
        )
        mapped_outputs.append(result["output"])

    reduce_input = "\n\n".join(
        f"Partial result {index}:\n{output}"
        for index, output in enumerate(mapped_outputs, start=1)
    )
    reduced = await transform_graph.ainvoke(
        {
            "input_text": (
                "Combine these partial document results into one coherent final result. "
                "Remove repetition and preserve important details.\n\n" + reduce_input
            ),
            "transformation": transformation,
            "locale": locale,
        }
    )
    return reduced["output"]


async def content_process(state: SourceState) -> dict:
    source_id = state.get("source_id")
    source = await Source.get(source_id) if source_id else None
    if source:
        source.processing = {
            **(source.processing or {}),
            "stage": "extracting",
            "progress": 10,
            "started_at": (source.processing or {}).get("started_at")
            or datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        await source.save()

    try:
        content_settings = await ContentSettings.get_instance()
    except Exception as exc:
        logger.warning("Could not load content settings; using defaults: {}", exc)
        content_settings = ContentSettings()
    content_state: Dict[str, Any] = state["content_state"]  # type: ignore[assignment]

    content_state["url_engine"] = (
        content_settings.default_content_processing_engine_url or "auto"
    )
    content_state["document_engine"] = (
        content_settings.default_content_processing_engine_doc or "auto"
    )
    content_state["output_format"] = "markdown"

    # Add speech-to-text model configuration from Default Models
    try:
        model_manager = ModelManager()
        defaults = await model_manager.get_defaults()
        if defaults.default_speech_to_text_model:
            stt_model = await Model.get(defaults.default_speech_to_text_model)
            if stt_model:
                content_state["audio_provider"] = stt_model.provider
                content_state["audio_model"] = stt_model.name
                logger.debug(
                    f"Using speech-to-text model: {stt_model.provider}/{stt_model.name}"
                )
    except Exception as e:
        logger.warning(f"Failed to retrieve speech-to-text model configuration: {e}")
        # Continue without custom audio model (content-core will use its default)

    try:
        processed_state = await extract_content(content_state)
    except Exception as e:
        if _should_fallback_text_extraction(content_state, e):
            logger.warning(
                f"UTF-8 text extraction failed for {content_state.get('file_path')}; "
                "trying local encoding fallbacks"
            )
            processed_state = _extract_text_file_with_fallback(content_state)
        else:
            raise

    # content-core signals a soft extraction failure (e.g. an unreachable or
    # invalid URL) by returning title="Error" and content prefixed with
    # "Failed to extract content:" instead of raising. Detect that sentinel and
    # raise so the job is marked failed and the source becomes retryable, rather
    # than being saved as a "completed" source whose body is the error string.
    if processed_state.title == "Error" and (processed_state.content or "").startswith(
        "Failed to extract content:"
    ):
        raise ValueError(
            "Could not extract content from this source. "
            "The URL or file may be unreachable, invalid, or in an unsupported format."
        )

    if not processed_state.content or not processed_state.content.strip():
        url = processed_state.url or ""
        if url and ("youtube.com" in url or "youtu.be" in url):
            raise ValueError(
                "Could not extract content from this YouTube video. "
                "No transcript or subtitles are available. "
                "Try configuring a Speech-to-Text model in Settings "
                "to transcribe the audio instead."
            )
        if Path(str(content_state.get("file_path") or "")).suffix.lower() == ".pdf":
            raise ValueError(
                "ocr_required: This PDF contains no extractable text. "
                "Run OCR on the scanned document and retry."
            )
        raise ValueError(
            "empty_content: Could not extract any text content from this source. "
            "The content may be empty, inaccessible, or in an unsupported format."
        )

    if source:
        source.processing = {
            **(source.processing or {}),
            "stage": "extracted",
            "progress": 35,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        await source.save()

    return {"content_state": processed_state}


async def save_source(state: SourceState) -> dict:
    content_state = state["content_state"]

    # Get existing source using the provided source_id
    source = await Source.get(state["source_id"])
    if not source:
        raise ValueError(f"Source with ID {state['source_id']} not found")

    # Update the source with processed content
    existing_asset = getattr(source, "asset", None) or Asset()
    existing_asset.url = content_state.url or existing_asset.url
    existing_asset.file_path = content_state.file_path or existing_asset.file_path
    source.asset = existing_asset
    source.full_text = content_state.content

    # Preserve user-set title; only overwrite placeholder or empty titles
    if content_state.title and (not source.title or source.title == "Processing..."):
        source.title = content_state.title

    await source.save()

    # NOTE: Notebook associations are created by the API immediately for UI responsiveness
    # No need to create them here to avoid duplicate edges

    embedding_command_id = ""
    if state["embed"]:
        if source.full_text and source.full_text.strip():
            logger.debug("Embedding content for vector search")
            source.processing = {
                **(source.processing or {}),
                "stage": "embedding",
                "progress": 45,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            await source.save()
            embedding_command_id = await source.vectorize()
        else:
            logger.warning(
                f"Source {source.id} has no text content to embed, skipping vectorization"
            )

    return {
        "source": source,
        "embedding_command_id": embedding_command_id,
    }


def trigger_transformations(state: SourceState, config: RunnableConfig) -> List[Send]:
    if len(state["apply_transformations"]) == 0:
        return []

    to_apply = state["apply_transformations"]
    logger.debug(f"Applying transformations {to_apply}")

    return [
        Send(
            "transform_content",
            {
                "source": state["source"],
                "transformation": t,
                "locale": state.get("locale", "en-US"),
            },
        )
        for t in to_apply
    ]


async def transform_content(state: TransformationState) -> Optional[dict]:
    source = state["source"]
    content = source.full_text
    if not content:
        return None
    transformation: Transformation = state["transformation"]
    locale = state.get("locale", "en-US")
    localized_fields = transformation.resolve_localized_fields(locale)

    source.processing = {
        **(source.processing or {}),
        "stage": "transforming",
        "progress": 65,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    await source.save()

    logger.debug(f"Applying transformation {localized_fields['name']}")
    output = await _run_transformation_map_reduce(
        content,
        transformation,
        locale,
    )
    await source.add_insight(localized_fields["title"], output)
    return {
        "transformation": [
            {
                "output": output,
                "transformation_name": transformation.name,
            }
        ]
    }


# Create and compile the workflow
workflow = StateGraph(SourceState)

# Add nodes
workflow.add_node("content_process", content_process)
workflow.add_node("save_source", save_source)
workflow.add_node("transform_content", transform_content)
# Define the graph edges
workflow.add_edge(START, "content_process")
workflow.add_edge("content_process", "save_source")
workflow.add_conditional_edges(
    "save_source", trigger_transformations, ["transform_content"]
)
workflow.add_edge("transform_content", END)

# Compile the graph
source_graph = workflow.compile()
