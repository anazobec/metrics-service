"""
Daily reconciliation of dashboard data against the Controller (AAP-92560).

Checks one UTC day and repairs what the hourly hooks missed:

1. Jobs: count and SHA-256 of the sorted job IDs per finish minute, Controller vs JobData. Nothing is written
   when all minutes match. For the minutes that differ, missing jobs are fetched by ID and stored through the
   backfill path; extra local jobs are only reported.
2. Host summaries: count per job; jobs that differ are re-synced through ``sync_dashboard_host_summaries``.
3. Labels: count per job; jobs that differ get their labels re-synced from the Controller.
"""

import logging
import time
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from django.contrib.postgres.aggregates import StringAgg
from django.db import connection, transaction
from django.db.models import CharField, Count, F, Func, Q, QuerySet, TextField
from django.db.models.functions import Cast, TruncMinute
from metrics_utility.library.collectors.controller import unified_jobs_dashboard
from metrics_utility.library.collectors.dashboard import (
    get_job_host_summary_counts_query,
    get_job_ids_for_minutes_query,
    get_job_label_counts_query,
    get_job_labels_for_ids_query,
    get_job_minute_aggregate_query,
)
from metrics_utility.library.lock import lock

from apps.dashboard_reports.job_definition import DASHBOARD_JOB_STATUSES
from apps.dashboard_reports.models import JobData, JobHostSummary, JobLabel
from apps.dashboard_reports.tasks import (
    _fetch_host_summaries,
    _save_telemetry_details,
    _store_dashboard_page,
    sync_dashboard_host_summaries,
)
from apps.tasks.utils import create_task_result, get_db_connection, log_task_execution

logger = logging.getLogger(__name__)

TASK_NAME = "daily_reconcile_dashboard_data"

REPAIR_BATCH_SIZE = 500

# Max job IDs listed in the result and the log (counts are always complete).
REPORTED_JOB_IDS = 100

# Hourly hook task names: <prefix><hour timestamp>_<chunk>, see collect_hourly_metrics.
HOOK_TASK_PREFIXES = ("sync_dashboard_jobs_", "sync_dashboard_host_summaries_")
_UNFINISHED_TASK_STATUSES = ("pending", "running")

# Hooks for the last hour of a day are created at ~00:05-00:10 UTC the next day.
HOOK_CREATION_GRACE = timedelta(hours=1)

COMPLETED = "completed"
SKIPPED = "skipped"
FAILED = "failed"

MinuteAggregate = dict[datetime, tuple[int, str]]


class _Sha256Hex(Func):
    """Hex SHA-256 of a text expression; built-in ``sha256()`` works without pgcrypto and in FIPS mode."""

    template = "encode(sha256(convert_to(%(expressions)s, 'UTF8')), 'hex')"
    output_field = CharField()


@dataclass
class ReconcileReport:
    """Result of one reconciliation run."""

    day: str
    reconcile_status: str = COMPLETED
    skip_reason: str | None = None
    controller_job_count: int = 0
    local_job_count: int = 0
    mismatched_minutes: int = 0
    missing_jobs: int = 0
    repaired_jobs: int = 0
    failed_job_count: int = 0
    failed_jobs: list[int] = field(default_factory=list)
    extra_local_job_count: int = 0
    extra_local_jobs: list[int] = field(default_factory=list)
    mismatched_host_summary_jobs: int = 0
    repaired_host_summary_jobs: int = 0
    failed_host_summary_jobs: int = 0
    mismatched_label_jobs: int = 0
    repaired_label_jobs: int = 0
    failed_label_jobs: int = 0

    def to_data(self) -> dict[str, Any]:
        """Return the report as task result data."""
        return {"task_type": TASK_NAME, **asdict(self)}


def _utc_now() -> datetime:
    return datetime.now(UTC)


def previous_utc_day(now: datetime | None = None) -> date:
    """Return the UTC day before *now* (default: current time)."""
    now = now or _utc_now()
    return (now.astimezone(UTC) - timedelta(days=1)).date()


def parse_day(value: Any) -> date:
    """
    Parse the ``date`` task argument: None (previous UTC day), a date or a ``YYYY-MM-DD`` string.

    Raises:
        ValueError: If the value is not a day or is not before the current UTC day.
    """
    if value is None:
        return previous_utc_day()
    if isinstance(value, datetime):
        raise ValueError(f"date must be a day (YYYY-MM-DD), got {value.isoformat()}")
    if isinstance(value, date):
        day = value
    elif isinstance(value, str):
        try:
            day = date.fromisoformat(value.strip())
        except ValueError:
            raise ValueError(f"date must be a day (YYYY-MM-DD), got {value!r}") from None
    else:
        raise ValueError(f"date must be a day (YYYY-MM-DD), got {type(value).__name__}")
    if day >= _utc_now().date():
        raise ValueError(f"date must be before the current UTC day, got {day.isoformat()}")
    return day


def day_window(day: date) -> tuple[datetime, datetime]:
    """Return the ``[since, until)`` UTC window of *day*."""
    since = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return since, since + timedelta(days=1)


def _batches(values: list[int]) -> Iterator[list[int]]:
    for start in range(0, len(values), REPAIR_BATCH_SIZE):
        yield values[start : start + REPAIR_BATCH_SIZE]


def _controller_rows(db_connection: Any, query: str, params: list) -> list[tuple]:
    with db_connection.cursor() as cursor:
        cursor.execute(query, params)
        return cursor.fetchall()


def _local_jobs(since: datetime, until: datetime) -> QuerySet[JobData]:
    return JobData.objects.filter(finished__gte=since, finished__lt=until, status__in=DASHBOARD_JOB_STATUSES)


def controller_minute_aggregate(db_connection: Any, since: datetime, until: datetime) -> MinuteAggregate:
    """Return ``{minute: (job_count, job_ids_sha256)}`` of the Controller jobs finished in the window."""
    query, params = get_job_minute_aggregate_query(since, until, DASHBOARD_JOB_STATUSES)
    return {
        minute.astimezone(UTC): (int(job_count), job_ids_sha256)
        for minute, job_count, job_ids_sha256 in _controller_rows(db_connection, query, params)
    }


def local_minute_aggregate(since: datetime, until: datetime) -> MinuteAggregate:
    """Return ``{minute: (job_count, job_ids_sha256)}`` of the stored jobs, same digest as ``job_ids_digest``."""
    job_ids = StringAgg(Cast("job_id", TextField()), ",", order_by="job_id")
    rows = (
        _local_jobs(since, until)
        .annotate(minute=TruncMinute("finished", tzinfo=UTC))
        .values("minute")
        .annotate(job_count=Count("id"), job_ids_sha256=_Sha256Hex(job_ids))
        .order_by()
        .values_list("minute", "job_count", "job_ids_sha256")
    )
    return {minute.astimezone(UTC): (job_count, digest) for minute, job_count, digest in rows}


def mismatched_minutes(controller: MinuteAggregate, local: MinuteAggregate) -> list[datetime]:
    """Return the minutes that differ or exist on one side only."""
    return sorted(minute for minute in controller.keys() | local.keys() if controller.get(minute) != local.get(minute))


def _minute(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(second=0, microsecond=0)


def controller_job_minutes(
    db_connection: Any, since: datetime, until: datetime, minutes: list[datetime]
) -> dict[int, datetime]:
    """Return ``{job_id: finish minute}`` of the Controller jobs finished in the given minutes."""
    query, params = get_job_ids_for_minutes_query(since, until, DASHBOARD_JOB_STATUSES, minutes)
    return {int(job_id): _minute(finished) for job_id, finished in _controller_rows(db_connection, query, params)}


def local_job_minutes(since: datetime, until: datetime, minutes: Iterable[datetime]) -> dict[int, datetime]:
    """Return ``{job_id: finish minute}`` of the stored jobs finished in the given minutes."""
    rows = (
        _local_jobs(since, until)
        .annotate(minute=TruncMinute("finished", tzinfo=UTC))
        .filter(minute__in=list(minutes))
        .values_list("job_id", "minute")
    )
    return {job_id: _minute(minute) for job_id, minute in rows}


def compare_jobs(controller: dict[int, datetime], local: dict[int, datetime]) -> tuple[list[int], list[int]]:
    """
    Return ``(missing, extra)`` job IDs.

    Missing: not stored, or stored with another finish minute (storing it again fixes it). Extra: stored but not
    on the Controller for these minutes (deleted there, or finished on another day).
    """
    missing = sorted(job_id for job_id, minute in controller.items() if local.get(job_id) != minute)
    extra = sorted(local.keys() - controller.keys())
    return missing, extra


def _store_jobs(db_connection: Any, page: Any) -> tuple[int, list[int]]:
    """
    Store a page of Controller jobs and return ``(stored, failed_job_ids)``.

    ``_store_dashboard_page`` rolls back the whole page if a job fails, so the page is stored again without the
    jobs that raised. If the page failed without a single job raising (e.g. model lookup), it is not retried.
    """
    failed: list[int] = []
    while not page.empty:
        stats = _store_dashboard_page(db_connection, page, TASK_NAME)
        if not stats.failed:
            return stats.processed, failed
        remaining = page[~page["id"].isin(stats.raised)]
        if len(remaining) == len(page):
            return 0, failed + stats.failed
        failed.extend(stats.raised)
        page = remaining
    return 0, failed


def repair_jobs(db_connection: Any, job_ids: list[int]) -> Iterator[tuple[int, list[int]]]:
    """
    Fetch the jobs from the Controller by ID and upsert them with their host summaries and labels.

    Yields ``(repaired, failed_job_ids)`` per committed batch. Jobs no longer on the Controller are skipped.
    """
    for batch in _batches(job_ids):
        page = unified_jobs_dashboard(db=db_connection, job_ids=batch).gather()
        if page is None or page.empty:
            continue
        yield _store_jobs(db_connection, page)


def controller_host_summary_counts(db_connection: Any, since: datetime, until: datetime) -> dict[int, int]:
    """Return ``{job_id: host_summary_count}`` of the Controller jobs finished in the window."""
    query, params = get_job_host_summary_counts_query(since, until, DASHBOARD_JOB_STATUSES)
    return {int(job_id): int(count) for job_id, count in _controller_rows(db_connection, query, params)}


def local_host_summary_counts(since: datetime, until: datetime) -> dict[int, int]:
    """Return ``{job_id: host_summary_count}`` of the stored jobs finished in the window."""
    rows = (
        JobHostSummary.objects.filter(
            job_data__finished__gte=since,
            job_data__finished__lt=until,
            job_data__status__in=DASHBOARD_JOB_STATUSES,
        )
        .values("job_data__job_id")
        .annotate(count=Count("id"))
        .order_by()
        .values_list("job_data__job_id", "count")
    )
    return dict(rows)


def mismatched_count_jobs(controller: dict[int, int], local: dict[int, int]) -> list[int]:
    """Return the jobs whose local count differs; only jobs with rows on the Controller are compared."""
    return sorted(job_id for job_id, count in controller.items() if local.get(job_id, 0) != count)


def repair_host_summaries(db_connection: Any, job_ids: list[int], day: date) -> Iterator[tuple[int, int]]:
    """Re-sync all host summaries of the stored jobs among *job_ids*. Yields ``(repaired, failed)`` per batch."""
    for batch in _batches(sorted(job_ids)):
        stored = sorted(JobData.objects.filter(job_id__in=batch).values_list("job_id", flat=True))
        if not stored:
            continue
        rows = [
            {"job_remote_id": job_id, **summary}
            for job_id, summaries in _fetch_host_summaries(db_connection, stored).items()
            for summary in summaries
        ]
        if not rows:
            continue
        result = sync_dashboard_host_summaries(
            raw_host_summaries=rows, hour_timestamp=day.isoformat(), save_telemetry=False
        )
        yield result.get("job_count", 0), result.get("failed", 0)


def controller_label_counts(db_connection: Any, since: datetime, until: datetime) -> dict[int, int]:
    """Return ``{job_id: label_count}`` of the Controller jobs finished in the window."""
    query, params = get_job_label_counts_query(since, until, DASHBOARD_JOB_STATUSES)
    return {int(job_id): int(count) for job_id, count in _controller_rows(db_connection, query, params)}


def local_label_counts(since: datetime, until: datetime) -> dict[int, int]:
    """Return ``{job_id: label_count}`` of the stored jobs finished in the window."""
    rows = (
        JobLabel.objects.filter(
            job_data__finished__gte=since,
            job_data__finished__lt=until,
            job_data__status__in=DASHBOARD_JOB_STATUSES,
        )
        .values("job_data__job_id")
        .annotate(count=Count("id"))
        .order_by()
        .values_list("job_data__job_id", "count")
    )
    return dict(rows)


def _fetch_labels(db_connection: Any, job_ids: list[int]) -> dict[int, list[int]]:
    query, params = get_job_labels_for_ids_query(job_ids)
    labels: dict[int, list[int]] = {}
    for job_id, label_id in _controller_rows(db_connection, query, params):
        labels.setdefault(int(job_id), []).append(int(label_id))
    return labels


def repair_labels(db_connection: Any, job_ids: list[int]) -> Iterator[tuple[int, int]]:
    """
    Re-sync the labels of the stored jobs among *job_ids*, one transaction per job. Yields ``(repaired, failed)``.

    Duplicate local rows (JobLabel has no unique constraint) are removed too, otherwise the count never matches.
    """
    for batch in _batches(sorted(job_ids)):
        stored = {job.job_id: job for job in JobData.objects.filter(job_id__in=batch)}
        if not stored:
            continue
        labels = _fetch_labels(db_connection, sorted(stored))
        existing: dict[int, dict] = {}
        duplicates: dict[int, list[int]] = {}
        for label in JobLabel.objects.filter(job_data__job_id__in=stored).select_related("job_data").order_by("pk"):
            job_labels = existing.setdefault(label.job_data.job_id, {})
            if label.label_id in job_labels:
                duplicates.setdefault(label.job_data.job_id, []).append(label.pk)
            else:
                job_labels[label.label_id] = label
        repaired = failed = 0
        for job_id in sorted(stored):
            try:
                with transaction.atomic():
                    if duplicates.get(job_id):
                        JobLabel.objects.filter(pk__in=duplicates[job_id]).delete()
                    JobData._sync_labels(stored[job_id], labels.get(job_id, []), existing.get(job_id, {}))
                repaired += 1
            except Exception:
                logger.exception("%s: error syncing labels of job %s", TASK_NAME, job_id)
                failed += 1
        yield repaired, failed


def unfinished_hook_tasks(day: date) -> int:
    """Return the number of hourly hook tasks of *day* that are pending, running or failed with retries left."""
    from apps.tasks.models import Task  # circular import

    names = Q()
    for prefix in HOOK_TASK_PREFIXES:
        names |= Q(name__startswith=f"{prefix}{day.isoformat()}T")
    unfinished = Q(status__in=_UNFINISHED_TASK_STATUSES) | Q(status="failed", attempts__lt=F("max_attempts"))
    return Task.objects.filter(names).filter(unfinished).count()


def _reconcile_jobs(db_connection: Any, report: ReconcileReport, since: datetime, until: datetime) -> None:
    controller = controller_minute_aggregate(db_connection, since, until)
    local = local_minute_aggregate(since, until)
    report.controller_job_count = sum(count for count, _ in controller.values())
    report.local_job_count = sum(count for count, _ in local.values())

    minutes = mismatched_minutes(controller, local)
    report.mismatched_minutes = len(minutes)
    if not minutes:
        return

    missing, extra = compare_jobs(
        controller_job_minutes(db_connection, since, until, minutes), local_job_minutes(since, until, minutes)
    )
    report.missing_jobs = len(missing)
    report.extra_local_job_count = len(extra)
    report.extra_local_jobs = extra[:REPORTED_JOB_IDS]
    if extra:
        logger.warning(
            "%s: %s stored job(s) of %s not found on the Controller for that day, left as they are. First IDs: %s",
            TASK_NAME,
            len(extra),
            report.day,
            report.extra_local_jobs,
        )
    # Counted per batch: batches are committed one by one, so a later error must not hide earlier repairs.
    failed: list[int] = []
    for repaired, batch_failed in repair_jobs(db_connection, missing):
        report.repaired_jobs += repaired
        failed = sorted(failed + batch_failed)
        report.failed_job_count = len(failed)
        report.failed_jobs = failed[:REPORTED_JOB_IDS]


def _reconcile_host_summaries(db_connection: Any, report: ReconcileReport, since: datetime, until: datetime) -> None:
    controller = controller_host_summary_counts(db_connection, since, until)
    local = local_host_summary_counts(since, until)
    job_ids = mismatched_count_jobs(controller, local)
    report.mismatched_host_summary_jobs = len(job_ids)
    for repaired, failed in repair_host_summaries(db_connection, job_ids, date.fromisoformat(report.day)):
        report.repaired_host_summary_jobs += repaired
        report.failed_host_summary_jobs += failed


def _reconcile_labels(db_connection: Any, report: ReconcileReport, since: datetime, until: datetime) -> None:
    job_ids = mismatched_count_jobs(
        controller_label_counts(db_connection, since, until), local_label_counts(since, until)
    )
    report.mismatched_label_jobs = len(job_ids)
    for repaired, failed in repair_labels(db_connection, job_ids):
        report.repaired_label_jobs += repaired
        report.failed_label_jobs += failed


def _skip_reason(day: date, until: datetime) -> tuple[str | None, bool]:
    """
    Return why the day can't be reconciled now (or None) and whether to retry.

    While hooks of the day may still be running, retry the same day: the next scheduled run checks the next day.
    """
    from apps.tasks.task_groups import get_feature_enabled_from_db  # circular import

    # Checked here as well because manually created tasks have no _feature_flag.
    if not get_feature_enabled_from_db("DASHBOARD_COLLECTION"):
        return "DASHBOARD_COLLECTION is disabled", False
    if _utc_now() < until + HOOK_CREATION_GRACE:
        return f"hourly dashboard sync tasks for the last hour of {day.isoformat()} may not exist yet", True
    pending = unfinished_hook_tasks(day)
    if pending:
        return f"{pending} hourly dashboard sync task(s) for {day.isoformat()} are not finished yet", True
    return None, False


def _run(report: ReconcileReport) -> str | None:
    """Reconcile the day of *report* and return an error message, or None."""
    day = date.fromisoformat(report.day)
    since, until = day_window(day)
    try:
        report.skip_reason, retry = _skip_reason(day, until)
        if report.skip_reason:
            report.reconcile_status = SKIPPED
            return f"Reconciliation of {report.day} skipped: {report.skip_reason}; retrying later" if retry else None
        db_connection = get_db_connection("awx")
        _reconcile_jobs(db_connection, report, since, until)
        _reconcile_host_summaries(db_connection, report, since, until)
        _reconcile_labels(db_connection, report, since, until)
    except Exception as e:
        logger.exception("%s: reconciliation of %s failed", TASK_NAME, report.day)
        report.reconcile_status = FAILED
        return f"Reconciliation of {report.day} failed: {e}"

    failed = report.failed_job_count + report.failed_host_summary_jobs + report.failed_label_jobs
    if failed:
        report.reconcile_status = FAILED
        return f"Failed to repair {failed} job(s) of {report.day}; rerun the task to retry them"
    return None


def daily_reconcile_dashboard_data(**kwargs: Any) -> dict[str, Any]:
    """
    Check one UTC day of dashboard data against the Controller and repair missing jobs, host summaries and labels.

    Runs daily for the previous UTC day; the scheduler pins ``date`` so retries check the same day.

    Result ``reconcile_status``:

    - ``completed``: the day matched or the gaps were repaired;
    - ``skipped``: another run of the day holds the lock or ``DASHBOARD_COLLECTION`` is disabled. When hooks of
      the day may still be running it is also ``skipped``, but returned as an error so the task is retried;
    - ``failed``: Controller error or a failed repair; returned as an error so the task is retried.

    Args:
        **kwargs: task_data with optional ``date`` (``YYYY-MM-DD``, before the current UTC day).

    Returns:
        dict: task result with the ``ReconcileReport`` fields.
    """
    started_at = time.monotonic()
    try:
        day = parse_day(kwargs.get("date"))
    except ValueError as e:
        _save_telemetry_details(TASK_NAME, False, (time.monotonic() - started_at) * 1000, 0, None, None)
        return create_task_result("error", error=f"Invalid reconciliation parameters: {e}")

    report = ReconcileReport(day=day.isoformat())
    log_task_execution(task_name=TASK_NAME, operation="processing", details=f"Reconciling dashboard data of {day}")

    try:
        with lock(f"{TASK_NAME}_{report.day}", wait=False, db=connection) as acquired:
            if acquired:
                error = _run(report)
            else:
                error = None
                report.reconcile_status = SKIPPED
                report.skip_reason = f"another {TASK_NAME} run of {report.day} is in progress"
    except Exception as e:
        logger.exception("%s: reconciliation of %s failed", TASK_NAME, report.day)
        report.reconcile_status = FAILED
        error = f"Reconciliation of {report.day} failed: {e}"

    _save_telemetry_details(
        task_name=TASK_NAME,
        success=report.reconcile_status != FAILED,
        collection_duration_ms=(time.monotonic() - started_at) * 1000,
        number_of_records_processed=report.repaired_jobs
        + report.repaired_host_summary_jobs
        + report.repaired_label_jobs,
        database_query_time_ms=None,
        cache_hit_rate=None,
    )
    details = (
        f"{report.reconcile_status} for {report.day}: Controller {report.controller_job_count} / local "
        f"{report.local_job_count} jobs, {report.mismatched_minutes} mismatched minute(s), "
        f"{report.repaired_jobs}/{report.missing_jobs} missing job(s) repaired, "
        f"{report.extra_local_job_count} extra local job(s), "
        f"{report.repaired_host_summary_jobs}/{report.mismatched_host_summary_jobs} host summary job(s) repaired, "
        f"{report.repaired_label_jobs}/{report.mismatched_label_jobs} label job(s) repaired"
    )
    if report.skip_reason:
        details += f" (skipped: {report.skip_reason})"
    if error:
        log_task_execution(task_name=TASK_NAME, operation="failed", details=f"{details}: {error}", level="warning")
        return create_task_result("error", data=report.to_data(), error=error)
    log_task_execution(task_name=TASK_NAME, operation="completed", details=details)
    return create_task_result("success", data=report.to_data())
