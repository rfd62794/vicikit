"""Synthetic lead generator, one profile per industry preset.

Everything is fake by construction:
* names come from obviously synthetic word lists (``Testwood``, ``Mockley`` ...);
* e-mail domains are RFC 2606 reserved (``example.com`` / ``example.org`` / ``example.net``);
* phone numbers are 555-01xx fictional (``fictional`` mode) or have an unassignable 0/1 exchange
  (``unassignable`` mode, for millions of unique rows); see ``phones.py``;
* consent certificates are ``SYNTH-...`` ids pointing at ``*.example.com`` forms;
* every row carries ``synthetic=1``.

Area code, state, city, ZIP, IANA time zone and VICIdial ``gmt_offset_now`` are mutually consistent so
calling-hour rules and the simulator's local-time behaviour work. Quality tiers (from the preset's
``lists:``) set rank, lead age, consent rate, line type mix and the simulator's answer/conversion rates.

Generation is column-oriented and chunked; ``workers > 1`` fans chunks out over processes. Output is
CSV or Parquet (pyarrow). About 1M rows in tens of seconds on one core, deterministic for a given seed.
"""
from __future__ import annotations

import csv
import hashlib
import math
import os
import random
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterator, List, Optional, Sequence

from . import geo, phones
from .expr import compile_expr, evaluate
from .schema import BASE_FIELDS

FIRST = ("Avery Blake Casey Devon Emery Finley Gray Harper Indigo Jordan Kendall Logan Morgan Noel Oakley Parker "
         "Quinn Riley Sawyer Taylor Rowan Sage Reese Skyler Dakota Ellis Hayden Jamie Kai Lane Marlow Nico Peyton "
         "Remy Shay Tatum Wren Arden Bellamy Corey Drew Eden Frankie Jules Kerry Lennon Milan Robin Sidney").split()
LAST = ("Synthfield Testwood Mockley Sampleton Demoir Fakeworth Placeholder Labson Simmonsim Dryrun Fixturely "
        "Stubbins Dummington Notreal Specimen Proxley Fauxman Pretendo Mockridge Exampleby Testerly Sandboxer "
        "Lorem Ipsumson Templeton-Fake Seedwell Fictio Nulland Voidsby Mocksworth").split()
STREETS = "Sample Placeholder Fixture Testwood Mockingbird Example Synthetic Lorem Demo Fiction Prototype Stub".split()
SUFFIX = "St Ave Rd Ln Ct Way Dr Blvd".split()
EMAIL_DOMAINS = ("example.com", "example.org", "example.net")

BASE_COLUMNS = ["lead_uid", "industry", "tier", "list_type", "list_id", "lead_source", "source_cost_usd",
                "lead_age_days", "created_at", "rank", "first_name", "last_name", "phone_code", "phone_number",
                "line_type", "email", "address1", "city", "state", "postal_code", "timezone", "gmt_offset_now",
                "consent_type", "consent_ts", "consent_source", "consent_cert", "dnc_flag", "synthetic"]


def _seed(*parts) -> int:
    return int.from_bytes(hashlib.sha256("|".join(map(str, parts)).encode()).digest()[:8], "big")


class _Field:
    def __init__(self, name: str, spec: Dict[str, Any], names):
        self.name, self.spec, self.t = name, spec, spec["type"]
        self.code = compile_expr(spec["expr"], names) if self.t == "expr" else None
        if self.t == "choice":
            vals = spec["values"]
            self.vals = vals
            self.cum = self._cum(spec.get("weights") or [1] * len(vals))
            self.by_tier = {t: self._cum(w) for t, w in (spec.get("by_tier") or {}).items()}

    @staticmethod
    def _cum(w):
        tot, out = float(sum(w)), []
        acc = 0.0
        for x in w:
            acc += x / tot
            out.append(acc)
        return out

    def _round(self, v):
        r = self.spec.get("round")
        if r is None:
            return v
        if r >= 1:
            return int(round(v / r) * r)
        return round(v, max(0, int(round(-math.log10(r)))))

    def _clamp(self, v):
        lo, hi = self.spec.get("min"), self.spec.get("max")
        if lo is not None and v < lo:
            v = lo
        if hi is not None and v > hi:
            v = hi
        return v

    def draw(self, rng: random.Random, env: Dict[str, Any]):
        s, t = self.spec, self.t
        if t == "int":
            step = int(s.get("step", 1))
            return rng.randrange(int(s["min"]), int(s["max"]) + 1, step) if step > 1 else rng.randint(s["min"], s["max"])
        if t == "float":
            return self._round(rng.uniform(s["min"], s["max"]))
        if t == "normal":
            return self._round(self._clamp(rng.gauss(s["mean"], s["sd"])))
        if t == "lognormal":
            return self._round(self._clamp(s["median"] * math.exp(rng.gauss(0, s["sigma"]))))
        if t == "choice":
            cum = self.by_tier.get(env.get("tier"), self.cum)
            x = rng.random()
            for v, c in zip(self.vals, cum):
                if x <= c:
                    return v
            return self.vals[-1]
        if t == "bool":
            p = (s.get("p_by_tier") or {}).get(env.get("tier"), s.get("p", 0.5))
            return int(rng.random() < p)
        if t == "const":
            return s["value"]
        if t == "expr":
            return evaluate(self.code, env)
        if t == "date_ago":
            lo, hi = s["days"]
            return (env["_now"] - timedelta(days=rng.randint(lo, hi))).strftime("%Y-%m-%d")
        if t == "pattern":
            return "".join(str(rng.randint(0, 9)) if ch == "#" else chr(65 + rng.randint(0, 25)) if ch == "?"
                           else ch for ch in s["pattern"])
        raise ValueError(t)


class LeadGenerator:
    def __init__(self, preset: Dict[str, Any], *, seed: int = 20261129, phone_mode: str = "fictional",
                 now: Optional[datetime] = None, list_ids: Optional[Dict[str, str]] = None):
        if phone_mode not in phones.MODES:
            raise ValueError(f"phone_mode must be one of {phones.MODES}")
        self.p, self.seed, self.phone_mode = preset, int(seed), phone_mode
        self.now = (now or datetime.now(timezone.utc)).replace(microsecond=0)
        self.name = preset["name"]
        self.slot = int(preset["lab"]["slot"])
        self.tiers = preset["lists"]
        self.tier_cum = _Field._cum([float(t["share"]) for t in self.tiers])
        from .registry import list_ids as _lids
        self.list_ids = list_ids or _lids(preset)
        names = set(BASE_FIELDS)
        self.fields: List[_Field] = []
        for fname, spec in (preset.get("generator", {}).get("fields") or {}).items():
            self.fields.append(_Field(fname, spec, set(names)))
            names.add(fname)
        self.extra_columns = [f.name for f in self.fields]
        self._npa = geo.npa_index()
        self._offsets = {tz: geo.tz_offset_hours(tz, int(self.now.timestamp()))
                         for _, tz, _ in geo.STATES.values()}
        states = preset.get("generator", {}).get("states")          # optional footprint restriction
        self._build_cycle(states)

    # ---------------------------------------------------------------- phones
    def _build_cycle(self, states: Optional[Sequence[str]]):
        """Weighted NPA cycle (population-proportional) so state mix looks real and numbers stay unique."""
        sts = [s for s in geo.STATES if not states or s in states]
        cyc: List[str] = []
        for st in sts:
            w, _, areas = geo.STATES[st]
            per = max(1, int(round(w * 10 / len(areas))))
            for npa, _, _ in areas:
                cyc += [npa] * per
        random.Random(_seed("cycle", self.seed)).shuffle(cyc)
        self.cycle = cyc
        self.occ: List[int] = []
        seen: Dict[str, int] = {}
        for npa in cyc:
            self.occ.append(seen.get(npa, 0))
            seen[npa] = seen.get(npa, 0) + 1
        self.mult = seen
        pool = phones.fictional_pool(sorted({n for n in cyc}))
        random.Random(_seed("pool", self.seed)).shuffle(pool)
        per_slot = max(1, len(pool) // 20)
        # this industry's private slice of the fictional pool first, then the rest (only if a list outgrows it)
        self.pool = pool[self.slot * per_slot:(self.slot + 1) * per_slot] + \
            pool[:self.slot * per_slot] + pool[(self.slot + 1) * per_slot:]
        self.fictional_capacity = per_slot

    def phone(self, i: int) -> str:
        if self.phone_mode == "fictional":
            return self.pool[i % len(self.pool)]
        L = len(self.cycle)
        pos = i % L
        npa = self.cycle[pos]
        local = (i // L) * self.mult[npa] + self.occ[pos]
        if local >= 2_000_000:
            raise ValueError("unassignable number space exhausted for this NPA; generate fewer rows")
        return f"{npa}{local:07d}"

    # ---------------------------------------------------------------- rows
    def columns(self) -> List[str]:
        return BASE_COLUMNS + self.extra_columns

    def _tier(self, rng: random.Random, only: Optional[str]):
        if only:
            return next(t for t in self.tiers if t["tier"] == only)
        x = rng.random()
        for t, c in zip(self.tiers, self.tier_cum):
            if x <= c:
                return t
        return self.tiers[-1]

    def row(self, i: int, only_tier: Optional[str] = None) -> Dict[str, Any]:
        rng = random.Random(_seed(self.seed, self.name, i))
        t = self._tier(rng, only_tier)
        num = self.phone(i)
        st, city, zp, tz = self._npa[num[:3]]
        age = rng.randint(*t["age_days"])
        hours = rng.randint(0, 23) if age else rng.randint(0, 3)
        created = self.now - timedelta(days=age, hours=hours, minutes=rng.randint(0, 59))
        rank = rng.randint(*t["rank"])
        fn, ln = rng.choice(FIRST), rng.choice(LAST)
        consent = rng.random() < float(t.get("consent_rate", 1.0))
        ctype = t.get("consent_type", "pewc") if consent else "none"
        cl, ch = t.get("cost_usd", [0, 0])
        r = {
            "lead_uid": f"SYN-{self.p['lab']['campaign_id']}-{i:09d}",
            "industry": self.name, "tier": t["tier"], "list_type": t["list_type"],
            "list_id": self.list_ids[t["tier"]], "lead_source": t["source"],
            "source_cost_usd": round(rng.uniform(cl, ch), 2), "lead_age_days": age,
            "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"), "rank": rank,
            "first_name": fn, "last_name": ln, "phone_code": "1", "phone_number": num,
            "line_type": "mobile" if rng.random() < float(t.get("mobile_rate", 0.72)) else rng.choice(("landline", "voip")),
            "email": f"{fn.lower()}.{ln.lower()}{i % 10000}@{EMAIL_DOMAINS[i % 3]}",
            "address1": f"{rng.randint(10, 9899)} {rng.choice(STREETS)} {rng.choice(SUFFIX)}",
            "city": city, "state": st, "postal_code": zp, "timezone": tz, "gmt_offset_now": self._offsets[tz],
            "consent_type": ctype,
            "consent_ts": (created - timedelta(seconds=rng.randint(5, 600))).strftime("%Y-%m-%dT%H:%M:%SZ") if consent else "",
            "consent_source": f"https://{t.get('consent_host', 'quotes')}.example.com/{self.name}" if consent else "",
            "consent_cert": f"SYNTH-{rng.getrandbits(48):012x}" if consent and ctype == "pewc" else "",
            "dnc_flag": int(rng.random() < float(t.get("dnc_rate", t["sim"].get("dnc", 0.02)))),
            "synthetic": 1,
        }
        env = {"rank": rank, "lead_age_days": age, "state": st, "tier": t["tier"], "age_hint": 0, "_now": self.now}
        for f in self.fields:
            v = f.draw(rng, env)
            env[f.name] = v
            r[f.name] = v
        return r

    def rows(self, n: int, start: int = 0, only_tier: Optional[str] = None) -> Iterator[Dict[str, Any]]:
        for i in range(start, start + n):
            yield self.row(i, only_tier)

    def chunk(self, start: int, n: int, only_tier: Optional[str] = None) -> Dict[str, List[Any]]:
        cols = self.columns()
        out: Dict[str, List[Any]] = {c: [] for c in cols}
        apps = [out[c].append for c in cols]
        for r in self.rows(n, start, only_tier):
            for a, c in zip(apps, cols):
                a(r[c])
        return out


# ------------------------------------------------------------------ bulk output
def _work(args):
    preset, seed, mode, now, start, n, only = args
    g = LeadGenerator(preset, seed=seed, phone_mode=mode, now=now)
    return start, g.chunk(start, n, only)


def generate(preset: Dict[str, Any], n: int, out_path: str, *, fmt: Optional[str] = None, seed: int = 20261129,
             phone_mode: Optional[str] = None, workers: int = 1, chunk_rows: int = 100_000,
             only_tier: Optional[str] = None, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Write ``n`` leads to ``out_path`` (.csv or .parquet). Returns stats."""
    fmt = fmt or ("parquet" if str(out_path).endswith(".parquet") else "csv")
    if phone_mode is None:
        phone_mode = "fictional" if n <= 500 else "unassignable"
    now = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    g = LeadGenerator(preset, seed=seed, phone_mode=phone_mode, now=now)
    cols = g.columns()
    t0 = time.time()
    jobs = [(preset, seed, phone_mode, now, s, min(chunk_rows, n - s), only_tier) for s in range(0, n, chunk_rows)]
    os.makedirs(os.path.dirname(os.path.abspath(out_path)) or ".", exist_ok=True)
    tiers: Dict[str, int] = {}
    unsafe = 0

    def results():
        if workers > 1 and len(jobs) > 1:
            import multiprocessing as mp
            with mp.get_context("fork").Pool(workers) as pool:
                yield from pool.imap(_work, jobs)
        else:
            for j in jobs:
                yield _work(j)

    if fmt == "parquet":
        import pyarrow as pa
        import pyarrow.parquet as pq
        writer = None
        for _, ch in results():
            unsafe += sum(1 for x in ch["phone_number"] if not phones.is_safe_synthetic(x))
            for x in ch["tier"]:
                tiers[x] = tiers.get(x, 0) + 1
            tbl = pa.table({c: ch[c] for c in cols})
            if writer is None:
                writer = pq.ParquetWriter(out_path, tbl.schema, compression="zstd")
            writer.write_table(tbl.cast(writer.schema) if tbl.schema != writer.schema else tbl)
        if writer:
            writer.close()
    elif fmt == "csv":
        with open(out_path, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(cols)
            for _, ch in results():
                unsafe += sum(1 for x in ch["phone_number"] if not phones.is_safe_synthetic(x))
                for x in ch["tier"]:
                    tiers[x] = tiers.get(x, 0) + 1
                w.writerows(zip(*(ch[c] for c in cols)))
    else:
        raise ValueError("fmt must be csv or parquet")
    if unsafe:                          # cannot happen by construction; belt and braces
        os.remove(out_path)
        raise ValueError(f"{unsafe} non-synthetic phone numbers generated; output removed")
    dt = time.time() - t0
    return {"industry": preset["name"], "rows": n, "path": str(out_path), "format": fmt, "phone_mode": phone_mode,
            "seed": seed, "seconds": round(dt, 2), "rows_per_sec": int(n / dt) if dt else n, "tiers": tiers,
            "columns": cols}
