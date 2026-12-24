"""
"Especificaciones en la página" text → the format the store page reads.

The page shows "Título:" as a heading, "Clave: valor" as a spec row, "- texto"
as a bullet and anything else as a paragraph. People paste from ChatGPT or
Word, with "## Título", "**Material:** PET", "• texto" or a heading without its
colon; before 2026-12-24 those showed raw and were retyped by hand (dozens of edits
in one week). This turns them into the page's format when the text is saved.

Mirrored by normalizeStoreText in impag-admin-app src/utils/storeDescription.ts
(the preview). Keep both, and their shared CASES tests, the same.
"""

import re
from typing import Optional

_RULE = re.compile(r"^(?:[-*_=]\s?){3,}$")
_HASHES = re.compile(r"^(?:#\s+|#{2,6}\s*)(.*?)\s*#*$")
_BOLD_LINE = re.compile(r"^\*\*([^*]+)\*\*\s*(:?)$")
_BOLD = re.compile(r"\*\*([^*]+)\*\*")
_BULLET = re.compile(r"^[*•●▪]\s+")
# The page only reads "Título:" as a heading without digits, dashes or colons.
_CAN_BE_HEADING = re.compile(r"^[^:\-\d]+$")
_ENDS_SENTENCE = re.compile(r"[.!?,;…]$")
# Emoji that open a section (✅ 📏 💡…), not the ones that mark a list item (✔ ➤…).
_SECTION_EMOJI = re.compile(
    "^(?![\u2611\u2713\u2714\u2717\u2718\u2794\u279c\u27a4])"
    "[\U0001f300-\U0001faff\u2600-\u27bf\u2b00-\u2bff\u2300-\u23ff]"
)
_KNOWN_HEADING = re.compile(
    r"^(?:beneficios|especificaciones|aplicaciones|caracter[ií]sticas|ventajas|descripci[oó]n)"
    r"(?: (?:y|e) [a-záéíóúñ]+| t[eé]cnicas| principales| generales)*$",
    re.I,
)
HEADING_MAX = 60


def _clean(line: str) -> tuple[Optional[str], bool]:
    """(line without Markdown, or None to drop it; whether it was marked as a heading)."""
    if _RULE.match(line):
        return None, False
    heading = False
    m = _HASHES.match(line)
    if m:
        line, heading = m.group(1), True
    m = _BOLD_LINE.match(line)
    if m:
        line = m.group(1).strip() + m.group(2)
        heading = heading or (
            len(line) <= HEADING_MAX and not _ENDS_SENTENCE.search(line)
        )
    line = _BULLET.sub("- ", _BOLD.sub(r"\1", line)).strip()
    if heading and not line:
        return None, False
    return line, heading


def normalize_store_text(value: str) -> str:
    rows = []
    for raw in (value or "").splitlines():
        line, heading = _clean(" ".join(raw.split()))
        if line is not None:
            rows.append((line, heading))

    filled = [i for i, (line, _) in enumerate(rows) if line]
    out = [line for line, _ in rows]
    for pos, i in enumerate(filled):
        line, heading = rows[i]
        if not heading and pos + 1 < len(filled) and len(line) <= HEADING_MAX:
            before = rows[filled[pos - 1]][0] if pos else ""
            after = rows[filled[pos + 1]][0]
            # Emoji lines in a row are a list ("✅ Fácil", "💧 Ahorra agua").
            alone = not _SECTION_EMOJI.match(after) and not (
                _SECTION_EMOJI.match(before) and ":" not in before
            )
            heading = bool(_KNOWN_HEADING.match(line)) or (
                bool(_SECTION_EMOJI.match(line))
                and alone
                and not _ENDS_SENTENCE.search(line)
            )
        if heading and _CAN_BE_HEADING.match(line):
            out[i] = f"{line}:"
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()
