"""Every plan in one place: the board ``cswap plans`` prints, its doctor and sign-in.

**The board.** One row per plan: each Claude account cswap manages (the live
login first), then Codex and Gemini, in the order of ``fallback.order``. A
row holds the plan's usage (:class:`plans.PlanUsage`), its state in plain
words (:class:`fallback.PlanState`) and whether ``cswap go`` would start it
now. That marker is :func:`fallback.decide` over the standings ``cswap go``
decides on (:func:`fallback.claude_standing`, :func:`fallback.plan_standing`),
with a dry-run :class:`fallback.ClaudeSide`: the board and ``cswap go``
cannot disagree, and the board switches nothing. Plans that are off
(``fallback.disabled``, or left out of the order) and accounts held out with
``cswap disable`` come last, dimmed; they keep the state their usage reads as
``plan_state`` for the doctor. A live Claude login cswap does not manage is
one ``Claude`` row that says to run ``cswap add``.

**The doctor.** One :class:`Check` per provider: its CLI found and the
version it prints (against :data:`plans.MIN_VERSIONS`), signed in, usage
readable, and the one command that fixes what is wrong. It reads the same
board, so it checks with the same reads the board shows.

**Sign-in.** :func:`sign_in` runs the provider's own sign-in
(:data:`plans.SIGN_IN`) in the foreground on this terminal and never sees a
token.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone

from claude_swap import fallback, plans, rings, spawn
from claude_swap.exceptions import ConfigError
from claude_swap.json_output import SCHEMA_VERSION
from claude_swap.models import AccountsSnapshot
from claude_swap.printer import bold_accent, dimmed, muted, reddened, yellowed
from claude_swap.settings import FallbackSettings
from claude_swap.switcher import ClaudeAccountSwitcher

#: The mark on the row ``cswap go`` would start.
MARKER = "▸"
#: How the board words the decision.
NEXT_LEAD = "cswap go would start"

_ACCOUNT_WIDTH = 28
_HELD = fallback.PlanState(
    fallback.HELD, "held out of rotation: see cswap list", "cswap list"
)


@dataclass(frozen=True)
class Row:
    """One plan on the board.

    ``state`` is what the row shows; ``plan_state`` what its usage reads as,
    which differs only for a plan that is off. ``on`` is in rotation;
    ``disabled`` marks a Claude account held out with ``cswap disable``.
    """

    usage: plans.PlanUsage
    state: fallback.PlanState
    plan_state: fallback.PlanState
    on: bool = True
    next: bool = False
    disabled: bool = False


@dataclass(frozen=True)
class Board:
    """The rows in board order, the decision they show, and the settings read."""

    rows: tuple[Row, ...]
    decision: fallback.Decision
    settings: FallbackSettings

    @property
    def next_row(self) -> Row | None:
        return next((row for row in self.rows if row.next), None)


def _off(provider: str) -> fallback.PlanState:
    fix = f"cswap plans on {provider}"
    return fallback.PlanState(fallback.OFF, f"off: run {fix}", fix)


def _providers(settings: FallbackSettings) -> list[str]:
    """Every provider: the order first, then any left out of it."""
    return [*settings.order, *(p for p in plans.PROVIDERS if p not in settings.order)]


def read(
    take: Callable[[], AccountsSnapshot],
    claude: fallback.ClaudeSide,
    *,
    settings: FallbackSettings,
    which: Callable[[str], str | None] = shutil.which,
    codex: Callable[[], plans.PlanUsage] | None = None,
    gemini: Callable[[], plans.PlanUsage] | None = None,
    now: datetime | None = None,
) -> Board:
    """Read every plan and build the board.

    ``take`` is the usage pass (``SnapshotSource.take``), run once, beside
    the Codex and Gemini reads (:func:`plans.read_all`). ``claude`` should be
    a dry-run :class:`fallback.ClaudeSide`.
    """
    taken: list[AccountsSnapshot] = []

    def take_once() -> AccountsSnapshot:
        snapshot = take()
        taken.append(snapshot)
        return snapshot

    usages = plans.read_all(take_once, codex=codex, gemini=gemini)
    return build(taken[0], usages, claude=claude, settings=settings, which=which, now=now)


def build(
    snapshot: AccountsSnapshot,
    usages: Sequence[plans.PlanUsage],
    *,
    claude: fallback.ClaudeSide,
    settings: FallbackSettings,
    which: Callable[[str], str | None] = shutil.which,
    now: datetime | None = None,
) -> Board:
    """The board from plans already read: the decision, then a row per plan."""
    now = now or datetime.now(timezone.utc)
    installed = which(plans.CLI[plans.CLAUDE]) is not None
    standings = {plans.CLAUDE: fallback.claude_standing(claude, which)}
    for usage in usages:
        if usage.provider != plans.CLAUDE:
            standings[usage.provider] = fallback.plan_standing(
                usage, settings.threshold, now
            )
    decision = fallback.decide(settings.rotation, standings.__getitem__)

    groups: dict[str, list[Row]] = {provider: [] for provider in plans.PROVIDERS}
    groups[plans.CLAUDE] = _claude_rows(
        snapshot, [u for u in usages if u.provider == plans.CLAUDE],
        claude, installed, settings, decision,
    )
    for usage in usages:
        if usage.provider == plans.CLAUDE:
            continue
        plan_state = standings[usage.provider].state
        on = not settings.is_off(usage.provider)
        groups[usage.provider].append(
            Row(
                usage,
                plan_state if on else _off(usage.provider),
                plan_state,
                on=on,
                next=decision.provider == usage.provider,
            )
        )
    rows = [row for p in settings.rotation for row in groups[p] if row.on]
    rows += [row for p in _providers(settings) for row in groups[p] if not row.on]
    return Board(tuple(rows), decision, settings)


def _claude_rows(
    snapshot: AccountsSnapshot,
    usages: list[plans.PlanUsage],
    claude: fallback.ClaudeSide,
    installed: bool,
    settings: FallbackSettings,
    decision: fallback.Decision,
) -> list[Row]:
    plan_off = settings.is_off(plans.CLAUDE)
    chosen = decision.provider == plans.CLAUDE
    landing = claude.landing() if installed else None
    states = claude.states() if installed else {}
    not_installed = fallback.PlanState(fallback.NOT_INSTALLED, "not installed")
    accounts = [acc for acc in snapshot.accounts if acc.kind != "api_key"]

    def row(usage, plan_state, *, number=None, disabled=False) -> Row:
        if plan_off:
            return Row(usage, _off(plans.CLAUDE), plan_state, on=False, disabled=disabled)
        if disabled:
            fix = f"cswap enable {number}"
            state = fallback.PlanState(fallback.OFF, f"off: run {fix}", fix)
            return Row(usage, state, plan_state, on=False, disabled=True)
        return Row(usage, plan_state, plan_state, next=chosen and landing == number)

    rows: list[Row] = []
    if installed and landing is None:
        # The login plain `claude` would use is not one of cswap's slots.
        state = claude.state()
        usage = usages[0] if not accounts else plans.PlanUsage(
            plans.CLAUDE, "Claude", status=plans.STATUS_UNAVAILABLE,
            detail=state.text, fix=state.fix,
        )
        rows.append(row(usage, state))
    elif not accounts:
        rows.append(row(usages[0], not_installed if not installed else claude.state()))
    pairs = sorted(zip(accounts, usages), key=lambda pair: not pair[0].is_active)
    for acc, usage in pairs:
        if not installed:
            plan_state = not_installed
        elif usage.signed_out:
            plan_state = fallback.PlanState(
                fallback.SIGNED_OUT, f"signed out: run {usage.fix}", usage.fix
            )
        else:
            plan_state = states.get(acc.number, _HELD)
        rows.append(
            row(
                usage, plan_state, number=acc.number,
                disabled=acc.disabled and not acc.is_active,
            )
        )
    return rows


# -- text and JSON --------------------------------------------------------


def _title(usage: plans.PlanUsage) -> str:
    title = usage.label
    if usage.provider == plans.CLAUDE and usage.account:
        account = usage.account
        if len(account) > _ACCOUNT_WIDTH:
            account = account[: _ACCOUNT_WIDTH - 1] + "…"
        title += f" ({account})"
    if usage.plan:
        title += f" · {usage.plan}"
    return title


def _glyph(usage: plans.PlanUsage) -> tuple[str, str]:
    """``(plain, styled)``: the compact ring of the fullest track, or a dot."""
    windows = rings.ring_windows(usage)
    if not windows:
        return "·", dimmed("·")
    used = max(w.used_percent for w in windows)
    return rings.compact_glyph(used), rings.compact_ring(used)


_STATE_STYLES = {
    fallback.READY: lambda text: text,
    fallback.NEAR: yellowed,
    fallback.OUT: reddened,
}


def render(board: Board) -> str:
    """The board as text: a line per plan, then what ``cswap go`` would do."""
    titles = [_title(row.usage) for row in board.rows]
    width = max((len(title) for title in titles), default=0)
    lines = []
    for row, title in zip(board.rows, titles):
        plain_glyph, glyph = _glyph(row.usage)
        name = title.ljust(width)
        if not row.on:
            lines.append(dimmed(f"  {plain_glyph} {name}  {row.state.text}"))
            continue
        mark = bold_accent(MARKER) if row.next else " "
        style = _STATE_STYLES.get(row.state.kind, muted)
        lines.append(f"{mark} {glyph} {name}  {style(row.state.text)}")
    lines += ["", board.decision.line(NEXT_LEAD)]
    return "\n".join(lines)


def payload(board: Board) -> dict:
    """``cswap plans --json``: the board's rows and the decision."""
    following = board.next_row
    return {
        "schemaVersion": SCHEMA_VERSION,
        "order": list(board.settings.order),
        "disabled": list(board.settings.disabled),
        "threshold": board.settings.threshold,
        "next": None if following is None else {
            "provider": following.usage.provider,
            "label": following.usage.label,
            "account": following.usage.account,
        },
        "decision": board.decision.line(NEXT_LEAD),
        "plans": [
            {
                **plans.plan_to_json(row.usage),
                "state": row.state.kind,
                "stateText": row.state.text,
                "fix": row.state.fix,
                "inRotation": row.on,
                "next": row.next,
            }
            for row in board.rows
        ],
    }


# -- doctor ---------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    """One provider's setup: ``ready`` when nothing needs fixing."""

    provider: str
    on: bool
    ready: bool
    text: str
    fix: str | None = None


def read_versions(
    *, run: plans.Run = spawn.run, which: Callable[[str], str | None] = shutil.which
) -> dict[str, plans.CliVersion]:
    """Each provider's CLI and version, asked at once."""
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="cswap-doctor") as pool:
        found = {
            provider: pool.submit(plans.read_version, provider, run=run, which=which)
            for provider in plans.PROVIDERS
        }
        return {provider: future.result() for provider, future in found.items()}


_READABLE = (fallback.READY, fallback.NEAR, fallback.OUT)


def doctor(board: Board, versions: Mapping[str, plans.CliVersion]) -> list[Check]:
    """A check per provider, in the board's order, off ones included."""
    checks = []
    for provider in _providers(board.settings):
        on = not board.settings.is_off(provider)
        cli = plans.CLI[provider]
        found = versions[provider]
        if found.path is None:
            fix = f"cswap plans off {provider}" if on else None
            checks.append(Check(provider, on, False, f"{cli} not found on PATH", fix))
            continue
        needed = plans.MIN_VERSIONS[provider]
        if found.version is None:
            text = f"{cli} found, version unknown"
            checks.append(Check(provider, on, False, text, plans.UPDATE[provider]))
            continue
        if found.version < needed:
            text = f"{cli} {found.text}, older than {'.'.join(map(str, needed))}"
            checks.append(Check(provider, on, False, text, plans.UPDATE[provider]))
            continue
        rows = [row for row in board.rows if row.usage.provider == provider]
        if provider == plans.CLAUDE:
            words, ready, fix = _claude_login(rows)
        else:
            words, ready, fix = _plan_login(rows[0].plan_state)
        checks.append(Check(provider, on, ready, f"{cli} {found.text} · {words}", fix))
    return checks


def _plan_login(state: fallback.PlanState) -> tuple[str, bool, str | None]:
    if state.kind == fallback.SIGNED_OUT:
        return "signed out", False, state.fix
    if state.kind in _READABLE:
        return "signed in · usage readable", True, None
    return f"signed in · {state.text}", False, state.fix


def _claude_login(rows: list[Row]) -> tuple[str, bool, str | None]:
    rows = [row for row in rows if not row.disabled]
    for row in rows:
        if row.plan_state.kind == fallback.UNMANAGED:
            return "not managed by cswap", False, row.plan_state.fix
    accounts = [row for row in rows if row.usage.label != "Claude"]
    if not accounts:
        state = rows[0].plan_state if rows else fallback.unreadable_state(None)
        if state.kind == fallback.SIGNED_OUT:
            return "signed out", False, state.fix
        return state.text, False, state.fix
    signed_out = [row for row in accounts if row.plan_state.kind == fallback.SIGNED_OUT]
    if signed_out:
        who = ", ".join(row.usage.label for row in signed_out)
        return f"{who} signed out", False, signed_out[0].plan_state.fix
    count = f"signed in ({len(accounts)} account{'s' if len(accounts) != 1 else ''})"
    for row in accounts:
        if row.plan_state.kind not in _READABLE:
            words = f"{count} · {row.usage.label} {row.plan_state.text}"
            return words, False, row.plan_state.fix
    return f"{count} · usage readable", True, None


def doctor_exit_code(checks: Sequence[Check]) -> int:
    """0 when every plan in rotation is ready, 1 otherwise."""
    return 0 if all(check.ready for check in checks if check.on) else 1


def render_doctor(checks: Sequence[Check]) -> str:
    lines = []
    for check in checks:
        word = "off" if not check.on else "ok" if check.ready else "fix"
        name = plans.NAMES[check.provider]
        line = f"{word:<4} {name:<7} {check.text}"
        if check.fix and not check.ready:
            line += f" → run: {check.fix}"
        if not check.on:
            line = dimmed(line)
        elif not check.ready:
            line = yellowed(line)
        lines.append(line)
    return "\n".join(lines)


# -- sign-in --------------------------------------------------------------


def live_login_unmanaged(switcher: ClaudeAccountSwitcher) -> bool:
    """Whether Claude Code is signed in to a login cswap has no slot for."""
    return switcher.has_live_login() and switcher.current_account_number() is None


def sign_in(
    provider: str,
    *,
    which: Callable[[str], str | None] = shutil.which,
    run: plans.Run = spawn.run,
    say: Callable[[str], None],
    unmanaged_login: bool,
) -> int:
    """Run a provider's own sign-in on this terminal; return its exit code.

    Claude Code is started and signed in with ``/login`` inside it, then
    ``cswap add`` takes the new login. While the live Claude login is one
    cswap does not manage, nothing is started: signing in with another
    account would replace the only copy of it, so ``cswap add`` comes first.
    """
    if provider not in plans.SIGN_IN:
        raise ConfigError(
            f"'{provider}' is not a plan cswap can sign in to; the plans are "
            f"{', '.join(plans.PROVIDERS)}"
        )
    argv = list(plans.SIGN_IN[provider])
    name = plans.NAMES[provider]
    if which(argv[0]) is None:
        say(f"{name} is not installed: {argv[0]} is not on PATH.")
        return 1
    if provider == plans.CLAUDE:
        if unmanaged_login:
            say(
                "The live Claude login is not managed by cswap yet. Run `cswap add` "
                "first, so signing in with another account does not lose it."
            )
            return 1
        say(
            "Starting Claude Code. Sign in with /login (do not run /logout first), "
            "then exit it."
        )
    elif provider == plans.GEMINI:
        say("Starting Antigravity, which signs in as it starts. Exit it once you are signed in.")
    code = run(argv).returncode
    if code == 0 and provider == plans.CLAUDE:
        say("Now run `cswap add` so cswap manages that login.")
    return code
