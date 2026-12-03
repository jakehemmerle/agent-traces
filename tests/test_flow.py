"""The daily flow's stages and their order, without a Prefect server."""

import json
from collections.abc import Callable
from pathlib import Path

import psycopg
import pytest
from obstore.store import LocalStore

from agent_traces import app, flow
from agent_traces.flow import FlowSummary, StageFailed, guarded, pipeline
from agent_traces.mirror import MirrorSummary
from agent_traces.run import Summary
from support import FIXTURE_NAMES, fixture_captures, profile
from test_mirror import DiskArchive


def _mirror_summary(**kw: object) -> MirrorSummary:
    values: dict[str, object] = {
        "inventories_read": 0,
        "captures_seen": 0,
        "manifests_read": 0,
        "payloads_copied": 0,
        "payloads_recovered": 0,
        "bytes_copied": 0,
        "sources_skipped": 0,
        "inventory": None,
        "complete": True,
        "failures": {},
    }
    return MirrorSummary(**(values | kw))  # type: ignore[arg-type]


def _run_summary(**kw: object) -> Summary:
    values: dict[str, object] = {
        "inventories_read": 0,
        "captures_discovered": 0,
        "traces_processed": 0,
        "traces_skipped": 0,
        "failures": {},
    }
    return Summary(**(values | kw))  # type: ignore[arg-type]


class Stages:
    """Records the order of the stage calls and replays prepared mirror results."""

    def __init__(self, mirrors: list[MirrorSummary], process: Summary | None = None) -> None:
        self.mirrors = list(mirrors)
        self.result = process or _run_summary()
        self.calls: list[str] = []

    def mirror(self) -> MirrorSummary:
        self.calls.append("mirror")
        return self.mirrors.pop(0)

    def process(self) -> Summary:
        self.calls.append("process")
        return self.result


def test_the_mirror_repeats_until_complete_and_the_process_stage_runs_last() -> None:
    stages = Stages(
        [
            _mirror_summary(manifests_read=3, payloads_copied=3, inventory=1, complete=False),
            _mirror_summary(manifests_read=2, payloads_copied=2, inventory=2, complete=False),
            _mirror_summary(manifests_read=1, payloads_copied=1, inventory=3),
        ]
    )

    summary = pipeline(stages.mirror, stages.process)

    assert stages.calls == ["mirror", "mirror", "mirror", "process"]
    assert [r["inventory"] for r in summary.mirror_runs] == [1, 2, 3]
    assert summary.ok


def test_a_mirror_run_that_only_meets_failures_ends_the_repetition() -> None:
    stuck = _mirror_summary(manifests_read=4, complete=False, failures={"PayloadMismatch": 4})
    stages = Stages([stuck, stuck])

    summary = pipeline(stages.mirror, stages.process)

    assert stages.calls == ["mirror", "process"]
    assert summary.failures == {"mirror": {"PayloadMismatch": 4}}
    assert not summary.ok


def test_skipped_sources_count_as_progress() -> None:
    stages = Stages(
        [
            _mirror_summary(manifests_read=5, sources_skipped=5, complete=False),
            _mirror_summary(),
        ]
    )

    pipeline(stages.mirror, stages.process)

    assert stages.calls == ["mirror", "mirror", "process"]


def test_only_the_last_mirror_run_counts_failures_because_it_retries_the_earlier_ones() -> None:
    stages = Stages(
        [
            _mirror_summary(manifests_read=9, complete=False, failures={"PayloadMismatch": 2}),
            _mirror_summary(manifests_read=2, failures={"PayloadMismatch": 1}),
        ],
        _run_summary(failures={"ScrubError": 1}),
    )

    summary = pipeline(stages.mirror, stages.process)

    assert summary.failures == {
        "mirror": {"PayloadMismatch": 1},
        "process": {"ScrubError": 1},
    }


def test_a_failed_mirror_stage_still_lets_the_process_stage_run() -> None:
    calls = []

    def broken() -> MirrorSummary:
        calls.append("mirror")
        return guarded("mirror", lambda: open("/no/such/archive/path"))  # type: ignore[return-value]

    def process() -> Summary:
        calls.append("process")
        return _run_summary()

    summary = pipeline(broken, process)

    assert calls == ["mirror", "process"]
    assert summary.stage_errors == {"mirror": "FileNotFoundError"}
    assert summary.process == json.loads(json.dumps(summary.process))
    assert not summary.ok


def test_a_stage_error_keeps_the_class_and_drops_the_message() -> None:
    def leak() -> None:
        raise ValueError("secret text from a file at /private/path")

    with pytest.raises(StageFailed) as caught:
        guarded("process", leak)

    assert str(caught.value) == "process failed with ValueError"
    assert caught.value.error_class == "ValueError"
    assert caught.value.__suppress_context__


def test_a_summary_serializes_to_counts_and_class_names() -> None:
    summary = FlowSummary(
        mirror_runs=[{"inventory": 1, "failures": {}}],
        process={"traces_processed": 2, "failures": {"ScrubError": 1}},
        stage_errors={},
    )

    assert json.loads(json.dumps(summary.failures)) == {"process": {"ScrubError": 1}}


def test_the_deployment_runs_daily_in_the_configured_time_zone() -> None:
    deployment = flow.deployment({"FLOW_TIMEZONE": "America/Chicago"})

    (schedule,) = deployment.schedules
    assert deployment.name == "daily"
    assert (schedule.schedule.cron, schedule.schedule.timezone) == ("0 5 * * *", "America/Chicago")
    assert schedule.active


def test_the_deployment_needs_a_time_zone() -> None:
    with pytest.raises(Exception, match="FLOW_TIMEZONE"):
        flow.deployment({})


@pytest.fixture
def settings_from_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[str, Path], None]:
    """Configure the stages the way the container does: secrets in files, the rest plain."""

    def configure(database_url: str, archive: Path) -> None:
        secrets = tmp_path / "secrets"
        secrets.mkdir()
        (secrets / "database-url").write_text(database_url + "\n")
        monkeypatch.setenv("DATABASE_URL_FILE", str(secrets / "database-url"))
        monkeypatch.delenv("DATABASE_URL", raising=False)
        monkeypatch.setenv("OBJECT_STORE_URL", str(tmp_path / "bucket"))
        monkeypatch.setenv("ARCHIVE_DIR", str(archive))
        LocalStore(tmp_path / "bucket", mkdir=True)

    return configure


def test_the_stages_mirror_then_load_an_archive_into_a_migrated_database(
    tmp_path: Path,
    empty_database_url: str,
    settings_from_files: Callable[[str, Path], None],
) -> None:
    archive = DiskArchive(tmp_path / "archive")
    for name in FIXTURE_NAMES:
        for c in fixture_captures(name):
            archive.add(f"device-{name}", c.path.removeprefix("projects/"), c.data)
    settings_from_files(empty_database_url, archive.root)

    app.migrate(empty_database_url)
    first = pipeline(
        lambda: guarded("mirror", flow.mirror_stage),
        lambda: guarded("process", flow.process_stage),
    )
    again = pipeline(
        lambda: guarded("mirror", flow.mirror_stage),
        lambda: guarded("process", flow.process_stage),
    )

    files = sum(len(profile(n)["files"]) for n in FIXTURE_NAMES)
    assert first.ok and again.ok
    assert [r["payloads_copied"] for r in first.mirror_runs] == [files]
    assert first.process is not None and first.process["traces_processed"] == 3
    assert again.mirror_runs[0]["inventory"] is None
    assert again.process is not None and again.process["traces_processed"] == 0
    with psycopg.connect(empty_database_url) as conn:
        row = conn.execute("SELECT count(*) FROM raw_files").fetchone()
    assert row == (files,)


def test_each_stage_logs_its_summary_as_json(caplog: pytest.LogCaptureFixture) -> None:
    stages = Stages([_mirror_summary(manifests_read=1, payloads_copied=1, inventory=1)])

    with caplog.at_level("INFO", logger="agent_traces"):
        pipeline(stages.mirror, stages.process)

    lines = [r.getMessage() for r in caplog.records if r.name == "agent_traces.flow"]
    assert json.loads(lines[0].split(": ", 1)[1])["inventory"] == 1
    assert json.loads(lines[1].split(": ", 1)[1])["traces_processed"] == 0
