"""Keep a task going across plans when one runs out: the engine of ``cswap go``.

:class:`Supervisor` runs one coding agent in the foreground with the terminal
attached, and when that agent's plan is spent it starts the next one that has
room, without asking:

1. another Claude account, by switching to it and resuming the same
   conversation (``claude --resume <session id> continue``);
2. Codex, on the ChatGPT plan, started with a brief of the task
   (``handoff.build_brief``) as its first prompt;
3. Gemini, on the Google plan through Antigravity (``agy -i <brief>``).

The order and the plans used are ``fallback.order``, less the plans turned
off in ``fallback.disabled``.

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

**One decision.** :func:`decide` picks the plan, from a :class:`Standing`
per plan: :func:`claude_standing` (which settles the Claude accounts) and
:func:`plan_standing`. ``cswap go`` and the ``cswap plans`` board both call
them, the board with a ``dry_run`` :class:`ClaudeSide` that names the
account it would move to without switching. A standing carries a
:class:`PlanState`, the plan's state in the words both show (``ready``,
``near its limit (86% of 5h)``, ``out until 14:10``), and
:meth:`Decision.line` is the sentence ``cswap go`` says before it starts.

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
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from claude_swap import handoff, oauth, plans, spawn
from claude_swap.autoswitch import AutoSwitchEngine, SwitchEvent, TickOutcome
from claude_swap.lines import BindingWindow
from claude_swap.settings import AutoSwitchSettings, FallbackSettings
from claude_swap.switcher import ClaudeAccountSwitcher

#: Exit code when no plan can take the task: the "blocked" code of ``cswap auto``.
EXIT_NO_PLAN = 3

STOP_TIMEOUT_S = 10.0

_NAMES = plans.NAMES
# Key of a live login cswap does not manage, among the refused accounts.
_UNMANAGED = ""

_logger = logging.getLogger("claude-swap")

# A plan's state, as the board and the decision line put it.
READY = "ready"
NEAR = "near"
OUT = "out"
SIGNED_OUT = "signed_out"
UNREADABLE = "unreadable"
NOT_INSTALLED = "not_installed"
OFF = "off"
UNMANAGED = "unmanaged"
HELD = "held"
# Codex or Gemini already started in this run: it is not started twice.
RAN = "ran"

#: A plan with room reads as near its limit from here: the ring's warning tone.
NEAR_LIMIT_PCT = 70.0


@dataclass(frozen=True)
class PlanState:
    """Where a plan stands, in plain words.

    ``kind`` is one of the constants above, ``text`` the words (``out until
    14:10``), ``fix`` the command that mends it when one does, and
    ``detail`` why usage could not be read.
    """

    kind: str
    text: str
    fix: str | None = None
    detail: str | None = None

    def clause(self, who: str) -> str:
        """``who`` and this state as part of a sentence."""
        if self.kind == UNREADABLE:
            return f"could not read {who}'s usage" + (
                f" ({self.detail})" if self.detail else ""
            )
        return f"{who} is {self.text}"


def window_state(
    room: bool, label: str, pct: float, resets_at: datetime | None, now: datetime
) -> PlanState:
    """A readable plan's state from the window that decides it.

    Out (no room) until that window resets; with room, near its limit from
    :data:`NEAR_LIMIT_PCT` used, ready below it.
    """
    if not room:
        if resets_at is not None and resets_at > now:
            return PlanState(OUT, f"out until {oauth.reset_clock_string(resets_at, now)}")
        if label == oauth.REJECTED_LABEL:
            return PlanState(OUT, "out: refused")
        return PlanState(OUT, f"out ({pct:.0f}% of {label})")
    if pct >= NEAR_LIMIT_PCT:
        return PlanState(NEAR, f"near its limit ({pct:.0f}% of {label})")
    return PlanState(READY, "ready")


def unreadable_state(detail: str | None, fix: str | None = None) -> PlanState:
    """A plan whose usage cannot be read, and why."""
    text = f"usage unreadable: {detail}" if detail else "usage unreadable"
    return PlanState(UNREADABLE, text, fix, detail)


def usage_state(plan: plans.PlanUsage, threshold: float, now: datetime) -> PlanState:
    """A Codex or Gemini plan's state against ``fallback.threshold``.

    Out until the last window over the threshold resets (or with no time,
    when one of them has none); otherwise near or ready by the fullest
    window. The windows are the ones :func:`plans.has_room` judges on.
    """
    if plan.status == plans.STATUS_NOT_INSTALLED:
        return PlanState(NOT_INSTALLED, "not installed")
    if plan.signed_out:
        text = f"signed out: run {plan.fix}" if plan.fix else "signed out"
        return PlanState(SIGNED_OUT, text, plan.fix, plan.detail)
    windows = plans.deciding_windows(plan)
    if not windows:
        return unreadable_state(plan.detail, plan.fix)
    over = [w for w in windows if w.used_percent >= threshold]
    if over:
        unknown = [w for w in over if w.resets_at is None]
        window = (
            max(unknown, key=lambda w: w.used_percent)
            if unknown
            else max(over, key=lambda w: w.resets_at)
        )
        return window_state(False, window.label, window.used_percent, window.resets_at, now)
    fullest = max(windows, key=lambda w: w.used_percent)
    return window_state(True, fullest.label, fullest.used_percent, fullest.resets_at, now)


def binding_state(binding: BindingWindow | None, now: datetime) -> PlanState:
    """A Claude account's state from the window binding it under its lines."""
    if binding is None:
        return unreadable_state(None)
    resets_at = _parse_reset(binding.resets_at)
    return window_state(not binding.over, binding.label, binding.pct, resets_at, now)


def _parse_reset(value: str | None) -> datetime | None:
    """An ISO reset time as an aware datetime, or None."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class Standing:
    """One plan as the decision sees it.

    ``room`` is True, False, or None when its usage could not be read;
    ``label`` names it (for Claude, the account it would run on), and
    ``state`` says where it stands. ``passed`` holds, for Claude, the
    accounts it went past: the live login it would leave, or every account
    when none has room.
    """

    provider: str
    label: str
    room: bool | None
    state: PlanState
    passed: tuple[tuple[str, PlanState], ...] = ()

    def clauses(self) -> list[str]:
        """Why this plan was passed over."""
        if self.passed:
            return [state.clause(who) for who, state in self.passed]
        return [self.state.clause(self.label)]


@dataclass(frozen=True)
class Decision:
    """The plan to start, and every standing looked at to choose it.

    ``index`` is the chosen plan's place in ``looked``; ``anyway`` marks a
    plan chosen with its usage unreadable because none had room.
    """

    looked: tuple[Standing, ...]
    index: int | None = None
    anyway: bool = False

    @property
    def chosen(self) -> Standing | None:
        return None if self.index is None else self.looked[self.index]

    @property
    def provider(self) -> str | None:
        chosen = self.chosen
        return None if chosen is None else chosen.provider

    def reasons(self) -> list[str]:
        """Why: the plans passed over, or the chosen plan's own state."""
        chosen = self.chosen
        if chosen is None or self.anyway:
            return [clause for standing in self.looked for clause in standing.clauses()]
        before = [
            clause for standing in self.looked[: self.index] for clause in standing.clauses()
        ]
        own = [state.clause(who) for who, state in chosen.passed]
        return before + own or [chosen.state.text]

    def line(self, start: str = "Starting") -> str:
        """The decision in one sentence: ``Starting Claude 2 (b@x): Claude 1 is out until 14:10.``"""
        chosen = self.chosen
        if chosen is None:
            if not self.looked:
                return "No plan is in rotation: turn one on with `cswap plans on <plan>`."
            return "No plan has room: " + "; ".join(self.reasons()) + "."
        anyway = " anyway" if self.anyway else ""
        return f"{start} {chosen.label}{anyway}: " + "; ".join(self.reasons()) + "."

    def passed_sentences(self) -> list[str]:
        """The plans passed over, a sentence each, for the line after a limit hit."""
        if self.chosen is None:
            return [self.line()]
        sentences: list[str] = []
        for standing in self.looked[: self.index + 1]:
            if standing is self.chosen and not self.anyway:
                break
            name = _NAMES[standing.provider]
            if standing.room is None:
                sentences.append(f"Could not read {standing.label}'s usage.")
            elif standing.state.kind == NOT_INSTALLED:
                sentences.append(f"{name} is not installed.")
            elif standing.provider == plans.CLAUDE:
                sentences.append("No Claude account has room.")
            elif standing.state.kind != RAN:
                sentences.append(f"{name} has no room.")
        return sentences


def decide(order: Sequence[str], standing: Callable[[str], Standing]) -> Decision:
    """The plan to run next: the first in ``order`` with room.

    Failing that, the first whose usage could not be read (``anyway``).
    ``standing`` is asked for plans in order and not for those after the
    one chosen by room. With nothing to run, ``index`` is None.
    """
    looked: list[Standing] = []
    first_unreadable: int | None = None
    for provider in order:
        current = standing(provider)
        looked.append(current)
        if current.room is True:
            return Decision(tuple(looked), len(looked) - 1)
        if current.room is None and first_unreadable is None:
            first_unreadable = len(looked) - 1
    if first_unreadable is not None:
        return Decision(tuple(looked), first_unreadable, anyway=True)
    return Decision(tuple(looked))


def plan_standing(
    plan: plans.PlanUsage, threshold: float, now: datetime
) -> Standing:
    """A Codex or Gemini plan's standing. Not installed is no room."""
    state = usage_state(plan, threshold, now)
    room = False if state.kind == NOT_INSTALLED else plans.has_room(plan, threshold)
    return Standing(plan.provider, _NAMES[plan.provider], room, state)


def claude_standing(
    claude: "ClaudeSide", which: Callable[[str], str | None]
) -> Standing:
    """Claude's standing: ``claude.settle()``, unless ``claude`` is not on PATH."""
    if which(plans.CLI[plans.CLAUDE]) is None:
        return Standing(
            plans.CLAUDE, "Claude", False, PlanState(NOT_INSTALLED, "not installed")
        )
    room = claude.settle()
    return Standing(plans.CLAUDE, claude.label(), room, claude.state(), claude.passed())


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

    Each :meth:`settle` also leaves its census behind: every account the
    engine could run on with its :class:`PlanState` (:meth:`states`), the
    account the task would start on (:meth:`landing`) and the accounts
    passed over to get there (:meth:`passed`). With ``dry_run`` the engine
    decides as ``cswap auto --dry-run`` does: it names the account it would
    move to and switches nothing, refreshes no token and writes no state.
    """

    def __init__(
        self,
        switcher: ClaudeAccountSwitcher,
        settings: AutoSwitchSettings,
        *,
        clock: Callable[[], float] = time.time,
        dry_run: bool = False,
    ) -> None:
        self._switcher = switcher
        self._clock = clock
        self._engine = AutoSwitchEngine(
            switcher, settings, self._on_event, clock=clock, dry_run=dry_run
        )
        self._refused: dict[str, datetime | None] = {}
        # The account a dry-run tick named, for this settle.
        self._would_switch_to: str | None = None
        self._states: dict[str, PlanState] = {}
        self._state = unreadable_state(None)
        self._passed: tuple[tuple[str, PlanState], ...] = ()

    def _on_event(self, event: Any) -> None:
        _logger.debug("fallback: %s", event.human())
        if isinstance(event, SwitchEvent) and event.dry_run and event.to_ref:
            self._would_switch_to = str(event.to_ref.get("number"))

    def landing(self) -> str | None:
        """The account a task would start on; None for a login cswap does not manage."""
        return self._would_switch_to or self._switcher.current_account_number()

    def label(self) -> str:
        """That account in words: ``Claude 2 (b@example.com)``."""
        number = self.landing()
        if number is None:
            return "Claude"
        email = self._switcher.account_email(number)
        return f"Claude {number} ({email})" if email else f"Claude {number}"

    def states(self) -> dict[str, PlanState]:
        """The last settle's state of every account the engine could run on."""
        return dict(self._states)

    def state(self) -> PlanState:
        """The last settle's state of the account it would start on."""
        return self._state

    def passed(self) -> tuple[tuple[str, PlanState], ...]:
        """The accounts the last settle went past, as ``("Claude 1", state)``."""
        return self._passed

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
        now = datetime.fromtimestamp(self._clock(), tz=timezone.utc)
        self._would_switch_to = None
        current = self._switcher.current_account_number()
        if current is None:
            # No managed login to rank against or switch away from.
            room = _UNMANAGED not in refused
            self._states = {}
            self._state = self._unmanaged_state(refused, now)
            self._passed = () if room else (("Claude", self._state),)
            return room
        managed = {key: reset for key, reset in refused.items() if key != _UNMANAGED}
        bindings = self._engine.bindings_by_account(rejected=managed)
        self._states = {
            number: binding_state(binding, now) for number, binding in bindings.items()
        }
        room = {
            number: None if binding is None else not binding.over
            for number, binding in bindings.items()
        }
        result = self._decide(current, managed, room)
        landing = self.landing()
        self._state = self._states.get(landing) or unreadable_state(None)
        if result is False:
            self._passed = tuple(
                (f"Claude {number}", state) for number, state in self._states.items()
            )
        elif result is True and landing != current and current in self._states:
            self._passed = ((f"Claude {current}", self._states[current]),)
        else:
            self._passed = ()
        return result

    def _decide(
        self, current: str, managed: dict[str, str | None], room: dict[str, bool | None]
    ) -> bool | None:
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

    def _unmanaged_state(self, refused: dict[str, str | None], now: datetime) -> PlanState:
        if _UNMANAGED in refused:
            reset = _parse_reset(refused[_UNMANAGED])
            return window_state(False, oauth.REJECTED_LABEL, 100.0, reset, now)
        # Worded without a colon: the decision line quotes it after one.
        if self._switcher.has_live_login():
            return PlanState(
                UNMANAGED, "not managed by cswap yet (run cswap add)", "cswap add"
            )
        return PlanState(
            SIGNED_OUT,
            f"signed out (run {plans.CLAUDE_SIGN_IN_FIX})",
            plans.CLAUDE_SIGN_IN_FIX,
        )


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

    def _standing(self, provider: str) -> Standing:
        """One plan's standing; Codex and Gemini run at most once a run."""
        if provider == plans.CLAUDE:
            return claude_standing(self._claude, self._which)
        if provider in self._started:
            return Standing(
                provider, _NAMES[provider], False, PlanState(RAN, "already used in this run")
            )
        return plan_standing(
            self._read_plan(provider), self._settings.threshold, datetime.now(timezone.utc)
        )

    @staticmethod
    def _clock_text(when: datetime) -> str:
        return oauth.reset_clock_string(when, datetime.now(timezone.utc))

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

    def _announce(self, decision: Decision, hit_text: str | None) -> None:
        """Say what starts: the decision line first, the carry-on line after a hit."""
        if hit_text is None:
            self._say(decision.line())
            return
        parts = [hit_text, *decision.passed_sentences()]
        if decision.anyway:
            parts.append("Starting it anyway.")
        elif decision.provider == plans.CLAUDE:
            parts.append(f"Continuing on {self._claude.label()}.")
        else:
            name = _NAMES[decision.provider]
            if self._tailer is not None:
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
            decision = decide(self._settings.rotation, self._standing)
            provider = decision.provider
            if provider is None:
                self._say(" ".join(([hit_text] if hit_text else []) + [decision.line()]))
                return EXIT_NO_PLAN
            argv = self._argv(provider, hit)
            self._announce(decision, hit_text)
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
