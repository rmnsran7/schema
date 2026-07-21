"""Optional arcpy fallback, used ONLY when osgeo (gdal) is unavailable.

arcpy cannot be imported into this app's venv — it only exists inside
ArcGIS Pro's bundled conda env (arcgispro-py3). So every call here shells
out to that interpreter with a small worker script, exchanging JSON via
temp files. Slow (arcpy startup is several seconds per call) but correct,
and only exercised when the faster osgeo path is missing.

Availability: is_available() finds the ArcGIS Pro python via the
ARCGIS_PRO_PYTHON env var or the standard install locations. When ArcGIS
Pro is absent (e.g. this dev machine), every public function raises
RuntimeError and callers degrade exactly as they did before this module
existed. The arcpy code paths are therefore untested-by-execution in this
repo's dev environment — see KNOWN_ISSUES.md.

Public API (all raise RuntimeError on any failure):
    is_available() -> bool
    read_gdb_metadata(gdb_path) -> {"domains": [...], "layers": {name: {field: {...}}}}
    create_domains(gdb_path, domains: list[dict]) -> list[str]   # warnings
    assign_domains(gdb_path, layer, field_domains: dict[str, str]) -> list[str]
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

_TIMEOUT_S = 300  # arcpy cold start is slow; be generous

_CANDIDATE_PYTHONS = [
    r"C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe",
    os.path.expandvars(r"%LOCALAPPDATA%\Programs\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe"),
    os.path.expandvars(r"%PROGRAMFILES%\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe"),
]

_cached_python: str | None | bool = False  # False = not probed yet


def find_arcgis_python() -> str | None:
    """Locate ArcGIS Pro's bundled python.exe, or None. Result is cached."""
    global _cached_python
    if _cached_python is not False:
        return _cached_python  # type: ignore[return-value]
    env = os.environ.get("ARCGIS_PRO_PYTHON")
    candidates = ([env] if env else []) + _CANDIDATE_PYTHONS
    for c in candidates:
        if c and Path(c).is_file():
            _cached_python = c
            return c
    _cached_python = None
    return None


def is_available() -> bool:
    return find_arcgis_python() is not None


def _run_worker(worker_source: str, payload: dict) -> dict:
    """Run `worker_source` under ArcGIS Pro's python. The worker receives
    (input_json_path, output_json_path) as argv[1:3] and must write its
    result dict to the output path. Returns that dict."""
    exe = find_arcgis_python()
    if exe is None:
        raise RuntimeError(
            "arcpy fallback unavailable: ArcGIS Pro python not found "
            "(set ARCGIS_PRO_PYTHON to arcgispro-py3\\python.exe to override)"
        )
    with tempfile.TemporaryDirectory(prefix="gdbmapper_arcpy_") as td:
        script = Path(td) / "worker.py"
        in_path = Path(td) / "in.json"
        out_path = Path(td) / "out.json"
        script.write_text(worker_source, encoding="utf-8")
        in_path.write_text(json.dumps(payload), encoding="utf-8")
        try:
            proc = subprocess.run(
                [exe, str(script), str(in_path), str(out_path)],
                capture_output=True, text=True, timeout=_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as ex:
            raise RuntimeError(f"arcpy worker timed out after {_TIMEOUT_S}s") from ex
        if proc.returncode != 0 or not out_path.exists():
            tail = (proc.stderr or proc.stdout or "").strip()[-800:]
            raise RuntimeError(f"arcpy worker failed (exit {proc.returncode}): {tail}")
        return json.loads(out_path.read_text(encoding="utf-8"))


# arcpy field-type strings <-> our FieldType values (models.FieldType).
# Worker scripts embed the forward map; keep both sides in this file so the
# mapping stays reviewable in one place.
_ARCPY_TO_FIELDTYPE = {
    "Text": "text", "String": "text",
    "Short": "int16", "SmallInteger": "int16",
    "Long": "int32", "Integer": "int32",
    "BigInteger": "int64",
    "Float": "float32", "Single": "float32",
    "Double": "float64",
    "Date": "datetime", "DateOnly": "date",
    "GUID": "guid", "GlobalID": "guid",
    "Blob": "blob",
}
_FIELDTYPE_TO_ARCPY_DOMAIN = {
    "int16": "SHORT", "int32": "LONG", "int64": "BIGINTEGER",
    "float32": "FLOAT", "float64": "DOUBLE",
    "text": "TEXT", "date": "DATE", "datetime": "DATE", "guid": "GUID",
}


_READ_WORKER = r'''
import json, sys
import arcpy

with open(sys.argv[1], encoding="utf-8") as f:
    cfg = json.load(f)
gdb = cfg["gdb_path"]

TYPE_MAP = ''' + json.dumps(_ARCPY_TO_FIELDTYPE) + r'''

domains = []
for d in arcpy.da.ListDomains(gdb):
    kind = "coded" if d.domainType == "CodedValue" else "range"
    entry = {
        "name": d.name,
        "kind": kind,
        "field_type": TYPE_MAP.get(str(d.type), "unknown"),
        "coded_values": None,
        "range": None,
    }
    if kind == "coded":
        entry["coded_values"] = {str(k): str(v) for k, v in (d.codedValues or {}).items()}
    else:
        try:
            entry["range"] = [float(d.range[0]), float(d.range[1])]
        except Exception:
            entry["range"] = [0.0, 0.0]
    domains.append(entry)

arcpy.env.workspace = gdb
layer_names = list(arcpy.ListFeatureClasses() or []) + list(arcpy.ListTables() or [])
layers = {}
for name in layer_names:
    fields = {}
    try:
        for fld in arcpy.ListFields(name):
            if fld.type in ("OID", "Geometry"):
                continue
            default = fld.defaultValue
            if default is not None and not isinstance(default, (str, int, float, bool)):
                default = str(default)
            fields[fld.name] = {
                "alias": fld.aliasName if fld.aliasName and fld.aliasName != fld.name else None,
                "nullable": bool(fld.isNullable),
                "domain": fld.domain or None,
                "default": default,
            }
    except Exception as ex:
        fields = {"__error__": str(ex)}
    layers[name] = fields

with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump({"domains": domains, "layers": layers}, f)
'''


def read_gdb_metadata(gdb_path: str) -> dict:
    """Domains + per-layer field metadata (alias/nullable/domain/default)
    for a gdb, via arcpy. Shape:
    {"domains": [DomainSchema-shaped dicts], "layers": {layer: {field: {...}}}}
    """
    return _run_worker(_READ_WORKER, {"gdb_path": str(Path(gdb_path).resolve())})


_CREATE_DOMAINS_WORKER = r'''
import json, os, sys
import arcpy

with open(sys.argv[1], encoding="utf-8") as f:
    cfg = json.load(f)
gdb = cfg["gdb_path"]
warnings = []

if not os.path.exists(gdb):
    folder, name = os.path.split(gdb)
    arcpy.management.CreateFileGDB(folder or ".", name)

existing = {d.name for d in arcpy.da.ListDomains(gdb)}
for d in cfg["domains"]:
    if d["name"] in existing:
        continue
    ftype = d["arcpy_field_type"]
    try:
        dtype = "CODED" if d["kind"] == "coded" else "RANGE"
        arcpy.management.CreateDomain(gdb, d["name"], d.get("description") or "", ftype, dtype)
        if d["kind"] == "coded":
            for code, label in (d.get("coded_values") or {}).items():
                arcpy.management.AddCodedValueToDomain(gdb, d["name"], code, label)
        else:
            rng = d.get("range") or [0, 0]
            arcpy.management.SetValueForRangeDomain(gdb, d["name"], rng[0], rng[1])
    except Exception as ex:
        warnings.append("arcpy: domain %r failed: %s" % (d["name"], ex))

with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump({"warnings": warnings}, f)
'''


def create_domains(gdb_path: str, domains: list[dict]) -> list[str]:
    """Create coded/range domains in gdb_path (creating the gdb if missing).
    `domains` entries are DomainSchema-shaped dicts (model_dump()). Returns
    per-domain warnings; raises RuntimeError only on total failure."""
    payload_domains = []
    for d in domains:
        ftype = _FIELDTYPE_TO_ARCPY_DOMAIN.get(d.get("field_type") or "")
        if ftype is None:
            continue  # caller already warns about unsupported types
        payload_domains.append({**d, "arcpy_field_type": ftype})
    result = _run_worker(
        _CREATE_DOMAINS_WORKER,
        {"gdb_path": str(Path(gdb_path).resolve()), "domains": payload_domains},
    )
    return list(result.get("warnings") or [])


_ASSIGN_DOMAINS_WORKER = r'''
import json, os, sys
import arcpy

with open(sys.argv[1], encoding="utf-8") as f:
    cfg = json.load(f)
warnings = []
fc = os.path.join(cfg["gdb_path"], cfg["layer"])
for field, domain in cfg["field_domains"].items():
    try:
        arcpy.management.AssignDomainToField(fc, field, domain)
    except Exception as ex:
        warnings.append("arcpy: assign domain %r to field %r failed: %s" % (domain, field, ex))

with open(sys.argv[2], "w", encoding="utf-8") as f:
    json.dump({"warnings": warnings}, f)
'''


def assign_domains(gdb_path: str, layer: str, field_domains: dict[str, str]) -> list[str]:
    """AssignDomainToField for each field->domain pair on an existing layer."""
    if not field_domains:
        return []
    result = _run_worker(
        _ASSIGN_DOMAINS_WORKER,
        {"gdb_path": str(Path(gdb_path).resolve()), "layer": layer, "field_domains": field_domains},
    )
    return list(result.get("warnings") or [])


if __name__ == "__main__":
    # Smoke check: report availability; if a gdb path is given and arcpy is
    # available, dump its metadata.
    print(f"ArcGIS Pro python: {find_arcgis_python()!r}")
    if len(sys.argv) > 1 and is_available():
        print(json.dumps(read_gdb_metadata(sys.argv[1]), indent=2))
