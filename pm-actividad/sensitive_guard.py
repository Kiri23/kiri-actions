"""Sensitive-text guard redacting financial amounts and account digit runs.

Used by `engine.py` before rendering commit messages or PR/issue titles into a
daily activity draft. Human-authored `**Notas**` blocks are never passed here.
"""

from __future__ import annotations

import re

ACT_REDACTED = "(mensaje omitido por la guardia)"

_MONTHS = (
    r"enero|febrero|marzo|abril|mayo|junio|julio|agosto|sept?iembre|octubre|noviembre|diciembre|"
    r"ene|feb|mar|abr|may|jun|jul|ago|sep|sept|oct|nov|dic|"
    r"january|february|march|april|june|july|august|september|october|november|december|"
    r"jan|apr|aug|dec"
)
_STRIP_FIRST = (
    re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?Z?)?(?!\d)"),
    re.compile(
        r"(?<![0-9a-f])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9a-f])",
        re.IGNORECASE,
    ),
    re.compile(r"(?<![\w.,])v?\d+(?:\.\d+){2,}(?![\w.,]|,\d)"),
    re.compile(r"^\s*\d{1,2}[.)]\s"),
)
_MONEY_PATTERNS = (
    (re.compile(r"\$\s?\d|\d\s?\$"), "monto con $"),
    (re.compile(r"€\s?\d|\d\s?€"), "monto con €"),
    (re.compile(r"(?<![\d.,])\d{1,3}(?:[.,]\d{3})+(?:[.,]\d{2})?(?![\d])"), "número con miles (monto)"),
    (re.compile(r"(?<![\d.,])\d+[.,]\d{2}(?![\d])"), "número con centavos (monto)"),
)
_SENSITIVE_TRIGGER = re.compile(
    r"\b(?:cuentas?|tarjetas?|terminad[ao]s?\s+en|termina\s+en|ending|routing|acct|account|card|"
    r"pagu[eé]|pag(?:o|os|ar|ado|ada|amos)|usd|saldo|balance|deuda|debo|monto|ahorr(?:o|os|é|e))\b|\$|€",
    re.IGNORECASE,
)
_SAFE_HEX = re.compile(r"(?<![\w])(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}(?![\w])")
_SAFE_ISSUE = re.compile(r"#\d{1,5}(?!\d)")
_SAFE_YEAR_CTX = re.compile(
    rf"\b(?:de|del|en|año|in|of|{_MONTHS}|Q[1-4])\s+(?:19|20)\d{{2}}(?!\d)",
    re.IGNORECASE,
)
_SAFE_UNIT = re.compile(
    r"(?<![\w.])\d+(?:\.\d+)?\s?(?:px|ms|dpi|fps|kb|mb|gb|tb|kib|mib|gib|hz|khz|mhz|ghz)\b",
    re.IGNORECASE,
)
_DIGIT_RUN = re.compile(r"(?<!\d)\d{4,}(?!\d)")


def _find_line_sensitive_matches(line: str) -> list[str]:
    cleaned = line
    for rx in _STRIP_FIRST:
        cleaned = rx.sub(" ", cleaned)
    hits = [f"{why}: {m.group(0)!r}" for rx, why in _MONEY_PATTERNS for m in rx.finditer(cleaned)]
    triggers = list(_SENSITIVE_TRIGGER.finditer(cleaned))
    for match in triggers:
        window = cleaned[max(0, match.start() - 25) : match.end() + 25]
        if re.search(r"\d", window):
            hits.append(f"número cerca de {match.group(0)!r}: {window.strip()!r}")
    if not triggers:
        for rx in (_SAFE_HEX, _SAFE_ISSUE, _SAFE_YEAR_CTX, _SAFE_UNIT):
            cleaned = rx.sub(" ", cleaned)
    for match in _DIGIT_RUN.finditer(cleaned):
        hits.append(f"corrida de {len(match.group(0))} dígitos: {match.group(0)!r}")
    return hits


def find_sensitive_matches(text: str | None) -> list[str]:
    """Return suspicious fragments (empty list means safe to publish)."""
    hits: list[str] = []
    for line in (text or "").splitlines():
        hits.extend(_find_line_sensitive_matches(line))
    return hits


def redact_if_sensitive(text: str | None) -> str:
    """Take the first line of free text; replace with a placeholder if the guard triggers."""
    first = ((text or "").strip().splitlines() or [""])[0].strip() or "(sin mensaje)"
    return ACT_REDACTED if find_sensitive_matches(first) else first
