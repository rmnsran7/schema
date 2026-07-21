"""Validation engine for GDB Schema Mapper. See CLAUDE.md contract B3 and
BUILD_PLAN.md Chunk 5.

Public function:
    validate(project, source_schema, target_schema, profiler, domains_by_name)
        -> list[ValidationIssue]

Design: `validate()` does a small amount of shared prep (parsing edges,
compiling the transform plan when the graph is structurally sound, indexing
fields by name) into a `RuleContext`, then runs a list of small rule
functions -- each a generator taking that context and yielding
ValidationIssue objects. Profile-based rules call `RuleContext.get_profile`,
which lazily calls `profiler.get(...)` and memoizes the result (profiler may
be None, meaning "no profiling data available yet"; every profile-based rule
degrades gracefully in that case, per BUILD_PLAN.md's instructions).

Ambiguity resolutions made while implementing this chunk (see task
instructions for the full clarifications this responds to):

- `profiler` is called directly inside `validate()` (via RuleContext.get_profile)
  rather than assuming pre-fetched profiles; the profiler argument only needs
  to expose `.get(gdb_path, layer, field) -> FieldProfile | None` (a Protocol,
  not necessarily backend.profiler.Profiler -- the acceptance test below
  passes a minimal stub, which is expected/fine).
- "DIRECT src->[casts only]->tgt path": detected by `_direct_chain_source`,
  which returns the originating source field name only when the compiled
  PlanStep chain for a target field is either a bare passthrough or is
  composed entirely of `cast` ops (checked via `step.op == "cast"` for every
  step). Any other op in the chain means profile-based upgrades (exact-ish
  TEXT_TRUNCATION / PRECISION_LOSS-with-source-stats) are skipped; a general
  TYPE_MISMATCH/UNKNOWN_TYPE can still fire from the inferred type alone.
- RANGE_OVERFLOW is its own error code, raised instead of PRECISION_LOSS when
  a narrowing int/float->int cast's profiled min/max exceed the target int
  type's representable range. Only checkable when profile.min/max are set.
- TEXT_TRUNCATION's exact affected_count: Profiler's public API (`get`,
  `status`) exposes no way to run a further SQL query without reaching into
  its private DuckDB connection, which the task instructions say not to do.
  So this always uses the documented fallback: affected_count=None, message
  "up to N chars found" (N = profile.max_length).
- BAD_PARAMS primitive checks: "str" -> isinstance str, "int" -> isinstance
  int and not bool, "FieldType" -> value must construct a FieldType enum
  member, "any" -> no check. Applied to every node in project.nodes (not
  just nodes reachable in the compiled plan), since a node with bad params
  is a problem regardless of current wiring.
- The "passthrough" pseudo-step compile_plan synthesizes for a direct
  src->tgt edge has an op string that is deliberately not a REGISTRY key;
  detected via `step.op not in REGISTRY` rather than importing transforms'
  private `_PASSTHROUGH_OP` constant.
- DOMAIN_TARGET_UNMAPPED_VALUES fires whenever a coded-domain target field's
  chain doesn't end in a domain_map node, *regardless* of whether profile
  data is available -- profile top_values (when present) only enrich the
  message with concrete offending samples/counts; their absence doesn't
  suppress the warning (the underlying risk -- unmapped raw values -- exists
  either way).
- NULLS_INTO_NON_NULLABLE and the domain-map-coverage lookups only fire when
  the chain traces back to exactly one distinct source field (ambiguous
  multi-source chains, e.g. concat, are silently skipped rather than guessed
  at).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterator, Protocol

from backend.models import (
    DomainSchema,
    Edge,
    FieldProfile,
    FieldSchema,
    FieldType,
    LayerSchema,
    MappingProject,
    ValidationIssue,
    parse_endpoint,
)
from backend.transforms import REGISTRY, PlanStep, compile_plan, infer_output_type


class _ProfilerLike(Protocol):
    def get(self, gdb_path: str, layer: str, field: str) -> FieldProfile | None: ...
    def status(self, gdb_path: str, layer: str) -> str: ...


# ---------------------------------------------------------------------------
# Shared context
# ---------------------------------------------------------------------------


@dataclass
class RuleContext:
    project: MappingProject
    source_schema: LayerSchema
    target_schema: LayerSchema
    profiler: _ProfilerLike | None
    domains_by_name: dict[str, DomainSchema]
    plan: list[tuple[str, list[PlanStep]]] | None
    graph_problems: list[str]
    tgt_edges: dict[str, list[Edge]]
    fed_source_fields: set[str]
    source_field_types: dict[str, FieldType]
    source_fields_by_name: dict[str, FieldSchema]
    target_fields_by_name: dict[str, FieldSchema]
    profile_cache: dict[str, FieldProfile | None] = field(default_factory=dict)

    def get_profile(self, field_name: str) -> FieldProfile | None:
        if self.profiler is None:
            return None
        if field_name not in self.profile_cache:
            self.profile_cache[field_name] = self.profiler.get(
                self.project.source.gdb_path, self.project.source.layer, field_name
            )
        return self.profile_cache[field_name]


def _edge_id_for(ctx: RuleContext, field_name: str) -> str | None:
    edges = ctx.tgt_edges.get(field_name)
    return edges[0].id if edges else None


def _chain_source_fields(steps: list[PlanStep]) -> set[str]:
    """All distinct source field names feeding anywhere into this chain."""
    fields_: set[str] = set()
    for s in steps:
        for ref_kind, ref_name in s.input_refs:
            if ref_kind == "src":
                fields_.add(ref_name)
    return fields_


def _direct_chain_source(steps: list[PlanStep]) -> str | None:
    """Return the source field name if `steps` is a direct passthrough, or an
    unbroken chain of `cast` ops fed (ultimately) by a single source field.
    Returns None for anything else (concat, python_expr, domain_map, ...).
    """
    if not steps:
        return None
    if len(steps) == 1 and steps[0].op not in REGISTRY:
        # synthesized passthrough step (see module docstring)
        ref_kind, ref_name = steps[0].input_refs[0]
        return ref_name if ref_kind == "src" else None
    if all(s.op == "cast" for s in steps):
        for s in steps:
            for ref_kind, ref_name in s.input_refs:
                if ref_kind == "src":
                    return ref_name
    return None


def _all_plan_steps(plan: list[tuple[str, list[PlanStep]]]) -> dict[str, PlanStep]:
    result: dict[str, PlanStep] = {}
    for _field_name, steps in plan:
        for s in steps:
            result[s.node_id] = s
    return result


def _upstream_src_fields(
    node_id: str, step_by_id: dict[str, PlanStep], memo: dict[str, set[str]]
) -> set[str]:
    """All source fields feeding a given node, walking back through its
    upstream nodes (memoized; the plan graph is a DAG so no cycle guard
    beyond what compile_plan already enforces is needed).
    """
    if node_id in memo:
        return memo[node_id]
    step = step_by_id.get(node_id)
    if step is None:
        return set()
    result: set[str] = set()
    for ref_kind, ref_name in step.input_refs:
        if ref_kind == "src":
            result.add(ref_name)
        elif ref_kind == "node":
            result |= _upstream_src_fields(ref_name, step_by_id, memo)
    memo[node_id] = result
    return result


def _infer_chain_type(
    steps: list[PlanStep], source_field_types: dict[str, FieldType]
) -> tuple[FieldType, dict[str, FieldType]]:
    """Return (final output type, memo of node_id -> inferred type for every
    step). The memo is exposed so callers can look up the type feeding *into*
    the terminal step (e.g. the actual input type a trailing `cast` node
    narrows from) -- the final output type alone can't reveal that, since a
    cast's declared output type is just its own `to` param.
    """
    memo: dict[str, FieldType] = {}
    result = FieldType.UNKNOWN
    for s in steps:
        if s.op not in REGISTRY:
            # synthesized passthrough step
            ref_kind, ref_name = s.input_refs[0]
            t = (
                source_field_types.get(ref_name, FieldType.UNKNOWN)
                if ref_kind == "src"
                else memo.get(ref_name, FieldType.UNKNOWN)
            )
            memo[s.node_id] = t
            result = t
            continue
        input_types: list[FieldType] = []
        for ref_kind, ref_name in s.input_refs:
            if ref_kind == "src":
                input_types.append(source_field_types.get(ref_name, FieldType.UNKNOWN))
            else:
                input_types.append(memo.get(ref_name, FieldType.UNKNOWN))
        try:
            t = infer_output_type(s.op, s.params, input_types)
        except Exception:
            t = FieldType.UNKNOWN
        memo[s.node_id] = t
        result = t
    return result, memo


# ---------------------------------------------------------------------------
# Type-compatibility matrix (per contract B3 TYPE_MISMATCH / PRECISION_LOSS)
# ---------------------------------------------------------------------------

_INT_WIDTH = {FieldType.INT16: 16, FieldType.INT32: 32, FieldType.INT64: 64}
_FLOAT_WIDTH = {FieldType.FLOAT32: 32, FieldType.FLOAT64: 64}
_TEMPORAL = {FieldType.DATE, FieldType.DATETIME}
_INT_RANGES: dict[FieldType, tuple[int, int]] = {
    FieldType.INT16: (-32768, 32767),
    FieldType.INT32: (-2147483648, 2147483647),
    FieldType.INT64: (-9223372036854775808, 9223372036854775807),
}


def _type_compat(inferred: FieldType, target: FieldType, terminal_is_cast: bool) -> tuple[bool, bool]:
    """Return (is_safe, needs_precision_check).

    is_safe=False means TYPE_MISMATCH. needs_precision_check=True means the
    pairing is safe enough to not be a hard error, but PRECISION_LOSS /
    RANGE_OVERFLOW should be evaluated (narrowing conversions).
    """
    if inferred == target:
        return True, False
    if target == FieldType.TEXT:
        return True, False
    if inferred in _INT_WIDTH and target in _INT_WIDTH:
        return True, _INT_WIDTH[inferred] > _INT_WIDTH[target]
    if inferred in _INT_WIDTH and target in _FLOAT_WIDTH:
        return True, False
    if inferred in _FLOAT_WIDTH and target in _INT_WIDTH:
        # float->int narrowing is only "safe" (i.e. intentional) when an
        # explicit cast node produced it; otherwise it's a hard mismatch.
        return terminal_is_cast, True
    if inferred in _FLOAT_WIDTH and target in _FLOAT_WIDTH:
        return True, _FLOAT_WIDTH[inferred] > _FLOAT_WIDTH[target]
    if inferred in _TEMPORAL and target in _TEMPORAL:
        return True, False
    return False, False


# ---------------------------------------------------------------------------
# Rule functions
# ---------------------------------------------------------------------------


def _rule_graph_invalid(ctx: RuleContext) -> Iterator[ValidationIssue]:
    for problem in ctx.graph_problems:
        yield ValidationIssue(severity="error", code="GRAPH_INVALID", message=problem)


def _rule_duplicate_target(ctx: RuleContext) -> Iterator[ValidationIssue]:
    for field_name, edges in ctx.tgt_edges.items():
        if len(edges) > 1:
            yield ValidationIssue(
                severity="error",
                code="DUPLICATE_TARGET",
                message=(
                    f"target field {field_name!r} receives {len(edges)} incoming edges "
                    f"(at most 1 allowed)"
                ),
                field=field_name,
            )


def _rule_unmapped_target(ctx: RuleContext) -> Iterator[ValidationIssue]:
    for f in ctx.target_schema.fields:
        if f.name in ctx.tgt_edges:
            continue
        non_nullable_no_default = (not f.nullable) and f.default is None
        severity = "error" if non_nullable_no_default else "warning"
        yield ValidationIssue(
            severity=severity,
            code="UNMAPPED_TARGET_FIELD",
            message=f"target field {f.name!r} receives no mapping",
            field=f.name,
        )


def _rule_unmapped_source(ctx: RuleContext) -> Iterator[ValidationIssue]:
    for f in ctx.source_schema.fields:
        if f.name in ctx.fed_source_fields:
            continue
        yield ValidationIssue(
            severity="info",
            code="UNMAPPED_SOURCE_FIELD",
            message=f"source field {f.name!r} is not used by any mapping",
            field=f.name,
        )


def _rule_bad_params(ctx: RuleContext) -> Iterator[ValidationIssue]:
    for node in ctx.project.nodes:
        spec = REGISTRY.get(node.op)
        if spec is None:
            yield ValidationIssue(
                severity="error",
                code="BAD_PARAMS",
                message=f"node {node.id!r} uses unknown op {node.op!r}",
                node_id=node.id,
            )
            continue
        for pname, pschema in spec.params_schema.items():
            required = bool(pschema.get("required", False))
            ptype = pschema.get("type")
            if pname not in node.params:
                if required:
                    yield ValidationIssue(
                        severity="error",
                        code="BAD_PARAMS",
                        message=f"node {node.id!r} (op {node.op!r}) missing required param {pname!r}",
                        node_id=node.id,
                    )
                continue
            val = node.params[pname]
            if ptype == "str" and not isinstance(val, str):
                yield ValidationIssue(
                    severity="error",
                    code="BAD_PARAMS",
                    message=f"node {node.id!r} param {pname!r} must be a string, got {type(val).__name__}",
                    node_id=node.id,
                )
            elif ptype == "int" and (not isinstance(val, int) or isinstance(val, bool)):
                yield ValidationIssue(
                    severity="error",
                    code="BAD_PARAMS",
                    message=f"node {node.id!r} param {pname!r} must be an int, got {type(val).__name__}",
                    node_id=node.id,
                )
            elif ptype == "FieldType":
                try:
                    FieldType(val)
                except ValueError:
                    yield ValidationIssue(
                        severity="error",
                        code="BAD_PARAMS",
                        message=f"node {node.id!r} param {pname!r} is not a valid FieldType: {val!r}",
                        node_id=node.id,
                    )
            # ptype == "any": no check


def _rule_type_and_precision(ctx: RuleContext) -> Iterator[ValidationIssue]:
    """TYPE_MISMATCH / UNKNOWN_TYPE, plus (for the same per-field pass)
    PRECISION_LOSS / RANGE_OVERFLOW -- combined because both need the same
    inferred-output-type computation for each target field's chain.
    """
    assert ctx.plan is not None
    for field_name, steps in ctx.plan:
        tgt_field = ctx.target_fields_by_name.get(field_name)
        if tgt_field is None or not steps:
            continue
        edge_id = _edge_id_for(ctx, field_name)
        inferred, chain_memo = _infer_chain_type(steps, ctx.source_field_types)
        target_type = tgt_field.type

        if inferred == FieldType.UNKNOWN:
            yield ValidationIssue(
                severity="warning",
                code="UNKNOWN_TYPE",
                message=f"cannot statically infer the output type feeding target field {field_name!r}",
                field=field_name,
                edge_id=edge_id,
            )
            continue

        terminal_is_cast = steps[-1].op == "cast"
        safe, needs_precision_check = _type_compat(inferred, target_type, terminal_is_cast)

        if not safe:
            yield ValidationIssue(
                severity="error",
                code="TYPE_MISMATCH",
                message=(
                    f"inferred type {inferred.value!r} is not safely storable in "
                    f"target field {field_name!r} of type {target_type.value!r}"
                ),
                field=field_name,
                edge_id=edge_id,
            )
            continue

        # A chain ending in an explicit `cast` always has inferred == the
        # cast's own `to` param (see infer_output_type), which trivially
        # equals target_type in the common well-authored case -- so the
        # outer comparison above can never surface the narrowing the cast
        # itself performs. Re-derive the actual pre-cast -> post-cast pair
        # from the cast step's own input to evaluate precision/range against.
        if terminal_is_cast:
            ref_kind, ref_name = steps[-1].input_refs[0]
            pre_cast_type = (
                ctx.source_field_types.get(ref_name, FieldType.UNKNOWN)
                if ref_kind == "src"
                else chain_memo.get(ref_name, FieldType.UNKNOWN)
            )
            _, needs_precision_check = _type_compat(pre_cast_type, inferred, True)
            pair_from, pair_to = pre_cast_type, inferred
        else:
            pair_from, pair_to = inferred, target_type

        if not needs_precision_check:
            continue

        direct_source = _direct_chain_source(steps)
        profile = ctx.get_profile(direct_source) if direct_source else None
        lo_hi = _INT_RANGES.get(pair_to)

        if pair_from in _FLOAT_WIDTH and pair_to in _INT_WIDTH:
            if profile is not None:
                overflow = (
                    lo_hi is not None
                    and profile.min is not None
                    and profile.max is not None
                    and (float(profile.min) < lo_hi[0] or float(profile.max) > lo_hi[1])
                )
                if overflow:
                    yield ValidationIssue(
                        severity="error",
                        code="RANGE_OVERFLOW",
                        message=(
                            f"source field {direct_source!r} range [{profile.min}, {profile.max}] "
                            f"exceeds target {pair_to.value} range {lo_hi}"
                        ),
                        field=field_name,
                        edge_id=edge_id,
                    )
                elif profile.has_decimals:
                    yield ValidationIssue(
                        severity="warning",
                        code="PRECISION_LOSS",
                        message=(
                            f"source field {direct_source!r} contains decimal values; "
                            f"casting to {pair_to.value} will truncate them"
                        ),
                        field=field_name,
                        edge_id=edge_id,
                    )
                # else: integral and in range -- no issue
            else:
                yield ValidationIssue(
                    severity="warning",
                    code="PRECISION_LOSS",
                    message=(
                        f"casting {pair_from.value} to {pair_to.value} may truncate decimals "
                        f"or overflow (no profile data available to verify)"
                    ),
                    field=field_name,
                    edge_id=edge_id,
                )
        elif pair_from in _INT_WIDTH and pair_to in _INT_WIDTH:
            overflow = (
                profile is not None
                and lo_hi is not None
                and profile.min is not None
                and profile.max is not None
                and (float(profile.min) < lo_hi[0] or float(profile.max) > lo_hi[1])
            )
            if overflow:
                yield ValidationIssue(
                    severity="error",
                    code="RANGE_OVERFLOW",
                    message=(
                        f"source field {direct_source!r} range [{profile.min}, {profile.max}] "
                        f"exceeds target {pair_to.value} range {lo_hi}"
                    ),
                    field=field_name,
                    edge_id=edge_id,
                )
            else:
                yield ValidationIssue(
                    severity="warning",
                    code="PRECISION_LOSS",
                    message=(
                        f"narrowing {pair_from.value} to {pair_to.value} may lose data "
                        f"if source values exceed the target range"
                    ),
                    field=field_name,
                    edge_id=edge_id,
                )
        elif pair_from in _FLOAT_WIDTH and pair_to in _FLOAT_WIDTH:
            yield ValidationIssue(
                severity="warning",
                code="PRECISION_LOSS",
                message=f"narrowing {pair_from.value} to {pair_to.value} may lose precision",
                field=field_name,
                edge_id=edge_id,
            )


def _rule_text_truncation(ctx: RuleContext) -> Iterator[ValidationIssue]:
    assert ctx.plan is not None
    for field_name, steps in ctx.plan:
        tgt_field = ctx.target_fields_by_name.get(field_name)
        if tgt_field is None or tgt_field.type != FieldType.TEXT or tgt_field.length is None:
            continue
        source_field = _direct_chain_source(steps)
        if source_field is None:
            continue
        profile = ctx.get_profile(source_field)
        if profile is None or profile.max_length is None or profile.max_length <= tgt_field.length:
            continue
        samples: list[str] = []
        if profile.top_values:
            for tv in profile.top_values:
                val = tv.get("value")
                if isinstance(val, str) and len(val) > tgt_field.length:
                    samples.append(val)
                if len(samples) >= 5:
                    break
        yield ValidationIssue(
            severity="warning",
            code="TEXT_TRUNCATION",
            message=(
                f"up to {profile.max_length} chars found in source field {source_field!r}; "
                f"target length is {tgt_field.length}"
            ),
            field=field_name,
            edge_id=_edge_id_for(ctx, field_name),
            affected_count=None,
            samples=samples,
        )


def _rule_nulls(ctx: RuleContext) -> Iterator[ValidationIssue]:
    assert ctx.plan is not None
    for field_name, steps in ctx.plan:
        tgt_field = ctx.target_fields_by_name.get(field_name)
        if tgt_field is None:
            continue
        if tgt_field.nullable or tgt_field.default is not None:
            continue
        if any(s.op in ("coalesce", "constant") for s in steps):
            continue
        src_fields = _chain_source_fields(steps)
        if len(src_fields) != 1:
            continue
        source_field = next(iter(src_fields))
        profile = ctx.get_profile(source_field)
        if profile is None or profile.null_count <= 0:
            continue
        yield ValidationIssue(
            severity="warning",
            code="NULLS_INTO_NON_NULLABLE",
            message=(
                f"{profile.null_count} of {profile.count} values in source field "
                f"{source_field!r} are null; target field {field_name!r} is non-nullable "
                f"with no default"
            ),
            field=field_name,
            edge_id=_edge_id_for(ctx, field_name),
            affected_count=profile.null_count,
        )


def _rule_domain_target_unmapped(ctx: RuleContext) -> Iterator[ValidationIssue]:
    assert ctx.plan is not None
    for field_name, steps in ctx.plan:
        tgt_field = ctx.target_fields_by_name.get(field_name)
        if tgt_field is None or not tgt_field.domain:
            continue
        domain = ctx.domains_by_name.get(tgt_field.domain)
        if domain is None or domain.kind != "coded":
            continue
        if steps and steps[-1].op == "domain_map":
            continue  # chain already ends in an explicit value remap

        direct_source = _direct_chain_source(steps)
        src_fields = _chain_source_fields(steps)
        profile = None
        if direct_source is not None:
            profile = ctx.get_profile(direct_source)
        elif len(src_fields) == 1:
            profile = ctx.get_profile(next(iter(src_fields)))

        message = (
            f"target field {field_name!r} has coded domain {domain.name!r} but its mapping "
            f"chain does not end in a domain_map transform"
        )
        samples: list[str] = []
        affected_count: int | None = None
        if profile is not None and profile.top_values:
            coded_keys = set((domain.coded_values or {}).keys())
            cnt = 0
            for tv in profile.top_values:
                val = tv.get("value")
                if str(val) not in coded_keys:
                    cnt += tv.get("count", 0) or 0
                    if len(samples) < 5:
                        samples.append(str(val))
            if samples:
                affected_count = cnt
                message = (
                    f"{cnt} value(s) among profiled top values for target field {field_name!r} "
                    f"are not valid codes in domain {domain.name!r}"
                )

        yield ValidationIssue(
            severity="warning",
            code="DOMAIN_TARGET_UNMAPPED_VALUES",
            message=message,
            field=field_name,
            edge_id=_edge_id_for(ctx, field_name),
            affected_count=affected_count,
            samples=samples,
        )


def _rule_domain_map_incomplete(ctx: RuleContext) -> Iterator[ValidationIssue]:
    assert ctx.plan is not None
    step_by_id = _all_plan_steps(ctx.plan)
    domain_maps_by_id = {dm.id: dm for dm in ctx.project.domain_maps}
    memo: dict[str, set[str]] = {}

    for step in step_by_id.values():
        if step.op != "domain_map":
            continue
        map_id = step.params.get("map_id")
        dm = domain_maps_by_id.get(map_id)
        if dm is None:
            continue  # unresolvable map_id is a BAD_PARAMS-adjacent problem, not this rule's job
        src_fields = _upstream_src_fields(step.node_id, step_by_id, memo)
        if len(src_fields) != 1:
            continue  # ambiguous provenance -- can't verify coverage
        field_name = next(iter(src_fields))
        profile = ctx.get_profile(field_name)
        if profile is None:
            yield ValidationIssue(
                severity="info",
                code="DOMAIN_MAP_UNVERIFIED",
                message=f"domain_map {map_id!r}: no profile data available to verify coverage",
                node_id=step.node_id,
                field=field_name,
            )
            continue
        if profile.distinct_count is None or profile.distinct_count > 1000 or not profile.top_values:
            yield ValidationIssue(
                severity="info",
                code="DOMAIN_MAP_UNVERIFIED",
                message=(
                    f"domain_map {map_id!r}: too many distinct source values "
                    f"({profile.distinct_count}) to verify full coverage"
                ),
                node_id=step.node_id,
                field=field_name,
            )
            continue
        missing_samples: list[str] = []
        missing_count = 0
        for tv in profile.top_values:
            key = str(tv.get("value"))
            if key not in dm.value_map:
                missing_count += tv.get("count", 0) or 0
                if len(missing_samples) < 5:
                    missing_samples.append(key)
        if missing_samples:
            severity = "error" if dm.unmapped == "error" else "warning"
            yield ValidationIssue(
                severity=severity,
                code="DOMAIN_MAP_INCOMPLETE",
                message=(
                    f"domain_map {map_id!r}: {missing_count} value(s) among top values "
                    f"are not covered by value_map"
                ),
                node_id=step.node_id,
                field=field_name,
                affected_count=missing_count,
                samples=missing_samples,
            )


def _rule_script_output_unknown(ctx: RuleContext) -> Iterator[ValidationIssue]:
    assert ctx.plan is not None
    for step in _all_plan_steps(ctx.plan).values():
        if step.op == "python_expr":
            yield ValidationIssue(
                severity="info",
                code="SCRIPT_OUTPUT_UNKNOWN",
                message="python_expr output type is unknown; consider adding a cast node after it",
                node_id=step.node_id,
            )


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def validate(
    project: MappingProject,
    source_schema: LayerSchema,
    target_schema: LayerSchema,
    profiler: _ProfilerLike | None,
    domains_by_name: dict[str, DomainSchema],
) -> list[ValidationIssue]:
    graph_problems = project.graph_check()

    tgt_edges: dict[str, list[Edge]] = {}
    fed_source_fields: set[str] = set()
    for e in project.edges:
        try:
            from_kind, from_name, _ = parse_endpoint(e.from_)
        except ValueError:
            from_kind, from_name = None, None
        if from_kind == "src":
            fed_source_fields.add(from_name)  # type: ignore[arg-type]

        try:
            to_kind, to_name, _ = parse_endpoint(e.to)
        except ValueError:
            to_kind, to_name = None, None
        if to_kind == "tgt":
            tgt_edges.setdefault(to_name, []).append(e)  # type: ignore[arg-type]

    plan: list[tuple[str, list[PlanStep]]] | None = None
    pre_issues: list[ValidationIssue] = []
    if not graph_problems:
        try:
            plan = compile_plan(project)
        except ValueError as ex:
            pre_issues.append(ValidationIssue(severity="error", code="GRAPH_INVALID", message=str(ex)))

    ctx = RuleContext(
        project=project,
        source_schema=source_schema,
        target_schema=target_schema,
        profiler=profiler,
        domains_by_name=domains_by_name,
        plan=plan,
        graph_problems=graph_problems,
        tgt_edges=tgt_edges,
        fed_source_fields=fed_source_fields,
        source_field_types={f.name: f.type for f in source_schema.fields},
        source_fields_by_name={f.name: f for f in source_schema.fields},
        target_fields_by_name={f.name: f for f in target_schema.fields},
    )

    issues: list[ValidationIssue] = []
    issues.extend(_rule_graph_invalid(ctx))
    issues.extend(pre_issues)
    issues.extend(_rule_duplicate_target(ctx))
    issues.extend(_rule_bad_params(ctx))
    issues.extend(_rule_unmapped_target(ctx))
    issues.extend(_rule_unmapped_source(ctx))

    if ctx.plan is not None:
        issues.extend(_rule_type_and_precision(ctx))
        issues.extend(_rule_text_truncation(ctx))
        issues.extend(_rule_nulls(ctx))
        issues.extend(_rule_domain_target_unmapped(ctx))
        issues.extend(_rule_domain_map_incomplete(ctx))
        issues.extend(_rule_script_output_unknown(ctx))

    return issues


# ---------------------------------------------------------------------------
# Acceptance test
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    from backend.models import Edge as _Edge
    from backend.models import MappingProject as _MappingProject
    from backend.models import SourceRef as _SourceRef
    from backend.models import TargetRef as _TargetRef
    from backend.models import TransformNode as _TransformNode

    source_schema = LayerSchema(
        name="Roads_Old",
        geometry_type="LineString",
        crs="EPSG:26910",
        feature_count=1000,
        fields=[
            FieldSchema(name="NAME", type=FieldType.TEXT, length=200, nullable=True),
            FieldSchema(name="VAL", type=FieldType.FLOAT64, nullable=True),
            FieldSchema(name="EXTRA_SRC", type=FieldType.TEXT, length=50, nullable=True),
        ],
    )

    target_schema = LayerSchema(
        name="Roads_New",
        geometry_type="LineString",
        crs="EPSG:26910",
        feature_count=0,
        fields=[
            FieldSchema(name="NAME", type=FieldType.TEXT, length=50, nullable=False),
            FieldSchema(name="CODE", type=FieldType.INT32, nullable=True, domain="CodeDomain"),
            FieldSchema(name="EXTRA_TGT", type=FieldType.TEXT, length=10, nullable=True),
        ],
    )

    domains_by_name = {
        "CodeDomain": DomainSchema(
            name="CodeDomain",
            kind="coded",
            field_type=FieldType.INT32,
            coded_values={"1": "Highway", "2": "Local"},
        ),
    }

    fake_profiles: dict[str, FieldProfile] = {
        "NAME": FieldProfile(
            layer="Roads_Old",
            field="NAME",
            count=1000,
            null_count=5,
            max_length=212,
            distinct_count=900,
            top_values=[{"value": "A" * 80, "count": 10}, {"value": "MAIN ST", "count": 5}],
        ),
        "VAL": FieldProfile(
            layer="Roads_Old",
            field="VAL",
            count=1000,
            null_count=0,
            min=0.0,
            max=99.5,
            has_decimals=True,
            distinct_count=500,
        ),
        "EXTRA_SRC": FieldProfile(layer="Roads_Old", field="EXTRA_SRC", count=1000, null_count=0),
    }

    class _FakeProfiler:
        """Minimal stub matching _ProfilerLike -- no duckdb/gdb needed for this test."""

        def get(self, gdb_path: str, layer: str, field: str) -> FieldProfile | None:
            return fake_profiles.get(field)

        def status(self, gdb_path: str, layer: str) -> str:
            return "done"

    project = _MappingProject(
        version=1,
        source=_SourceRef(gdb_path="C:/data/old.gdb", layer="Roads_Old"),
        target=_TargetRef(mode="new", gdb_path="C:/data/new.gdb", layer="Roads_New", schema=target_schema),
        nodes=[
            _TransformNode(id="n_cast", kind="transform", op="cast", params={"to": "int32"}),
        ],
        edges=[
            _Edge(id="e1", **{"from": "src:NAME"}, to="tgt:NAME"),
            _Edge(id="e2", **{"from": "src:VAL"}, to="node:n_cast:in"),
            _Edge(id="e3", **{"from": "node:n_cast:out"}, to="tgt:CODE"),
        ],
    )

    issues = validate(project, source_schema, target_schema, _FakeProfiler(), domains_by_name)

    print(f"=== {len(issues)} issue(s) ===")
    for issue in issues:
        print(
            f"[{issue.severity:7s}] {issue.code:28s} field={issue.field} "
            f"node={issue.node_id} edge={issue.edge_id}: {issue.message}"
        )
        if issue.samples:
            print(f"          samples: {issue.samples}")

    codes = {i.code for i in issues}
    expected = {
        "TEXT_TRUNCATION",
        "PRECISION_LOSS",
        "DOMAIN_TARGET_UNMAPPED_VALUES",
        "UNMAPPED_SOURCE_FIELD",
        "UNMAPPED_TARGET_FIELD",
    }
    missing = expected - codes
    assert not missing, f"missing expected codes: {missing}; got {sorted(codes)}"
    print()
    print("OK - all expected codes present:", sorted(codes))
