"""Run the Codex skeleton tool on a small made-up thread tree that carries a canary string."""

import json
from pathlib import Path
from typing import Any

import pytest

from agent_traces import codex_skeleton
from codex_support import compress
from support import jsonl

CANARY = "CANARY"
ROOT = "019d0000-0000-7000-8000-00000000aaaa"
CHILD = "019d0000-0000-7000-8000-00000000bbbb"
SPAWN = "call_CANARY0001"
FAILED = "call_CANARY0002"


def _line(n: int, line_type: str, **payload: Any) -> dict[str, Any]:
    return {
        "timestamp": f"2025-03-04T05:06:{n:02d}.000Z",
        "ordinal": n,
        "type": line_type,
        "payload": payload,
    }


def _meta(thread: str, source: Any) -> dict[str, Any]:
    return _line(
        0,
        "session_meta",
        id=thread,
        cli_version="0.153.4",
        cwd=f"/home/{CANARY}",
        git={"branch": CANARY},
        source=source,
        base_instructions={"text": CANARY},
        model=f"gpt-{CANARY.lower()}",
        **{CANARY: CANARY},
    )


ROOT_LINES = [
    _meta(ROOT, "vscode"),
    _line(1, "turn_context", turn_id="turn-1", model="gpt-x", cwd=CANARY),
    _line(
        2,
        "response_item",
        type="message",
        role="user",
        content=[{"type": "input_text", "text": CANARY}],
    ),
    _line(
        3,
        "response_item",
        type="function_call",
        name="spawn_agent",
        call_id=SPAWN,
        arguments=json.dumps({"task": CANARY}),
    ),
    _line(
        4,
        "response_item",
        type="function_call_output",
        call_id=SPAWN,
        output=json.dumps({"agent_id": CHILD, "nickname": CANARY}),
    ),
    _line(
        5,
        "response_item",
        type="function_call",
        name="exec_command",
        call_id=FAILED,
        arguments=CANARY,
    ),
    _line(
        6,
        "response_item",
        type="function_call_output",
        call_id=FAILED,
        output=f"Command: {CANARY}\nProcess exited with code 2\nOutput:\n{CANARY}",
    ),
    _line(
        7,
        "token_usage_record",
        usage={"input_tokens": 9, "cached_input_tokens": 4, "output_tokens": 3},
    ),
]
CHILD_LINES = [
    _meta(
        CHILD,
        {
            "subagent": {
                "thread_spawn": {"parent_thread_id": ROOT, "depth": 1, "agent_path": CANARY}
            }
        },
    ),
    _line(
        1,
        "response_item",
        type="message",
        role="assistant",
        content=[{"type": "output_text", "text": CANARY}],
    ),
]


@pytest.fixture
def home(tmp_path: Path) -> Path:
    home = tmp_path / "codex-home"
    day = home / "sessions" / "2025" / "03" / "04"
    day.mkdir(parents=True)
    (home / "archived_sessions").mkdir()
    (day / f"rollout-2025-03-04T05-06-00-{ROOT}.jsonl").write_bytes(jsonl(ROOT_LINES))
    (home / "archived_sessions" / f"rollout-2025-03-04T05-06-00-{CHILD}.jsonl.zst").write_bytes(
        compress(jsonl(CHILD_LINES))
    )
    (home / "sessions" / "state.jsonl").write_text(CANARY)
    return home


def test_output_holds_no_canary_and_keeps_the_structure(home: Path, tmp_path: Path) -> None:
    root_file = next((home / "sessions").rglob(f"*{ROOT}.jsonl"))
    out = tmp_path / "out"

    assert codex_skeleton.main([str(root_file), str(out)]) == 0

    names = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file())
    assert len(names) == 3
    assert names[0].startswith("archived_sessions/rollout-2026-01-01T00-00-00-")
    assert names[2].startswith("sessions/2026/01/01/rollout-2026-01-01T00-00-00-")
    text = "".join((out / n).read_text() for n in names)
    assert CANARY.lower() not in text.lower()
    assert ROOT not in text and CHILD not in text
    # The output keeps the line that says how the command exited, as JSON escapes it.
    assert "Process exited with code 2\\nstr-" in text
    profile = json.loads((out / "profile.json").read_text())
    assert profile["threads"] == 2 and profile["files_whose_parent_thread_is_here"] == 1


def test_the_tool_refuses_a_non_empty_output_directory(home: Path, tmp_path: Path) -> None:
    root_file = next((home / "sessions").rglob(f"*{ROOT}.jsonl"))
    out = tmp_path / "out"
    out.mkdir()
    (out / "x").write_text("")

    with pytest.raises(SystemExit):
        codex_skeleton.main([str(root_file), str(out)])
