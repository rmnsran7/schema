"""Exporter for GDB Schema Mapper. See CLAUDE.md contract B5 (/api/export)
and BUILD_PLAN.md Chunk 7.

Public function:
    export(project, source_schema, issues, force=False) -> dict
        {"ok": bool, "written": int, "warnings": [str], ...}

Data flow: read the source layer in pyarrow record batches via
pyogrio.raw.open_arrow -> run the compiled transform plan on each batch
(backend.transforms.execute_plan) -> assemble a batch in target-field order,
casting each column to the declared target FieldType -> write with
pyogrio.write_arrow (driver="OpenFileGDB"), first batch creating the layer,
subsequent batches appended. Geometry is passed through unchanged (WKB
binary column), with geometry_type/crs taken from the SOURCE layer.

Field metadata promotion (verified against the GDAL 3.12 bundled with
pyogrio 0.13 in this repo's venv): GDAL's OGRLayer::CreateFieldFromArrowSchema
honors per-field Arrow schema metadata keys "GDAL:OGR:width",
"GDAL:OGR:alternative_name", "GDAL:OGR:nullable", "GDAL:OGR:default" and
"GDAL:OGR:domain_name", so text width / alias / nullability / defaults /
domain assignment ride along the pure-pyogrio write path with NO osgeo
dependency. (Quirks: string-typed defaults are dropped by the OpenFileGDB
driver on this path — numeric defaults persist; a domain_name referencing a
domain that does not exist in the gdb is silently ignored. See
KNOWN_ISSUES.md.) Because of this, the ogr per-feature fallback write path
suggested in BUILD_PLAN.md is unnecessary and was intentionally not
implemented — pyogrio.write_arrow is the single write path.

osgeo is only needed for one thing: CREATING field domains in the target gdb
(gdal.Dataset.AddFieldDomain — pyogrio has no domain API). That import is
wrapped; when osgeo is missing (as in this dev venv, see KNOWN_ISSUES.md)
domain creation is skipped with the warning "domains skipped (gdal not
installed)" and everything else proceeds normally. The osgeo path is written
to the documented GDAL/OGR Python API but is NOT execution-tested here.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Iterator

import pyarrow as pa
import pyarrow.compute as pc
import pyogrio
import pyogrio.raw

from backend.models import (
    DomainSchema,
    FieldSchema,
    FieldType,
    LayerSchema,
    MappingProject,
    ValidationIssue,
)
from backend.transforms import (
    REGISTRY,
    ExecContext,
    PlanStep,
    compile_plan,
    execute_plan,
    infer_output_type,
    strip_domain_dictionaries,
)

BATCH_SIZE = 65536

_ARROW_TYPE: dict[FieldType, pa.DataType] = {
    FieldType.INT16: pa.int16(),
    FieldType.INT32: pa.int32(),
    FieldType.INT64: pa.int64(),
    FieldType.FLOAT32: pa.float32(),
    FieldType.FLOAT64: pa.float64(),
    FieldType.TEXT: pa.string(),
    FieldType.DATE: pa.date32(),
    FieldType.DATETIME: pa.timestamp("us"),
    FieldType.GUID: pa.string(),
    FieldType.BLOB: pa.binary(),
    FieldType.UNKNOWN: pa.string(),
}

_NUMERIC_TYPES = {
    FieldType.INT16,
    FieldType.INT32,
    FieldType.INT64,
    FieldType.FLOAT32,
    FieldType.FLOAT64,
}

# produced type -> set of existing-target types considered fully safe.
_COMPAT_OK: dict[FieldType, set[FieldType]] = {
    FieldType.INT16: {FieldType.INT16, FieldType.INT32, FieldType.INT64,
                      FieldType.FLOAT32, FieldType.FLOAT64},
    FieldType.INT32: {FieldType.INT32, FieldType.INT64, FieldType.FLOAT64},
    FieldType.INT64: {FieldType.INT64},
    FieldType.FLOAT32: {FieldType.FLOAT32, FieldType.FLOAT64},
    FieldType.FLOAT64: {FieldType.FLOAT64},
    FieldType.TEXT: {FieldType.TEXT, FieldType.GUID},
    FieldType.GUID: {FieldType.GUID, FieldType.TEXT},
    FieldType.DATE: {FieldType.DATE, FieldType.DATETIME},
    FieldType.DATETIME: {FieldType.DATETIME, FieldType.DATE},
    FieldType.BLOB: {FieldType.BLOB},
}


# ---------------------------------------------------------------------------
# Chain output-type inference (for existing-mode compatibility checks)
# ---------------------------------------------------------------------------


def _infer_plan_output_types(
    plan: list[tuple[str, list[PlanStep]]], source_schema: LayerSchema
) -> dict[str, FieldType]:
    """Best-effort FieldType each target chain produces, walking PlanSteps."""
    src_types = {f.name: f.type for f in source_schema.fields}
    result: dict[str, FieldType] = {}
    memo: dict[str, FieldType] = {}
    for target_field, steps in plan:
        for step in steps:
            if step.node_id in memo:
                continue
            input_types: list[FieldType] = []
            for kind, name in step.input_refs:
                if kind == "src":
                    input_types.append(src_types.get(name, FieldType.UNKNOWN))
                else:
                    input_types.append(memo.get(name, FieldType.UNKNOWN))
            if step.op in REGISTRY:
                try:
                    t = infer_output_type(step.op, step.params, input_types)
                except Exception:
                    t = FieldType.UNKNOWN
            else:  # compile_plan's passthrough pseudo-op
                t = input_types[0] if input_types else FieldType.UNKNOWN
            memo[step.node_id] = t
        result[target_field] = memo[steps[-1].node_id]
    return result


def _compat(produced: FieldType, existing: FieldType) -> str:
    """'ok' | 'warn' | 'error' for writing a produced type into an existing field."""
    if produced == existing:
        return "ok"
    if existing in _COMPAT_OK.get(produced, set()):
        return "ok"
    if produced == FieldType.UNKNOWN:
        return "warn"  # e.g. python_expr output; cast at write time, best effort
    if produced in _NUMERIC_TYPES and existing in _NUMERIC_TYPES:
        return "warn"  # narrowing numeric cast: lossy but plausible
    return "error"


# ---------------------------------------------------------------------------
# Domain creation (osgeo-only feature, gracefully skipped without gdal)
# ---------------------------------------------------------------------------


def _ensure_domains(gdb_path: Path, domains: list[DomainSchema], warnings: list[str]) -> None:
    """Create the given field domains in the target gdb (creating the gdb
    itself if needed). Requires osgeo; degrades to a warning without it.

    NOTE: not execution-tested in this dev venv (osgeo unavailable, see
    KNOWN_ISSUES.md); written against the documented GDAL/OGR Python API
    (gdal.Dataset.AddFieldDomain, ogr.CreateCoded/RangeFieldDomain).
    """
    if not domains:
        return
    try:
        from osgeo import gdal, ogr  # type: ignore
    except ImportError:
        _ensure_domains_arcpy(gdb_path, domains, warnings)
        return

    gdal.UseExceptions()

    _OGR_TYPE = {
        FieldType.INT16: ogr.OFTInteger,
        FieldType.INT32: ogr.OFTInteger,
        FieldType.INT64: ogr.OFTInteger64,
        FieldType.FLOAT32: ogr.OFTReal,
        FieldType.FLOAT64: ogr.OFTReal,
        FieldType.TEXT: ogr.OFTString,
        FieldType.GUID: ogr.OFTString,
        FieldType.DATE: ogr.OFTDate,
        FieldType.DATETIME: ogr.OFTDateTime,
    }
    _OGR_SUBTYPE = {
        FieldType.INT16: getattr(ogr, "OFSTInt16", 0),
        FieldType.FLOAT32: getattr(ogr, "OFSTFloat32", 0),
    }

    try:
        if not gdb_path.exists():
            # Create an empty gdb first (ogr driver), then reopen with the
            # gdal API in update mode: AddFieldDomain lives on gdal.Dataset,
            # not on the ogr.DataSource that CreateDataSource returns.
            drv = ogr.GetDriverByName("OpenFileGDB")
            ds_create = drv.CreateDataSource(str(gdb_path))
            if ds_create is None:
                warnings.append(f"gdal: failed to create {gdb_path} for domains")
                return
            ds_create = None  # close

        ds = gdal.OpenEx(str(gdb_path), gdal.OF_VECTOR | gdal.OF_UPDATE)
        if ds is None:
            warnings.append(f"gdal: failed to open {gdb_path} to create domains")
            return
        try:
            existing = set(ds.GetFieldDomainNames() or [])
            for d in domains:
                if d.name in existing:
                    continue
                ogr_type = _OGR_TYPE.get(d.field_type)
                if ogr_type is None:
                    warnings.append(
                        f"domain {d.name!r} skipped: unsupported field_type {d.field_type.value}"
                    )
                    continue
                ogr_subtype = _OGR_SUBTYPE.get(d.field_type, getattr(ogr, "OFSTNone", 0))
                if d.kind == "coded":
                    fd = ogr.CreateCodedFieldDomain(
                        d.name, "", ogr_type, ogr_subtype, dict(d.coded_values or {})
                    )
                else:  # range
                    rng = d.range or [0.0, 0.0]
                    fd = ogr.CreateRangeFieldDomain(
                        d.name, "", ogr_type, ogr_subtype,
                        float(rng[0]), True, float(rng[1]), True,
                    )
                if not ds.AddFieldDomain(fd):
                    warnings.append(f"gdal: AddFieldDomain failed for {d.name!r}")
        finally:
            ds = None  # close/flush
    except Exception as ex:  # pragma: no cover - not exercised without osgeo
        warnings.append(f"gdal: domain creation failed: {ex}")


def _ensure_domains_arcpy(gdb_path: Path, domains: list[DomainSchema], warnings: list[str]) -> None:
    """Second-tier fallback for domain creation when osgeo is missing: shell
    out to ArcGIS Pro's arcpy (backend/arcpy_bridge.py). Degrades to the
    original "domains skipped" warning when ArcGIS Pro isn't installed.
    NOT execution-tested in this dev venv (no ArcGIS Pro here) — see
    KNOWN_ISSUES.md."""
    from backend import arcpy_bridge

    if not arcpy_bridge.is_available():
        warnings.append("domains skipped (gdal not installed)")
        return
    try:
        warnings.extend(
            arcpy_bridge.create_domains(str(gdb_path), [d.model_dump() for d in domains])
        )
        warnings.append("domains created via arcpy fallback (gdal not installed)")
    except Exception as ex:
        warnings.append(f"domains skipped (gdal not installed; arcpy fallback failed: {ex})")


def _post_assign_domains_arcpy(
    gdb_path: Path, layer: str, write_fields: list[FieldSchema], warnings: list[str]
) -> None:
    """After the layer is written, bind field->domain via arcpy when osgeo is
    absent. With osgeo present the GDAL:OGR:domain_name metadata handles this
    at layer creation; the arcpy-created-domain + pyogrio-write combination is
    unverified on real GDAL builds, so an idempotent AssignDomainToField pass
    makes the binding certain. No-op unless fields declare domains, osgeo is
    missing, and ArcGIS Pro is available."""
    field_domains = {f.name: f.domain for f in write_fields if f.domain}
    if not field_domains:
        return
    try:
        import osgeo  # type: ignore # noqa: F401
        return
    except ImportError:
        pass
    from backend import arcpy_bridge

    if not arcpy_bridge.is_available():
        return
    try:
        warnings.extend(arcpy_bridge.assign_domains(str(gdb_path), layer, field_domains))
    except Exception as ex:
        warnings.append(f"arcpy: domain assignment failed: {ex}")


# ---------------------------------------------------------------------------
# Arrow schema construction for the target layer
# ---------------------------------------------------------------------------


def _sql_literal(value: Any, ftype: FieldType) -> str:
    """Format a FieldSchema.default as the OGR SQL-style literal that
    GDAL:OGR:default expects (strings single-quoted, numbers bare)."""
    if ftype in (FieldType.TEXT, FieldType.GUID) or isinstance(value, str):
        escaped = str(value).replace("'", "''")
        return f"'{escaped}'"
    return str(value)


def _target_arrow_field(fs: FieldSchema, warnings: list[str]) -> pa.Field:
    """Build the pyarrow field (with GDAL:OGR:* metadata) for a target field."""
    meta: dict[str, str] = {}
    if fs.type == FieldType.TEXT and fs.length:
        meta["GDAL:OGR:width"] = str(int(fs.length))
    if fs.alias:
        meta["GDAL:OGR:alternative_name"] = fs.alias
    if not fs.nullable:
        meta["GDAL:OGR:nullable"] = "false"
    if fs.default is not None:
        meta["GDAL:OGR:default"] = _sql_literal(fs.default, fs.type)
        if fs.type in (FieldType.TEXT, FieldType.GUID):
            warnings.append(
                f"field {fs.name!r}: string default may not persist "
                "(OpenFileGDB drops string defaults on the arrow write path)"
            )
    if fs.domain:
        meta["GDAL:OGR:domain_name"] = fs.domain
    return pa.field(fs.name, _ARROW_TYPE[fs.type], nullable=True, metadata=meta or None)


def _cast_column(arr: pa.Array, ftype: FieldType, field_name: str) -> pa.Array:
    target_type = _ARROW_TYPE[ftype]
    if arr.type == target_type:
        return arr
    try:
        return pc.cast(arr, target_type, safe=False)
    except Exception as ex:
        raise ValueError(
            f"cannot cast values for target field {field_name!r} "
            f"from {arr.type} to {target_type} ({ftype.value}): {ex}"
        ) from ex


def _issue(code: str, message: str, field: str | None = None) -> ValidationIssue:
    return ValidationIssue(
        severity="error", code=code, message=message,
        edge_id=None, node_id=None, field=field, affected_count=None, samples=[],
    )


def _refuse(issues: list[ValidationIssue], warnings: list[str]) -> dict:
    return {
        "ok": False,
        "written": 0,
        "warnings": warnings,
        "issues": [i.model_dump() for i in issues],
    }


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def export(
    project: MappingProject,
    source_schema: LayerSchema,
    issues: list[ValidationIssue],
    force: bool = False,
) -> dict:
    """Run the export described by `project`. Returns a dict per contract B5:
    {"ok": True, "written": n, "warnings": [...]} on success, or
    {"ok": False, "written": 0, "warnings": [...], "issues": [...]} when
    refused (validation errors without force=True, or target problems found
    at export time). Raises ValueError for malformed projects.
    """
    warnings: list[str] = []

    # -- gate on validation errors ------------------------------------------
    errors = [i for i in issues if i.severity == "error"]
    if errors and not force:
        return _refuse(list(issues), warnings)
    if errors and force:
        warnings.append(f"forced export despite {len(errors)} validation error(s)")

    target = project.target
    target_path = Path(target.gdb_path)

    # -- compile the transform plan -----------------------------------------
    plan = compile_plan(project)  # raises ValueError on a broken graph
    mapped_fields = [name for name, _ in plan]
    if not mapped_fields:
        raise ValueError("project maps no target fields; nothing to export")

    # -- resolve the target field list ---------------------------------------
    # write_fields: FieldSchema list in the exact column order we will write.
    if target.mode == "new":
        if target.schema_ is None:
            raise ValueError('target.mode is "new" but target.schema is missing')
        write_fields = list(target.schema_.fields)
        declared = {f.name for f in write_fields}
        missing = [n for n in mapped_fields if n not in declared]
        if missing:
            raise ValueError(
                f"mapped target field(s) not in target schema: {', '.join(missing)}"
            )
        unmapped = [f.name for f in write_fields if f.name not in set(mapped_fields)]
        if unmapped:
            warnings.append(
                "unmapped target field(s) filled with NULL: " + ", ".join(unmapped)
            )
        if target_path.exists():
            try:
                existing_layers = {str(r[0]) for r in pyogrio.list_layers(str(target_path))}
            except Exception as ex:
                raise ValueError(f"cannot open target gdb {target.gdb_path!r}: {ex}") from ex
            if target.layer in existing_layers:
                return _refuse(
                    [_issue(
                        "TARGET_LAYER_EXISTS",
                        f'layer {target.layer!r} already exists in {target.gdb_path!r} '
                        '(mode "new" never overwrites; delete it or use mode "existing")',
                    )],
                    warnings,
                )
    else:  # mode == "existing"
        refusals = _check_existing_target(project, source_schema, plan, warnings)
        if refusals:
            return _refuse(refusals, warnings)
        existing_schema = _read_existing_layer_schema(target.gdb_path, target.layer)
        mapped_set = set(mapped_fields)
        # only mapped columns are written; appending a subset is fine (other
        # fields become NULL) and we NEVER touch the existing schema.
        write_fields = [f for f in existing_schema.fields if f.name in mapped_set]

    field_types = {f.name: f.type for f in write_fields}

    # -- domains (osgeo-only; skipped with a warning otherwise) ---------------
    if target.mode == "new":
        _ensure_domains(target_path, target.domains, warnings)
    elif target.domains:
        warnings.append('domains ignored for mode "existing" (schema is never modified)')

    # -- stream: read -> transform -> write ----------------------------------
    ctx_domain_maps = {dm.id: dm for dm in project.domain_maps}
    expected = source_schema.feature_count
    total = 0
    first_write = target.mode == "new"  # existing mode always appends

    with pyogrio.raw.open_arrow(
        project.source.gdb_path,
        layer=project.source.layer,
        batch_size=BATCH_SIZE,
        use_pyarrow=True,
    ) as (meta, reader):
        geom_name = meta.get("geometry_name") or None
        geometry_type = meta.get("geometry_type") or None
        crs = meta.get("crs") or None

        out_schema = _build_output_schema(write_fields, geom_name, warnings)

        def _write(tbl: pa.Table, append: bool) -> None:
            pyogrio.write_arrow(
                tbl,
                str(target_path),
                layer=target.layer,
                driver="OpenFileGDB",
                geometry_name=geom_name,
                geometry_type=geometry_type,
                crs=crs,
                append=append,
            )

        for batch in _iter_batches(reader):
            if batch.num_rows == 0:
                continue
            attr_names = [n for n in batch.schema.names if n != geom_name]
            # GDAL dictionary-encodes source fields that have a coded domain
            # (values = domain descriptions); strip that so transforms and
            # casts see the raw stored codes, never the description strings.
            attr_batch = strip_domain_dictionaries(batch.select(attr_names))
            ctx = ExecContext(domain_maps=ctx_domain_maps, source_batch=attr_batch)
            outputs = execute_plan(plan, attr_batch, ctx)

            columns: list[pa.Array] = []
            for fs in write_fields:
                arr = outputs.get(fs.name)
                if arr is None:
                    columns.append(pa.nulls(batch.num_rows, type=_ARROW_TYPE[fs.type]))
                else:
                    if isinstance(arr, pa.ChunkedArray):
                        arr = arr.combine_chunks()
                    columns.append(_cast_column(arr, field_types[fs.name], fs.name))
            if geom_name is not None:
                geom_arr = batch.column(geom_name)
                if geom_arr.type != pa.binary():
                    geom_arr = geom_arr.cast(pa.binary())
                columns.append(geom_arr)

            _write(pa.Table.from_arrays(columns, schema=out_schema), append=not first_write)
            first_write = False
            total += batch.num_rows
            print(f"written {total} / {expected}", flush=True)

        if total == 0 and target.mode == "new":
            # empty source: still create the target layer with the right schema
            empty_cols = [pa.array([], type=f.type) for f in out_schema]
            _write(pa.Table.from_arrays(empty_cols, schema=out_schema), append=False)
            print(f"written 0 / {expected}", flush=True)

    if target.mode == "new":
        _post_assign_domains_arcpy(target_path, target.layer, write_fields, warnings)

    return {"ok": True, "written": total, "warnings": warnings}


def _iter_batches(reader: pa.RecordBatchReader) -> Iterator[pa.RecordBatch]:
    while True:
        try:
            yield reader.read_next_batch()
        except StopIteration:
            return


def _build_output_schema(
    write_fields: list[FieldSchema], geom_name: str | None, warnings: list[str]
) -> pa.Schema:
    fields = [_target_arrow_field(fs, warnings) for fs in write_fields]
    if geom_name is not None:
        fields.append(pa.field(geom_name, pa.binary()))
    return pa.schema(fields)


# ---------------------------------------------------------------------------
# Existing-target verification
# ---------------------------------------------------------------------------


def _read_existing_layer_schema(gdb_path: str, layer: str) -> LayerSchema:
    from backend.schema_reader import read_schema

    schema = read_schema(gdb_path)
    for lyr in schema.layers:
        if lyr.name == layer:
            return lyr
    raise ValueError(f"layer {layer!r} not found in {gdb_path!r}")


def _check_existing_target(
    project: MappingProject,
    source_schema: LayerSchema,
    plan: list[tuple[str, list[PlanStep]]],
    warnings: list[str],
) -> list[ValidationIssue]:
    """Verify target layer exists and every mapped field exists with a
    compatible type. Returns error issues (empty list == OK)."""
    target = project.target
    path = Path(target.gdb_path)
    if not path.exists():
        return [_issue(
            "TARGET_GDB_MISSING",
            f'target gdb {target.gdb_path!r} does not exist (mode "existing" never creates it)',
        )]
    try:
        layer_schema = _read_existing_layer_schema(target.gdb_path, target.layer)
    except ValueError as ex:
        return [_issue("TARGET_LAYER_MISSING", str(ex))]

    existing_types = {f.name: f.type for f in layer_schema.fields}
    produced_types = _infer_plan_output_types(plan, source_schema)

    problems: list[ValidationIssue] = []
    for field_name, _steps in plan:
        if field_name not in existing_types:
            problems.append(_issue(
                "TARGET_FIELD_MISSING",
                f"mapped target field {field_name!r} does not exist in existing layer "
                f"{target.layer!r} (existing schema is never modified)",
                field=field_name,
            ))
            continue
        produced = produced_types.get(field_name, FieldType.UNKNOWN)
        verdict = _compat(produced, existing_types[field_name])
        if verdict == "error":
            problems.append(_issue(
                "TARGET_TYPE_INCOMPATIBLE",
                f"target field {field_name!r} has type {existing_types[field_name].value} "
                f"but the mapping produces {produced.value}; add a cast transform",
                field=field_name,
            ))
        elif verdict == "warn":
            warnings.append(
                f"target field {field_name!r}: mapping produces {produced.value}, "
                f"existing field is {existing_types[field_name].value}; values will be "
                "cast (possibly lossy)"
            )
    return problems


# ---------------------------------------------------------------------------
# Acceptance test: python -m backend.exporter <src.gdb> <layer> <out.gdb>
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import shutil

    from backend.models import Edge, SourceRef, TargetRef, TransformNode
    from backend.schema_reader import read_schema

    if len(sys.argv) != 4:
        print("usage: python -m backend.exporter <src.gdb> <layer> <out.gdb>", file=sys.stderr)
        sys.exit(1)
    src_gdb, src_layer, out_gdb = sys.argv[1], sys.argv[2], sys.argv[3]

    src_schema_model = read_schema(src_gdb)
    src_layer_schema = next((l for l in src_schema_model.layers if l.name == src_layer), None)
    if src_layer_schema is None:
        print(f"layer {src_layer!r} not found in {src_gdb!r}", file=sys.stderr)
        sys.exit(1)

    # Pick a text field for the upper-case transform + up to two more fields
    # to pass through unchanged.
    text_field = next((f for f in src_layer_schema.fields if f.type == FieldType.TEXT), None)
    if text_field is None:
        print("source layer has no text field for the acceptance test", file=sys.stderr)
        sys.exit(1)
    passthrough = [f for f in src_layer_schema.fields if f.name != text_field.name][:2]

    upper_name = text_field.name + "_UP"
    target_fields = [
        FieldSchema(name=upper_name, type=FieldType.TEXT, length=120,
                    alias="Uppercased " + text_field.name, nullable=True,
                    default=None, domain=None),
    ] + [f.model_copy(deep=True) for f in passthrough]

    test_project = MappingProject(
        version=1,
        source=SourceRef(gdb_path=src_gdb, layer=src_layer),
        target=TargetRef(
            mode="new",
            gdb_path=out_gdb,
            layer="Roads_Export",
            schema=LayerSchema(
                name="Roads_Export",
                geometry_type=src_layer_schema.geometry_type,
                crs=src_layer_schema.crs,
                feature_count=0,
                fields=target_fields,
            ),
            domains=[],
        ),
        nodes=[TransformNode(id="n_upper", kind="transform", op="upper", params={})],
        edges=[
            Edge(id="e1", from_="src:" + text_field.name, to="node:n_upper:in"),
            Edge(id="e2", from_="node:n_upper:out", to="tgt:" + upper_name),
        ] + [
            Edge(id=f"ep{i}", from_="src:" + f.name, to="tgt:" + f.name)
            for i, f in enumerate(passthrough)
        ],
    )

    # 1) refusal path: a fake error issue with force=False must block the export
    fake_error = ValidationIssue(
        severity="error", code="FAKE_TEST_ERROR", message="synthetic blocker",
        edge_id=None, node_id=None, field=None, affected_count=None, samples=[],
    )
    blocked = export(test_project, src_layer_schema, [fake_error], force=False)
    assert blocked["ok"] is False and blocked["written"] == 0, blocked
    assert not Path(out_gdb).exists(), "refused export must not write anything"
    print("refusal path OK:", {k: blocked[k] for k in ("ok", "written")},
          "issue codes:", [i["code"] for i in blocked["issues"]])

    # 2) real export (fresh output)
    if Path(out_gdb).exists():
        shutil.rmtree(out_gdb)
    result = export(test_project, src_layer_schema, [], force=False)
    print("export result:", result)
    assert result["ok"] is True, result

    # 3) read back and verify
    info = pyogrio.read_info(out_gdb, layer="Roads_Export", force_feature_count=True)
    print("readback info: features =", info["features"], "crs =", info["crs"],
          "geometry_type =", info["geometry_type"], "fields =", list(info["fields"]))
    assert info["features"] == result["written"]

    _meta_out, out_table = pyogrio.read_arrow(out_gdb, layer="Roads_Export")
    _meta_src, src_table = pyogrio.read_arrow(src_gdb, layer=src_layer)
    got = out_table.column(upper_name).to_pylist()
    expected_vals = [
        None if v is None else v.upper()
        for v in src_table.column(text_field.name).to_pylist()
    ]
    assert got == expected_vals, "upper-case transform not applied correctly"
    non_null = [(g, e) for g, e in zip(got, expected_vals) if g is not None][:3]
    print(f"upper-case verified on {sum(1 for g in got if g is not None)} non-null rows; "
          f"spot checks: {non_null}")
    for f in passthrough:
        assert out_table.column(f.name).to_pylist() == src_table.column(f.name).to_pylist(), \
            f"passthrough field {f.name} mismatch"
    print("passthrough fields verified:", [f.name for f in passthrough])
    print("acceptance test PASSED")
