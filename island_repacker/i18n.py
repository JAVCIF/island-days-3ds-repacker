"""Interface language (English / Spanish).

Texts are written in English in the code and wrapped in ``t()``. The Spanish
version comes from :mod:`island_repacker.lang_es`. Formatted texts use numbered
fields, e.g. ``t("Exported {0:,} files.", count)``.

The language is read once at start-up: ``auto`` follows the system language.
"""

from __future__ import annotations

LANGUAGES = {"auto": "Automatic (system)", "en": "English", "es": "Español"}
SETTINGS_ORGANIZATION = "JAVCIF"
SETTINGS_APPLICATION = "IslandDays3DSRepacker"
SETTINGS_KEY = "language"

_current = "en"
_table: dict[str, str] = {}


def system_language() -> str:
    """'es' when the operating system is set to Spanish, otherwise 'en'."""

    try:
        from PySide6.QtCore import QLocale

        names = [QLocale.system().name(), *QLocale.system().uiLanguages()]
    except Exception:  # pragma: no cover - Qt missing
        import locale

        names = [locale.getlocale()[0] or ""]
    return "es" if any(str(name).lower().startswith("es") for name in names if name) else "en"


def resolve(choice: str) -> str:
    return system_language() if choice not in ("en", "es") else choice


def set_language(code: str) -> str:
    """Activate 'en', 'es' or 'auto'. Returns the language actually used."""

    global _current, _table
    _current = resolve(code)
    if _current == "es":
        from .lang_es import TRANSLATIONS

        _table = TRANSLATIONS
    else:
        _table = {}
    return _current


def current_language() -> str:
    return _current


def t(text: str, *args, **kwargs) -> str:
    translated = _table.get(text, text)
    if args or kwargs:
        try:
            return translated.format(*args, **kwargs)
        except (IndexError, KeyError, ValueError):
            return text.format(*args, **kwargs)
    return translated


def saved_choice() -> str:
    try:
        from PySide6.QtCore import QSettings

        value = QSettings(SETTINGS_ORGANIZATION, SETTINGS_APPLICATION).value(SETTINGS_KEY, "auto")
    except Exception:  # pragma: no cover
        return "auto"
    return value if value in LANGUAGES else "auto"


def save_choice(choice: str) -> None:
    from PySide6.QtCore import QSettings

    QSettings(SETTINGS_ORGANIZATION, SETTINGS_APPLICATION).setValue(SETTINGS_KEY, choice)
