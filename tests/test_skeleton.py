"""Run the skeleton tool on small made-up sessions that carry a canary string."""

import json
from pathlib import Path
from typing import Any

import pytest

from agent_traces import skeleton

CANARY = "CANARY"
SESSION = "sess-CANARY"
AGENT = "aCANARY"
TOOL_USE = "toolu_CANARY00000001"


def _line(**fields: Any) -> dict[str, Any]:
    return {"sessionId": SESSION, "cwd": f"/home/{CANARY}", **fields}


MAIN = [
    _line(
        type="user",
        uuid="u1-CANARY",
        parentUuid=None,
        timestamp="2025-03-04T05:06:07.890Z",
        message={"role": "user", "content": f"hello {CANARY}"},
        CANARYkey=f"{CANARY} value",
    ),
    _line(
        type="assistant",
        uuid="u2-CANARY",
        parentUuid="u1-CANARY",
        timestamp="2025-03-04T05:06:08.000Z",
        requestId="req_CANARY0000000001",
        message={
            "id": "msg_CANARY000000001",
            "type": "message",
            "role": "assistant",
            "model": "claude-test-1",
            "content": [
                {
                    "type": "tool_use",
                    "id": TOOL_USE,
                    "name": "Agent",
                    "input": {
                        "prompt": f"do {CANARY}",
                        "type": CANARY,
                        CANARY: {"nested": [CANARY, 7, True]},
                    },
                }
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 3, "output_tokens": 5},
        },
    ),
    _line(
        type="user",
        uuid="u3-CANARY",
        parentUuid="u2-CANARY",
        timestamp="2025-03-04T05:06:09.000Z",
        message={
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": TOOL_USE,
                    "content": f"{CANARY} output",
                    "is_error": True,
                }
            ],
        },
        toolUseResult={"agentId": AGENT, "stdout": CANARY},
    ),
]

SUBAGENT = [
    _line(
        type="user",
        uuid="s1-CANARY",
        parentUuid=None,
        isSidechain=True,
        agentId=AGENT,
        timestamp="2025-03-04T05:06:08.500Z",
        message={"role": "user", "content": f"task {CANARY}"},
    ),
]


def _write(path: Path, lines: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))


def _session(root: Path, main: list[dict[str, Any]] = MAIN) -> Path:
    session = root / "projects" / f"project-{CANARY}" / f"{SESSION}.jsonl"
    _write(session, main)
    _write(session.parent / SESSION / "subagents" / f"agent-{AGENT}.jsonl", SUBAGENT)
    return session


def _run(session: Path, out: Path) -> dict[str, list[dict[str, Any]]]:
    assert skeleton.main([str(session), str(out)]) == 0
    files = {}
    for path in sorted(out.rglob("*.jsonl")):
        text = path.read_text()
        files[path.relative_to(out).as_posix()] = [json.loads(x) for x in text.splitlines()]
    return files


@pytest.fixture
def session(tmp_path: Path) -> Path:
    return _session(tmp_path / "in")


def test_canary_appears_nowhere_in_the_output(session: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    _run(session, out)
    for path in out.rglob("*"):
        assert CANARY not in path.relative_to(out).as_posix()
        if path.is_file():
            assert CANARY not in path.read_text()


def test_line_counts_and_layout_survive(session: Path, tmp_path: Path) -> None:
    files = _run(session, tmp_path / "out")
    (main_name, main), (sub_name, sub) = sorted(files.items(), key=lambda kv: "subagents" in kv[0])
    assert (len(main), len(sub)) == (len(MAIN), len(SUBAGENT))
    session_id = main[0]["sessionId"]
    assert main_name == f"projects/project-1/{session_id}.jsonl"
    assert sub_name == f"projects/project-1/{session_id}/subagents/agent-{sub[0]['agentId']}.jsonl"


def test_links_still_resolve(session: Path, tmp_path: Path) -> None:
    files = _run(session, tmp_path / "out")
    (main, sub) = (lines for _, lines in sorted(files.items(), key=lambda kv: "subagents" in kv[0]))
    assert main[1]["parentUuid"] == main[0]["uuid"]
    assert main[2]["parentUuid"] == main[1]["uuid"]
    tool_use = main[1]["message"]["content"][0]
    assert main[2]["message"]["content"][0]["tool_use_id"] == tool_use["id"]
    assert tool_use["id"].startswith("toolu_")
    assert sub[0]["sessionId"] == main[0]["sessionId"]
    # The tool result names the subagent under its real key, and loses its other keys.
    assert main[2]["toolUseResult"]["agentId"] == sub[0]["agentId"]
    assert "stdout" not in main[2]["toolUseResult"]
    assert len({line["uuid"] for line in main + sub}) == 4


def test_structure_survives_and_content_does_not(session: Path, tmp_path: Path) -> None:
    files = _run(session, tmp_path / "out")
    main = next(lines for name, lines in files.items() if "subagents" not in name)
    assistant = main[1]
    assert [line["type"] for line in main] == ["user", "assistant", "user"]
    assert assistant["message"]["model"] == "claude-test-1"
    assert assistant["message"]["usage"] == {"input_tokens": 3, "output_tokens": 5}
    assert assistant["message"]["content"][0]["name"] == "Agent"
    assert main[2]["message"]["content"][0]["is_error"] is True
    tool_input = assistant["message"]["content"][0]["input"]
    # Inside a tool input, every key is a placeholder, a number becomes 0, a
    # boolean becomes false, and equal strings share one placeholder.
    assert "type" not in tool_input
    (nested,) = [value for value in tool_input.values() if isinstance(value, dict)]
    ((first, number, flag),) = nested.values()
    assert (number, flag) == (0, False)
    assert first in tool_input.values()


def test_timestamps_shift_to_2026_and_keep_their_gaps(session: Path, tmp_path: Path) -> None:
    files = _run(session, tmp_path / "out")
    stamps = sorted(line["timestamp"] for lines in files.values() for line in lines)
    assert stamps == [
        "2026-01-01T00:00:00.000Z",
        "2026-01-01T00:00:00.110Z",
        "2026-01-01T00:00:00.610Z",
        "2026-01-01T00:00:01.110Z",
    ]


def test_output_is_deterministic(session: Path, tmp_path: Path) -> None:
    first, second = tmp_path / "a", tmp_path / "b"
    _run(session, first)
    _run(session, second)
    paths = sorted(p.relative_to(first) for p in first.rglob("*") if p.is_file())
    assert paths == sorted(p.relative_to(second) for p in second.rglob("*") if p.is_file())
    for path in paths:
        assert (first / path).read_bytes() == (second / path).read_bytes()


def test_writes_a_profile_that_matches_the_files(session: Path, tmp_path: Path) -> None:
    out = tmp_path / "out"
    files = _run(session, out)
    ordered = dict(sorted(files.items(), key=lambda kv: "subagents" in kv[0]))
    written = json.loads((out / "profile.json").read_text())
    assert written == skeleton.profile(ordered)
    main = written["files"][next(iter(ordered))]
    assert main["tool_results_paired"] == 1
    assert main["error_results"] == 1
    assert written["subagent_files_named_in_main_file"] == 1


def test_reports_the_key_names_it_replaced(session: Path, tmp_path: Path, capsys) -> None:
    _run(session, tmp_path / "out")
    assert "CANARYkey x1" in capsys.readouterr().err


def test_refuses_when_the_structure_would_change(tmp_path: Path) -> None:
    unknown_type = _line(type=f"{CANARY}-type", uuid="u9-CANARY")
    session = _session(tmp_path / "in", [*MAIN, unknown_type])
    out = tmp_path / "out"
    with pytest.raises(SystemExit, match="line_types"):
        skeleton.main([str(session), str(out)])
    assert not out.exists()
