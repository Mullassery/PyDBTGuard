# Changelog

## [Unreleased]

## [2.5.0] - 2026-12-14

### Added
- `pydbtguard family [--json] [--inbox DIR] [--no-probe]`: which tools of the Data Pipeline
  Reliability & Quality family are installed (versions, what each covers, and any found on
  `PATH` that cannot run), which pipeline phases none of them covers, and each tool's newest
  report in the findings inbox. Every PAIF report carries the same view under
  `provenance.family` (`PAIF_FAMILY=0` leaves it out).
- `pydbtguard check` runs every dbt-side analysis and writes text or PAIF (`--format paif
  --output PATH --fail-on SEVERITY`; exit 0/1/2): test reliability and coverage, incremental
  model and snapshot (SCD2) configuration, undeclared PII and PII reaching exposures, contracts
  and catalog types, schema drift against `--baseline-catalog`, source freshness, row counts and
  dbt test outcomes. Findings carry lineage (`same_as dataset:`, `downstream`, `exposure`).
  Part of the Data Pipeline Reliability & Quality family: findings are written as PAIF 1.0, the family's shared format, and with `PAIF_OUTPUT_DIR` set a copy goes to the family's inbox, where PyTaskWireCheck merges them.
- Optional local DuckDB connector (`duckdb` extra) with real read-only
  validation and fetches against temporary DuckDB databases.
- Optional Postgres connector skeleton (`postgres` extra, `psycopg`) for a
  local server. Tests require `PYDBTGUARD_TEST_POSTGRES_DSN` and skip with an
  explicit reason when no server or driver is available.
- `pydbtguard query --warehouse duckdb|postgres` plus `--dsn`/`DATABASE_URL`
  for Postgres. The existing `--connector`/`--database` SQLite path remains.
- Tests cover real DuckDB reads and query validation; Postgres tests never fake
  success and skip cleanly.

### Fixed
- A release with no PyPI publishing method configured (no `PYPI_API_TOKEN` secret, no trusted
  publisher) now fails, saying what is missing. Before, it passed green with nothing on PyPI.
- Reports are scoped by dbt project, so checking a second project no longer replaces the first
  one's findings in the inbox. A failed PAIF write exits 2 with the path, not a traceback.

### Changed
- `pydbtguard connectors` now lists DuckDB and Postgres as available optional
  plugins; Snowflake, BigQuery, Redshift, and MySQL remain explicitly unwired.

## [2.3.0] - 2026-10-20
### Added
- Warehouse-connector plugin interface (`pydbtguard.connectors.WarehouseConnector`)
  with programmatic registration and the `pydbtguard.warehouse_connectors`
  entry-point group.
- Real local SQLite connector (stdlib `sqlite3`, opened read-only) used by the
  new `pydbtguard query` command to validate a query or fetch a small table.
- `pydbtguard connectors` lists available local plugins and explicitly unwired
  warehouses (Snowflake, BigQuery, Redshift, Postgres, MySQL, DuckDB).
- Tests use temporary SQLite databases; live warehouses remain unwired.

## [2.2.0] - 2026-10-19
### Added
- `pydbtguard diff --format markdown` for PR comments/job summaries. The
  composite CI action now uses Markdown. Tests cover the renderer.

## [2.1.0] - 2026-10-19
### Added
- `pydbtguard diff BASE_MANIFEST CURRENT_MANIFEST`: manifest-only
  `state:modified` view. Reports added/removed/modified models and
  added/removed tests, plus tests attached to or depending on changed models.
  `--fail-on-change` exits 1 for CI. No warehouse connection.
- Tests in `tests/test_manifest_diff.py`.

## [2.0.0] - 2026-10-12
### Added
- Full rewrite from scratch: hybrid Rust + Python (artifact-only)
- Core analysis: analyze, coverage, blast-radius, cost, history, freshness, drift
- Thin PyO3 bindings with JSON boundary
- Python CLI + artifact discovery + append-only history store
- Realistic dbt fixtures + Rust integration + Python e2e tests

### Changed
- Honest scoring: unknown → no fabricated probability/score
- Cost: only price adapters that bill per byte; null for unknown
- Lineage uses dbt child_map; coverage uses depends_on
- Version bumped to 2.0.0 everywhere

### Removed
- Dead/unused legacy modules, warehouse runtime queries from analysis path (left as non-goal)
