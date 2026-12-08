"""Tests for the daily dashboard data reconciliation (daily_reconcile_dashboard_data)."""

from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from django.db import connection
from django.utils import timezone
from metrics_utility.library.collectors.dashboard import job_ids_digest

from apps.dashboard_reports import reconcile
from apps.dashboard_reports import tasks as reconcile_tasks
from apps.dashboard_reports.models import DashboardTelemetry, JobData, JobHostSummary, JobLabel
from apps.dashboard_reports.reconcile import (
    ReconcileReport,
    compare_jobs,
    controller_host_summary_counts,
    controller_job_minutes,
    controller_label_counts,
    controller_minute_aggregate,
    daily_reconcile_dashboard_data,
    day_window,
    local_host_summary_counts,
    local_label_counts,
    local_minute_aggregate,
    mismatched_count_jobs,
    mismatched_minutes,
    parse_day,
    previous_utc_day,
    unfinished_hook_tasks,
)
from apps.tasks.collectors.collect_hourly_metrics import (
    _build_host_summary_task_chunks,
    _schedule_dashboard_sync_tasks,
)
from apps.tasks.cron_scheduler import _inject_dispatch_timestamps
from apps.tasks.models import Task, TaskExecution
from apps.tasks.task_groups import DASHBOARD_COLLECTION_GROUP
from apps.tasks.tasks import TASK_FUNCTIONS, TASK_METADATA
from apps.tasks.tasks_system import _pin_day, _schedule_retry, compute_retry_delay, execute_claimed

DAY = date(2024, 3, 1)
SINCE, UNTIL = day_window(DAY)


def at(hour: int, minute: int = 0, second: int = 0) -> datetime:
    """Return a time of DAY (UTC)."""
    return SINCE + timedelta(hours=hour, minutes=minute, seconds=second)


class FakeController:
    """In-memory Controller: jobs, host summaries and labels, answering the reconciliation queries."""

    def __init__(self):
        self.jobs: dict[int, dict] = {}
        self.summaries: dict[int, list[dict]] = {}
        self.labels: dict[int, list[int]] = {}
        self.fetched_job_ids: list[list[int]] = []

    def add_job(
        self,
        job_id: int,
        finished: datetime,
        status: str = "successful",
        hosts: int = 0,
        labels: tuple[int, ...] = (),
        **extra,
    ):
        self.jobs[job_id] = {"id": job_id, "finished": finished, "status": status, **extra}
        self.labels[job_id] = list(labels)
        self.summaries[job_id] = [
            {"id": job_id * 1000 + n, "host_id": n, "host_name": f"host{n}"} for n in range(1, hosts + 1)
        ]

    def _day_jobs(self, since, until):
        return [
            job
            for job in self.jobs.values()
            if since <= job["finished"] < until and job["status"] in ("failed", "successful")
        ]

    def minute_aggregate(self, _db, since, until):
        ids_by_minute: dict[datetime, list[int]] = {}
        for job in self._day_jobs(since, until):
            ids_by_minute.setdefault(job["finished"].replace(second=0, microsecond=0), []).append(job["id"])
        return {minute: (len(ids), job_ids_digest(ids)) for minute, ids in ids_by_minute.items()}

    def job_minutes(self, _db, since, until, minutes):
        minutes = set(minutes)
        return {
            job["id"]: minute
            for job in self._day_jobs(since, until)
            if (minute := job["finished"].replace(second=0, microsecond=0)) in minutes
        }

    def host_summary_counts(self, _db, since, until):
        return {
            job["id"]: len(self.summaries[job["id"]])
            for job in self._day_jobs(since, until)
            if self.summaries[job["id"]]
        }

    def label_counts(self, _db, since, until):
        return {
            job["id"]: len(self.labels[job["id"]]) for job in self._day_jobs(since, until) if self.labels[job["id"]]
        }

    def fetch_labels(self, _db, job_ids):
        return {job_id: list(self.labels[job_id]) for job_id in job_ids if self.labels.get(job_id)}

    def fetch_host_summaries(self, _db, job_ids):
        return {job_id: list(self.summaries[job_id]) for job_id in job_ids if self.summaries.get(job_id)}

    def unified_jobs_dashboard(self, *, db=None, job_ids=None):
        self.fetched_job_ids.append(list(job_ids))
        rows = [self._row(self.jobs[job_id]) for job_id in job_ids if job_id in self.jobs]
        collector = MagicMock()
        collector.gather.return_value = pd.DataFrame(rows)
        return collector

    def _row(self, job):
        return {
            "id": job["id"],
            "name": f"job {job['id']}",
            "model": job.get("model", "job"),
            "unified_job_template_id": 7,
            "organization_id": 1,
            "organization_name": "Org",
            "started": job["finished"] - timedelta(seconds=10),
            "finished": job["finished"],
            "status": job["status"],
            "launch_type": job.get("launch_type", "manual"),
            "elapsed": 10.0,
            "launched_by_id": None,
            "launched_by_username": None,
            "project_id": None,
            "project_name": None,
            "created": job["finished"] - timedelta(seconds=20),
            "modified": job["finished"],
            "label_ids": ",".join(map(str, self.labels[job["id"]])) or None,
            "num_hosts": len(self.summaries[job["id"]]),
        }


@pytest.fixture
def controller():
    """Patch every Controller access of the reconciliation with a FakeController."""
    fake = FakeController()
    with (
        patch.object(reconcile, "controller_minute_aggregate", side_effect=fake.minute_aggregate),
        patch.object(reconcile, "controller_job_minutes", side_effect=fake.job_minutes),
        patch.object(reconcile, "controller_host_summary_counts", side_effect=fake.host_summary_counts),
        patch.object(reconcile, "controller_label_counts", side_effect=fake.label_counts),
        patch.object(reconcile, "_fetch_labels", side_effect=fake.fetch_labels),
        patch.object(reconcile, "unified_jobs_dashboard", side_effect=fake.unified_jobs_dashboard),
        patch.object(reconcile, "_fetch_host_summaries", side_effect=fake.fetch_host_summaries),
        patch("apps.dashboard_reports.tasks._fetch_host_summaries", side_effect=fake.fetch_host_summaries),
        patch.object(reconcile, "get_db_connection"),
        patch("apps.dashboard_reports.tasks.get_db_connection"),
        patch("apps.tasks.task_groups.get_feature_enabled_from_db", return_value=True),
    ):
        yield fake


def store(
    job_id: int, finished: datetime, hosts: int = 0, status: str = "successful", labels: tuple[int, ...] = ()
) -> JobData:
    """Store a dashboard job locally with *hosts* host summaries (IDs as in FakeController) and *labels*."""
    job = JobData.objects.create(
        job_id=job_id,
        template_name=f"job {job_id}",
        status=status,
        started=finished - timedelta(seconds=10),
        finished=finished,
        elapsed=Decimal("10.0"),
        job_type="job",
        launch_type="manual",
    )
    for n in range(1, hosts + 1):
        JobHostSummary.objects.create(job_data=job, host_summary_id=job_id * 1000 + n, host_id=n, host_name=f"host{n}")
    for label_id in labels:
        JobLabel.objects.create(job_data=job, label_id=label_id)
    return job


def in_sync(
    fake: FakeController, job_id: int, finished: datetime, hosts: int = 0, labels: tuple[int, ...] = (), **extra
) -> None:
    """Add a job to the Controller and store it locally."""
    fake.add_job(job_id, finished, hosts=hosts, labels=labels, **extra)
    store(job_id, finished, hosts=hosts, labels=labels)


def job_labels(job_id: int) -> list[int]:
    return sorted(JobLabel.objects.filter(job_data__job_id=job_id).values_list("label_id", flat=True))


def run(**kwargs):
    return daily_reconcile_dashboard_data(date=DAY.isoformat(), **kwargs)


@pytest.mark.unit
class TestDayHelpers:
    def test_previous_utc_day(self):
        assert previous_utc_day(datetime(2024, 3, 2, 0, 30, tzinfo=UTC)) == date(2024, 3, 1)

    def test_day_window_is_utc_midnight_to_midnight(self):
        assert day_window(DAY) == (datetime(2024, 3, 1, tzinfo=UTC), datetime(2024, 3, 2, tzinfo=UTC))

    def test_parse_day_defaults_to_previous_utc_day(self):
        assert parse_day(None) == previous_utc_day()

    def test_parse_day_accepts_iso_string_and_date(self):
        assert parse_day(" 2024-03-01 ") == DAY
        assert parse_day(DAY) == DAY

    @pytest.mark.parametrize("value", ["2024-13-01", "yesterday", 20240301, datetime(2024, 3, 1, tzinfo=UTC)])
    def test_parse_day_rejects_invalid_values(self, value):
        with pytest.raises(ValueError, match="YYYY-MM-DD"):
            parse_day(value)

    def test_parse_day_rejects_current_and_future_days(self):
        today = datetime.now(UTC).date()
        for day in (today, today + timedelta(days=1)):
            with pytest.raises(ValueError, match="before the current UTC day"):
                parse_day(day.isoformat())


@pytest.mark.unit
class TestComparison:
    def test_mismatched_minutes_include_one_sided_and_differing_minutes(self):
        controller = {at(1): (2, "a"), at(2): (1, "b"), at(3): (1, "c")}
        local = {at(1): (2, "a"), at(2): (1, "x"), at(4): (1, "d")}
        assert mismatched_minutes(controller, local) == [at(2), at(3), at(4)]

    def test_digest_detects_a_missing_and_an_extra_job_with_equal_count(self):
        assert mismatched_minutes({at(1): (2, "a")}, {at(1): (2, "b")}) == [at(1)]

    def test_compare_jobs(self):
        controller = {1: at(1), 2: at(1), 3: at(2)}
        local = {1: at(1), 3: at(5), 4: at(1)}
        assert compare_jobs(controller, local) == ([2, 3], [4])

    def test_count_mismatches_only_consider_controller_jobs(self):
        assert mismatched_count_jobs({1: 2, 2: 3, 3: 1}, {1: 2, 2: 1, 4: 5}) == [2, 3]


def fake_connection(rows):
    """Return a Controller connection mock whose cursor returns *rows*."""
    connection = MagicMock()
    cursor = connection.cursor.return_value.__enter__.return_value
    cursor.fetchall.return_value = rows
    return connection, cursor


@pytest.mark.unit
class TestControllerQueries:
    """The Controller helpers run the metrics-utility queries and normalize the rows."""

    def test_minute_aggregate_normalizes_minutes_to_utc(self):
        cet = datetime(2024, 3, 1, 2, 5, tzinfo=UTC).astimezone(tz=None)
        connection, cursor = fake_connection([(cet, 2, "abc")])

        assert controller_minute_aggregate(connection, SINCE, UNTIL) == {at(2, 5): (2, "abc")}
        query, params = cursor.execute.call_args.args
        assert "date_trunc('minute', uj.finished" in query
        assert params == [SINCE, UNTIL, ["failed", "successful"]]

    def test_job_minutes(self):
        connection, cursor = fake_connection([(5, at(1, 0, 7)), (8, at(1, 0, 59))])

        assert controller_job_minutes(connection, SINCE, UNTIL, [at(1)]) == {5: at(1), 8: at(1)}
        assert cursor.execute.call_args.args[1][-1] == [at(1)]

    def test_host_summary_counts(self):
        connection, _ = fake_connection([(5, 3), (8, 1)])
        assert controller_host_summary_counts(connection, SINCE, UNTIL) == {5: 3, 8: 1}

    def test_label_counts(self):
        connection, cursor = fake_connection([(5, 2)])

        assert controller_label_counts(connection, SINCE, UNTIL) == {5: 2}
        assert "FROM main_unifiedjob_labels l" in cursor.execute.call_args.args[0]

    def test_fetch_labels_groups_by_job(self):
        connection, cursor = fake_connection([(5, 1), (5, 3), (8, 2)])

        assert reconcile._fetch_labels(connection, [5, 8]) == {5: [1, 3], 8: [2]}
        assert cursor.execute.call_args.args[1] == [[5, 8]]


@pytest.mark.unit
@pytest.mark.django_db
class TestLocalAggregates:
    def test_local_minute_aggregate_uses_day_window_and_dashboard_statuses(self):
        store(1, at(0, 0, 5))
        store(2, at(0, 0, 59), status="failed")
        store(3, at(23, 59, 59))
        store(4, at(23, 59, 59) + timedelta(seconds=1))  # next day
        store(5, SINCE - timedelta(seconds=1))  # previous day
        store(6, at(5), status="canceled")

        assert local_minute_aggregate(SINCE, UNTIL) == {
            at(0): (2, job_ids_digest([1, 2])),
            at(23, 59): (1, job_ids_digest([3])),
        }

    def test_local_digest_matches_metrics_utility(self):
        """The database computes the same digest as job_ids_digest: IDs sorted numerically, not as text."""
        for job_id in (100, 9, 23):
            store(job_id, at(4, 0, job_id % 60))

        assert local_minute_aggregate(SINCE, UNTIL) == {at(4): (3, job_ids_digest([9, 23, 100]))}

    def test_local_host_summary_counts(self):
        store(1, at(1), hosts=2)
        store(2, at(2))
        store(3, UNTIL, hosts=1)  # next day
        assert local_host_summary_counts(SINCE, UNTIL) == {1: 2}

    def test_local_label_counts(self):
        store(1, at(1), labels=(1, 2))
        store(2, at(2))
        store(3, UNTIL, labels=(1,))  # next day
        store(4, at(3), status="canceled", labels=(1,))
        assert local_label_counts(SINCE, UNTIL) == {1: 2}


@pytest.mark.unit
@pytest.mark.django_db
class TestDailyReconcile:
    def test_complete_day_is_a_no_op(self, controller):
        in_sync(controller, 1, at(0, 1), hosts=2)
        in_sync(controller, 2, at(13, 30))
        modified = dict(JobData.objects.values_list("job_id", "modified"))

        result = run()

        assert result["status"] == "success"
        assert result["reconcile_status"] == "completed"
        assert (result["controller_job_count"], result["local_job_count"]) == (2, 2)
        assert (result["mismatched_minutes"], result["missing_jobs"], result["mismatched_host_summary_jobs"]) == (
            0,
            0,
            0,
        )
        assert controller.fetched_job_ids == []
        assert dict(JobData.objects.values_list("job_id", "modified")) == modified

    def test_missing_hour_is_repaired_with_host_summaries(self, controller):
        in_sync(controller, 1, at(9, 59))
        for job_id, minute in ((10, 0), (11, 15), (12, 59)):
            controller.add_job(job_id, at(10, minute, 30), hosts=2)
        in_sync(controller, 20, at(11))

        result = run()

        assert result["reconcile_status"] == "completed"
        assert (result["controller_job_count"], result["local_job_count"]) == (5, 2)
        assert (result["mismatched_minutes"], result["missing_jobs"], result["repaired_jobs"]) == (3, 3, 3)
        assert controller.fetched_job_ids == [[10, 11, 12]]
        assert set(JobData.objects.values_list("job_id", flat=True)) == {1, 10, 11, 12, 20}
        assert JobHostSummary.objects.filter(job_data__job_id__in=[10, 11, 12]).count() == 6
        assert result["mismatched_host_summary_jobs"] == 0

    def test_single_missing_job(self, controller):
        in_sync(controller, 1, at(8, 0, 10))
        controller.add_job(2, at(8, 0, 40))

        result = run()

        assert (result["mismatched_minutes"], result["missing_jobs"], result["repaired_jobs"]) == (1, 1, 1)
        assert controller.fetched_job_ids == [[2]]
        assert JobData.objects.filter(job_id=2).exists()

    def test_sync_and_workflow_jobs_are_reconciled(self, controller):
        controller.add_job(1, at(4), launch_type="sync", model="projectupdate")
        controller.add_job(2, at(4), launch_type="workflow", model="workflowjob")

        result = run()

        assert result["repaired_jobs"] == 2
        assert dict(JobData.objects.values_list("job_id", "launch_type")) == {1: "sync", 2: "workflow"}

    def test_missing_and_extra_job_in_same_minute(self, controller):
        """Count matches, the digest does not: the missing job is repaired, the extra one is only reported."""
        in_sync(controller, 1, at(6, 30, 1))
        controller.add_job(3, at(6, 30, 2))
        store(2, at(6, 30, 3))  # deleted on the Controller

        result = run()

        assert (result["controller_job_count"], result["local_job_count"]) == (2, 2)
        assert (result["mismatched_minutes"], result["missing_jobs"], result["repaired_jobs"]) == (1, 1, 1)
        assert (result["extra_local_job_count"], result["extra_local_jobs"]) == (1, [2])
        assert set(JobData.objects.values_list("job_id", flat=True)) == {1, 2, 3}

    def test_extra_local_job_ids_are_capped_and_counted_in_full(self, controller):
        for job_id in range(1, 6):
            store(job_id, at(job_id))

        with patch.object(reconcile, "REPORTED_JOB_IDS", 3):
            result = run()

        assert (result["extra_local_job_count"], result["extra_local_jobs"]) == (5, [1, 2, 3])
        assert JobData.objects.count() == 5

    def test_missing_and_extra_jobs_with_equal_count_and_id_sum(self, controller):
        """Local {4, 6} vs Controller {3, 7}: same count and ID sum."""
        controller.add_job(3, at(9, 1, 1))
        controller.add_job(7, at(9, 1, 2))
        store(4, at(9, 1, 3))
        store(6, at(9, 1, 4))

        result = run()

        assert (result["mismatched_minutes"], result["missing_jobs"], result["repaired_jobs"]) == (1, 2, 2)
        assert (result["extra_local_job_count"], result["extra_local_jobs"]) == (2, [4, 6])

    def test_job_with_outdated_finish_time_is_moved_not_reported_extra(self, controller):
        controller.add_job(1, at(7, 5))
        store(1, at(7, 1))

        result = run()

        assert (result["missing_jobs"], result["repaired_jobs"], result["extra_local_jobs"]) == (1, 1, [])
        assert JobData.objects.get(job_id=1).finished == at(7, 5)

    def test_job_stored_on_the_previous_day_is_moved(self, controller):
        controller.add_job(1, at(5))
        store(1, SINCE - timedelta(hours=1))

        result = run()

        assert (result["missing_jobs"], result["repaired_jobs"], result["extra_local_job_count"]) == (1, 1, 0)
        assert JobData.objects.get(job_id=1).finished == at(5)

    def test_job_with_skipped_host_summaries(self, controller):
        """The XX:05-XX:10 race: the job is stored but its host summaries were skipped."""
        controller.add_job(1, at(12), hosts=3)
        store(1, at(12), hosts=1)
        in_sync(controller, 2, at(12), hosts=2)

        result = run()

        assert (result["mismatched_minutes"], result["missing_jobs"]) == (0, 0)
        assert (result["mismatched_host_summary_jobs"], result["repaired_host_summary_jobs"]) == (1, 1)
        assert sorted(JobHostSummary.objects.filter(job_data__job_id=1).values_list("host_summary_id", flat=True)) == [
            1001,
            1002,
            1003,
        ]

    def test_stale_local_host_summaries_are_replaced(self, controller):
        controller.add_job(1, at(12), hosts=1)
        job = store(1, at(12), hosts=1)
        JobHostSummary.objects.create(job_data=job, host_summary_id=99, host_id=9, host_name="gone")

        result = run()

        assert result["repaired_host_summary_jobs"] == 1
        assert list(JobHostSummary.objects.filter(job_data=job).values_list("host_summary_id", flat=True)) == [1001]

    def test_repeated_run_does_nothing(self, controller):
        in_sync(controller, 1, at(1))
        controller.add_job(2, at(2), hosts=1)
        controller.add_job(3, at(3), hosts=2)
        store(3, at(3))

        first = run()
        modified = dict(JobData.objects.values_list("job_id", "modified"))
        second = run()

        assert (first["repaired_jobs"], first["repaired_host_summary_jobs"]) == (1, 1)
        assert second["reconcile_status"] == "completed"
        assert (second["mismatched_minutes"], second["missing_jobs"], second["mismatched_host_summary_jobs"]) == (
            0,
            0,
            0,
        )
        assert dict(JobData.objects.values_list("job_id", "modified")) == modified

    def test_window_is_the_requested_day_only(self, controller):
        """Jobs of other days are neither compared nor repaired."""
        controller.add_job(1, SINCE - timedelta(seconds=1))
        controller.add_job(2, UNTIL)
        in_sync(controller, 3, at(0))

        result = run()

        assert (result["controller_job_count"], result["mismatched_minutes"]) == (1, 0)
        assert not JobData.objects.filter(job_id__in=[1, 2]).exists()

    def test_defaults_to_previous_utc_day(self, controller):
        with patch.object(reconcile, "day_window", wraps=day_window) as window:
            result = daily_reconcile_dashboard_data()

        assert result["day"] == previous_utc_day().isoformat()
        window.assert_called_once_with(previous_utc_day())

    def test_invalid_date_is_an_error(self, controller):
        result = daily_reconcile_dashboard_data(date="not-a-day")

        assert result["status"] == "error"
        assert "YYYY-MM-DD" in result["error"]
        assert DashboardTelemetry.objects.get(task_name="daily_reconcile_dashboard_data").success is False

    def test_lock_held_is_skipped(self, controller):
        controller.add_job(1, at(1))

        @contextmanager
        def held(*_args, **_kwargs):
            yield False

        with patch.object(reconcile, "lock", held):
            result = run()

        assert result["status"] == "success"
        assert result["reconcile_status"] == "skipped"
        assert "in progress" in result["skip_reason"]
        assert not JobData.objects.exists()

    def test_lock_is_keyed_by_day(self, controller):
        keys = []

        @contextmanager
        def recording(key, *_args, **_kwargs):
            keys.append(key)
            yield True

        with patch.object(reconcile, "lock", recording):
            run()
            daily_reconcile_dashboard_data(date=(DAY - timedelta(days=1)).isoformat())

        assert keys == [
            f"daily_reconcile_dashboard_data_{DAY}",
            f"daily_reconcile_dashboard_data_{DAY - timedelta(days=1)}",
        ]

    def test_lock_error_fails_with_telemetry(self, controller):
        with patch.object(reconcile, "lock", side_effect=RuntimeError("lock failed")):
            result = run()

        assert result["status"] == "error"
        assert result["reconcile_status"] == "failed"
        assert "lock failed" in result["error"]
        assert DashboardTelemetry.objects.get(task_name="daily_reconcile_dashboard_data").success is False

    def test_skip_check_error_fails_with_telemetry(self, controller):
        controller.add_job(1, at(1))

        with patch.object(reconcile, "unfinished_hook_tasks", side_effect=RuntimeError("db gone")):
            result = run()

        assert result["status"] == "error"
        assert result["reconcile_status"] == "failed"
        assert "db gone" in result["error"]
        assert not JobData.objects.exists()
        assert DashboardTelemetry.objects.get(task_name="daily_reconcile_dashboard_data").success is False

    @pytest.mark.parametrize("prefix", ["sync_dashboard_jobs_", "sync_dashboard_host_summaries_"])
    @pytest.mark.parametrize("status", ["pending", "running"])
    def test_unfinished_hook_tasks_skip_the_day_and_retry_it(self, controller, prefix, status):
        controller.add_job(1, at(1))
        hook = Task.objects.create(name=f"{prefix}{at(22).isoformat()}_0", function_name="x", status=status)

        skipped = run()
        hook.status = "completed"
        hook.save(update_fields=["status"])
        retried = run()

        assert skipped["status"] == "error"
        assert skipped["reconcile_status"] == "skipped"
        assert "1 hourly dashboard sync task(s)" in skipped["skip_reason"]
        assert "retrying later" in skipped["error"]
        assert retried["reconcile_status"] == "completed"
        assert retried["repaired_jobs"] == 1

    def test_day_is_skipped_and_retried_until_the_last_hooks_can_exist(self, controller):
        controller.add_job(1, at(1))

        with patch.object(reconcile, "_utc_now", return_value=UNTIL + timedelta(minutes=30)):
            early = run()
        with patch.object(reconcile, "_utc_now", return_value=UNTIL + timedelta(hours=1)):
            on_time = run()

        assert early["status"] == "error"
        assert early["reconcile_status"] == "skipped"
        assert "last hour" in early["skip_reason"]
        assert on_time["reconcile_status"] == "completed"
        assert on_time["repaired_jobs"] == 1

    def test_failed_hook_task_with_retries_left_skips_the_day(self, controller):
        name = f"sync_dashboard_jobs_{at(22).isoformat()}_0"
        Task.objects.create(name=name, function_name="x", status="failed", attempts=1, max_attempts=3)
        Task.objects.create(name=f"{name}_done", function_name="x", status="failed", attempts=3, max_attempts=3)

        result = run()

        assert unfinished_hook_tasks(DAY) == 1
        assert result["reconcile_status"] == "skipped"
        assert "1 hourly dashboard sync task(s)" in result["skip_reason"]

    def test_hook_tasks_created_by_the_hourly_hooks_are_counted(self, controller):
        hour = at(23)
        _schedule_dashboard_sync_tasks([{"id": 1}], hour)
        for name in _build_host_summary_task_chunks({1: [{"id": 1}]}, hour.isoformat()):
            Task.objects.create(name=name, function_name="sync_dashboard_host_summaries", status="pending")

        assert unfinished_hook_tasks(DAY) == 2
        assert unfinished_hook_tasks(DAY + timedelta(days=1)) == 0

    def test_finished_or_other_day_hook_tasks_do_not_skip(self, controller):
        controller.add_job(1, at(1))
        Task.objects.create(name=f"sync_dashboard_jobs_{at(22).isoformat()}_0", function_name="x", status="completed")
        Task.objects.create(name=f"sync_dashboard_jobs_{UNTIL.isoformat()}_0", function_name="x", status="pending")

        result = run()

        assert result["reconcile_status"] == "completed"
        assert result["repaired_jobs"] == 1

    def test_disabled_dashboard_collection_is_skipped(self, controller):
        with patch("apps.tasks.task_groups.get_feature_enabled_from_db", return_value=False):
            result = run()

        assert result["status"] == "success"
        assert result["reconcile_status"] == "skipped"
        assert result["skip_reason"] == "DASHBOARD_COLLECTION is disabled"

    def test_controller_error_fails_without_writing(self, controller):
        with patch.object(reconcile, "controller_minute_aggregate", side_effect=RuntimeError("connection refused")):
            result = run()

        assert result["status"] == "error"
        assert result["reconcile_status"] == "failed"
        assert "connection refused" in result["error"]
        assert not JobData.objects.exists()
        assert DashboardTelemetry.objects.get(task_name="daily_reconcile_dashboard_data").success is False

    def test_failed_repair_fails_and_a_rerun_repairs(self, controller):
        controller.add_job(1, at(1))
        controller.add_job(2, at(2))

        sync_jobs = reconcile_tasks._sync_jobs_atomically

        def fail_job_2(jobs):
            return [2] if any(job["id"] == 2 for job in jobs) else sync_jobs(jobs)

        with patch("apps.dashboard_reports.tasks._sync_jobs_atomically", side_effect=fail_job_2):
            failed = run()
        retried = run()

        assert failed["status"] == "error"
        assert failed["reconcile_status"] == "failed"
        assert (failed["repaired_jobs"], failed["failed_job_count"], failed["failed_jobs"]) == (1, 1, [2])
        assert retried["reconcile_status"] == "completed"
        assert (retried["missing_jobs"], retried["repaired_jobs"]) == (1, 1)

    def test_one_bad_job_does_not_block_its_batch(self, controller):
        for job_id in range(1, 8):
            controller.add_job(job_id, at(job_id))
        sync_jobs = reconcile_tasks._sync_jobs_atomically

        def fail_job_5(jobs):
            if any(job["id"] == 5 for job in jobs):
                return [5]
            return sync_jobs(jobs)

        with patch("apps.dashboard_reports.tasks._sync_jobs_atomically", side_effect=fail_job_5):
            failed = run()
        stored = sorted(JobData.objects.values_list("job_id", flat=True))
        retried = run()

        assert failed["reconcile_status"] == "failed"
        assert (failed["repaired_jobs"], failed["failed_job_count"], failed["failed_jobs"]) == (6, 1, [5])
        assert stored == [1, 2, 3, 4, 6, 7]
        assert retried["reconcile_status"] == "completed"
        assert (retried["missing_jobs"], retried["repaired_jobs"]) == (1, 1)

    def test_jobs_that_raise_are_dropped_and_the_batch_is_stored_again(self, controller):
        for job_id in range(1, 6):
            controller.add_job(job_id, at(job_id))
        sync_jobs = reconcile_tasks._sync_jobs_atomically
        calls = []

        def fail_jobs_2_and_4(jobs):
            calls.append(sorted(job["id"] for job in jobs))
            raised = [job["id"] for job in jobs if job["id"] in (2, 4)]
            return raised or sync_jobs(jobs)

        with patch("apps.dashboard_reports.tasks._sync_jobs_atomically", side_effect=fail_jobs_2_and_4):
            result = run()

        assert calls == [[1, 2, 3, 4, 5], [1, 3, 5]]
        assert (result["repaired_jobs"], result["failed_jobs"]) == (3, [2, 4])
        assert sorted(JobData.objects.values_list("job_id", flat=True)) == [1, 3, 5]

    def test_job_that_raises_on_write_is_rolled_back_and_the_others_are_stored(self, controller):
        for job_id in range(1, 5):
            controller.add_job(job_id, at(job_id), hosts=1)
        write = JobData.create_or_update_from_awx

        def fail_job_3(awx_job):
            if awx_job["id"] == 3:
                raise ValueError("bad row")
            return write(awx_job)

        with patch.object(JobData, "create_or_update_from_awx", side_effect=fail_job_3):
            result = run()

        assert (result["repaired_jobs"], result["failed_jobs"]) == (3, [3])
        assert sorted(JobData.objects.values_list("job_id", flat=True)) == [1, 2, 4]
        assert JobHostSummary.objects.count() == 3

    def test_database_error_in_one_job_does_not_affect_the_others(self, controller):
        for job_id in range(1, 6):
            controller.add_job(job_id, at(job_id), labels=(job_id,))
        sync_labels = JobData._sync_labels

        def fail_job_3(job_data, labels, existing):
            if job_data.job_id == 3:
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1/0")
            return sync_labels(job_data, labels, existing)

        with patch.object(JobData, "_sync_labels", side_effect=fail_job_3):
            result = run()

        assert (result["repaired_jobs"], result["failed_jobs"]) == (4, [3])
        assert sorted(JobData.objects.values_list("job_id", flat=True)) == [1, 2, 4, 5]

    def test_page_that_fails_as_a_whole_is_not_stored_again(self, controller):
        for job_id in range(1, 6):
            controller.add_job(job_id, at(job_id))

        with patch(
            "apps.dashboard_reports.tasks._resolve_dashboard_job_models", return_value="model lookup failed"
        ) as lookup:
            result = run()

        assert lookup.call_count == 1
        assert result["reconcile_status"] == "failed"
        assert (result["repaired_jobs"], result["failed_jobs"]) == (0, [1, 2, 3, 4, 5])
        assert not JobData.objects.exists()

    def test_failed_job_ids_are_capped_and_counted_in_full(self, controller):
        for job_id in range(1, 6):
            controller.add_job(job_id, at(job_id))

        with (
            patch.object(reconcile, "REPORTED_JOB_IDS", 3),
            patch("apps.dashboard_reports.tasks._sync_jobs_atomically", return_value=[1]),
        ):
            result = run()

        assert result["reconcile_status"] == "failed"
        assert (result["failed_job_count"], result["failed_jobs"]) == (5, [1, 2, 3])
        assert "Failed to repair 5 job(s)" in result["error"]

    def test_failed_host_summary_repair_fails(self, controller):
        controller.add_job(1, at(1), hosts=1)
        store(1, at(1))

        with patch.object(reconcile, "sync_dashboard_host_summaries", return_value={"job_count": 0, "failed": 1}):
            result = run()

        assert result["reconcile_status"] == "failed"
        assert result["failed_host_summary_jobs"] == 1

    def test_repair_is_batched(self, controller):
        for job_id in range(1, 6):
            controller.add_job(job_id, at(job_id))

        with patch.object(reconcile, "REPAIR_BATCH_SIZE", 2):
            result = run()

        assert result["repaired_jobs"] == 5
        assert controller.fetched_job_ids == [[1, 2], [3, 4], [5]]

    def test_host_summary_and_label_repair_is_batched(self, controller):
        for job_id in range(1, 6):
            controller.add_job(job_id, at(job_id), hosts=1, labels=(job_id,))
            store(job_id, at(job_id))
        controller.add_job(6, at(6), hosts=1, labels=(6,))  # missing locally and its repair fails

        with (
            patch.object(reconcile, "REPAIR_BATCH_SIZE", 2),
            patch.object(reconcile, "repair_jobs", return_value=iter([(0, [6])])),
            patch.object(reconcile, "_fetch_host_summaries", side_effect=controller.fetch_host_summaries) as summaries,
            patch.object(reconcile, "_fetch_labels", side_effect=controller.fetch_labels) as labels,
        ):
            result = run()

        batches = [[1, 2], [3, 4], [5]]
        assert [call.args[1] for call in summaries.call_args_list] == batches
        assert [call.args[1] for call in labels.call_args_list] == batches
        assert (result["mismatched_host_summary_jobs"], result["mismatched_label_jobs"]) == (6, 6)
        assert (result["repaired_host_summary_jobs"], result["repaired_label_jobs"]) == (5, 5)
        assert (result["failed_host_summary_jobs"], result["failed_label_jobs"]) == (0, 0)
        assert JobHostSummary.objects.count() == 5
        assert [job_labels(job_id) for job_id in range(1, 6)] == [[1], [2], [3], [4], [5]]

    def test_repairs_of_committed_batches_are_reported_when_a_later_batch_fails(self, controller):
        for job_id in range(1, 6):
            controller.add_job(job_id, at(job_id))
        store(9, at(9))
        fetch = controller.unified_jobs_dashboard
        calls = []

        def fail_second_batch(**kwargs):
            calls.append(kwargs["job_ids"])
            if len(calls) == 2:
                raise RuntimeError("connection lost")
            return fetch(**kwargs)

        with (
            patch.object(reconcile, "REPAIR_BATCH_SIZE", 2),
            patch.object(reconcile, "unified_jobs_dashboard", side_effect=fail_second_batch),
        ):
            result = run()

        assert result["reconcile_status"] == "failed"
        assert (result["missing_jobs"], result["repaired_jobs"]) == (5, 2)
        assert (result["extra_local_job_count"], result["extra_local_jobs"]) == (1, [9])
        assert sorted(JobData.objects.values_list("job_id", flat=True)) == [1, 2, 9]
        assert (
            DashboardTelemetry.objects.get(task_name="daily_reconcile_dashboard_data").number_of_records_processed == 2
        )

    @pytest.mark.parametrize(
        ("fetch", "field", "expected_records"),
        [("_fetch_host_summaries", "repaired_host_summary_jobs", 2), ("_fetch_labels", "repaired_label_jobs", 7)],
    )
    def test_host_summary_and_label_repairs_are_reported_when_a_later_batch_fails(
        self, controller, fetch, field, expected_records
    ):
        for job_id in range(1, 6):
            controller.add_job(job_id, at(job_id), hosts=1, labels=(job_id,))
            store(job_id, at(job_id))
        real_fetch = getattr(controller, fetch.lstrip("_"))
        calls = []

        def fail_second_batch(db, job_ids):
            calls.append(job_ids)
            if len(calls) == 2:
                raise RuntimeError("connection lost")
            return real_fetch(db, job_ids)

        with (
            patch.object(reconcile, "REPAIR_BATCH_SIZE", 2),
            patch.object(reconcile, fetch, side_effect=fail_second_batch),
        ):
            result = run()

        assert result["reconcile_status"] == "failed"
        assert result[field] == 2
        telemetry = DashboardTelemetry.objects.get(task_name="daily_reconcile_dashboard_data")
        assert telemetry.number_of_records_processed == expected_records

    def test_job_deleted_before_repair_is_neither_repaired_nor_failed(self, controller):
        controller.add_job(1, at(1))
        fetch = controller.unified_jobs_dashboard

        def deleted_meanwhile(**kwargs):
            controller.jobs.clear()
            return fetch(**kwargs)

        with patch.object(reconcile, "unified_jobs_dashboard", side_effect=deleted_meanwhile):
            result = run()

        assert result["reconcile_status"] == "completed"
        assert (result["missing_jobs"], result["repaired_jobs"], result["failed_jobs"]) == (1, 0, [])

    def test_host_summaries_deleted_before_repair_are_skipped(self, controller):
        controller.add_job(1, at(1), hosts=1)
        store(1, at(1))

        with patch.object(reconcile, "_fetch_host_summaries", return_value={}):
            result = run()

        assert result["reconcile_status"] == "completed"
        assert (result["mismatched_host_summary_jobs"], result["repaired_host_summary_jobs"]) == (1, 0)

    def test_repaired_job_gets_its_labels(self, controller):
        controller.add_job(1, at(1), labels=(4, 7))

        result = run()

        assert result["repaired_jobs"] == 1
        assert result["mismatched_label_jobs"] == 0
        assert job_labels(1) == [4, 7]

    def test_job_with_missing_labels(self, controller):
        controller.add_job(1, at(1), labels=(4, 7))
        store(1, at(1), labels=(4,))
        in_sync(controller, 2, at(1), labels=(5,))

        result = run()

        assert (result["mismatched_minutes"], result["missing_jobs"]) == (0, 0)
        assert (result["mismatched_label_jobs"], result["repaired_label_jobs"]) == (1, 1)
        assert job_labels(1) == [4, 7]
        assert job_labels(2) == [5]

    def test_stale_local_labels_are_replaced(self, controller):
        controller.add_job(1, at(1), labels=(4,))
        store(1, at(1), labels=(8, 9))

        result = run()

        assert result["repaired_label_jobs"] == 1
        assert job_labels(1) == [4]

    def test_duplicate_local_labels_are_removed_and_a_rerun_does_nothing(self, controller):
        controller.add_job(1, at(1), labels=(4, 5))
        store(1, at(1), labels=(4, 4, 5))

        repaired = run()
        rerun = run()

        assert (repaired["mismatched_label_jobs"], repaired["repaired_label_jobs"]) == (1, 1)
        assert job_labels(1) == [4, 5]
        assert (rerun["mismatched_label_jobs"], rerun["repaired_label_jobs"]) == (0, 0)

    def test_labels_of_jobs_without_controller_labels_are_left(self, controller):
        """Like host summaries, only jobs with labels on the Controller are compared."""
        controller.add_job(1, at(1))
        store(1, at(1), labels=(3,))

        result = run()

        assert result["mismatched_label_jobs"] == 0
        assert job_labels(1) == [3]

    def test_labels_are_not_repaired_for_jobs_that_are_not_stored(self, controller):
        controller.add_job(1, at(1), labels=(4,))

        with patch.object(reconcile, "repair_jobs", return_value=iter([(0, [1])])):
            result = run()

        assert result["mismatched_label_jobs"] == 1
        assert (result["repaired_label_jobs"], result["failed_label_jobs"]) == (0, 0)

    def test_failed_label_repair_fails_and_keeps_other_jobs(self, controller):
        controller.add_job(1, at(1), labels=(4,))
        controller.add_job(2, at(2), labels=(5,))
        store(1, at(1))
        store(2, at(2))
        sync_labels = JobData._sync_labels

        def fail_job_1(job_data, labels, existing):
            if job_data.job_id == 1:
                raise RuntimeError("boom")
            return sync_labels(job_data, labels, existing)

        with patch.object(JobData, "_sync_labels", side_effect=fail_job_1):
            result = run()

        assert result["reconcile_status"] == "failed"
        assert (result["repaired_label_jobs"], result["failed_label_jobs"]) == (1, 1)
        assert "Failed to repair 1 job(s)" in result["error"]
        assert (job_labels(1), job_labels(2)) == ([], [5])

    def test_telemetry_records_repaired_jobs_host_summary_jobs_and_label_jobs(self, controller):
        controller.add_job(1, at(1))
        controller.add_job(2, at(2), hosts=1)
        store(2, at(2))
        controller.add_job(3, at(3), labels=(4,))
        store(3, at(3))

        run()

        telemetry = DashboardTelemetry.objects.get(task_name="daily_reconcile_dashboard_data")
        assert telemetry.success is True
        assert telemetry.number_of_records_processed == 3


@pytest.mark.unit
class TestRegistration:
    def test_task_is_registered_with_metadata(self):
        assert TASK_FUNCTIONS["daily_reconcile_dashboard_data"] is daily_reconcile_dashboard_data
        assert TASK_METADATA["daily_reconcile_dashboard_data"]["queue"] == "dashboard"

    def test_task_is_scheduled_daily_in_dashboard_group(self):
        task = next(t for t in DASHBOARD_COLLECTION_GROUP.tasks if t["task_id"] == "daily_reconcile_dashboard_data")
        assert task["cron"] == "0 3 * * *"
        assert task["function"] == "daily_reconcile_dashboard_data"

    def test_retries_cover_the_day_before_the_next_run(self):
        task = next(t for t in DASHBOARD_COLLECTION_GROUP.tasks if t["task_id"] == "daily_reconcile_dashboard_data")
        base = task["args"]["retry_delay_seconds"]
        delays = [compute_retry_delay(base, attempt) for attempt in range(1, task["max_attempts"])]

        assert task["max_attempts"] == 6
        assert sum(delays) == 930 * 60  # 30m + 1h + 2h + 4h + 8h
        assert sum(delays) < 24 * 3600

    @pytest.mark.django_db
    def test_manual_run_without_date_pins_the_day_on_first_attempt(self):
        task = Task.objects.create(name="manual_reconcile", function_name="daily_reconcile_dashboard_data")
        first_attempt = datetime(2024, 3, 1, 23, 50, tzinfo=UTC)

        with patch.object(reconcile, "_utc_now", return_value=first_attempt):
            _pin_day(task)
        task.refresh_from_db()
        _pin_day(task)  # a retry after UTC midnight keeps the pinned day
        task.refresh_from_db()

        assert task.task_data["date"] == "2024-02-29"

    @pytest.mark.django_db
    def test_failed_scheduled_run_is_retried_after_30_minutes_for_the_same_day(self):
        config = next(t for t in DASHBOARD_COLLECTION_GROUP.tasks if t["task_id"] == "daily_reconcile_dashboard_data")
        task = Task.objects.create(
            name="daily_reconcile_dashboard_data_run",
            function_name="daily_reconcile_dashboard_data",
            task_data={**config["args"], "date": "2024-03-01"},
            max_attempts=config["max_attempts"],
            status="running",
            attempts=1,
        )
        execution = TaskExecution.objects.create(task=task, status="running", worker_id="test")
        reconcile_fn = MagicMock(return_value={"status": "error", "error": "Controller unreachable"})

        with (
            patch.dict("apps.tasks.tasks.TASK_FUNCTIONS", {"daily_reconcile_dashboard_data": reconcile_fn}),
            patch("apps.tasks.tasks.TASK_LOCKS", set()),
        ):
            execute_claimed(task, execution)
        task.refresh_from_db()
        before = timezone.now()
        _schedule_retry(task)  # as the scheduler's failed-task sweep does
        task.refresh_from_db()

        assert task.status == "pending"
        assert task.task_data["date"] == "2024-03-01"
        assert timedelta(minutes=29) < task.scheduled_time - before < timedelta(minutes=31)

    @pytest.mark.django_db
    def test_execute_claimed_pins_the_day_of_a_manual_run_across_retries(self):
        task = Task.objects.create(
            name="manual_reconcile", function_name="daily_reconcile_dashboard_data", status="running", attempts=1
        )
        reconcile_fn = MagicMock(return_value={"status": "error", "error": "Controller unreachable"})

        with (
            patch.dict("apps.tasks.tasks.TASK_FUNCTIONS", {"daily_reconcile_dashboard_data": reconcile_fn}),
            patch("apps.tasks.tasks.TASK_LOCKS", set()),
        ):
            for now in (datetime(2024, 3, 1, 23, 50, tzinfo=UTC), datetime(2024, 3, 2, 0, 30, tzinfo=UTC)):
                execution = TaskExecution.objects.create(task=task, status="running", worker_id="test")
                with patch.object(reconcile, "_utc_now", return_value=now):
                    execute_claimed(task, execution)
                task.refresh_from_db()

        assert [call.kwargs["date"] for call in reconcile_fn.call_args_list] == ["2024-02-29", "2024-02-29"]
        assert task.task_data["date"] == "2024-02-29"

    @pytest.mark.django_db
    def test_pin_day_keeps_explicit_date_and_ignores_other_functions(self):
        explicit = Task.objects.create(
            name="explicit", function_name="daily_reconcile_dashboard_data", task_data={"date": "2024-01-01"}
        )
        other = Task.objects.create(name="other", function_name="collect_hourly_metrics", task_data={})

        _pin_day(explicit)
        _pin_day(other)
        explicit.refresh_from_db()
        other.refresh_from_db()

        assert explicit.task_data == {"date": "2024-01-01"}
        assert other.task_data == {}

    def test_dispatch_pins_previous_utc_day(self):
        now = datetime(2024, 3, 2, 3, 0, tzinfo=UTC)
        with patch("apps.tasks.cron_scheduler.timezone.now", return_value=now):
            assert _inject_dispatch_timestamps("daily_reconcile_dashboard_data", {}) == {"date": "2024-03-01"}

    def test_dispatch_keeps_explicit_date(self):
        data = {"date": "2024-01-01"}
        assert _inject_dispatch_timestamps("daily_reconcile_dashboard_data", data) == data

    def test_report_data(self):
        assert ReconcileReport(day="2024-03-01").to_data()["task_type"] == "daily_reconcile_dashboard_data"
