"""Field profiler for GDB Schema Mapper. See CLAUDE.md contract B6 and
BUILD_PLAN.md Chunk 3.

Reads a source layer (without geometry) into a per-layer DuckDB cache file
via pyogrio's Arrow path, then computes per-field statistics with plain SQL.
Results are stored as JSON blobs in a `profiles` table inside that cache
file, so profiling is a one-time cost per (gdb_path, layer, gdb mtime).

Thread-safety: `profile_layer` is expected to be called from a background
thread by the FastAPI app. DuckDB connections are never shared across
threads -- every method opens its own connection and closes it before
returning. A module-level dict of locks (keyed by cache file path) protects
the "read cache or build it" idempotency check, and a module-level
`_running` set lets `status()` report "running" without touching the
DuckDB file while it is being written.
"""
from __future__ import annotations

import hashlib
import sys
import threading
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyogrio

from backend.models import FieldProfile
from backend.transforms import strip_domain_dictionaries_reader

# --- module-level locking / running-state (shared across Profiler instances) ---

_locks_guard = threading.Lock()
_locks: dict[str, threading.Lock] = {}

_running_guard = threading.Lock()
_running: set[str] = set()


def _get_lock(key: str) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _locks[key] = lock
        return lock


# DuckDB type-name groupings (from `DESCRIBE <table>`), upper-cased.
_INTEGER_TYPES = {
    "TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT",
    "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT",
}
_FLOAT_TYPES = {"FLOAT", "DOUBLE", "REAL"}
_DATETIME_TYPES = {"DATE", "TIME", "TIMESTAMP"}


def _jsonify(value: Any) -> Any:
    """Coerce a DuckDB scalar result into something JSON-encodable."""
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    # Decimal, numpy scalar, etc.
    if not isinstance(value, (str, int, float, bool)):
        try:
            return float(value)
        except (TypeError, ValueError):
            return str(value)
    return value


class Profiler:
    def __init__(self, cache_dir: str = "cache") -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    # --- cache file naming -------------------------------------------------

    def _cache_path(self, gdb_path: str, layer: str) -> Path:
        p = Path(gdb_path).resolve()
        try:
            mtime = p.stat().st_mtime
        except OSError:
            mtime = 0.0
        # "|raw1": cache format marker — bumped when profiles built from
        # dictionary-encoded (domain-description) values became invalid, so
        # stale caches rebuild with raw stored codes.
        key = f"{p}|{layer}|{mtime}|raw1"
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{digest}.duckdb"

    def _is_complete(self, cache_path: Path) -> bool:
        if not cache_path.exists():
            return False
        try:
            con = duckdb.connect(str(cache_path), read_only=True)
        except Exception:
            return False
        try:
            row = con.execute(
                "SELECT value FROM meta WHERE key = 'status'"
            ).fetchone()
            return row is not None and row[0] == "done"
        except Exception:
            return False
        finally:
            con.close()

    # --- public API ----------------------------------------------------

    def status(self, gdb_path: str, layer: str) -> str:
        cache_path = self._cache_path(gdb_path, layer)
        key = str(cache_path)
        with _running_guard:
            if key in _running:
                return "running"
        if self._is_complete(cache_path):
            return "done"
        return "missing"

    def profile_layer(self, gdb_path: str, layer: str) -> None:
        cache_path = self._cache_path(gdb_path, layer)
        key = str(cache_path)
        lock = _get_lock(key)
        with lock:
            if self._is_complete(cache_path):
                return  # idempotent: cache already built
            with _running_guard:
                _running.add(key)
            try:
                if cache_path.exists():
                    # leftover/partial file from a previous crashed run
                    try:
                        cache_path.unlink()
                    except OSError:
                        pass
                self._build(cache_path, gdb_path, layer)
            finally:
                with _running_guard:
                    _running.discard(key)

    def get(self, gdb_path: str, layer: str, field: str) -> FieldProfile | None:
        cache_path = self._cache_path(gdb_path, layer)
        if not cache_path.exists():
            return None
        try:
            con = duckdb.connect(str(cache_path), read_only=True)
        except Exception:
            return None
        try:
            row = con.execute(
                "SELECT json FROM profiles WHERE field = ?", [field]
            ).fetchone()
            if row is None:
                return None
            return FieldProfile.model_validate_json(row[0])
        except Exception:
            return None
        finally:
            con.close()

    # --- internals -------------------------------------------------------

    def _build(self, cache_path: Path, gdb_path: str, layer: str) -> None:
        con = duckdb.connect(str(cache_path))
        try:
            with pyogrio.open_arrow(
                gdb_path,
                layer=layer,
                read_geometry=False,
                batch_size=65536,
            ) as (_meta, reader):
                # Strip GDAL's coded-domain dictionary encoding so stats and
                # top_values reflect the raw stored codes, not descriptions.
                rbr = strip_domain_dictionaries_reader(
                    pa.RecordBatchReader.from_stream(reader)
                )
                # register the reader as a DuckDB relation and stream it into
                # a table -- never materializes the full result in Python.
                con.execute("CREATE TABLE data AS SELECT * FROM rbr")

            con.execute("CREATE TABLE profiles (field VARCHAR PRIMARY KEY, json VARCHAR)")

            describe_rows = con.execute("DESCRIBE data").fetchall()
            for col_name, col_type, *_rest in describe_rows:
                profile = self._profile_field(con, layer, col_name, col_type)
                con.execute(
                    "INSERT INTO profiles VALUES (?, ?)",
                    [col_name, profile.model_dump_json()],
                )

            con.execute("CREATE TABLE meta (key VARCHAR, value VARCHAR)")
            con.execute("INSERT INTO meta VALUES ('status', 'done')")
        except Exception:
            con.close()
            # don't leave a half-written cache file lying around masquerading
            # as a real cache entry
            try:
                cache_path.unlink()
            except OSError:
                pass
            raise
        else:
            con.close()

    def _profile_field(
        self, con: duckdb.DuckDBPyConnection, layer: str, field: str, duck_type: str
    ) -> FieldProfile:
        ident = '"' + field.replace('"', '""') + '"'

        try:
            count = con.execute("SELECT count(*) FROM data").fetchone()[0]
        except Exception as ex:
            print(
                f"[profiler] WARNING: count failed for field {field!r}: {ex}",
                file=sys.stderr,
            )
            return FieldProfile(layer=layer, field=field, count=0, null_count=0)

        try:
            non_null = con.execute(f"SELECT count({ident}) FROM data").fetchone()[0]
            null_count = count - non_null
        except Exception as ex:
            print(
                f"[profiler] WARNING: null_count failed for field {field!r}: {ex}",
                file=sys.stderr,
            )
            return FieldProfile(layer=layer, field=field, count=count, null_count=0)

        min_v: Any = None
        max_v: Any = None
        max_length: int | None = None
        has_decimals: bool | None = None
        distinct_count: int | None = None
        top_values: list[dict[str, Any]] | None = None

        upper_type = duck_type.upper()

        try:
            if upper_type == "VARCHAR":
                row = con.execute(
                    f"SELECT max(length({ident})) FROM data WHERE {ident} IS NOT NULL"
                ).fetchone()
                max_length = row[0]
            elif upper_type in _INTEGER_TYPES:
                row = con.execute(f"SELECT min({ident}), max({ident}) FROM data").fetchone()
                min_v, max_v = _jsonify(row[0]), _jsonify(row[1])
            elif upper_type in _FLOAT_TYPES or upper_type.startswith("DECIMAL"):
                row = con.execute(f"SELECT min({ident}), max({ident}) FROM data").fetchone()
                min_v, max_v = _jsonify(row[0]), _jsonify(row[1])
                row2 = con.execute(
                    f"SELECT bool_or({ident} != floor({ident})) FROM data "
                    f"WHERE {ident} IS NOT NULL"
                ).fetchone()
                has_decimals = row2[0]
            elif any(upper_type.startswith(t) for t in _DATETIME_TYPES):
                row = con.execute(f"SELECT min({ident}), max({ident}) FROM data").fetchone()
                min_v, max_v = _jsonify(row[0]), _jsonify(row[1])
            # else: boolean/blob/other -- leave min/max/max_length/has_decimals as None
        except Exception as ex:
            print(
                f"[profiler] WARNING: min/max/length stats failed for field "
                f"{field!r}: {ex}",
                file=sys.stderr,
            )

        try:
            distinct_count = con.execute(
                f"SELECT count(DISTINCT {ident}) FROM data"
            ).fetchone()[0]
        except Exception as ex:
            print(
                f"[profiler] WARNING: distinct_count failed for field {field!r}: {ex}",
                file=sys.stderr,
            )

        if distinct_count is not None and distinct_count <= 1000:
            try:
                rows = con.execute(
                    f"SELECT {ident} AS v, count(*) AS c FROM data "
                    f"WHERE {ident} IS NOT NULL GROUP BY {ident} "
                    f"ORDER BY c DESC LIMIT 10"
                ).fetchall()
                top_values = [{"value": _jsonify(v), "count": c} for v, c in rows]
            except Exception as ex:
                print(
                    f"[profiler] WARNING: top_values failed for field {field!r}: {ex}",
                    file=sys.stderr,
                )

        return FieldProfile(
            layer=layer,
            field=field,
            count=count,
            null_count=null_count,
            min=min_v,
            max=max_v,
            max_length=max_length,
            has_decimals=has_decimals,
            distinct_count=distinct_count,
            top_values=top_values,
        )


if __name__ == "__main__":
    import json as _json

    if len(sys.argv) != 3:
        print("usage: python -m backend.profiler <gdb_path> <layer>", file=sys.stderr)
        sys.exit(1)

    _gdb_path, _layer = sys.argv[1], sys.argv[2]
    _profiler = Profiler()

    print(f"status before: {_profiler.status(_gdb_path, _layer)}")
    _profiler.profile_layer(_gdb_path, _layer)
    print(f"status after: {_profiler.status(_gdb_path, _layer)}")

    _cache_path = _profiler._cache_path(_gdb_path, _layer)
    _con = duckdb.connect(str(_cache_path), read_only=True)
    _fields = [r[0] for r in _con.execute("SELECT field FROM profiles").fetchall()]
    _con.close()

    for _field in _fields:
        _fp = _profiler.get(_gdb_path, _layer, _field)
        print(_json.dumps(_fp.model_dump(), indent=2, default=str))
