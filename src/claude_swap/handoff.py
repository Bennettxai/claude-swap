"""Seeing a Claude Code session hit its usage limit, and briefing the next agent.

Two things ``cswap go`` needs from a session's transcript.

**The limit hit.** Claude Code (measured on 2.1.334) writes every turn to
``<config dir>/projects/<project>/<session id>.jsonl``. When a request is
refused for usage it appends an ``assistant`` line carrying
``"apiError":"usage_limit_reached"`` and
``"apiErrorParams":{"rate_limit_info":{"status":"rejected","resetsAt":<epoch
seconds>,"rateLimitType":"five_hour"}}`` (``seven_day`` and
``seven_day_overage_included`` were seen too), with the model
``"<synthetic>"`` and the sentence it shows the user as the text. A subagent
that is refused gets the same line, with ``"isSidechain":true``, in its own
file under ``<session id>/subagents/``, workflows one level further down.
:class:`TranscriptTailer` reads what is appended to those files and reports
the line; the same account serves the main chain and its subagents, so either
means the session cannot go on.

**The brief.** :func:`build_brief` turns the transcript into plain
instructions for another agent: what was first asked, the latest requests,
where the previous agent had got to, the files it edited, and where the full
transcript is. Codex and Antigravity cannot open a Claude Code session, so
this text is the whole handover.

Nothing here writes to a transcript, and nothing raises on a file that is
missing, half written or not what it should be.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

USAGE_LIMIT_ERROR = "usage_limit_reached"
_LIMIT_MARKER = USAGE_LIMIT_ERROR.encode()

_LIMIT_NAMES = {
    "five_hour": "5-hour limit",
    "seven_day": "weekly limit",
    # The window `oauth` reads as Fable's weekly limit.
    "seven_day_overage_included": "weekly Fable limit",
}

POLL_INTERVAL_S = 0.5

BRIEF_MAX_CHARS = 6000
_FIRST_REQUEST_CHARS = 1500
_RECENT_REQUESTS = 3
_RECENT_REQUEST_CHARS = 600
_LAST_REPLY_CHARS = 1500
_MAX_FILES = 25
_EDIT_TOOLS = {
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "Write": "file_path",
    "NotebookEdit": "notebook_path",
}
# What Claude Code writes as a user turn without the user typing it: command
# echoes, task notifications, reminders. Each opens with a tag.
_INJECTED = re.compile(r"\s*<[a-z][a-z0-9-]*>")
_SESSION_ID = re.compile(r"[A-Za-z0-9_-]+")

_logger = logging.getLogger("claude-swap")


@dataclass(frozen=True)
class LimitHit:
    """One usage-limit refusal found in a transcript.

    ``limit_type`` is Claude Code's ``rateLimitType`` and ``resets_at`` its
    ``resetsAt``; either is None when the line did not carry it.
    ``message`` is the sentence Claude Code showed the user.
    """

    limit_type: str | None
    resets_at: datetime | None
    sidechain: bool
    message: str
    source: Path | None


def limit_name(hit: LimitHit) -> str:
    """The limit in words: ``5-hour limit``, ``weekly limit``."""
    if not hit.limit_type:
        return "usage limit"
    return _LIMIT_NAMES.get(hit.limit_type, hit.limit_type.replace("_", " ") + " limit")


def parse_limit_line(line: str | bytes, source: Path | None = None) -> LimitHit | None:
    """The limit hit one transcript line records, or None for any other line."""
    raw = line if isinstance(line, bytes) else line.encode("utf-8", "replace")
    if _LIMIT_MARKER not in raw:
        return None
    try:
        entry = json.loads(raw)
    except ValueError:
        return None
    if (
        not isinstance(entry, dict)
        or entry.get("type") != "assistant"
        or entry.get("apiError") != USAGE_LIMIT_ERROR
    ):
        return None
    params = entry.get("apiErrorParams")
    info = params.get("rate_limit_info") if isinstance(params, dict) else None
    info = info if isinstance(info, dict) else {}
    limit_type = info.get("rateLimitType")
    return LimitHit(
        limit_type=limit_type if isinstance(limit_type, str) and limit_type else None,
        resets_at=_epoch(info.get("resetsAt")),
        sidechain=entry.get("isSidechain") is True,
        message=_text_of(_content(entry)),
        source=source,
    )


def _epoch(value: object) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def find_transcript(config_home: Path, session_id: str) -> Path | None:
    """The transcript of ``session_id`` under ``config_home``, once it exists.

    Searched by name across the project folders: Claude Code derives the
    folder from the working directory, and a session id names one file.
    """
    if not _SESSION_ID.fullmatch(session_id):
        return None
    try:
        return next((config_home / "projects").glob(f"*/{session_id}.jsonl"), None)
    except OSError:
        return None


class TranscriptTailer:
    """Reports limit hits appended to one session's transcript files.

    ``transcript`` is the main file's path, or a function that returns it
    once Claude Code has created it (the project folder is not known before).
    A file is read from where the last read stopped, a line at a time, and a
    line is only parsed once its newline is written.
    """

    def __init__(self, transcript: Path | Callable[[], Path | None]) -> None:
        self._locate = transcript if callable(transcript) else None
        self.path: Path | None = None if callable(transcript) else transcript
        self._offsets: dict[Path, int] = {}

    def _files(self) -> list[Path]:
        if self.path is None and self._locate is not None:
            self.path = self._locate()
        if self.path is None:
            return []
        files = [self.path]
        subagents = self.path.with_suffix("") / "subagents"
        try:
            files.extend(sorted(subagents.rglob("*.jsonl")))
        except OSError:
            pass
        return files

    def skip_to_end(self) -> None:
        """Forget everything written so far, so only later lines are read."""
        for path in self._files():
            try:
                self._offsets[path] = path.stat().st_size
            except OSError:
                continue

    def poll(self) -> LimitHit | None:
        """Read what is new and return the first limit hit in it, if any."""
        found: LimitHit | None = None
        for path in self._files():
            hit = self._read_new(path)
            if found is None:
                found = hit
        return found

    def _read_new(self, path: Path) -> LimitHit | None:
        offset = self._offsets.get(path, 0)
        try:
            if path.stat().st_size < offset:
                offset = 0  # replaced by a shorter file
            with path.open("rb") as fh:
                fh.seek(offset)
                chunk = fh.read()
        except OSError:
            return None
        end = chunk.rfind(b"\n")
        if end < 0:
            self._offsets[path] = offset
            return None
        self._offsets[path] = offset + end + 1
        found: LimitHit | None = None
        for line in chunk[:end].split(b"\n"):
            hit = parse_limit_line(line, path)
            if hit is not None and found is None:
                found = hit
        return found

    def watch(
        self,
        stop: threading.Event,
        on_hit: Callable[[LimitHit], None],
        *,
        interval: float = POLL_INTERVAL_S,
    ) -> None:
        """Poll until ``stop`` is set, handing each hit to ``on_hit``.

        The loop a thread runs beside the agent it watches.
        """
        while not stop.is_set():
            try:
                hit = self.poll()
            except Exception:  # a watcher that dies would hide every later hit
                _logger.debug("transcript poll failed", exc_info=True)
                hit = None
            if hit is not None:
                on_hit(hit)
            stop.wait(interval)


# -- the brief ------------------------------------------------------------


def _content(entry: dict) -> object:
    message = entry.get("message")
    return message.get("content") if isinstance(message, dict) else None


def _text_of(content: object) -> str:
    """The text of a message's content, tool calls and results left out."""
    if isinstance(content, str):
        return content.strip()
    if not isinstance(content, list):
        return ""
    parts = [
        block["text"]
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
    ]
    return "\n".join(parts).strip()


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@dataclass
class _Session:
    first_request: str = ""
    cwd: str = ""
    last_reply: str = ""

    def __post_init__(self) -> None:
        self.recent: deque[str] = deque(maxlen=_RECENT_REQUESTS)
        self.requests = 0
        self.files: dict[str, None] = {}


def _read_session(transcript: Path | None) -> _Session:
    session = _Session()
    if transcript is None:
        return session
    try:
        with transcript.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                # Most of a transcript is request records; skip them unparsed.
                if '"user"' not in line and '"assistant"' not in line:
                    continue
                try:
                    entry = json.loads(line)
                except ValueError:
                    continue
                if isinstance(entry, dict):
                    _take(session, entry)
    except OSError:
        pass
    return session


def _take(session: _Session, entry: dict) -> None:
    kind = entry.get("type")
    if kind not in ("user", "assistant") or entry.get("isSidechain") is True:
        return
    if isinstance(entry.get("cwd"), str) and entry["cwd"]:
        session.cwd = entry["cwd"]
    content = _content(entry)
    if kind == "user":
        text = _text_of(content)
        if not text or entry.get("isMeta") is True or _INJECTED.match(text):
            return
        session.requests += 1
        if session.requests == 1:
            session.first_request = text
        else:
            session.recent.append(text)
        return
    if entry.get("isApiErrorMessage") is True or entry.get("apiError"):
        return  # Claude Code's own error line, not something the agent said
    text = _text_of(content)
    if text:
        session.last_reply = text
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            key = _EDIT_TOOLS.get(block.get("name"))
            tool_input = block.get("input")
            path = tool_input.get(key) if key and isinstance(tool_input, dict) else None
            if isinstance(path, str) and path:
                session.files.pop(path, None)  # keep the latest edit's place
                session.files[path] = None


def build_brief(
    transcript: Path | None,
    *,
    cwd: str | None = None,
    hit: LimitHit | None = None,
) -> str:
    """Instructions for the agent that takes a Claude Code session over.

    Built from the main chain of ``transcript``: the first request, the last
    few requests, the last thing the agent said, the files it edited (oldest
    first), the working directory and the transcript's path. At most
    ``BRIEF_MAX_CHARS`` characters, so it fits on a command line. A
    transcript that cannot be read gives a brief that says only what is
    known.
    """
    session = _read_session(transcript)
    where = cwd or session.cwd or os.getcwd()
    why = f" (its {limit_name(hit)})" if hit is not None else ""
    head = [
        "You are picking up a task another coding agent was doing when its plan "
        f"ran out of usage{why}. Carry on from where it stopped; do not start over.",
        "",
        f"Working directory: {where}",
    ]
    if transcript is not None:
        head.append(
            f"Full transcript of the earlier session (JSON lines): {transcript}"
        )
    body: list[str] = []
    if session.first_request:
        body += ["", "The first request:", _clip(session.first_request, _FIRST_REQUEST_CHARS)]
    if session.recent:
        body += ["", "The most recent requests from the user, oldest first:"]
        body += [
            f"{number}. {_clip(text, _RECENT_REQUEST_CHARS)}"
            for number, text in enumerate(session.recent, start=1)
        ]
    if session.last_reply:
        body += [
            "",
            "The last thing the earlier agent said:",
            _clip(session.last_reply, _LAST_REPLY_CHARS),
        ]
    if session.files:
        files = list(session.files)
        shown = files[-_MAX_FILES:]
        body += ["", "Files it edited, oldest first:"]
        if len(shown) < len(files):
            body.append(f"(the last {len(shown)} of {len(files)})")
        body += [f"- {path}" for path in shown]

    checked = "the files named above" if session.files else "the working tree"
    closing = (
        f"\n\nBefore changing anything, look at `git status` and at {checked}: "
        "the earlier agent may have stopped halfway through an edit. Then carry "
        "on with the task."
    )
    opening = "\n".join(head)
    middle = "\n".join(body)
    room = BRIEF_MAX_CHARS - len(opening) - len(closing) - 1
    if len(middle) > room:
        middle = _clip(middle, max(0, room))
    return opening + ("\n" + middle if middle else "") + closing
