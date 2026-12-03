"""Remove secrets from the files of one trace before a parser or the loader reads them.

ADR 0004 says that only scrubbed text reaches Postgres. gitleaks finds the
secrets, and this module replaces them. ``scrub`` takes the captured bytes of
every file of one trace and returns the ``SourceFile`` values that
a harness parser such as ``claude_code.parse`` reads:

1. Decompress a Zstandard payload (``agent_traces.payload``). Decode each
   line as a JSON object, and remove every NUL character from its
   strings and keys. Postgres JSONB rejects ``\\u0000`` in a string. NUL
   bytes before a line's JSON are dropped too.
2. Write each distinct string and key of the trace to its own file in a private
   temporary directory, and scan that directory with one gitleaks run. gitleaks
   sees the decoded string, so a private key that the file stores with ``\\n``
   escapes has real line breaks.
3. Replace each reported secret with ``[REDACTED:<rule id>]`` wherever it
   occurs in any string or key of the trace, not only where gitleaks found it.
   Session files repeat content: ``api-request-blob`` lines copy blocks from
   other lines.

Every line keeps its position, its keys, and the types of its values. Only a key
that held a secret changes. ``SourceFile.sha256`` and ``byte_length`` stay the
hash and length of the captured bytes, compressed or not, because the hash is
the event key.

The stage fails closed. If gitleaks is missing, exits with an error, or writes a
report that this module cannot read, ``scrub`` raises ``ScrubError`` and returns
no lines. Neither the result nor an error message holds a secret.
"""

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

from agent_traces.payload import PayloadError, decode
from agent_traces.trace import SourceFile

SCRUB_STAGE = "scrub"

# The version of the redaction code in this module. Raise it when a change here
# changes the lines that ``scrub`` returns.
REDACTION_VERSION = "1"

GITLEAKS = "gitleaks"
CONFIG = Path(__file__).with_name("gitleaks.toml")

# gitleaks exits with 1 on a fatal error, and by default also when it finds a
# leak. A distinct leak exit code tells the two apart.
_LEAKS_FOUND = 42


class ScrubError(Exception):
    """The stage could not scrub a trace, so it returns no lines."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Capture:
    """One captured session file: the archive's identity for it, and its bytes."""

    device_id: str
    capture_id: str
    source_id: str
    harness: str
    relative_path: bytes
    data: bytes

    @property
    def path(self) -> str:
        return self.relative_path.decode(errors="replace")


@dataclass(frozen=True, slots=True, kw_only=True)
class ScrubbedTrace:
    """The scrubbed files of one trace, and what the stage changed in them."""

    stage_version: str
    files: tuple[SourceFile, ...]
    # Rule id -> number of replacements in all strings and keys of all files.
    redactions: Mapping[str, int]
    nul_removed: int


@dataclass(frozen=True, slots=True)
class _Finding:
    rule: str
    index: int
    secret: str
    decoded: bool
    start_line: int
    start_column: int
    end_line: int
    end_column: int


def _executable(gitleaks: str) -> str:
    path = shutil.which(gitleaks)
    if path is None:
        raise ScrubError(f"gitleaks is not on PATH as {gitleaks!r}")
    return path


def _run(args: Sequence[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)
    except OSError as error:
        raise ScrubError(f"cannot run {args[0]}: {error.strerror}") from None


@cache
def _gitleaks_version(executable: str) -> str:
    result = _run([executable, "version"])
    version = result.stdout.strip()
    if result.returncode != 0 or not re.fullmatch(r"v?\d+\.\d+\.\d+", version):
        raise ScrubError(f"{executable} version exited with {result.returncode}: {version!r}")
    return version.removeprefix("v")


def stage_version(gitleaks: str = GITLEAKS, config: Path = CONFIG) -> str:
    """Return the scrub stage's version: this module's, gitleaks', and the configuration's."""
    version = _gitleaks_version(_executable(gitleaks))
    digest = hashlib.sha256(config.read_bytes()).hexdigest()[:12]
    return f"{REDACTION_VERSION}+gitleaks-{version}+config-{digest}"


def _map_strings(value: Any, change: Callable[[str], str]) -> Any:
    """Return ``value`` with ``change`` applied to every string and every key in it.

    If two keys of one object become equal, the later one gets a suffix such as
    ``#2``, so no value is lost.
    """
    if isinstance(value, str):
        return change(value)
    if isinstance(value, list):
        return [_map_strings(item, change) for item in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            new_key = candidate = change(key)
            n = 2
            while candidate in result:
                candidate = f"{new_key}#{n}"
                n += 1
            result[candidate] = _map_strings(item, change)
        return result
    return value


def _strings(value: Any) -> Iterator[str]:
    """Yield every string and every key in ``value``."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _strings(item)


def _read_lines(capture: Capture) -> tuple[list[dict[str, Any]], int]:
    """Return a capture's lines, and the number of NUL characters that began a line.

    A writer that stopped mid-file can leave a run of NUL bytes where it had
    reserved space, and the next line written starts after them. Those NULs
    are not part of the line, so they are dropped.
    """
    try:
        data = decode(capture.data)
    except PayloadError as error:
        raise ScrubError(f"{capture.path}: {error}") from None
    try:
        text = data.decode()
    except UnicodeDecodeError as error:
        raise ScrubError(f"{capture.path}: not UTF-8 at byte {error.start}") from None
    # Split at "\n" only. str.splitlines also splits at characters such as
    # U+2028, which a JSON string may hold unescaped.
    raw_lines = text.removesuffix("\n").split("\n") if text else []
    lines = []
    leading_nul = 0
    for line_no, raw in enumerate(raw_lines, 1):
        stripped = raw.lstrip("\x00")
        leading_nul += len(raw) - len(stripped)
        try:
            line = json.loads(stripped)
        except json.JSONDecodeError as error:
            raise ScrubError(f"{capture.path}:{line_no}: not JSON: {error.msg}") from None
        if not isinstance(line, dict):
            raise ScrubError(f"{capture.path}:{line_no}: not a JSON object")
        lines.append(line)
    return lines, leading_nul


def _finding(item: Any, count: int) -> _Finding:
    """Check one entry of a gitleaks JSON report and return it as a ``_Finding``."""
    if not isinstance(item, dict):
        raise ScrubError("a gitleaks finding is not an object")
    fields = {
        "rule": item.get("RuleID"),
        "secret": item.get("Secret"),
        "file": item.get("File"),
        "tags": item.get("Tags"),
        "start_line": item.get("StartLine"),
        "start_column": item.get("StartColumn"),
        "end_line": item.get("EndLine"),
        "end_column": item.get("EndColumn"),
    }
    numbers = [fields[k] for k in ("start_line", "start_column", "end_line", "end_column")]
    name = Path(fields["file"]).name if isinstance(fields["file"], str) else ""
    if not (
        isinstance(fields["rule"], str)
        and fields["rule"]
        and isinstance(fields["secret"], str)
        and fields["secret"]
        and isinstance(fields["tags"], list)
        and all(isinstance(n, int) for n in numbers)
        and name.isdecimal()
        and int(name) < count
    ):
        # The entry holds a secret, so the message names only the fields' types.
        shape = {k: type(v).__name__ for k, v in fields.items()}
        raise ScrubError(f"a gitleaks finding has an unexpected shape: {shape}")
    return _Finding(
        rule=fields["rule"],
        index=int(name),
        secret=fields["secret"],
        decoded=any(isinstance(t, str) and t.startswith("decoded:") for t in fields["tags"]),
        start_line=numbers[0],
        start_column=numbers[1],
        end_line=numbers[2],
        end_column=numbers[3],
    )


def _scan(executable: str, config: Path, strings: Sequence[str]) -> list[_Finding]:
    """Scan every string with one gitleaks run, one file per string."""
    with tempfile.TemporaryDirectory(prefix="agent-traces-scrub-") as tmp:
        root = Path(tmp)
        target = root / "strings"
        target.mkdir()
        for i, text in enumerate(strings):
            (target / str(i)).write_bytes(text.encode("utf-8", "surrogatepass"))
        report = root / "report.json"
        result = _run(
            [
                executable,
                "dir",
                str(target),
                "--config",
                str(config),
                "--report-format",
                "json",
                "--report-path",
                str(report),
                "--exit-code",
                str(_LEAKS_FOUND),
                # A "gitleaks:allow" comment in a transcript must not hide a secret.
                "--ignore-gitleaks-allow",
                # An empty directory, so no .gitleaksignore file applies.
                "--gitleaks-ignore-path",
                str(root),
                "--no-banner",
                "--no-color",
                "--log-level",
                "warn",
            ],
            cwd=root,
        )
        if result.returncode not in (0, _LEAKS_FOUND):
            raise ScrubError(
                f"gitleaks exited with {result.returncode}: {result.stderr.strip()[-500:]}"
            )
        try:
            items = json.loads(report.read_bytes())
        except (OSError, ValueError) as error:
            raise ScrubError(f"cannot read the gitleaks report: {type(error).__name__}") from None
    if not isinstance(items, list):
        raise ScrubError("the gitleaks report is not a list")
    if (result.returncode == _LEAKS_FOUND) != bool(items):
        raise ScrubError(
            f"gitleaks exited with {result.returncode} but reported {len(items)} findings"
        )
    return [_finding(item, len(strings)) for item in items]


def _encoded_token(text: str, finding: _Finding) -> str:
    """Return the run of non-whitespace in ``text`` that holds an encoded secret.

    gitleaks reports a secret that it found inside base64, hex, or percent
    encoding in its decoded form, which ``text`` does not contain. Its location
    points at the encoded run. The columns are 1-based byte offsets, and on a
    line after the first they are one byte too far right, so this widens the
    location to the whitespace around it. It returns all of ``text`` if the
    location does not fit.
    """
    data = text.encode("utf-8", "surrogatepass")
    lines = data.split(b"\n")
    if not (1 <= finding.start_line <= finding.end_line <= len(lines)):
        return text
    start = sum(len(x) + 1 for x in lines[: finding.start_line - 1]) + finding.start_column - 1
    end = sum(len(x) + 1 for x in lines[: finding.end_line - 1]) + finding.end_column
    start = min(max(start, 0), len(data))
    end = min(max(end, start), len(data))
    while start < end and data[start : start + 1].isspace():
        start += 1
    while end > start and data[end - 1 : end].isspace():
        end -= 1
    if start == end:
        return text
    while start > 0 and not data[start - 1 : start].isspace():
        start -= 1
    while end < len(data) and not data[end : end + 1].isspace():
        end += 1
    token = data[start:end].decode("utf-8", "surrogatepass")
    return token if token in text else text


def _targets(findings: Sequence[_Finding], strings: Sequence[str]) -> dict[str, str]:
    """Return each text to replace and the rule that names it."""
    targets: dict[str, str] = {}

    def add(text: str, rule: str) -> None:
        targets[text] = min(rule, targets.get(text, rule))

    for f in findings:
        add(f.secret, f.rule)
        if f.decoded or f.secret not in strings[f.index]:
            add(_encoded_token(strings[f.index], f), f.rule)
    return targets


def _redact(text: str, targets: Mapping[str, str]) -> tuple[str, list[str]]:
    """Replace every occurrence of every target in ``text``.

    Overlapping occurrences become one marker, so no part of a secret survives
    next to it. Returns the new text and the rule of each marker.
    """
    spans = []
    for target, rule in targets.items():
        start = text.find(target)
        while start != -1:
            spans.append((start, start + len(target), rule))
            start = text.find(target, start + 1)
    if not spans:
        return text, []
    spans.sort(key=lambda s: (s[0], -s[1]))
    merged: list[list[Any]] = []
    for start, end, rule in spans:
        if merged and start < merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end, rule])
    parts = []
    pos = 0
    for start, end, rule in merged:
        parts += [text[pos:start], f"[REDACTED:{rule}]"]
        pos = end
    parts.append(text[pos:])
    return "".join(parts), [rule for _, _, rule in merged]


def scrub(
    captures: Sequence[Capture], *, gitleaks: str = GITLEAKS, config: Path = CONFIG
) -> ScrubbedTrace:
    """Scrub every file of one trace with one gitleaks run."""
    version = stage_version(gitleaks, config)

    nul_removed = 0

    def remove_nul(text: str) -> str:
        nonlocal nul_removed
        count = text.count("\x00")
        nul_removed += count
        return text.replace("\x00", "") if count else text

    files = []
    for c in captures:
        lines, leading_nul = _read_lines(c)
        nul_removed += leading_nul
        files.append([_map_strings(line, remove_nul) for line in lines])
    strings = sorted({s for lines in files for line in lines for s in _strings(line)})
    findings = _scan(_executable(gitleaks), config, strings)

    redactions: Counter[str] = Counter()
    if findings:
        targets = _targets(findings, strings)
        cache: dict[str, tuple[str, list[str]]] = {}

        def replace(text: str) -> str:
            if text not in cache:
                cache[text] = _redact(text, targets)
            new_text, rules = cache[text]
            redactions.update(rules)
            return new_text

        files = [[_map_strings(line, replace) for line in lines] for lines in files]

    return ScrubbedTrace(
        stage_version=version,
        files=tuple(
            SourceFile(
                device_id=c.device_id,
                capture_id=c.capture_id,
                source_id=c.source_id,
                harness=c.harness,
                relative_path=c.relative_path,
                sha256=hashlib.sha256(c.data).hexdigest(),
                byte_length=len(c.data),
                lines=tuple(lines),
                scrub_version=version,
            )
            for c, lines in zip(captures, files, strict=True)
        ),
        redactions=dict(sorted(redactions.items())),
        nul_removed=nul_removed,
    )
