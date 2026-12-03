"""The scrub stage on the committed fixtures and on copies with planted secrets.

Each planted secret is built at run time from parts, so no file in the
repository holds a string that a secret scanner flags.
"""

import base64
import copy
import json
import random
import string
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

import psycopg
import pytest

from agent_traces.claude_code import parse
from agent_traces.load import load_trace
from agent_traces.scrub import CONFIG, Capture, ScrubbedTrace, ScrubError, scrub, stage_version
from support import FIXTURE_NAMES, capture, jsonl, read_fixture, record_files, scrub_fixture

type Lines = Sequence[dict[str, Any]]

ALNUM = string.ascii_letters + string.digits

# A URL query in which the Anthropic key is followed by "&". The rule wants a
# quote, whitespace, ";" or the end of the string after the key, so gitleaks
# does not report this occurrence.
MISSED = "https://example.invalid/?key={}&page=2"


def _secrets() -> dict[str, str]:
    """Return one made-up secret per gitleaks rule that must catch it."""
    rng = random.Random(20261202)

    def token(alphabet: str, length: int) -> str:
        return "".join(rng.choice(alphabet) for _ in range(length))

    label = " ".join(["RSA", "PRIVATE", "KEY"])
    body = "\n".join(base64.b64encode(rng.randbytes(48)).decode() for _ in range(6))
    return {
        "private-key": f"-----BEGIN {label}-----\n{body}\n-----END {label}-----",
        "github-pat": "ghp" + "_" + token(ALNUM, 36),
        "anthropic-api-key": "-".join(["sk", "ant", "api03", token(ALNUM + "_-", 93) + "AA"]),
        # A second GitHub token that occurs only as a dictionary key.
        "key-only": "ghp" + "_" + token(ALNUM, 36),
    }


SECRETS = _secrets()
KEY_ONLY = SECRETS.pop("key-only")

# Each secret, and each line of a secret that is long enough to identify it.
NEEDLES = list(
    dict.fromkeys(
        [
            *SECRETS.values(),
            KEY_ONLY,
            *(line for s in SECRETS.values() for line in s.split("\n") if len(line) >= 20),
        ]
    )
)


def _texts(value: Any) -> Iterator[str]:
    """Yield every string and every key in ``value``."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _texts(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _texts(item)


def _leaks(files: Sequence[Lines]) -> list[str]:
    """Return the start of each needle that occurs in a string or key of ``files``."""
    texts = [t for lines in files for line in lines for t in _texts(line)]
    return [n[:8] for n in NEEDLES if any(n in t for t in texts)]


def _lines(captures: Sequence[Capture]) -> list[list[dict[str, Any]]]:
    """Return the unscrubbed lines of each capture."""
    return [
        [json.loads(x) for x in c.data.decode().removesuffix("\n").split("\n")] for c in captures
    ]


def _blocks(lines: Lines, line_type: str, block_type: str) -> Iterator[dict[str, Any]]:
    for line in lines:
        content = (line.get("message") or {}).get("content")
        if line["type"] == line_type and isinstance(content, list):
            yield from (b for b in content if b.get("type") == block_type)


def _string_result(lines: Lines) -> dict[str, Any]:
    return next(b for b in _blocks(lines, "user", "tool_result") if isinstance(b["content"], str))


def planted_captures() -> list[Capture]:
    """Return the subagent fixture with each secret planted in four places.

    Each secret goes into a tool result string, a nested tool input, an
    ``api-request-blob`` line, and a dictionary key of a tool input. A second
    GitHub token occurs only as a key. The subagent file also holds the
    Anthropic key once, where gitleaks misses it.
    """
    main, sub = (copy.deepcopy(list(s.lines)) for s in read_fixture("subagent"))
    secrets = list(SECRETS.values())

    _string_result(main)["content"] += "\n" + "\n".join(secrets)
    first_use, second_use = list(_blocks(main, "assistant", "tool_use"))[:2]
    first_use["input"]["planted"] = {"env": [f"VALUE={s}" for s in secrets]}
    second_use["input"]["headers"] = {s: "planted" for s in [*secrets, KEY_ONLY]}
    blob = next(x for x in main if x["type"] == "api-request-blob")
    blob["message"]["content"][0]["text"] += " " + " ".join(secrets)

    _string_result(sub)["content"] = MISSED.format(SECRETS["anthropic-api-key"])

    paths = [s.relative_path.decode() for s in read_fixture("subagent")]
    return [capture(paths[0], jsonl(main)), capture(paths[1], jsonl(sub))]


@pytest.fixture(scope="module")
def planted() -> ScrubbedTrace:
    return scrub(planted_captures())


def _scrubbed_lines(scrubbed: ScrubbedTrace) -> list[Lines]:
    return [f.lines for f in scrubbed.files]


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_fixture_scrubs_with_no_findings_and_unchanged_lines(name: str) -> None:
    scrubbed = scrub_fixture(name)
    unscrubbed = read_fixture(name)

    assert scrubbed.redactions == {}
    assert scrubbed.nul_removed == 0
    assert [f.lines for f in scrubbed.files] == [f.lines for f in unscrubbed]
    assert [f.sha256 for f in scrubbed.files] == [f.sha256 for f in unscrubbed]


def test_planted_secrets_are_gone_from_every_string_and_key(planted: ScrubbedTrace) -> None:
    assert _leaks(_lines(planted_captures())) == [n[:8] for n in NEEDLES]

    assert _leaks(_scrubbed_lines(planted)) == []
    # Four places per secret, the Anthropic key once more where gitleaks misses
    # it, and the key-only GitHub token once.
    assert planted.redactions == {"anthropic-api-key": 5, "github-pat": 5, "private-key": 4}


def test_a_secret_is_replaced_where_gitleaks_does_not_report_it(planted: ScrubbedTrace) -> None:
    missed = MISSED.format(SECRETS["anthropic-api-key"])
    assert scrub([capture("missed.jsonl", jsonl([{"text": missed}]))]).redactions == {}

    sub_result = _string_result(planted.files[1].lines)
    assert sub_result["content"] == MISSED.format("[REDACTED:anthropic-api-key]")


def test_a_key_that_holds_a_secret_is_replaced_and_its_value_kept(
    planted: ScrubbedTrace,
) -> None:
    second_use = list(_blocks(planted.files[0].lines, "assistant", "tool_use"))[1]

    assert second_use["input"]["headers"] == {
        "[REDACTED:private-key]": "planted",
        "[REDACTED:github-pat]": "planted",
        "[REDACTED:anthropic-api-key]": "planted",
        "[REDACTED:github-pat]#2": "planted",
    }


def _shape(value: Any, secret_key: Any) -> Any:
    """Return ``value`` with each scalar replaced by its type name, and secret keys masked."""
    if isinstance(value, dict):
        return [
            ("<secret>" if secret_key(k) else k, _shape(v, secret_key)) for k, v in value.items()
        ]
    if isinstance(value, list):
        return [_shape(v, secret_key) for v in value]
    return type(value).__name__


def test_lines_keep_their_count_keys_and_types(planted: ScrubbedTrace) -> None:
    before = _lines(planted_captures())
    after = _scrubbed_lines(planted)

    def planted_key(k: str) -> bool:
        return k in [*SECRETS.values(), KEY_ONLY]

    def marker_key(k: str) -> bool:
        return k.startswith("[REDACTED:")

    assert [len(lines) for lines in after] == [len(lines) for lines in before]
    for old, new in zip(before, after, strict=True):
        assert [_shape(x, marker_key) for x in new] == [_shape(x, planted_key) for x in old]
    assert parse(planted.files).trace.session_count == 2


def _gitleaks_findings(tmp_path: Path, files: Sequence[Lines]) -> list[dict[str, Any]]:
    """Scan the raw JSON text of ``files`` with a separate gitleaks run."""
    target = tmp_path / "jsonl"
    target.mkdir(parents=True)
    for i, lines in enumerate(files):
        (target / f"{i}.jsonl").write_bytes(jsonl(lines))
    report = tmp_path / "report.json"
    args = ["gitleaks", "dir", target, "--config", CONFIG, "--report-format", "json"]
    args += ["--report-path", report, "--exit-code", "0", "--ignore-gitleaks-allow"]
    result = subprocess.run(args, capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    return json.loads(report.read_text())


def test_a_second_gitleaks_run_over_the_output_reports_nothing(
    tmp_path: Path, planted: ScrubbedTrace
) -> None:
    assert _gitleaks_findings(tmp_path / "before", _lines(planted_captures())) != []

    assert _gitleaks_findings(tmp_path / "after", _scrubbed_lines(planted)) == []


def test_a_base64_encoded_secret_is_replaced_with_its_encoded_text() -> None:
    encoded = base64.b64encode(f"token={SECRETS['github-pat']} ".encode()).decode()
    text = f"first line\n  value: {encoded}\nlast line"
    scrubbed = scrub([capture("encoded.jsonl", jsonl([{"text": text}]))])

    assert scrubbed.files[0].lines == (
        {"text": "first line\n  value: [REDACTED:github-pat]\nlast line"},
    )


def test_nul_characters_are_removed_and_counted() -> None:
    line = {"type": "user", "text": "a\x00b\x00", "nested": {"k\x00ey": ["\x00"]}}
    scrubbed = scrub([capture("nul.jsonl", jsonl([line]))])

    assert scrubbed.files[0].lines == ({"type": "user", "text": "ab", "nested": {"key": [""]}},)
    assert scrubbed.nul_removed == 4
    assert scrubbed.redactions == {}


def test_nul_bytes_before_a_line_are_dropped_and_counted() -> None:
    lines = [{"type": "user", "n": 1}, {"type": "user", "n": 2}]
    data = jsonl(lines).replace(b'{"type":"user","n":2}', b"\x00" * 5 + b'{"type":"user","n":2}')

    scrubbed = scrub([capture("nul-prefix.jsonl", data)])

    assert scrubbed.files[0].lines == tuple(lines)
    assert scrubbed.nul_removed == 5


@pytest.fixture
def private_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the temporary directory at an empty folder, to see what the stage leaves."""
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(root))
    return root


def test_scrub_leaves_no_temporary_files(private_tmp: Path) -> None:
    scrubbed = scrub(planted_captures())

    assert scrubbed.redactions
    assert list(private_tmp.iterdir()) == []


@pytest.mark.parametrize("gitleaks", ["/nonexistent/gitleaks", "no-such-gitleaks"])
def test_missing_gitleaks_raises(gitleaks: str) -> None:
    with pytest.raises(ScrubError, match="not on PATH"):
        scrub(planted_captures(), gitleaks=gitleaks)


def test_gitleaks_that_exits_with_an_error_raises(tmp_path: Path, private_tmp: Path) -> None:
    config = tmp_path / "broken.toml"
    config.write_text("[extend\n")

    with pytest.raises(ScrubError, match="gitleaks exited with 1"):
        scrub(planted_captures(), config=config)
    assert list(private_tmp.iterdir()) == []


FAKE_GITLEAKS = """\
#!/bin/sh
if [ "$1" = version ]; then echo 8.30.1; exit 0; fi
while [ $# -gt 0 ]; do
    if [ "$1" = --report-path ]; then printf '%s' '{report}' > "$2"; fi
    shift
done
exit {code}
"""


@pytest.mark.parametrize(
    ("report", "code", "error"),
    [
        ("not json", 42, "cannot read the gitleaks report"),
        ('{"RuleID": "github-pat"}', 42, "not a list"),
        ('[{"RuleID": "github-pat"}]', 42, "unexpected shape"),
        ("[]", 42, "reported 0 findings"),
    ],
)
def test_gitleaks_report_that_cannot_be_read_raises(
    tmp_path: Path, private_tmp: Path, report: str, code: int, error: str
) -> None:
    fake = tmp_path / "gitleaks"
    fake.write_text(FAKE_GITLEAKS.format(report=report, code=code))
    fake.chmod(0o755)

    with pytest.raises(ScrubError, match=error):
        scrub(planted_captures(), gitleaks=str(fake))
    assert list(private_tmp.iterdir()) == []


def test_stage_version_names_gitleaks_and_the_configuration(tmp_path: Path) -> None:
    installed = subprocess.run(
        ["gitleaks", "version"], capture_output=True, text=True, check=True
    ).stdout.strip()
    other = tmp_path / "other.toml"
    other.write_text(CONFIG.read_text() + "\n# changed\n")

    assert f"+gitleaks-{installed}+" in stage_version()
    assert stage_version(config=other) != stage_version()
    assert scrub_fixture("fork").stage_version == stage_version()


def _dump(db: psycopg.Connection) -> str:
    """Return a text dump of every table in the test database."""
    db.commit()
    result = subprocess.run(
        ["pg_dump", "--data-only", "--dbname", db.info.dsn],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _dump_leaks(dump: str) -> list[str]:
    return [n[:8] for n in NEEDLES if n in dump]


def _scrub_and_load(db: psycopg.Connection, captures: list[Capture], **options: Any) -> None:
    files = scrub(captures, **options).files
    record_files(db, files)
    load_trace(db, parse(files))
    db.commit()


def test_no_planted_secret_reaches_any_table(db: psycopg.Connection) -> None:
    _scrub_and_load(db, planted_captures())
    dump = _dump(db)

    for table in ("raw_events", "messages", "tool_calls"):
        assert f"COPY public.{table} " in dump
    assert "[REDACTED:private-key]" in dump
    assert _dump_leaks(dump) == []


def test_a_string_with_nul_loads_after_scrubbing(db: psycopg.Connection) -> None:
    main, sub = (copy.deepcopy(list(s.lines)) for s in read_fixture("subagent"))
    _string_result(main)["content"] = "before\x00after"
    paths = [s.relative_path.decode() for s in read_fixture("subagent")]

    _scrub_and_load(db, [capture(paths[0], jsonl(main)), capture(paths[1], jsonl(sub))])

    found = db.execute("SELECT count(*) FROM tool_calls WHERE result_text = 'beforeafter'")
    assert found.fetchone() == (1,)


def test_a_rescrub_replaces_a_loaded_event(db: psycopg.Connection, tmp_path: Path) -> None:
    weak = tmp_path / "weak.toml"
    weak.write_text(
        '[extend]\nuseDefault = true\ndisabledRules = ["generic-api-key", "github-pat"]\n'
    )
    captures = planted_captures()
    _scrub_and_load(db, captures, config=weak)
    assert _dump_leaks(_dump(db)) == [SECRETS["github-pat"][:8], KEY_ONLY[:8]]

    _scrub_and_load(db, captures)

    assert _dump_leaks(_dump(db)) == []
    blob = """
        SELECT count(*) FROM raw_events
        WHERE event->>'type' = 'api-request-blob' AND event::text LIKE '%[REDACTED:github-pat]%'
    """
    assert db.execute(blob).fetchone() == (1,)
    versions = db.execute("SELECT DISTINCT stage_version FROM ledger WHERE stage = 'scrub'")
    assert {v for (v,) in versions} == {stage_version(config=weak), stage_version()}
