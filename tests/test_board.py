"""Tests for the plans board, its doctor and its sign-in (board.py)."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta, timezone

import pytest

from claude_swap import board, fallback, oauth, plans, printer
from claude_swap.json_output import USAGE_RELOGIN_REQUIRED
from claude_swap.models import AccountSnapshot, AccountsSnapshot
from claude_swap.settings import FallbackSettings
from claude_swap.usage_store import UsageEntry

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
SOON = NOW + timedelta(hours=2, minutes=10)
OUT = fallback.PlanState(fallback.OUT, f"out until {oauth.reset_clock_string(SOON, NOW)}")
READY = fallback.PlanState(fallback.READY, "ready")
NEAR = fallback.PlanState(fallback.NEAR, "near its limit (86% of 5h)")


@pytest.fixture
def plain(monkeypatch):
    monkeypatch.setattr(printer, "_colors_enabled", False)


def _which(*missing: str):
    return lambda name: None if name in missing else f"/usr/local/bin/{name}"


class FakeSide:
    """A dry-run ClaudeSide whose settle has already been decided."""

    def __init__(self, room, states, landing, *, passed=(), state=None, label=None):
        self.room = room
        self._states = dict(states)
        self._landing = landing
        self._passed = tuple(passed)
        self._state = state or self._states.get(landing, READY)
        self._label = label
        self.settled = 0

    def settle(self):
        self.settled += 1
        return self.room

    def label(self):
        if self._label:
            return self._label
        return "Claude" if self._landing is None else f"Claude {self._landing} (u{self._landing}@example.com)"

    def landing(self):
        return self._landing

    def states(self):
        return dict(self._states)

    def state(self):
        return self._state

    def passed(self):
        return self._passed


def _account(number, *, active=False, disabled=False, usage=None, kind="oauth"):
    return AccountSnapshot(
        number=number, email=f"u{number}@example.com", org_name="", org_uuid="",
        is_active=active, kind=kind, switchable=True,
        usage=usage or UsageEntry(
            last_good={"five_hour": {"pct": 20.0}, "seven_day": {"pct": 30.0}},
            fetched_at=1.0, age_s=0.0,
        ),
        disabled=disabled,
        subscription_plan={"tier": "default_claude_max_5x"},
    )


def _snapshot(*accounts, active="1"):
    return AccountsSnapshot(active_number=active, accounts=tuple(accounts), taken_at=1.0)


def _codex(used=10.0, **kwargs):
    return plans.PlanUsage(
        "codex", "Codex", plan="Prolite", account="dev@example.com",
        windows=(plans.PlanWindow("primary", "5h", used, SOON),), **kwargs,
    )


def _gemini_signed_out():
    return plans.PlanUsage(
        "gemini", "Gemini", status="unavailable", detail="agy reported no quota",
        signed_out=True, fix="agy",
    )


def _build(snapshot, side, *, codex=None, gemini=None, settings=None, which=None):
    usages = plans.read_all(
        lambda: snapshot,
        codex=lambda: codex or _codex(),
        gemini=lambda: gemini or _gemini_signed_out(),
    )
    return board.build(
        snapshot, usages, claude=side, settings=settings or FallbackSettings(),
        which=which or _which(), now=NOW,
    )


def _two_accounts_board(**kwargs):
    snapshot = _snapshot(_account("1", active=True), _account("2"))
    side = FakeSide(
        True, {"1": OUT, "2": NEAR}, "2", passed=[("Claude 1", OUT)],
    )
    return _build(snapshot, side, **kwargs)


def _titles(b):
    return [(row.usage.label, row.state.text, row.on, row.next) for row in b.rows]


class TestBuild:
    def test_every_plan_in_order_with_its_state_and_the_one_go_would_start(self):
        b = _two_accounts_board()
        assert _titles(b) == [
            ("Claude 1", OUT.text, True, False),
            ("Claude 2", NEAR.text, True, True),
            ("Codex", "ready", True, False),
            ("Gemini", "signed out: run agy", True, False),
        ]
        assert b.decision.line("cswap go would start") == (
            f"cswap go would start Claude 2 (u2@example.com): Claude 1 is {OUT.text}."
        )

    def test_the_settle_is_asked_once(self):
        snapshot = _snapshot(_account("1", active=True))
        side = FakeSide(True, {"1": READY}, "1")
        _build(snapshot, side)
        assert side.settled == 1

    def test_the_order_is_the_setting(self):
        b = _two_accounts_board(settings=FallbackSettings(order=("codex", "gemini", "claude")))
        assert [row.usage.label for row in b.rows] == ["Codex", "Gemini", "Claude 1", "Claude 2"]
        assert [row.next for row in b.rows] == [True, False, False, False]

    def test_claude_without_room_hands_the_marker_to_codex(self):
        snapshot = _snapshot(_account("1", active=True))
        side = FakeSide(False, {"1": OUT}, "1", passed=[("Claude 1", OUT)])
        b = _build(snapshot, side)
        assert [row.usage.label for row in b.rows if row.next] == ["Codex"]
        assert b.decision.line() == f"Starting Codex: Claude 1 is {OUT.text}."

    def test_a_plan_turned_off_is_last_dimmed_and_never_next(self):
        b = _two_accounts_board(settings=FallbackSettings(disabled=("claude",)))
        assert _titles(b) == [
            ("Codex", "ready", True, True),
            ("Gemini", "signed out: run agy", True, False),
            ("Claude 1", "off: run cswap plans on claude", False, False),
            ("Claude 2", "off: run cswap plans on claude", False, False),
        ]
        off = b.rows[-1]
        assert (off.state.kind, off.state.fix) == (fallback.OFF, "cswap plans on claude")
        # What the plan itself reads is kept for the doctor.
        assert off.plan_state == NEAR

    def test_a_plan_left_out_of_the_order_is_off_too(self):
        b = _two_accounts_board(settings=FallbackSettings(order=("claude", "gemini")))
        assert [(row.usage.label, row.on) for row in b.rows][-1] == ("Codex", False)

    def test_an_account_held_out_with_cswap_disable_points_at_cswap_enable(self):
        snapshot = _snapshot(_account("1", active=True), _account("3", disabled=True))
        side = FakeSide(True, {"1": READY}, "1")
        b = _build(snapshot, side)
        last = b.rows[-1]
        assert (last.usage.label, last.on) == ("Claude 3", False)
        assert (last.state.kind, last.state.text, last.state.fix) == (
            fallback.OFF, "off: run cswap enable 3", "cswap enable 3",
        )

    def test_the_live_login_held_out_still_shows_as_it_is_used(self):
        snapshot = _snapshot(_account("1", active=True, disabled=True))
        side = FakeSide(True, {"1": READY}, "1")
        b = _build(snapshot, side)
        assert (b.rows[0].usage.label, b.rows[0].on, b.rows[0].next) == ("Claude 1", True, True)

    def test_a_login_cswap_does_not_manage_is_one_claude_row_saying_run_cswap_add(self):
        unmanaged = fallback.PlanState(fallback.UNMANAGED, "not managed: run cswap add", "cswap add")
        snapshot = _snapshot(_account("1"), active=None)
        side = FakeSide(True, {}, None, state=unmanaged)
        b = _build(snapshot, side)
        claude = [row for row in b.rows if row.usage.provider == "claude"]
        assert [(row.usage.label, row.state.text, row.next) for row in claude] == [
            ("Claude", "not managed: run cswap add", True),
            ("Claude 1", "held out of rotation: see cswap list", False),
        ]

    def test_with_no_account_added_the_claude_row_takes_the_sides_state(self):
        unmanaged = fallback.PlanState(fallback.UNMANAGED, "not managed: run cswap add", "cswap add")
        b = _build(_snapshot(active=None), FakeSide(True, {}, None, state=unmanaged))
        claude = [row for row in b.rows if row.usage.provider == "claude"]
        assert [(row.usage.label, row.state.text, row.next) for row in claude] == [
            ("Claude", "not managed: run cswap add", True),
        ]

    def test_an_account_that_must_sign_in_again_is_signed_out(self):
        snapshot = _snapshot(
            _account("1", active=True),
            _account("2", usage=UsageEntry(sentinel=USAGE_RELOGIN_REQUIRED)),
        )
        side = FakeSide(True, {"1": READY, "2": fallback.unreadable_state(None)}, "1")
        b = _build(snapshot, side)
        row = b.rows[1]
        assert (row.state.kind, row.state.text) == (
            fallback.SIGNED_OUT, "signed out: run cswap plans login claude",
        )

    def test_claude_not_installed(self):
        snapshot = _snapshot(_account("1", active=True))
        side = FakeSide(True, {"1": READY}, "1")
        b = _build(snapshot, side, which=_which("claude"))
        assert b.rows[0].state.kind == fallback.NOT_INSTALLED
        assert side.settled == 0
        assert [row.usage.label for row in b.rows if row.next] == ["Codex"]

    def test_api_key_accounts_have_no_row(self):
        snapshot = _snapshot(_account("1", active=True), _account("2", kind="api_key"))
        b = _build(snapshot, FakeSide(True, {"1": READY}, "1"))
        assert [row.usage.label for row in b.rows if row.usage.provider == "claude"] == ["Claude 1"]

    def test_nothing_with_room_marks_nothing(self):
        snapshot = _snapshot(_account("1", active=True))
        side = FakeSide(False, {"1": OUT}, "1", passed=[("Claude 1", OUT)])
        b = _build(
            snapshot, side, codex=_codex(99.0),
            gemini=plans.PlanUsage("gemini", "Gemini", status="not_installed"),
        )
        assert not any(row.next for row in b.rows)
        assert b.decision.line().startswith("No plan has room: Claude 1 is out until")


class TestRead:
    def test_one_usage_pass_and_the_other_plans_alongside(self):
        snapshot = _snapshot(_account("1", active=True))
        taken = []

        def take():
            taken.append(1)
            return snapshot

        b = board.read(
            take, FakeSide(True, {"1": READY}, "1"), settings=FallbackSettings(),
            which=_which(), codex=_codex, gemini=_gemini_signed_out, now=NOW,
        )
        assert taken == [1]
        assert [row.usage.label for row in b.rows] == ["Claude 1", "Codex", "Gemini"]


class TestRender:
    def test_one_line_per_plan_with_ring_title_state_and_the_marker(self, plain):
        text = board.render(_two_accounts_board())
        lines = text.splitlines()
        first, second, codex, gemini = lines[:4]
        assert "Claude 1 (u1@example.com) · Max 5x" in first and OUT.text in first
        assert second.startswith(board.MARKER)
        assert "Claude 2 (u2@example.com) · Max 5x" in second
        assert "near its limit (86% of 5h)" in second
        assert "Codex · Prolite" in codex and "ready" in codex
        assert "Gemini" in gemini and "signed out: run agy" in gemini
        # The states start in one column.
        column = first.index(OUT.text)
        assert second.index("near its limit") == column == codex.index("ready")
        assert lines[-1] == (
            f"cswap go would start Claude 2 (u2@example.com): Claude 1 is {OUT.text}."
        )

    def test_the_compact_ring_shows_the_fullest_track(self, plain):
        lines = board.render(_two_accounts_board()).splitlines()
        assert lines[0][2] == "◔"  # 30% weekly, the fuller of 20 and 30
        assert lines[3][2] == "·"  # Gemini read nothing

    def test_an_off_row_is_dimmed(self):
        b = _two_accounts_board(settings=FallbackSettings(disabled=("gemini",)))
        with printer.force_color():
            lines = board.render(b).splitlines()
            dim = printer.dimmed("x").split("x")[0]
        gemini = next(line for line in lines if "Gemini" in line)
        assert gemini.startswith(dim)
        codex = next(line for line in lines if "Codex" in line)
        assert not codex.startswith(dim)


class TestPayload:
    def test_the_same_rows_with_their_states(self):
        payload = board.payload(_two_accounts_board(settings=FallbackSettings(disabled=("gemini",))))
        json.dumps(payload)
        assert payload["schemaVersion"] == 1
        assert payload["order"] == ["claude", "codex", "gemini"]
        assert payload["disabled"] == ["gemini"]
        assert payload["threshold"] == 95.0
        assert payload["next"] == {"provider": "claude", "label": "Claude 2", "account": "u2@example.com"}
        assert payload["decision"].startswith("cswap go would start Claude 2")
        rows = payload["plans"]
        assert [r["label"] for r in rows] == ["Claude 1", "Claude 2", "Codex", "Gemini"]
        claude2 = rows[1]
        assert (claude2["state"], claude2["stateText"], claude2["next"], claude2["inRotation"]) == (
            "near", "near its limit (86% of 5h)", True, True,
        )
        assert claude2["plan"] == "Max 5x" and claude2["windows"]
        gemini = rows[3]
        assert (gemini["state"], gemini["inRotation"], gemini["fix"]) == (
            "off", False, "cswap plans on gemini",
        )

    def test_nothing_next_is_null(self):
        snapshot = _snapshot(_account("1", active=True))
        side = FakeSide(False, {"1": OUT}, "1", passed=[("Claude 1", OUT)])
        b = _build(
            snapshot, side, codex=_codex(99.0),
            gemini=plans.PlanUsage("gemini", "Gemini", status="not_installed"),
        )
        assert board.payload(b)["next"] is None


def _versions(**overrides):
    found = {
        "claude": plans.CliVersion("/bin/claude", (2, 1, 335), "2.1.335"),
        "codex": plans.CliVersion("/bin/codex", (0, 172, 0), "0.172.0"),
        "gemini": plans.CliVersion("/bin/agy", (1, 5, 21), "1.5.21"),
    }
    found.update(overrides)
    return found


class TestDoctor:
    def _board(self, *, codex=None, gemini=None, settings=None, snapshot=None, side=None):
        return _build(
            snapshot or _snapshot(_account("1", active=True), _account("2")),
            side or FakeSide(True, {"1": READY, "2": READY}, "1"),
            codex=codex,
            gemini=gemini or plans.PlanUsage(
                "gemini", "Gemini", windows=(plans.PlanWindow("gemini-5h", "5h Gemini", 5),),
            ),
            settings=settings,
        )

    def test_every_plan_ready_is_one_ok_line_each(self):
        checks = board.doctor(self._board(), _versions())
        assert [(c.provider, c.ready, c.fix) for c in checks] == [
            ("claude", True, None), ("codex", True, None), ("gemini", True, None),
        ]
        assert checks[0].text == "claude 2.1.335 · signed in (2 accounts) · usage readable"
        assert checks[1].text == "codex 0.172.0 · signed in · usage readable"
        assert board.doctor_exit_code(checks) == 0

    def test_signed_out_names_the_command_that_signs_in(self):
        checks = board.doctor(self._board(gemini=_gemini_signed_out()), _versions())
        gemini = checks[2]
        assert (gemini.ready, gemini.fix) == (False, "agy")
        assert gemini.text == "agy 1.5.21 · signed out"
        assert board.doctor_exit_code(checks) == 1

    def test_a_cli_older_than_cswap_needs_is_updated(self):
        checks = board.doctor(
            self._board(), _versions(gemini=plans.CliVersion("/bin/agy", (1, 1, 10), "1.1.10"))
        )
        gemini = checks[2]
        assert (gemini.ready, gemini.fix) == (False, "agy update")
        assert "older than 1.1.11" in gemini.text

    def test_a_version_that_cannot_be_read_is_not_ready(self):
        checks = board.doctor(
            self._board(), _versions(claude=plans.CliVersion("/bin/claude"))
        )
        assert (checks[0].ready, checks[0].fix) == (False, "claude update")
        assert "version unknown" in checks[0].text

    def test_not_installed_and_in_rotation_is_fixed_by_turning_it_off(self):
        checks = board.doctor(
            self._board(codex=plans.PlanUsage("codex", "Codex", status="not_installed")),
            _versions(codex=plans.CliVersion(None)),
        )
        codex = checks[1]
        assert (codex.ready, codex.fix) == (False, "cswap plans off codex")
        assert codex.text == "codex not found on PATH"

    def test_an_off_plan_is_listed_and_not_counted(self):
        checks = board.doctor(
            self._board(gemini=_gemini_signed_out(), settings=FallbackSettings(disabled=("gemini",))),
            _versions(),
        )
        assert [c.provider for c in checks] == ["claude", "codex", "gemini"]
        assert checks[2].on is False and checks[2].ready is False
        assert board.doctor_exit_code(checks) == 0

    def test_unreadable_usage_says_why(self):
        codex = plans.PlanUsage(
            "codex", "Codex", status="token_expired", detail="Codex token expired", fix="codex",
        )
        checks = board.doctor(self._board(codex=codex), _versions())
        assert checks[1].text == "codex 0.172.0 · signed in · usage unreadable: Codex token expired"
        assert checks[1].fix == "codex"

    def test_a_claude_account_that_must_sign_in_again(self):
        snapshot = _snapshot(
            _account("1", active=True),
            _account("2", usage=UsageEntry(sentinel=USAGE_RELOGIN_REQUIRED)),
        )
        side = FakeSide(True, {"1": READY, "2": fallback.unreadable_state(None)}, "1")
        checks = board.doctor(self._board(snapshot=snapshot, side=side), _versions())
        assert checks[0].ready is False
        assert checks[0].text == "claude 2.1.335 · Claude 2 signed out"
        assert checks[0].fix == "cswap plans login claude"

    def test_a_login_cswap_does_not_manage(self):
        unmanaged = fallback.PlanState(fallback.UNMANAGED, "not managed: run cswap add", "cswap add")
        checks = board.doctor(
            self._board(snapshot=_snapshot(active=None), side=FakeSide(True, {}, None, state=unmanaged)),
            _versions(),
        )
        assert (checks[0].ready, checks[0].fix) == (False, "cswap add")
        assert checks[0].text == "claude 2.1.335 · not managed by cswap"

    def test_rendered_one_line_each(self, plain):
        checks = board.doctor(self._board(gemini=_gemini_signed_out()), _versions())
        lines = board.render_doctor(checks).splitlines()
        assert lines[0].startswith("ok ") and "Claude" in lines[0]
        assert lines[2].startswith("fix") and lines[2].endswith("→ run: agy")


class TestReadVersions:
    def test_each_cli_once(self):
        seen = []

        def run(cmd, **kwargs):
            seen.append(cmd[0])
            out = {"claude": "2.1.335 (Claude Code)", "codex": "codex-cli 0.172.0", "agy": "1.5.21"}
            return subprocess.CompletedProcess(cmd, 0, out[cmd[0].rpartition("/")[2]], "")

        versions = board.read_versions(run=run, which=_which())
        assert {p: v.version for p, v in versions.items()} == {
            "claude": (2, 1, 335), "codex": (0, 172, 0), "gemini": (1, 5, 21),
        }
        assert sorted(seen) == sorted(f"/usr/local/bin/{n}" for n in ("claude", "codex", "agy"))


class TestSignIn:
    def _run(self, code=0):
        calls = []

        def run(cmd, **kwargs):
            calls.append((list(cmd), kwargs))
            return subprocess.CompletedProcess(cmd, code)

        run.calls = calls
        return run

    @pytest.mark.parametrize(
        "provider, argv", [("codex", ["codex", "login"]), ("gemini", ["agy"]), ("claude", ["claude"])]
    )
    def test_runs_the_providers_own_sign_in_on_this_terminal(self, provider, argv):
        run = self._run()
        said = []
        code = board.sign_in(provider, which=_which(), run=run, say=said.append, unmanaged_login=False)
        assert code == 0
        ((cmd, kwargs),) = run.calls
        assert cmd == argv
        # Nothing captured: the terminal is the provider's.
        assert not {"capture_output", "stdout", "stdin", "stderr"} & kwargs.keys()

    def test_claude_then_says_to_run_cswap_add(self):
        said = []
        board.sign_in("claude", which=_which(), run=self._run(), say=said.append, unmanaged_login=False)
        assert any("/login" in line for line in said)
        assert "cswap add" in said[-1]

    def test_a_failed_sign_in_passes_its_code_on_and_says_nothing_more(self):
        said = []
        code = board.sign_in("codex", which=_which(), run=self._run(2), say=said.append, unmanaged_login=False)
        assert code == 2
        assert not any("cswap add" in line for line in said)

    def test_not_installed_runs_nothing(self):
        run = self._run()
        said = []
        code = board.sign_in("gemini", which=_which("agy"), run=run, say=said.append, unmanaged_login=False)
        assert code == 1 and run.calls == []
        assert "agy" in said[0]

    def test_a_claude_login_cswap_does_not_manage_is_kept_first(self):
        run = self._run()
        said = []
        code = board.sign_in("claude", which=_which(), run=run, say=said.append, unmanaged_login=True)
        assert code == 1 and run.calls == []
        assert "cswap add" in said[0]

    def test_an_unknown_plan_is_refused(self):
        from claude_swap.exceptions import ConfigError

        with pytest.raises(ConfigError, match="copilot"):
            board.sign_in("copilot", which=_which(), run=self._run(), say=print, unmanaged_login=False)


class TestOnARealSwitcher:
    def test_the_board_names_the_account_go_would_move_to_and_switches_nothing(self, temp_home):
        from tests.test_autoswitch import _iso_at, _usage
        from tests.test_fallback import ClaudeSideHarness

        harness = ClaudeSideHarness(temp_home)
        side = fallback.ClaudeSide(
            harness.h.switcher, harness.h.settings, clock=harness.h.clock, dry_run=True
        )
        harness.usage = {"1": _usage(96, _iso_at(harness.h.clock.now + 3600)), "2": _usage(10)}
        snapshot = _snapshot(_account("1", active=True), _account("2"))
        with harness._patched():
            b = board.read(
                lambda: snapshot, side, settings=FallbackSettings(), which=_which(),
                codex=_codex, gemini=_gemini_signed_out, now=NOW,
            )
        assert harness.h.active_number() == 1
        assert [(row.usage.label, row.state.kind, row.next) for row in b.rows[:2]] == [
            ("Claude 1", fallback.OUT, False), ("Claude 2", fallback.READY, True),
        ]
        assert b.decision.line(board.NEXT_LEAD).startswith(
            "cswap go would start Claude 2 (b@example.com): Claude 1 is out until "
        )


class TestTriedAnyway:
    def test_an_unreadable_plan_go_would_try_carries_the_marker(self):
        snapshot = _snapshot(_account("1", active=True))
        side = FakeSide(False, {"1": OUT}, "1", passed=[("Claude 1", OUT)])
        b = _build(snapshot, side, codex=_codex(99.0))
        assert [row.usage.label for row in b.rows if row.next] == ["Gemini"]
        assert b.decision.anyway is True
