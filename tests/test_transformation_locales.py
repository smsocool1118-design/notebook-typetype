from open_notebook.domain.transformation_defaults import (
    DEFAULT_PROMPT_TRANSLATIONS,
    SUPPORTED_TRANSFORMATION_LOCALES,
    SYSTEM_TRANSFORMATION_TRANSLATIONS,
)


def test_every_system_transformation_has_complete_locale_fields():
    required = {"name", "title", "description", "prompt"}
    failures = []
    for system_key, translations in SYSTEM_TRANSFORMATION_TRANSLATIONS.items():
        for locale in SUPPORTED_TRANSFORMATION_LOCALES:
            fields = translations.get(locale, {})
            missing = sorted(
                field for field in required if not str(fields.get(field, "")).strip()
            )
            if missing:
                failures.append(f"{system_key}.{locale}: {', '.join(missing)}")
    assert failures == []


def test_default_prompt_has_every_supported_locale():
    missing = [
        locale
        for locale in SUPPORTED_TRANSFORMATION_LOCALES
        if not DEFAULT_PROMPT_TRANSLATIONS.get(locale, {}).get(
            "transformation_instructions"
        )
    ]
    assert missing == []
