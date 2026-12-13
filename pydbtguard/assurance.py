"""`pydbtguard check`: every dbt-side check in one PAIF document.

PyDBTGuard owns *dbt project analysis* in the Data Pipeline Reliability &
Quality family. This module reads dbt's own artifacts (``manifest.json``,
``catalog.json``, ``run_results.json``, ``sources.json``) and reports:

* test reliability and coverage (from the Rust engine),
* incremental-model risks: no unique key, no incremental filter, a
  ``max()`` high-water mark with no lookback (late rows are skipped), and
  schema changes that are silently ignored,
* snapshot (SCD type 2) configuration: missing keys, hard deletes that never
  close a version, personal data kept as history,
* privacy: columns that look like personal data but are not declared, personal
  data reaching an exposure, purpose-tagged models with no consent source, PII
  without a retention period,
* declared column types against the warehouse catalog, and contracts that are
  not enforced,
* source freshness, model row counts and dbt test outcomes.

It reports what the artifacts show and nothing else: no warehouse connection,
no data values. Lineage is attached as PAIF relations (``downstream``,
``exposure``, ``same_as``) so a team run can compute erasure scope and join
these findings with StatGuardian's on the same dataset. Scoring that lineage
is PyBlastRadius's job, not this module's.
"""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from ._paif import PaifDocument

TOOL = "PyDBTGuard"

_PERIOD = {"minute": 60, "hour": 3600, "day": 86400}
_TYPE_ALIASES = {
    "int": "integer",
    "int64": "integer",
    "int32": "integer",
    "integer": "integer",
    "bigint": "integer",
    "smallint": "integer",
    "number": "numeric",
    "numeric": "numeric",
    "decimal": "numeric",
    "bignumeric": "numeric",
    "float": "float",
    "float64": "float",
    "double": "float",
    "double precision": "float",
    "real": "float",
    "string": "string",
    "text": "string",
    "varchar": "string",
    "character varying": "string",
    "char": "string",
    "bool": "boolean",
    "boolean": "boolean",
    "date": "date",
    "timestamp": "timestamp",
    "timestamp_ntz": "timestamp",
    "timestamp without time zone": "timestamp",
    "datetime": "timestamp",
    "timestamp_tz": "timestamptz",
    "timestamptz": "timestamptz",
    "timestamp with time zone": "timestamptz",
}

# Fallback when PyPrivacyCore is not installed. Matches whole name tokens, so
# ``customer_id`` is not personal data but ``email`` and ``first_name`` are.
_PII_PATTERNS = (
    ("contact", re.compile(r"(^|_)(e_?mail|phone|mobile|msisdn|fax)($|_)")),
    (
        "identity",
        re.compile(r"(^|_)(first|last|full|middle|given|family|sur)_?name($|_)|^name$"),
    ),
    (
        "identity",
        re.compile(
            r"(^|_)(ssn|nin|passport|national_id|tax_id|driver_?licen[cs]e)($|_)"
        ),
    ),
    (
        "location",
        re.compile(
            r"(^|_)(address|street|postcode|zip(_?code)?|lat(itude)?|lon(gitude)?|geo)($|_)"
        ),
    ),
    (
        "online_identifier",
        re.compile(r"(^|_)(ip(_?address)?|device_id|cookie_id|idfa|gaid)($|_)"),
    ),
    (
        "demographic",
        re.compile(r"(^|_)(dob|birth_?date|date_of_birth|gender|age)($|_)"),
    ),
    ("financial", re.compile(r"(^|_)(iban|card_?number|pan|account_number)($|_)")),
    (
        "special_category",
        re.compile(r"(^|_)(health|diagnosis|religion|ethnicity|biometric|sexual)"),
    ),
)


def classify_column(name: str) -> str | None:
    """Personal-data category for a column name, or None.

    Uses PyPrivacyCore's classifier when it is installed (the family's single
    classifier), otherwise a conservative name heuristic.
    """
    try:
        from pyprivacycore import classify_field  # type: ignore[import-not-found]
    except ImportError:
        lowered = name.lower()
        for category, pattern in _PII_PATTERNS:
            if pattern.search(lowered):
                return category
        return None
    result = classify_field(name)
    return None if result.category == "unclassified" else result.category


# -- manifest helpers --------------------------------------------------------------


def resource_id(unique_id: str, node: Mapping[str, Any] | None = None) -> str:
    parts = unique_id.split(".")
    kind = parts[0]
    if kind == "source":
        return "dbt.source:" + ".".join(parts[-2:])
    name = (node or {}).get("name") or parts[-1]
    return f"dbt.{kind}:{name}"


def dataset_id(node: Mapping[str, Any]) -> str:
    """The warehouse relation as a family-wide ``dataset:`` id."""
    if node.get("resource_type") == "source":
        return "dataset:" + (node.get("identifier") or node["name"])
    return "dataset:" + (node.get("alias") or node["name"])


def _meta(node: Mapping[str, Any]) -> dict[str, Any]:
    meta = dict(node.get("meta") or {})
    meta.update((node.get("config") or {}).get("meta") or {})
    return meta


def _code(node: Mapping[str, Any]) -> str:
    return node.get("raw_code") or node.get("raw_sql") or ""


def _truthy(value: Any) -> bool:
    return value is True or (
        isinstance(value, str) and value.lower() in ("true", "yes", "1")
    )


class Project:
    def __init__(
        self, manifest: Mapping[str, Any], catalog: Mapping[str, Any] | None = None
    ) -> None:
        self.manifest = manifest
        self.nodes: dict[str, Any] = dict(manifest.get("nodes") or {})
        self.sources: dict[str, Any] = dict(manifest.get("sources") or {})
        self.exposures: dict[str, Any] = dict(manifest.get("exposures") or {})
        self.child_map: dict[str, list[str]] = dict(manifest.get("child_map") or {})
        self.parent_map: dict[str, list[str]] = dict(manifest.get("parent_map") or {})
        self.catalog_nodes: dict[str, Any] = {}
        if catalog:
            self.catalog_nodes.update(catalog.get("nodes") or {})
            self.catalog_nodes.update(catalog.get("sources") or {})

    def node(self, unique_id: str) -> Mapping[str, Any]:
        return (
            self.nodes.get(unique_id)
            or self.sources.get(unique_id)
            or self.exposures.get(unique_id)
            or {}
        )

    def data_nodes(self) -> Iterable[tuple[str, Mapping[str, Any]]]:
        for uid, node in sorted(self.nodes.items()):
            if node.get("resource_type") in ("model", "snapshot", "seed"):
                yield uid, node
        yield from sorted(self.sources.items())

    def columns(self, unique_id: str) -> list[str]:
        node = self.node(unique_id)
        names = {
            c.get("name") or k: None for k, c in (node.get("columns") or {}).items()
        }
        for key, col in (
            (self.catalog_nodes.get(unique_id) or {}).get("columns") or {}
        ).items():
            names.setdefault(col.get("name") or key, None)
        return [n for n in names if n]

    def catalog_types(self, unique_id: str) -> dict[str, str]:
        cols = (self.catalog_nodes.get(unique_id) or {}).get("columns") or {}
        return {
            (c.get("name") or k).lower(): str(c.get("type") or "")
            for k, c in cols.items()
        }

    def downstream(self, unique_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Models, snapshots and exposures fed by ``unique_id``, with distance."""
        seen = {unique_id}
        queue = deque([(unique_id, 0)])
        out: list[dict[str, Any]] = []
        while queue and len(out) < limit:
            current, distance = queue.popleft()
            for child in sorted(self.child_map.get(current, ())):
                if child in seen or child.startswith(("test.", "unit_test.")):
                    continue
                seen.add(child)
                relation = "exposure" if child.startswith("exposure.") else "downstream"
                out.append(
                    {
                        "id": resource_id(child, self.node(child)),
                        "relation": relation,
                        "distance": distance + 1,
                    }
                )
                queue.append((child, distance + 1))
        return out

    def descendants(self, unique_id: str) -> set[str]:
        seen: set[str] = set()
        stack = list(self.child_map.get(unique_id, ()))
        while stack:
            current = stack.pop()
            if current not in seen:
                seen.add(current)
                stack.extend(self.child_map.get(current, ()))
        return seen

    def ancestors(self, unique_id: str) -> list[str]:
        seen: set[str] = set()
        stack = list(self.parent_map.get(unique_id, ()))
        while stack:
            current = stack.pop()
            if current in seen:
                continue
            seen.add(current)
            stack.extend(self.parent_map.get(current, ()))
        return sorted(seen)

    def related(self, unique_id: str) -> list[dict[str, Any]]:
        node = self.node(unique_id)
        same = (
            [{"id": dataset_id(node), "relation": "same_as"}]
            if node.get("name")
            else []
        )
        return same + self.downstream(unique_id)

    def path(self, unique_id: str) -> str | None:
        return self.node(unique_id).get("original_file_path")


# -- rules ---------------------------------------------------------------------------


_MAX_FILTER = re.compile(
    r">=?\s*\(?\s*select\s+(coalesce\s*\(\s*)?max\s*\(", re.IGNORECASE
)
_LOOKBACK = re.compile(
    r"interval|dateadd|date_add|date_sub|datediff|timestamp_sub|timestampadd|"
    r"lookback|var\s*\(|-\s*\d|\bdays?\b|\bhours?\b",
    re.IGNORECASE,
)


def check_incremental(doc: PaifDocument, project: Project) -> int:
    n = 0
    for uid, node in project.data_nodes():
        cfg = node.get("config") or {}
        if (
            node.get("resource_type") != "model"
            or cfg.get("materialized") != "incremental"
        ):
            continue
        n += 1
        rid, code, path = resource_id(uid, node), _code(node), project.path(uid)
        strategy = (cfg.get("incremental_strategy") or "").lower()
        related = project.related(uid)
        if strategy == "append":
            doc.add(
                "DBT.INCREMENTAL.APPEND_ONLY",
                "medium",
                "idempotency",
                rid,
                f"{node['name']} appends without a key: a rerun or a replayed window inserts the same rows again",
                evidence={"incremental_strategy": strategy},
                recommendation="Use merge or delete+insert with a unique_key, or make the filter exclude rows already loaded.",
                related=related,
                path=path,
            )
        elif not cfg.get("unique_key") and strategy not in (
            "insert_overwrite",
            "microbatch",
        ):
            doc.add(
                "DBT.INCREMENTAL.NO_UNIQUE_KEY",
                "high",
                "idempotency",
                rid,
                f"{node['name']} is incremental with no unique_key: updated and late rows are inserted as duplicates",
                evidence={"incremental_strategy": strategy or "default"},
                recommendation="Set unique_key to the model's grain so reruns and late updates merge instead of duplicating.",
                related=related,
                path=path,
            )
        if strategy != "microbatch" and code and "is_incremental" not in code:
            doc.add(
                "DBT.INCREMENTAL.NO_INCREMENTAL_FILTER",
                "high",
                "idempotency",
                rid,
                f"{node['name']} never calls is_incremental(): every run reprocesses the whole source",
                recommendation="Wrap the new-rows filter in {% if is_incremental() %} ... {% endif %}.",
                related=related,
                path=path,
            )
        if strategy == "microbatch":
            if not cfg.get("lookback"):
                doc.add(
                    "DBT.INCREMENTAL.MICROBATCH_NO_LOOKBACK",
                    "low",
                    "late_data",
                    rid,
                    f"{node['name']} uses microbatch with no lookback: events that arrive after their batch ran are missed",
                    recommendation="Set lookback to the number of batches late events can still arrive in.",
                    related=related,
                    path=path,
                )
        elif _MAX_FILTER.search(code):
            block = code[_MAX_FILTER.search(code).start() :][:400]
            if not _LOOKBACK.search(block):
                doc.add(
                    "DBT.INCREMENTAL.NO_LOOKBACK",
                    "medium",
                    "late_data",
                    rid,
                    f"{node['name']} loads rows newer than max() of the target with no lookback: "
                    "late-arriving events older than the high-water mark are skipped for good",
                    evidence={"filter": " ".join(block.split())[:160]},
                    recommendation="Subtract the allowed lateness from the high-water mark and rely on unique_key to merge the overlap.",
                    related=related,
                    path=path,
                )
        if (cfg.get("on_schema_change") or "ignore") == "ignore":
            doc.add(
                "DBT.INCREMENTAL.SCHEMA_CHANGE_IGNORED",
                "low",
                "schema_evolution",
                rid,
                f"{node['name']} ignores schema changes: new source columns never reach the table",
                evidence={
                    "on_schema_change": cfg.get("on_schema_change")
                    or "ignore (default)"
                },
                recommendation="Set on_schema_change to append_new_columns or fail.",
                related=related,
                path=path,
            )
    return n


def check_snapshots(doc: PaifDocument, project: Project) -> int:
    n = 0
    for uid, node in project.data_nodes():
        if node.get("resource_type") != "snapshot":
            continue
        n += 1
        cfg = node.get("config") or {}
        rid, path, related = (
            resource_id(uid, node),
            project.path(uid),
            project.related(uid),
        )
        strategy = cfg.get("strategy")
        if not cfg.get("unique_key"):
            doc.add(
                "DBT.SNAPSHOT.NO_UNIQUE_KEY",
                "high",
                "scd_integrity",
                rid,
                f"Snapshot {node['name']} has no unique_key: versions cannot be tied to a business key",
                recommendation="Set unique_key to the source's business key.",
                related=related,
                path=path,
            )
        if strategy == "timestamp" and not cfg.get("updated_at"):
            doc.add(
                "DBT.SNAPSHOT.NO_UPDATED_AT",
                "high",
                "scd_integrity",
                rid,
                f"Snapshot {node['name']} uses the timestamp strategy without updated_at",
                recommendation="Set updated_at to a column that changes on every update.",
                related=related,
                path=path,
            )
        if strategy == "check" and cfg.get("check_cols") == "all":
            doc.add(
                "DBT.SNAPSHOT.CHECK_ALL_COLUMNS",
                "low",
                "scd_integrity",
                rid,
                f"Snapshot {node['name']} versions on every column, so volatile columns create spurious versions",
                recommendation="List the columns whose change should create a new version.",
                related=related,
                path=path,
            )
        hard = cfg.get("hard_deletes") or (
            "invalidate" if _truthy(cfg.get("invalidate_hard_deletes")) else "ignore"
        )
        if hard == "ignore":
            doc.add(
                "DBT.SNAPSHOT.HARD_DELETES_IGNORED",
                "medium",
                "scd_integrity",
                rid,
                f"Snapshot {node['name']} keeps rows deleted at the source as current forever "
                "(an erasure at the source is not reflected either)",
                evidence={"hard_deletes": hard},
                recommendation="Set hard_deletes: invalidate (or invalidate_hard_deletes: true on older dbt).",
                related=related,
                path=path,
            )
    return n


def _declared_pii(node: Mapping[str, Any]) -> set[str]:
    declared: set[str] = set()
    meta = _meta(node)
    for key in ("pii", "personal_data", "pii_columns"):
        value = meta.get(key)
        if isinstance(value, (list, tuple)):
            declared.update(str(v).lower() for v in value)
    for name, col in (node.get("columns") or {}).items():
        cmeta = dict(col.get("meta") or {})
        tags = {str(t).lower() for t in (col.get("tags") or [])}
        if any(
            _truthy(cmeta.get(k)) for k in ("pii", "personal_data", "sensitive")
        ) or tags & {"pii", "personal_data"}:
            declared.add((col.get("name") or name).lower())
    return declared


def check_privacy(doc: PaifDocument, project: Project) -> int:
    n = 0
    pii_nodes: dict[str, list[str]] = {}
    exposure_candidates: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for uid, node in project.data_nodes():
        rid, related, path = (
            resource_id(uid, node),
            project.related(uid),
            project.path(uid),
        )
        found = {c: cat for c in project.columns(uid) if (cat := classify_column(c))}
        declared = _declared_pii(node)
        found.update(
            {c: "declared" for c in declared if c not in {k.lower() for k in found}}
        )
        if not found:
            if node.get("resource_type") in ("model", "snapshot"):
                doc.check("pii", rid, True)
            continue
        n += 1
        pii_nodes[uid] = sorted(found)
        categories = sorted(set(found.values()))
        undeclared = sorted(c for c in found if c.lower() not in declared)
        privacy = {
            "personal_data": True,
            "categories": categories,
            "special_category": "special_category" in categories,
        }
        if undeclared:
            doc.add(
                "DBT.PRIVACY.UNDECLARED_PII",
                "medium",
                "privacy",
                rid,
                f"{node['name']} has columns that look like personal data but are not declared: {', '.join(undeclared)}",
                evidence={"columns": undeclared, "categories": categories},
                recommendation="Mark them with meta: {pii: true} (and in privacy/processing.yaml), or drop or mask them.",
                related=related,
                privacy=privacy,
                discriminator=",".join(undeclared),
                path=path,
            )
        else:
            doc.add(
                "DBT.PRIVACY.PERSONAL_DATA",
                "info",
                "privacy",
                rid,
                f"{node['name']} holds declared personal data ({', '.join(sorted(found))})",
                evidence={"columns": sorted(found), "categories": categories},
                related=related,
                privacy=privacy,
                path=path,
            )
        if node.get("resource_type") in ("model", "snapshot", "seed", "source"):
            doc.check("pii", rid, not undeclared)
        meta = _meta(node)
        if not any(
            k in meta for k in ("retention", "retention_days", "retention_period")
        ):
            doc.add(
                "DBT.PRIVACY.NO_RETENTION",
                "low",
                "retention",
                rid,
                f"{node['name']} holds personal data with no retention period declared",
                recommendation="Declare meta.retention_days and delete or anonymise rows past it (GDPR Art. 5(1)(e)).",
                related=related,
                privacy=privacy,
                path=path,
            )
        if node.get("resource_type") == "snapshot":
            doc.add(
                "DBT.SNAPSHOT.PII_HISTORY",
                "high",
                "retention",
                rid,
                f"Snapshot {node['name']} keeps every past version of personal data ({', '.join(sorted(found))})",
                recommendation="Erasure must also delete or anonymise history rows; snapshot only the columns you need.",
                related=related,
                privacy=privacy,
                path=path,
            )
        for rel in project.downstream(uid):
            if rel["relation"] == "exposure":
                exposure_candidates.append((uid, rel, privacy))
    # Report personal data reaching an exposure once, from the PII node nearest
    # to it: upstream copies of the same columns are the same exposure path.
    for uid, rel, privacy in exposure_candidates:
        nearer = any(
            other != uid and r["id"] == rel["id"] and other in project.descendants(uid)
            for other, r, _ in exposure_candidates
        )
        if nearer:
            continue
        node = project.node(uid)
        exposure = next(
            (e for k, e in project.exposures.items() if resource_id(k, e) == rel["id"]),
            {},
        )
        if any(k in _meta(exposure) for k in ("personal_data", "pii", "purpose")):
            continue
        doc.add(
            "DBT.PRIVACY.PII_TO_EXPOSURE",
            "medium",
            "privacy",
            resource_id(uid, node),
            f"Personal data in {node['name']} reaches exposure {exposure.get('name', rel['id'])}, "
            "which declares no purpose",
            evidence={
                "exposure": rel["id"],
                "distance": rel["distance"],
                "columns": pii_nodes.get(uid, []),
            },
            recommendation="Declare meta.purpose on the exposure, or keep personal data out of it.",
            related=[rel],
            privacy=privacy,
            discriminator=rel["id"],
            path=project.path(uid),
        )
    # A model processed for a declared purpose must read through a consent filter.
    for uid, node in project.data_nodes():
        purpose = _meta(node).get("purpose")
        if not purpose or node.get("resource_type") == "source":
            continue
        rid = resource_id(uid, node)
        consented = any(
            _truthy(_meta(project.node(a)).get("consent"))
            or "consent"
            in {str(t).lower() for t in (project.node(a).get("tags") or [])}
            or "consent" in (project.node(a).get("name") or "").lower()
            for a in [uid, *project.ancestors(uid)]
        )
        doc.check("consent", rid, consented)
        if not consented:
            doc.add(
                "DBT.CONSENT.NO_CONSENT_SOURCE",
                "high",
                "consent",
                rid,
                f"{node['name']} is used for purpose '{purpose}' but nothing upstream filters by consent",
                evidence={"purpose": purpose},
                recommendation="Join a consent model (meta: {consent: true}) and keep only subjects who granted this purpose.",
                related=project.related(uid),
                privacy={"personal_data": uid in pii_nodes, "categories": []},
                discriminator=str(purpose),
                path=project.path(uid),
            )
    return n


def _norm_type(value: str) -> str:
    base = re.sub(r"\(.*\)", "", value.strip().lower()).strip()
    return _TYPE_ALIASES.get(base, base)


def check_datatypes(doc: PaifDocument, project: Project) -> int:
    n = 0
    for uid, node in project.data_nodes():
        if node.get("resource_type") not in ("model", "snapshot"):
            continue
        declared = {
            (c.get("name") or k).lower(): c["data_type"]
            for k, c in (node.get("columns") or {}).items()
            if c.get("data_type")
        }
        if not declared:
            continue
        rid, path, related = (
            resource_id(uid, node),
            project.path(uid),
            project.related(uid),
        )
        contract = (
            (node.get("config") or {}).get("contract") or node.get("contract") or {}
        )
        if not _truthy(contract.get("enforced")):
            doc.add(
                "DBT.CONTRACT.NOT_ENFORCED",
                "low",
                "data_quality",
                rid,
                f"{node['name']} declares column types but its contract is not enforced, so they are documentation only",
                recommendation="Set contract: {enforced: true} so dbt fails the build on a type mismatch.",
                related=related,
                path=path,
            )
        actual = project.catalog_types(uid)
        if not actual:
            continue
        n += 1
        problems = []
        for column, dtype in sorted(declared.items()):
            if column not in actual:
                problems.append(column)
                doc.add(
                    "DBT.COLUMN.MISSING",
                    "high",
                    "schema_evolution",
                    rid,
                    f"{node['name']}.{column} is declared but not in the warehouse",
                    evidence={"column": column, "declared": dtype},
                    recommendation="Rebuild the model or remove the column from its YAML.",
                    related=related,
                    discriminator=column,
                    path=path,
                )
            elif _norm_type(dtype) != _norm_type(actual[column]):
                problems.append(column)
                doc.add(
                    "DBT.DATATYPE.MISMATCH",
                    "high",
                    "data_quality",
                    rid,
                    f"{node['name']}.{column} is declared {dtype} but the warehouse has {actual[column]}",
                    evidence={
                        "column": column,
                        "declared": dtype,
                        "actual": actual[column],
                    },
                    recommendation="Cast in the model's SQL or correct the declared data_type.",
                    related=related,
                    discriminator=column,
                    path=path,
                )
        doc.check("datatypes", rid, not problems)
    return n


def _seconds(rule: Mapping[str, Any] | None) -> int | None:
    if not rule or rule.get("count") is None or rule.get("period") not in _PERIOD:
        return None
    return int(rule["count"]) * _PERIOD[rule["period"]]


def check_freshness(
    doc: PaifDocument, project: Project, sources: Mapping[str, Any] | None
) -> int:
    results = {r["unique_id"]: r for r in (sources or {}).get("results", [])}
    for uid, node in sorted(project.sources.items()):
        configured = (node.get("freshness") or {}) and node.get("loaded_at_field")
        if not configured and uid not in results:
            doc.add(
                "DBT.FRESHNESS.NOT_CONFIGURED",
                "low",
                "freshness",
                resource_id(uid, node),
                f"Source {node.get('source_name')}.{node['name']} has no freshness check, so its freshness cannot be scored",
                recommendation="Add loaded_at_field and freshness.warn_after/error_after.",
                related=project.related(uid),
                path=project.path(uid),
            )
    for uid, result in sorted(results.items()):
        node = project.node(uid)
        rid = resource_id(uid, node)
        criteria = result.get("criteria") or {}
        sla = _seconds(criteria.get("error_after")) or _seconds(
            criteria.get("warn_after")
        )
        if result.get("max_loaded_at"):
            doc.fresh(
                rid,
                result["max_loaded_at"],
                sla_seconds=sla,
                observed_at=result.get("snapshotted_at"),
            )
        status = result.get("status")
        if status in ("warn", "error", "runtime error"):
            doc.add(
                "DBT.FRESHNESS." + ("WARN" if status == "warn" else "ERROR"),
                "medium" if status == "warn" else "high",
                "freshness",
                rid,
                f"Source {rid.split(':', 1)[1]} freshness is {status}"
                + (
                    f": last loaded {result['max_loaded_at_time_ago_in_s'] / 3600:.1f}h ago"
                    if result.get("max_loaded_at_time_ago_in_s")
                    else ""
                ),
                evidence={
                    k: result.get(k)
                    for k in (
                        "max_loaded_at",
                        "snapshotted_at",
                        "max_loaded_at_time_ago_in_s",
                    )
                    if k in result
                },
                recommendation="Check the loader feeding this source before trusting downstream models.",
                related=project.related(uid),
            )
    return len(results)


def check_runs(
    doc: PaifDocument, project: Project, run_results: Mapping[str, Any] | None
) -> int:
    if not run_results:
        return 0
    attested: dict[tuple[str, str], bool] = {}
    for result in run_results.get("results", []):
        uid = result.get("unique_id", "")
        status = result.get("status")
        node = project.node(uid)
        if uid.startswith(("model.", "snapshot.", "seed.")):
            rid = resource_id(uid, node)
            rows = (result.get("adapter_response") or {}).get("rows_affected")
            if isinstance(rows, int):
                doc.count(rid, rows)
            if status == "error":
                doc.add(
                    "DBT.RUN.FAILED",
                    "high",
                    "execution",
                    rid,
                    f"{rid.split(':', 1)[1]} failed to build: {(result.get('message') or '')[:200]}",
                    recommendation="Fix the build error; everything downstream is stale until it succeeds.",
                    related=project.related(uid),
                )
        elif uid.startswith("test.") and status in ("pass", "fail", "warn", "error"):
            kind = {"unique": "uniqueness", "not_null": "nullability"}.get(
                (node.get("test_metadata") or {}).get("name") or ""
            )
            target = node.get("attached_node") or next(
                iter((node.get("depends_on") or {}).get("nodes") or []), None
            )
            if kind and target:
                key = (kind, resource_id(target, project.node(target)))
                attested[key] = attested.get(key, True) and status == "pass"
    for (kind, rid), passed in sorted(attested.items()):
        doc.check(kind, rid, passed, detail="dbt test results")
    return len(run_results.get("results", []))


# -- engine reports ------------------------------------------------------------------


_RISK = {"DANGEROUS": "high", "AT_RISK": "medium"}
_PRIORITY = {"CRITICAL": "high", "HIGH": "medium", "MEDIUM": "low", "LOW": "info"}


def add_analyze(
    doc: PaifDocument, project: Project, payload: Mapping[str, Any]
) -> None:
    for test in payload.get("tests", []):
        target = test.get("attached_node") or test["test_id"]
        rid = resource_id(target, project.node(target))
        evidence = {
            k: test.get(k)
            for k in (
                "test_id",
                "test_type",
                "failure_probability",
                "runs",
                "failures",
                "last_run_failed",
            )
        }
        severity = _RISK.get(test.get("risk_level", ""))
        if severity:
            doc.add(
                "DBT.TEST." + test["risk_level"],
                severity,
                "test_reliability",
                rid,
                f"Test {test['name']} is {test['risk_level'].lower().replace('_', ' ')}: {test.get('note', '')}",
                evidence=evidence,
                recommendation="Investigate the failing rows before the next deploy.",
                related=project.related(target),
                discriminator=test["test_id"],
            )
        if test.get("flaky"):
            doc.add(
                "DBT.TEST.FLAKY",
                "medium",
                "test_reliability",
                rid,
                f"Test {test['name']} flips between pass and fail",
                evidence=evidence,
                recommendation="Find the nondeterminism (late data, ordering, timezones) or quarantine the test.",
                discriminator=test["test_id"],
            )


def add_coverage(
    doc: PaifDocument, project: Project, payload: Mapping[str, Any]
) -> None:
    for gap in payload.get("gaps", []):
        severity = _PRIORITY.get(gap.get("priority", ""), "info")
        uid = gap["model_id"]
        doc.add(
            "DBT.COVERAGE.GAP",
            severity,
            "test_coverage",
            resource_id(uid, project.node(uid)),
            f"{gap['model_name']} has no {', '.join(gap['missing_test_types'])} test",
            evidence={
                k: gap.get(k)
                for k in (
                    "missing_test_types",
                    "covered_test_types",
                    "risk_score",
                    "bi_dependencies",
                    "downstream_models",
                )
            },
            recommendation="; ".join(gap.get("recommended_tests") or []) or None,
            related=project.related(uid),
            path=project.path(uid),
        )


def add_drift(doc: PaifDocument, project: Project, payload: Mapping[str, Any]) -> None:
    for node in payload.get("drift", []):
        uid = node["unique_id"]
        rid = resource_id(uid, project.node(uid))
        for column in node.get("removed_columns") or []:
            doc.add(
                "DBT.SCHEMA.COLUMN_REMOVED",
                "high",
                "schema_evolution",
                rid,
                f"{rid.split(':', 1)[1]}.{column} was removed since the baseline catalog",
                evidence={"column": column},
                related=project.related(uid),
                discriminator=column,
            )
        for change in node.get("type_changes") or []:
            doc.add(
                "DBT.SCHEMA.TYPE_CHANGED",
                "high",
                "schema_evolution",
                rid,
                f"{rid.split(':', 1)[1]}.{change['column']} changed type {change['old_type']} -> {change['new_type']}",
                evidence=dict(change),
                related=project.related(uid),
                discriminator=change["column"],
            )
        if node.get("added_columns"):
            doc.add(
                "DBT.SCHEMA.COLUMNS_ADDED",
                "info",
                "schema_evolution",
                rid,
                f"{rid.split(':', 1)[1]} gained columns: {', '.join(node['added_columns'])}",
                evidence={"columns": node["added_columns"]},
                discriminator="added",
            )


def add_cost(doc: PaifDocument, project: Project, payload: Mapping[str, Any]) -> None:
    """Every optimization the cost engine found, as info/low findings.

    These are forecasts from catalog sizes and a list price, so they never
    exceed ``low``: they inform, they do not gate a deploy.
    """
    for opt in payload.get("optimizations", []):
        uid = opt.get("attached_model") or ""
        savings = opt.get("estimated_savings_usd_per_scan")
        doc.add(
            "DBT.COST." + str(opt.get("optimization_type", "optimize")).upper(),
            "low" if (savings or 0) >= 0.01 else "info",
            "cost",
            resource_id(uid, project.node(uid))
            if uid
            else "dbt.test:" + opt["test_name"],
            opt.get("recommendation") or f"Test {opt['test_name']} can be made cheaper",
            evidence={
                "test_name": opt.get("test_name"),
                "basis_bytes": opt.get("basis_bytes"),
                "estimated_savings_usd_per_scan": savings,
                "price_per_tb_usd": payload.get("price_per_tb_usd"),
                "note": payload.get("note"),
            },
            discriminator=str(opt.get("test_name")),
        )


def build(
    doc: PaifDocument,
    manifest: Mapping[str, Any],
    *,
    catalog: Mapping[str, Any] | None = None,
    run_results: Mapping[str, Any] | None = None,
    sources: Mapping[str, Any] | None = None,
    analyze: Mapping[str, Any] | None = None,
    coverage: Mapping[str, Any] | None = None,
    drift: Mapping[str, Any] | None = None,
    cost: Mapping[str, Any] | None = None,
) -> dict[str, int]:
    project = Project(manifest, catalog)
    stats = {
        "incremental_models": check_incremental(doc, project),
        "snapshots": check_snapshots(doc, project),
        "nodes_with_personal_data": check_privacy(doc, project),
        "models_type_checked": check_datatypes(doc, project),
        "sources_with_freshness": check_freshness(doc, project, sources),
        "run_results": check_runs(doc, project, run_results),
    }
    if analyze:
        add_analyze(doc, project, analyze)
    if coverage:
        add_coverage(doc, project, coverage)
    if drift:
        add_drift(doc, project, drift)
    if cost:
        add_cost(doc, project, cost)
    return stats


def loads(text: str | None) -> dict[str, Any] | None:
    return json.loads(text) if text and text.strip() else None


def summary_lines(doc: PaifDocument, stats: Mapping[str, int]) -> Sequence[str]:
    by: dict[str, int] = {}
    for f in doc.findings:
        by[f["severity"]] = by.get(f["severity"], 0) + 1
    counts = ", ".join(
        f"{k}={by[k]}" for k in ("critical", "high", "medium", "low", "info") if k in by
    )
    lines = [
        f"PyDBTGuard check: {len(doc.findings)} findings ({counts or 'none'})",
        "  " + ", ".join(f"{k.replace('_', ' ')}={v}" for k, v in stats.items()),
    ]
    order = {s: i for i, s in enumerate(("critical", "high", "medium", "low", "info"))}
    for f in sorted(
        doc.findings,
        key=lambda f: (order[f["severity"]], f["rule_id"], f["resource"]["id"]),
    ):
        lines.append(
            f"  [{f['severity']:<8}] {f['rule_id']} {f['resource']['id']}: {f['message']}"
        )
    return lines
