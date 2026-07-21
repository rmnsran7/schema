# GDB Schema Mapper — Build Plan (for Claude Code)

CLAUDE.md (project context + frozen contracts) is auto-loaded — you already
have it. This file is the task list.

HOW TO EXECUTE THIS PLAN:

1. Work through the chunks below IN ORDER for chunks 1 and 9-11 (they depend
   on everything before them). Chunks 2-8 are mutually independent (they only
   depend on backend/models.py from Chunk 1) — once Chunk 1 is done, you may
   fan these out to parallel subagents via the Task tool, each subagent given
   only: this chunk's prompt text, CLAUDE.md, and backend/models.py.
2. After finishing a chunk, actually RUN its Acceptance Test yourself with the
   Bash tool. Do not mark a chunk done, and do not move to a chunk that
   depends on it, until the test passes.
3. If a test fails, fix the code and re-run. Don't ask for confirmation
   unless you hit a genuine ambiguity not covered by CLAUDE.md's contracts.
4. Never modify a contract in CLAUDE.md to make a test pass. If code and
   contract disagree, the code is wrong.
5. After each chunk passes, `git add -A && git commit -m "chunk N: <name>"`
   (init the repo first if needed) so every step is a checkpoint you can
   roll back to.
6. Chunk 10 (frontend) and Chunk 11 (integration) benefit from a human
   actually looking at the browser / the exported .gdb — pause and ask the
   user to check these two rather than self-certifying them as done.
7. Maintain a KNOWN_ISSUES.md at the repo root; append anything you had to
   work around, especially in the exporter (Chunk 7), since GDAL/pyogrio
   write-path capability varies by installed version.

# SECTION C — CHUNK PROMPTS

---

## CHUNK 1 — Project scaffold + shared models

*Depends on: nothing. Produces: `backend/models.py`, `requirements.txt`, `run.py`, empty package files.*

```
TASK: Create the project scaffold and the single shared models module.

Deliverables:
1. requirements.txt — exactly: pyogrio, gdal, pyarrow, duckdb, fastapi,
   uvicorn[standard], pandas, pydantic. One per line, no version pins except
   pydantic>=2.
2. backend/__init__.py (empty) and the folders projects/ and cache/ with a
   .gitkeep in each.
3. backend/models.py — pydantic v2 models implementing EXACTLY the JSON shapes
   in contracts B1, B2, B3, B6: FieldType (str Enum), FieldSchema, DomainSchema,
   LayerSchema, SchemaModel, SourceRef, TargetRef, TransformNode, Edge,
   DomainMap, MappingProject, ValidationIssue, FieldProfile. Field names and
   optionality must match the contracts. Add a MappingProject method
   `graph_check() -> list[str]` returning human-readable structural problems:
   duplicate node/edge ids, edges referencing missing nodes, more than one edge
   into the same tgt: endpoint, and cycles (Kahn's algorithm over transform
   nodes). Also add helper `parse_endpoint(s) -> tuple[kind, name, port]` where
   kind is "src"|"tgt"|"node".
4. run.py — imports uvicorn, runs "backend.main:app" on 127.0.0.1:8765,
   opens http://127.0.0.1:8765 in the default browser via webbrowser.open
   after a 1.5s threading.Timer. Guard with if __name__ == "__main__".

Acceptance test (must run clean):
python -c "from backend.models import *; p=MappingProject(version=1,
source=SourceRef(gdb_path='a.gdb',layer='L'),
target=TargetRef(mode='new',gdb_path='b.gdb',layer='M',
schema=LayerSchema(name='M',geometry_type='Point',crs='EPSG:4326',
feature_count=0,fields=[]),domains=[]),nodes=[],edges=[],domain_maps=[]);
print(p.model_dump_json()[:80]); print(p.graph_check())"
```

---

## CHUNK 2 — Schema reader

*Depends on: models.py. Produces: `backend/schema_reader.py`.*

```
TASK: Implement backend/schema_reader.py.

Public function:
  read_schema(gdb_path: str) -> SchemaModel

Behavior:
- Validate the path exists and endswith ".gdb" (a directory). Raise ValueError
  with a clear message otherwise.
- Use pyogrio.list_layers(gdb_path) to enumerate layers; for each layer use
  pyogrio.read_info(gdb_path, layer=name) to get fields, dtypes, geometry type,
  crs, and feature count.
- Map pyogrio/numpy dtypes to FieldType: int16/int32/int64/float32/float64 →
  same; object or str widths → "text"; datetime64 → "datetime"; date-like →
  "date"; anything else → "unknown". Field "length" comes from read_info's
  field width metadata where available for text fields, else null.
- Exclude OBJECTID/OID and geometry from the fields list.
- CRS: report "EPSG:xxxx" when an authority code is present in read_info's crs,
  else the raw crs string.
- Aliases, nullability, defaults, and per-field domain assignment, plus
  gdb-level DomainSchema list: read via osgeo.ogr (gdal). Open the gdb with
  ogr.Open, iterate layer defn fields for GetAlternativeNameRef(), IsNullable(),
  GetDefault(), GetDomainName(); dataset GetFieldDomainNames()/GetFieldDomain()
  for coded and range domains (coded_values keys coerced to str).
  WRAP the osgeo import in try/except ImportError. If unavailable: aliases stay
  null, nullable stays true, domains list is empty, and append the warning
  string "gdal not installed: aliases/domains unavailable" to
  SchemaModel.warnings.
- Never crash on a weird layer (e.g. annotation): catch per-layer exceptions,
  skip the layer, append a warning naming it.

Acceptance test: a __main__ block: `python -m backend.schema_reader <path.gdb>`
pretty-prints the SchemaModel JSON. I will run it against a real gdb and expect
layers, fields with types/lengths, and (if gdal present) domains.
```

---

## CHUNK 3 — Profiler

*Depends on: models.py. Produces: `backend/profiler.py`.*

```
TASK: Implement backend/profiler.py using DuckDB over pyarrow batches.

Public API:
  class Profiler:
      def __init__(self, cache_dir: str = "cache")
      def profile_layer(self, gdb_path: str, layer: str) -> None
      def get(self, gdb_path: str, layer: str, field: str) -> FieldProfile | None
      def status(self, gdb_path: str, layer: str) -> str   # "missing"|"running"|"done"

Behavior:
- Cache file: cache/<sha1 of gdb_path+layer+gdb folder mtime>.duckdb. If it
  exists and is complete, profile_layer returns immediately (idempotent).
- profile_layer reads the layer WITHOUT geometry in batches:
  pyogrio.read_arrow / open_arrow with read_geometry=False, batch_size=65536.
  Stream batches into a DuckDB table (register the arrow reader; CREATE TABLE
  AS SELECT). Memory must stay bounded — never materialize the full table in
  Python.
- Then compute per field, with plain SQL over that table:
  count, null_count, min/max (numeric + datetime), max(length(col)) for text,
  has_decimals for floats (bool_or(col != floor(col)) over non-nulls),
  approx/exact distinct_count, and top 10 value counts ONLY when
  distinct_count <= 1000. Store results in a `profiles` table inside the same
  duckdb file (field, json blob of the FieldProfile).
- get() reads from the profiles table and returns a FieldProfile.
- Thread-safety: profile_layer will be called from a background thread by the
  API. Use a module-level dict of locks keyed by cache path, and a "running"
  marker so status() is accurate. DuckDB connections must not be shared across
  threads — open per call.
- Keep it robust: a field whose stats query fails gets a FieldProfile with
  count filled and other stats null, plus stderr warning; never abort the layer.

Acceptance test: __main__ block: `python -m backend.profiler <gdb> <layer>`
profiles the layer, then prints the FieldProfile JSON for each field. On a
million-row layer this should run in seconds-to-a-couple-minutes and RAM should
stay far below the dataset size.
```

---

## CHUNK 4 — Transform engine

*Depends on: models.py. Produces: `backend/transforms.py`.*

```
TASK: Implement backend/transforms.py — the transform registry and executor.

Requirements:
- Implement every op in contract B4 with exactly those names, params, arities,
  and output-type rules.
- Registry: REGISTRY: dict[str, OpSpec] where OpSpec is a dataclass with
  name, label, kind ("transform"|"script"), n_inputs_min, n_inputs_max,
  params_schema (JSON-serializable dict), input_types, output_type.
  Provide registry_json() -> list[dict] for the /api/transforms endpoint.
- Executor:
    class ExecContext:  # built once per run/preview
        domain_maps: dict[str, DomainMap]
        source_batch: pyarrow.RecordBatch | None   # for python_expr row access
    def apply_op(op: str, params: dict, inputs: list[pa.ChunkedArray|pa.Array],
                 ctx: ExecContext) -> pa.Array
- Use pyarrow.compute for everything possible: utf8_trim_whitespace,
  utf8_upper/lower, replace_substring, binary_join_element_wise (concat),
  split_pattern + list element (split_part), cast, round, coalesce,
  strftime/strptime (date_format/date_parse). constant → pa.array of the
  batch length (executor receives target length via ctx or an explicit
  `length` argument — design apply_op(...) to also accept batch_len: int).
- domain_map: look up ctx.domain_maps[params["map_id"]]; build the remap by
  converting the input array to python list ONCE per batch, mapping string-keys,
  honoring unmapped policy ("null" → None, "passthrough" → original,
  "error" → raise ValueError naming up to 5 offending values), then cast the
  result list to params["out_type"].
- python_expr: compile(code, "<expr>", "eval") once; loop rows of the input
  (and ctx.source_batch converted to pylist once) evaluating with the
  namespace from B4. Collect results into pa.array. Slow is fine.
- Type propagation helper for validation/UI:
    def infer_output_type(op: str, params: dict,
                          input_types: list[FieldType]) -> FieldType
  (implements "same_as_input", params.to/params.type/params.out_type, "text",
  and "unknown" for python_expr).
- Graph compilation helper used by preview and export:
    def compile_plan(project: MappingProject)
        -> list[tuple[target_field: str, steps: list[PlanStep]]]
  Topologically order the transform nodes, and for each tgt: endpoint produce
  the ordered chain of (op, params, input_refs) needed to compute it, where
  input_refs are either source field names or prior step outputs. Raise
  ValueError on structural problems (delegate to project.graph_check()).
    def execute_plan(plan, batch: pa.RecordBatch, ctx) -> dict[str, pa.Array]
  Returns computed arrays keyed by target field, plus (for preview) expose
  intermediate node outputs via an optional collector dict argument.

Acceptance test: __main__ block that builds a tiny in-code RecordBatch and a
MappingProject exercising: src→trim→upper→tgt, concat of two fields,
cast float64→int32, domain_map with unmapped="null", and a python_expr
"value * 2 if value else None"; prints the resulting arrays. Must run with:
python -m backend.transforms
```

---

## CHUNK 5 — Validation engine

*Depends on: models.py, transforms.py (infer_output_type, compile_plan), profiler.py (read-only use). Produces: `backend/validation.py`.*

```
TASK: Implement backend/validation.py.

Public function:
  validate(project: MappingProject, source_schema: LayerSchema,
           target_schema: LayerSchema, profiler: Profiler|None,
           domains_by_name: dict[str, DomainSchema]) -> list[ValidationIssue]

Rules to implement (each with the stable code shown, per contract B3):
Project-level:
- GRAPH_INVALID (error): any string from project.graph_check().
- UNMAPPED_TARGET_FIELD (warning; error if the target field is non-nullable
  with no default): target field receives no edge.
- UNMAPPED_SOURCE_FIELD (info): source field feeds nothing.
- DUPLICATE_TARGET (error): >1 edge into one tgt: endpoint (also caught by
  graph_check; keep the specific code).
Per terminal edge (into tgt:X), using the chain's inferred output type
(transforms.infer_output_type propagated through the plan) vs FieldSchema of X:
- TYPE_MISMATCH (error): inferred type not safely storable in target type.
  Safe matrix: int widening ok; int→float ok; float→int NOT ok (see next);
  anything→text ok; text→non-text NOT ok unless a cast node produced it;
  date/datetime→text ok; text→date NOT ok; unknown→anything = warning
  UNKNOWN_TYPE instead of error.
- PRECISION_LOSS (warning, upgraded to include counts when profile available):
  float→int via cast, or float64→float32, or int64→int32. When the chain is a
  DIRECT src→[casts only]→tgt path and profiler has the source field: use
  has_decimals / min / max to report affected reality ("values contain
  decimals", "max 3.2e10 exceeds int32 range" → then it's RANGE_OVERFLOW error).
- TEXT_TRUNCATION (warning; error if >0 affected and target non-nullable...
  no — keep it warning, with affected_count): target text length < source
  max_length from profile (direct paths only). Include affected_count by
  querying nothing new — use profile.max_length vs target length; if profile
  has top_values or the profiler exposes the duckdb file, you may compute the
  exact count with one SQL query; otherwise set affected_count null and say
  "up to N chars found". samples: up to 5 from top_values that exceed.
- NULLS_INTO_NON_NULLABLE (warning with count): profile.null_count > 0 and
  target field non-nullable with no default and no coalesce/constant in chain.
- DOMAIN_TARGET_UNMAPPED_VALUES (warning): target field has a coded domain and
  the chain does NOT end in a domain_map; if profile.top_values exist, list
  source values absent from the target domain's codes (samples + count).
- DOMAIN_MAP_INCOMPLETE (error if unmapped=="error", else warning): a
  domain_map node whose value_map keys don't cover profile.top_values (only
  checkable when distinct_count <= 1000; otherwise emit info
  DOMAIN_MAP_UNVERIFIED).
Node-level:
- SCRIPT_OUTPUT_UNKNOWN (info): python_expr output type is unknown; final cast
  recommended.
- BAD_PARAMS (error): params fail the op's params_schema (missing required,
  wrong primitive type).
Design: a list of small rule functions, each taking a shared RuleContext
(project, schemas, profiles dict, domains, compiled plan) and yielding issues.
Profiles may be None/partial (profiling still running) — every profile-based
rule must silently soften to its no-profile behavior.

Acceptance test: __main__ builds an in-code source schema {NAME text 200,
VAL float64 with has_decimals}, target {NAME text 50 non-nullable,
CODE int32 with coded domain}, fake profiles, and a project mapping
NAME→NAME and VAL→cast(int32)→CODE; prints issues. Expected: TEXT_TRUNCATION,
PRECISION_LOSS, DOMAIN_TARGET_UNMAPPED_VALUES, UNMAPPED_SOURCE/TARGET infos.
Run: python -m backend.validation
```

---

## CHUNK 6 — Preview engine

*Depends on: models.py, transforms.py. Produces: `backend/preview.py`.*

```
TASK: Implement backend/preview.py.

Public function:
  preview(project: MappingProject, n: int = 100) -> dict
  # returns exactly the /api/preview response shape from contract B5

Behavior:
- Read the first n rows of the source layer: pyogrio.read_arrow with
  max_features=n (or open_arrow and take the first batch then slice),
  read_geometry=False.
- Build ExecContext (domain_maps from project; source_batch set).
- compile_plan + execute_plan with the intermediates collector enabled.
- Response: "columns" = ordered target field names that have mappings;
  "rows" = list of n row-lists with values JSON-safe (convert pa scalars:
  datetimes → ISO strings, bytes → base64 or "<blob>", NaN/None → null);
  "intermediates" = {node_id: [n JSON-safe values]} for every transform node.
- If execution of one target chain raises, do not fail the whole preview:
  that column's values become the string "ERROR: <msg>" repeated, and add key
  "errors": {target_field: msg} to the response.

Acceptance test: __main__: python -m backend.preview <gdb> <layer> runs a
hardcoded trivial project (first text field → upper → same name in a fake
target) and prints the response dict. I will verify values look transformed.
```

---

## CHUNK 7 — Exporter

*Depends on: models.py, transforms.py, validation.py. Produces: `backend/exporter.py`.*

```
TASK: Implement backend/exporter.py — creates the destination feature class
and streams the data.

Public function:
  export(project: MappingProject, source_schema: LayerSchema,
         issues: list[ValidationIssue], force: bool = False) -> dict
  # returns {"ok": bool, "written": int, "warnings": [str]} per contract B5

Behavior:
- If any issue.severity == "error" and not force: return ok=False with issues
  (the API layer will shape this).
- Domains first: if osgeo available and project.target.domains non-empty,
  open/create the target gdb with ogr ("OpenFileGDB" driver, ogr.GetDriverByName
  ("OpenFileGDB").CreateDataSource for a new gdb) and AddFieldDomain for each
  coded/range domain that doesn't already exist. If osgeo missing: warning
  "domains skipped (gdal not installed)".
- Geometry passthrough: geometry is copied unchanged. Read source with
  pyogrio.open_arrow(gdb, layer, batch_size=65536, return geometry WKB).
- For each batch: execute_plan → dict of target field arrays; assemble a new
  RecordBatch with the target field order from target schema + the geometry
  column; append.
- Writing: use pyogrio.write_arrow (or pyogrio.raw.write) to the target gdb,
  layer=project.target.layer, driver="OpenFileGDB", geometry_type and crs from
  the SOURCE layer (geometry is passthrough), with append=True after the first
  batch. First batch creates the layer. Promote field metadata:
  - width for text fields (pyogrio supports gdal layer creation options /
    field widths via the arrow schema metadata; if not achievable through
    pyogrio's API, fall back to creating the layer + fields explicitly with
    ogr (alias via SetAlternativeName, width, nullable, default, and
    SetDomainName per field) and then writing batches with ogr feature
    writing from arrow via layer.WritePyArrow if the gdal build has it,
    else per-row SetField from batch pylists — correctness over speed, but
    prefer the fast paths and only degrade when unavailable).
- Progress: print "written X / Y" every batch to stdout.
- Return written row count and warnings (skipped domains, alias fallbacks...).
- Target mode "existing": open target gdb, verify the layer exists and every
  mapped target field exists with compatible type; append batches; NEVER
  modify the existing schema.

Acceptance test: __main__: python -m backend.exporter <src.gdb> <layer>
<out.gdb> runs a hardcoded identity-ish project (map 2-3 fields with one
upper-case transform, new target schema) and writes out.gdb. I will open the
result in ArcGIS Pro/QGIS and check: geometry, CRS, field types/lengths,
row count, and (gdal present) domain existence + assignment.
```

---

## CHUNK 8 — Project manager

*Depends on: models.py. Produces: `backend/project.py`.*

```
TASK: Implement backend/project.py.

Public API:
  save_project(name: str, project: MappingProject, dir: str = "projects") -> str
  list_projects(dir: str = "projects") -> list[dict]   # name, path, modified ISO
  load_project(path: str) -> MappingProject

Behavior:
- Filename: slugify(name) + ".json", pretty-printed model_dump_json(indent=2).
  Overwrite silently (personal tool). Return absolute path.
- load_project validates with MappingProject.model_validate_json and checks
  version == 1, raising ValueError("unsupported project version") otherwise.
- Add fingerprint helpers:
    schema_fingerprint(layer: LayerSchema) -> str   # sha1 of sorted
      (name,type,length) tuples
  save_project embeds fingerprints into the JSON under key "_fingerprints"
  (source/target) via a wrapper dict; load_project returns both the project
  and, if present, the stored fingerprints:
    load_project(path) -> tuple[MappingProject, dict|None]
  (Adjust save format accordingly: {"_fingerprints": {...}, "project": {...}}.
  Keep backward compat: if the file is a bare MappingProject, load it with
  fingerprints=None.)

Acceptance test: __main__ round-trips a minimal project: save → list → load,
asserts equality of model dumps, prints OK. Run: python -m backend.project
```

---

## CHUNK 9 — FastAPI backend

*Depends on: ALL previous backend files. Produces: `backend/main.py`.*

```
TASK: Implement backend/main.py wiring everything to the HTTP API in
contract B5. Paste of all previous backend modules is provided.

Requirements:
- FastAPI app named `app`. Serve frontend/index.html at GET / with
  FileResponse. Mount nothing else static (single-file frontend).
- App state (module-level singletons): one Profiler; dicts caching SchemaModel
  per opened gdb path (source and target); the domains-by-name dict from the
  most recently opened source+target schemas (merged, target wins).
- POST /api/source/open: read_schema; store; launch
  threading.Thread(profile_layer for EVERY layer? NO — only lazily). Actually:
  accept optional "layer" in the body; when provided, start a daemon thread
  profiling that single layer. When the frontend later selects a layer it
  calls open again with the layer set. Idempotent.
- GET /api/source/profile: return profiler.get(...) or {"status": profiler
  .status(...)} when not done. 404 detail if the source was never opened.
- POST /api/validate: resolve source/target LayerSchemas from cached
  SchemaModels using project.source/target (404 detail if unknown); call
  validation.validate; return {"issues": [...]}. Must respond fast (<200ms
  typical) — profiles are read from cache only, never computed here.
- POST /api/preview, /api/export, /api/project/*: thin wrappers over the
  respective modules, matching contract B5 exactly. /api/export runs
  validation first itself, honors force, and streams progress to stdout only
  (response is sent at completion; that's acceptable).
- GET /api/transforms: transforms.registry_json().
- CORS: not needed (same origin). Add a global exception handler that converts
  ValueError to HTTPException 400 with the message.
- Keep main.py under ~250 lines; logic lives in the modules.

Acceptance test: `python run.py` opens the browser to a page (index.html may
be a placeholder "hello" file at this point); then, from another terminal,
curl each endpoint against a real gdb and confirm contract-shaped JSON:
open source, poll profile until done, validate a trivial project, preview.
Provide the exact curl commands (with a sample JSON body file) in a comment
block at the bottom of main.py.
```

---

## CHUNK 10 — Frontend (single-file React Flow UI)

*Depends on: contracts B1–B5 only (no backend code needed). Produces: `frontend/index.html`. This is the biggest chunk; if the LLM struggles, split it into 10a (layout + schema panels + canvas) and 10b (validation panel, preview modal, domain-map editor, project save/load) and ask it to output the full updated file each time.*

```
TASK: Build frontend/index.html — the complete UI in ONE file.

Hard constraints:
- Script tags only, from unpkg or jsdelivr: react@18 UMD, react-dom@18 UMD,
  reactflow@11 UMD (+ its CSS via <link>), @babel/standalone. App code in one
  <script type="text/babel"> block. No fetch of any other local file.
- Talks ONLY to the API in contract B5 on the same origin. All payloads match
  contracts B1–B4 exactly.

Layout (dark theme, system font, CSS in a <style> block):
- Top bar: source gdb path input + "Open" • source layer <select> •
  target gdb path input + "Open" • target layer <select> OR "New layer…"
  button • project name input • Save / Load (dropdown from /api/project/list)
  • Preview button • Export button.
- Left panel: source fields list (name, type, length, small badges: domain,
  nulls% once profile arrives — poll /api/source/profile per field every 2s
  until done). Each field is a draggable ReactFlow node anchored in a column.
- Right panel: target fields column, same style. For "New layer…" mode show
  an editable field list (add/remove field rows: name, type select, length,
  nullable checkbox, domain select) that builds target.schema client-side.
- Center: ReactFlow canvas. Source field nodes pinned left, target pinned
  right (fixed x, evenly spaced y, not user-movable vertically is fine).
  User drags from a source handle to a target handle to create an edge, or
  drops a transform node in between (toolbar of transform buttons built from
  GET /api/transforms; clicking adds a node mid-canvas; nodes are movable;
  edges connect src→node in / node out→tgt, honoring n_inputs with ports
  in0..inN rendered as separate handles).
- Node inspector (right drawer when a node/edge is selected): shows op params
  as a form generated from params_schema; for op domain_map shows the DOMAIN
  MAP EDITOR: two columns — left: distinct source values (from the field's
  profile top_values) with counts; right: a select of target domain codes per
  value + an "unmapped policy" select; writes into project.domain_maps.
  For python_expr: a <textarea> with monospace font (no Monaco — CDN Monaco
  is allowed if trivial, else plain textarea).
- Validation panel (bottom, collapsible): calls POST /api/validate 400ms
  debounced after ANY project change; renders issues grouped by severity with
  icons (✗ ⚠ ℹ), message, affected_count, samples; clicking an issue
  highlights (ReactFlow selection) its edge/node; edges colored by worst
  issue: red/orange/default.
- Preview modal: POST /api/preview; table of columns × 100 rows; when a
  transform node is selected, show its intermediates as an extra highlighted
  column.
- Export button: disabled while errors exist (show count on the button);
  confirm dialog; POST /api/export; show written count or the blocking issues.
  Include a small "force" checkbox for override.

State: one top-level `project` object in React state mirroring MappingProject
exactly; every mutation goes through a single updateProject() that also
triggers the debounced validate. Serialize node positions into
node.params["_pos"] = [x,y] so Save/Load restores the canvas layout
(backend ignores unknown params keys — they're already free-form).

Quality bar: it must actually run when served by the Chunk 9 backend. No
placeholder functions. Handle fetch errors by showing detail strings in a
toast div. ~800-1200 lines is expected; output the COMPLETE file.
```

---

## CHUNK 11 — Integration pass (do this yourself or with one final LLM session)

```
TASK: End-to-end test and fix.

1. pip install -r requirements.txt in the venv; python run.py.
2. Open a real source gdb; confirm schema + profiles appear.
3. Build a real mapping: one direct map, one trim→upper chain, one
   float→cast→int with a deliberate precision-loss warning, one text 200→50
   truncation warning, one domain_map.
4. Preview 100 rows; verify every intermediate.
5. Export to a new gdb; open in ArcGIS Pro/QGIS; verify geometry, CRS, types,
   lengths, aliases, domains, row count.
6. Save the project, restart the app, load it, re-export.
For each failure, paste the traceback plus ONLY the relevant module back into
an LLM with Section A + the relevant contract section and the instruction:
"Fix this bug without changing any contract."
```

---

# SECTION D — Delegation tips

- **One chunk per conversation.** Fresh context each time: Section A + Section B + the chunk prompt + the dependency files it lists. Don't carry old chats forward.
- **Chunks 2–8 are parallelizable** across different LLMs/sessions once Chunk 1 exists, because they only share `models.py` and the contracts. Chunks 9 and 10 come last.
- **If generated code drifts from a contract**, quote the exact contract line back and say "regenerate conforming to this; the contract is frozen." Never patch the contract to match the code.
- **Keep a `KNOWN_ISSUES.md`** as you integrate; feed it into Chunk 11 sessions.
- The riskiest chunks are **7 (exporter)** — pyogrio/ogr write-path capabilities vary by GDAL version, so expect one fix-it round-trip — and **10 (frontend)**, which is big; use the 10a/10b split if output gets truncated.
