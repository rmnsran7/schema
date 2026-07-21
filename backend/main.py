"""FastAPI app for GDB Schema Mapper. See CLAUDE.md contract B5 and
BUILD_PLAN.md Chunk 9.

Wires the frozen modules (schema_reader, profiler, transforms, validation,
preview, exporter, project) to the HTTP API. No business logic lives here --
every endpoint is a thin resolve-cached-state-then-call-the-module wrapper.

App state (module-level singletons): `_profiler` (one Profiler); `_source_schemas`
/ `_target_schemas` (dict[gdb_path -> SchemaModel] caches); `_current_source_gdb`
(most recently opened source gdb_path -- see ambiguity note 4 below); and
`_domains_by_name` (merged DomainSchema-by-name from the most recently opened
source+target schemas, target wins on collision, rebuilt on every open call).

Ambiguity-note resolutions (full rationale in the agent report):
1. target/open does NOT trigger profiling -- profiles are only ever fetched
   for SOURCE fields, so target/open is pure read_schema()+cache.
2. /api/export calls validate() itself, then exporter.export(...); the
   response is reshaped to match B5 exactly (ok=True keeps written/warnings;
   ok=False keeps only issues).
3. domains_by_name = source SchemaModel.domains merged with target's,
   target wins on name collision.
4. GET /api/source/profile has no gdb_path query param per B5, so the
   most-recently-opened source gdb_path is tracked as module state.
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse

from backend.exporter import export as exporter_export
from backend.models import DomainSchema, LayerSchema, MappingProject, SchemaModel
from backend.preview import preview as run_preview
from backend.profiler import Profiler
from backend.project import list_projects, load_project, save_project
from backend.schema_reader import read_schema
from backend.transforms import registry_json
from backend.validation import validate as run_validate

app = FastAPI(title="GDB Schema Mapper")

# --- module-level singleton state ------------------------------------------

_profiler = Profiler(cache_dir="cache")
_source_schemas: dict[str, SchemaModel] = {}
_target_schemas: dict[str, SchemaModel] = {}
_current_source_gdb: str | None = None
_domains_by_name: dict[str, DomainSchema] = {}


def _rebuild_domains_by_name() -> None:
    """Merge domains from every cached source SchemaModel, then every cached
    target SchemaModel (target wins on name collision), per ambiguity note 3.
    """
    merged: dict[str, DomainSchema] = {}
    for schema in _source_schemas.values():
        for d in schema.domains:
            merged[d.name] = d
    for schema in _target_schemas.values():
        for d in schema.domains:
            merged[d.name] = d
    _domains_by_name.clear()
    _domains_by_name.update(merged)


def _find_layer(schema: SchemaModel, layer_name: str) -> LayerSchema:
    for lyr in schema.layers:
        if lyr.name == layer_name:
            return lyr
    raise HTTPException(
        status_code=404,
        detail=f"layer {layer_name!r} not found in opened gdb {schema.gdb_path!r}",
    )


def _resolve_source_target(project: MappingProject) -> tuple[LayerSchema, LayerSchema]:
    """Resolve the source and target LayerSchema for `project` from the
    cached SchemaModels, raising 404 HTTPExceptions if the gdb hasn't been
    opened yet (via POST /api/source/open or /api/target/open).
    """
    src_schema = _source_schemas.get(project.source.gdb_path)
    if src_schema is None:
        raise HTTPException(
            status_code=404,
            detail=(
                f"source gdb {project.source.gdb_path!r} was never opened "
                "(call POST /api/source/open first)"
            ),
        )
    src_layer = _find_layer(src_schema, project.source.layer)

    if project.target.mode == "new":
        if project.target.schema_ is None:
            raise HTTPException(
                status_code=400,
                detail='target.mode is "new" but target.schema is missing',
            )
        tgt_layer = project.target.schema_
    else:
        tgt_schema = _target_schemas.get(project.target.gdb_path)
        if tgt_schema is None:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"target gdb {project.target.gdb_path!r} was never opened "
                    "(call POST /api/target/open first)"
                ),
            )
        tgt_layer = _find_layer(tgt_schema, project.target.layer)

    return src_layer, tgt_layer


# --- global exception handler: ValueError -> HTTP 400 ----------------------


@app.exception_handler(ValueError)
async def _value_error_handler(request: Request, exc: ValueError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"detail": str(exc)})


# --- frontend ----------------------------------------------------------------


@app.get("/")
def get_index() -> FileResponse:
    return FileResponse("frontend/index.html")


# --- source / target schema endpoints ---------------------------------------


@app.post("/api/source/open")
def source_open(body: dict[str, Any]) -> SchemaModel:
    global _current_source_gdb
    gdb_path = body.get("gdb_path")
    if not gdb_path:
        raise HTTPException(status_code=400, detail='"gdb_path" is required')

    schema = read_schema(gdb_path)  # raises ValueError -> 400 via handler above
    _source_schemas[gdb_path] = schema
    _current_source_gdb = gdb_path
    _rebuild_domains_by_name()

    layer = body.get("layer")
    if layer:
        # Idempotent: profile_layer() itself no-ops if the cache is already
        # built for this (gdb_path, layer, mtime); start it in a daemon
        # thread so this endpoint returns immediately.
        thread = threading.Thread(
            target=_profiler.profile_layer, args=(gdb_path, layer), daemon=True
        )
        thread.start()

    return schema


@app.get("/api/source/profile")
def source_profile(layer: str, field: str) -> Any:
    if _current_source_gdb is None:
        raise HTTPException(
            status_code=404,
            detail="no source gdb has been opened yet (call POST /api/source/open first)",
        )
    profile = _profiler.get(_current_source_gdb, layer, field)
    if profile is not None:
        return profile
    return {"status": _profiler.status(_current_source_gdb, layer)}


@app.post("/api/target/open")
def target_open(body: dict[str, Any]) -> SchemaModel:
    gdb_path = body.get("gdb_path")
    if not gdb_path:
        raise HTTPException(status_code=400, detail='"gdb_path" is required')

    schema = read_schema(gdb_path)  # raises ValueError -> 400 via handler above
    _target_schemas[gdb_path] = schema
    _rebuild_domains_by_name()
    return schema


# --- validate / preview / export ---------------------------------------------


@app.post("/api/validate")
def validate_endpoint(project: MappingProject) -> dict[str, Any]:
    src_layer, tgt_layer = _resolve_source_target(project)
    issues = run_validate(project, src_layer, tgt_layer, _profiler, _domains_by_name)
    return {"issues": [i.model_dump() for i in issues]}


@app.post("/api/preview")
def preview_endpoint(body: dict[str, Any]) -> dict[str, Any]:
    project = MappingProject.model_validate(body["project"])
    n = body.get("n", 100)
    return run_preview(project, n=n)


@app.post("/api/export")
def export_endpoint(body: dict[str, Any]) -> dict[str, Any]:
    project = MappingProject.model_validate(body["project"])
    force = bool(body.get("force", False))

    src_layer, tgt_layer = _resolve_source_target(project)
    issues = run_validate(project, src_layer, tgt_layer, _profiler, _domains_by_name)

    result = exporter_export(project, src_layer, issues, force=force)
    if result["ok"]:
        return {"ok": True, "written": result["written"], "warnings": result["warnings"]}
    return {"ok": False, "issues": result["issues"]}


# --- project persistence -----------------------------------------------------


@app.post("/api/project/save")
def project_save(body: dict[str, Any]) -> dict[str, str]:
    name = body.get("name")
    if not name:
        raise HTTPException(status_code=400, detail='"name" is required')
    project = MappingProject.model_validate(body["project"])
    path = save_project(name, project, dir="projects")
    return {"path": path}


@app.get("/api/project/list")
def project_list() -> dict[str, Any]:
    return {"projects": list_projects(dir="projects")}


@app.post("/api/project/load")
def project_load(body: dict[str, Any]) -> MappingProject:
    path = body.get("path")
    if not path:
        raise HTTPException(status_code=400, detail='"path" is required')
    if not Path(path).is_file():
        raise HTTPException(status_code=404, detail=f"project file not found: {path!r}")
    project, _fingerprints = load_project(path)
    return project


# --- transform registry -------------------------------------------------------


@app.get("/api/transforms")
def transforms_endpoint() -> list[dict[str, Any]]:
    return registry_json()


# ---------------------------------------------------------------------------
# HOW TO TEST (see BUILD_PLAN.md Chunk 9 acceptance test)
#
# Start: .venv/Scripts/python.exe -m uvicorn backend.main:app --host 127.0.0.1 --port 8765
#
#   curl.exe http://127.0.0.1:8765/
#   curl.exe -X POST http://127.0.0.1:8765/api/source/open -H "Content-Type: application/json" \
#     -d "{\"gdb_path\": \"test_data/sample.gdb\", \"layer\": \"Roads_Sample\"}"
#   curl.exe "http://127.0.0.1:8765/api/source/profile?layer=Roads_Sample&field=ROAD_NAME"
#   curl.exe http://127.0.0.1:8765/api/transforms
#   curl.exe -X POST http://127.0.0.1:8765/api/validate -H "Content-Type: application/json" --data @scratch_project.json
#   curl.exe -X POST http://127.0.0.1:8765/api/preview -H "Content-Type: application/json" -d "{\"project\": <project>, \"n\": 100}"
#   curl.exe -X POST http://127.0.0.1:8765/api/project/save -H "Content-Type: application/json" -d "{\"name\": \"Test\", \"project\": <project>}"
#   curl.exe http://127.0.0.1:8765/api/project/list
#   curl.exe -X POST http://127.0.0.1:8765/api/project/load -H "Content-Type: application/json" -d "{\"path\": \"<path from save>\"}"
#
# See the agent report for the actual JSON project body used and trimmed responses.
# ---------------------------------------------------------------------------
