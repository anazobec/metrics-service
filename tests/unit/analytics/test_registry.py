"""Tests for the analytics collector registry (the whitelist)."""

import pytest
from metrics_utility.library.collectors.controller import __all__ as controller_collectors
from metrics_utility.library.collectors.others import __all__ as other_collectors
from metrics_utility.library.collectors.service import __all__ as service_collectors

from apps.analytics import registry


@pytest.mark.unit
def test_public_name_is_group_dot_function():
    entry = registry.get_entry("controller.unified_jobs_dashboard")
    assert entry is not None
    assert entry.name == "controller.unified_jobs_dashboard"
    assert entry.group == "controller"
    assert entry.mu_function == "unified_jobs_dashboard"
    # Internal metrics-service key differs from the public function name here.
    assert entry.collector_type == "unified_jobs"


@pytest.mark.unit
def test_collectors_do_not_collide_with_slash_separated_collect_routes():
    """A ``<group>.collect`` name would collide with the slash-separated route."""
    assert all(not entry.name.endswith(".collect") for entry in registry.COLLECTORS.values())


@pytest.mark.unit
def test_enabled_collectors_are_all_enabled():
    enabled = registry.enabled_collectors()
    assert enabled, "expected at least one enabled collector"
    assert all(e.enabled for e in enabled.values())
    assert all(e.description for e in enabled.values())
    assert {
        "controller.job_host_summary",
        "controller.main_jobevent",
        "controller.unified_jobs",
        "controller.unified_jobs_org",
        "controller.credentials_service_org",
        "controller.cred_type_counts_org",
        "controller.inventory_counts_org",
        "controller.projects_by_scm_type_org",
    } <= set(enabled)
    assert all(e.payload_shape in {"object", "array"} for e in enabled.values())
    # Pipeline-only, dashboard-only, AWX in-process, and external Prometheus collectors stay off.
    assert "service.task_executions_service" not in enabled
    assert "dashboard.dashboard_jobs" not in enabled
    assert "controller.config_django" not in enabled
    assert "others.total_workers_vcpu" not in enabled


@pytest.mark.unit
def test_enabled_collectors_have_named_payload_schemas():
    enabled = registry.enabled_collectors().values()

    assert all(entry.payload_schema.name for entry in enabled)
    assert all(entry.payload_schema.description for entry in enabled)
    assert {entry.payload_schema.kind for entry in enabled} == {"array", "object"}


def _assert_field_descriptions(field):
    assert field.description, field.name
    for nested in field.fields:
        _assert_field_descriptions(nested)
    if field.items:
        _assert_field_descriptions(field.items)
    if field.additional_properties:
        _assert_field_descriptions(field.additional_properties)


@pytest.mark.unit
def test_payload_fields_have_descriptions():
    from apps.analytics.payload_schemas import PAYLOAD_SCHEMAS

    for schema in PAYLOAD_SCHEMAS.values():
        for field in (*schema.fields, *schema.item_fields):
            _assert_field_descriptions(field)
        if schema.additional_properties:
            _assert_field_descriptions(schema.additional_properties)


@pytest.mark.unit
def test_payload_schema_types_match_representative_collector_fields():
    jobs = registry.get_entry("controller.unified_jobs_dashboard").payload_schema
    assert {field.name: field.type for field in jobs.item_fields}["id"] == "integer"
    assert {field.name: field.type for field in jobs.item_fields}["finished"] == "datetime"
    assert {field.name: field.type for field in jobs.item_fields}["failed"] == "boolean"

    counts = registry.get_entry("controller.counts").payload_schema
    assert counts.kind == "object"
    assert {field.name: field.type for field in counts.fields}["running_jobs"] == "integer"
    assert counts.additional_properties is None

    instance_info = registry.get_entry("controller.instance_info").payload_schema
    assert instance_info.additional_properties.type == "object"
    assert {field.name: field.type for field in instance_info.additional_properties.fields}["capacity"] == "integer"


def _item_types(name):
    return {field.name: field.type for field in registry.get_entry(name).payload_schema.item_fields}


@pytest.mark.unit
def test_payload_schemas_follow_collector_variants():
    # The base collector has no modified column; the dashboard variant does.
    assert "modified" not in _item_types("controller.unified_jobs")
    assert "modified" in _item_types("controller.unified_jobs_dashboard")

    # JobHostSummary.failed is a boolean flag, unlike the integer task counters.
    assert _item_types("controller.job_host_summary")["failed"] == "boolean"
    assert _item_types("controller.job_host_summary")["ansible_host_variable"] == "string"
    assert "ansible_host_variable" not in _item_types("controller.job_host_summary_service")

    for name in ("controller.events_table", "controller.main_jobevent_service"):
        assert {"collection_name", "collection_version"}.isdisjoint(_item_types(name))
    for name in ("controller.main_host", "controller.main_host_daily"):
        assert _item_types(name)["first_automation"] == "datetime"
    assert "main_jobhostsummary_id" in _item_types("controller.main_jobevent")

    audit = _item_types("controller.main_indirectmanagednodeaudit")
    assert audit["events"] == "array"
    assert audit["task_runs"] == "integer"


@pytest.mark.unit
def test_org_collector_payloads_have_expected_fields_and_modes():
    expected = {
        "controller.unified_jobs_org": ("hourly", {"organization_id", "job_type", "job_count", "elapsed_average"}),
        "controller.credentials_service_org": ("hourly", {"organization_id", "credential_type"}),
        "controller.cred_type_counts_org": ("snapshot", {"organization_id", "credential_type_id", "credential_count"}),
        "controller.inventory_counts_org": (
            "snapshot",
            {"organization_id", "inventory_kind", "host_count", "source_count"},
        ),
        "controller.projects_by_scm_type_org": ("snapshot", {"organization_id", "scm_type", "project_count"}),
    }

    for name, (mode, fields) in expected.items():
        entry = registry.get_entry(name)
        assert entry is not None
        assert entry.enabled is True
        assert entry.mode == mode
        assert fields <= set(_item_types(name))


@pytest.mark.unit
def test_config_payload_schema_matches_license_types():
    config = {field.name: field.type for field in registry.get_entry("controller.config").payload_schema.fields}
    assert config["date_expired"] == "boolean"
    assert config["license_date"] == "integer"
    assert config["usage"] == "string"


@pytest.mark.unit
def test_payload_schemas_are_all_used_by_enabled_collectors():
    from apps.analytics.payload_schemas import PAYLOAD_SCHEMAS

    enabled = registry.enabled_collectors().values()
    assert set(PAYLOAD_SCHEMAS) == {entry.mu_function for entry in enabled}
    assert all(entry.payload_schema is PAYLOAD_SCHEMAS[entry.mu_function] for entry in enabled)


@pytest.mark.unit
def test_payload_metadata_is_derived_from_payload_schema():
    for entry in registry.enabled_collectors().values():
        assert entry.payload_shape == entry.payload_schema.kind
        assert entry.key_field == entry.payload_schema.key_field
        # Keyed objects say what their keys are; arrays and fixed-key objects don't.
        assert (entry.key_field is not None) == (entry.payload_schema.additional_properties is not None)
    disabled = registry.get_entry("dashboard.dashboard_jobs")
    assert (disabled.payload_shape, disabled.key_field) == (None, None)


@pytest.mark.unit
def test_enabled_collector_requires_payload_schema():
    with pytest.raises(ValueError, match="payload_schema"):
        registry.CollectorEntry("controller.example", collector_type="example", mode="hourly", enabled=True)

    disabled = registry.CollectorEntry("controller.example", collector_type="example", mode="", enabled=False)
    assert disabled.payload_schema is None


@pytest.mark.unit
def test_accepts_since_until_by_mode():
    assert registry.get_entry("controller.unified_jobs_dashboard").accepts_since_until is True  # hourly
    assert registry.get_entry("controller.events_table").accepts_since_until is True  # hourly
    assert registry.get_entry("controller.config").accepts_since_until is False  # snapshot
    assert registry.get_entry("controller.counts").accepts_since_until is False  # snapshot


@pytest.mark.unit
def test_payload_metadata():
    # Dict collectors; every other enabled collector returns a DataFrame (array of records).
    objects = {
        "controller.query_info": None,
        "controller.config": None,
        "controller.counts": None,
        "controller.cred_type_counts": "credential_type_id",
        "controller.instance_info": "uuid",
        "controller.inventory_counts": "inventory_id",
        "controller.org_counts": "organization_id",
        "controller.projects_by_scm_type": "scm_type",
    }
    for name, entry in registry.enabled_collectors().items():
        if name in objects:
            assert (entry.payload_shape, entry.key_field) == ("object", objects[name]), name
        else:
            assert (entry.payload_shape, entry.key_field) == ("array", None), name


@pytest.mark.unit
def test_get_entry_by_type_maps_internal_key():
    entry = registry.get_entry_by_type("unified_jobs")
    assert entry is not None
    assert entry.name == "controller.unified_jobs_dashboard"
    assert registry.get_entry_by_type("does_not_exist") is None


@pytest.mark.unit
def test_indirect_managed_node_audit_is_enabled():
    entry = registry.get_entry("controller.main_indirectmanagednodeaudit")
    assert entry is not None
    assert entry.collector_type == "indirect_managed_nodes"
    assert entry.mode == "daily"
    assert entry.enabled is True
    assert entry in registry.enabled_collectors().values()


@pytest.mark.unit
def test_registered_collectors_are_available_in_metrics_utility():
    available = {
        *(f"controller.{name}" for name in controller_collectors),
        *(f"service.{name}" for name in service_collectors),
        *(f"others.{name}" for name in other_collectors),
        "dashboard.dashboard_jobs",
    }
    # metrics-utility can add library collectors before metrics-service exposes them.
    # The compatibility contract is the other direction: the service must never
    # register a collector that is unavailable in its utility dependency.
    assert set(registry.COLLECTORS) <= available
    assert len(registry.COLLECTORS) == len(registry._ALL)


@pytest.mark.unit
def test_not_enabled_collectors_have_reasons():
    assert all(entry.note for entry in registry.COLLECTORS.values() if not entry.enabled)


@pytest.mark.unit
def test_enabled_collectors_are_wired_to_collection_tasks():
    from apps.tasks.collectors.collect_daily_metrics import _get_daily_collectors
    from apps.tasks.collectors.collect_hourly_metrics import _get_hourly_collectors
    from apps.tasks.collectors.collect_snapshot_metrics import _get_snapshot_collectors

    task_collectors = {
        *(_get_hourly_collectors()),
        *(_get_snapshot_collectors()),
        *(_get_daily_collectors()),
    }
    assert {entry.collector_type for entry in registry.enabled_collectors().values()} <= task_collectors


@pytest.mark.unit
def test_unified_jobs_dashboard_withholds_the_launcher_username():
    """AAP-96704: collected for the dashboard sync, never exposed by the API."""
    entry = registry.get_entry("controller.unified_jobs_dashboard")
    assert entry is not None
    assert entry.exclude_columns == ("launched_by_username",)


@pytest.mark.unit
def test_collectors_exclude_no_columns_by_default():
    others = [e for e in registry.COLLECTORS.values() if e.name != "controller.unified_jobs_dashboard"]
    assert all(not e.exclude_columns for e in others)


def _record_fields(entry) -> tuple[str, ...]:
    """Names declared for one record of a collector's payload, per payload shape."""
    schema = entry.payload_schema
    if schema.kind == "array":
        return tuple(field.name for field in schema.item_fields)
    if entry.key_field is not None:
        return tuple(field.name for field in schema.additional_properties.fields)
    return tuple(field.name for field in schema.fields)


@pytest.mark.unit
def test_excluded_columns_are_not_declared_by_their_payload_schema():
    """A withheld column must not be advertised by the OpenAPI schema that documents it."""
    for entry in registry.enabled_collectors().values():
        declared = set(_record_fields(entry))
        assert declared.isdisjoint(entry.exclude_columns), entry.name
