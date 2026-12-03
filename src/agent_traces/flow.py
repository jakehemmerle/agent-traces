"""The daily flow: mirror new captures into the object store, then process them.

    python -m agent_traces.flow

The command serves the flow with Prefect: it registers the deployment
``agent-traces/daily`` with the Prefect server at ``PREFECT_API_URL`` and runs
it on the schedule ``FLOW_CRON`` in ``FLOW_TIMEZONE``, one run at a time.

The flow has two stages:

1. **Mirror.** ``mirror.mirror`` with the mirror bucket key, repeated until a
   run reports ``complete``. Each run copies at most ``MIRROR_MAX_CAPTURES``
   new captures. If a run reads no manifest that it did not fail on, the
   repetition stops, because the next run would only meet the same failures.
2. **Process.** ``run.run`` with the read-only etl bucket key and
   ``DATABASE_URL``: discover, scrub, parse and load.

The process stage runs even when the mirror stage failed, so whatever is in the
bucket is processed. The flow fails if either stage failed or reported a
failure. Every run is safe to repeat (ADR 0006 and 0007).

Missed runs: Prefect creates scheduled runs ahead of time, and a run whose time
passed while the server was down stays scheduled. The serving process picks it
up when it starts, so a missed run happens at the next start. The process
never pauses the schedule when it stops.

The flow's results and logs hold counts, ids, and error class names only. An
exception from a stage becomes ``StageFailed`` with the class name, because its
message can name a path or quote a file.
"""

import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

import psycopg
from prefect import flow, serve, task
from prefect.deployments.runner import RunnerDeployment
from prefect.schedules import Cron

from agent_traces import config, mirror, run
from agent_traces.mirror import MirrorSummary
from agent_traces.run import Summary

log = logging.getLogger("agent_traces.flow")

DEPLOYMENT = "daily"


class StageFailed(Exception):
    """A stage raised. It holds the stage and the error class, never the error's text."""

    @property
    def stage(self) -> str:
        return self.args[0]

    @property
    def error_class(self) -> str:
        return self.args[1]

    def __str__(self) -> str:
        return f"{self.stage} failed with {self.error_class}"


class FlowFailed(Exception):
    """A stage failed or reported failures. The message holds counts by error class."""


@dataclass(frozen=True, slots=True, kw_only=True)
class FlowSummary:
    mirror_runs: list[dict[str, Any]] = field(default_factory=list)
    # None when the stage raised; the class name is in ``stage_errors``.
    process: dict[str, Any] | None = None
    # Stage name -> error class name of the exception that stopped it.
    stage_errors: dict[str, str] = field(default_factory=dict)

    @property
    def failures(self) -> dict[str, dict[str, int]]:
        """Failures by stage. The last mirror run retries every earlier failure, so it counts."""
        found = {}
        if self.mirror_runs and self.mirror_runs[-1]["failures"]:
            found["mirror"] = self.mirror_runs[-1]["failures"]
        if self.process and self.process["failures"]:
            found["process"] = self.process["failures"]
        return found

    @property
    def ok(self) -> bool:
        return not self.stage_errors and not self.failures


def guarded[T](stage: str, body: Callable[[], T]) -> T:
    """Run ``body``. Replace any exception with ``StageFailed`` that names only its class."""
    try:
        return body()
    except Exception as error:
        log.error("%s failed with %s", stage, type(error).__name__)
        raise StageFailed(stage, type(error).__name__) from None


def _progressed(summary: MirrorSummary) -> bool:
    """Whether the run read a manifest that the next run will not read again."""
    return summary.manifests_read > sum(summary.failures.values())


def pipeline(
    mirror_once: Callable[[], MirrorSummary],
    process: Callable[[], Summary],
) -> FlowSummary:
    """Run the mirror until it is complete or stops progressing, then the process stage."""
    runs: list[dict[str, Any]] = []
    errors: dict[str, str] = {}
    try:
        while True:
            summary = mirror_once()
            runs.append(asdict(summary))
            log.info("mirror run %d: %s", len(runs), json.dumps(asdict(summary)))
            if summary.complete:
                break
            if not _progressed(summary):
                log.warning("mirror run %d made no progress, so the stage stops", len(runs))
                break
    except StageFailed as error:
        errors["mirror"] = error.error_class
    try:
        result: dict[str, Any] | None = asdict(process())
        log.info("process: %s", json.dumps(result))
    except StageFailed as error:
        result = None
        errors["process"] = error.error_class
    return FlowSummary(mirror_runs=runs, process=result, stage_errors=errors)


def mirror_stage() -> MirrorSummary:
    """One mirror run with the mirror bucket key."""
    store = config.settings().bucket("mirror")
    s = config.mirror_settings()
    return mirror.mirror(s.archive_dir, store, harnesses=s.harnesses, max_captures=s.max_captures)


def process_stage() -> Summary:
    """One run of discover, scrub, parse and load, with the etl bucket key."""
    store = config.settings().bucket("etl")
    with psycopg.connect(config.required("DATABASE_URL")) as conn:
        return run.run(store, conn)


@task(name="mirror", persist_result=False)
def mirror_task() -> MirrorSummary:
    return guarded("mirror", mirror_stage)


@task(name="process", persist_result=False)
def process_task() -> Summary:
    return guarded("process", process_stage)


@flow(name="agent-traces", persist_result=False, log_prints=False)
def daily() -> dict[str, Any]:
    """Mirror new captures into the bucket, then discover, scrub, parse and load them."""
    # Prefect sends the agent_traces loggers to its API (PREFECT_LOGGING_EXTRA_LOGGERS)
    # but leaves their level at the root's WARNING, which would drop the summaries.
    logging.getLogger("agent_traces").setLevel(logging.INFO)
    summary = pipeline(mirror_task, process_task)
    if not summary.ok:
        raise FlowFailed(
            json.dumps({"stage_errors": summary.stage_errors, "failures": summary.failures})
        )
    return {"mirror_runs": len(summary.mirror_runs), "process": summary.process}


def deployment(environ: Mapping[str, str] | None = None) -> RunnerDeployment:
    """The deployment that ``main`` serves: the daily flow on ``FLOW_CRON`` in ``FLOW_TIMEZONE``."""
    cron = config.value("FLOW_CRON", environ) or config.DEFAULT_CRON
    timezone = config.required("FLOW_TIMEZONE", environ)
    return daily.to_deployment(name=DEPLOYMENT, schedules=[Cron(cron, timezone=timezone)])


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    # One run at a time, and a stop never pauses the schedule.
    serve(deployment(), limit=1, pause_on_shutdown=False)


if __name__ == "__main__":
    main()
