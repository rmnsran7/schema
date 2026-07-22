# Known Issues / Workarounds

## gdal (osgeo) is not pip-installable in this dev environment

`pip install gdal` fails to build on this Windows machine: it needs the
native GDAL headers/libs (gdal.h, cpl_port.h, ...), which normally come from
conda-forge or OSGeo4W — both disallowed by CLAUDE.md (no conda, no admin
rights). This is expected and is exactly the situation CLAUDE.md's "gdal may
be unavailable at runtime" constraint plans for.

Consequence: `import osgeo` fails in this dev venv. Every code path that
needs GDAL/OGR bindings (schema_reader aliases/nullability/domains,
exporter domain creation and the ogr fallback write path) runs in its
"gdal not installed" degraded mode during development and testing here.
That degraded path is real production behavior for any user who also can't
get osgeo installed, not just a test stub — so it must stay correct, not
just non-crashing.

If gdal ever does get installed (e.g. via a manylinux wheel or a future pip
release with bundled binaries), the gdal-present code paths should be
re-tested; they have only been exercised via code review, not execution, in
this environment.

Core geodata I/O (pyogrio, which bundles its own GDAL build) works fine
without osgeo — that's the primary read/write path per CLAUDE.md and is
unaffected.

## Synthetic test fixture

No real .gdb was available for testing. `scripts/make_sample_gdb.py` builds
`test_data/sample.gdb` (layer `Roads_Sample`, 500 point features, fields
ROAD_NAME (text, some nulls), LANE_COUNT (text — see note below), LENGTH_M
(float64), SPEED_CODE (int32)) using pyogrio's raw write path directly
(manual WKB point encoding, no shapely/geopandas). Regenerate with:

```
.venv/Scripts/python.exe scripts/make_sample_gdb.py
```

Note: LANE_COUNT was intended as a nullable int32 field but pyogrio wrote it
as text (OFTString) because the source numpy array was object-dtype (needed
to hold None). Not fixed since it's a throwaway dev fixture, not shipped
code — SPEED_CODE covers the int32 case and ROAD_NAME covers nullable text.

## Exporter (Chunk 7): GDAL/pyogrio write-path findings

All findings below were established empirically against the GDAL 3.12.4
bundled inside pyogrio 0.13.0 in this venv (`pyogrio.__gdal_version__`).

- **Field width/alias/nullable DO work through pure pyogrio** — no osgeo
  needed. GDAL's `OGRLayer::CreateFieldFromArrowSchema` honors per-field
  Arrow schema metadata keys `GDAL:OGR:width`, `GDAL:OGR:alternative_name`,
  `GDAL:OGR:nullable`, `GDAL:OGR:default`, `GDAL:OGR:domain_name` when
  `pyogrio.write_arrow` creates the layer (first batch, `append=False`).
  Verified by writing and then grepping the output gdb's system-table XML
  definition (`a00000004.gdbtable`) for `<Length>`, `AliasName`,
  `<IsNullable>` — pyogrio's `read_info` does not expose width/alias, so
  that XML grep is currently the only osgeo-free way to verify them.
  Consequence: the per-feature ogr fallback write path that BUILD_PLAN.md
  offered as a contingency is unnecessary and was intentionally NOT
  implemented; `pyogrio.write_arrow` is the exporter's single write path.
- **String defaults are dropped** by the OpenFileGDB driver on this arrow
  write path: `GDAL:OGR:default` = `7` on an int32 field persists as
  `<DefaultValue>7</DefaultValue>`, but `'zzz'` (OGR SQL quoting) and bare
  `zzz` on a string field both silently vanish. exporter.py still sets the
  key and emits a warning for text/guid fields with defaults.
- **`GDAL:OGR:domain_name` referencing a domain that doesn't exist in the
  gdb is silently ignored** (no error, no domain reference written). So
  domain creation (osgeo-only, `gdal.Dataset.AddFieldDomain`) must happen
  BEFORE the first `write_arrow` call creates the layer — exporter.py does
  domains first for this reason. With osgeo absent (this venv), fields keep
  the metadata key but end up with no domain, matching the "domains skipped
  (gdal not installed)" warning.
- **Appending works as needed**: `write_arrow(..., append=True)` appends
  batches to an existing OpenFileGDB layer; writing a *different* layer
  name with `append=False` into an existing .gdb adds a second layer
  (does not clobber the dataset); appending a table containing only a
  subset of the layer's fields fills the missing fields with NULL and
  matches columns by name. All verified by execution.
- **Untested-by-execution osgeo path**: `backend/exporter.py::_ensure_domains`
  (create gdb via `ogr.GetDriverByName("OpenFileGDB").CreateDataSource` if
  missing, reopen with `gdal.OpenEx(..., OF_VECTOR | OF_UPDATE)` — the
  domain API lives on `gdal.Dataset`, not `ogr.DataSource` — then
  `ogr.CreateCodedFieldDomain` / `ogr.CreateRangeFieldDomain` +
  `AddFieldDomain`). Written to the documented GDAL Python API and code
  reviewed, but osgeo cannot be installed here (see top of this file), so
  it has never executed. Re-test if osgeo ever becomes available.

## Chunk 10 (frontend) fix

Manual browser testing turned up a real bug: in "new" target mode, the
target gdb_path text input only wrote into `project.target.gdb_path` at the
moment `startNewLayer()` ran (i.e. when "New layer…" was clicked). Editing
the path afterward only updated local UI state, not the project — and the
only way to force a re-sync (re-clicking "New layer…") unconditionally
rebuilt `target.schema.fields` from the source schema, silently discarding
any custom field edits made in between. Fixed by live-syncing
`project.target.gdb_path` on every keystroke while `target.mode === "new"`,
so no re-click (and no destructive reset) is ever needed. Verified via
browser automation: typing into the path field now fires `/api/validate`
automatically, and a customized field list survives further path edits.

## Chunk 11 (integration pass) results

Ran the full pipeline against `test_data/sample.gdb` (synthetic fixture,
no real ArcGIS-produced .gdb was available) via the live HTTP API:
open source -> validate (a project mixing a direct passthrough, a
trim->upper chain, a float64->int32 cast, and a domain_map all together)
-> preview (verified every intermediate value by hand) -> export -> read
back with pyogrio -> save project -> restart the server (fresh process,
empty caches) -> list/load the saved project -> re-export. All stages
passed; see the session for exact values checked.

One finding, not a bug: `GDAL:OGR:width` on a text field is schema
metadata only on this write path — OpenFileGDB does not truncate
overlong string values at write time just because a narrower width is
declared. The app's own TEXT_TRUNCATION validation warning is therefore
the only truncation signal; the exporter intentionally does not
truncate strings itself (contract doesn't ask for it, and doing so
silently would hide data loss rather than surface it).

**Not done**: opening the exported .gdb in ArcGIS Pro or QGIS to
visually confirm geometry/CRS/field types/aliases/domains, per
BUILD_PLAN.md's explicit instruction that chunks 10 and 11 get a human
check rather than self-certification. Everything checked here was done
programmatically (pyogrio readback + browser automation); a real GIS
desktop app was not available in this environment.

## arcpy fallback (owner-approved CLAUDE.md amendment, 2026-07-20)

`backend/arcpy_bridge.py` shells out to ArcGIS Pro's bundled
`arcgispro-py3\python.exe` (never imports arcpy into this venv) to cover
the two osgeo-only feature areas when osgeo is missing:
- schema_reader: domains + aliases/nullable/default/domain-assignment
  (warning becomes "gdal not installed: using arcpy fallback for
  aliases/domains").
- exporter: domain creation before layer write, plus an idempotent
  AssignDomainToField pass after writing (belt-and-braces, since
  arcpy-created domains + GDAL:OGR:domain_name metadata binding is
  unverified).

Interpreter discovery: ARCGIS_PRO_PYTHON env var, else the standard
Program Files / per-user install paths. **Untested-by-execution in this
dev environment** (no ArcGIS Pro here — same convention as the osgeo
paths): verified only that every fallback degrades to the exact pre-arcpy
behavior when ArcGIS Pro is absent. First run on a machine with ArcGIS
Pro should sanity-check `python -m backend.arcpy_bridge <some.gdb>`.
Expect each arcpy call to take several seconds (cold arcpy import).

## Merge-fields workflow (added at owner request)

"New layer…" now builds the target schema as the UNION of the selected
existing target layer's fields and the source layer's fields (deduped by
case-insensitive name, target definition wins), names it
"<targetlayer>_merged", auto-creates passthrough edges for every
name-matched unmapped field (existing user mappings are preserved), and
leaves unmatched template fields NULL-filled (with an export warning).
The ✕ button on a field row excludes it (and drops its edges); "Auto-map"
re-runs name matching after manual edits. Verified end-to-end in the
browser against test_data/template.gdb (scripts/make_template_gdb.py).

## Coded-domain source fields arrived dictionary-encoded (owner-reported bug, fixed)

Owner hit `cannot cast values for target field 'OPERABLE' from
dictionary<values=string, indices=int16, ordered=0> to int16: Failed to
parse string: 'True' as a scalar of type int16` on export. Root cause,
confirmed against GDAL's `AddDictToSchema` (ogr/ogrsf_frmts/generic/ogrlayerarrow.cpp):
when a SOURCE field has a coded-value domain, GDAL's Arrow stream — the path
`pyogrio.raw.open_arrow` / `pyogrio.read_arrow` / `pyogrio.open_arrow` always
uses — exposes that field as an Arrow **dictionary** array: the storage
buffer holds the raw stored codes (which double as dictionary indices) and
the attached dictionary holds the domain's code->description strings. Every
transform/cast in this app expects the raw stored value, so the description
string leaked in and broke numeric casts.

Per owner instruction, this app now treats domains as SOURCE-side display
metadata only, never storage: `backend/transforms.py::strip_domain_dictionaries`
(and the `_reader` variant for streaming reads) replaces any dictionary-typed
column with its raw index array (preserving nulls) before any transform runs.
Wired into all three source-data read paths: `exporter.py` (per-batch, before
`execute_plan`), `preview.py` (`read_arrow` result), and `profiler.py`
(`RecordBatchReader` feeding DuckDB — cache key bumped with a `|raw1` suffix
so pre-fix cached profiles, which would have profiled description strings
instead of codes for any domain field, are invalidated and rebuilt).
TARGET-side domains are unaffected: `domain_map`'s value-mapping and the
DomainMapEditor's target-domain coded-value dropdown are unchanged; only the
value the SOURCE side operates on changed (raw code, not description).

Not execution-tested against a REAL coded domain (osgeo/arcpy unavailable in
this dev environment, so no domain can be created in a `.gdb` here to read
back) — verified instead by (1) reading GDAL's own C++ source for the exact
encoding it produces, and (2) a synthetic pyarrow unit test that builds a
`DictionaryArray` shaped exactly like GDAL's (int16 indices == raw codes,
string dictionary == descriptions, one null) and confirms
`strip_domain_dictionaries` recovers the codes losslessly, that the
originally-failing cast now succeeds, and that the reader-wrapper and
no-dictionary-present no-op paths both behave correctly. Re-verify against a
real coded-domain gdb if osgeo/ArcGIS Pro ever becomes available here.

## "Add unmatched fields" fanning a connected source field out a second time (owner-reported bug, fixed)

Owner reported: after manually connecting some fields, clicking "Add
unmatched fields" created a second, unwanted connection for a field that
already had one. Root cause: the merge only checked whether a *target*
field name already had an incoming edge before auto-mapping by name — it
never checked whether the *source* field feeding an existing mapping (e.g.
via a transform chain to a differently-named target field) was already
"spoken for". So a source field like `ROAD_NAME` already feeding
`trim -> upper -> tgt:ROAD_NAME_CLEAN` would ALSO get a brand new raw
`ROAD_NAME` field added to the output schema and auto-mapped
(`src:ROAD_NAME -> tgt:ROAD_NAME`), since no target field of that exact
name existed yet to trip the "already mapped" check.

Fixed in `frontend/index.html`: both `applyMergeToNew` (deciding which
source-only fields to append to the schema) and `autoMapByName` (deciding
which unmapped fields to auto-wire) now also skip any source field that
already appears as the `from` of an existing edge (`usedSourceFieldsLower`).
Manual drag-and-drop connections on the canvas are untouched by this
restriction — a user can still deliberately fan a source field out to
multiple targets by hand; only the automatic convenience actions were
tightened. Verified with a Node.js harness replaying the exact merge/auto-map
functions against a transform-chain scenario: before the fix, a second
`ROAD_NAME` field + edge appeared after one click; after the fix, none does.

## Dev-harness note: phantom /api/export requests during browser testing

While testing in Claude Code's embedded browser pane, POST /api/export
requests reached the server without the page sending them (fetch-spy in
the page proved the page was idle; the export confirm dialog never left
its idle state). Root cause: the embedded pane's network layer replays
previously recorded requests when the pane reloads — visible as repeated
identical request batches in its network log. NOT an app bug: with the
spy installed and no pane reloads, opening the export confirm dialog
sends nothing, and the only export fetch ever observed traces to
runExport (the "Run export" button handler). If a layer ever appears
unexpectedly during similar embedded-browser testing, suspect the
harness, and test with a normal browser before debugging the app.
