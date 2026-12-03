"""Keep a task going across plans when one runs out: the engine of ``cswap go``.

:class:`Supervisor` runs one coding agent in the foreground with the terminal
attached, and when that agent's plan is spent it starts the next one that has
room, without asking:

1. another Claude account, by switching to it and resuming the same
   conversation (``claude --resume <session id> continue``);
2. Codex, on the ChatGPT plan, started with a brief of the task
   (``handoff.build_brief``) as its first prompt;
3. Gemini, on the Google plan through Antigravity (``agy -i <brief>``).

The order and the plans used are ``fallback.order``.

**Room.** A Claude account has room while it is under its own switch lines,
the ones ``cswap auto`` leaves at; :class:`ClaudeSide` asks the auto-switch
engine, which also picks the account and switches. Codex and Gemini have
room while every account-wide window is under ``fallback.threshold``
(``plans.has_room``). A plan whose usage cannot be read but whose CLI is
installed is tried after every plan known to have room. A plan known to be
spent, or not installed, is not tried.

**Seeing the limit.** Only a Claude session can be watched. It is started
with ``--session-id``, so its transcript is known, and a thread tails that
transcript for the line Claude Code writes when a request is refused for
usage (``handoff.TranscriptTailer``). On a hit the agent is sent SIGTERM
(``terminate`` on Windows), killed if it has not gone after
``STOP_TIMEOUT_S``, and the next plan is started. A Codex or Antigravity
session is judged once, when it is started; when it ends, so does the run.

An agent that exits by itself, with no limit hit, ends the run with its exit
code. The command lines are the ones measured on Claude Code 2.1.334
(``--session-id <uuid>``, ``--resume <session id> [prompt]``; without
``--fork-session`` a resume keeps the session id, so the transcript is the
same file), Codex CLI 0.172.0 (``codex [PROMPT]``) and Antigravity 1.5.20
(``agy --prompt-interactive <prompt>``, short ``-i``).
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from claude_swap import handoff, oauth, plans, spawn
from claude_swap.autoswitch import AutoSwitchEngine, TickOutcome
from claude_swap.settings import AutoSwitchSettings, FallbackSettings
from claude_swap.switcher import ClaudeAccountSwitcher

#: Exit code when no plan can take the task: the "blocked" code of ``cswap auto``.
EXIT_NO_PLAN = 3

STOP_TIMEOUT_S = 10.0

_NAMES = {plans.CLAUDE: "Claude", plans.CODEX: "Codex", plans.GEMINI: "Gemini"}
# Key of a live login cswap does not manage, among the refused accounts.
_UNMANAGED = ""

_logger = logging.getLogger("claude-swap")


class Child(Protocol):
    """What the supervisor needs of a running agent: ``subprocess.Popen``'s."""

    def poll(self) -> int | None: ...

    def wait(self, timeout: float | None = None) -> int: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...


Launch = Callable[[list[str]], Child]


def launch_foreground(argv: list[str]) -> Child:
    """Start an agent on this terminal: it inherits stdin, stdout and stderr."""
    return spawn.popen(argv)


class ClaudeSide:
    """The Claude accounts as one plan, decided by the auto-switch engine.

    Holds the accounts this run has seen refused, each until its limit
    resets, and hands them to the engine so it reads them as spent whatever
    the usage store still says.
    """

    def __init__(
        self,
        switcher: ClaudeAccountSwitcher,
        settings: AutoSwitchSettings,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._switcher = switcher
        self._clock = clock
        self._engine = AutoSwitchEngine(
            switcher, settings, self._log_event, clock=clock
        )
        self._refused: dict[str, datetime | None] = {}

    @staticmethod
    def _log_event(event: Any) -> None:
        _logger.debug("fallback: %s", event.human())

    def label(self) -> str:
        """The live login in words: ``Claude 2 (b@example.com)``."""
        number = self._switcher.current_account_number()
        if number is None:
            return "Claude"
        email = self._switcher.account_email(number)
        return f"Claude {number} ({email})" if email else f"Claude {number}"

    def reject(self, hit: handoff.LimitHit) -> None:
        """Record that Claude Code refused the live login until ``hit`` resets."""
        number = self._switcher.current_account_number()
        self._refused[number if number is not None else _UNMANAGED] = hit.resets_at

    def _still_refused(self) -> dict[str, str | None]:
        """Refusals not yet reset, as the engine takes them (ISO or None)."""
        now = self._clock()
        self._refused = {
            key: reset
            for key, reset in self._refused.items()
            if reset is None or reset.timestamp() > now
        }
        return {
            key: None if reset is None else reset.isoformat().replace("+00:00", "Z")
            for key, reset in self._refused.items()
        }

    def settle(self) -> bool | None:
        """Put the task on a Claude account with room, if there is one.

        True when Claude can take the task now: the live login is under its
        switch lines, or the engine has just switched to an account, or an
        account under its lines exists and the engine keeps the live login
        (inside the hysteresis margin or the cooldown), which then is over
        its line but not refused. False when no account has room: each is
        refused or at or over a line. None when that cannot be told, because
        usage is unreadable. A live login cswap does not manage (no
        ``cswap add`` yet) is room until it is refused: it is what plain
        ``claude`` would use, and the transcript shows its refusal.
        """
        refused = self._still_refused()
        current = self._switcher.current_account_number()
        if current is None:
            # No managed login to rank against or switch away from.
            return _UNMANAGED not in refused
        managed = {key: reset for key, reset in refused.items() if key != _UNMANAGED}
        room = self._engine.room_by_account(rejected=managed)
        if room.get(current) is True:
            return True
        elsewhere = [has for number, has in room.items() if number != current]
        if any(has is True for has in elsewhere) or (
            current in managed and any(has is None for has in elsewhere)
        ):
            outcome = (
                self._engine.tick(rejected=managed) if managed else self._engine.tick()
            )
            if outcome is TickOutcome.SWITCHED:
                return True
            if current not in managed and any(has is True for has in elsewhere):
                return True
        if current in managed:
            return False
        return room.get(current)


class Supervisor:
    """Runs agents one after another until one ends by itself.

    Everything that touches the outside is an argument: ``claude`` (a
    :class:`ClaudeSide`), ``read_plan`` (a provider name to its
    ``PlanUsage``), ``launch`` (an argv to a running :class:`Child`) and
    ``say`` (one line to the user).
    """

    def __init__(
        self,
        *,
        claude: ClaudeSide,
        read_plan: Callable[[str], plans.PlanUsage],
        settings: FallbackSettings,
        launch: Launch = launch_foreground,
        say: Callable[[str], None],
        config_home: Path,
        cwd: str,
        prompt: str | None = None,
        claude_args: Sequence[str] = (),
        which: Callable[[str], str | None] = shutil.which,
        new_session_id: Callable[[], str] = lambda: str(uuid.uuid4()),
        poll_interval: float = handoff.POLL_INTERVAL_S,
        stop_timeout: float = STOP_TIMEOUT_S,
    ) -> None:
        self._claude = claude
        self._read_plan = read_plan
        self._settings = settings
        self._launch = launch
        self._say = say
        self._config_home = config_home
        self._cwd = cwd
        self._prompt = prompt
        self._claude_args = list(claude_args)
        self._which = which
        self._new_session_id = new_session_id
        self._poll_interval = poll_interval
        self._stop_timeout = stop_timeout
        # The Claude session of this run, once one has been started.
        self._session_id: str | None = None
        self._tailer: handoff.TranscriptTailer | None = None
        # Codex and Gemini are started at most once: their limit cannot be seen.
        self._started: set[str] = set()

    # -- choosing ---------------------------------------------------------

    def _standing(self, provider: str) -> tuple[bool | None, str]:
        """``(room, why)`` for one plan: True, False, or None for unreadable.

        ``why`` is the plan in a few words, for the line that says nothing
        has room. A plan that is not installed has no room.
        """
        if provider == plans.CLAUDE:
            if self._which("claude") is None:
                return False, "not installed"
            room = self._claude.settle()
            if room is None:
                return None, "usage unreadable"
            return room, "has room" if room else "no account under its switch line"
        if provider in self._started:
            return False, "already ran"
        plan = self._read_plan(provider)
        if plan.status == plans.STATUS_NOT_INSTALLED:
            return False, "not installed"
        room = plans.has_room(plan, self._settings.threshold)
        if room is None:
            return None, plan.detail or "usage unreadable"
        if room:
            return True, "has room"
        fullest = max(
            (w for w in plan.windows if not w.scoped), key=lambda w: w.used_percent
        )
        why = f"{fullest.label} {fullest.used_percent:.0f}%"
        if fullest.resets_at is not None:
            why += f", resets {self._clock_text(fullest.resets_at)}"
        return False, why

    @staticmethod
    def _clock_text(when: datetime) -> str:
        return oauth.reset_clock_string(when, datetime.now(timezone.utc))

    def _choose(self) -> tuple[str | None, list[str]]:
        """The plan to run next, and a sentence per plan passed over for it.

        The first plan in the order with room; failing that, the first whose
        usage could not be read. Plans after the chosen one are not looked
        at. With no plan to run, the sentences are every plan's standing.
        """
        passed: list[str] = []
        standings: list[str] = []
        unreadable: list[tuple[str, int]] = []
        for provider in self._settings.rotation:
            room, why = self._standing(provider)
            name = _NAMES[provider]
            standings.append(f"{name}: {why}")
            if room is True:
                return provider, passed
            if room is None:
                unreadable.append((provider, len(passed)))
                label = self._claude.label() if provider == plans.CLAUDE else name
                passed.append(f"Could not read {label}'s usage.")
            elif why == "not installed":
                passed.append(f"{name} is not installed.")
            elif provider == plans.CLAUDE:
                passed.append("No Claude account has room.")
            elif why != "already ran":
                passed.append(f"{name} has no room.")
        if unreadable:
            provider, position = unreadable[0]
            return provider, passed[: position + 1]
        return None, ["No plan has room: " + "; ".join(standings) + "."]

    # -- launching --------------------------------------------------------

    def _argv(self, provider: str, hit: handoff.LimitHit | None) -> list[str]:
        if provider == plans.CLAUDE:
            if self._session_id is None:
                self._session_id = self._new_session_id()
                session_id = self._session_id
                self._tailer = handoff.TranscriptTailer(
                    lambda: handoff.find_transcript(self._config_home, session_id)
                )
                argv = ["claude", "--session-id", session_id, *self._claude_args]
                return argv + ([self._prompt] if self._prompt else [])
            # Lines written before now belong to the account just left.
            self._tailer.skip_to_end()
            return ["claude", "--resume", self._session_id, *self._claude_args, "continue"]
        if self._tailer is not None:
            first = handoff.build_brief(self._tailer.path, cwd=self._cwd, hit=hit)
        else:
            first = self._prompt
        if provider == plans.CODEX:
            return ["codex", first] if first else ["codex"]
        return ["agy", "-i", first] if first else ["agy"]

    def _announce(
        self, provider: str, passed: list[str], hit_text: str | None, unreadable: bool
    ) -> None:
        parts = [hit_text] if hit_text else []
        if provider == plans.CLAUDE:
            label = self._claude.label()
            if unreadable:
                parts += passed + ["Starting it anyway."]
            elif hit_text:
                parts += passed + [f"Continuing on {label}."]
            else:
                parts += passed + [f"Starting {label}."]
        else:
            name = _NAMES[provider]
            parts += passed
            if unreadable:
                parts.append("Starting it anyway.")
            elif self._tailer is not None:
                parts.append(f"Continuing in {name} with a handoff brief.")
            else:
                parts.append(f"Starting {name}.")
        self._say(" ".join(parts))

    def _hit_text(self, label: str, hit: handoff.LimitHit) -> str:
        text = f"{label} hit its {handoff.limit_name(hit)}"
        if hit.resets_at is not None:
            text += f", resets {self._clock_text(hit.resets_at)}"
        return text + "."

    # -- running ----------------------------------------------------------

    def run(self) -> int:
        """Run until an agent ends by itself; return the exit code to use."""
        hit: handoff.LimitHit | None = None
        hit_text: str | None = None
        while True:
            provider, passed = self._choose()
            if provider is None:
                self._say(" ".join(([hit_text] if hit_text else []) + passed))
                return EXIT_NO_PLAN
            unreadable = bool(passed) and passed[-1].startswith("Could not read")
            argv = self._argv(provider, hit)
            self._announce(provider, passed, hit_text, unreadable)
            if provider != plans.CLAUDE:
                self._started.add(provider)
            child = self._launch(argv)
            code, hit = self._supervise(
                child, self._tailer if provider == plans.CLAUDE else None
            )
            if hit is None:
                return 128 - code if code < 0 else code
            hit_text = self._hit_text(self._claude.label(), hit)
            self._claude.reject(hit)

    def _supervise(
        self, child: Child, tailer: handoff.TranscriptTailer | None
    ) -> tuple[int, handoff.LimitHit | None]:
        """Wait for ``child``; stop it when ``tailer`` reports a limit hit."""
        hits: list[handoff.LimitHit] = []
        seen = threading.Event()
        stop = threading.Event()
        watcher: threading.Thread | None = None

        def on_hit(hit: handoff.LimitHit) -> None:
            hits.append(hit)
            seen.set()

        if tailer is not None:
            watcher = threading.Thread(
                target=tailer.watch,
                args=(stop, on_hit),
                kwargs={"interval": self._poll_interval},
                name="cswap-go-tailer",
                daemon=True,
            )
            watcher.start()
        try:
            while True:
                code = child.poll()
                if code is not None:
                    break
                if seen.wait(self._poll_interval):
                    code = self._stop(child)
                    break
        except BaseException:
            # Ctrl-C, a signal, anything: never leave the agent running alone.
            self._stop(child)
            raise
        finally:
            stop.set()
            if watcher is not None:
                watcher.join()
        if tailer is not None and not hits:
            # The agent may have written the refusal as it went down.
            last = tailer.poll()
            if last is not None:
                hits.append(last)
        return code, hits[0] if hits else None

    def _stop(self, child: Child) -> int:
        """Ask ``child`` to end, and end it if it has not after the timeout.

        ``terminate`` comes first, with no poll before it: this also runs
        while an interrupt is being handled, and a poll that raised there
        would leave the agent running. ``Popen.terminate`` sends nothing to
        a child that has already been reaped.
        """
        child.terminate()
        try:
            return child.wait(timeout=self._stop_timeout)
        except subprocess.TimeoutExpired:
            child.kill()
            return child.wait()


def read_plan(provider: str) -> plans.PlanUsage:
    """Codex's or Gemini's usage, read now."""
    return plans.read_codex() if provider == plans.CODEX else plans.read_gemini()


def restore_terminal_after(run: Callable[[], int]) -> int:
    """Call ``run`` and put the terminal back as it was before it.

    An agent stopped mid-session can leave the terminal in the raw mode its
    interface uses. A no-op when stdin is not a terminal, and on Windows.
    """
    if sys.platform == "win32":
        return run()
    import termios

    try:
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
    except (OSError, ValueError, termios.error, AttributeError):
        return run()
    try:
        return run()
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        except (OSError, termios.error):
            pass
