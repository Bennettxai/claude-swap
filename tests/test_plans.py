"""Tests for the other plans' usage readers (plans.py)."""

from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

import pytest

from claude_swap import paths, plans
from claude_swap.json_output import USAGE_API_KEY, USAGE_TOKEN_EXPIRED
from claude_swap.models import AccountSnapshot, AccountsSnapshot
from claude_swap.usage_store import UsageEntry

NOW = 1_800_000_000.0

# The shape ``chatgpt.com/backend-api/wham/usage`` answers with, values made up.
CODEX_PAYLOAD = {
    "email": "dev@example.com",
    "plan_type": "plus",
    "rate_limit": {
        "primary_window": {
            "used_percent": 12.4,
            "limit_window_seconds": 18000,
            "reset_at": 1_800_003_600,
        },
        "secondary_window": {
            "used_percent": 61.5,
            "limit_window_seconds": 604800,
            "reset_after_seconds": 7200,
        },
    },
    "additional_rate_limits": [
        {
            "limit_name": "codex_bengalfox",
            "rate_limit": {
                "primary_window": {"used_percent": 99, "limit_window_seconds": 604800}
            },
        }
    ],
    "credits": {"balance": "0"},
}

# The shape of ``agy --print /usage --output-format json``, in camel case. 1.5.20
# itself writes the bucket keys in snake case (test_snake_case_bucket_keys_are_read_too).
AGY_PAYLOAD = {
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "buckets": [
                        {"bucketId": "3p-weekly", "remainingFraction": 0.75},
                        {"bucketId": "3p-5h", "remainingFraction": 0.5},
                    ]
                },
                {
                    "buckets": [
                        {"bucketId": "gemini-weekly", "remainingFraction": 1},
                        {
                            "bucketId": "gemini-5h",
                            "remainingFraction": 0.875,
                            "resetTime": "2026-11-24T20:00:00Z",
                        },
                        {"bucketId": "gemini-weekly", "remainingFraction": "0"},
                        {"bucketId": "unknown-bucket", "remainingFraction": 0.25},
                    ]
                },
            ]
        },
    },
}


def _codex_home(tmp_path: Path, auth: dict | None) -> Path:
    home = tmp_path / "codex-home"
    home.mkdir()
    if auth is not None:
        (home / "auth.json").write_text(json.dumps(auth))
    return home


def _signed_in(tmp_path: Path) -> Path:
    return _codex_home(
        tmp_path,
        {"tokens": {"access_token": "codex-secret-token", "account_id": "acct-1"}},
    )


def _which(*found: str):
    return lambda name: f"/usr/local/bin/{name}" if name in found else None


class TestReadCodex:
    def test_reads_the_two_account_wide_windows_and_the_plan(self, tmp_path):
        seen = {}

        def fetch(url, headers, timeout):
            seen.update(url=url, headers=headers, timeout=timeout)
            return 200, json.dumps(CODEX_PAYLOAD).encode()

        plan = plans.read_codex(
            fetch=fetch, home=_signed_in(tmp_path), which=_which("codex"),
            clock=lambda: NOW,
        )

        assert seen["url"] == "https://chatgpt.com/backend-api/wham/usage"
        assert seen["headers"]["Authorization"] == "Bearer codex-secret-token"
        assert seen["headers"]["chatgpt-account-id"] == "acct-1"
        assert seen["timeout"] <= 10
        assert (plan.provider, plan.label, plan.plan, plan.status) == (
            "codex", "Codex", "Plus", "ok",
        )
        assert plan.account == "dev@example.com"
        assert [(w.id, w.label, w.used_percent, w.scoped) for w in plan.windows] == [
            ("primary", "5h", 12, False),
            ("secondary", "7d", 62, False),
            ("additional:codex_bengalfox", "codex_bengalfox", 99, True),
        ]
        assert plan.windows[0].resets_at == datetime.fromtimestamp(
            1_800_003_600, tz=timezone.utc
        )
        assert plan.windows[1].resets_at == datetime.fromtimestamp(
            NOW + 7200, tz=timezone.utc
        )
        assert plan.windows[2].resets_at is None

    def test_no_account_id_sends_no_account_header(self, tmp_path):
        home = _codex_home(tmp_path, {"tokens": {"access_token": "t"}})
        seen = {}

        def fetch(url, headers, timeout):
            seen.update(headers)
            return 200, json.dumps(CODEX_PAYLOAD).encode()

        plans.read_codex(fetch=fetch, home=home, which=_which("codex"))
        assert "chatgpt-account-id" not in seen

    @pytest.mark.parametrize("code", [401, 403])
    def test_rejected_token_is_token_expired(self, tmp_path, code):
        plan = plans.read_codex(
            fetch=lambda *a: (code, b"{}"),
            home=_signed_in(tmp_path), which=_which("codex"),
        )
        assert plan.status == "token_expired"
        assert plan.windows == ()
        assert "codex" in plan.detail

    def test_other_http_status_is_unavailable(self, tmp_path):
        plan = plans.read_codex(
            fetch=lambda *a: (503, b"busy"),
            home=_signed_in(tmp_path), which=_which("codex"),
        )
        assert (plan.status, plan.detail) == ("unavailable", "usage endpoint returned 503")

    def test_a_failed_request_is_a_status_and_never_names_the_token(self, tmp_path):
        def fetch(url, headers, timeout):
            raise urllib.error.URLError(f"boom {headers['Authorization']}")

        plan = plans.read_codex(
            fetch=fetch, home=_signed_in(tmp_path), which=_which("codex")
        )
        assert plan.status == "unavailable"
        assert "codex-secret-token" not in (plan.detail or "")

    def test_a_body_that_is_not_json_is_unavailable(self, tmp_path):
        plan = plans.read_codex(
            fetch=lambda *a: (200, b"<html>"),
            home=_signed_in(tmp_path), which=_which("codex"),
        )
        assert plan.status == "unavailable"

    def test_a_plan_with_no_windows_is_unavailable(self, tmp_path):
        plan = plans.read_codex(
            fetch=lambda *a: (200, json.dumps({"plan_type": "free"}).encode()),
            home=_signed_in(tmp_path), which=_which("codex"),
        )
        assert (plan.status, plan.plan) == ("unavailable", "Free")
        assert plan.detail == "no quota data for this plan"

    def test_no_cli_is_not_installed_and_sends_nothing(self, tmp_path):
        def fetch(*a):
            raise AssertionError("must not fetch")

        plan = plans.read_codex(
            fetch=fetch, home=_signed_in(tmp_path), which=_which()
        )
        assert plan.status == "not_installed"

    @pytest.mark.parametrize(
        "auth",
        [None, {}, {"tokens": {}}, {"OPENAI_API_KEY": "sk-x"}, {"tokens": {"access_token": 5}}],
    )
    def test_no_plan_login_is_unavailable_and_sends_nothing(self, tmp_path, auth):
        def fetch(*a):
            raise AssertionError("must not fetch")

        plan = plans.read_codex(
            fetch=fetch, home=_codex_home(tmp_path, auth), which=_which("codex")
        )
        assert plan.status == "unavailable"
        assert plan.detail

    def test_default_fetch_goes_through_urllib_and_reports_http_errors(
        self, tmp_path, monkeypatch
    ):
        def urlopen(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, None)

        monkeypatch.setattr("urllib.request.urlopen", urlopen)
        plan = plans.read_codex(home=_signed_in(tmp_path), which=_which("codex"))
        assert plan.status == "token_expired"

    def test_default_home_follows_codex_home(self, temp_home, monkeypatch):
        assert paths.get_codex_home() == temp_home / ".codex"
        monkeypatch.setenv("CODEX_HOME", str(temp_home / "elsewhere"))
        assert paths.get_codex_home() == temp_home / "elsewhere"


def _runner(version: str = "1.5.20", payload: object = AGY_PAYLOAD, rc: int = 0):
    calls: list[list[str]] = []

    def run(cmd, **kwargs):
        calls.append(list(cmd))
        if "--version" in cmd:
            return subprocess.CompletedProcess(cmd, 0, version + "\n", "")
        body = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.CompletedProcess(cmd, rc, body, "")

    run.calls = calls
    return run


class TestReadGemini:
    def test_reads_the_four_buckets_in_a_fixed_order(self):
        run = _runner()
        plan = plans.read_gemini(run=run, which=_which("agy"))

        assert (plan.provider, plan.label, plan.status) == ("gemini", "Gemini", "ok")
        assert [(w.id, w.used_percent) for w in plan.windows] == [
            ("gemini-5h", 13),
            ("gemini-weekly", 0),
            ("3p-5h", 50),
            ("3p-weekly", 25),
        ]
        assert plan.windows[0].resets_at == datetime(
            2026, 11, 24, 20, 0, tzinfo=timezone.utc
        )
        assert plan.windows[1].resets_at is None
        assert not any(w.scoped for w in plan.windows)
        usage_call = run.calls[1]
        assert usage_call[0] == "/usr/local/bin/agy"
        assert usage_call[1:5] == ["--print", "/usage", "--output-format", "json"]
        assert usage_call[5] == "--log-file"

    def test_snake_case_bucket_keys_are_read_too(self):
        payload = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {"buckets": [{"id": "gemini-5h", "remaining_fraction": 0.4,
                                      "reset_time": "2026-11-24T20:00:00Z"}]}
                    ]
                },
            },
        }
        plan = plans.read_gemini(run=_runner(payload=payload), which=_which("agy"))
        assert [(w.id, w.used_percent) for w in plan.windows] == [("gemini-5h", 60)]

    def test_remaining_fraction_is_clamped(self):
        payload = {
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [{"buckets": [
                {"bucketId": "gemini-5h", "remainingFraction": 1.4},
                {"bucketId": "gemini-weekly", "remainingFraction": -0.2},
            ]}]}},
        }
        plan = plans.read_gemini(run=_runner(payload=payload), which=_which("agy"))
        assert [w.used_percent for w in plan.windows] == [0, 100]

    def test_no_cli_is_not_installed(self):
        def run(cmd, **kwargs):
            raise AssertionError("must not run")

        assert plans.read_gemini(run=run, which=_which()).status == "not_installed"

    def test_an_old_cli_is_unavailable_and_is_not_asked_for_usage(self):
        run = _runner(version="1.1.10")
        plan = plans.read_gemini(run=run, which=_which("agy"))
        assert plan.status == "unavailable"
        assert "1.1.11" in plan.detail
        assert len(run.calls) == 1

    def test_an_unreadable_version_is_unavailable(self):
        plan = plans.read_gemini(run=_runner(version="dev"), which=_which("agy"))
        assert plan.status == "unavailable"

    @pytest.mark.parametrize(
        "payload",
        ["not json", {"status": "ERROR"}, {"status": "SUCCESS", "command": {"name": "help"}},
         {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": []}}}],
    )
    def test_output_without_buckets_is_unavailable(self, payload):
        plan = plans.read_gemini(run=_runner(payload=payload), which=_which("agy"))
        assert plan.status == "unavailable"
        assert plan.windows == ()

    def test_a_failing_cli_is_unavailable(self):
        plan = plans.read_gemini(run=_runner(rc=1), which=_which("agy"))
        assert plan.status == "unavailable"

    def test_a_cli_that_hangs_or_cannot_start_is_unavailable(self):
        def hangs(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout", 1))

        def missing(cmd, **kwargs):
            raise FileNotFoundError(cmd[0])

        assert plans.read_gemini(run=hangs, which=_which("agy")).status == "unavailable"
        assert plans.read_gemini(run=missing, which=_which("agy")).status == "unavailable"

    def test_helper_runs_are_bounded_and_read_no_terminal(self):
        seen = []

        def run(cmd, **kwargs):
            seen.append(kwargs)
            return _runner()(cmd, **kwargs)

        plans.read_gemini(run=run, which=_which("agy"))
        assert all(0 < kw["timeout"] <= 30 for kw in seen)
        assert all(kw["stdin"] == subprocess.DEVNULL for kw in seen)

    def test_usage_gets_longer_than_antigravity_takes_to_answer(self):
        # agy 1.5.20 answered /usage in 5.6 to 8.2 s on a MacBook (2026-12-02).
        seen = {}

        def run(cmd, **kwargs):
            seen["version" if "--version" in cmd else "usage"] = kwargs["timeout"]
            return _runner()(cmd, **kwargs)

        plans.read_gemini(run=run, which=_which("agy"))
        assert seen["usage"] >= 15

    def test_a_reset_at_the_unix_epoch_is_no_reset(self):
        # agy 1.5.20 gives an untouched bucket reset_time 1970-01-01T00:00:00Z.
        payload = {
            "status": "SUCCESS",
            "command": {"name": "usage", "data": {"groups": [{"buckets": [
                {"id": "gemini-5h", "remaining_fraction": 1,
                 "reset_time": "2026-12-02T09:47:18Z"},
                {"id": "3p-5h", "remaining_fraction": 1,
                 "reset_time": "1970-01-01T00:00:00Z"},
            ]}]}},
        }
        plan = plans.read_gemini(run=_runner(payload=payload), which=_which("agy"))
        resets = {w.id: w.resets_at for w in plan.windows}
        assert resets["gemini-5h"] == datetime(2026, 12, 2, 9, 47, 18, tzinfo=timezone.utc)
        assert resets["3p-5h"] is None


def _account(number: str, usage: UsageEntry, **kwargs) -> AccountSnapshot:
    defaults = dict(
        number=number, email=f"u{number}@example.com", org_name="", org_uuid="",
        is_active=False, kind="oauth", switchable=True, usage=usage,
    )
    defaults.update(kwargs)
    return AccountSnapshot(**defaults)


class TestClaudePlans:
    def test_one_plan_per_subscription_account(self):
        reading = {
            "five_hour": {"pct": 42.0, "resets_at": "2026-12-02T20:00:00+00:00"},
            "seven_day": {"pct": 81.0},
            "scoped": [{"name": "Fable", "pct": 99.0}],
        }
        snap = AccountsSnapshot(
            active_number="1",
            accounts=(
                _account(
                    "1", UsageEntry(last_good=reading, fetched_at=NOW, age_s=30.0),
                    is_active=True, alias="work",
                    subscription_plan={"tier": "default_claude_max_20x"},
                ),
                _account("2", UsageEntry(sentinel=USAGE_TOKEN_EXPIRED)),
                _account("3", UsageEntry(sentinel=USAGE_API_KEY), kind="api_key"),
                _account("4", UsageEntry(last_error="http-429")),
            ),
            taken_at=NOW,
        )

        first, second, fourth = plans.claude_plans(snap)

        assert (first.provider, first.label, first.account, first.active) == (
            "claude", "Claude 1", "u1@example.com", True,
        )
        assert first.status == "ok"
        assert first.plan == "Max 20x"
        assert first.age_seconds == 30.0
        assert [(w.id, w.label, w.used_percent, w.scoped) for w in first.windows] == [
            ("five_hour", "5h", 42.0, False),
            ("seven_day", "7d", 81.0, False),
            ("scoped:Fable", "Fable", 99.0, True),
        ]
        assert first.windows[0].resets_at == datetime(
            2026, 12, 2, 20, 0, tzinfo=timezone.utc
        )
        assert (second.label, second.status) == ("Claude 2", "token_expired")
        assert (fourth.label, fourth.status, fourth.detail) == (
            "Claude 4", "unavailable", "http-429",
        )

    def test_a_window_without_a_figure_is_left_out(self):
        snap = AccountsSnapshot(
            active_number=None,
            accounts=(
                _account("1", UsageEntry(
                    last_good={"five_hour": {"pct": None}, "seven_day": {"pct": 5}},
                    fetched_at=NOW, age_s=0.0,
                )),
            ),
            taken_at=NOW,
        )
        (plan,) = plans.claude_plans(snap)
        assert [w.id for w in plan.windows] == ["seven_day"]


def _plan(provider="codex", status="ok", windows=()):
    return plans.PlanUsage(
        provider=provider, label=provider.title(), status=status, windows=tuple(windows)
    )


def _w(id, used, scoped=False):
    return plans.PlanWindow(id=id, label=id, used_percent=used, scoped=scoped)


class TestHasRoom:
    def test_every_account_wide_window_must_be_under_the_threshold(self):
        assert plans.has_room(_plan(windows=[_w("a", 10), _w("b", 94.9)]), 95) is True
        assert plans.has_room(_plan(windows=[_w("a", 10), _w("b", 95)]), 95) is False

    def test_model_scoped_windows_do_not_count(self):
        plan = _plan(windows=[_w("a", 10), _w("additional:x", 100, scoped=True)])
        assert plans.has_room(plan, 95) is True

    @pytest.mark.parametrize("status", ["token_expired", "unavailable", "not_installed"])
    def test_an_unreadable_plan_is_unknown(self, status):
        assert plans.has_room(_plan(status=status), 95) is None

    def test_a_plan_with_only_scoped_windows_is_unknown(self):
        assert plans.has_room(_plan(windows=[_w("x:y", 1, scoped=True)]), 95) is None

    def test_gemini_is_judged_on_its_own_models_buckets(self):
        spent_elsewhere = _plan(
            "gemini", windows=[_w("gemini-5h", 5), _w("gemini-weekly", 20),
                               _w("3p-5h", 100), _w("3p-weekly", 100)],
        )
        assert plans.has_room(spent_elsewhere, 95) is True
        spent = _plan("gemini", windows=[_w("gemini-5h", 100), _w("3p-5h", 0)])
        assert plans.has_room(spent, 95) is False


class TestToJson:
    def test_shape(self):
        plan = plans.PlanUsage(
            provider="codex", label="Codex", plan="Plus", account="dev@example.com",
            windows=(
                plans.PlanWindow(
                    "primary", "5h", 12,
                    datetime(2026, 12, 2, 20, 0, tzinfo=timezone.utc),
                ),
            ),
        )
        assert plans.plan_to_json(plan) == {
            "provider": "codex",
            "label": "Codex",
            "account": "dev@example.com",
            "plan": "Plus",
            "status": "ok",
            "detail": None,
            "active": False,
            "ageSeconds": None,
            "windows": [
                {
                    "id": "primary",
                    "label": "5h",
                    "usedPercent": 12,
                    "resetsAt": "2026-12-02T20:00:00Z",
                    "scoped": False,
                }
            ],
        }


class TestReadAll:
    def _snapshot(self) -> AccountsSnapshot:
        reading = {"five_hour": {"pct": 10.0}}
        return AccountsSnapshot(
            active_number="1",
            accounts=(
                _account(
                    "1", UsageEntry(last_good=reading, fetched_at=NOW, age_s=0.0),
                    is_active=True,
                ),
            ),
            taken_at=NOW,
        )

    def test_claude_accounts_then_codex_then_gemini(self):
        codex, gemini = _plan("codex"), _plan("gemini")
        rows = plans.read_all(
            self._snapshot, codex=lambda: codex, gemini=lambda: gemini
        )
        assert [(row.provider, row.label) for row in rows] == [
            ("claude", "Claude 1"), ("codex", "Codex"), ("gemini", "Gemini"),
        ]
        assert rows[1] is codex and rows[2] is gemini

    def test_the_three_reads_run_at_once(self):
        # Each read waits for the other two: run one after another, they never meet.
        barrier = threading.Barrier(3, timeout=5)

        def meeting(value):
            def read():
                barrier.wait()
                return value
            return read

        rows = plans.read_all(
            meeting(AccountsSnapshot(active_number=None, accounts=(), taken_at=NOW)),
            codex=meeting(_plan("codex")),
            gemini=meeting(_plan("gemini")),
        )
        assert [row.provider for row in rows] == ["claude", "codex", "gemini"]

    def test_with_no_claude_account_one_claude_row_says_so(self):
        empty = AccountsSnapshot(active_number=None, accounts=(), taken_at=NOW)
        rows = plans.read_all(
            lambda: empty, codex=lambda: _plan("codex"), gemini=lambda: _plan("gemini")
        )
        claude = rows[0]
        assert (claude.provider, claude.label, claude.status) == (
            "claude", "Claude", "unavailable",
        )
        assert "cswap add" in claude.detail
        assert claude.windows == ()

    def test_a_failed_claude_pass_reaches_the_caller(self):
        from claude_swap.exceptions import ConfigError

        def take():
            raise ConfigError("corrupt sequence.json")

        with pytest.raises(ConfigError):
            plans.read_all(
                take, codex=lambda: _plan("codex"), gemini=lambda: _plan("gemini")
            )

    def test_the_readers_are_looked_up_when_called(self, monkeypatch):
        monkeypatch.setattr(plans, "read_codex", lambda: _plan("codex", "unavailable"))
        monkeypatch.setattr(plans, "read_gemini", lambda: _plan("gemini", "not_installed"))
        empty = AccountsSnapshot(active_number=None, accounts=(), taken_at=NOW)
        rows = plans.read_all(lambda: empty)
        assert [(row.provider, row.status) for row in rows] == [
            ("claude", "unavailable"), ("codex", "unavailable"), ("gemini", "not_installed"),
        ]


class TestWhatFixesIt:
    """``fix`` and ``signed_out``: what a plan that cannot be read needs."""

    @pytest.mark.parametrize("auth", [None, {}, {"tokens": {}}])
    def test_codex_without_a_login_is_signed_out(self, tmp_path, auth):
        plan = plans.read_codex(
            fetch=lambda *a: (200, b"{}"),
            home=_codex_home(tmp_path, auth), which=_which("codex"),
        )
        assert (plan.signed_out, plan.fix) == (True, "codex login")

    def test_codex_on_an_api_key_is_signed_in_but_needs_a_plan_login(self, tmp_path):
        plan = plans.read_codex(
            fetch=lambda *a: (200, b"{}"),
            home=_codex_home(tmp_path, {"OPENAI_API_KEY": "sk-x"}), which=_which("codex"),
        )
        assert (plan.signed_out, plan.fix) == (False, "codex login")

    def test_an_expired_codex_token_is_refreshed_by_running_codex(self, tmp_path):
        plan = plans.read_codex(
            fetch=lambda *a: (401, b""), home=_signed_in(tmp_path), which=_which("codex"),
        )
        assert (plan.signed_out, plan.fix) == (False, "codex")

    def test_a_readable_plan_needs_nothing(self, tmp_path):
        plan = plans.read_codex(
            fetch=lambda *a: (200, json.dumps(CODEX_PAYLOAD).encode()),
            home=_signed_in(tmp_path), which=_which("codex"), clock=lambda: NOW,
        )
        assert (plan.signed_out, plan.fix) == (False, None)
        assert plans.read_gemini(run=_runner(), which=_which("agy")).fix is None

    def test_gemini_with_no_quota_is_signed_out(self):
        empty = {"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": []}}}
        plan = plans.read_gemini(run=_runner(payload=empty), which=_which("agy"))
        assert (plan.signed_out, plan.fix) == (True, "agy")

    def test_an_old_agy_is_fixed_by_updating_it(self):
        plan = plans.read_gemini(run=_runner(version="1.1.10"), which=_which("agy"))
        assert (plan.signed_out, plan.fix) == (False, "agy update")

    def test_a_claude_account_that_needs_a_login_is_signed_out(self):
        from claude_swap.json_output import USAGE_RELOGIN_REQUIRED

        snap = AccountsSnapshot(
            active_number=None,
            accounts=(
                _account("1", UsageEntry(sentinel=USAGE_RELOGIN_REQUIRED)),
                _account("2", UsageEntry(sentinel=USAGE_TOKEN_EXPIRED)),
            ),
            taken_at=NOW,
        )
        relogin, expired = plans.claude_plans(snap)
        assert (relogin.signed_out, relogin.fix) == (True, "cswap plans login claude")
        assert (expired.signed_out, expired.fix) == (False, None)

    def test_no_claude_account_is_fixed_by_cswap_add(self):
        empty = AccountsSnapshot(active_number=None, accounts=(), taken_at=NOW)
        (claude, _, _) = plans.read_all(
            lambda: empty, codex=lambda: _plan("codex"), gemini=lambda: _plan("gemini")
        )
        assert (claude.signed_out, claude.fix) == (False, "cswap add")


class TestDecidingWindows:
    def test_the_account_wide_windows(self):
        plan = _plan(windows=[_w("a", 10), _w("b", 50), _w("x", 99, scoped=True)])
        assert [w.id for w in plans.deciding_windows(plan)] == ["a", "b"]

    def test_gemini_its_own_buckets_when_it_reports_them(self):
        plan = _plan("gemini", windows=[_w("gemini-5h", 5), _w("3p-5h", 100)])
        assert [w.id for w in plans.deciding_windows(plan)] == ["gemini-5h"]
        other = _plan("gemini", windows=[_w("3p-5h", 100)])
        assert [w.id for w in plans.deciding_windows(other)] == ["3p-5h"]

    def test_an_unreadable_plan_has_none(self):
        assert plans.deciding_windows(_plan(status="unavailable")) == ()


class TestReadVersion:
    def _run(self, out: str, calls: list | None = None):
        def run(cmd, **kwargs):
            if calls is not None:
                calls.append((list(cmd), kwargs))
            return subprocess.CompletedProcess(cmd, 0, out, "")

        return run

    @pytest.mark.parametrize(
        "provider, out, version",
        [
            ("claude", "2.1.335 (Claude Code)\n", (2, 1, 335)),
            ("codex", "codex-cli 0.172.0\n", (0, 172, 0)),
            ("gemini", "1.5.21\n", (1, 5, 21)),
        ],
    )
    def test_each_cli_prints_its_version_its_own_way(self, provider, out, version):
        found = plans.read_version(
            provider, run=self._run(out), which=_which("claude", "codex", "agy")
        )
        assert found.path == f"/usr/local/bin/{plans.CLI[provider]}"
        assert found.version == version
        assert found.text == ".".join(map(str, version))

    def test_it_runs_the_binary_found_bounded_and_with_no_terminal(self):
        calls: list = []
        plans.read_version("codex", run=self._run("codex-cli 0.172.0", calls), which=_which("codex"))
        ((cmd, kwargs),) = calls
        assert cmd == ["/usr/local/bin/codex", "--version"]
        assert 0 < kwargs["timeout"] <= 10
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["capture_output"] is True

    def test_not_on_path_runs_nothing(self):
        def run(*a, **k):
            raise AssertionError("must not run")

        found = plans.read_version("gemini", run=run, which=_which())
        assert (found.path, found.version) == (None, None)

    def test_a_version_that_cannot_be_read_or_run_is_none(self):
        def broken(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, 1)

        assert plans.read_version("claude", run=self._run("dev build"), which=_which("claude")).version is None
        found = plans.read_version("claude", run=broken, which=_which("claude"))
        assert found.path is not None and found.version is None

    def test_the_versions_cswap_needs(self):
        assert plans.MIN_VERSIONS == {
            "claude": (2, 1, 334), "codex": (0, 172, 0), "gemini": plans.AGY_MIN_VERSION,
        }
        assert plans.AGY_MIN_VERSION == (1, 1, 11)

    def test_each_provider_signs_in_and_updates_with_its_own_cli(self):
        assert plans.SIGN_IN == {
            "claude": ("claude", "auth", "login"),
            "codex": ("codex", "login"),
            "gemini": ("agy",),
        }
        assert plans.UPDATE == {
            "claude": "claude update", "codex": "codex update", "gemini": "agy update",
        }
