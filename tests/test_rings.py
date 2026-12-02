"""Tests for the terminal usage rings (rings.py)."""

from __future__ import annotations

import math
from datetime import datetime, timezone

import pytest

from claude_swap import printer, rings
from claude_swap.plans import PlanUsage, PlanWindow

NOW = datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc)


def _w(id: str, used: float, *, scoped: bool = False, resets_at=None) -> PlanWindow:
    return PlanWindow(id=id, label=id, used_percent=used, resets_at=resets_at, scoped=scoped)


def _plan(provider: str = "codex", label: str = "Codex", windows=(), **kwargs) -> PlanUsage:
    return PlanUsage(provider=provider, label=label, windows=tuple(windows), **kwargs)


def _dots(text: str) -> int:
    """Raised braille dots in ``text``."""
    return sum(
        bin(ord(ch) - 0x2800).count("1") for ch in text if 0x2800 <= ord(ch) <= 0x28FF
    )


def _quadrant_dots(lines: list[str]) -> dict[str, int]:
    rows, cols = len(lines), len(lines[0])
    out = {"top-right": 0, "bottom-right": 0, "bottom-left": 0, "top-left": 0}
    for r, line in enumerate(lines):
        if r == rows // 2:
            continue  # the middle row straddles both halves
        for c, ch in enumerate(line):
            side = "right" if c >= cols // 2 else "left"
            half = "top" if r < rows // 2 else "bottom"
            out[f"{half}-{side}"] += _dots(ch)
    return out


class TestTone:
    @pytest.mark.parametrize(
        "pct, expected",
        [(0, "normal"), (69.9, "normal"), (70, "warning"), (89.9, "warning"),
         (90, "danger"), (100, "danger"), (140, "danger")],
    )
    def test_bands(self, pct, expected):
        assert rings.tone(pct) == expected


class TestRingWindows:
    def test_up_to_two_account_wide_windows_in_host_order(self):
        plan = _plan(windows=[_w("five_hour", 10), _w("seven_day", 40)])
        assert [w.id for w in rings.ring_windows(plan)] == ["five_hour", "seven_day"]

    def test_model_scoped_windows_are_left_out(self):
        plan = _plan(windows=[
            _w("five_hour", 10), _w("seven_day", 40), _w("scoped:Fable", 99, scoped=True),
        ])
        assert [w.id for w in rings.ring_windows(plan)] == ["five_hour", "seven_day"]

    def test_more_than_two_keeps_the_two_fullest_in_host_order(self):
        plan = _plan("gemini", "Gemini", windows=[
            _w("gemini-5h", 5), _w("gemini-weekly", 60), _w("3p-5h", 80), _w("3p-weekly", 20),
        ])
        assert [w.id for w in rings.ring_windows(plan)] == ["gemini-weekly", "3p-5h"]

    def test_an_unreadable_plan_has_no_tracks(self):
        plan = _plan(status="token_expired", windows=[_w("five_hour", 10)])
        assert rings.ring_windows(plan) == ()


class TestCompactRing:
    @pytest.mark.parametrize(
        "pct, glyph",
        [(-5, "○"), (0, "○"), (12, "○"), (13, "◔"), (25, "◔"), (50, "◑"),
         (75, "◕"), (87, "◕"), (88, "●"), (100, "●"), (250, "●")],
    )
    def test_one_character_per_fill_step(self, pct, glyph):
        assert rings.compact_ring(pct) == glyph

    def test_tone_colours_follow_the_bands(self):
        with printer.force_color():
            assert rings.compact_ring(10) == "○"
            assert "\033[33m" in rings.compact_ring(75)
            assert "\033[31m" in rings.compact_ring(95)


class TestRingLines:
    def test_shape_is_a_block_of_equal_lines(self):
        lines = rings.ring_lines([40.0, 80.0], "C1")
        assert len(lines) == rings.RING_ROWS
        assert {len(line) for line in lines} == {rings.RING_COLS}
        allowed = set("C1 ") | {chr(c) for c in range(0x2800, 0x2900)}
        assert set("".join(lines)) <= allowed

    def test_the_mark_sits_in_the_middle(self):
        lines = rings.ring_lines([40.0], "Cx")
        middle = lines[rings.RING_ROWS // 2]
        start = (rings.RING_COLS - 2) // 2
        assert middle[start:start + 2] == "Cx"
        assert "Cx" not in "".join(lines[: rings.RING_ROWS // 2])

    def test_a_longer_mark_is_cut_to_what_the_ring_holds(self):
        lines = rings.ring_lines([40.0], "Claude")
        assert "Cl" in lines[rings.RING_ROWS // 2]
        assert "Cla" not in lines[rings.RING_ROWS // 2]

    def test_the_arc_grows_with_the_percentage(self):
        counts = [
            _dots("".join(rings.ring_lines([pct], ""))) for pct in range(0, 101, 5)
        ]
        assert counts == sorted(counts)
        assert counts[0] < counts[10] < counts[-1]

    def test_an_empty_track_is_still_drawn(self):
        assert _dots("".join(rings.ring_lines([0.0], ""))) > 0

    def test_the_arc_runs_clockwise_from_twelve_o_clock(self):
        empty = _quadrant_dots(rings.ring_lines([0.0], ""))
        quarter = _quadrant_dots(rings.ring_lines([25.0], ""))
        half = _quadrant_dots(rings.ring_lines([50.0], ""))
        three = _quadrant_dots(rings.ring_lines([75.0], ""))

        assert quarter["top-right"] > empty["top-right"]
        assert quarter["bottom-right"] == empty["bottom-right"]
        assert quarter["top-left"] == empty["top-left"]

        assert half["bottom-right"] > empty["bottom-right"]
        assert half["bottom-left"] == empty["bottom-left"]

        assert three["bottom-left"] > empty["bottom-left"]
        assert three["top-left"] == empty["top-left"]

    def test_two_tracks_are_concentric_and_independent(self):
        one = _dots("".join(rings.ring_lines([100.0], "")))
        outer_only = rings.ring_lines([100.0, 0.0], "")
        inner_only = rings.ring_lines([0.0, 100.0], "")
        both = _dots("".join(rings.ring_lines([100.0, 100.0], "")))

        assert both > one
        assert outer_only != inner_only
        # the outer track is the longer one, so filling it raises more dots
        assert _dots("".join(outer_only)) > _dots("".join(inner_only))
        # the inner track leaves the outermost row to the outer track
        assert _dots(inner_only[0]) < _dots(outer_only[0])

    def test_out_of_range_and_missing_values_do_not_raise(self):
        assert rings.ring_lines([-20.0], "") == rings.ring_lines([0.0], "")
        assert rings.ring_lines([180.0], "") == rings.ring_lines([100.0], "")
        assert rings.ring_lines([math.nan], "") == rings.ring_lines([0.0], "")
        assert len(rings.ring_lines([], "Ge")) == rings.RING_ROWS

    def test_at_most_two_tracks_are_drawn(self):
        assert rings.ring_lines([10.0, 20.0, 99.0], "") == rings.ring_lines([10.0, 20.0], "")

    def test_plain_text_when_colour_is_off(self):
        assert "\033" not in "\n".join(rings.ring_lines([95.0, 75.0], "C1"))

    def test_tones_colour_the_arc_when_colour_is_on(self):
        with printer.force_color():
            danger = "\n".join(rings.ring_lines([95.0], "C1"))
            warning = "\n".join(rings.ring_lines([75.0], "C1"))
            normal = "\n".join(rings.ring_lines([10.0], "C1"))
        assert "\033[31m" in danger
        assert "\033[33m" in warning and "\033[31m" not in warning
        assert "\033[31m" not in normal and "\033[33m" not in normal

    def test_no_color_wins_over_a_terminal(self, monkeypatch):
        monkeypatch.setenv("NO_COLOR", "1")
        monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
        monkeypatch.setattr(printer, "_colors_enabled", None)
        assert "\033" not in "\n".join(rings.ring_lines([95.0], "C1"))


class TestMark:
    def test_claude_accounts_carry_their_slot(self):
        assert rings.mark(_plan("claude", "Claude 3")) == "C3"
        assert rings.mark(_plan("claude", "Claude 12")) == "12"

    def test_the_claude_row_with_no_account_is_marked_c(self):
        assert rings.mark(_plan("claude", "Claude")) == "C"

    def test_codex_and_gemini(self):
        assert rings.mark(_plan("codex", "Codex")) == "Cx"
        assert rings.mark(_plan("gemini", "Gemini")) == "Ge"


def _three_plans() -> list[PlanUsage]:
    reset = datetime(2026, 12, 2, 20, 39, tzinfo=timezone.utc)
    return [
        _plan("gemini", "Gemini", windows=[_w("gemini-5h", 5), _w("gemini-weekly", 60)]),
        _plan(
            "claude", "Claude 2", account="b@example.com", status="token_expired",
            detail="token expired",
        ),
        _plan("codex", "Codex", plan="Plus", windows=[
            PlanWindow("primary", "5h", 12, reset),
            PlanWindow("secondary", "7d", 91, None),
            PlanWindow("additional:x", "x", 99, None, scoped=True),
        ]),
        _plan(
            "claude", "Claude 1", plan="Max 20x", account="a@example.com", active=True,
            windows=[PlanWindow("five_hour", "5h", 42.4, reset), PlanWindow("seven_day", "7d", 81.0)],
            age_seconds=600.0,
        ),
    ]


class TestRenderPlans:
    def test_claude_accounts_then_codex_then_gemini(self):
        text = rings.render_plans(_three_plans(), width=200, now=NOW)
        positions = [text.index(name) for name in ("Claude 1", "Claude 2", "Codex", "Gemini")]
        assert positions == sorted(positions)

    def test_rings_stand_side_by_side(self):
        lines = rings.render_plans(_three_plans(), width=200, now=NOW).splitlines()
        label_line = next(line for line in lines if "Claude 1" in line)
        assert "Codex" in label_line and "Gemini" in label_line
        # four rings on the first line: four separate runs of braille
        assert len(lines[0].split()) >= 4

    def test_a_narrow_terminal_stacks_them(self):
        lines = rings.render_plans(_three_plans(), width=40, now=NOW).splitlines()
        label_line = next(line for line in lines if "Claude 1" in line)
        assert "Codex" not in label_line
        assert all(len(line) <= 40 for line in lines)

    def test_text_under_a_ring_names_the_plan_and_each_track(self):
        text = rings.render_plans(_three_plans(), width=200, now=NOW)
        assert "Max 20x" in text and "Plus" in text
        assert "5h 42%" in text and "7d 81%" in text
        assert "5h 12%" in text and "7d 91%" in text
        assert "resets" in text
        assert "active" in text
        assert "10m ago" in text
        assert "a@example.com" in text

    def test_scoped_windows_get_no_line(self):
        text = rings.render_plans(_three_plans(), width=200, now=NOW)
        assert "99%" not in text

    def test_an_unreadable_plan_says_why(self):
        text = rings.render_plans(_three_plans(), width=200, now=NOW)
        assert "token expired" in text

    def test_no_plans_is_one_plain_line(self):
        assert rings.render_plans([], width=80, now=NOW) == "No plans to show."


class TestPayload:
    def test_plans_in_ring_order_with_their_tracks(self):
        payload = rings.plans_payload(_three_plans())
        assert payload["schemaVersion"] == 1
        assert [p["label"] for p in payload["plans"]] == [
            "Claude 1", "Claude 2", "Codex", "Gemini",
        ]
        codex = payload["plans"][2]
        assert codex["rings"] == [
            {"id": "primary", "usedPercent": 12, "tone": "normal"},
            {"id": "secondary", "usedPercent": 91, "tone": "danger"},
        ]
        assert [w["id"] for w in codex["windows"]] == ["primary", "secondary", "additional:x"]
        assert payload["plans"][1]["rings"] == []
