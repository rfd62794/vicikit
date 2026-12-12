"""Shared analytics warehouse: Parquet files (hive-partitioned) queried with DuckDB.

* ``write(table, rows, partition={"date": "2026-11-29"})`` writes one Parquet file per call under
  ``<root>/<table>/date=2026-11-29/part-<id>.parquet``. ``replace=True`` rewrites that partition (idempotent
  rebuilds). Table names are namespaced by module: ``inbound_calls``, ``inbound_interval``, ``qa_scores`` ...
* ``query(sql, params)`` opens an in-memory DuckDB with a view per table, so modules can join each other's
  facts (e.g. QA scores x inbound queue intervals) without sharing a writer lock. No long-lived DuckDB file =>
  any number of processes can read while one writes new partitions.
"""
from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence


class Warehouse:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def tables(self) -> List[str]:
        return sorted(p.name for p in self.root.iterdir() if p.is_dir() and any(p.rglob("*.parquet")))

    def _pdir(self, table: str, partition: Optional[Dict[str, Any]]) -> Path:
        d = self.root / table
        for k, v in (partition or {}).items():
            d = d / f"{k}={v}"
        return d

    def write(self, table: str, rows: Sequence[Dict[str, Any]], partition: Optional[Dict[str, Any]] = None,
              *, replace: bool = False) -> Optional[Path]:
        import pyarrow as pa
        import pyarrow.parquet as pq
        if not table.replace("_", "").isalnum():
            raise ValueError("table names are [a-z0-9_]")
        d = self._pdir(table, partition)
        if replace and d.exists():
            shutil.rmtree(d)
        if not rows:
            return None
        d.mkdir(parents=True, exist_ok=True)
        part = {k for k in (partition or {})}
        clean = [{k: v for k, v in r.items() if k not in part} for r in rows]
        path = d / f"part-{uuid.uuid4().hex[:12]}.parquet"
        pq.write_table(pa.Table.from_pylist(clean), path, compression="zstd")
        return path

    def connect(self):
        import duckdb
        con = duckdb.connect(":memory:")
        for t in self.tables():
            glob = str(self.root / t / "**" / "*.parquet")
            con.execute(f"CREATE VIEW {t} AS SELECT * FROM read_parquet('{glob}', hive_partitioning=1, union_by_name=1)")
        return con

    def query(self, sql: str, params: Optional[list] = None) -> List[Dict[str, Any]]:
        con = self.connect()
        try:
            cur = con.execute(sql, params or [])
            cols = [c[0] for c in cur.description]
            return [dict(zip(cols, r)) for r in cur.fetchall()]
        finally:
            con.close()

    def size_bytes(self, table: Optional[str] = None) -> int:
        base = self.root / table if table else self.root
        return sum(p.stat().st_size for p in base.rglob("*.parquet")) if base.exists() else 0
