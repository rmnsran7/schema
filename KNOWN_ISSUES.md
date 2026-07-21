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
