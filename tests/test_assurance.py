"""`pydbtguard check` and its PAIF output."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from pydbtguard import assurance
from pydbtguard._paif import PaifDocument
from pydbtguard.cli import cli

FIXTURES = Path(__file__).parent / "fixtures"
SCHEMA = json.loads((Path(__file__).parent / "paif-1.0.schema.json").read_text())


def _manifest() -> dict:
    return json.loads((FIXTURES / "manifest.json").read_text())


def _doc() -> PaifDocument:
    return PaifDocument("PyDBTGuard", "test", environ={})


def _rules(doc: PaifDocument) -> dict:
    out: dict = {}
    for f in doc.findings:
        out.setdefault(f["rule_id"], []).append(f)
    return out


def _model(
    name: str, *, code: str = "select 1", config: dict | None = None, **extra
) -> dict:
    node = {
        "unique_id": f"model.pkg.{name}",
        "resource_type": "model",
        "name": name,
        "original_file_path": f"models/{name}.sql",
        "raw_code": code,
        "config": {"materialized": "table", **(config or {})},
        "columns": {},
    }
    node.update(extra)
    return node


def _project(*nodes: dict, edges: tuple = (), exposures: dict | None = None) -> dict:
    child_map: dict = {n["unique_id"]: [] for n in nodes}
    parent_map: dict = {n["unique_id"]: [] for n in nodes}
    for parent, child in edges:
        child_map.setdefault(parent, []).append(child)
        parent_map.setdefault(child, []).append(parent)
    return {
        "nodes": {n["unique_id"]: n for n in nodes},
        "sources": {},
        "exposures": exposures or {},
        "child_map": child_map,
        "parent_map": parent_map,
    }


# -- incremental models ------------------------------------------------------------


def test_incremental_without_key_filter_or_lookback():
    code = (
        "select * from {{ ref('events') }} where ts > (select max(ts) from {{ this }})"
    )
    m = _project(
        _model("fct_events", code=code, config={"materialized": "incremental"})
    )
    doc = _doc()
    assurance.build(doc, m)
    rules = _rules(doc)
    assert rules["DBT.INCREMENTAL.NO_UNIQUE_KEY"][0]["severity"] == "high"
    assert (
        rules["DBT.INCREMENTAL.NO_INCREMENTAL_FILTER"][0]["category"] == "idempotency"
    )
    assert rules["DBT.INCREMENTAL.NO_LOOKBACK"][0]["category"] == "late_data"
    assert "DBT.INCREMENTAL.SCHEMA_CHANGE_IGNORED" in rules


def test_well_built_incremental_is_clean():
    code = (
        "select * from {{ ref('events') }}\n{% if is_incremental() %}\n"
        "where ts > (select max(ts) - interval '3 hours' from {{ this }})\n{% endif %}"
    )
    cfg = {
        "materialized": "incremental",
        "unique_key": "event_id",
        "on_schema_change": "append_new_columns",
    }
    doc = _doc()
    assurance.build(doc, _project(_model("fct_events", code=code, config=cfg)))
    assert not [f for f in doc.findings if f["rule_id"].startswith("DBT.INCREMENTAL")]


def test_microbatch_without_lookback_and_append_only():
    doc = _doc()
    assurance.build(
        doc,
        _project(
            _model(
                "a",
                config={
                    "materialized": "incremental",
                    "incremental_strategy": "microbatch",
                },
            ),
            _model(
                "b",
                code="{% if is_incremental() %}{% endif %}",
                config={
                    "materialized": "incremental",
                    "incremental_strategy": "append",
                },
            ),
        ),
    )
    rules = _rules(doc)
    assert (
        rules["DBT.INCREMENTAL.MICROBATCH_NO_LOOKBACK"][0]["resource"]["id"]
        == "dbt.model:a"
    )
    assert rules["DBT.INCREMENTAL.APPEND_ONLY"][0]["resource"]["id"] == "dbt.model:b"
    assert "DBT.INCREMENTAL.NO_UNIQUE_KEY" not in rules


# -- snapshots and privacy ----------------------------------------------------------------


def test_snapshot_scd2_and_pii_history():
    snap = _model(
        "customers_snapshot",
        config={"materialized": "snapshot", "strategy": "timestamp"},
        resource_type="snapshot",
        unique_id="snapshot.pkg.customers_snapshot",
        columns={"email": {"name": "email"}, "customer_id": {"name": "customer_id"}},
    )
    doc = _doc()
    assurance.build(doc, _project(snap))
    rules = _rules(doc)
    for rule in (
        "DBT.SNAPSHOT.NO_UNIQUE_KEY",
        "DBT.SNAPSHOT.NO_UPDATED_AT",
        "DBT.SNAPSHOT.HARD_DELETES_IGNORED",
    ):
        assert rules[rule][0]["category"] == "scd_integrity"
    history = rules["DBT.SNAPSHOT.PII_HISTORY"][0]
    assert history["privacy"]["personal_data"] is True
    assert history["category"] == "retention"


def test_declared_pii_is_info_and_carries_lineage_for_erasure():
    stg = _model(
        "stg_users",
        columns={"email": {"name": "email", "meta": {"pii": True}}},
        meta={"retention_days": 365},
    )
    mart = _model("dim_users", columns={"email": {"name": "email"}})
    exposure = {"name": "crm_sync", "meta": {"purpose": "marketing"}}
    m = _project(
        stg,
        mart,
        edges=(
            ("model.pkg.stg_users", "model.pkg.dim_users"),
            ("model.pkg.dim_users", "exposure.pkg.crm_sync"),
        ),
        exposures={"exposure.pkg.crm_sync": exposure},
    )
    doc = _doc()
    assurance.build(doc, m)
    rules = _rules(doc)
    declared = next(
        f
        for f in rules["DBT.PRIVACY.PERSONAL_DATA"]
        if f["resource"]["id"] == "dbt.model:stg_users"
    )
    relations = {(r["id"], r["relation"]) for r in declared["related_resources"]}
    assert ("dataset:stg_users", "same_as") in relations
    assert ("dbt.model:dim_users", "downstream") in relations
    assert ("dbt.exposure:crm_sync", "exposure") in relations
    # dim_users re-exposes email without declaring it
    assert (
        rules["DBT.PRIVACY.UNDECLARED_PII"][0]["resource"]["id"]
        == "dbt.model:dim_users"
    )
    # the exposure declares a purpose, so it is not flagged; but nothing filters by consent
    assert "DBT.PRIVACY.PII_TO_EXPOSURE" not in rules


def test_purpose_needs_a_consent_source():
    consent = _model("consent_status", meta={"consent": True})
    plain = _model("events")
    with_consent = _model("mkt_audience", meta={"purpose": "marketing"})
    without = _model("ads_audience", meta={"purpose": "advertising"})
    m = _project(
        consent,
        plain,
        with_consent,
        without,
        edges=(
            ("model.pkg.consent_status", "model.pkg.mkt_audience"),
            ("model.pkg.events", "model.pkg.ads_audience"),
        ),
    )
    doc = _doc()
    assurance.build(doc, m)
    flagged = [
        f["resource"]["id"]
        for f in doc.findings
        if f["rule_id"] == "DBT.CONSENT.NO_CONSENT_SOURCE"
    ]
    assert flagged == ["dbt.model:ads_audience"]
    assert {
        "kind": "consent",
        "resource": "dbt.model:mkt_audience",
        "passed": True,
    } in doc.checks


def test_classifier_does_not_flag_keys():
    assert assurance.classify_column("customer_id") is None
    assert assurance.classify_column("email") is not None
    assert assurance.classify_column("first_name") is not None


# -- datatypes, freshness, counts -------------------------------------------------------


def test_declared_types_are_checked_against_the_catalog():
    model = _model(
        "orders",
        columns={
            "order_id": {"name": "order_id", "data_type": "int"},
            "amount": {"name": "amount", "data_type": "numeric(10,2)"},
            "status": {"name": "status", "data_type": "varchar"},
        },
        config={"materialized": "table", "contract": {"enforced": True}},
    )
    catalog = {
        "nodes": {
            "model.pkg.orders": {
                "columns": {
                    "ORDER_ID": {"name": "ORDER_ID", "type": "INT64"},
                    "AMOUNT": {"name": "AMOUNT", "type": "STRING"},
                }
            }
        }
    }
    doc = _doc()
    assurance.build(doc, _project(model), catalog=catalog)
    rules = _rules(doc)
    assert [f["evidence"]["column"] for f in rules["DBT.DATATYPE.MISMATCH"]] == [
        "amount"
    ]
    assert [f["evidence"]["column"] for f in rules["DBT.COLUMN.MISSING"]] == ["status"]
    assert {
        "kind": "datatypes",
        "resource": "dbt.model:orders",
        "passed": False,
    } in doc.checks
    assert "DBT.CONTRACT.NOT_ENFORCED" not in rules


def test_freshness_counts_and_test_attestations_from_fixtures():
    manifest = _manifest()
    run_results = json.loads((FIXTURES / "run_results.json").read_text())
    run_results = copy.deepcopy(run_results)
    run_results["results"][0]["adapter_response"] = {"rows_affected": 1200}
    doc = _doc()
    assurance.build(
        doc,
        manifest,
        run_results=run_results,
        sources=json.loads((FIXTURES / "sources.json").read_text()),
    )
    rules = _rules(doc)
    warn = rules["DBT.FRESHNESS.WARN"][0]
    assert warn["resource"]["id"] == "dbt.source:raw.raw_orders"
    entry = next(
        f for f in doc.freshness if f["resource"] == "dbt.source:raw.raw_orders"
    )
    assert entry["sla_seconds"] == 24 * 3600
    assert {
        "resource": "dbt.model:orders",
        "count": 1200,
        "stage": "output",
    } in doc.counts
    assert {
        "kind": "uniqueness",
        "resource": "dbt.model:stg_customers",
        "passed": True,
        "detail": "dbt test results",
    } in doc.checks


# -- CLI ----------------------------------------------------------------------------------


def test_check_cli_writes_schema_valid_paif(project: Path, tmp_path: Path):
    jsonschema = pytest.importorskip("jsonschema")
    out = tmp_path / "dbt.paif.json"
    result = CliRunner().invoke(
        cli,
        [
            "check",
            str(project),
            "--format",
            "paif",
            "--output",
            str(out),
            "--fail-on",
            "never",
        ],
        env={"TRACEPARENT": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"},
    )
    assert result.exit_code == 0, result.output
    doc = json.loads(out.read_text())
    jsonschema.validate(doc, SCHEMA)
    assert doc["tool"]["name"] == "PyDBTGuard"
    assert doc["trace"]["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert doc["scope"]["mode"] == "batch"
    assert any(f["rule_id"] == "DBT.TEST.DANGEROUS" for f in doc["findings"])
    # every analysis is exported, cost estimates included
    assert any(f["category"] == "cost" for f in doc["findings"])
    fingerprints = [f["fingerprint"] for f in doc["findings"]]
    assert len(fingerprints) == len(set(fingerprints))


def test_check_cli_exit_codes(project: Path, tmp_path: Path):
    assert (
        CliRunner().invoke(cli, ["check", str(project)]).exit_code == 1
    )  # a dangerous test is high
    assert (
        CliRunner()
        .invoke(cli, ["check", str(project), "--fail-on", "critical"])
        .exit_code
        == 0
    )
    assert CliRunner().invoke(cli, ["check", str(tmp_path / "empty")]).exit_code == 2
