"""Schema reader for GDB Schema Mapper. See CLAUDE.md contract B1 and
BUILD_PLAN.md Chunk 2.

Reads an Esri File Geodatabase (.gdb) and produces a normalized SchemaModel
(backend/models.py) describing its layers, fields, and domains.

Primary read path uses pyogrio (list_layers / read_info) per CLAUDE.md's I/O
constraint (all bulk geodata I/O goes through pyogrio, never fiona/geopandas).

Aliases, nullability, defaults, per-field domain names, and the gdb-level
DomainSchema list additionally require osgeo.ogr (gdal), which may not be
installed in this environment. That import is wrapped in try/except
ImportError; every feature depending on it degrades gracefully (aliases stay
None, nullable stays True, domains list stays empty, and a warning is
appended to SchemaModel.warnings) instead of crashing. See KNOWN_ISSUES.md.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pyogrio

from backend.models import DomainSchema, FieldSchema, FieldType, LayerSchema, SchemaModel

try:
    from osgeo import ogr  # type: ignore

    _HAS_OGR = True
except ImportError:
    ogr = None  # type: ignore
    _HAS_OGR = False


_NUMPY_DTYPE_MAP: dict[str, FieldType] = {
    "int16": FieldType.INT16,
    "int32": FieldType.INT32,
    "int64": FieldType.INT64,
    "float32": FieldType.FLOAT32,
    "float64": FieldType.FLOAT64,
}


def _map_field_type(dtype: str, ogr_type: str | None, ogr_subtype: str | None) -> FieldType:
    """Map a pyogrio/numpy dtype (+ OGR type hints) to our FieldType enum.

    Primary signal is the numpy dtype string reported by pyogrio.read_info;
    OGR type/subtype strings are used to disambiguate cases numpy dtypes
    can't express on their own (date vs datetime vs plain text, guid, blob).
    """
    dtype = dtype or ""
    dtype_lower = dtype.lower()

    if dtype_lower in _NUMPY_DTYPE_MAP:
        return _NUMPY_DTYPE_MAP[dtype_lower]

    if "datetime64" in dtype_lower or ogr_type == "OFTDateTime":
        return FieldType.DATETIME

    if ogr_type == "OFTDate" or "date32" in dtype_lower or "date64" in dtype_lower:
        return FieldType.DATE

    if ogr_type == "OFTString" and ogr_subtype == "OFSTUUID":
        return FieldType.GUID

    if ogr_type == "OFTBinary":
        return FieldType.BLOB

    # numpy fixed-width unicode dtypes look like "<U200" (capital U) -- keep
    # the capital-U check case sensitive so it isn't confused with unsigned
    # int dtypes such as "uint32"/"u4".
    is_numpy_unicode = dtype.startswith("<U") or dtype.startswith("U") or dtype.startswith(">U")
    if dtype_lower in ("object", "str", "string") or is_numpy_unicode or ogr_type == "OFTString":
        return FieldType.TEXT

    return FieldType.UNKNOWN


def _field_length(info: dict[str, Any], index: int, ftype: FieldType) -> int | None:
    """Text field width, from read_info's field width metadata where available.

    As of pyogrio 0.13 (the version exercised in this repo's dev venv),
    read_info does not expose per-field width for OpenFileGDB. We check a
    few plausible key names defensively in case a newer pyogrio version adds
    this, but otherwise fall back to None per the contract ("else null").
    """
    if ftype != FieldType.TEXT:
        return None
    for key in ("field_widths", "widths", "width"):
        widths = info.get(key)
        if widths is None:
            continue
        try:
            w = widths[index]
        except (IndexError, TypeError, KeyError):
            continue
        if w:
            try:
                return int(w)
            except (TypeError, ValueError):
                continue
    return None


def _read_layer(gdb_path: str, layer_name: str) -> LayerSchema:
    info = pyogrio.read_info(gdb_path, layer=layer_name, force_feature_count=True)

    geometry_type = info.get("geometry_type")
    geometry_type = str(geometry_type) if geometry_type else "None"

    crs = info.get("crs")
    crs = str(crs) if crs else ""

    fid_column = (info.get("fid_column") or "").upper()
    geometry_name = (info.get("geometry_name") or "").upper()
    exclude = {"OBJECTID", "OID", fid_column, geometry_name}
    exclude.discard("")

    def _as_list(key: str) -> list[Any]:
        # Values here are numpy arrays (or None); "arr or []" raises
        # "ambiguous truth value" on multi-element arrays, so check
        # explicitly for None instead of relying on truthiness.
        val = info.get(key)
        return list(val) if val is not None else []

    field_names = _as_list("fields")
    dtypes = _as_list("dtypes")
    ogr_types = _as_list("ogr_types")
    ogr_subtypes = _as_list("ogr_subtypes")

    fields: list[FieldSchema] = []
    for i, name in enumerate(field_names):
        if str(name).upper() in exclude:
            continue
        dtype = dtypes[i] if i < len(dtypes) else "object"
        ogr_type = ogr_types[i] if i < len(ogr_types) else None
        ogr_subtype = ogr_subtypes[i] if i < len(ogr_subtypes) else None
        ftype = _map_field_type(dtype, ogr_type, ogr_subtype)
        length = _field_length(info, i, ftype)
        fields.append(
            FieldSchema(
                name=str(name),
                type=ftype,
                length=length,
                alias=None,
                nullable=True,
                default=None,
                domain=None,
            )
        )

    return LayerSchema(
        name=layer_name,
        geometry_type=geometry_type,
        crs=crs,
        feature_count=int(info.get("features") or 0),
        fields=fields,
    )


def _ogr_code_to_fieldtype(type_code: Any, subtype_code: Any = None) -> FieldType:
    """Map an OGR field type/subtype code (ogr.OFTxxx constants) to FieldType.

    Only reachable when osgeo is importable. Not exercised in this dev
    environment (osgeo is unavailable here) -- written to faithfully follow
    the documented GDAL/OGR Python API, reviewed but not execution-tested.
    """
    if ogr is None:
        return FieldType.UNKNOWN
    if type_code == ogr.OFTInteger:
        if subtype_code == getattr(ogr, "OFSTInt16", object()):
            return FieldType.INT16
        return FieldType.INT32
    if type_code == ogr.OFTInteger64:
        return FieldType.INT64
    if type_code == ogr.OFTReal:
        if subtype_code == getattr(ogr, "OFSTFloat32", object()):
            return FieldType.FLOAT32
        return FieldType.FLOAT64
    if type_code == ogr.OFTString:
        if subtype_code == getattr(ogr, "OFSTUUID", object()):
            return FieldType.GUID
        return FieldType.TEXT
    if type_code == ogr.OFTDate:
        return FieldType.DATE
    if type_code == ogr.OFTDateTime:
        return FieldType.DATETIME
    if type_code == ogr.OFTBinary:
        return FieldType.BLOB
    return FieldType.UNKNOWN


def _convert_ogr_domain(fd: Any) -> DomainSchema | None:
    """Convert an OGR field domain object to our DomainSchema.

    Not exercised in this dev environment (osgeo unavailable) -- see
    _ogr_code_to_fieldtype docstring.
    """
    name = fd.GetName()
    field_type = _ogr_code_to_fieldtype(fd.GetFieldType(), fd.GetFieldSubType())
    domain_type = fd.GetDomainType()

    if domain_type == ogr.OFDT_CODED:
        enumeration = fd.GetEnumeration() or {}
        coded_values = {str(k): str(v) for k, v in enumeration.items()}
        return DomainSchema(
            name=name, kind="coded", field_type=field_type, coded_values=coded_values, range=None
        )
    if domain_type == ogr.OFDT_RANGE:
        rmin = fd.GetMinAsDouble()
        rmax = fd.GetMaxAsDouble()
        return DomainSchema(
            name=name, kind="range", field_type=field_type, coded_values=None, range=[rmin, rmax]
        )
    # Glob/other domain kinds have no direct equivalent in our contract
    # (only "coded" | "range"); represent as an empty coded domain rather
    # than dropping it silently.
    return DomainSchema(name=name, kind="coded", field_type=field_type, coded_values={}, range=None)


def _read_via_arcpy(
    gdb_path: Path, layers_by_name: dict[str, LayerSchema]
) -> tuple[list[DomainSchema], list[str]]:
    """Fallback used when osgeo is missing: read domains + field metadata via
    ArcGIS Pro's arcpy (subprocess bridge, see backend/arcpy_bridge.py). When
    ArcGIS Pro isn't installed either, degrade to the original warning.
    """
    from backend import arcpy_bridge

    if not arcpy_bridge.is_available():
        return [], ["gdal not installed: aliases/domains unavailable"]
    try:
        meta = arcpy_bridge.read_gdb_metadata(str(gdb_path))
    except Exception as ex:
        return [], [
            "gdal not installed: aliases/domains unavailable "
            f"(arcpy fallback also failed: {ex})"
        ]

    warnings = ["gdal not installed: using arcpy fallback for aliases/domains"]
    domains: list[DomainSchema] = []
    for d in meta.get("domains", []):
        try:
            domains.append(DomainSchema.model_validate(d))
        except Exception as ex:
            warnings.append(f"arcpy: skipped malformed domain {d.get('name')!r}: {ex}")

    for layer_name, layer_schema in layers_by_name.items():
        fmeta = meta.get("layers", {}).get(layer_name)
        if not fmeta:
            continue
        if "__error__" in fmeta:
            warnings.append(f"arcpy: fields of layer {layer_name!r}: {fmeta['__error__']}")
            continue
        for fs in layer_schema.fields:
            info = fmeta.get(fs.name)
            if not info:
                continue
            fs.alias = info.get("alias")
            fs.nullable = bool(info.get("nullable", True))
            fs.default = info.get("default")
            fs.domain = info.get("domain")

    return domains, warnings


def _read_domains_and_aliases(
    gdb_path: Path, layers_by_name: dict[str, LayerSchema]
) -> tuple[list[DomainSchema], list[str]]:
    """Populate aliases/nullable/default/domain on layers_by_name's fields
    (in place) and return (gdb-level domains, warnings).

    Requires osgeo.ogr; if unavailable, returns ([], [the standard warning])
    and leaves layers_by_name untouched (FieldSchema defaults already match:
    alias=None, nullable=True).
    """
    if not _HAS_OGR:
        return _read_via_arcpy(gdb_path, layers_by_name)

    warnings: list[str] = []
    try:
        ds = ogr.Open(str(gdb_path), 0)
    except Exception as ex:  # pragma: no cover - not exercised without osgeo
        return [], [f"gdal: failed to open {gdb_path} for aliases/domains: {ex}"]

    if ds is None:  # pragma: no cover - not exercised without osgeo
        return [], [f"gdal: failed to open {gdb_path} for aliases/domains"]

    domains: list[DomainSchema] = []
    try:
        domain_names = ds.GetFieldDomainNames() or []
    except Exception:  # pragma: no cover - not exercised without osgeo
        domain_names = []
    for dname in domain_names:
        try:
            fd = ds.GetFieldDomain(dname)
            if fd is None:
                continue
            converted = _convert_ogr_domain(fd)
            if converted is not None:
                domains.append(converted)
        except Exception as ex:  # pragma: no cover - not exercised without osgeo
            warnings.append(f"gdal: failed to read domain {dname!r}: {ex}")

    for layer_name, layer_schema in layers_by_name.items():
        try:
            ogr_layer = ds.GetLayerByName(layer_name)
            if ogr_layer is None:
                continue
            defn = ogr_layer.GetLayerDefn()
            field_lookup = {f.name: f for f in layer_schema.fields}
            for i in range(defn.GetFieldCount()):
                fdefn = defn.GetFieldDefn(i)
                fs = field_lookup.get(fdefn.GetNameRef())
                if fs is None:
                    continue
                alt_name = fdefn.GetAlternativeNameRef()
                fs.alias = alt_name if alt_name else None
                fs.nullable = bool(fdefn.IsNullable())
                default = fdefn.GetDefault()
                fs.default = default if default not in (None, "") else None
                dom_name = fdefn.GetDomainName()
                fs.domain = dom_name if dom_name else None
        except Exception as ex:  # pragma: no cover - not exercised without osgeo
            warnings.append(f"gdal: failed to read aliases/domains for layer {layer_name!r}: {ex}")

    return domains, warnings


def read_schema(gdb_path: str) -> SchemaModel:
    """Read an Esri File Geodatabase and return its normalized SchemaModel.

    Raises ValueError if gdb_path doesn't exist, isn't a directory, or
    doesn't end in ".gdb".
    """
    path = Path(gdb_path)
    if not path.exists() or not path.is_dir() or path.suffix.lower() != ".gdb":
        raise ValueError(
            f"gdb_path must be an existing directory ending in '.gdb', got: {gdb_path!r}"
        )

    warnings: list[str] = []

    try:
        layer_rows = pyogrio.list_layers(str(path))
    except Exception as ex:
        raise ValueError(f"failed to list layers in {gdb_path!r}: {ex}") from ex

    layers: list[LayerSchema] = []
    layers_by_name: dict[str, LayerSchema] = {}
    for row in layer_rows:
        layer_name = str(row[0])
        try:
            layer_schema = _read_layer(str(path), layer_name)
        except Exception as ex:
            warnings.append(f"skipped layer {layer_name!r}: {ex}")
            continue
        layers.append(layer_schema)
        layers_by_name[layer_name] = layer_schema

    try:
        domains, ogr_warnings = _read_domains_and_aliases(path, layers_by_name)
    except Exception as ex:  # pragma: no cover - defensive, not normally reachable
        domains, ogr_warnings = [], [f"gdal: unexpected error reading aliases/domains: {ex}"]
    warnings.extend(ogr_warnings)

    return SchemaModel(gdb_path=str(path), layers=layers, domains=domains, warnings=warnings)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("usage: python -m backend.schema_reader <path.gdb>", file=sys.stderr)
        sys.exit(1)
    schema = read_schema(sys.argv[1])
    print(schema.model_dump_json(indent=2))
