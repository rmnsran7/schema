"""Builds test_data/template.gdb — an 'existing target layer' fixture for
testing the merge-fields workflow. Layer Roads_Template shares two field
names with sample.gdb's Roads_Sample (ROAD_NAME, SPEED_CODE) and adds two
of its own (SURFACE, OWNER_ID). Same technique as make_sample_gdb.py."""
import shutil
import struct
from pathlib import Path

import numpy as np
import pyogrio.raw
from pyogrio import read_info

OUT = Path(__file__).resolve().parent.parent / "test_data" / "template.gdb"

if OUT.exists():
    shutil.rmtree(OUT)


def point_wkb(x: float, y: float) -> bytes:
    return struct.pack("<BIdd", 1, 1, x, y)


n = 10
rng = np.random.default_rng(7)
wkb = np.array(
    [point_wkb(x, y) for x, y in zip(rng.uniform(-120, -119, n), rng.uniform(45, 46, n))],
    dtype=object,
)

road_name = np.array([f"TMPL ROAD {i}" for i in range(n)], dtype=object)
speed_code = rng.integers(1, 4, n).astype("int32")
surface = np.array(["asphalt" if i % 2 else "gravel" for i in range(n)], dtype=object)
owner_id = rng.integers(100, 999, n).astype("int32")

pyogrio.raw.write(
    str(OUT),
    geometry=wkb,
    field_data=[road_name, speed_code, surface, owner_id],
    fields=["ROAD_NAME", "SPEED_CODE", "SURFACE", "OWNER_ID"],
    layer="Roads_Template",
    geometry_type="Point",
    crs="EPSG:26910",
    driver="OpenFileGDB",
)

print("Wrote", OUT)
print(read_info(str(OUT), layer="Roads_Template"))
