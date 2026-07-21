"""Project manager for GDB Schema Mapper. See CLAUDE.md Chunk 8 / BUILD_PLAN.md.

Public API:
    save_project(name, project, dir="projects") -> str
    list_projects(dir="projects") -> list[dict]
    load_project(path) -> tuple[MappingProject, dict | None]
    schema_fingerprint(layer) -> str

On-disk format (current):
    {"_fingerprints": {"source": <sha1|null>, "target": <sha1|null>}, "project": {...}}

Backward compatibility: a file containing a bare MappingProject (no
"_fingerprints"/"project" wrapper keys) is still loadable; in that case
load_project returns fingerprints=None.

Ambiguity notes (see task instructions):
- schema_fingerprint needs a LayerSchema. project.target.schema_ is only
  populated when target.mode == "new"; when it's None (mode == "existing")
  the "target" fingerprint is stored as null. There is no analogous
  LayerSchema for the source side in MappingProject (source is just a
  SourceRef with gdb_path/layer, no embedded schema) — so the "source"
  fingerprint is also always null for now. Both keys are always present in
  "_fingerprints" (possibly null) so downstream code has a stable shape to
  check against.
- list_projects only reads filename + mtime via pathlib.stat(); it does not
  parse/validate file contents, per the task's own guidance that this avoids
  needing a full load/validate of every file just to list them.
- slugify is a minimal stdlib-only implementation: lowercase, non-alnum runs
  collapse to a single "-", strip leading/trailing "-".
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

from backend.models import LayerSchema, MappingProject


def slugify(name: str) -> str:
    """Lowercase, replace runs of non-alnum characters with '-', strip edges."""
    lowered = name.strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", lowered)
    slug = slug.strip("-")
    return slug or "project"


def schema_fingerprint(layer: LayerSchema) -> str:
    """SHA1 hex digest of the sorted (name, type, length) tuples of a layer's fields.

    Used to detect whether a target/source schema has drifted since a
    project was last saved (e.g. fields added/removed/retyped upstream).
    """
    tuples = sorted((f.name, f.type.value, f.length) for f in layer.fields)
    payload = json.dumps(tuples, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha1(payload).hexdigest()


def _fingerprints_for(project: MappingProject) -> dict:
    """Build the {"source": ..., "target": ...} fingerprint dict for a project.

    Both values are null when there is no embedded LayerSchema to fingerprint
    (see module docstring "Ambiguity notes").
    """
    target_fp = None
    if project.target.schema_ is not None:
        target_fp = schema_fingerprint(project.target.schema_)
    return {"source": None, "target": target_fp}


def save_project(name: str, project: MappingProject, dir: str = "projects") -> str:
    """Save `project` under `dir`/slugify(name).json. Overwrites silently.

    Returns the absolute path of the written file.
    """
    out_dir = Path(dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{slugify(name)}.json"

    wrapper = {
        "_fingerprints": _fingerprints_for(project),
        "project": project.model_dump(mode="json", by_alias=True),
    }
    path.write_text(json.dumps(wrapper, indent=2), encoding="utf-8")
    return str(path.resolve())


def list_projects(dir: str = "projects") -> list[dict]:
    """List saved project files under `dir` without parsing their content.

    Returns a list of {"name", "path", "modified"} dicts, "modified" being an
    ISO-8601 UTC timestamp derived from the file's mtime. "name" is the
    filename stem (the slug), not the original human-readable name (which is
    not preserved outside the saved project content).
    """
    in_dir = Path(dir)
    if not in_dir.exists():
        return []
    results: list[dict] = []
    for path in sorted(in_dir.glob("*.json")):
        stat = path.stat()
        modified = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()
        results.append({
            "name": path.stem,
            "path": str(path.resolve()),
            "modified": modified,
        })
    return results


def load_project(path: str) -> tuple[MappingProject, dict | None]:
    """Load a MappingProject from `path`.

    Handles both the current wrapper format ({"_fingerprints": ..., "project":
    ...}) and a bare MappingProject JSON document for backward compatibility.
    Raises ValueError("unsupported project version") if version != 1.
    """
    raw = Path(path).read_text(encoding="utf-8")
    data = json.loads(raw)

    if isinstance(data, dict) and "project" in data and "_fingerprints" in data:
        fingerprints = data["_fingerprints"]
        project = MappingProject.model_validate(data["project"])
    else:
        fingerprints = None
        project = MappingProject.model_validate(data)

    if project.version != 1:
        raise ValueError("unsupported project version")

    return project, fingerprints


if __name__ == "__main__":
    import shutil
    import tempfile

    from backend.models import Edge, SourceRef, TargetRef, TransformNode

    tmp_dir = tempfile.mkdtemp(prefix="gdbmapper_project_test_")
    try:
        minimal = MappingProject(
            version=1,
            source=SourceRef(gdb_path="C:/data/old.gdb", layer="Roads_Old"),
            target=TargetRef(
                mode="existing",
                gdb_path="C:/data/new.gdb",
                layer="Roads_New",
            ),
            nodes=[TransformNode(id="n1", kind="transform", op="upper", params={})],
            edges=[
                Edge(id="e1", **{"from": "src:OLD_NAME"}, to="node:n1:in"),
                Edge(id="e2", **{"from": "node:n1:out"}, to="tgt:NEW_NAME"),
            ],
        )

        saved_path = save_project("My Test Project!", minimal, dir=tmp_dir)
        assert Path(saved_path).is_file(), "save_project did not write a file"
        assert Path(saved_path).name == "my-test-project.json", saved_path

        listing = list_projects(dir=tmp_dir)
        assert len(listing) == 1, listing
        assert listing[0]["name"] == "my-test-project"
        assert listing[0]["path"] == saved_path
        assert "modified" in listing[0]

        loaded, fingerprints = load_project(saved_path)
        assert loaded.model_dump(by_alias=True) == minimal.model_dump(by_alias=True), (
            "round-tripped project does not match original"
        )
        assert fingerprints == {"source": None, "target": None}, fingerprints

        # Backward-compat check: bare MappingProject JSON (no wrapper).
        bare_path = Path(tmp_dir) / "bare.json"
        bare_path.write_text(minimal.model_dump_json(by_alias=True, indent=2), encoding="utf-8")
        loaded_bare, fingerprints_bare = load_project(str(bare_path))
        assert loaded_bare.model_dump(by_alias=True) == minimal.model_dump(by_alias=True)
        assert fingerprints_bare is None

        # Version check.
        bad_path = Path(tmp_dir) / "badversion.json"
        bad_data = minimal.model_dump(mode="json", by_alias=True)
        bad_data["version"] = 2
        bad_path.write_text(json.dumps(bad_data), encoding="utf-8")
        try:
            load_project(str(bad_path))
            raise AssertionError("expected ValueError for unsupported version")
        except ValueError as ex:
            assert str(ex) == "unsupported project version", ex

        print("OK")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
