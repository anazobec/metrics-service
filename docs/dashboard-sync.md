# Automation Dashboard Sync

The dashboard sync pipeline populates `apps/dashboard_reports` with AWX job
data for the automation-reports REST API (`/api/v1/dashboard_reports/`). It is
**separate from the anonymization pipeline** — both may query similar AWX data,
but dashboard data is stored in `JobData` / `JobHostSummary` for local API
consumers, not sent to Segment.

See [collectors.md](collectors.md) for the metrics rollup path that runs in
parallel on the same hourly collectors.

## Overview

```mermaid
flowchart TB
    subgraph phase1 [Phase 1 - First Start Backfill]
        Init["init-system-tasks"]
        OneShot["initial_dashboard_collection\none-shot Task"]
        Backfill["collect_dashboard_reports_initial_data"]
        JobData["JobData / JobHostSummary / labels"]
        Init --> OneShot --> Backfill --> JobData
    end

    subgraph phase2 [Phase 2 - Ongoing Hourly Hooks]
        UJ["hourly_unified_jobs XX:05\nMETRICS_COLLECTION"]
        Hook1["post_collect_hook\n_build_dashboard_sync_hook"]
        SyncJobs["sync_dashboard_job_records tasks"]
        JHS["hourly_job_host_summary XX:10"]
        Hook2["post_collect_hook\n_build_dashboard_host_summary_sync_hook"]
        SyncHS["sync_dashboard_host_summaries tasks"]
        UJ --> Hook1 --> SyncJobs --> JobData
        JHS --> Hook2 --> SyncHS --> JobHostSummary["JobHostSummary"]
    end

    API["/api/v1/dashboard_reports/"]
    JobData --> API
    JobHostSummary --> API
```

| Phase | Mechanism | When |
|-------|-----------|------|
| Backfill | One-shot system task | First enable / fresh install |
| Ongoing | Post-collect hooks on hourly metrics collectors | Every hour after backfill |
| Reconciliation | `daily_reconcile_dashboard_data` system task | Daily at 03:00, previous UTC day |

There is **no scheduled cron** for ongoing incremental dashboard collection; the daily
reconciliation only checks and repairs a fixed past day.
`collect_dashboard_reports_data` is **deprecated** (manual/API invocation only).

## Feature Enablement Setting

Controlled by the `DASHBOARD_COLLECTION` feature enablement setting (default:
`true`). This is not a platform feature flag (DAB `AAPFlag` / Controller
`feature_flags_service` data).

- Task group: `DASHBOARD_COLLECTION_GROUP` in `task_groups.py`
- Disable: `METRICS_SERVICE_FEATURE__DASHBOARD_COLLECTION=false` or
  dynamic settings API / DB row
- Runtime check: scheduler and hooks use `get_feature_enabled_from_db()`

**Enablement interaction:**

| Mode | `METRICS_COLLECTION` | `DASHBOARD_COLLECTION` | Effect |
|------|----------------------|------------------------|--------|
| Rollups only | on | off | Hourly collectors run; no dashboard hooks |
| Backfill / manual sync | off | on | `initial_dashboard_collection` and API-triggered sync tasks can run |
| Ongoing incremental sync | on | on | Hourly collectors fire dashboard hooks (required path) |

Ongoing incremental sync is **not** independent of metrics collection: hooks are
registered in `collect_hourly_metrics.py` and only run when hourly collectors
execute. Pausing `METRICS_COLLECTION` stops ongoing dashboard updates even if
`DASHBOARD_COLLECTION` remains enabled. First-start backfill and manual sync
tasks can still run with only `DASHBOARD_COLLECTION` enabled.

## Phase 1: First-Start Backfill

```mermaid
flowchart TD
    Init["init-system-tasks\ncreate_system_tasks()"]
    Task["Task: initial_dashboard_collection\ncron=NULL, pending"]
    Sync["Scheduler periodic sync\nimmediate_tasks scan"]
    Queue["dispatcherd queue: dashboard"]
    Fn["collect_dashboard_reports_initial_data"]
    AWX["AWX DB\nunified_jobs_dashboard cursor batches"]
    Store["JobData.create_or_update_from_awx()\n+ labels + host summaries"]
    Done["Task status: completed"]

    Init --> Task --> Sync --> Queue --> Fn
    Fn --> AWX --> Store --> Done
```

### Registration

`initial_dashboard_collection` in `DASHBOARD_COLLECTION_GROUP`:

- `function`: `collect_dashboard_reports_initial_data`
- `cron`: `None` (immediate one-shot)
- Queue: `dashboard`

### Does not re-run on upgrade

`create_system_tasks()` snapshots completed one-shot system tasks before
deleting and recreating system task rows. If `initial_dashboard_collection`
already completed, its `completed` status is restored so the backfill does not
repeat on upgrade.

### Backfill logic

Implemented in `apps/dashboard_reports/tasks.py`:

1. **Date window** — `since` defaults to `JobData.last_finished_timestamp()` or
   a retention window (default 90 days, or Controller `cleanup_jobs` schedule
   when `DASHBOARD_COLLECTION.USE_CONTROLLER_RETENTION` is enabled).
2. **Query** — `metrics_utility.library.collectors.controller.unified_jobs_dashboard`
   against the AWX database. This is the same collector the hourly hook reads.
3. **Pagination** — cursor batches (`after_id` / `batch_size`; `BACKFILL_BATCH_SIZE`, default 5000).
4. **Select** — `apps/dashboard_reports/job_definition.py` keeps `failed` and `successful`
   jobs of every launch type (see [Job definition](#job-definition)).
5. **Write** — `JobData.create_or_update_from_awx()` with labels and host summaries
   (host summaries are fetched for `job` model rows).
6. **Telemetry** — `DashboardTelemetry` row per run.

## Job definition

`apps/dashboard_reports/job_definition.py` is the single definition of which
Controller jobs the dashboard stores and how raw rows are serialized. The hourly hook,
the first-start backfill and the update task all use it, so they store the same jobs.

- **Stored:** every unified job (`job`, `workflowjob`, `systemjob`, ...) with status
  `failed` or `successful`, including `sync` and `workflow` launch types.
- **Hidden at read time:** `JobData.launch_type` in `sync` / `workflow` is excluded by
  `get_job_type_filter()` (`apps/dashboard_reports/filters.py`), which every report,
  detail, export and leaderboard query uses. Both build on `dashboard_visibility_filter()`
  (`job_definition.py`): `job_type` of `job` (or NULL) and no hidden launch type.
  `SubscriptionCost.per_second_subscription_cost` applies the same rule, so hidden jobs and
  non-job models (e.g. `workflowjob`, whose elapsed double-counts its children) do not dilute
  the per-second rate. Rows with `launch_type IS NULL`
  (stored before the field existed) stay visible until the update task fills them.

### Update task: `update_dashboard_job_definition`

One-time task (`cron=None`, run once after deploying the `launch_type` migration):

- Re-reads the retention window (not the `JobData` watermark) through `unified_jobs_dashboard`
  in cursor batches (`BACKFILL_BATCH_SIZE`, or the `batch_size` kwarg).
- The window is pinned on the first attempt (`since`/`until` stored in `task_data`, see
  `_pin_collection_window()`), so retries cover the same window even across UTC midnight or a
  Controller retention change.
- Fills `launch_type` / `job_type` of existing rows and adds jobs that were never stored,
  upserting by `job_id`. Each batch commits independently.
- Returns `processed`, `updated` (existing rows whose `launch_type` was unset), `added`
  and `failed` counts in the task result. The `DashboardTelemetry` row stores
  `processed` as `number_of_records_processed`, and `success=False` if any job failed.
- Always runs, whatever the status of `initial_dashboard_collection`: that status does not prove historical
  rows are covered (an upgrade recreates a partial initial collection as `pending`). The two are independent
  and idempotent, so running together is safe; on a fresh install it is one redundant pass.
- Missing Controller models are resolved before storing, exactly like the hourly hook.
- Idempotent: a second run reports `updated=0` and `added=0`. If jobs failed, rerun it.

### Repair task: `repair_dashboard_template_metadata_links`

One-time task (`cron=None`, run once after install/upgrade) for jobs stored while same-named templates shared
one `TemplateMetadata` row:

- Finds `JobData` rows whose `template_id` differs from the real (positive) `template_id` of their
  `TemplateMetadata`, and re-links them to the metadata of their own template (created when missing, named
  after the historical name of the newest affected job of that template in the batch). Rows linked to a
  synthetic (negative) placeholder are left alone.
- Needs no Controller connection; batches (`batch_size` kwarg) commit independently.
- Relation to `update_dashboard_job_definition`: the update task already re-links every job it re-reads from
  the Controller (`create_or_update_from_awx` always recomputes `template_metadata`), so the repair is only
  needed where the update task already ran, and for jobs no longer in the Controller. The order does not
  matter; both are idempotent.
- Returns `updated_records` (re-linked jobs) and `created_metadata` (new `TemplateMetadata` rows). Costs and time
  estimates already stored on a shared row are not split back out: created rows start with the default
  estimates, so re-enter costs and time savings for those templates. Idempotent: a second run reports
  `updated_records=0` and `created_metadata=0`.

### Collection status API

`apps/dashboard_reports/viewsets/collection_status.py` exposes:

- `initial_collection_status`
- `min_collection_timestamp`
- `next_run`

## Phase 2: Ongoing Sync via Hooks

Incremental sync piggybacks on **metrics hourly collectors** via
`post_collect_hook` in `generic_collect_metrics()`. No extra AWX queries for
job records — raw DataFrames from the collector are serialized into follow-up
tasks.

```mermaid
flowchart TD
    subgraph xx05 ["XX:05 - unified_jobs"]
        C1["collect_hourly_metrics\ncollector_type=unified_jobs"]
        G1["unified_jobs_dashboard.gather()"]
        F1["Filter: status failed/successful\nall launch types"]
        H1["_build_dashboard_sync_hook"]
        T1["Create pending Tasks:\nsync_dashboard_job_records_{hour}_{chunk}"]
        C1 --> G1 --> F1 --> H1 --> T1
    end

    subgraph xx10 ["XX:10 - job_host_summary"]
        C2["collect_hourly_metrics\ncollector_type=job_host_summary_service"]
        G2["job_host_summary_service.gather()"]
        H2["_build_dashboard_host_summary_sync_hook"]
        T2["Create pending Tasks:\nsync_dashboard_host_summaries_{hour}_{chunk}"]
        C2 --> G2 --> H2 --> T2
    end

    T1 --> Sched["Scheduler submits to dashboard queue"]
    Sched --> SJ["sync_dashboard_job_records\nwrites JobData, host_summaries=None"]
    T2 --> Sched2["Scheduler submits"]
    Sched2 --> SH["sync_dashboard_host_summaries\nupdates JobHostSummary"]

    SJ --> JD["JobData rows exist"]
    JD --> SH
```

### Ordering constraint

`hourly_unified_jobs` (XX:05) **must run before**
`hourly_job_host_summary` (XX:10).

The unified_jobs hook dispatches `sync_dashboard_job_records`, which creates
`JobData` rows. The host summary hook dispatches `sync_dashboard_host_summaries`,
which looks up jobs by `job_id`. If host summaries run first, matching
`JobData` rows do not exist and records are silently skipped with no retry.

The XX:05 → XX:10 schedule is an **operational ordering assumption**, not a
completion guarantee. Large job batches spawn multiple async
`sync_dashboard_job_records` tasks (500 jobs per chunk); host summaries may run
before all chunks finish. Skipped host summaries are not automatically retried.
Monitor pending dashboard sync tasks and `JobHostSummary` coverage when
collections are large or workers are slow.

### Hook details

| Hook | Source collector | Follow-up task | Writes |
|------|------------------|----------------|--------|
| `_build_dashboard_sync_hook` | `unified_jobs` | `sync_dashboard_job_records` | `JobData` (no host summaries) |
| `_build_dashboard_host_summary_sync_hook` | `job_host_summary_service` | `sync_dashboard_host_summaries` | `JobHostSummary` |

- Chunk size: 500 job records per task
- Tasks carry `_feature_flag: DASHBOARD_COLLECTION`
- Stale pending chunks from prior runs are deleted when chunk count shrinks

### On-demand sync

`sync_dashboard_on_demand` lets an operator refresh dashboard data without waiting for the
hourly cycle. Trigger it via `POST /api/v1/tasks/schedule_immediate/` with `"function_name": "sync_dashboard_on_demand"`.
It is in `TASK_FUNCTIONS` only (not in `task_groups.py`).

- Requires `DASHBOARD_COLLECTION` to be enabled (checked at run time). If disabled, the task
  returns `status: error` without collecting or writing anything.
- Optional `task_data`: `since` (inclusive) and `until` (exclusive), ISO timestamps.
- Without `since`, the window starts at the latest `JobData.finished` timestamp (retention window
  if empty); `until` defaults to now. Pass `since` explicitly when that default would exceed the cap.
- The range is capped at 7 days. Longer ranges (including the default when `JobData` is empty,
  which spans the retention window) return `status: error`; narrow `since`/`until`, or use
  `collect_dashboard_reports_initial_data` for first-time backfills.
- Runs inline, in daily sub-windows: collect `unified_jobs_dashboard`, run
  `sync_dashboard_job_records`, then collect `job_host_summary_service` and run
  `sync_dashboard_host_summaries`. Same upserts as the hooks, so reruns are idempotent.
- Records one `sync_dashboard_on_demand` telemetry row per run (including failed or rejected
  runs); the inner writers' telemetry is suppressed so hourly task telemetry isn't skewed.
- The advisory lock is keyed by task name, so it only prevents two on-demand runs at once. It
  does not serialise against the hourly `sync_dashboard_*` tasks; that is safe because all writers upsert.
- Any failure stops the run and returns `status: error` with the failing window; the result
  includes `date_range`, `job_count`, `host_summary_job_count` and `synced_until` (end of the last
  fully synced window; pass it as `since` to resume). Progress is logged after each window.

## Phase 3: Daily Reconciliation

`daily_reconcile_dashboard_data` (`apps/dashboard_reports/reconcile.py`) repairs what the hourly
hooks missed: a skipped hour, failed sync tasks, host summaries skipped by the XX:05–XX:10 race,
missing labels. It does not change the hook schedule.

### Schedule and window

| Task | Cron | Group |
|------|------|-------|
| `daily_reconcile_dashboard_data` | `0 3 * * *` | `DASHBOARD_COLLECTION` |

Each run checks one UTC day (`00:00`–`24:00`), by default the previous one. The day is stored in
`task_data.date` (at dispatch, or on the first attempt of a manual run), so retries check the same
day. Another day can be checked by passing `date`.

Retries: `max_attempts = 6`, `retry_delay_seconds = 1800` (30 min, 1 h, 2 h, 4 h, 8 h; about
15.5 h in total).

Hook tasks for the last hour of the day are created at about 00:05–00:10 UTC. A run before
01:00 UTC is therefore skipped and retried. With the cron in the host's local time this only
happens around UTC+3, where 03:00 is 00:00 UTC.

### Completeness check

Same jobs as the hooks store (see [Job definition](#job-definition)): all unified job types,
including sync and workflow jobs, status `successful` or `failed`, by `finished`.

```mermaid
flowchart TB
    Agg["Controller: COUNT + SHA-256 of sorted IDs per finish minute"]
    Local["JobData: same aggregate"]
    Cmp{"Every minute equal?"}
    Ids["Mismatched minutes only:\njob IDs + minutes on both sides"]
    Repair["Missing jobs: unified_jobs_dashboard(job_ids)\n→ upsert by job_id"]
    Extra["Extra local jobs: reported only"]
    HS["Host summary count per job"]
    HSRepair["Differing jobs re-synced\nvia sync_dashboard_host_summaries"]
    Labels["Label count per job"]
    LabelRepair["Differing jobs re-synced\nfrom the Controller"]
    Agg --> Cmp
    Local --> Cmp
    Cmp -- yes --> HS
    Cmp -- no --> Ids --> Repair --> HS
    Ids --> Extra
    HS --> HSRepair
    HS --> Labels --> LabelRepair
```

1. **Jobs.** `get_job_minute_aggregate_query` returns the job count and the SHA-256 of the sorted
   job IDs per finish minute (`job_ids_digest`); the same is computed on `JobData`. If all minutes
   match, nothing is written. The digest also catches a missing and an extra job in the same
   minute. `sha256()` is used because `md5()` is not available in FIPS mode.
2. **Mismatched minutes.** Job IDs of both sides are compared for those minutes only. Missing jobs
   (not stored, or stored with `finished` in another minute) are fetched by ID and stored through
   `_store_dashboard_page`, 500 per batch. If a job in a batch fails, the batch is stored again
   without it. Jobs stored locally but not on the Controller for that day are reported, not
   deleted. Other changes to a stored job (a different `finished` within the same minute, other
   fields) are not detected.
3. **Host summaries.** Count per job, Controller vs `JobHostSummary`. Jobs that differ get all
   summaries re-synced through `sync_dashboard_host_summaries`.
4. **Labels.** Count per job, Controller vs `JobLabel`. Jobs that differ get their labels re-synced,
   including removal of duplicate rows.

Steps 3 and 4 only compare jobs that have rows on the Controller, and only by count: a job with the
same number of rows but different ones is not detected.

### Safety

- Advisory lock per day: a second run of the same day ends as `skipped` and is not retried.
- If any `sync_dashboard_jobs_<day>T…` or `sync_dashboard_host_summaries_<day>T…` task is still
  `pending`, `running`, or `failed` with retries left, the run ends as `skipped` and is retried.
- `DASHBOARD_COLLECTION` is checked at run time (also for manual runs).
- All writes are upserts, so reruns are safe; a second run of a repaired day finds nothing.

### Result and monitoring

The task result (`TaskExecution.result_data`) contains:

| Field | Meaning |
|-------|---------|
| `reconcile_status` | `completed`, `skipped` or `failed` |
| `day` | UTC day checked |
| `skip_reason` | Why the run was skipped, else `null` |
| `controller_job_count` / `local_job_count` | Jobs of the day before repair |
| `mismatched_minutes` | Minutes whose count or digest differed |
| `missing_jobs` / `repaired_jobs` | Jobs to repair, and jobs stored |
| `failed_job_count` / `failed_jobs` | Jobs that could not be stored (count, first 100 IDs) |
| `extra_local_job_count` / `extra_local_jobs` | Jobs stored locally but not on the Controller (count, first 100 IDs) |
| `mismatched_host_summary_jobs` / `repaired_host_summary_jobs` / `failed_host_summary_jobs` | Jobs whose host summaries differed, were re-synced, or failed |
| `mismatched_label_jobs` / `repaired_label_jobs` / `failed_label_jobs` | Jobs whose labels differed, were re-synced, or failed |

Each run also writes a `DashboardTelemetry` row: `success` is false for a failed run, and
`number_of_records_processed` is repaired jobs plus jobs with repaired host summaries or labels.
Skipped runs are not distinguished there (`success = true`, 0 records); use the task result.

The host summary and label numbers do not always add up: a job that differs but is not stored
(its repair in step 2 failed) is counted as mismatched, but neither repaired nor failed there.

### Recovery

- `failed`, and `skipped` because hooks of the day are still running or may not exist yet (before
  01:00 UTC), are retried automatically for the same day.
- After the retries, or for a skipped day, run it manually:
  `POST /api/v1/tasks/schedule_immediate/` with `"function_name": "daily_reconcile_dashboard_data"`
  and `"task_data": {"date": "YYYY-MM-DD"}` (before the current UTC day).
- Longer ranges: `sync_dashboard_on_demand` (up to 7 days) or `update_dashboard_job_definition`
  (retention window).

### Deprecated incremental task

`collect_dashboard_reports_data` performed scheduled incremental sync from
the last known timestamp. Ongoing sync now uses hooks. The function remains in
`TASK_FUNCTIONS` for manual/API invocation only — it is **not** in `task_groups.py`.

`DASHBOARD_COLLECTION.COLLECTION_SCHEDULE_CRON` in `apps/settings/defaults.py`
(`"0 */6 * * *"`) is unused legacy configuration from the pre-hook design.

## Cleanup Tasks

| Task | Cron | Function |
|------|------|----------|
| `cleanup_dashboard_reports_old_data` | `30 5 * * *` | Delete `JobData` beyond retention |
| `cleanup_dashboard_telemetry` | `45 5 * * *` | Delete `DashboardTelemetry` older than 60 days |

Retention for job data defaults to Controller `cleanup_jobs` schedule when
`USE_CONTROLLER_RETENTION` is enabled.

## Configuration

`DASHBOARD_COLLECTION` dict in `apps/settings/defaults.py`:

| Key | Purpose |
|-----|---------|
| `BACKFILL_BATCH_SIZE` | Cursor batch size for initial backfill (default 5000) |
| `USE_CONTROLLER_RETENTION` | Use AWX cleanup_jobs schedule for retention window |

## Separation from Anonymization

| Aspect | Dashboard sync | Metrics / anonymization |
|--------|----------------|-------------------------|
| Destination | `JobData`, `JobHostSummary` | `HourlyMetricsCollection` → Segment |
| API consumer | `/api/v1/dashboard_reports/` | Red Hat upstream |
| Ongoing mechanism | Post-collect hooks | Scheduled collectors + rollup |
| Feature enablement setting | `DASHBOARD_COLLECTION` | `METRICS_COLLECTION`, `ANONYMIZED_DATA_COLLECTION` |

Hourly collectors run both paths when flags are enabled: rollup to metrics DB
and hook-created sync tasks to dashboard tables.

## Related Documentation

- [collectors.md](collectors.md) — hourly collector schedules and rollup pipeline
- [dashboard-reports-api.md](dashboard-reports-api.md) — REST API consuming synced data
- [apscheduler.md](apscheduler.md) — how hook-created immediate tasks are submitted
