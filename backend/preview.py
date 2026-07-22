"""Preview engine for GDB Schema Mapper. See CLAUDE.md contract B5
(/api/preview response shape) and BUILD_PLAN.md Chunk 6.

Reads the first `n` rows of the source layer via pyogrio's Arrow path,
compiles + executes the MappingProject's transform graph against that batch,
and returns a JSON-safe dict matching the /api/preview contract:

    {"columns": [...], "rows": [[...], ...], "intermediates": {node_id: [...]},
     "errors": {target_field: msg}}   # "errors" key only present if any chain failed

Design notes (see report to caller for the full rationale):
- Each target field's chain (as returned by compile_plan) is executed with
  its own execute_plan() call in its own try/except, so a failure in one
  target column's transform chain does not take down the whole preview.
  A fresh `collector` dict is passed to each call and merged into the
  response's "intermediates"; since execute_plan's memoization is local to
  a single call, a node shared by two different target chains gets
  recomputed once per chain that uses it. For preview-sized batches (<=100
  rows) this recomputation is cheap and is an acceptable tradeoff for
  per-column error isolation.
- JSON-safety: pyarrow's `Array.to_pylist()` already converts most scalar
  types (ints/floats/strings/None, and Arrow nulls) to native Python. On
  top of that we explicitly convert `datetime`/`date` -> `.isoformat()`,
  `bytes` -> base64-encoded string (chosen over the literal "<blob>" so the
  UI could theoretically round-trip/display something meaningful), and a
  non-null float NaN -> None (Arrow nulls already come back as None from
  to_pylist(), but a real NaN value is distinct from a null and JSON has no
  NaN literal, so it must be caught explicitly with math.isnan()).
"""
from __future__ import annotations

import base64
import math
import sys
from datetime import date, datetime
from typing import Any

import pyarrow as pa
import pyogrio

from backend.models import MappingProject
from backend.transforms import (
    ExecContext,
    compile_plan,
    execute_plan,
    strip_domain_dictionaries,
)


def _json_safe_scalar(v: Any) -> Any:
    """Convert a single pyarrow-derived Python scalar into a JSON-safe value."""
    if v is None:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, bytes):
        return base64.b64encode(v).decode("ascii")
    return v


def _json_safe_list(arr: pa.Array | pa.ChunkedArray) -> list[Any]:
    return [_json_safe_scalar(v) for v in arr.to_pylist()]


def _read_first_n_rows(gdb_path: str, layer: str, n: int) -> pa.RecordBatch:
    """Read up to the first `n` features of `layer` (no geometry) as a single
    pyarrow RecordBatch, using pyogrio's max_features to limit the row count
    at the source rather than reading the whole layer and slicing.
    """
    _meta, table = pyogrio.read_arrow(
        gdb_path, layer=layer, read_geometry=False, max_features=n
    )
    # Coded-domain fields arrive dictionary-encoded from GDAL (values are the
    # domain descriptions); strip to the raw stored codes before transforms.
    table = strip_domain_dictionaries(table)
    table = table.combine_chunks()
    batches = table.to_batches()
    if not batches:
        # 0-row table (empty layer, or n == 0): build an empty batch with the
        # right schema so downstream code can still rely on a RecordBatch.
        return pa.RecordBatch.from_arrays(
            [pa.array([], type=f.type) for f in table.schema], schema=table.schema
        )
    # After combine_chunks(), every column has exactly one chunk, so all
    # columns share the same offsets/length and to_batches() collapses to a
    # single batch.
    return batches[0]


def preview(project: MappingProject, n: int = 100) -> dict:
    """Run `project`'s transform graph against the first `n` rows of the
    source layer and return the /api/preview response dict (contract B5).
    """
    batch = _read_first_n_rows(project.source.gdb_path, project.source.layer, n)
    n_rows = batch.num_rows

    ctx = ExecContext(
        domain_maps={dm.id: dm for dm in project.domain_maps},
        source_batch=batch,
    )

    plan = compile_plan(project)  # list[(target_field, list[PlanStep])]

    columns: list[str] = []
    column_values: dict[str, list[Any]] = {}
    intermediates: dict[str, list[Any]] = {}
    errors: dict[str, str] = {}

    for target_field, steps in plan:
        columns.append(target_field)
        collector: dict[str, pa.Array] = {}
        try:
            result = execute_plan([(target_field, steps)], batch, ctx, collector=collector)
            arr = result[target_field]
            column_values[target_field] = _json_safe_list(arr)
            for node_id, node_arr in collector.items():
                intermediates[node_id] = _json_safe_list(node_arr)
        except Exception as ex:  # noqa: BLE001 - isolate per-column failures by design
            msg = str(ex)
            errors[target_field] = msg
            column_values[target_field] = [f"ERROR: {msg}"] * n_rows

    rows: list[list[Any]] = [
        [column_values[c][i] for c in columns] for i in range(n_rows)
    ]

    response: dict[str, Any] = {
        "columns": columns,
        "rows": rows,
        "intermediates": intermediates,
    }
    if errors:
        response["errors"] = errors
    return response


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("usage: python -m backend.preview <gdb_path> <layer>", file=sys.stderr)
        sys.exit(1)

    gdb_path, layer = sys.argv[1], sys.argv[2]

    def _as_list(info: dict[str, Any], key: str) -> list[Any]:
        val = info.get(key)
        return list(val) if val is not None else []

    schema_info = pyogrio.read_info(gdb_path, layer=layer, force_feature_count=True)
    field_names = _as_list(schema_info, "fields")
    dtypes = _as_list(schema_info, "dtypes")
    text_field = None
    for name, dtype in zip(field_names, dtypes):
        if str(dtype).lower() in ("object", "str", "string") or str(dtype).startswith("<U"):
            text_field = str(name)
            break
    if text_field is None and field_names:
        text_field = str(field_names[0])
    if text_field is None:
        print("layer has no fields to build a trivial acceptance-test project", file=sys.stderr)
        sys.exit(1)

    from backend.models import Edge, SourceRef, TargetRef, TransformNode

    test_project = MappingProject(
        version=1,
        source=SourceRef(gdb_path=gdb_path, layer=layer),
        target=TargetRef(mode="new", gdb_path="C:/fake/out.gdb", layer="FakeTarget"),
        nodes=[TransformNode(id="n_upper", kind="transform", op="upper", params={})],
        edges=[
            Edge(id="e1", from_="src:" + text_field, to="node:n_upper:in"),
            Edge(id="e2", from_="node:n_upper:out", to="tgt:" + text_field),
        ],
    )

    resp = preview(test_project, n=100)
    print(f"source field used: {text_field}")
    print(f"n rows returned: {len(resp['rows'])}")
    print("columns:", resp["columns"])
    print("first 10 rows:", resp["rows"][:10])
    print("intermediates (first 10 of upper node):", resp["intermediates"]["n_upper"][:10])
    if "errors" in resp:
        print("errors:", resp["errors"])
