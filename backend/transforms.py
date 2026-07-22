"""Transform registry + execution engine. See CLAUDE.md contract B4.

Public API (imported by validation.py, preview.py, exporter.py — keep names
and signatures stable):
    REGISTRY, registry_json()
    ExecContext, apply_op(op, params, inputs, ctx, batch_len=None)
    infer_output_type(op, params, input_types)
    PlanStep, compile_plan(project), execute_plan(plan, batch, ctx, collector=None)
    strip_domain_dictionaries(batch_or_table), strip_domain_dictionaries_reader(reader)
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Any, Literal

import pyarrow as pa
import pyarrow.compute as pc

from backend.models import DomainMap, FieldType, MappingProject, parse_endpoint

# ---------------------------------------------------------------------------
# FieldType <-> pyarrow type mapping
# ---------------------------------------------------------------------------

_FIELD_TYPE_TO_ARROW: dict[FieldType, pa.DataType] = {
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


def _arrow_type_for(ft: str) -> pa.DataType:
    return _FIELD_TYPE_TO_ARROW[FieldType(ft)]


# ---------------------------------------------------------------------------
# GDAL coded-domain dictionary decoding (applies to every source read path)
# ---------------------------------------------------------------------------
# GDAL's Arrow stream (what pyogrio uses for all reads) exposes a field that
# carries a coded-value domain as a DICTIONARY-encoded array: the storage
# buffer holds the raw stored codes (which double as dictionary positions)
# and the attached dictionary holds the domain DESCRIPTIONS ("True"/"False"
# etc.) — see AddDictToSchema in GDAL's ogrlayerarrow.cpp. Left as-is, the
# descriptions leak into transforms/casts (e.g. "cannot cast 'True' to
# int16" at export). This mapper operates on raw stored values only —
# domains are display metadata — so every read path strips the encoding by
# keeping the indices (== the raw codes) and dropping the description
# dictionary.


def _stripped_field(f: pa.Field) -> pa.Field:
    if pa.types.is_dictionary(f.type):
        return pa.field(f.name, f.type.index_type, nullable=True, metadata=f.metadata)
    return f


def _stripped_schema(schema: pa.Schema) -> pa.Schema:
    return pa.schema([_stripped_field(f) for f in schema], metadata=schema.metadata)


def strip_domain_dictionaries(
    data: pa.RecordBatch | pa.Table,
) -> pa.RecordBatch | pa.Table:
    """Replace every dictionary-encoded column with its raw index values
    (the stored coded-domain codes). No-op when nothing is dictionary-encoded.
    NULL slots are preserved (the validity bitmap lives on the index array).
    """
    if not any(pa.types.is_dictionary(f.type) for f in data.schema):
        return data
    out_schema = _stripped_schema(data.schema)
    columns: list[pa.Array | pa.ChunkedArray] = []
    for i, f in enumerate(data.schema):
        col = data.column(i)
        if pa.types.is_dictionary(f.type):
            if isinstance(col, pa.ChunkedArray):
                col = pa.chunked_array(
                    [c.indices for c in col.chunks], type=f.type.index_type
                )
            else:
                col = col.indices
        columns.append(col)
    if isinstance(data, pa.RecordBatch):
        return pa.RecordBatch.from_arrays(list(columns), schema=out_schema)
    return pa.Table.from_arrays(list(columns), schema=out_schema)


def strip_domain_dictionaries_reader(
    reader: pa.RecordBatchReader,
) -> pa.RecordBatchReader:
    """Wrap a RecordBatchReader so every batch comes out dictionary-free.
    Returns the reader unchanged when its schema has no dictionary fields."""
    schema = reader.schema
    if not any(pa.types.is_dictionary(f.type) for f in schema):
        return reader

    def _gen():
        for batch in reader:
            yield strip_domain_dictionaries(batch)

    return pa.RecordBatchReader.from_batches(_stripped_schema(schema), _gen())


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------


@dataclass
class OpSpec:
    name: str
    label: str
    kind: Literal["transform", "script"]
    n_inputs_min: int
    n_inputs_max: int
    params_schema: dict[str, dict[str, Any]]
    input_types: list[str]  # FieldType values, or "any"
    output_type: str  # FieldType value, "same_as_input", or "text"


def _p(type_: str, default: Any = None, required: bool = False) -> dict[str, Any]:
    return {"type": type_, "default": default, "required": required}


REGISTRY: dict[str, OpSpec] = {
    "trim": OpSpec(
        name="trim", label="Trim whitespace", kind="transform",
        n_inputs_min=1, n_inputs_max=1, params_schema={},
        input_types=["text"], output_type="text",
    ),
    "upper": OpSpec(
        name="upper", label="Upper case", kind="transform",
        n_inputs_min=1, n_inputs_max=1, params_schema={},
        input_types=["text"], output_type="text",
    ),
    "lower": OpSpec(
        name="lower", label="Lower case", kind="transform",
        n_inputs_min=1, n_inputs_max=1, params_schema={},
        input_types=["text"], output_type="text",
    ),
    "replace": OpSpec(
        name="replace", label="Replace substring", kind="transform",
        n_inputs_min=1, n_inputs_max=1,
        params_schema={"find": _p("str", required=True), "repl": _p("str", required=True)},
        input_types=["text"], output_type="text",
    ),
    "concat": OpSpec(
        name="concat", label="Concatenate", kind="transform",
        n_inputs_min=2, n_inputs_max=4,
        params_schema={"separator": _p("str", default="")},
        input_types=["any"], output_type="text",
    ),
    "split_part": OpSpec(
        name="split_part", label="Split part", kind="transform",
        n_inputs_min=1, n_inputs_max=1,
        params_schema={
            "separator": _p("str", required=True),
            "index": _p("int", required=True),
        },
        input_types=["text"], output_type="text",
    ),
    "cast": OpSpec(
        name="cast", label="Cast type", kind="transform",
        n_inputs_min=1, n_inputs_max=1,
        params_schema={"to": _p("FieldType", required=True)},
        input_types=["any"], output_type="params.to",
    ),
    "round": OpSpec(
        name="round", label="Round", kind="transform",
        n_inputs_min=1, n_inputs_max=1,
        params_schema={"digits": _p("int", default=0)},
        input_types=["int16", "int32", "int64", "float32", "float64"],
        output_type="same_as_input",
    ),
    "constant": OpSpec(
        name="constant", label="Constant value", kind="transform",
        n_inputs_min=0, n_inputs_max=0,
        params_schema={"value": _p("any", required=True), "type": _p("FieldType", required=True)},
        input_types=[], output_type="params.type",
    ),
    "coalesce": OpSpec(
        name="coalesce", label="Coalesce", kind="transform",
        n_inputs_min=2, n_inputs_max=2, params_schema={},
        input_types=["any"], output_type="same_as_input",
    ),
    "date_format": OpSpec(
        name="date_format", label="Format date", kind="transform",
        n_inputs_min=1, n_inputs_max=1,
        params_schema={"fmt": _p("str", required=True)},
        input_types=["date", "datetime"], output_type="text",
    ),
    "date_parse": OpSpec(
        name="date_parse", label="Parse date", kind="transform",
        n_inputs_min=1, n_inputs_max=1,
        params_schema={"fmt": _p("str", required=True)},
        input_types=["text"], output_type="datetime",
    ),
    "domain_map": OpSpec(
        name="domain_map", label="Domain value map", kind="transform",
        n_inputs_min=1, n_inputs_max=1,
        params_schema={"map_id": _p("str", required=True), "out_type": _p("FieldType", required=True)},
        input_types=["any"], output_type="params.out_type",
    ),
    "python_expr": OpSpec(
        name="python_expr", label="Python expression", kind="script",
        n_inputs_min=1, n_inputs_max=1,
        params_schema={"code": _p("str", required=True)},
        input_types=["any"], output_type="unknown",
    ),
}


def registry_json() -> list[dict[str, Any]]:
    return [asdict(spec) for spec in REGISTRY.values()]


def infer_output_type(op: str, params: dict[str, Any], input_types: list[FieldType]) -> FieldType:
    spec = REGISTRY.get(op)
    if spec is None:
        raise ValueError(f"unknown transform op: {op!r}")
    ot = spec.output_type
    if ot == "same_as_input":
        return input_types[0] if input_types else FieldType.UNKNOWN
    if ot == "params.to":
        return FieldType(params["to"])
    if ot == "params.type":
        return FieldType(params["type"])
    if ot == "params.out_type":
        return FieldType(params["out_type"])
    if ot == "unknown":
        return FieldType.UNKNOWN
    # fixed FieldType value, e.g. "text" or "datetime"
    return FieldType(ot)


# ---------------------------------------------------------------------------
# Execution context
# ---------------------------------------------------------------------------


@dataclass
class ExecContext:
    domain_maps: dict[str, DomainMap] = field(default_factory=dict)
    source_batch: pa.RecordBatch | None = None


def _to_array(x: pa.Array | pa.ChunkedArray) -> pa.Array:
    if isinstance(x, pa.ChunkedArray):
        return x.combine_chunks()
    return x


def _split_part(input_arr: pa.Array, params: dict[str, Any]) -> pa.Array:
    separator = params["separator"]
    index = params["index"]
    parts_list = pc.split_pattern(input_arr, pattern=separator).to_pylist()
    out: list[str | None] = []
    for parts in parts_list:
        if parts is None:
            out.append(None)
        elif 0 <= index < len(parts):
            out.append(parts[index])
        else:
            out.append(None)
    return pa.array(out, type=pa.string())


def _domain_map(input_arr: pa.Array, params: dict[str, Any], ctx: ExecContext) -> pa.Array:
    map_id = params["map_id"]
    out_type = FieldType(params["out_type"])
    dm = ctx.domain_maps.get(map_id)
    if dm is None:
        raise ValueError(f"domain_map: unknown map_id {map_id!r}")
    value_map = dm.value_map
    unmapped_policy = dm.unmapped

    values = input_arr.to_pylist()
    str_out: list[str | None] = []
    offending: list[Any] = []
    for v in values:
        if v is None:
            str_out.append(None)
            continue
        key = str(v)
        if key in value_map:
            str_out.append(value_map[key])
        elif unmapped_policy == "null":
            str_out.append(None)
        elif unmapped_policy == "passthrough":
            str_out.append(str(v))
        elif unmapped_policy == "error":
            offending.append(v)
            str_out.append(None)
        else:
            raise ValueError(f"domain_map: unknown unmapped policy {unmapped_policy!r}")

    if offending:
        sample = offending[:5]
        raise ValueError(
            f"domain_map {map_id!r}: {len(offending)} unmapped value(s), "
            f"examples: {sample}"
        )

    str_arr = pa.array(str_out, type=pa.string())
    if out_type == FieldType.TEXT:
        return str_arr
    return pc.cast(str_arr, _arrow_type_for(out_type.value), safe=False)


_PY_EXPR_NAMESPACE_BASE = {
    "math": math,
    "re": re,
    "str": str,
    "int": int,
    "float": float,
    "round": round,
    "len": len,
    "datetime": datetime,
}


def _python_expr(input_arr: pa.Array | None, params: dict[str, Any], ctx: ExecContext, length: int) -> pa.Array:
    code = params["code"]
    compiled = compile(code, "<python_expr>", "eval")

    values: list[Any]
    if input_arr is not None:
        values = input_arr.to_pylist()
    else:
        values = [None] * length

    if ctx.source_batch is not None:
        cols = ctx.source_batch.schema.names
        col_lists = {c: ctx.source_batch.column(c).to_pylist() for c in cols}
        n_rows = ctx.source_batch.num_rows
        rows = [{c: col_lists[c][i] for c in cols} for i in range(n_rows)]
    else:
        rows = [{} for _ in range(len(values))]

    results: list[Any] = []
    for i, v in enumerate(values):
        ns = dict(_PY_EXPR_NAMESPACE_BASE)
        ns["value"] = v
        ns["row"] = rows[i] if i < len(rows) else {}
        results.append(eval(compiled, ns))
    return pa.array(results)


def apply_op(
    op: str,
    params: dict[str, Any],
    inputs: list[pa.ChunkedArray | pa.Array],
    ctx: ExecContext,
    batch_len: int | None = None,
) -> pa.Array:
    spec = REGISTRY.get(op)
    if spec is None:
        raise ValueError(f"unknown transform op: {op!r}")

    arrs = [_to_array(a) for a in inputs]

    if op == "trim":
        return pc.utf8_trim_whitespace(arrs[0])
    if op == "upper":
        return pc.utf8_upper(arrs[0])
    if op == "lower":
        return pc.utf8_lower(arrs[0])
    if op == "replace":
        return pc.replace_substring(arrs[0], pattern=params["find"], replacement=params["repl"])
    if op == "concat":
        sep = params.get("separator", "")
        str_inputs = [a if pa.types.is_string(a.type) else pc.cast(a, pa.string()) for a in arrs]
        return pc.binary_join_element_wise(*str_inputs, sep, null_handling="replace", null_replacement="")
    if op == "split_part":
        return _split_part(arrs[0], params)
    if op == "cast":
        target = FieldType(params["to"])
        return pc.cast(arrs[0], _arrow_type_for(target.value), safe=False)
    if op == "round":
        digits = params.get("digits", 0)
        return pc.round(arrs[0], ndigits=digits)
    if op == "constant":
        if batch_len is None:
            raise ValueError("constant op requires batch_len")
        target = FieldType(params["type"])
        return pa.array([params["value"]] * batch_len, type=_arrow_type_for(target.value))
    if op == "coalesce":
        return pc.coalesce(arrs[0], arrs[1])
    if op == "date_format":
        return pc.strftime(arrs[0], format=params["fmt"])
    if op == "date_parse":
        return pc.strptime(arrs[0], format=params["fmt"], unit="us")
    if op == "domain_map":
        return _domain_map(arrs[0], params, ctx)
    if op == "python_expr":
        input_arr = arrs[0] if arrs else None
        if batch_len is not None:
            length = batch_len
        elif input_arr is not None:
            length = len(input_arr)
        elif ctx.source_batch is not None:
            length = ctx.source_batch.num_rows
        else:
            length = 0
        return _python_expr(input_arr, params, ctx, length)

    raise ValueError(f"op {op!r} declared in registry but not implemented in apply_op")


# ---------------------------------------------------------------------------
# Graph compilation
# ---------------------------------------------------------------------------

_PASSTHROUGH_OP = "__passthrough__"


@dataclass
class PlanStep:
    node_id: str
    op: str
    params: dict[str, Any]
    input_refs: list[tuple[str, str]]  # ("src", field_name) or ("node", node_id)


def _port_sort_key(port: str) -> tuple[int, Any]:
    if port == "in":
        return (0, 0)
    m = re.match(r"^in(\d+)$", port)
    if m:
        return (0, int(m.group(1)))
    return (1, port)


def compile_plan(project: MappingProject) -> list[tuple[str, list[PlanStep]]]:
    problems = project.graph_check()
    if problems:
        raise ValueError("invalid mapping graph: " + "; ".join(problems))

    node_by_id = {n.id: n for n in project.nodes}

    # node_id -> port -> raw "from" endpoint string
    node_ports: dict[str, dict[str, str]] = {}
    # target field -> raw "from" endpoint string
    target_from: dict[str, str] = {}

    for e in project.edges:
        to_kind, to_name, to_port = parse_endpoint(e.to)
        if to_kind == "node":
            ports = node_ports.setdefault(to_name, {})
            if to_port in ports:
                raise ValueError(f"node {to_name!r} port {to_port!r} has more than one incoming edge")
            ports[to_port] = e.from_
        elif to_kind == "tgt":
            if to_name in target_from:
                raise ValueError(f"target field {to_name!r} has more than one incoming edge")
            target_from[to_name] = e.from_
        else:
            raise ValueError(f"edge {e.id}: cannot target a 'src' endpoint ({e.to!r})")

    node_chain_cache: dict[str, list[PlanStep]] = {}

    def build_node_chain(node_id: str, visiting: set[str]) -> list[PlanStep]:
        if node_id in node_chain_cache:
            return node_chain_cache[node_id]
        if node_id in visiting:
            raise ValueError(f"cycle detected at node {node_id!r}")
        if node_id not in node_by_id:
            raise ValueError(f"reference to unknown node {node_id!r}")
        visiting.add(node_id)

        node = node_by_id[node_id]
        spec = REGISTRY.get(node.op)
        if spec is None:
            raise ValueError(f"node {node_id!r} uses unknown op {node.op!r}")

        ports = node_ports.get(node_id, {})
        sorted_ports = sorted(ports.keys(), key=_port_sort_key)

        n_inputs = len(sorted_ports)
        if not (spec.n_inputs_min <= n_inputs <= spec.n_inputs_max):
            raise ValueError(
                f"node {node_id!r} (op {node.op!r}) expects between "
                f"{spec.n_inputs_min} and {spec.n_inputs_max} inputs, got {n_inputs}"
            )

        chain: list[PlanStep] = []
        seen: set[str] = set()
        input_refs: list[tuple[str, str]] = []
        for port in sorted_ports:
            endpoint_str = ports[port]
            kind, name, _ = parse_endpoint(endpoint_str)
            if kind == "src":
                input_refs.append(("src", name))
            elif kind == "node":
                sub_chain = build_node_chain(name, visiting)
                for step in sub_chain:
                    if step.node_id not in seen:
                        chain.append(step)
                        seen.add(step.node_id)
                input_refs.append(("node", name))
            else:
                raise ValueError(f"node {node_id!r} port {port!r} fed by invalid endpoint {endpoint_str!r}")

        own_step = PlanStep(node_id=node_id, op=node.op, params=node.params, input_refs=input_refs)
        chain.append(own_step)

        visiting.discard(node_id)
        node_chain_cache[node_id] = chain
        return chain

    plan: list[tuple[str, list[PlanStep]]] = []
    for field_name, from_str in target_from.items():
        kind, name, _ = parse_endpoint(from_str)
        if kind == "src":
            step = PlanStep(
                node_id=f"__passthrough__{field_name}",
                op=_PASSTHROUGH_OP,
                params={},
                input_refs=[("src", name)],
            )
            steps = [step]
        elif kind == "node":
            steps = list(build_node_chain(name, set()))
        else:
            raise ValueError(f"target {field_name!r} fed by invalid endpoint {from_str!r}")
        plan.append((field_name, steps))

    return plan


def execute_plan(
    plan: list[tuple[str, list[PlanStep]]],
    batch: pa.RecordBatch,
    ctx: ExecContext,
    collector: dict[str, pa.Array] | None = None,
) -> dict[str, pa.Array]:
    memo: dict[str, pa.Array] = {}
    output: dict[str, pa.Array] = {}

    for target_field, steps in plan:
        for step in steps:
            if step.node_id in memo:
                continue
            input_arrays: list[pa.Array] = []
            for ref_kind, ref_name in step.input_refs:
                if ref_kind == "src":
                    input_arrays.append(batch.column(ref_name))
                elif ref_kind == "node":
                    input_arrays.append(memo[ref_name])
                else:
                    raise ValueError(f"unknown input ref kind {ref_kind!r}")

            if step.op == _PASSTHROUGH_OP:
                result = input_arrays[0]
            else:
                result = apply_op(step.op, step.params, input_arrays, ctx, batch_len=batch.num_rows)

            memo[step.node_id] = result
            if collector is not None and step.op != _PASSTHROUGH_OP:
                collector[step.node_id] = result

        output[target_field] = memo[steps[-1].node_id]

    return output


# ---------------------------------------------------------------------------
# Acceptance test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    from backend.models import DomainMap as _DomainMap
    from backend.models import Edge, MappingProject, SourceRef, TargetRef, TransformNode

    batch = pa.record_batch(
        {
            "NAME": pa.array(["  main st  ", "  oak ave  ", None]),
            "CITY": pa.array(["Springfield", "Shelbyville", "Ogdenville"]),
            "AREA": pa.array([1.0, 2.6, 3.5], type=pa.float64()),
            "CODE": pa.array([1, 2, 99], type=pa.int32()),
        }
    )

    project = MappingProject(
        version=1,
        source=SourceRef(gdb_path="C:/data/old.gdb", layer="Roads_Old"),
        target=TargetRef(mode="new", gdb_path="C:/data/new.gdb", layer="Roads_New"),
        nodes=[
            TransformNode(id="n_trim", kind="transform", op="trim", params={}),
            TransformNode(id="n_upper", kind="transform", op="upper", params={}),
            TransformNode(id="n_concat", kind="transform", op="concat", params={"separator": ", "}),
            TransformNode(id="n_cast", kind="transform", op="cast", params={"to": "int32"}),
            TransformNode(
                id="n_domain",
                kind="transform",
                op="domain_map",
                params={"map_id": "dm1", "out_type": "text"},
            ),
            TransformNode(
                id="n_pyexpr",
                kind="script",
                op="python_expr",
                params={"code": "value * 2 if value else None"},
            ),
        ],
        edges=[
            # src -> trim -> upper -> tgt:NAME_CLEAN
            Edge(id="e1", from_="src:NAME", to="node:n_trim:in"),
            Edge(id="e2", from_="node:n_trim:out", to="node:n_upper:in"),
            Edge(id="e3", from_="node:n_upper:out", to="tgt:NAME_CLEAN"),
            # concat NAME + CITY -> tgt:FULL_LABEL
            Edge(id="e4", from_="src:NAME", to="node:n_concat:in0"),
            Edge(id="e5", from_="src:CITY", to="node:n_concat:in1"),
            Edge(id="e6", from_="node:n_concat:out", to="tgt:FULL_LABEL"),
            # cast float64 -> int32 -> tgt:AREA_INT
            Edge(id="e7", from_="src:AREA", to="node:n_cast:in"),
            Edge(id="e8", from_="node:n_cast:out", to="tgt:AREA_INT"),
            # domain_map CODE, unmapped -> null -> tgt:CODE_LABEL
            Edge(id="e9", from_="src:CODE", to="node:n_domain:in"),
            Edge(id="e10", from_="node:n_domain:out", to="tgt:CODE_LABEL"),
            # python_expr on CODE -> tgt:CODE_DOUBLED
            Edge(id="e11", from_="src:CODE", to="node:n_pyexpr:in"),
            Edge(id="e12", from_="node:n_pyexpr:out", to="tgt:CODE_DOUBLED"),
        ],
        domain_maps=[
            _DomainMap(id="dm1", value_map={"1": "Highway", "2": "Local"}, unmapped="null"),
        ],
    )

    plan = compile_plan(project)
    ctx = ExecContext(
        domain_maps={dm.id: dm for dm in project.domain_maps},
        source_batch=batch,
    )
    collector: dict[str, pa.Array] = {}
    results = execute_plan(plan, batch, ctx, collector=collector)

    print("=== registry_json() sample (first op) ===")
    print(registry_json()[0])
    print()
    for field_name, arr in results.items():
        print(f"{field_name}: {arr.to_pylist()}")
    print()
    print("intermediates:", {k: v.to_pylist() for k, v in collector.items()})
