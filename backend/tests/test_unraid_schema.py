"""Unraid schema-check tool: pure drift detection without any network contact."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "verify-read-only-connectivity.py"


def load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("verify_read_only_connectivity", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


connectivity = load_script()


def ref(name: str | None = None, kind: str = "OBJECT", of_type: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"kind": kind, "name": name, "ofType": of_type}


def field(name: str, target: str, *, kind: str = "OBJECT") -> dict[str, Any]:
    return {"name": name, "type": ref(None, "NON_NULL", ref(target, kind))}


def list_field(name: str, target: str, *, kind: str = "OBJECT") -> dict[str, Any]:
    return {
        "name": name,
        "type": ref(
            None, "NON_NULL",
            ref(None, "LIST", ref(None, "NON_NULL", ref(target, kind))),
        ),
    }


def schema_type(name: str, fields: list[dict[str, Any]]) -> dict[str, Any]:
    return {"name": name, "kind": "OBJECT", "fields": fields}


def schema_payload(*, domains: bool = True, missing_query_field: str | None = None) -> dict[str, Any]:
    """A minimal synthetic introspection answer matching the adapter's required paths."""
    query_fields = [
        field("info", "Info"),
        field("metrics", "Metrics"),
        field("array", "Array"),
        field("docker", "Docker"),
        field("vms", "Vms"),
    ]
    if missing_query_field is not None:
        query_fields = [entry for entry in query_fields if entry["name"] != missing_query_field]
    vms_fields = (
        [list_field("domains", "Domain")]
        if domains
        else [list_field("domain", "Domain")]
    )
    types = [
        schema_type("Query", query_fields),
        schema_type("Info", [field("os", "Os"), field("cpu", "Cpu")]),
        schema_type("Os", [field("uptime", "String", kind="SCALAR")]),
        schema_type("Cpu", [field("brand", "String", kind="SCALAR")]),
        schema_type("Metrics", [field("cpu", "MetricsCpu"), field("memory", "MetricsMemory")]),
        schema_type("MetricsCpu", [field("percentTotal", "Float", kind="SCALAR")]),
        schema_type("MetricsMemory", [
            field("percentTotal", "Float", kind="SCALAR"),
            field("used", "String", kind="SCALAR"),
            field("total", "String", kind="SCALAR"),
        ]),
        schema_type("Array", [
            field("state", "String", kind="SCALAR"),
            field("capacity", "Capacity"),
            list_field("parities", "Parity"),
            list_field("disks", "Disk"),
        ]),
        schema_type("Capacity", [field("kilobytes", "Kilobytes")]),
        schema_type("Kilobytes", [
            field("used", "String", kind="SCALAR"),
            field("total", "String", kind="SCALAR"),
            field("free", "String", kind="SCALAR"),
        ]),
        schema_type("Parity", [
            field("name", "String", kind="SCALAR"),
            field("status", "String", kind="SCALAR"),
            field("temp", "Int", kind="SCALAR"),
        ]),
        schema_type("Disk", [
            field("name", "String", kind="SCALAR"),
            field("status", "String", kind="SCALAR"),
            field("temp", "Int", kind="SCALAR"),
            field("fsSize", "Float", kind="SCALAR"),
            field("fsUsed", "Float", kind="SCALAR"),
        ]),
        schema_type("Docker", [list_field("containers", "Container")]),
        schema_type("Container", [
            list_field("names", "String", kind="SCALAR"),
            field("state", "String", kind="SCALAR"),
        ]),
        schema_type("Vms", vms_fields),
        schema_type("Domain", [
            field("id", "ID", kind="SCALAR"),
            field("name", "String", kind="SCALAR"),
            field("state", "String", kind="SCALAR"),
        ]),
    ]
    return {
        "data": {
            "__schema": {
                "queryType": {"name": "Query"},
                "types": types,
            }
        }
    }


def test_schema_check_accepts_the_73_shape() -> None:
    payload = schema_payload(domains=True)
    assert connectivity.missing_schema_fields(payload) == []
    assert connectivity.check_schema_payload(payload) == []


def test_schema_check_reports_the_72_domains_drift_with_a_version_hint() -> None:
    payload = schema_payload(domains=False)
    problems = connectivity.check_schema_payload(payload)
    assert problems == ['Cannot query field "domains" on type "Vms".']
    report = connectivity.format_drift_report(problems)
    assert 'Cannot query field "domains" on type "Vms".' in report
    assert connectivity.VERSION_HINT in report
    assert "Unraid 7.3 exposes vms.domains; 7.2 exposes vms.domain" in report


def test_schema_check_reports_a_missing_top_level_part() -> None:
    payload = schema_payload(missing_query_field="docker")
    problems = connectivity.missing_schema_fields(payload)
    assert problems == ['Cannot query field "docker" on type "Query".']


def test_schema_check_preserves_exact_upstream_graphql_errors() -> None:
    payload = {
        "data": None,
        "errors": [
            {"message": 'Cannot query field "domains" on type "Vms".'},
            {"message": "Introspection is disabled"},
        ],
    }
    assert connectivity.check_schema_payload(payload) == [
        'Cannot query field "domains" on type "Vms".',
        "Introspection is disabled",
    ]


def test_introspection_query_is_one_read_only_schema_query() -> None:
    query = connectivity.build_introspection_query()
    assert "__schema" in query and "types" in query and "fields" in query
    assert "__type" not in query
    assert "mutation" not in query.lower()
    assert query.lower().count("query") == 1
