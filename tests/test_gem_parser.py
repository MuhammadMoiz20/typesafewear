"""Parse the real sample response from the operator's Gem."""

from __future__ import annotations

import pytest

from pod.browser.gem_parser import GemParseError, parse_gem_response

SAMPLE = """**Research Summary:**
Top-performing designs in the developer and software engineering niche show distinct visual patterns: (1) Retro terminal and IDE aesthetics with monospace fonts, (2) Insider coding jokes and self-deprecating imposter syndrome humor, (3) Clean minimalist vector art featuring hardware elements (mechanical keyboards, microchips). Cross-niche intelligence reveals that while developers love insider tech jokes, the popular "vintage outdoors/national park badge" aesthetic and the "anti-hustle mascot" approach are highly underutilized in programming apparel, presenting a massive opportunity for differentiation.

Based on the uploaded reference image, we are targeting a retro, 8-bit terminal aesthetic with a minimalist, high-contrast two-tone color palette. Here are 4 distinct variations exploring this developer-focused concept:

---

**Variation A (Proven Performer):** Uses the dominant retro command-line terminal aesthetic seen in top-selling developer apparel.

A retro terminal window illustration optimized for t-shirt printing with the background being (#D3D3D3). Features a dark charcoal (#333333) classic command prompt window with retro macOS-style red, yellow, and green window control dots in the top left corner. Inside the window, blocky 8-bit pixel typography reads 'HELLO WORLD' in salmon pink (#FF9176), with smaller monospace text above reading '* Welcome to Dev Mode' and below reading 'Press Enter to continue'. The central window is surrounded by minimalist, flat vector geometric starbursts and asterisks floating in the background in the same salmon pink. The layout is centered with 25% built-in negative space on all sides to provide breathing room, printed in solid colors only with absolutely no gradients. Bold, high-contrast elements ensure strong visibility on the fabric. Delivered in a 1080x1080 square format, vector-ready with clean paths, and the entire graphic is strictly contained within frame boundaries with no cropping, cut-off elements, or bleeding edges.

**Variation B (Style Shift):** Tests whether the programming concept works better in a clean, modern, architectural line-art execution.

A bold minimalist line-art illustration optimized for t-shirt printing with the background being (#D3D3D3). Shifts from the flat 8-bit terminal to a sleek, modern wireframe isometric mechanical keyboard. Features a single oversized, floating mechanical keyboard keycap labeled 'ENTER' in clean, modern architectural sans-serif letterforms with tight kerning. Energetic, continuous geometric linework in electric blue (#0FF0FC) and deep indigo (#4B0082) radiates outwards from the central keycap. The composition abandons the literal terminal window for razor-sharp vector clarity, creating a contemporary high-fashion tech aesthetic that contrasts heavily with typical blocky coding designs. Centered layout with generous 25% negative space on all sides, printed in solid colors only for maximum contrast and clean reproduction. Delivered in a 1080x1080 square format, pure vector paths, with the complete graphic fitting precisely within frame boundaries and no elements extending outside the image.

**Variation C (Mood Pivot):** Shifts from a clean, cool tech aesthetic to self-deprecating, chaotic developer humor.

A humorous, character-driven illustration optimized for t-shirt printing with the background being (#D3D3D3). Features a heavily caffeinated, exhausted coffee mug mascot wearing thick-rimmed glasses, frantically typing on a tiny glowing laptop with sweat droplets flying off its rim. Above the mascot, bold retro typography in a slightly jagged, distressed monospace font reads 'IT COMPILES...' and directly below it reads 'PLEASE DO NOT TOUCH IT' in a warning-label style format. This adapts the highly successful self-deprecating anti-hustle pattern from outdoor niches (like "slow hiking club") and translates it perfectly for the frustrating developer experience. Color palette features deep espresso brown (#4B3621), cream (#F5DEB3), and warning red (#FF4500). Centered composition with 20% built-in negative space on all sides, printed in solid colors only without any gradients. Vector format, 1080x1080 square, with all elements perfectly contained within the frame boundaries to prevent any cropping.

**Variation D (Cross-Niche Fusion):** Adapts the retro national park badge aesthetic dominating outdoor/camping designs and translates it for software engineering culture.

A circular badge-style design optimized for t-shirt printing with the background being (#D3D3D3). The composition merges developer coding iconography with national park ranger badge aesthetics, featuring a glowing terminal prompt angle bracket (>) crossed with a mechanical keyboard switch at the center, surrounded by a thick double-ring border. Layered digital sine waves replace traditional mountain silhouettes in the background, with a vintage banner ribbon at the bottom reading 'Est. 1970 - Unix Epoch'. Outer ring typography boldly declares 'Developer Wilderness Explorer' in classic vintage park service lettering. This cross-niche approach borrows the badge structure and authenticity markers that dominate the hiking niche, creating a completely fresh, untapped angle in programmer merchandise. Color palette consists of forest green (#228B22), cream (#F5DEB3), and terminal amber (#FFBF00). Vector format utilizing solid colors only, centered layout with 20% negative space, 1080x1080 square, complete graphic safely contained within frame boundaries.

---

*[Generate all 4 images]*

**Which variation resonated most with you, and what specifically did you like about it? I can create 4 new variations exploring that direction deeper, or blend elements from multiple variations into refined concepts.**
"""


def test_parses_real_sample_four_variations() -> None:
    vs = parse_gem_response(SAMPLE)
    assert [v.letter for v in vs] == ["A", "B", "C", "D"]
    assert [v.variation for v in vs] == [
        "proven_performer",
        "style_shift",
        "mood_pivot",
        "cross_niche",
    ]


def test_variation_a_body_is_image_prompt_not_rationale() -> None:
    vs = parse_gem_response(SAMPLE)
    a = vs[0]
    # Rationale (one-line headline) is extracted separately and NOT in prompt_text.
    assert "dominant retro command-line" in a.rationale
    assert "dominant retro command-line" not in a.prompt_text
    # Body opens with the actual image-gen instruction
    assert a.prompt_text.startswith("A retro terminal window illustration")
    # Body is fully self-contained and does NOT bleed the next variation's marker
    assert "Variation B" not in a.prompt_text
    # Hex code from the body is preserved
    assert "#D3D3D3" in a.prompt_text


def test_variation_d_body_strips_trailing_meta() -> None:
    vs = parse_gem_response(SAMPLE)
    d = vs[3]
    assert d.variation == "cross_niche"
    assert "Generate all 4 images" not in d.prompt_text
    assert "Which variation" not in d.prompt_text
    assert d.prompt_text.endswith("no elements extending outside the image.") or \
           d.prompt_text.endswith("within frame boundaries.")


def test_under_parse_raises() -> None:
    truncated = SAMPLE.split("**Variation C")[0]
    with pytest.raises(GemParseError):
        parse_gem_response(truncated)


def test_under_parse_relaxed_returns_partial() -> None:
    truncated = SAMPLE.split("**Variation C")[0]
    vs = parse_gem_response(truncated, require_all_four=False)
    assert [v.letter for v in vs] == ["A", "B"]


def test_letter_mapping_resilient_to_subtitle_changes() -> None:
    altered = SAMPLE.replace("(Cross-Niche Fusion)", "(Whatever Reword)")
    vs = parse_gem_response(altered)
    # Letter D should still map to cross_niche regardless of subtitle text.
    assert vs[3].variation == "cross_niche"
    assert vs[3].subtitle == "Whatever Reword"
