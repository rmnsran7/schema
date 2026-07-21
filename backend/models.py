"""Shared pydantic models for GDB Schema Mapper. See CLAUDE.md contracts B1-B3, B6.

NOTE on Edge.from_: the JSON key is "from" (a Python keyword), so the field
uses alias="from" with populate_by_name=True (so Python code may also
construct via from_=...). When serializing to JSON/dict, ALWAYS pass
by_alias=True (e.g. project.model_dump_json(by_alias=True)) or the "from"
key will come out as "from_" and break the contract. FastAPI response models
default to by_alias=True already, but manual dumps (project.py, preview.py,
exporter.py, etc.) must do it explicitly.
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class FieldType(str, Enum):
    INT16 = "int16"
    INT32 = "int32"
    INT64 = "int64"
    FLOAT32 = "float32"
    FLOAT64 = "float64"
    TEXT = "text"
    DATE = "date"
    DATETIME = "datetime"
    GUID = "guid"
    BLOB = "blob"
    UNKNOWN = "unknown"


class FieldSchema(BaseModel):
    name: str
    type: FieldType
    length: int | None = None
    alias: str | None = None
    nullable: bool = True
    default: Any | None = None
    domain: str | None = None


class DomainSchema(BaseModel):
    name: str
    kind: Literal["coded", "range"]
    field_type: FieldType
    coded_values: dict[str, str] | None = None
    range: list[float] | None = None


class LayerSchema(BaseModel):
    name: str
    geometry_type: str
    crs: str
    feature_count: int
    fields: list[FieldSchema] = Field(default_factory=list)


class SchemaModel(BaseModel):
    gdb_path: str
    layers: list[LayerSchema] = Field(default_factory=list)
    domains: list[DomainSchema] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class SourceRef(BaseModel):
    gdb_path: str
    layer: str


class TargetRef(BaseModel):
    model_config = ConfigDict(protected_namespaces=(), populate_by_name=True)

    mode: Literal["new", "existing"]
    gdb_path: str
    layer: str
    schema_: LayerSchema | None = Field(default=None, alias="schema")
    domains: list[DomainSchema] = Field(default_factory=list)


class TransformNode(BaseModel):
    id: str
    kind: Literal["transform", "script"]
    op: str
    params: dict[str, Any] = Field(default_factory=dict)


class Edge(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    from_: str = Field(alias="from")
    to: str


class DomainMap(BaseModel):
    id: str
    value_map: dict[str, str] = Field(default_factory=dict)
    unmapped: Literal["null", "error", "passthrough"]


def parse_endpoint(s: str) -> tuple[str, str, str | None]:
    """Parse an endpoint string into (kind, name, port).

    Formats: "src:FIELDNAME", "tgt:FIELDNAME", "node:<node_id>:<port>".
    kind is one of "src", "tgt", "node"; port is None for src/tgt endpoints.
    """
    parts = s.split(":")
    kind = parts[0]
    if kind not in ("src", "tgt", "node"):
        raise ValueError(f"invalid endpoint kind in {s!r}")
    if kind == "node":
        if len(parts) != 3:
            raise ValueError(f"invalid node endpoint {s!r}, expected node:<id>:<port>")
        return kind, parts[1], parts[2]
    if len(parts) != 2:
        raise ValueError(f"invalid endpoint {s!r}, expected {kind}:<field>")
    return kind, parts[1], None


class MappingProject(BaseModel):
    version: int
    source: SourceRef
    target: TargetRef
    nodes: list[TransformNode] = Field(default_factory=list)
    edges: list[Edge] = Field(default_factory=list)
    domain_maps: list[DomainMap] = Field(default_factory=list)

    def graph_check(self) -> list[str]:
        """Return human-readable structural problems with the node/edge graph."""
        problems: list[str] = []

        node_ids = [n.id for n in self.nodes]
        seen_nodes: set[str] = set()
        for nid in node_ids:
            if nid in seen_nodes:
                problems.append(f"duplicate node id: {nid}")
            seen_nodes.add(nid)

        edge_ids = [e.id for e in self.edges]
        seen_edges: set[str] = set()
        for eid in edge_ids:
            if eid in seen_edges:
                problems.append(f"duplicate edge id: {eid}")
            seen_edges.add(eid)

        node_id_set = set(node_ids)
        parsed_edges: list[tuple[Edge, tuple | None, tuple | None]] = []
        for e in self.edges:
            from_parsed: tuple | None
            to_parsed: tuple | None
            try:
                from_parsed = parse_endpoint(e.from_)
            except ValueError as ex:
                problems.append(f"edge {e.id}: {ex}")
                from_parsed = None
            try:
                to_parsed = parse_endpoint(e.to)
            except ValueError as ex:
                problems.append(f"edge {e.id}: {ex}")
                to_parsed = None
            parsed_edges.append((e, from_parsed, to_parsed))

            for parsed in (from_parsed, to_parsed):
                if parsed is not None and parsed[0] == "node" and parsed[1] not in node_id_set:
                    problems.append(f"edge {e.id} references missing node: {parsed[1]}")

        tgt_counts: dict[str, int] = {}
        for _, _, to_parsed in parsed_edges:
            if to_parsed is not None and to_parsed[0] == "tgt":
                tgt_counts[to_parsed[1]] = tgt_counts.get(to_parsed[1], 0) + 1
        for field_name, count in tgt_counts.items():
            if count > 1:
                problems.append(f"multiple edges into target field: {field_name}")

        adjacency: dict[str, set[str]] = {nid: set() for nid in node_ids}
        indegree: dict[str, int] = {nid: 0 for nid in node_ids}
        for _, from_parsed, to_parsed in parsed_edges:
            if (
                from_parsed is not None
                and to_parsed is not None
                and from_parsed[0] == "node"
                and to_parsed[0] == "node"
                and from_parsed[1] in adjacency
                and to_parsed[1] in adjacency
            ):
                src_node, dst_node = from_parsed[1], to_parsed[1]
                if dst_node not in adjacency[src_node]:
                    adjacency[src_node].add(dst_node)
                    indegree[dst_node] += 1

        indegree_work = dict(indegree)
        queue = [nid for nid, d in indegree_work.items() if d == 0]
        visited = 0
        while queue:
            nid = queue.pop()
            visited += 1
            for neighbor in adjacency[nid]:
                indegree_work[neighbor] -= 1
                if indegree_work[neighbor] == 0:
                    queue.append(neighbor)
        if visited < len(node_ids):
            problems.append("cycle detected among transform nodes")

        return problems


class ValidationIssue(BaseModel):
    severity: Literal["error", "warning", "info"]
    code: str
    message: str
    edge_id: str | None = None
    node_id: str | None = None
    field: str | None = None
    affected_count: int | None = None
    samples: list[str] = Field(default_factory=list)


class FieldProfile(BaseModel):
    layer: str
    field: str
    count: int
    null_count: int
    min: Any | None = None
    max: Any | None = None
    max_length: int | None = None
    has_decimals: bool | None = None
    distinct_count: int | None = None
    top_values: list[dict[str, Any]] | None = None
