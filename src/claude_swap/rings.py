"""Usage rings for a terminal: one ring per plan, as ``cswap rings`` prints them.

A port of the usage rail in the Paradev desktop app, whose rules are kept:

* one ring per subscription;
* at most two concentric tracks, for the account-wide windows only
  (per-model windows are left off), and when a plan reports more than two,
  the two that are fullest, in the order the plan reports them;
* the first of them is the outer track;
* a track is toned normal below 70% used, warning from 70 and danger from 90;
* Claude first (the live login leading), then Codex, then Gemini, with the
  provider's mark in the middle of the ring.

The ring is drawn in braille, eight dots to a character cell. A cell is twice
as tall as it is wide and holds two dots by four, so the dots sit on a square
grid and a circle comes out round. Each track is a band of that grid. The used
part of a track is filled to the band's full width, clockwise from twelve
o'clock; the rest is a line one dot wide down its middle, so the two read
apart with colour off. Colour comes from
``printer``, which leaves it out under ``NO_COLOR`` and when stdout is not a
terminal.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from datetime import datetime, timezone

from claude_swap import oauth
from claude_swap.json_output import SCHEMA_VERSION
from claude_swap.plans import (
    CLAUDE,
    CODEX,
    GEMINI,
    PROVIDERS,
    STATUS_NOT_INSTALLED,
    STATUS_OK,
    STATUS_TOKEN_EXPIRED,
    PlanUsage,
    PlanWindow,
    plan_to_json,
)
from claude_swap.printer import bold_accent, bolded, dimmed, muted, reddened, yellowed

RING_ROWS = 7
RING_COLS = 2 * RING_ROWS  # square in dots: 4 per row down, 2 per column across
MAX_TRACKS = 2

WARNING_PCT = 70.0
DANGER_PCT = 90.0

# In dots. A band two dots thick, and five dots from one track to the next so
# the two never run together.
_BAND = 2.2
_TRACK_STEP = 5.0
_TRACE_HALF_WIDTH = 0.55

_BRAILLE_BASE = 0x2800
# Bit of the dot at (column, row) inside one cell.
_DOT_BITS = ((0x01, 0x02, 0x04, 0x40), (0x08, 0x10, 0x20, 0x80))

_COMPACT = "○◔◑◕●"

_MARKS = {CODEX: "Cx", GEMINI: "Ge"}

_GAP = "   "
_ACCOUNT_WIDTH = 28
# A stored Claude reading older than this is shown with its age.
_AGE_NOTE_S = 120.0

_Styler = Callable[[str], str]


def tone(used_percent: float) -> str:
    """``normal``, ``warning`` (70 and up) or ``danger`` (90 and up)."""
    if used_percent >= DANGER_PCT:
        return "danger"
    if used_percent >= WARNING_PCT:
        return "warning"
    return "normal"


def _plain(text: str) -> str:
    return text


_TONE_STYLES: dict[str, _Styler] = {
    "normal": _plain,
    "warning": yellowed,
    "danger": reddened,
}


def _clamped(used_percent: float) -> float:
    if not isinstance(used_percent, (int, float)) or math.isnan(used_percent):
        return 0.0
    return min(100.0, max(0.0, float(used_percent)))


def ring_windows(plan: PlanUsage) -> tuple[PlanWindow, ...]:
    """The windows a plan's ring shows, outer track first.

    None for a plan that is not readable.
    """
    if plan.status != STATUS_OK:
        return ()
    wide = [
        w for w in plan.windows
        if not w.scoped and math.isfinite(w.used_percent)
    ]
    if len(wide) <= MAX_TRACKS:
        return tuple(wide)
    fullest = sorted(wide, key=lambda w: w.used_percent, reverse=True)[:MAX_TRACKS]
    return tuple(w for w in wide if any(w is kept for kept in fullest))


def compact_glyph(used_percent: float) -> str:
    """One character for a table row: an empty to full circle, unstyled."""
    return _COMPACT[min(4, int((_clamped(used_percent) + 12.5) // 25))]


def compact_ring(used_percent: float) -> str:
    """:func:`compact_glyph` in its tone."""
    return _TONE_STYLES[tone(_clamped(used_percent))](compact_glyph(used_percent))


def mark(plan: PlanUsage) -> str:
    """The two characters in the middle of a plan's ring."""
    if plan.provider == CLAUDE:
        slot = plan.label.rpartition(" ")[2]
        if not slot.isdigit():
            return "C"  # the row that says no account is added
        return f"C{slot}" if len(slot) == 1 else slot[-2:]
    return _MARKS.get(plan.provider, plan.label[:2])


def ring_lines(
    used: Sequence[float], centre: str = "", *, rows: int = RING_ROWS
) -> list[str]:
    """Draw one ring: ``rows`` lines of ``2 * rows`` characters.

    ``used`` holds the percent used per track, outer first; tracks past the
    second are not drawn, and no track at all draws one empty track.
    ``centre`` is printed in the middle, cut to two characters.
    """
    tracks = [_clamped(pct) for pct in used[:MAX_TRACKS]]
    cols = 2 * rows
    size = 4 * rows  # dots per side
    mid = (size - 1) / 2
    outer = mid + 0.1
    bands = [
        (outer - index * _TRACK_STEP - _BAND, outer - index * _TRACK_STEP)
        for index in range(max(1, len(tracks)))
    ]

    bits = [[0] * cols for _ in range(rows)]
    # The outermost filled track with a dot in the cell gives it its tone.
    filled_by: list[list[int | None]] = [[None] * cols for _ in range(rows)]
    for y in range(size):
        for x in range(size):
            dx, dy = x - mid, y - mid
            distance = math.hypot(dx, dy)
            for index, (inner_edge, outer_edge) in enumerate(bands):
                if not inner_edge <= distance <= outer_edge:
                    continue
                turn = (math.atan2(dx, -dy) % math.tau) / math.tau
                pct = tracks[index] if index < len(tracks) else 0.0
                filled = turn * 100.0 < pct
                on_trace = (
                    abs(distance - (inner_edge + outer_edge) / 2) <= _TRACE_HALF_WIDTH
                )
                if filled or on_trace:
                    row, col = y // 4, x // 2
                    bits[row][col] |= _DOT_BITS[x % 2][y % 4]
                    if filled and filled_by[row][col] is None:
                        filled_by[row][col] = index
                break

    label = centre[:2]
    label_row = rows // 2
    label_start = (cols - len(label)) // 2
    lines = []
    for row in range(rows):
        parts: list[str] = []
        run = ""
        run_style: _Styler = _plain

        def flush() -> None:
            nonlocal run
            if run:
                parts.append(run_style(run))
                run = ""

        for col in range(cols):
            if row == label_row and label_start <= col < label_start + len(label):
                char, style = label[col - label_start], bolded
            elif not bits[row][col]:
                char, style = " ", _plain
            else:
                char = chr(_BRAILLE_BASE + bits[row][col])
                track = filled_by[row][col]
                style = dimmed if track is None else _TONE_STYLES[tone(tracks[track])]
            if style is not run_style:
                flush()
                run_style = style
            run += char
        flush()
        lines.append("".join(parts))
    return lines


def ordered(plans: Sequence[PlanUsage]) -> list[PlanUsage]:
    """Claude accounts with the live login first, then Codex, then Gemini.

    Otherwise each group keeps the order it came in.
    """
    def rank(plan: PlanUsage) -> tuple[int, bool]:
        provider = (
            PROVIDERS.index(plan.provider)
            if plan.provider in PROVIDERS
            else len(PROVIDERS)
        )
        return provider, not plan.active

    return sorted(plans, key=rank)


def plans_payload(plans: Sequence[PlanUsage]) -> dict:
    """``cswap rings --json``: every plan with the tracks its ring shows."""
    return {
        "schemaVersion": SCHEMA_VERSION,
        "plans": [
            {
                **plan_to_json(plan),
                "rings": [
                    {
                        "id": w.id,
                        "usedPercent": w.used_percent,
                        "tone": tone(w.used_percent),
                    }
                    for w in ring_windows(plan)
                ],
            }
            for plan in ordered(plans)
        ],
    }


def _status_text(plan: PlanUsage) -> str:
    if plan.status == STATUS_NOT_INSTALLED:
        return "not installed"
    if plan.status == STATUS_TOKEN_EXPIRED:
        return plan.detail or "token expired"
    return plan.detail or "usage unavailable"


def _block(plan: PlanUsage, now: datetime) -> list[tuple[str, str]]:
    """One plan as ``(plain, styled)`` lines: the ring, then its text."""
    windows = ring_windows(plan)
    centre = mark(plan)
    plain_ring = ring_lines([w.used_percent for w in windows], centre)
    # The plain copy only measures width, and a ring is the same width on every line.
    block = [(" " * RING_COLS, line) for line in plain_ring]

    title, styled_title = plan.label, bolded(plan.label)
    if plan.plan:
        title += f" · {plan.plan}"
        styled_title += muted(f" · {plan.plan}")
    if plan.active:
        title += " (active)"
        styled_title += " " + bold_accent("(active)")
    block.append((title, styled_title))
    if plan.account:
        account = plan.account
        if len(account) > _ACCOUNT_WIDTH:
            account = account[: _ACCOUNT_WIDTH - 1] + "…"
        block.append((account, muted(account)))

    if not windows:
        text = _status_text(plan)
        block.append((text, dimmed(text)))
        return block
    for w in windows:
        figure = f"{w.label} {_clamped(w.used_percent):.0f}%"
        plain = f"○ {figure}"
        styled = f"{compact_ring(w.used_percent)} {figure}"
        if w.resets_at is not None:
            clock = oauth.reset_clock_string(w.resets_at, now)
            plain += f" · resets {clock}"
            styled += dimmed(f" · resets {clock}")
        block.append((plain, styled))
    if plan.age_seconds is not None and plan.age_seconds >= _AGE_NOTE_S:
        note = f"read {oauth.format_countdown(plan.age_seconds)} ago"
        block.append((note, dimmed(note)))
    return block


def render_plans(
    plans: Sequence[PlanUsage], *, width: int = 80, now: datetime | None = None
) -> str:
    """Every plan's ring side by side, wrapped to ``width`` columns.

    Under each ring: the plan, the account, and one line per track with its
    percent used and when it resets.
    """
    if not plans:
        return "No plans to show."
    now = now or datetime.now(timezone.utc)
    blocks = [_block(plan, now) for plan in ordered(plans)]
    widths = [max(len(plain) for plain, _ in block) for block in blocks]

    rows: list[list[int]] = [[]]
    used = 0
    for index, block_width in enumerate(widths):
        needed = block_width + (len(_GAP) if rows[-1] else 0)
        if rows[-1] and used + needed > width:
            rows.append([])
            used, needed = 0, block_width
        rows[-1].append(index)
        used += needed

    out: list[str] = []
    for row in rows:
        if out:
            out.append("")
        for line_no in range(max(len(blocks[i]) for i in row)):
            cells = []
            for i in row:
                plain, styled = (
                    blocks[i][line_no] if line_no < len(blocks[i]) else ("", "")
                )
                cells.append(styled + " " * (widths[i] - len(plain)))
            out.append(_GAP.join(cells).rstrip())
    return "\n".join(out)
