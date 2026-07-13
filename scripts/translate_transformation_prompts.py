"""Generate static translations for built-in transformation prompts."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from langchain_core.messages import HumanMessage, SystemMessage

from open_notebook.ai.provision import provision_langchain_model
from open_notebook.domain.transformation_defaults import (
    DEFAULT_PROMPT_TRANSLATIONS,
    SYSTEM_TRANSFORMATION_TRANSLATIONS,
)
from open_notebook.utils.text_utils import extract_text_content

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / "data" / "transformation-prompt-cache"
DESTINATION = (
    ROOT / "open_notebook" / "domain" / "transformation_prompt_translations.py"
)
PLACEHOLDER_RE = re.compile(r"\{\{?[^{}]+\}\}?|%[sdif]")

TARGETS = {
    "vi-VN": "Vietnamese",
    "pt-BR": "Brazilian Portuguese",
    "ja-JP": "Japanese",
    "it-IT": "Italian",
    "fr-FR": "French",
    "ru-RU": "Russian",
    "bn-IN": "Bengali",
    "ca-ES": "Catalan",
    "es-ES": "Spanish",
    "de-DE": "German",
    "pl-PL": "Polish",
    "tr-TR": "Turkish",
    "ko-KR": "Korean",
    "hi-IN": "Hindi",
    "id-ID": "Indonesian",
    "th-TH": "Thai",
    "ar-SA": "Modern Standard Arabic",
    "fa-IR": "Persian",
    "he-IL": "Hebrew",
    "ms-MY": "Malay",
    "nl-NL": "Dutch",
    "sv-SE": "Swedish",
    "nb-NO": "Norwegian Bokmal",
    "da-DK": "Danish",
    "fi-FI": "Finnish",
    "el-GR": "Greek",
    "cs-CZ": "Czech",
    "hu-HU": "Hungarian",
    "ro-RO": "Romanian",
    "uk-UA": "Ukrainian",
}


def source_prompts() -> dict[str, str]:
    prompts = {
        key: translations["en-US"]["prompt"]
        for key, translations in SYSTEM_TRANSFORMATION_TRANSLATIONS.items()
    }
    prompts["default_prompt"] = DEFAULT_PROMPT_TRANSLATIONS["en-US"][
        "transformation_instructions"
    ]
    return prompts


def parse_response(content: str) -> dict[str, str]:
    cleaned = content.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    return json.loads(cleaned[cleaned.find("{") : cleaned.rfind("}") + 1])


def validate(source: dict[str, str], translated: dict[str, Any]) -> None:
    if source.keys() != translated.keys():
        raise ValueError("prompt keys changed during translation")
    for key, value in source.items():
        output = translated[key]
        if not isinstance(output, str) or len(output.strip()) < 30:
            raise ValueError(f"invalid translated prompt: {key}")
        if sorted(PLACEHOLDER_RE.findall(value)) != sorted(
            PLACEHOLDER_RE.findall(output)
        ):
            raise ValueError(f"placeholder mismatch: {key}")


async def translate_locale(
    locale: str,
    language: str,
    source: dict[str, str],
    semaphore: asyncio.Semaphore,
) -> tuple[str, dict[str, str]]:
    cache_file = CACHE / f"{locale}.json"
    if cache_file.exists():
        translated = json.loads(cache_file.read_text(encoding="utf-8"))
        validate(source, translated)
        return locale, translated

    translated: dict[str, str] = {}
    for key, prompt in source.items():
        item_cache = CACHE / locale / f"{key}.txt"
        if item_cache.exists():
            output = item_cache.read_text(encoding="utf-8")
        else:
            instruction = (
                f"Translate this document-analysis system prompt into {language} "
                f"({locale}). Preserve Markdown headings, numbered steps, placeholders, "
                "and technical meaning. Requirements about the output language must refer "
                "to the target language. Return only the translated prompt, without code "
                "fences or commentary."
            )
            async with semaphore:
                last_error: Exception | None = None
                for attempt in range(6):
                    try:
                        model = await provision_langchain_model(
                            instruction + prompt,
                            None,
                            "large_context",
                            max_tokens=12288,
                        )
                        response = await model.ainvoke(
                            [
                                SystemMessage(content=instruction),
                                HumanMessage(content=prompt),
                            ]
                        )
                        output = extract_text_content(response.content).strip()
                        if output.startswith("```") and output.endswith("```"):
                            output = re.sub(r"^```[^\n]*\n?|\n?```$", "", output).strip()
                        validate({key: prompt}, {key: output})
                        item_cache.parent.mkdir(parents=True, exist_ok=True)
                        item_cache.write_text(output, encoding="utf-8")
                        print(f"{locale}: translated {key}")
                        break
                    except Exception as exc:
                        last_error = exc
                        print(f"{locale}.{key}: retry {attempt + 1}/6: {exc}")
                        await asyncio.sleep(min(90, 5 * (2**attempt)))
                else:
                    raise RuntimeError(
                        f"Failed translating {locale}.{key}: {last_error}"
                    )
        translated[key] = output

    validate(source, translated)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    cache_file.write_text(
        json.dumps(translated, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"{locale}: translated transformation prompts")
    return locale, translated


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("locales", nargs="*", choices=sorted(TARGETS))
    parser.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args()
    load_dotenv(ROOT / ".env")
    port_file = ROOT / "data" / "run" / "surrealdb.port"
    if port_file.exists():
        port = port_file.read_text(encoding="ascii").strip()
        os.environ["SURREAL_URL"] = f"ws://127.0.0.1:{port}/rpc"

    selected = args.locales or list(TARGETS)
    source = source_prompts()
    semaphore = asyncio.Semaphore(max(1, args.concurrency))
    results = await asyncio.gather(
        *(
            translate_locale(locale, TARGETS[locale], source, semaphore)
            for locale in selected
        ),
        return_exceptions=True,
    )
    successful = [result for result in results if not isinstance(result, Exception)]
    generated = dict(successful)
    if DESTINATION.exists():
        namespace: dict[str, Any] = {}
        exec(DESTINATION.read_text(encoding="utf-8"), namespace)
        generated = {**namespace.get("GENERATED_PROMPT_TRANSLATIONS", {}), **generated}
    DESTINATION.write_text(
        "# Generated by scripts/translate_transformation_prompts.py\n"
        "GENERATED_PROMPT_TRANSLATIONS = "
        + json.dumps(generated, ensure_ascii=False, indent=2)
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(f"Wrote {DESTINATION}")
    failures = [
        (locale, result)
        for locale, result in zip(selected, results)
        if isinstance(result, Exception)
    ]
    for locale, error in failures:
        print(f"{locale}: FAILED: {error}")
    if failures:
        raise RuntimeError(f"{len(failures)} locale(s) failed")


if __name__ == "__main__":
    asyncio.run(main())
