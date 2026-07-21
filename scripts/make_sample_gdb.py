"""Builds a small synthetic .gdb fixture for testing chunks 2/3/6/7 without ArcGIS.

Not part of the app; a one-off dev fixture. Uses pyogrio's raw write path only
(no geopandas, no osgeo), consistent with the project's I/O constraints.
"""
import shutil
import struct
from pathlib import Path

import numpy as np
import pyogrio.raw
from pyogrio import read_info

OUT = Path(__file__).resolve().parent.parent / "test_data" / "sample.gdb"

if OUT.exists():
    shutil.rmtree(OUT)
OUT.parent.mkdir(exist_ok=True)

n = 500
rng = np.random.default_rng(42)


def point_wkb(x: float, y: float) -> bytes:
    # little-endian WKB Point: byte order, geom type (1=Point), x, y.
    return struct.pack("<BIdd", 1, 1, x, y)


xs = rng.uniform(-120, -119, n)
ys = rng.uniform(45, 46, n)
wkb = np.array([point_wkb(x, y) for x, y in zip(xs, ys)], dtype=object)

road_name = np.array(
    [f"ROAD {'X' * (i % 60)} {i}" for i in range(n)], dtype=object
)
road_name[::37] = None  # sprinkle some nulls

lane_count = rng.integers(1, 6, n).astype("int32")
lane_count = lane_count.astype(object)
for i in range(0, n, 51):
    lane_count[i] = None

length_m = rng.uniform(10, 5000, n).astype("float64")
speed_limit_code = rng.integers(1, 4, n).astype("int32")  # coded domain-ish values 1..3

fields = ["ROAD_NAME", "LANE_COUNT", "LENGTH_M", "SPEED_CODE"]
field_data = [road_name, lane_count, length_m, speed_limit_code]

meta = {
    "crs": "EPSG:26910",
    "geometry_type": "Point",
    "fields": fields,
    "dtypes": ["str", "int32", "float64", "int32"],
}

pyogrio.raw.write(
    str(OUT),
    geometry=wkb,
    field_data=field_data,
    fields=fields,
    layer="Roads_Sample",
    geometry_type="Point",
    crs="EPSG:26910",
    driver="OpenFileGDB",
)

info = read_info(str(OUT), layer="Roads_Sample")
print("Wrote", OUT)
print(info)
