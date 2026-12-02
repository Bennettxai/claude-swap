# Carrying a task across plans: the exact rules

Reference for `cswap go` and `cswap rings`. Everyday use is in the [README](../README.md#carry-on-across-plans).

## Which plan runs

`fallback.order` lists the plans `cswap go` may use, in order (default `claude,codex,gemini`). A plan left out is never used. Each time it has to start an agent, `cswap go` takes the first plan in that order with room.

- **Claude** has room when an account is under its own switch lines: the lines `cswap auto` leaves at (`autoswitch.threshold`, `autoswitch.weeklyThreshold`, a per-account threshold). If the live login is over its lines and another account is not, `cswap go` switches to that account first, with the same ranking and the same switch as `cswap auto` ([auto-switch.md](auto-switch.md)). An account Claude Code refused during this run counts as spent until its limit resets, whatever its stored usage says. A login cswap does not manage (nothing added with `cswap add` yet) has room until Claude Code refuses it, so plain `claude` still goes first.
- **Codex** and **Gemini** have room while every account-wide window is under `fallback.threshold` (default 95). Per-model windows do not count. Gemini is judged on its own `gemini-*` buckets when Antigravity reports them, because the session it starts runs a Gemini model.
- A plan whose CLI (`claude`, `codex`, `agy`) is not on PATH is skipped.
- A plan that is installed but whose usage cannot be read (an expired Codex token, `agy` not answering, no reading yet for a Claude account cswap manages) is not skipped: it is tried after every plan known to have room, the first such plan in the order.
- With nothing to run, `cswap go` says why each plan was passed over and exits with 3.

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
