# GDB Schema Mapper — Project Context & Contracts

Claude Code: read this file in full before doing any work in this repo.
It defines hard constraints and frozen interfaces (contracts). Never change
a contract to make code fit — fix the code instead. If BUILD_PLAN.md ever
conflicts with this file, this file wins.

# SECTION A — GLOBAL CONTEXT (paste at the top of every chunk prompt)

```
You are a senior Python/GIS engineer helping me build a personal, single-user,
local-only tool called "GDB Schema Mapper". It migrates data between Esri File
Geodatabase (.gdb) feature classes that have different schemas, using a visual
field-mapping UI with live validation.

HARD CONSTRAINTS — never violate these:
- Python 3.10+, everything installed via pip in a venv. NO admin rights, NO
  conda, NO Node.js, NO build step, NO Docker, NO Esri software as a
  DEPENDENCY. (Amended 2026-07-20, owner-approved: arcpy MAY be used as an
  optional runtime FALLBACK, never imported into this venv — only invoked by
  shelling out to ArcGIS Pro's bundled arcgispro-py3 python via
  backend/arcpy_bridge.py, and only for domain/alias read+write when osgeo is
  missing. The app must remain fully functional with neither osgeo nor
  ArcGIS Pro installed.)
- Allowed packages ONLY: pyogrio, gdal (osgeo), pyarrow, duckdb, fastapi,
  uvicorn, pandas, pydantic (v2). Standard library is fine. Nothing else.
- gdal (osgeo) may be unavailable at runtime. All code that imports osgeo must
  degrade gracefully: wrap the import, and if missing, fall back to the arcpy
  bridge when ArcGIS Pro is present, else skip domain read/write and emit a
  warning instead of crashing.
- Frontend is ONE static HTML file using React 18 UMD + ReactFlow UMD +
  Babel-standalone from a CDN (unpkg or jsdelivr), served by FastAPI. No
  bundler, no npm.
- Single user, localhost only. No auth, no HTTPS, no security hardening, no
  sandboxing of user scripts (I trust my own code). Keep it simple.
- This is a personal tool: prefer clear, boring, working code over clever
  abstractions. No plugin systems. Moderate comments. Type hints everywhere.
- All file I/O for geodata goes through pyogrio (Arrow path) — never fiona,
  never geopandas for bulk data. pandas/pyarrow are the in-memory formats.
- Windows is the primary OS. Use pathlib, never hardcode path separators.

PROJECT FOLDER LAYOUT (fixed — put files exactly here):
gdb-mapper/
  run.py                  # starts uvicorn, opens browser
  requirements.txt
  backend/
    __init__.py
    models.py             # ALL shared pydantic models (Chunk 1)
    schema_reader.py      # Chunk 2
    profiler.py           # Chunk 3
    transforms.py         # Chunk 4
    validation.py         # Chunk 5
    preview.py            # Chunk 6
    exporter.py           # Chunk 7
    project.py            # Chunk 8
    main.py               # FastAPI app (Chunk 9)
  frontend/
    index.html            # Chunk 10
  projects/               # saved mapping projects (.json)
  cache/                  # profiler DuckDB files

DATA FLOW (big picture):
open source .gdb → schema_reader builds SchemaModel → profiler builds column
stats into DuckDB → user maps fields in the browser canvas → every change
POSTs the MappingProject to /api/validate → user previews 100 rows →
/api/export streams pyarrow batches: read (pyogrio) → transform → write
(pyogrio), creating the destination feature class with fields + domains.

The exact JSON/API contracts are defined in the "CONTRACTS" section I will
paste below. Treat them as frozen. Your code must match them exactly.
```

---

# SECTION B — CONTRACTS (paste after Section A for every chunk)

These are the frozen interfaces. Every chunk codes against these.

## B1. Normalized schema model (JSON shapes of the pydantic models in `backend/models.py`)

```jsonc
// FieldType enum (string values):
// "int16" | "int32" | "int64" | "float32" | "float64" | "text" | "date"
// | "datetime" | "guid" | "blob" | "unknown"

// FieldSchema
{
  "name": "ROAD_NAME",
  "type": "text",              // FieldType
  "length": 200,               // null unless type == "text"
  "alias": "Road Name",        // null if none
  "nullable": true,
  "default": null,             // JSON-encodable or null
  "domain": "RoadTypeDomain"   // domain NAME or null
}

// DomainSchema
{
  "name": "RoadTypeDomain",
  "kind": "coded",             // "coded" | "range"
  "field_type": "int32",       // FieldType of the codes
  "coded_values": {"1": "Highway", "2": "Local"},  // keys always strings; null for range
  "range": null                // [min, max] for range domains; null for coded
}

// LayerSchema
{
  "name": "Roads_Old",
  "geometry_type": "LineString",   // OGC name from pyogrio, or "None" for tables
  "crs": "EPSG:26910",             // "EPSG:xxxx" if resolvable, else WKT string
  "feature_count": 1250000,
  "fields": [ FieldSchema, ... ]   // excludes OBJECTID and geometry
}

// SchemaModel (what /api/open-source returns)
{
  "gdb_path": "C:/data/old.gdb",
  "layers": [ LayerSchema, ... ],
  "domains": [ DomainSchema, ... ],   // gdb-level; empty list if osgeo missing
  "warnings": ["gdal not installed: domains unavailable"]
}
```

## B2. MappingProject (the project file, and the payload of validate/preview/export)

```jsonc
{
  "version": 1,
  "source": { "gdb_path": "C:/data/old.gdb", "layer": "Roads_Old" },
  "target": {
    "mode": "new",                       // "new" | "existing"
    "gdb_path": "C:/data/new.gdb",       // output gdb (created if missing)
    "layer": "Roads_New",
    "schema": LayerSchema,               // REQUIRED for mode "new": full target definition
    "domains": [ DomainSchema, ... ]     // domains to create in the target gdb
  },
  "nodes": [
    // Source/target field endpoints are implicit (referenced by field name).
    // Only TRANSFORM nodes live here.
    {
      "id": "n1",                        // unique string
      "kind": "transform",               // "transform" | "script"
      "op": "upper",                     // transform registry name; for script: "python_expr"
      "params": {}                       // op-specific params, see B4
    }
  ],
  "edges": [
    // Endpoints: "src:FIELDNAME", "tgt:FIELDNAME", or "node:<node_id>:<port>"
    // Transform ports: inputs "in" (or "in0","in1",... for multi-input ops), output "out"
    { "id": "e1", "from": "src:OLD_NAME", "to": "node:n1:in" },
    { "id": "e2", "from": "node:n1:out",  "to": "tgt:NEW_NAME" }
  ],
  "domain_maps": [
    // Explicit value remapping used by the "domain_map" transform op via params.map_id
    {
      "id": "dm1",
      "value_map": {"1": "true", "0": "false"},  // keys/values as strings; cast per field types
      "unmapped": "null"                          // "null" | "error" | "passthrough"
    }
  ]
}
```

Rules: the graph must be a DAG. Each `tgt:` endpoint may receive at most one incoming edge. A `src:` field may fan out to many edges. Multi-input ops (e.g. `concat`) use ports `in0`, `in1`, ...

## B3. ValidationIssue (returned by /api/validate)

```jsonc
{
  "severity": "error",          // "error" | "warning" | "info"
  "code": "TEXT_TRUNCATION",    // stable machine code, UPPER_SNAKE
  "message": "1,847 of 1,250,000 values exceed target length 50 (max found: 212).",
  "edge_id": "e2",              // edge OR node this attaches to; null for project-level
  "node_id": null,
  "field": "NEW_NAME",          // most relevant target/source field, or null
  "affected_count": 1847,       // null if not applicable/known
  "samples": ["Very long road name ...", "..."]   // up to 5 example offending values
}
```

Export must refuse to run if any issue has severity `"error"` (unless `force=true`).

## B4. Transform registry (implemented in Chunk 4; validation and UI read this)

Every op declares: `name`, `label`, `n_inputs`, `params_schema` (JSON-serializable
description: param name → {type, default, required}), `input_types` (list of
acceptable FieldTypes or "any"), and `output_type` (a FieldType, "same_as_input",
or "text"). Required ops:

| op            | inputs | params                                   | output          |
|---------------|--------|------------------------------------------|-----------------|
| trim          | 1      | —                                        | text            |
| upper / lower | 1      | —                                        | text            |
| replace       | 1      | find:str, repl:str                       | text            |
| concat        | 2..4   | separator:str=""                         | text            |
| split_part    | 1      | separator:str, index:int (0-based)       | text            |
| cast          | 1      | to:FieldType                             | params.to       |
| round         | 1      | digits:int=0                             | same_as_input   |
| constant      | 0      | value:any, type:FieldType                | params.type     |
| coalesce      | 2      | —                                        | same_as_input   |
| date_format   | 1      | fmt:str (strftime)                       | text            |
| date_parse    | 1      | fmt:str (strptime)                       | datetime        |
| domain_map    | 1      | map_id:str, out_type:FieldType           | params.out_type |
| python_expr   | 1      | code:str  (kind="script")                | unknown         |

`python_expr`: `code` is a Python expression evaluated per row with variables
`value` (the input) and `row` (dict of all source field values). Evaluated with
`eval()` and a namespace exposing `math`, `re`, `str`, `int`, `float`, `round`,
`len`, `datetime`. No sandbox (personal tool).

Execution API each op must implement (vectorized where possible):
`apply(op, params, inputs: list[pyarrow.ChunkedArray], ctx) -> pyarrow.ChunkedArray`
where `ctx` carries `domain_maps` and the source record batch (for `row`).

## B5. HTTP API (implemented in Chunk 9; frontend codes against this)

All request/response bodies are JSON. Base URL `http://127.0.0.1:8765`.

| Method & path              | Request body                          | Response |
|----------------------------|---------------------------------------|----------|
| GET  /                     | —                                     | frontend/index.html |
| POST /api/source/open      | {"gdb_path": str}                     | SchemaModel (also kicks off profiling in a background thread) |
| GET  /api/source/profile   | ?layer=&field=                        | FieldProfile (B6) or {"status":"pending"} |
| POST /api/target/open      | {"gdb_path": str}                     | SchemaModel |
| POST /api/validate         | MappingProject                        | {"issues": [ValidationIssue]} |
| POST /api/preview          | {"project": MappingProject, "n": 100} | {"columns": [...], "rows": [[...]], "intermediates": {node_id: [values]}} |
| POST /api/export           | {"project": MappingProject, "force": false} | {"ok": true, "written": int, "warnings": [str]} or {"ok": false, "issues": [...]} |
| POST /api/project/save     | {"name": str, "project": MappingProject} | {"path": str} |
| GET  /api/project/list     | —                                     | {"projects": [{"name","path","modified"}]} |
| POST /api/project/load     | {"path": str}                         | MappingProject |
| GET  /api/transforms       | —                                     | registry metadata per B4 |

Errors: raise HTTPException with `{"detail": "..."}`; frontend shows detail string.

## B6. FieldProfile (profiler output)

```jsonc
{
  "layer": "Roads_Old", "field": "OLD_NAME",
  "count": 1250000, "null_count": 3120,
  "min": null, "max": null,               // numeric/date fields only
  "max_length": 212,                       // text fields only
  "has_decimals": null,                    // float fields: any non-integer values?
  "distinct_count": 8421,
  "top_values": [{"value": "MAIN ST", "count": 902}, ...]  // top 10; only if distinct_count <= 1000
}
```

---

