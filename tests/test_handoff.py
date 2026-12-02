"""Tests for limit detection and the handoff brief (handoff.py)."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from claude_swap import handoff

SESSION = "0b0e4c7e-6f0f-4b43-9d55-0d6b7f3f2a11"
RESET = 1_800_000_000


def limit_line(
    limit_type: str = "seven_day", *, sidechain: bool = False, resets_at: object = RESET
) -> str:
    """A usage-limit line in the shape Claude Code 2.1.334 writes, values made up."""
    return json.dumps(
        {
            "parentUuid": "p-1",
            "isSidechain": sidechain,
            "type": "assistant",
            "uuid": "u-1",
            "timestamp": "2026-12-02T18:00:00.000Z",
            "sessionId": SESSION,
            "cwd": "/work/project",
            "message": {
                "model": "<synthetic>",
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "You've hit your weekly limit · resets Dec 5 at 9pm"}
                ],
            },
            "error": "rate_limit",
            "isApiErrorMessage": True,
            "apiError": "usage_limit_reached",
            "apiErrorStatus": 429,
            "apiErrorParams": {
                "rate_limit_info": {
                    "status": "rejected",
                    "resetsAt": resets_at,
                    "rateLimitType": limit_type,
                }
            },
        },
        separators=(",", ":"),
    )


def user_line(text, *, meta: bool = False, sidechain: bool = False, cwd="/work/project") -> str:
    entry = {
        "type": "user",
        "isSidechain": sidechain,
        "cwd": cwd,
        "message": {"role": "user", "content": text},
    }
    if meta:
        entry["isMeta"] = True
    return json.dumps(entry, separators=(",", ":"))


def assistant_line(*blocks: dict, sidechain: bool = False) -> str:
    return json.dumps(
        {
            "type": "assistant",
            "isSidechain": sidechain,
            "cwd": "/work/project",
            "message": {"role": "assistant", "model": "claude-x", "content": list(blocks)},
        },
        separators=(",", ":"),
    )


def text(value: str) -> dict:
    return {"type": "text", "text": value}


def tool_use(name: str, **tool_input) -> dict:
    return {"type": "tool_use", "id": "t", "name": name, "input": tool_input}


def _write(path: Path, *lines: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        for line in lines:
            fh.write(line + "\n")
    return path


@pytest.fixture
def transcript(tmp_path: Path) -> Path:
    return tmp_path / "projects" / "-work-project" / f"{SESSION}.jsonl"


class TestParseLimitLine:
    def test_a_main_chain_hit_carries_its_type_and_reset(self, tmp_path):
        hit = handoff.parse_limit_line(limit_line("five_hour"), tmp_path / "t.jsonl")
        assert hit is not None
        assert hit.limit_type == "five_hour"
        assert hit.resets_at == datetime.fromtimestamp(RESET, tz=timezone.utc)
        assert hit.sidechain is False
        assert hit.message.startswith("You've hit your weekly limit")
        assert hit.source == tmp_path / "t.jsonl"

    def test_a_sidechain_hit_is_marked(self):
        assert handoff.parse_limit_line(limit_line(sidechain=True)).sidechain is True

    def test_bytes_are_read_too(self):
        assert handoff.parse_limit_line(limit_line().encode()) is not None

    @pytest.mark.parametrize("resets_at", [None, "soon", -5, True])
    def test_an_unusable_reset_time_is_unknown(self, resets_at):
        hit = handoff.parse_limit_line(limit_line(resets_at=resets_at))
        assert hit is not None and hit.resets_at is None

    def test_other_lines_are_not_hits(self):
        assert handoff.parse_limit_line(assistant_line(text("done"))) is None
        assert handoff.parse_limit_line(user_line("why usage_limit_reached?")) is None
        assert handoff.parse_limit_line("") is None
        assert handoff.parse_limit_line("{not json usage_limit_reached") is None
        assert handoff.parse_limit_line('["usage_limit_reached"]') is None

    def test_another_api_error_is_not_a_hit(self):
        other = json.loads(limit_line())
        other["apiError"] = "overloaded"
        assert handoff.parse_limit_line(json.dumps(other)) is None

    def test_a_quoted_hit_inside_a_user_message_is_not_a_hit(self):
        quoted = user_line("look: " + limit_line())
        assert handoff.parse_limit_line(quoted) is None

    def test_a_hit_without_details_is_still_a_hit(self):
        bare = json.dumps({"type": "assistant", "apiError": "usage_limit_reached"})
        hit = handoff.parse_limit_line(bare)
        assert hit is not None
        assert (hit.limit_type, hit.resets_at, hit.message) == (None, None, "")


class TestLimitName:
    @pytest.mark.parametrize(
        "limit_type, name",
        [("five_hour", "5-hour limit"), ("seven_day", "weekly limit"),
         ("seven_day_overage_included", "weekly Fable limit"),
         ("something_new", "something new limit"), (None, "usage limit")],
    )
    def test_names(self, limit_type, name):
        hit = handoff.LimitHit(limit_type, None, False, "", None)
        assert handoff.limit_name(hit) == name


class TestFindTranscript:
    def test_found_under_any_project_folder(self, tmp_path, transcript):
        assert handoff.find_transcript(tmp_path, SESSION) is None
        _write(transcript, user_line("hi"))
        assert handoff.find_transcript(tmp_path, SESSION) == transcript

    def test_a_session_id_that_is_not_a_plain_name_finds_nothing(self, tmp_path, transcript):
        _write(transcript, user_line("hi"))
        assert handoff.find_transcript(tmp_path, "*") is None
        assert handoff.find_transcript(tmp_path, "../x") is None


class TestTranscriptTailer:
    def test_nothing_until_the_file_exists_then_only_a_limit_line_is_a_hit(self, transcript):
        tailer = handoff.TranscriptTailer(transcript)
        assert tailer.poll() is None
        _write(transcript, user_line("fix the bug"), assistant_line(text("on it")))
        assert tailer.poll() is None
        _write(transcript, limit_line("five_hour"))
        hit = tailer.poll()
        assert hit is not None and hit.limit_type == "five_hour"
        assert hit.source == transcript

    def test_a_hit_is_reported_once(self, transcript):
        tailer = handoff.TranscriptTailer(transcript)
        _write(transcript, limit_line())
        assert tailer.poll() is not None
        assert tailer.poll() is None
        _write(transcript, assistant_line(text("more")))
        assert tailer.poll() is None

    def test_a_line_still_being_written_waits_for_its_newline(self, transcript):
        tailer = handoff.TranscriptTailer(transcript)
        line = limit_line()
        transcript.parent.mkdir(parents=True)
        with transcript.open("a") as fh:
            fh.write(line[:40])
            fh.flush()
            assert tailer.poll() is None
            fh.write(line[40:])
            fh.flush()
            assert tailer.poll() is None
            fh.write("\n")
        assert tailer.poll() is not None

    def test_a_subagent_hit_is_reported(self, transcript):
        tailer = handoff.TranscriptTailer(transcript)
        _write(transcript, user_line("go"))
        assert tailer.poll() is None
        sub = transcript.with_suffix("") / "subagents" / "agent-a1.jsonl"
        _write(sub, limit_line("seven_day", sidechain=True))
        hit = tailer.poll()
        assert hit is not None and hit.sidechain is True and hit.source == sub

    def test_a_workflow_subagent_hit_is_reported(self, transcript):
        tailer = handoff.TranscriptTailer(transcript)
        nested = (
            transcript.with_suffix("") / "subagents" / "workflows" / "wf_1" / "agent-b2.jsonl"
        )
        _write(nested, limit_line(sidechain=True))
        assert tailer.poll() is not None

    def test_skip_to_end_drops_what_was_written_before_it(self, transcript):
        tailer = handoff.TranscriptTailer(transcript)
        sub = transcript.with_suffix("") / "subagents" / "agent-a1.jsonl"
        _write(transcript, limit_line())
        _write(sub, limit_line(sidechain=True))
        tailer.skip_to_end()
        assert tailer.poll() is None
        _write(transcript, limit_line("five_hour"))
        assert tailer.poll().limit_type == "five_hour"

    def test_a_locator_is_asked_until_it_answers(self, tmp_path, transcript):
        tailer = handoff.TranscriptTailer(
            lambda: handoff.find_transcript(tmp_path, SESSION)
        )
        assert tailer.poll() is None
        assert tailer.path is None
        _write(transcript, limit_line())
        assert tailer.poll() is not None
        assert tailer.path == transcript

    def test_a_file_that_shrank_is_read_from_its_start(self, transcript):
        tailer = handoff.TranscriptTailer(transcript)
        _write(transcript, user_line("a" * 500))
        assert tailer.poll() is None
        transcript.write_text(limit_line() + "\n")
        assert tailer.poll() is not None

    def test_watch_reports_a_hit_from_a_thread_and_stops(self, transcript):
        tailer = handoff.TranscriptTailer(transcript)
        hits: list[handoff.LimitHit] = []
        seen = threading.Event()
        stop = threading.Event()

        def on_hit(hit):
            hits.append(hit)
            seen.set()

        thread = threading.Thread(
            target=tailer.watch, args=(stop, on_hit), kwargs={"interval": 0.01}
        )
        thread.start()
        try:
            _write(transcript, limit_line())
            assert seen.wait(5)
        finally:
            stop.set()
            thread.join(5)
        assert not thread.is_alive()
        assert len(hits) == 1

    def test_an_unreadable_file_is_not_an_error(self, transcript, monkeypatch):
        tailer = handoff.TranscriptTailer(transcript)
        _write(transcript, limit_line())

        def refuse(*args, **kwargs):
            raise PermissionError("no")

        monkeypatch.setattr(Path, "open", refuse)
        assert tailer.poll() is None


class TestBuildBrief:
    def _session(self, transcript: Path) -> Path:
        return _write(
            transcript,
            user_line("<local-command-caveat>ignore me</local-command-caveat>", meta=True),
            user_line("Add retry logic to the uploader and cover it with tests."),
            assistant_line(
                text("I'll start with the uploader."),
                tool_use("Read", file_path="/work/project/uploader.py"),
            ),
            user_line([{"type": "tool_result", "tool_use_id": "t", "content": "file body"}]),
            assistant_line(tool_use("Edit", file_path="/work/project/uploader.py",
                                    old_string="a", new_string="b")),
            assistant_line(tool_use("Write", file_path="/work/project/tests/test_uploader.py",
                                    content="x")),
            user_line("<task-notification>agent finished</task-notification>"),
            user_line("subagent prompt", sidechain=True),
            assistant_line(text("subagent says hi"), sidechain=True),
            user_line("Use exponential backoff, capped at 30 seconds."),
            assistant_line(tool_use("Edit", file_path="/work/project/uploader.py",
                                    old_string="b", new_string="c")),
            assistant_line(tool_use("NotebookEdit", notebook_path="/work/project/notes.ipynb",
                                    new_source="1")),
            user_line([{"type": "text", "text": "Also log every retry."}]),
            assistant_line(text("Backoff is in. Next: the logging and the last two tests.")),
            limit_line("seven_day"),
        )

    def test_it_reads_as_instructions_for_the_next_agent(self, transcript):
        brief = handoff.build_brief(self._session(transcript))
        assert brief.startswith(
            "You are picking up a task another coding agent was doing when its plan ran out"
        )
        assert "Add retry logic to the uploader and cover it with tests." in brief
        assert "Use exponential backoff, capped at 30 seconds." in brief
        assert "Also log every retry." in brief
        assert "Backoff is in. Next: the logging and the last two tests." in brief
        assert "/work/project" in brief
        assert str(transcript) in brief

    def test_the_first_request_is_not_repeated_among_the_recent_ones(self, transcript):
        brief = handoff.build_brief(self._session(transcript))
        assert brief.count("Add retry logic to the uploader") == 1

    def test_edited_files_once_each_and_not_the_ones_only_read(self, transcript):
        brief = handoff.build_brief(self._session(transcript))
        assert brief.count("/work/project/uploader.py") == 1
        assert "/work/project/tests/test_uploader.py" in brief
        assert "/work/project/notes.ipynb" in brief
        listed = [line[2:] for line in brief.splitlines() if line.startswith("- /")]
        # oldest first, so the file touched last is the last one named
        assert listed == [
            "/work/project/tests/test_uploader.py",
            "/work/project/uploader.py",
            "/work/project/notes.ipynb",
        ]

    def test_noise_is_left_out(self, transcript):
        brief = handoff.build_brief(self._session(transcript))
        assert "ignore me" not in brief
        assert "agent finished" not in brief
        assert "subagent" not in brief
        assert "file body" not in brief
        assert "You've hit your weekly limit" not in brief

    def test_the_limit_and_its_reset_are_named_when_known(self, transcript):
        hit = handoff.parse_limit_line(limit_line("seven_day"))
        brief = handoff.build_brief(self._session(transcript), hit=hit)
        assert "weekly limit" in brief

    def test_a_given_working_directory_wins(self, transcript):
        brief = handoff.build_brief(self._session(transcript), cwd="/elsewhere")
        assert "Working directory: /elsewhere" in brief

    def test_it_is_capped(self, transcript):
        _write(
            transcript,
            user_line("first " + "x" * 50_000),
            *[user_line(f"request {i} " + "y" * 20_000) for i in range(8)],
            assistant_line(text("z" * 80_000)),
            *[
                assistant_line(tool_use("Write", file_path=f"/work/project/f{i}.py", content=""))
                for i in range(400)
            ],
        )
        brief = handoff.build_brief(transcript)
        assert len(brief) <= handoff.BRIEF_MAX_CHARS
        assert str(transcript) in brief
        assert "carry on" in brief.lower()

    def test_only_the_most_recent_requests_are_kept(self, transcript):
        _write(transcript, *[user_line(f"request number {i}") for i in range(10)])
        brief = handoff.build_brief(transcript)
        assert "request number 0" in brief
        assert "request number 9" in brief
        assert "request number 3" not in brief

    def test_a_missing_or_broken_transcript_still_gives_a_brief(self, tmp_path):
        missing = tmp_path / "nope.jsonl"
        brief = handoff.build_brief(missing, cwd="/work/project")
        assert str(missing) in brief
        assert "/work/project" in brief

        broken = _write(tmp_path / "broken.jsonl", "{not json", '"a string"', "[1,2]",
                        json.dumps({"type": "user"}), json.dumps({"type": "assistant", "message": 3}))
        assert str(broken) in handoff.build_brief(broken)

    def test_no_transcript_at_all(self):
        brief = handoff.build_brief(None, cwd="/work/project")
        assert "/work/project" in brief
        assert "picking up a task" in brief
