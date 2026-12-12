"""Bulk DNC / blacklist scrubbing for lead files (millions of rows).

    s = Scrubber()                                   # DuckDB engine (pip install duckdb); pure-Python fallback
    s.add_blacklist("federal", "federal_dnc.txt")    # file: one number per line or a CSV column
    s.add_blacklist("internal", ["3125550101", ...]) # iterable
    s.add_vicidial_dnc(db_source, campaign="SALES")  # read-only DB: vicidial_dnc (+ vicidial_campaign_dnc)
    stats = s.scrub("leads.csv", phone_column="phone_number", out_clean="clean.csv", out_removed="removed.csv")

Every input row ends up in exactly one bucket: ``clean``, ``invalid`` (not a
10-digit NANP number after normalisation), ``duplicate`` (number already seen
earlier in the file) or ``dnc`` (first blacklist that matched is recorded in
the ``reason`` column of the removed file). Normalisation: keep digits, drop a
leading 1 from 11-digit numbers; valid = NXX-NXX-XXXX (N = 2-9).

The DuckDB engine streams CSVs and does the whole thing as one hash
anti-join, so 5M leads against a multi-million-number list run in seconds
on a laptop-class machine (see ``scripts/bench_dnc.py``). Nothing here writes
to the dialer; to *add* numbers to VICIdial's DNC list use the core service
(``dnc_changes``: preview -> confirm -> audit).
"""
from __future__ import annotations

import csv
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

_DIGITS = str.maketrans("", "", "".join(chr(c) for c in range(128) if not chr(c).isdigit()))
VALID_RE = r"^[2-9][0-9]{2}[2-9][0-9]{6}$"
_valid = re.compile(VALID_RE)


def normalize(p: Any) -> str:
    d = str(p or "").translate(_DIGITS)
    if len(d) == 11 and d[0] == "1":
        d = d[1:]
    return d


def is_valid(d: str) -> bool:
    return bool(_valid.match(d))


Source = Union[str, os.PathLike, Iterable[str]]


class Scrubber:
    def __init__(self, engine: str = "auto", workdir: Optional[str] = None, threads: Optional[int] = None):
        if engine == "auto":
            try:
                import duckdb  # noqa: F401
                engine = "duckdb"
            except ImportError:
                engine = "python"
        if engine not in ("duckdb", "python"):
            raise ValueError("engine must be duckdb, python or auto")
        self.engine = engine
        self.workdir = Path(workdir or tempfile.mkdtemp(prefix="vicikit-dnc-"))
        self.workdir.mkdir(parents=True, exist_ok=True)
        self.lists: List[Dict[str, Any]] = []        # {"name", "path"} (one normalised number per line)
        self.threads = threads
        self._py: Dict[str, set] = {}

    # ----------------------------------------------------------- blacklists
    def add_blacklist(self, name: str, source: Source, column: Optional[str] = None) -> int:
        """A file (one number per line, or a CSV with ``column``) or an iterable of numbers."""
        if not re.fullmatch(r"[\w.\-]+", name):
            raise ValueError("blacklist names: letters, digits, _ . -")
        if isinstance(source, (str, os.PathLike)) and Path(source).exists():
            path, n = self._normalise_file(Path(source), column, name)
        else:
            path = self.workdir / f"bl_{name}.txt"
            n = 0
            with open(path, "w") as f:
                for p in source:
                    d = normalize(p)
                    if d:
                        f.write(d + "\n")
                        n += 1
        self.lists.append({"name": name, "path": str(path), "rows": n})
        self._py.pop(name, None)
        return n

    def add_vicidial_dnc(self, db_source, campaign: Optional[str] = None, chunk: int = 200_000) -> Dict[str, int]:
        """Stream VICIdial's own DNC tables through a read-only analytics DB user (``DbSource``)."""
        out = {}
        for name, sql, params in (("vicidial_dnc", "SELECT phone_number FROM vicidial_dnc", ()),
                                  ("campaign_dnc", "SELECT phone_number FROM vicidial_campaign_dnc WHERE campaign_id=%s",
                                   (campaign,))):
            if name == "campaign_dnc" and not campaign:
                continue
            out[name] = self.add_blacklist(name if name == "vicidial_dnc" else f"campaign_dnc_{campaign}",
                                           db_source.stream_column(sql, params, chunk=chunk))
        return out

    def _normalise_file(self, path: Path, column: Optional[str], name: str):
        """Files are used as-is when they already hold one bare number per line; else normalised once."""
        with open(path, newline="", encoding="utf-8-sig", errors="replace") as fh:
            head = fh.readline().strip()
        if column is None and head.isdigit():
            return path, None
        out = self.workdir / f"bl_{name}.txt"
        n = 0
        with open(path, newline="", encoding="utf-8-sig", errors="replace") as fh, open(out, "w") as o:
            if column:
                for row in csv.DictReader(fh):
                    d = normalize(row.get(column))
                    if d:
                        o.write(d + "\n")
                        n += 1
            else:
                for line in fh:
                    d = normalize(line.split(",")[0])
                    if d:
                        o.write(d + "\n")
                        n += 1
        return out, n

    # --------------------------------------------------------------- scrub
    def scrub(self, leads: Union[str, os.PathLike, Sequence[Dict[str, Any]]], phone_column: str = "phone_number",
              out_clean: Optional[str] = None, out_removed: Optional[str] = None) -> Dict[str, Any]:
        t0 = time.time()
        if self.engine == "duckdb":
            stats = self._scrub_duckdb(leads, phone_column, out_clean, out_removed)
        else:
            stats = self._scrub_python(leads, phone_column, out_clean, out_removed)
        sec = time.time() - t0
        stats.update(engine=self.engine, seconds=round(sec, 3),
                     rows_per_sec=int(stats["input"] / sec) if sec > 0 else None,
                     blacklists={l["name"]: l["rows"] for l in self.lists})
        return stats

    def _scrub_duckdb(self, leads, col, out_clean, out_removed) -> Dict[str, Any]:
        import duckdb
        con = duckdb.connect()
        if self.threads:
            con.execute(f"PRAGMA threads={int(self.threads)}")
        qcol = '"' + col.replace('"', '""') + '"'
        if isinstance(leads, (str, os.PathLike)):
            con.execute("CREATE TEMP TABLE src AS SELECT row_number() OVER () AS _row, * FROM "
                        "read_csv(?, header=true, all_varchar=true)", [str(leads)])
        else:
            import pyarrow as pa
            tbl = pa.Table.from_pylist([dict(r) for r in leads])
            con.register("src_arrow", tbl)
            con.execute("CREATE TEMP TABLE src AS SELECT row_number() OVER () AS _row, * FROM src_arrow")
        cols = [r[0] for r in con.execute("DESCRIBE src").fetchall()]
        if col not in cols:
            raise ValueError(f"phone column {col!r} not in the file (columns: {', '.join(c for c in cols if c != '_row')})")
        con.execute(f"""CREATE TEMP TABLE n AS SELECT _row,
            CASE WHEN length(d) = 11 AND d[1] = '1' THEN d[2:] ELSE d END AS phone
            FROM (SELECT _row, regexp_replace(coalesce({qcol}, ''), '[^0-9]', '', 'g') AS d FROM src)""")
        con.execute("CREATE TEMP TABLE bl (phone VARCHAR, src VARCHAR, prio INTEGER)")
        for i, l in enumerate(self.lists):
            con.execute("""INSERT INTO bl SELECT DISTINCT CASE WHEN length(d) = 11 AND d[1] = '1' THEN d[2:] ELSE d END,
                ?, ? FROM (SELECT regexp_replace(column0, '[^0-9]', '', 'g') AS d FROM read_csv(?, header=false,
                columns={'column0': 'VARCHAR'}, delim='\t'))""", [l["name"], i, l["path"]])
            if l["rows"] is None:
                l["rows"] = con.execute("SELECT count(*) FROM bl WHERE src=?", [l["name"]]).fetchone()[0]
        con.execute("""CREATE TEMP TABLE bl1 AS SELECT phone, arg_min(src, prio) AS src FROM bl GROUP BY phone""")
        con.execute(f"""CREATE TEMP TABLE res AS
            SELECT n._row, n.phone,
              CASE WHEN NOT regexp_matches(n.phone, '{VALID_RE}') THEN 'invalid'
                   WHEN row_number() OVER (PARTITION BY n.phone ORDER BY n._row) > 1 THEN 'duplicate'
                   WHEN b.src IS NOT NULL THEN 'dnc' ELSE 'clean' END AS bucket,
              b.src AS reason
            FROM n LEFT JOIN bl1 b ON b.phone = n.phone""")
        counts = dict(con.execute("SELECT bucket, count(*) FROM res GROUP BY 1").fetchall())
        by = dict(con.execute("SELECT reason, count(*) FROM res WHERE bucket='dnc' GROUP BY 1").fetchall())
        keep = ", ".join(f's."{c}"' for c in cols if c != "_row")
        if out_clean:
            con.execute(f"""COPY (SELECT {keep} FROM src s JOIN res r USING (_row) WHERE r.bucket='clean'
                ORDER BY s._row) TO '{_sqlpath(out_clean)}' (HEADER, DELIMITER ',')""")
        if out_removed:
            con.execute(f"""COPY (SELECT {keep}, r.bucket AS removed_as, coalesce(r.reason, '') AS reason
                FROM src s JOIN res r USING (_row) WHERE r.bucket <> 'clean' ORDER BY s._row)
                TO '{_sqlpath(out_removed)}' (HEADER, DELIMITER ',')""")
        total = sum(counts.values())
        con.close()
        return {"input": total, "clean": counts.get("clean", 0), "invalid": counts.get("invalid", 0),
                "duplicate": counts.get("duplicate", 0), "dnc": counts.get("dnc", 0), "removed_by": by}

    def _load_py(self) -> List[tuple]:
        out = []
        for l in self.lists:
            if l["name"] not in self._py:
                with open(l["path"]) as fh:
                    self._py[l["name"]] = {normalize(x) for x in fh if x.strip()}
                if l["rows"] is None:
                    l["rows"] = len(self._py[l["name"]])
            out.append((l["name"], self._py[l["name"]]))
        return out

    def _scrub_python(self, leads, col, out_clean, out_removed) -> Dict[str, Any]:
        sets = self._load_py()
        seen: set = set()
        counts = {"clean": 0, "invalid": 0, "duplicate": 0, "dnc": 0}
        by: Dict[str, int] = {}
        fh = None
        if isinstance(leads, (str, os.PathLike)):
            fh = open(leads, newline="", encoding="utf-8-sig", errors="replace")
            reader = csv.DictReader(fh)
            fields = reader.fieldnames or []
            rows: Iterable[Dict] = reader
        else:
            rows = leads
            fields = list(leads[0].keys()) if leads else [col]
        if col not in fields:
            raise ValueError(f"phone column {col!r} not in the file (columns: {', '.join(fields)})")
        wc = wr = None
        files = []
        if out_clean:
            f = open(out_clean, "w", newline="")
            files.append(f)
            wc = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
            wc.writeheader()
        if out_removed:
            f = open(out_removed, "w", newline="")
            files.append(f)
            wr = csv.DictWriter(f, fieldnames=list(fields) + ["removed_as", "reason"], extrasaction="ignore")
            wr.writeheader()
        try:
            for r in rows:
                d = normalize(r.get(col))
                reason = ""
                if not _valid.match(d):
                    b = "invalid"
                elif d in seen:
                    b = "duplicate"
                else:
                    seen.add(d)
                    b = "clean"
                    for name, s in sets:
                        if d in s:
                            b, reason = "dnc", name
                            by[name] = by.get(name, 0) + 1
                            break
                counts[b] += 1
                if b == "clean":
                    if wc:
                        wc.writerow(r)
                elif wr:
                    wr.writerow({**r, "removed_as": b, "reason": reason})
        finally:
            for f in files:
                f.close()
            if fh:
                fh.close()
        return {"input": sum(counts.values()), **counts, "removed_by": by}


def _sqlpath(p: str) -> str:
    return str(p).replace("'", "''")
