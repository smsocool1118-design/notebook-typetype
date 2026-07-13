"""Generate complete static locale resources with the configured language model."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from langchain_core.messages import HumanMessage, SystemMessage

from open_notebook.ai.provision import provision_langchain_model
from open_notebook.utils.text_utils import extract_text_content

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"
CACHE = ROOT / "data" / "translation-cache"
PLACEHOLDER_RE = re.compile(r"\{\{?[^{}]+\}\}?|%[sdif]")

TARGETS = {
    "vi-VN": ("Vietnamese", "viVN"),
    "ko-KR": ("Korean", "koKR"),
    "hi-IN": ("Hindi", "hiIN"),
    "id-ID": ("Indonesian", "idID"),
    "th-TH": ("Thai", "thTH"),
    "ar-SA": ("Modern Standard Arabic", "arSA"),
    "fa-IR": ("Persian", "faIR"),
    "he-IL": ("Hebrew", "heIL"),
    "ms-MY": ("Malay", "msMY"),
    "nl-NL": ("Dutch", "nlNL"),
    "sv-SE": ("Swedish", "svSE"),
    "nb-NO": ("Norwegian Bokmal", "nbNO"),
    "da-DK": ("Danish", "daDK"),
    "fi-FI": ("Finnish", "fiFI"),
    "el-GR": ("Greek", "elGR"),
    "cs-CZ": ("Czech", "csCZ"),
    "hu-HU": ("Hungarian", "huHU"),
    "ro-RO": ("Romanian", "roRO"),
    "uk-UA": ("Ukrainian", "ukUA"),
}


def load_english_resource() -> dict[str, Any]:
    script = (
        "const ts=require('./node_modules/typescript');"
        "const fs=require('fs');"
        "const source=fs.readFileSync("
        "'./src/lib/locales/en-US/index.ts','utf8');"
        "const output=ts.transpileModule(source,{compilerOptions:{"
        "module:ts.ModuleKind.CommonJS,target:ts.ScriptTarget.ES2020}}).outputText;"
        "const loaded={exports:{}};"
        "new Function('exports','module','require',output)("
        "loaded.exports,loaded,require);"
        "console.log(JSON.stringify(loaded.exports.enUS));"
    )
    result = subprocess.run(
        ["node", "-e", script],
        cwd=FRONTEND,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
        timeout=30,
    )
    return json.loads(result.stdout.strip().splitlines()[-1])


def strings(value: Any, path: str = "") -> dict[str, str]:
    if isinstance(value, str):
        return {path: value}
    if isinstance(value, dict):
        output: dict[str, str] = {}
        for key, child in value.items():
            output.update(strings(child, f"{path}.{key}" if path else key))
        return output
    return {}


def replace_strings(
    value: Any, translated: dict[str, str], path: str = ""
) -> Any:
    if isinstance(value, str):
        return translated[path]
    if isinstance(value, dict):
        return {
            key: replace_strings(
                child, translated, f"{path}.{key}" if path else key
            )
            for key, child in value.items()
        }
    return value


def validate_translation(source: Any, translated: Any) -> None:
    source_strings = strings(source)
    translated_strings = strings(translated)
    if source_strings.keys() != translated_strings.keys():
        missing = sorted(source_strings.keys() - translated_strings.keys())
        extra = sorted(translated_strings.keys() - source_strings.keys())
        raise ValueError(f"key mismatch: missing={missing[:5]}, extra={extra[:5]}")
    for path, source_value in source_strings.items():
        expected = sorted(PLACEHOLDER_RE.findall(source_value))
        actual = sorted(PLACEHOLDER_RE.findall(translated_strings[path]))
        if expected != actual:
            raise ValueError(
                f"placeholder mismatch at {path}: expected={expected}, actual={actual}"
            )


def parse_json_response(content: str) -> Any:
    cleaned = content.strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end < start:
        raise ValueError("model response did not contain a JSON object")
    return json.loads(cleaned[start : end + 1])


def mask_placeholders(value: str, index: int) -> tuple[str, dict[str, str]]:
    replacements: dict[str, str] = {}
    masked = value
    for placeholder_index, placeholder in enumerate(PLACEHOLDER_RE.findall(value)):
        marker = f"__PH_{index}_{placeholder_index}__"
        masked = masked.replace(placeholder, marker, 1)
        replacements[marker] = placeholder
    return masked, replacements


def parse_numbered_response(
    content: str,
    source: Any,
    placeholder_maps: list[dict[str, str]],
) -> Any:
    source_strings = list(strings(source).items())
    values = parse_numbered_values(
        content,
        [value for _, value in source_strings],
        placeholder_maps,
    )
    return replace_strings(
        source,
        {
            path: value
            for (path, _), value in zip(source_strings, values, strict=True)
        },
    )


def parse_numbered_values(
    content: str,
    source_values: list[str],
    placeholder_maps: list[dict[str, str]],
) -> list[str]:
    by_index: dict[int, str] = {}
    for raw_line in content.strip().splitlines():
        match = re.match(r"^\s*(\d+)\s*(?:\t|\|)\s?(.*)$", raw_line)
        if not match:
            continue
        by_index[int(match.group(1))] = match.group(2).replace("\\n", "\n")
    if set(by_index) != set(range(len(source_values))):
        raise ValueError(
            f"numbered response mismatch: expected={len(source_values)}, "
            f"actual={len(by_index)}"
        )
    translated: list[str] = []
    for index, source_value in enumerate(source_values):
        output = by_index[index]
        for marker, placeholder in placeholder_maps[index].items():
            output = output.replace(marker, placeholder)
        expected = set(PLACEHOLDER_RE.findall(source_value))
        for unexpected in set(PLACEHOLDER_RE.findall(output)) - expected:
            if unexpected.startswith("{") and unexpected.endswith("}"):
                output = output.replace(unexpected, f"({unexpected.strip('{}')})")
        actual = set(PLACEHOLDER_RE.findall(output))
        if expected != actual:
            raise ValueError(
                f"placeholder mismatch at item {index}: "
                f"expected={sorted(expected)}, actual={sorted(actual)}"
            )
        translated.append(output)
    return translated


def split_translation_batches(
    entries: list[tuple[str, str]],
    max_chars: int = 6000,
    max_items: int = 60,
) -> list[list[tuple[str, str]]]:
    batches: list[list[tuple[str, str]]] = []
    current: list[tuple[str, str]] = []
    current_chars = 0
    for entry in entries:
        entry_chars = len(entry[1]) + 16
        if current and (
            len(current) >= max_items or current_chars + entry_chars > max_chars
        ):
            batches.append(current)
            current = []
            current_chars = 0
        current.append(entry)
        current_chars += entry_chars
    if current:
        batches.append(current)
    return batches


async def translate_large_section(
    locale: str,
    language: str,
    key: str,
    source: Any,
    semaphore: asyncio.Semaphore,
) -> Any:
    entries = list(strings(source).items())
    batches = split_translation_batches(entries)

    async def translate_batch(
        batch_id: str,
        batch_index: int,
        batch: list[tuple[str, str]],
    ) -> dict[str, str]:
        batch_cache = CACHE / locale / f"{key}__batch_{batch_id}.json"
        source_values = [value for _, value in batch]
        if batch_cache.exists():
            cached = json.loads(batch_cache.read_text(encoding="utf-8"))
            if set(cached) == {path for path, _ in batch}:
                for path, source_value in batch:
                    if sorted(PLACEHOLDER_RE.findall(source_value)) != sorted(
                        PLACEHOLDER_RE.findall(cached[path])
                    ):
                        break
                else:
                    return cached

        masked = [
            mask_placeholders(value, index)
            for index, value in enumerate(source_values)
        ]
        placeholder_maps = [item[1] for item in masked]
        escaped_values = [item[0].replace("\n", "\\n") for item in masked]
        numbered_payload = "\n".join(
            f"{index}\t{value}"
            for index, value in enumerate(escaped_values)
        )
        system = (
            f"Translate each numbered software UI string into {language} ({locale}). "
            "Return exactly one line per input as INDEX<TAB>TRANSLATION. "
            "Keep the same indexes and order. Escape embedded newlines as \\n. "
            "Preserve placeholder markers, URLs, Markdown, keyboard shortcuts, "
            "model identifiers, and Open Notebook. Do not add commentary."
        )
        last_error: Exception | None = None
        max_attempts = 1 if len(batch) > 1 else 5
        for attempt in range(max_attempts):
            try:
                async with semaphore:
                    model = await provision_langchain_model(
                        system + numbered_payload,
                        None,
                        "large_context",
                        max_tokens=16384,
                    )
                    response = await model.ainvoke(
                        [
                            SystemMessage(content=system),
                            HumanMessage(content=numbered_payload),
                        ]
                    )
                values = parse_numbered_values(
                    extract_text_content(response.content),
                    source_values,
                    placeholder_maps,
                )
                translated = {
                    path: value
                    for (path, _), value in zip(batch, values, strict=True)
                }
                batch_cache.parent.mkdir(parents=True, exist_ok=True)
                batch_cache.write_text(
                    json.dumps(translated, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                print(
                    f"{locale}: translated {key} batch "
                    f"{batch_index + 1}/{len(batches)}"
                )
                return translated
            except Exception as exc:
                last_error = exc
                print(
                    f"{locale}: retry {key} batch {batch_index + 1} "
                    f"({attempt + 1}/{max_attempts}): {exc}"
                )
                await asyncio.sleep(min(60, 2 ** (attempt + 1)))

        if len(batch) > 1:
            midpoint = len(batch) // 2
            print(
                f"{locale}: splitting {key} batch {batch_index + 1} "
                f"after repeated failures"
            )
            left, right = await asyncio.gather(
                translate_batch(f"{batch_id}a", batch_index, batch[:midpoint]),
                translate_batch(f"{batch_id}b", batch_index, batch[midpoint:]),
            )
            return {**left, **right}

        raise RuntimeError(
            f"Failed translating {locale}.{key} batch {batch_index + 1}: "
            f"{last_error}"
        )

    translated_batches = await asyncio.gather(
        *(
            translate_batch(str(index), index, batch)
            for index, batch in enumerate(batches)
        )
    )
    translated_strings = {
        path: value
        for translated_batch in translated_batches
        for path, value in translated_batch.items()
    }
    translated = replace_strings(source, translated_strings)
    validate_translation(source, translated)
    return translated


async def translate_section(
    locale: str,
    language: str,
    key: str,
    source: Any,
    semaphore: asyncio.Semaphore,
) -> Any:
    cache_file = CACHE / locale / f"{key}.json"
    if cache_file.exists():
        translated = json.loads(cache_file.read_text(encoding="utf-8"))
        validate_translation(source, translated)
        return translated

    payload = json.dumps(source, ensure_ascii=False, separators=(",", ":"))
    if len(payload) > 3000:
        translated = await translate_large_section(
            locale, language, key, source, semaphore
        )
        validate_translation(source, translated)
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(
            json.dumps(translated, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"{locale}: assembled {key}")
        return translated
    system = (
        f"You are a professional software localization translator. Translate every "
        f"user-facing string value in the JSON object into {language} ({locale}). "
        "Keep all JSON keys and nesting exactly unchanged. Preserve placeholders such "
        "as {count}, {{name}}, %s, URLs, Markdown syntax, keyboard shortcuts, model "
        "identifiers, and the product name Open Notebook. Use natural concise UI language. "
        "Do not omit or add keys. Return valid JSON only, without code fences."
    )

    async with semaphore:
        last_error: Exception | None = None
        for attempt in range(5):
            try:
                model = await provision_langchain_model(
                    system + payload,
                    None,
                    "large_context",
                    max_tokens=16384,
                )
                if attempt < 2:
                    messages = [
                        SystemMessage(content=system),
                        HumanMessage(content=payload),
                    ]
                    response = await model.ainvoke(messages)
                    translated = parse_json_response(
                        extract_text_content(response.content)
                    )
                else:
                    source_strings = list(strings(source).values())
                    masked = [
                        mask_placeholders(value, index)
                        for index, value in enumerate(source_strings)
                    ]
                    placeholder_maps = [item[1] for item in masked]
                    escaped_values = [
                        item[0].replace("\n", "\\n") for item in masked
                    ]
                    numbered_payload = "\n".join(
                        f"{index}\t{value}"
                        for index, value in enumerate(escaped_values)
                    )
                    numbered_system = (
                        f"Translate each numbered UI string into {language} ({locale}). "
                        "Return exactly one line per input as INDEX<TAB>TRANSLATION. "
                        "Keep the same indexes and order. Escape embedded newlines as "
                        r"\n. Preserve placeholders, URLs, Markdown, keyboard shortcuts, "
                        "model identifiers, and Open Notebook. Do not add commentary."
                    )
                    model = await provision_langchain_model(
                        numbered_system + numbered_payload,
                        None,
                        "large_context",
                        max_tokens=16384,
                    )
                    response = await model.ainvoke(
                        [
                            SystemMessage(content=numbered_system),
                            HumanMessage(content=numbered_payload),
                        ]
                    )
                    translated = parse_numbered_response(
                        extract_text_content(response.content),
                        source,
                        placeholder_maps,
                    )
                validate_translation(source, translated)
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(
                    json.dumps(translated, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                print(f"{locale}: translated {key}")
                return translated
            except Exception as exc:
                last_error = exc
                print(f"{locale}: retry {key} ({attempt + 1}/5): {exc}")
                await asyncio.sleep(min(60, 2 ** (attempt + 1)))
        raise RuntimeError(f"Failed translating {locale}.{key}: {last_error}")


async def translate_locale(
    locale: str,
    english: dict[str, Any],
    semaphore: asyncio.Semaphore,
) -> None:
    language, variable = TARGETS[locale]
    tasks = [
        translate_section(locale, language, key, value, semaphore)
        for key, value in english.items()
    ]
    translated_values = await asyncio.gather(*tasks)
    translated = dict(zip(english.keys(), translated_values))
    validate_translation(english, translated)

    output = (
        f"export const {variable} = "
        + json.dumps(translated, ensure_ascii=False, indent=2)
        + " as const\n"
    )
    destination = FRONTEND / "src" / "lib" / "locales" / locale / "index.ts"
    destination.write_text(output, encoding="utf-8", newline="\n")
    print(f"{locale}: wrote {destination}")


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
    english = load_english_resource()
    selected = args.locales or list(TARGETS)
    semaphore = asyncio.Semaphore(max(1, args.concurrency))
    results = await asyncio.gather(
        *(translate_locale(locale, english, semaphore) for locale in selected),
        return_exceptions=True,
    )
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
