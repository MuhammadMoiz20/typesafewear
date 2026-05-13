"""Parse the Gemini Gem's 4-variation response.

The Gem returns markdown of the form:

    **Research Summary:**
    ...

    ---

    **Variation A (Proven Performer):** <one-line rationale>

    <prompt body paragraph>

    **Variation B (Style Shift):** ...
    ...

    *[Generate all 4 images]*

    **Which variation resonated most...**

We map by *letter* (A/B/C/D), not by subtitle wording — the Gem may reword
"Cross-Niche Fusion" to "Cross Niche" etc. without breaking us. The body
paragraph (after the rationale + blank line) is what gets fed to image gen
and stored as `prompts.prompt_text`. The rationale is discarded.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

LETTER_TO_VARIATION = {
    "A": "proven_performer",
    "B": "style_shift",
    "C": "mood_pivot",
    "D": "cross_niche",
}

# Capture groups:
#   1: letter (A-D)
#   2: subtitle inside parens (kept for log diagnostics, not stored)
#   3: rationale (rest of the line after the colon)
#   4: prompt body (everything until the next variation marker or terminator)
_VARIATION_RE = re.compile(
    r"\*\*Variation\s+([A-D])\s+\(([^)]+)\)\s*:\*\*\s*(.*?)\n+(.+?)"
    r"(?=\n\s*\*\*Variation\s+[A-D]|\n\s*\*?\[Generate all 4 images\]"
    r"|\n\s*\*\*Which variation|\Z)",
    re.DOTALL,
)


class GemParseError(ValueError):
    """Raised when the Gem response can't be parsed into 4 variations."""


@dataclass(frozen=True)
class GemVariation:
    letter: str             # 'A' .. 'D'
    variation: str          # canonical: 'proven_performer' | 'style_shift' | ...
    subtitle: str           # raw subtitle from parens — diagnostic only
    rationale: str          # one-line headline — discarded for image gen
    prompt_text: str        # what's actually fed to Nano Banana / ChatGPT


def parse_gem_response(text: str, *, require_all_four: bool = True) -> list[GemVariation]:
    """Extract variations from a Gem response. Raises `GemParseError` on under-parse."""
    out: list[GemVariation] = []
    seen_letters: set[str] = set()

    for m in _VARIATION_RE.finditer(text):
        letter = m.group(1).upper()
        if letter in seen_letters:
            continue
        seen_letters.add(letter)
        canonical = LETTER_TO_VARIATION.get(letter)
        if not canonical:
            continue
        body = m.group(4).strip()
        # Drop trailing meta lines if they leaked into the last body:
        # the `---` separator, the [Generate all 4 images] line, the
        # follow-up question.
        body = re.split(
            r"\n\s*(?:---+|\*?\[Generate all 4 images\]|\*\*Which variation)",
            body,
            maxsplit=1,
        )[0]
        body = body.strip()
        if not body:
            continue
        out.append(
            GemVariation(
                letter=letter,
                variation=canonical,
                subtitle=m.group(2).strip(),
                rationale=m.group(3).strip(),
                prompt_text=body,
            )
        )

    if require_all_four and len(out) != 4:
        raise GemParseError(
            f"expected 4 variations, parsed {len(out)} (letters: {sorted(seen_letters)})"
        )
    return out
