"""Locale catalogue (L10N-01..13). The 100 codes are exactly the v3 template catalogue.
Coverage is measured from the shared message catalogues; nothing is reported as translated
unless every key exists in that locale's file (L10N-11/12)."""
from __future__ import annotations

import json
import os
from pathlib import Path

LOCALES = ["en", "es", "zh-Hans", "hi", "ar", "fr", "pt", "ru", "bn", "id", "ur", "de", "ja", "sw", "mr", "te", "tr",
           "ta", "vi", "ko", "it", "th", "gu", "fa", "pl", "uk", "pa", "ml", "jv", "nl", "ro", "hu", "el", "cs", "sv",
           "fi", "he", "da", "no", "sk", "bg", "sr", "hr", "lt", "lv", "et", "sl", "ca", "eu", "gl", "af", "am", "az",
           "be", "bs", "cy", "eo", "fil", "ha", "hy", "ig", "is", "ka", "kk", "km", "kn", "ku", "ky", "lo", "mk", "mn",
           "my", "ne", "or", "ps", "si", "sq", "su", "tg", "tk", "tl", "uz", "yo", "zu", "xh", "so", "rw", "mg", "ny",
           "sn", "st", "tn", "ts", "wo", "yi", "ceb", "hmn", "bho", "mai", "sat"]
assert len(LOCALES) == 100 and len(set(LOCALES)) == 100

RTL = {"ar", "fa", "he", "ps", "ur", "yi"}
FALLBACK = "en"

MESSAGES_DIR = Path(os.getenv("AAV_MESSAGES_DIR", Path(__file__).resolve().parents[2] / "shared" / "i18n"))


def fallback_chain(locale: str) -> list[str]:
    chain = [locale]
    if "-" in locale:
        chain.append(locale.split("-")[0])
    if FALLBACK not in chain:
        chain.append(FALLBACK)
    return chain


def coverage() -> list[dict]:
    base_file = MESSAGES_DIR / f"{FALLBACK}.json"
    base = json.loads(base_file.read_text(encoding="utf-8")) if base_file.exists() else {}
    keys = set(base)
    out = []
    for loc in LOCALES:
        f = MESSAGES_DIR / f"{loc}.json"
        msgs = json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
        present = keys & {k for k, v in msgs.items() if isinstance(v, str) and v.strip()}
        pct = round(100 * len(present) / len(keys), 1) if keys else 0.0
        out.append({"locale": loc, "direction": "rtl" if loc in RTL else "ltr", "keys_total": len(keys),
                    "keys_translated": len(present), "coverage_pct": pct,
                    "status": "complete" if keys and present == keys else ("partial" if present else "unavailable"),
                    "fallback_chain": fallback_chain(loc)})
    return out


def _load(locale: str) -> dict:
    f = MESSAGES_DIR / f"{locale}.json"
    if not f.exists():
        return {}
    return {k: v for k, v in json.loads(f.read_text(encoding="utf-8")).items() if isinstance(v, str) and v.strip()}


def base_messages() -> dict:
    return _load(FALLBACK)


def file_messages(locale: str) -> dict:
    """Catalogue file of a locale without its metadata keys (keys starting with '_')."""
    return {k: v for k, v in _load(locale).items() if not k.startswith("_")}


def file_meta(locale: str) -> dict:
    f = MESSAGES_DIR / f"{locale}.json"
    if not f.exists():
        return {}
    meta = json.loads(f.read_text(encoding="utf-8")).get("_meta")
    return meta if isinstance(meta, dict) else {}


_PH = __import__("re").compile(r"\{\s*([A-Za-z_][A-Za-z0-9_]*)")


def placeholders(text: str) -> list[str]:
    return sorted(set(_PH.findall(text)))


# A separate, deliberately-small catalogue for the backend's OWN generated text (the assistant's
# rules-based fallback answer and help topics) -- NOT the shared/i18n/<locale>.json UI catalogue above,
# which coverage()/the locale-catalogue API promise is 100% complete across all 100 locales (enforced by
# test_locale_catalogue_coverage_and_fallback) and is populated through tools/i18n_translate.py's
# real translation engines (Claude, m2m100, madlad, or a vendor's file). Adding keys there without
# actually running that pipeline for all 100 locales would make that completeness claim false. This
# catalogue makes no such claim: a key with no translation for a locale simply falls back to English
# through the exact same fallback_chain, same as any other missing/partial locale would, and is meant
# to be filled in over time the same way (a future tools/i18n_translate.py --catalogue assistant run,
# or hand translation) without that being a blocking requirement for shipping a new backend message.
ASSISTANT_MESSAGES_DIR = Path(os.getenv("AAV_ASSISTANT_MESSAGES_DIR",
                                        Path(__file__).resolve().parents[2] / "shared" / "i18n" / "assistant"))


def _load_assistant(locale: str) -> dict:
    f = ASSISTANT_MESSAGES_DIR / f"{locale}.json"
    if not f.exists():
        return {}
    return {k: v for k, v in json.loads(f.read_text(encoding="utf-8")).items() if isinstance(v, str) and v.strip()}


def t(locale: str, key: str, **params) -> str:
    """Look up key in the assistant message catalogue through locale's fallback_chain (exact locale,
    then its base language if it has a region/script subtag, then FALLBACK) and substitute **params
    with str.format_map. Used for the backend's own generated text (e.g. the assistant's rules-based
    fallback answer, help topics) so it respects the caller's language the same way an LLM-generated
    answer already does.

    Returns the key itself, unresolved, if no locale in the chain has it (including FALLBACK) --
    visibly wrong rather than silently blank, and never raises on a missing/extra placeholder (a
    stale translation is a translation problem to fix in the catalogue, not a 500 for the caller)."""
    for loc in fallback_chain(locale):
        msgs = _load_assistant(loc)
        if key in msgs:
            try:
                return msgs[key].format_map(_SafeDict(params))
            except (ValueError, KeyError, IndexError):
                continue   # malformed substitution in this locale's translation -- try the next one
    return key


class _SafeDict(dict):
    """format_map() support that leaves an unknown {placeholder} as literal text instead of raising,
    so a translation that's missing one of the caller's params degrades visibly, not with a 500."""
    def __missing__(self, key):
        return "{" + key + "}"
