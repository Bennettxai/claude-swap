# Carrying a task across plans: the exact rules

Reference for `cswap go`, `cswap plans` and `cswap rings`. Everyday use is in the [README](../README.md#carry-on-across-plans).

## Which plan runs

`fallback.order` lists the plans `cswap go` may use, in order (default `claude,codex,gemini`). A plan is in rotation when it is in that list and not turned off in `fallback.disabled` ([below](#order-off-and-on)); a plan out of rotation is never used. Each time it has to start an agent, `cswap go` takes the first plan in rotation with room.

- **Claude** has room when an account is under its own switch lines: the lines `cswap auto` leaves at (`autoswitch.threshold`, `autoswitch.weeklyThreshold`, a per-account threshold). If the live login is over its lines and another account is not, `cswap go` switches to that account first, with the same ranking and the same switch as `cswap auto` ([auto-switch.md](auto-switch.md)). An account Claude Code refused during this run counts as spent until its limit resets, whatever its stored usage says. A login cswap does not manage (nothing added with `cswap add` yet) has room until Claude Code refuses it, so plain `claude` still goes first.
- **Codex** and **Gemini** have room while every account-wide window is under `fallback.threshold` (default 95). Per-model windows do not count. Gemini is judged on its own `gemini-*` buckets when Antigravity reports them, because the session it starts runs a Gemini model.
- A plan whose CLI (`claude`, `codex`, `agy`) is not on PATH is skipped.
- A plan that is installed but whose usage cannot be read (an expired Codex token, `agy` not answering, no reading yet for a Claude account cswap manages) is not skipped: it is tried after every plan known to have room, the first such plan in the order.
- With nothing to run, `cswap go` says why each plan was passed over and exits with 3.

Before the first agent starts, `cswap go` prints the decision in one line, in the words of the [board](#cswap-plans-the-board): the plan it starts and why the plans ahead of it were passed over, or the started plan's own state when none was. For example `Starting Claude 2 (b@example.com): Claude 1 is out until 14:10.`, `Starting Codex: Claude 1 is out until 14:10; Claude 2 is out until Dec 9 09:52.` or `Starting Claude 1 (a@example.com): ready.` A plan started with unreadable usage reads `Starting Gemini anyway: …`.

## What it runs

| Plan | First start | After a limit hit |
|---|---|---|
| Claude | `claude --session-id <new uuid> [args after --] [prompt]` | `claude --resume <same session id> [args after --] continue` |
| Codex | `codex [prompt]` | `codex "<brief>"` |
| Gemini | `agy`, or `agy -i <prompt>` | `agy -i "<brief>"` |

The agent runs in the foreground with the terminal attached. Its stdout is its own: everything `cswap go` prints goes to stderr. Arguments after `--` go to `claude` only, and `--resume`, `--continue`, `--session-id` and `--fork-session` (and `-r`, `-c`) are refused there, since `cswap go` chooses the session.

## A usage limit

Only a Claude session is watched. Claude Code writes the session to `<config dir>/projects/<project>/<session id>.jsonl`, and its subagents to files under `<session id>/subagents/`. When a request is refused for usage it appends an `assistant` line with `"apiError":"usage_limit_reached"` and the limit's type and reset time. Such a line in the main file or a subagent's is a limit hit.

On a hit, without asking:

1. The agent is sent SIGTERM (TerminateProcess on Windows) and given 10 seconds to exit, then killed.
2. The account is marked as refused until the limit resets.
3. The next plan is chosen by the rules above. Another Claude account takes the same conversation: the default login is switched to it, and the same session is resumed with the message `continue`. Codex or Gemini start fresh with the brief below as their first prompt.
4. One line says what happened, for example `Claude 1 (a@example.com) hit its weekly limit, resets Dec 3 01:00. Continuing on Claude 2 (b@example.com).` or `... No Claude account has room. Continuing in Codex with a handoff brief.`

Codex and Gemini are not watched. Each runs at most once in a `cswap go`, and when it exits, `cswap go` exits with its code.

## The brief

Codex and Antigravity cannot open a Claude Code session, so the brief is the whole handover. It is plain text of at most 6,000 characters, built from the session's main transcript (subagents left out):

- that the agent is picking up a task another agent was doing when its plan ran out (and which limit), and should carry on rather than start over;
- the working directory, and the path of the full transcript;
- the first request (up to 1,500 characters);
- the three most recent requests after it (up to 600 characters each);
- the last thing the earlier agent said (up to 1,500 characters);
- the files it edited with `Edit`, `MultiEdit`, `Write` or `NotebookEdit`, oldest first (the last 25);
- to look at `git status` and those files before changing anything, since the earlier agent may have stopped halfway through an edit.

Lines Claude Code injects (command echoes, reminders, task notifications) and its own error lines are left out.

## Exit codes

| Code | Meaning |
|---|---|
| the agent's | the agent ended by itself |
| 128 + N | the agent was ended by signal N |
| 3 | no plan has room |
| 1 | cswap error (for example a corrupt account store) |
| 130 | an interrupt reached cswap; the agent is stopped first |
| 2 | bad arguments |

## `cswap plans`: the board

One row per plan, in this order:

1. the plans in rotation, in `fallback.order`: each Claude account cswap manages (the live login first, then slot order; API-key accounts have no plan and no row), then Codex, then Gemini;
2. then, dimmed, the plans that are off and the Claude accounts held out with `cswap disable` (unless it is the live login, which `cswap go` still uses).

A live Claude login cswap does not manage is one `Claude` row that says to run `cswap add`; with no account added it is the only Claude row.

Each row has the compact ring of its fullest account-wide window (`·` when nothing was read), the plan's name and tier (`Claude 2 (b@example.com) · Max 20x`, `Codex · Prolite`, `Gemini`) and its state:

| State | `--json` `state` | When |
|---|---|---|
| `ready` | `ready` | It has room, and the window that decides it is under 70% (the ring's warning tone). |
| `near its limit (86% of 5h)` | `near` | It has room, and that window is at 70% or more. |
| `out until Dec 9 09:52` | `out` | No room, until that window resets: for Claude the window holding the account back under its switch lines (the reset the auto-switch engine schedules on), for Codex and Gemini the last window at or over `fallback.threshold` to reset. Without a reset time: `out (99% of 7d)`. |
| `signed out: run codex login` | `signed_out` | No login to read it with, and the command that signs in. |
| `usage unreadable: …` | `unreadable` | Installed, but its usage could not be read (an expired token, `agy` not answering, no reading yet), and why. |
| `not installed` | `not_installed` | Its CLI (`claude`, `codex`, `agy`) is not on PATH. |
| `not managed by cswap yet (run cswap add)` | `unmanaged` | The live Claude login is not one of cswap's accounts. |
| `held out of rotation: see cswap list` | `held` | A Claude account the engine cannot run on: quarantined, or without a stored login. |
| `off: run cswap plans on codex` | `off` | The plan is off, or the account is held out with `cswap disable` (`off: run cswap enable 3`). |

Room is judged as `cswap go` judges it ([above](#which-plan-runs)). Codex and Gemini are judged on the windows that decide their room: the account-wide ones, Gemini's own `gemini-*` buckets when it reports them.

`▸` marks the row `cswap go` would start now, and the last line says why, as `cswap go` would (`cswap go would start Claude 2 (b@example.com): Claude 1 is out until 14:10.`). It is the same decision `cswap go` makes, from the same code, with one difference: where `cswap go` would switch to another Claude account first, the board names that account and switches nothing (the auto-switch engine's dry run, which freshens no target's token and writes no setting or engine state). Claude's usage comes from the same pass as `cswap list`. With nothing to run, nothing is marked and the line says why.

`--json` prints the same rows; the shape is in [json-output.md](json-output.md#cswap-plans---json).

## Order, off and on

- `cswap plans order codex claude gemini` sets `fallback.order`. Every plan is named once, except a plan that is off: one left unnamed keeps a place at the end of the order, and a plan already left out of the order stays out. Naming a plan twice, a plan cswap cannot run, or leaving out a plan that is on is refused.
- `cswap plans off codex` adds it to `fallback.disabled` and leaves `fallback.order` alone, so it keeps its place. `cswap plans on codex` takes it out of `fallback.disabled` (the key goes once nothing is off); a plan that was left out of the order is added at its end. The plan already in that state is left alone. The last plan in rotation cannot be turned off.
- `cswap plans threshold 90` sets `fallback.threshold`, between 50 and 100.

Each is the same setting `cswap config set fallback.order|disabled|threshold` edits, with the same checks. One Claude account is managed with the account commands: `cswap disable N`, `cswap enable N`, `cswap threshold N PCT`, `cswap priority N TIER` ([auto-switch.md](auto-switch.md)).

## `cswap plans doctor`

One line per plan, off plans included and marked `off`:

- the CLI found on PATH and the version it prints, against the oldest release cswap has been checked against: Claude Code 2.1.334, Codex CLI 0.172.0, Antigravity 1.1.11 (the first whose print mode answers `/usage`; 1.5.20 measured). An older or unreadable version is fixed by the CLI's own update (`claude update`, `codex update`, `agy update`);
- signed in, and usage readable, from the same reads as the board. For Claude: every account cswap manages, and a live login it does not manage is reported first;
- when something is wrong, `→ run:` and the one command that fixes it. A plan in rotation whose CLI is missing is fixed by installing it or by `cswap plans off <plan>`.

It checks setup, not room: a plan out of usage is still ready. It exits 0 when every plan in rotation is ready, 1 otherwise.

## `cswap plans login`

`cswap plans login claude|codex|gemini` runs the provider's own sign-in in the foreground on this terminal: `codex login`, `agy` (Antigravity signs in as it starts and has no login subcommand), or `claude`, signed in with `/login` inside it (as the README adds an account), after which it says to run `cswap add`. cswap never sees the token. While the live Claude login is one cswap does not manage, `cswap plans login claude` starts nothing and says to run `cswap add` first, so signing in with another account does not lose it. It exits with the sign-in's own code.

## `cswap rings`

One ring per plan, side by side and wrapped to the terminal: each Claude subscription account (the live login first), then Codex, then Gemini. The rules are those of the usage rail in the Paradev desktop app:

- Up to two concentric tracks, for the account-wide windows only. The first window the plan reports is the outer track: the session (5-hour) window, then the weekly one inside it. A plan that reports more than two keeps the two fullest.
- A track fills clockwise from twelve o'clock. Its tone is normal below 70% used, warning from 70% and danger from 90%.
- The provider's mark sits in the middle: `C1`, `C2`… for Claude accounts, `Cx` for Codex, `Ge` for Gemini.
- Beneath each ring: the plan name, the account, and each track's percent used and reset time. A Claude reading older than two minutes says how old it is. A plan that cannot be read says why.

Where the numbers come from:

- Claude: the same usage pass as `cswap list`, so the usage cache decides whether anything is fetched. Only accounts added to cswap are shown; with none, a single `Claude` ring says to run `cswap add`.
- Codex: `https://chatgpt.com/backend-api/wham/usage`, with the login the Codex CLI keeps in `$CODEX_HOME/auth.json` (default `~/.codex`). An expired token is reported, never refreshed: run `codex` to refresh it.
- Gemini: `agy --print /usage --output-format json`, which Antigravity 1.1.11 and later answer without a model call.

There is no watch mode: the usage cache paces only Claude's endpoint, and each repaint would read Codex and Gemini again. `--json` prints the same data; its shape is in [json-output.md](json-output.md#cswap-rings---json).
