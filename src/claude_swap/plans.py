"""Usage of every plan a task can run on: Claude accounts, Codex and Gemini.

One read model, :class:`PlanUsage`, for the three providers ``cswap rings``
draws and ``cswap go`` falls back across.

* **Claude** rows are built from an :class:`AccountsSnapshot`, so they carry
  whatever the usage store holds and this module sends nothing for them.
* **Codex** (a ChatGPT plan) is read from
  ``https://chatgpt.com/backend-api/wham/usage`` with the access token the
  Codex CLI (0.172.0) keeps in ``$CODEX_HOME/auth.json``. The answer carries
  ``plan_type``, ``email`` and ``rate_limit.primary_window`` /
  ``secondary_window`` with ``used_percent``, ``limit_window_seconds`` and
  ``reset_at`` or ``reset_after_seconds``; 401 and 403 mean the token expired.
  ``additional_rate_limits`` are per-model limits.
* **Gemini** (a Google plan through the Antigravity CLI) is read by running
  ``agy --print /usage --output-format json``, which Antigravity answers
  natively from 1.1.11 on (measured on 1.5.20); an older release hands
  ``/usage`` to the model as a prompt, so it is never asked. The buckets are
  ``gemini-5h``, ``gemini-weekly``, ``3p-5h`` and ``3p-weekly``, each with a
  ``remainingFraction`` and a reset time; 1.5.20 writes them in snake case
  and gives a bucket nothing has used the reset ``1970-01-01T00:00:00Z``,
  which is read as no reset.

Both readers are read-only: no token is refreshed, written, printed or
logged, and a failure is a status, never an exception. The request and the
subprocess runner are arguments, so a caller under test needs neither the
network nor the binaries. A plan that cannot be read carries ``fix``, the
one command that mends it, when there is one.

**The CLIs.** :data:`MIN_VERSIONS` is the oldest release of each CLI that
cswap has been checked against: Claude Code 2.1.334 for the ``--session-id``
and ``--resume`` lines ``cswap go`` runs, Codex CLI 0.172.0 for ``codex
[PROMPT]`` and the usage endpoint, and Antigravity 1.1.11, the first whose
print mode answers ``/usage`` (measured on 1.5.20). Each prints its version
its own way (``2.1.335 (Claude Code)``, ``codex-cli 0.172.0``, ``1.5.21``),
so :func:`read_version` takes the first ``x.y.z`` it prints. Each signs in
and updates with its own command (:data:`SIGN_IN`, :data:`UPDATE`), read
from their ``--help`` on Claude Code 2.1.335, Codex CLI 0.172.0 and
Antigravity 1.5.21. Claude Code is started plainly and signed in with
``/login`` inside it, the way the README adds an account: ``claude auth
login`` exists too, but whether it ends the login it replaces the way
``/logout`` can (revoking the refresh token a cswap slot holds) has not
been measured. Antigravity has no login subcommand and signs in when ``agy``
starts.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from claude_swap import paths, spawn, subscription
from claude_swap.json_output import USAGE_RELOGIN_REQUIRED, USAGE_TOKEN_EXPIRED
from claude_swap.models import AccountsSnapshot

CLAUDE = "claude"
CODEX = "codex"
GEMINI = "gemini"
#: The order the rings are drawn in and the default fallback order.
PROVIDERS = (CLAUDE, CODEX, GEMINI)

STATUS_OK = "ok"
STATUS_TOKEN_EXPIRED = "token_expired"
STATUS_UNAVAILABLE = "unavailable"
STATUS_NOT_INSTALLED = "not_installed"

#: Each provider by name.
NAMES = {CLAUDE: "Claude", CODEX: "Codex", GEMINI: "Gemini"}
#: The command each provider runs as.
CLI = {CLAUDE: "claude", CODEX: "codex", GEMINI: "agy"}
#: Each provider's own sign-in, run in the foreground by ``cswap plans login``.
SIGN_IN = {CLAUDE: ("claude",), CODEX: ("codex", "login"), GEMINI: ("agy",)}
#: Each provider's own update command.
UPDATE = {CLAUDE: "claude update", CODEX: "codex update", GEMINI: "agy update"}
#: The command that mends a Claude login only a new sign-in can fix.
CLAUDE_SIGN_IN_FIX = "cswap plans login claude"
VERSION_TIMEOUT_S = 5.0
# The first x.y.z a CLI prints for --version.
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)")

CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CODEX_TIMEOUT_S = 5.0
CODEX_EXPIRED_DETAIL = "Codex token expired: run `codex` to refresh it"
_CODEX_SIGNED_OUT = "not signed in: run `codex login`"
NO_CLAUDE_ACCOUNT_DETAIL = "no subscription account added: run `cswap add`"

# First Antigravity release whose print mode answers /usage itself.
AGY_MIN_VERSION = (1, 1, 11)
#: The oldest release of each CLI cswap has been checked against (module docstring).
MIN_VERSIONS = {CLAUDE: (2, 1, 334), CODEX: (0, 172, 0), GEMINI: AGY_MIN_VERSION}
AGY_VERSION_TIMEOUT_S = 3.0
# agy 1.5.20 answered /usage in 5.6 to 8.2 s on a MacBook (measured 2026-12-02).
AGY_USAGE_TIMEOUT_S = 20.0
_AGY_BUCKETS = {
    "gemini-5h": "5h Gemini",
    "gemini-weekly": "7d Gemini",
    "3p-5h": "5h Claude/GPT",
    "3p-weekly": "7d Claude/GPT",
}
# The buckets a session on a Gemini model draws on.
_GEMINI_OWN_PREFIX = "gemini-"

Fetch = Callable[[str, dict[str, str], float], tuple[int, bytes]]
Run = Callable[..., "subprocess.CompletedProcess[Any]"]
Which = Callable[[str], str | None]


@dataclass(frozen=True)
class PlanWindow:
    """One usage window of a plan.

    ``scoped`` marks a window that limits one model, not the account: it is
    kept off the rings and out of :func:`has_room`.
    """

    id: str
    label: str
    used_percent: float
    resets_at: datetime | None = None
    scoped: bool = False


@dataclass(frozen=True)
class PlanUsage:
    """One subscription's usage as read just now, or why it could not be.

    ``status`` is ``ok``, ``token_expired``, ``unavailable`` (installed, not
    readable) or ``not_installed`` (its CLI is not on PATH). ``account`` is
    the login's email where known. ``active`` and ``age_seconds`` are set on
    Claude rows only: the live login, and how old the stored reading is.
    ``signed_out`` says that no login is there to read with, and ``fix`` is
    the command that mends what ``detail`` describes, when one does.
    """

    provider: str
    label: str
    plan: str | None = None
    status: str = STATUS_OK
    detail: str | None = None
    windows: tuple[PlanWindow, ...] = ()
    account: str | None = None
    active: bool = False
    age_seconds: float | None = None
    signed_out: bool = False
    fix: str | None = None


def deciding_windows(plan: PlanUsage) -> tuple[PlanWindow, ...]:
    """The windows a plan's room is judged on: its account-wide ones.

    Gemini's are its ``gemini-*`` buckets when it reports any, because the
    session started on it runs a Gemini model; the ``3p-*`` buckets meter
    the other vendors' models inside Antigravity. None for a plan that is
    not readable.
    """
    if plan.status != STATUS_OK:
        return ()
    windows = tuple(w for w in plan.windows if not w.scoped)
    if plan.provider == GEMINI:
        own = tuple(w for w in windows if w.id.startswith(_GEMINI_OWN_PREFIX))
        windows = own or windows
    return windows


def has_room(plan: PlanUsage, threshold: float) -> bool | None:
    """Whether every deciding window is under ``threshold`` percent.

    ``None`` when that cannot be told: the plan is not readable, or it
    reports no account-wide window (:func:`deciding_windows`).
    """
    windows = deciding_windows(plan)
    if not windows:
        return None
    return all(w.used_percent < threshold for w in windows)


@dataclass(frozen=True)
class CliVersion:
    """A provider's CLI as found on this machine.

    ``path`` is None when it is not on PATH; ``version`` is None when it
    did not say, and ``text`` is that version as printed (``2.1.335``).
    """

    path: str | None
    version: tuple[int, ...] | None = None
    text: str | None = None


def read_version(
    provider: str, *, run: Run = spawn.run, which: Which = shutil.which
) -> CliVersion:
    """Find a provider's CLI and ask it its version. Never raises."""
    path = which(CLI[provider])
    if path is None:
        return CliVersion(None)
    try:
        done = run(
            [path, "--version"],
            capture_output=True, text=True, stdin=subprocess.DEVNULL,
            cwd=tempfile.gettempdir(), timeout=VERSION_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError):
        return CliVersion(path)
    match = _VERSION.search(done.stdout or "")
    if match is None:
        return CliVersion(path)
    return CliVersion(
        path, tuple(int(part) for part in match.groups()), match.group(0)
    )



def plan_to_json(plan: PlanUsage) -> dict:
    """The ``--json`` shape of one plan."""
    return {
        "provider": plan.provider,
        "label": plan.label,
        "account": plan.account,
        "plan": plan.plan,
        "status": plan.status,
        "detail": plan.detail,
        "active": plan.active,
        "ageSeconds": plan.age_seconds,
        "windows": [
            {
                "id": w.id,
                "label": w.label,
                "usedPercent": w.used_percent,
                "resetsAt": _iso_z(w.resets_at),
                "scoped": w.scoped,
            }
            for w in plan.windows
        ],
    }


def _iso_z(when: datetime | None) -> str | None:
    if when is None:
        return None
    return when.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(value: object) -> datetime | None:
    """An aware datetime from an ISO-8601 string, or None when it is not one."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _is_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _round_half_up(value: float) -> int:
    return int(math.floor(value + 0.5))


# -- Claude ---------------------------------------------------------------


def claude_plans(snapshot: AccountsSnapshot) -> list[PlanUsage]:
    """One plan per subscription account in ``snapshot``, in slot order.

    API-key accounts bill per token and have no plan windows, so they are
    left out. The windows are the last good reading the store holds, with
    its age; an account in a state that replaces its usage (an expired
    token, a login that must be redone) carries that state and no windows.
    """
    rows: list[PlanUsage] = []
    for acc in snapshot.accounts:
        if acc.kind == "api_key":
            continue
        base = dict(
            provider=CLAUDE,
            label=f"Claude {acc.number}",
            plan=subscription.plan_label(acc.subscription_plan),
            account=acc.email or None,
            active=acc.is_active,
        )
        sentinel = acc.usage.sentinel
        if sentinel in (USAGE_TOKEN_EXPIRED, USAGE_RELOGIN_REQUIRED):
            # An expired token is refreshed on a later pass; a dead refresh
            # token needs the account signed in again.
            relogin = sentinel == USAGE_RELOGIN_REQUIRED
            rows.append(
                PlanUsage(
                    status=STATUS_TOKEN_EXPIRED, detail=sentinel,
                    signed_out=relogin,
                    fix=CLAUDE_SIGN_IN_FIX if relogin else None,
                    **base,
                )
            )
            continue
        windows = () if sentinel else _claude_windows(acc.usage.last_good)
        if not windows:
            rows.append(
                PlanUsage(
                    status=STATUS_UNAVAILABLE,
                    detail=sentinel or acc.usage.last_error or "no usage reading yet",
                    **base,
                )
            )
            continue
        rows.append(
            PlanUsage(windows=windows, age_seconds=acc.usage.age_s, **base)
        )
    return rows


def _claude_windows(usage: dict | None) -> tuple[PlanWindow, ...]:
    if not isinstance(usage, dict):
        return ()
    windows: list[PlanWindow] = []
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        window = usage.get(key)
        if isinstance(window, dict) and _is_number(window.get("pct")):
            windows.append(
                PlanWindow(
                    key, label, float(window["pct"]), _parse_iso(window.get("resets_at"))
                )
            )
    scoped = usage.get("scoped")
    if isinstance(scoped, list):
        for entry in scoped:
            if (
                isinstance(entry, dict)
                and isinstance(entry.get("name"), str)
                and _is_number(entry.get("pct"))
            ):
                windows.append(
                    PlanWindow(
                        f"scoped:{entry['name']}",
                        entry["name"],
                        float(entry["pct"]),
                        _parse_iso(entry.get("resets_at")),
                        scoped=True,
                    )
                )
    return tuple(windows)


# -- Codex ----------------------------------------------------------------


def _http_get(url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
    """GET ``url``; an HTTP error status is returned, not raised."""
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, b""


def read_codex(
    *,
    fetch: Fetch = _http_get,
    home: Path | None = None,
    which: Which = shutil.which,
    clock: Callable[[], float] = time.time,
) -> PlanUsage:
    """The ChatGPT plan the Codex CLI is signed in to. Never raises."""
    if which("codex") is None:
        return PlanUsage(
            CODEX, "Codex", status=STATUS_NOT_INSTALLED,
            detail="the codex CLI is not on PATH",
        )
    token, account_id, problem = _codex_login(home or paths.get_codex_home())
    if token is None:
        return PlanUsage(
            CODEX, "Codex", status=STATUS_UNAVAILABLE, detail=problem,
            signed_out=problem == _CODEX_SIGNED_OUT, fix="codex login",
        )
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "claude-swap/1.0"}
    if account_id:
        headers["chatgpt-account-id"] = account_id
    try:
        status, body = fetch(CODEX_USAGE_URL, headers, CODEX_TIMEOUT_S)
    except Exception as e:
        # The class only: a message can quote the request, token included.
        return PlanUsage(
            CODEX, "Codex", status=STATUS_UNAVAILABLE,
            detail=f"usage request failed ({type(e).__name__})",
        )
    if status in (401, 403):
        return PlanUsage(
            CODEX, "Codex", status=STATUS_TOKEN_EXPIRED, detail=CODEX_EXPIRED_DETAIL,
            fix="codex",
        )
    if status != 200:
        return PlanUsage(
            CODEX, "Codex", status=STATUS_UNAVAILABLE,
            detail=f"usage endpoint returned {status}",
        )
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        data = None
    if not isinstance(data, dict):
        return PlanUsage(
            CODEX, "Codex", status=STATUS_UNAVAILABLE,
            detail="usage endpoint answered with something that is not JSON",
        )
    windows = _codex_windows(data, clock())
    email = data.get("email") if isinstance(data.get("email"), str) else None
    plan = _plan_name(data.get("plan_type"))
    if not windows:
        return PlanUsage(
            CODEX, "Codex", plan=plan, account=email, status=STATUS_UNAVAILABLE,
            detail="no quota data for this plan",
        )
    return PlanUsage(CODEX, "Codex", plan=plan, account=email, windows=windows)


def _codex_login(home: Path) -> tuple[str | None, str | None, str]:
    """``(access token, account id, why there is no token)`` from auth.json."""
    try:
        auth = json.loads((home / "auth.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None, _CODEX_SIGNED_OUT
    tokens = auth.get("tokens") if isinstance(auth, dict) else None
    token = tokens.get("access_token") if isinstance(tokens, dict) else None
    if not isinstance(token, str) or not token:
        if isinstance(auth, dict) and auth.get("OPENAI_API_KEY"):
            return None, None, "signed in with an API key, which has no plan quota"
        return None, None, _CODEX_SIGNED_OUT
    account_id = tokens.get("account_id")
    return token, account_id if isinstance(account_id, str) else None, ""


def _plan_name(plan_type: object) -> str | None:
    if not isinstance(plan_type, str) or not plan_type:
        return None
    return " ".join(word.capitalize() for word in plan_type.split("_"))


def _codex_window_label(seconds: object) -> str:
    if not _is_number(seconds):
        return "limit"
    hours = _round_half_up(seconds / 3600)
    if hours == 168:
        return "7d"
    if hours > 5 and hours % 24 == 0:
        return f"{hours // 24}d"
    return f"{hours}h"


def _codex_window(
    window_id: str, name: str, window: object, now: float
) -> PlanWindow | None:
    if not isinstance(window, dict) or not _is_number(window.get("used_percent")):
        return None
    if _is_number(window.get("reset_at")):
        resets_at = datetime.fromtimestamp(window["reset_at"], tz=timezone.utc)
    elif _is_number(window.get("reset_after_seconds")):
        resets_at = datetime.fromtimestamp(now, tz=timezone.utc) + timedelta(
            seconds=window["reset_after_seconds"]
        )
    else:
        resets_at = None
    return PlanWindow(
        window_id,
        name or _codex_window_label(window.get("limit_window_seconds")),
        max(0, _round_half_up(window["used_percent"])),
        resets_at,
        scoped=bool(name),
    )


def _codex_windows(data: dict, now: float) -> tuple[PlanWindow, ...]:
    windows: list[PlanWindow] = []
    rate_limit = data.get("rate_limit")
    if isinstance(rate_limit, dict):
        for window_id in ("primary", "secondary"):
            window = _codex_window(
                window_id, "", rate_limit.get(f"{window_id}_window"), now
            )
            if window is not None:
                windows.append(window)
    extras = data.get("additional_rate_limits")
    if isinstance(extras, list):
        for index, extra in enumerate(extras):
            if not isinstance(extra, dict):
                continue
            name = extra.get("limit_name")
            name = name if isinstance(name, str) and name else f"limit_{index}"
            limit = extra.get("rate_limit")
            window = _codex_window(
                f"additional:{name}",
                name,
                limit.get("primary_window") if isinstance(limit, dict) else None,
                now,
            )
            if window is not None:
                windows.append(window)
    return tuple(windows)


# -- Gemini (Antigravity) -------------------------------------------------


def read_gemini(*, run: Run = spawn.run, which: Which = shutil.which) -> PlanUsage:
    """The Google plan the Antigravity CLI is signed in to. Never raises."""
    agy = which("agy")
    if agy is None:
        return PlanUsage(
            GEMINI, "Gemini", status=STATUS_NOT_INSTALLED,
            detail="the agy (Antigravity) CLI is not on PATH",
        )

    def unavailable(detail: str) -> PlanUsage:
        return PlanUsage(GEMINI, "Gemini", status=STATUS_UNAVAILABLE, detail=detail)

    # Away from the project: print mode would otherwise load its context.
    common = dict(
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        cwd=tempfile.gettempdir(),
    )
    try:
        version_run = run([agy, "--version"], timeout=AGY_VERSION_TIMEOUT_S, **common)
    except (OSError, subprocess.SubprocessError):
        return unavailable("could not run agy --version")
    match = _VERSION.search(version_run.stdout or "")
    if match is None:
        return unavailable("could not read the agy version")
    version = tuple(int(part) for part in match.groups())
    if version < AGY_MIN_VERSION:
        return PlanUsage(
            GEMINI, "Gemini", status=STATUS_UNAVAILABLE,
            detail=(
                f"agy {match.group(0)} cannot report usage; "
                f"{'.'.join(map(str, AGY_MIN_VERSION))} or newer can"
            ),
            fix=UPDATE[GEMINI],
        )
    try:
        usage_run = run(
            [agy, "--print", "/usage", "--output-format", "json",
             "--log-file", os.devnull],
            timeout=AGY_USAGE_TIMEOUT_S,
            **common,
        )
    except (OSError, subprocess.SubprocessError):
        return unavailable("agy did not answer /usage in time")
    if usage_run.returncode != 0:
        return unavailable(f"agy /usage exited with {usage_run.returncode}")
    try:
        payload = json.loads(usage_run.stdout or "")
    except ValueError:
        return unavailable("agy /usage did not print JSON")
    windows = _agy_cli_windows(payload)
    if not windows:
        return PlanUsage(
            GEMINI, "Gemini", status=STATUS_UNAVAILABLE,
            detail="agy reported no quota: sign in by running `agy`",
            signed_out=True, fix="agy",
        )
    return PlanUsage(GEMINI, "Gemini", windows=windows)


def _agy_cli_windows(payload: object) -> tuple[PlanWindow, ...]:
    if not isinstance(payload, dict) or payload.get("status") != "SUCCESS":
        return ()
    command = payload.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        return ()
    data = command.get("data")
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        return ()
    found: dict[str, PlanWindow] = {}
    for group in groups:
        buckets = group.get("buckets") if isinstance(group, dict) else None
        if not isinstance(buckets, list):
            continue
        for bucket in buckets:
            if not isinstance(bucket, dict):
                continue
            bucket_id = bucket.get("bucketId", bucket.get("id"))
            remaining = bucket.get("remainingFraction", bucket.get("remaining_fraction"))
            if bucket_id not in _AGY_BUCKETS or not _is_number(remaining):
                continue
            resets_at = _parse_iso(bucket.get("resetTime", bucket.get("reset_time")))
            if resets_at is not None and resets_at.timestamp() <= 0:
                resets_at = None  # what agy 1.5.20 gives a bucket nothing has used
            found[bucket_id] = PlanWindow(
                bucket_id,
                _AGY_BUCKETS[bucket_id],
                _round_half_up((1 - max(0.0, min(1.0, remaining))) * 100),
                resets_at,
            )
    return tuple(found[bucket_id] for bucket_id in _AGY_BUCKETS if bucket_id in found)


# -- every plan -----------------------------------------------------------


def read_all(
    take: Callable[[], AccountsSnapshot],
    *,
    codex: Callable[[], PlanUsage] | None = None,
    gemini: Callable[[], PlanUsage] | None = None,
) -> list[PlanUsage]:
    """Every plan: the Claude accounts in ``take()``'s snapshot, Codex, Gemini.

    ``take`` is the caller's usage pass (``SnapshotSource.take``), so Claude's
    usage is collected the way every other surface collects it. With no
    subscription account in it, one ``Claude`` row says so, so the plan is
    not silently missing. The three reads run at once, since each may wait on
    the network or a subprocess. ``codex`` and ``gemini`` default to
    :func:`read_codex` and :func:`read_gemini`. An error from ``take``
    reaches the caller; the other two never raise.
    """
    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="cswap-plans") as pool:
        snapshot = pool.submit(take)
        codex_row = pool.submit(codex or read_codex)
        gemini_row = pool.submit(gemini or read_gemini)
        claude_rows = claude_plans(snapshot.result()) or [
            PlanUsage(
                CLAUDE, "Claude", status=STATUS_UNAVAILABLE,
                detail=NO_CLAUDE_ACCOUNT_DETAIL, fix="cswap add",
            )
        ]
        return [*claude_rows, codex_row.result(), gemini_row.result()]
