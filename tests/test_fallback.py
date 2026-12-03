"""Tests for the cross-plan supervisor behind ``cswap go`` (fallback.py)."""

from __future__ import annotations

import subprocess
import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_swap import fallback, handoff, plans, settings
from claude_swap.settings import FallbackSettings
from tests.test_autoswitch import EngineHarness, _entry_for, _iso_at, _usage
from tests.test_handoff import assistant_line, limit_line, text, user_line

SID = "0b0e4c7e-6f0f-4b43-9d55-0d6b7f3f2a11"


class FakeChild:
    """A process the tests finish by hand; ``terminate`` ends it unless told not to."""

    def __init__(self, *, ignores_terminate: bool = False) -> None:
        self.returncode: int | None = None
        self.terminated = False
        self.killed = False
        self._ignores_terminate = ignores_terminate
        self._done = threading.Event()

    def poll(self) -> int | None:
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        if not self._done.wait(timeout):
            raise subprocess.TimeoutExpired("fake", timeout)
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if not self._ignores_terminate:
            self.finish(-15)

    def kill(self) -> None:
        self.killed = True
        self.finish(-9)

    def finish(self, code: int) -> None:
        self.returncode = code
        self._done.set()


class FakeAgents:
    """The launcher: records each argv and plays the next scripted run.

    A script entry is ``("exit", code)``, ``("limit", limit_type)`` (a fake
    claude that writes a usage-limit line to its transcript and stays up) or
    ``("limit-exit", code)`` (writes the line and exits at once). With no
    entry left an agent exits 0.
    """

    def __init__(self, config_home: Path) -> None:
        self.config_home = config_home
        self.launched: list[list[str]] = []
        self.children: list[FakeChild] = []
        self.scripts: dict[str, deque] = {
            "claude": deque(), "codex": deque(), "agy": deque()
        }
        self.child_options: dict = {}

    def transcript(self, session_id: str = SID) -> Path:
        return self.config_home / "projects" / "-work-project" / f"{session_id}.jsonl"

    def __call__(self, argv: list[str]) -> FakeChild:
        self.launched.append(list(argv))
        child = FakeChild(**self.child_options)
        self.children.append(child)
        name = Path(argv[0]).name
        action, value = self.scripts[name].popleft() if self.scripts[name] else ("exit", 0)
        if action in ("limit", "limit-exit", "subagent-limit"):
            flag = "--session-id" if "--session-id" in argv else "--resume"
            path = self.transcript(argv[argv.index(flag) + 1])
            path.parent.mkdir(parents=True, exist_ok=True)
            lines = [
                user_line("Add retry logic to the uploader."),
                assistant_line(text("Working on the uploader.")),
            ]
            if action == "subagent-limit":
                sub = path.with_suffix("") / "subagents" / "agent-a1.jsonl"
                sub.parent.mkdir(parents=True, exist_ok=True)
                sub.write_text(limit_line("five_hour", sidechain=True) + "\n")
            else:
                limit = value if action == "limit" else "five_hour"
                lines.append(limit_line(limit))
            with path.open("a") as fh:
                fh.write("\n".join(lines) + "\n")
            if action == "limit-exit":
                child.finish(value)
        elif action == "exit":
            child.finish(value)
        return child


class FakeClaude:
    """Claude accounts as ``(label, room)``; ``settle`` moves to the next with room."""

    def __init__(self, *accounts: tuple[str, bool | None]) -> None:
        self.accounts = list(accounts)
        self.active = 0
        self.rejected: set[int] = set()
        self.hits: list[handoff.LimitHit] = []
        self.settled = 0

    def label(self) -> str:
        return self.accounts[self.active][0]

    def reject(self, hit: handoff.LimitHit) -> None:
        self.hits.append(hit)
        self.rejected.add(self.active)

    def settle(self) -> bool | None:
        self.settled += 1
        if not self.accounts:
            return None
        if self.active not in self.rejected and self.accounts[self.active][1] is True:
            return True
        for index, (_, room) in enumerate(self.accounts):
            if index not in self.rejected and room is True:
                self.active = index
                return True
        if self.active in self.rejected:
            return False
        return self.accounts[self.active][1]


def _ok(provider: str, used: float = 10.0) -> plans.PlanUsage:
    return plans.PlanUsage(
        provider, provider.title(),
        windows=(plans.PlanWindow("w", "5h", used),),
    )


def _status(provider: str, status: str) -> plans.PlanUsage:
    return plans.PlanUsage(provider, provider.title(), status=status, detail=status)


class Rig:
    """A supervisor wired to fakes, with what it said and launched."""

    def __init__(self, tmp_path: Path, claude=None, plans_by_provider=None, **kwargs):
        self.agents = FakeAgents(tmp_path)
        self.claude = claude if claude is not None else FakeClaude(("Claude 1 (a@example.com)", True))
        self.plans = dict(plans_by_provider or {})
        self.read: list[str] = []
        self.said: list[str] = []
        self.installed = {"claude", "codex", "agy"}
        options = dict(
            claude=self.claude,
            read_plan=self._read_plan,
            settings=FallbackSettings(),
            launch=self.agents,
            say=self.said.append,
            config_home=tmp_path,
            cwd="/work/project",
            which=lambda name: f"/bin/{name}" if name in self.installed else None,
            new_session_id=lambda: SID,
            poll_interval=0.01,
            stop_timeout=0.05,
        )
        options.update(kwargs)
        self.supervisor = fallback.Supervisor(**options)

    def _read_plan(self, provider: str) -> plans.PlanUsage:
        self.read.append(provider)
        return self.plans.get(provider, _status(provider, "not_installed"))

    def run(self) -> int:
        return self.supervisor.run()


class TestFallbackPlans:
    def test_settings_and_plans_name_the_same_providers(self):
        assert settings.FALLBACK_PLANS == plans.PROVIDERS


class TestStart:
    def test_claude_with_room_runs_with_a_known_session_and_its_exit_code(self, tmp_path):
        rig = Rig(tmp_path)
        rig.agents.scripts["claude"].append(("exit", 7))
        assert rig.run() == 7
        assert rig.agents.launched == [["claude", "--session-id", SID]]

    def test_no_other_plan_is_read_while_claude_has_room(self, tmp_path):
        rig = Rig(tmp_path)
        rig.run()
        assert rig.read == []

    def test_the_prompt_and_the_claude_arguments_are_passed_on(self, tmp_path):
        rig = Rig(tmp_path, prompt="fix the tests", claude_args=["--model", "opus"])
        rig.run()
        assert rig.agents.launched == [
            ["claude", "--session-id", SID, "--model", "opus", "fix the tests"]
        ]

    def test_it_says_what_it_starts(self, tmp_path):
        rig = Rig(tmp_path)
        rig.run()
        assert rig.said == ["Starting Claude 1 (a@example.com)."]

    def test_claude_spent_starts_codex_with_the_prompt(self, tmp_path):
        rig = Rig(
            tmp_path, FakeClaude(("Claude 1", False)), {"codex": _ok("codex")},
            prompt="fix the tests", claude_args=["--model", "opus"],
        )
        rig.agents.scripts["codex"].append(("exit", 4))
        assert rig.run() == 4
        assert rig.agents.launched == [["codex", "fix the tests"]]
        assert rig.said == ["No Claude account has room. Starting Codex."]

    def test_codex_spent_too_starts_gemini_interactive(self, tmp_path):
        rig = Rig(
            tmp_path, FakeClaude(("Claude 1", False)),
            {"codex": _ok("codex", 99.0), "gemini": _ok("gemini")},
            prompt="fix the tests",
        )
        rig.run()
        assert rig.agents.launched == [["agy", "-i", "fix the tests"]]

    def test_without_a_prompt_the_other_agents_start_bare(self, tmp_path):
        rig = Rig(tmp_path, FakeClaude(("Claude 1", False)), {"codex": _ok("codex")})
        rig.run()
        assert rig.agents.launched == [["codex"]]
        rig = Rig(tmp_path, FakeClaude(("Claude 1", False)), {"gemini": _ok("gemini")})
        rig.run()
        assert rig.agents.launched == [["agy"]]

    def test_the_threshold_decides_what_room_is(self, tmp_path):
        rig = Rig(
            tmp_path, FakeClaude(("Claude 1", False)),
            {"codex": _ok("codex", 85.0), "gemini": _ok("gemini")},
            settings=FallbackSettings(threshold=80.0),
        )
        rig.run()
        assert rig.agents.launched == [["agy"]]

    def test_the_order_is_a_setting_and_a_plan_left_out_is_never_used(self, tmp_path):
        rig = Rig(
            tmp_path, FakeClaude(("Claude 1", True)),
            {"codex": _ok("codex"), "gemini": _ok("gemini")},
            settings=FallbackSettings(order=("gemini", "claude")),
        )
        rig.run()
        assert rig.agents.launched == [["agy"]]
        assert rig.read == ["gemini"]
        assert rig.claude.settled == 0

    def test_a_plan_turned_off_is_never_used(self, tmp_path):
        rig = Rig(
            tmp_path, FakeClaude(("Claude 1", True)),
            {"codex": _ok("codex"), "gemini": _ok("gemini")},
            settings=FallbackSettings(disabled=("claude",)),
        )
        rig.run()
        assert rig.agents.launched == [["codex"]]
        assert rig.claude.settled == 0

    def test_an_unreadable_plan_that_is_installed_is_tried_last(self, tmp_path):
        rig = Rig(
            tmp_path, FakeClaude(("Claude 1", None)),
            {"codex": _status("codex", "token_expired"), "gemini": _ok("gemini")},
        )
        rig.run()
        assert rig.agents.launched == [["agy"]]

        rig = Rig(
            tmp_path, FakeClaude(("Claude 1", None)),
            {"codex": _status("codex", "unavailable"), "gemini": _ok("gemini", 100.0)},
        )
        rig.run()
        assert rig.agents.launched == [["claude", "--session-id", SID]]
        assert rig.said == ["Could not read Claude 1's usage. Starting it anyway."]

        rig = Rig(
            tmp_path, FakeClaude(("Claude 1", False)),
            {"codex": _status("codex", "unavailable"), "gemini": _ok("gemini", 100.0)},
        )
        rig.run()
        assert rig.agents.launched == [["codex"]]

    def test_a_plan_whose_cli_is_missing_is_skipped(self, tmp_path):
        rig = Rig(tmp_path, plans_by_provider={"codex": _ok("codex")})
        rig.installed.discard("claude")
        rig.run()
        assert rig.agents.launched == [["codex"]]
        assert rig.claude.settled == 0

    def test_nothing_with_room_starts_nothing_and_says_why(self, tmp_path):
        reset = datetime(2026, 12, 5, 21, 0, tzinfo=timezone.utc)
        spent = plans.PlanUsage(
            "codex", "Codex", windows=(plans.PlanWindow("secondary", "7d", 100, reset),)
        )
        rig = Rig(tmp_path, FakeClaude(("Claude 1", False)), {"codex": spent})
        assert rig.run() == fallback.EXIT_NO_PLAN
        assert rig.agents.launched == []
        (line,) = rig.said
        assert line.startswith("No plan has room")
        assert "Claude: no account under its switch line" in line
        assert "Codex: 7d 100%" in line and "resets" in line
        assert "Gemini: not installed" in line


class TestLimitHit:
    def test_another_account_with_room_takes_over_the_same_conversation(self, tmp_path):
        claude = FakeClaude(("Claude 1 (a@example.com)", True), ("Claude 2 (b@example.com)", True))
        rig = Rig(tmp_path, claude, claude_args=["--model", "opus"], prompt="fix it")
        rig.agents.scripts["claude"].extend([("limit", "seven_day"), ("exit", 0)])

        assert rig.run() == 0

        assert rig.agents.launched == [
            ["claude", "--session-id", SID, "--model", "opus", "fix it"],
            ["claude", "--resume", SID, "--model", "opus", "continue"],
        ]
        assert rig.agents.children[0].terminated is True
        assert claude.active == 1
        assert claude.hits[0].limit_type == "seven_day"
        assert rig.read == []
        line = rig.said[1]
        assert line.startswith("Claude 1 (a@example.com) hit its weekly limit, resets ")
        assert line.endswith("Continuing on Claude 2 (b@example.com).")
        assert "\n" not in line

    def test_the_old_hit_is_not_read_again_after_the_resume(self, tmp_path):
        claude = FakeClaude(("Claude 1", True), ("Claude 2", True), ("Claude 3", True))
        rig = Rig(tmp_path, claude)
        rig.agents.scripts["claude"].extend([("limit", "five_hour"), ("exit", 0)])
        assert rig.run() == 0
        assert len(rig.agents.launched) == 2
        assert claude.active == 1

    def test_no_claude_account_left_hands_the_task_to_codex_with_a_brief(self, tmp_path):
        claude = FakeClaude(("Claude 1", True), ("Claude 2", True))
        rig = Rig(tmp_path, claude, {"codex": _ok("codex"), "gemini": _ok("gemini")})
        rig.agents.scripts["claude"].extend([("limit", "seven_day"), ("limit", "five_hour")])
        rig.agents.scripts["codex"].append(("exit", 5))

        assert rig.run() == 5

        first, second, third = rig.agents.launched
        assert first[:2] == ["claude", "--session-id"]
        assert second[:3] == ["claude", "--resume", SID]
        assert third[0] == "codex" and len(third) == 2
        brief = third[1]
        assert brief.startswith("You are picking up a task another coding agent was doing")
        assert "Add retry logic to the uploader." in brief
        assert str(rig.agents.transcript()) in brief
        assert "/work/project" in brief
        assert rig.said[2] == (
            "Claude 2 hit its 5-hour limit, resets "
            f"{_clock()}. No Claude account has room. Continuing in Codex with a handoff brief."
        )

    def test_codex_without_room_or_not_installed_hands_to_gemini(self, tmp_path):
        for codex in (_ok("codex", 100.0), _status("codex", "not_installed")):
            rig = Rig(
                tmp_path, FakeClaude(("Claude 1", True)),
                {"codex": codex, "gemini": _ok("gemini")},
            )
            rig.agents.scripts["claude"].append(("limit", "seven_day"))
            rig.agents.scripts["agy"].append(("exit", 6))
            assert rig.run() == 6
            launched = rig.agents.launched[-1]
            assert launched[:2] == ["agy", "-i"]
            assert launched[2].startswith("You are picking up a task")
            assert rig.said[-1].endswith("Continuing in Gemini with a handoff brief.")
            rig.agents.transcript().unlink()

    def test_a_subagent_hit_counts(self, tmp_path):
        claude = FakeClaude(("Claude 1", True), ("Claude 2", True))
        rig = Rig(tmp_path, claude)
        rig.agents.scripts["claude"].extend([("subagent-limit", None), ("exit", 0)])
        assert rig.run() == 0
        assert rig.agents.launched[1][:3] == ["claude", "--resume", SID]
        assert claude.hits[0].sidechain is True

    def test_a_hit_written_as_the_agent_exits_still_moves_on(self, tmp_path):
        rig = Rig(tmp_path, FakeClaude(("Claude 1", True)), {"codex": _ok("codex")})
        rig.agents.scripts["claude"].append(("limit-exit", 1))
        rig.agents.scripts["codex"].append(("exit", 0))
        assert rig.run() == 0
        assert rig.agents.launched[1][0] == "codex"

    def test_nothing_left_after_a_hit_ends_with_the_no_plan_code(self, tmp_path):
        rig = Rig(tmp_path, FakeClaude(("Claude 1", True)))
        rig.agents.scripts["claude"].append(("limit", "seven_day"))
        assert rig.run() == fallback.EXIT_NO_PLAN
        assert len(rig.agents.launched) == 1
        assert rig.said[-1].startswith("Claude 1 hit its weekly limit, resets ")
        assert "No plan has room" in rig.said[-1]

    def test_an_agent_that_ignores_terminate_is_killed(self, tmp_path):
        rig = Rig(tmp_path, FakeClaude(("Claude 1", True)), {"codex": _ok("codex")})
        rig.agents.child_options = {"ignores_terminate": True}
        rig.agents.scripts["claude"].append(("limit", "seven_day"))
        rig.run()
        claude_child = rig.agents.children[0]
        assert claude_child.terminated and claude_child.killed

    def test_an_agent_killed_by_a_signal_gives_the_shell_code(self, tmp_path):
        rig = Rig(tmp_path)
        rig.agents.scripts["claude"].append(("exit", -15))
        assert rig.run() == 143

    def test_an_interrupt_stops_the_agent_and_is_passed_on(self, tmp_path):
        class Interrupting(FakeChild):
            def poll(self):
                if not self.terminated:
                    raise KeyboardInterrupt
                return self.returncode

        children = []

        def launch(argv):
            children.append(Interrupting())
            return children[-1]

        rig = Rig(tmp_path, launch=launch)
        with pytest.raises(KeyboardInterrupt):
            rig.run()
        assert children[0].terminated is True


def _clock() -> str:
    """The reset of ``limit_line`` as the supervisor words it."""
    from claude_swap import oauth
    from tests.test_handoff import RESET

    return oauth.reset_clock_string(
        datetime.fromtimestamp(RESET, tz=timezone.utc), datetime.now(timezone.utc)
    )


def _hit(resets_at: datetime | None = None, limit_type: str = "seven_day") -> handoff.LimitHit:
    return handoff.LimitHit(limit_type, resets_at, False, "", None)


class ClaudeSideHarness:
    """A real switcher and engine in a temporary home, with scripted usage."""

    def __init__(self, temp_home: Path, **settings_kwargs) -> None:
        self.h = EngineHarness(temp_home, **settings_kwargs)
        self.h.seed(1, "a@example.com")
        self.h.seed(2, "b@example.com")
        self.h.make_live("a@example.com", 1)
        self.usage: dict = {"1": _usage(20), "2": _usage(30)}
        self.side = fallback.ClaudeSide(
            self.h.switcher, self.h.settings, clock=self.h.clock
        )

    def _patched(self):
        entries = {
            num: _entry_for(value, self.h.clock.now) for num, value in self.usage.items()
        }
        return patch.object(
            self.h.switcher, "usage_entries_by_account", return_value=entries
        )

    def settle(self) -> bool | None:
        with self._patched():
            return self.side.settle()


@pytest.fixture
def side(temp_home: Path) -> ClaudeSideHarness:
    return ClaudeSideHarness(temp_home)


class TestClaudeSide:
    def test_the_live_login_under_its_line_stays(self, side):
        assert side.settle() is True
        assert side.h.active_number() == 1
        assert side.side.label() == "Claude 1 (a@example.com)"

    def test_over_its_line_the_engine_moves_to_the_account_with_room(self, side):
        side.usage = {"1": _usage(95), "2": _usage(10)}
        assert side.settle() is True
        assert side.h.active_number() == 2
        assert side.side.label() == "Claude 2 (b@example.com)"

    def test_the_engine_keeping_the_live_login_still_counts_as_room(self, side):
        # 92 against 85 is inside the hysteresis margin: cswap auto would stay.
        side.usage = {"1": _usage(92), "2": _usage(85)}
        assert side.settle() is True
        assert side.h.active_number() == 1

    def test_no_account_under_its_line_is_no_room(self, side):
        side.usage = {"1": _usage(95), "2": _usage(93)}
        assert side.settle() is False
        assert side.h.active_number() == 1

    def test_a_refused_account_is_left_for_one_with_room(self, side):
        assert side.settle() is True
        side.side.reject(_hit())
        assert side.settle() is True
        assert side.h.active_number() == 2

    def test_every_account_refused_is_no_room(self, side):
        side.side.reject(_hit())
        assert side.settle() is True
        side.side.reject(_hit())
        assert side.settle() is False
        assert side.h.active_number() == 2

    def test_a_refusal_ends_at_its_reset(self, side):
        reset = datetime.fromtimestamp(side.h.clock.now + 600, tz=timezone.utc)
        side.side.reject(_hit(reset))
        side.usage = {"1": _usage(20), "2": _usage(99)}
        assert side.settle() is False
        side.h.clock.advance(601)
        assert side.settle() is True
        assert side.h.active_number() == 1

    def test_the_refusal_reaches_the_engine_with_its_reset(self, side):
        reset = datetime.fromtimestamp(side.h.clock.now + 600, tz=timezone.utc)
        side.side.reject(_hit(reset))
        with side._patched(), patch.object(
            side.side._engine, "tick", wraps=side.side._engine.tick
        ) as tick:
            side.side.settle()
        tick.assert_called_once_with(rejected={"1": _iso_at(side.h.clock.now + 600)})

    def test_unreadable_usage_is_unknown(self, side):
        side.usage = {"1": None, "2": None}
        assert side.settle() is None
        side.usage = {"1": None, "2": _usage(95)}
        assert side.settle() is None

    def test_unreadable_live_login_with_a_readable_peer_under_its_line_is_room(self, side):
        side.usage = {"1": None, "2": _usage(10)}
        assert side.settle() is True

    def test_a_login_cswap_does_not_manage_is_room_until_it_is_refused(self, temp_home):
        # Someone who has not run `cswap add` still has the login plain `claude`
        # uses. Nothing says it is spent, so Claude keeps its place first in
        # fallback.order instead of going after Codex and Gemini; the
        # transcript tailer sees the refusal when it comes.
        harness = ClaudeSideHarness(temp_home)
        harness.h.make_live("stranger@example.com", 9)
        assert harness.settle() is True
        assert harness.side.label() == "Claude"
        harness.side.reject(_hit())
        assert harness.settle() is False


class TestWholeLoop:
    def test_claude_to_claude_to_codex_on_a_real_switcher(self, temp_home, tmp_path):
        harness = ClaudeSideHarness(temp_home)
        said: list[str] = []
        agents = FakeAgents(tmp_path)
        agents.scripts["claude"].extend([("limit", "seven_day"), ("limit", "five_hour")])
        agents.scripts["codex"].append(("exit", 0))
        supervisor = fallback.Supervisor(
            claude=harness.side,
            read_plan=lambda provider: _ok(provider),
            settings=FallbackSettings(),
            launch=agents,
            say=said.append,
            config_home=tmp_path,
            cwd="/work/project",
            which=lambda name: f"/bin/{name}",
            new_session_id=lambda: SID,
            poll_interval=0.01,
            stop_timeout=0.05,
        )

        with harness._patched():
            code = supervisor.run()

        assert code == 0
        assert [argv[:2] for argv in agents.launched] == [
            ["claude", "--session-id"],
            ["claude", "--resume"],
            ["codex", agents.launched[2][1]],
        ]
        assert harness.h.active_number() == 2
        assert said[0] == "Starting Claude 1 (a@example.com)."
        assert "Continuing on Claude 2 (b@example.com)." in said[1]
        assert "Continuing in Codex" in said[2]
        assert agents.launched[2][1].startswith("You are picking up a task")
