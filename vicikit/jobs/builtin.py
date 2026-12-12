"""Built-in example automations. Each is a starting point meant to be tuned per
client; thresholds are parameters, not hard-coded policy."""
from __future__ import annotations

import glob
import shutil
from pathlib import Path
from typing import List, Optional

from ..backend import _fmt_level
from ..csv_import import normalize_phone, read_leads
from ..errors import NotSupported
from .runner import JobContext, JobResult, job

WAITING = {"READY", "CLOSER"}
TALKING = {"INCALL", "QUEUE", "3-WAY", "PARK"}


@job("hopper_watchdog")
def hopper_watchdog(vici, ctx: JobContext, campaign_id: str, min_leads: int = 50, action: str = "alert") -> JobResult:
    """Alert (and optionally reset the hopper) when it runs low.

    action: "alert" | "reset". A persistently empty hopper usually means the
    lists are exhausted or filtered out; resetting won't fix that, so the job
    escalates after 3 consecutive low readings.
    """
    count = vici.hopper_count(campaign_id)
    low = count < int(min_leads)
    ctx.state["low_streak"] = ctx.state.get("low_streak", 0) + 1 if low else 0
    if not low:
        return JobResult(summary=f"{campaign_id} hopper OK ({count} >= {min_leads})", data={"count": count})
    if action == "reset":
        ctx.act(f"reset hopper for {campaign_id} (count {count})", vici.reset_hopper, campaign_id)
    streak = ctx.state["low_streak"]
    return JobResult(summary=f"{campaign_id} hopper low: {count} < {min_leads} (streak {streak})",
                     data={"count": count, "streak": streak}, alert=streak >= 3 or action == "alert")


@job("dial_level_balancer")
def dial_level_balancer(vici, ctx: JobContext, campaign_id: str, min_level: float = 1.0, max_level: float = 3.0,
                        step: float = 0.25, raise_above: float = 0.4, lower_below: float = 0.1,
                        min_agents: int = 2) -> JobResult:
    """Example rule: nudge auto_dial_level by the share of agents sitting idle.

    waiting_ratio = READY agents / (READY + talking agents). Many idle agents
    -> dial harder; almost none idle -> back off (protects the drop rate).
    This is a teaching example, not a replacement for VICIdial's adaptive
    dial methods or a client's compliance-approved drop-rate policy.
    """
    agents = [a for a in vici.logged_in_agents([campaign_id]) if a.campaign_id in ("", campaign_id)]
    waiting = sum(1 for a in agents if a.status in WAITING)
    talking = sum(1 for a in agents if a.status in TALKING)
    active = waiting + talking
    camp = vici.get_campaign(campaign_id)
    if camp is None:
        return JobResult(ok=False, summary=f"campaign {campaign_id} not found", alert=True)
    current = camp.dial_level or float(min_level)
    if active < int(min_agents):
        return JobResult(summary=f"{campaign_id}: only {active} active agent(s); leaving level {current}",
                         data={"level": current, "active": active})
    ratio = waiting / active
    new = current
    if ratio > raise_above:
        new = min(float(max_level), current + float(step))
    elif ratio < lower_below:
        new = max(float(min_level), current - float(step))
    data = {"waiting": waiting, "talking": talking, "ratio": round(ratio, 2), "old": current, "new": new}
    if new == current:
        return JobResult(summary=f"{campaign_id}: level {current} unchanged (idle ratio {ratio:.2f})", data=data)
    ctx.act(f"set {campaign_id} auto_dial_level {_fmt_level(current)} -> {_fmt_level(new)} (idle ratio {ratio:.2f})",
            vici.set_dial_level, campaign_id, new)
    return JobResult(summary=f"{campaign_id}: level {current} -> {new}", data=data)


@job("list_rotation")
def list_rotation(vici, ctx: JobContext, campaign_id: str, lists: List[str], min_dialable: int = 100,
                  use: str = "auto") -> JobResult:
    """Keep exactly one list in ``lists`` active; when its remaining leads drop
    below ``min_dialable``, deactivate it and activate the next one.

    use: "dialable" (API dialable_count), "new" (NEW-status count) or "auto"
    (dialable if available, else new).
    """
    infos = {str(l): vici.list_info(str(l)) for l in lists}
    active = [l for l, i in infos.items() if i and i.is_active]
    if not active:
        first = str(lists[0])
        ctx.act(f"no active list in rotation; activating {first}", vici.set_list_active, first, True)
        return JobResult(summary=f"activated {first}", alert=True)
    cur = active[0]
    info = infos[cur]
    remaining = info.dialable_count if use in ("auto", "dialable") and info.dialable_count is not None else info.new_leads_count
    if remaining is None:
        return JobResult(ok=False, summary=f"list {cur}: no lead counts available from this backend", alert=True)
    if remaining >= int(min_dialable):
        return JobResult(summary=f"list {cur} OK ({remaining} remaining)", data={"active": cur, "remaining": remaining})
    idx = [str(l) for l in lists].index(cur)
    nxt = next((str(l) for l in lists[idx + 1:] + lists[:idx] if infos.get(str(l))), None)
    if not nxt or nxt == cur:
        return JobResult(summary=f"list {cur} low ({remaining}) and no next list", alert=True)
    ctx.act(f"activate list {nxt}", vici.set_list_active, nxt, True)
    ctx.act(f"deactivate list {cur} ({remaining} remaining)", vici.set_list_active, cur, False)
    return JobResult(summary=f"rotated {cur} -> {nxt}", data={"from": cur, "to": nxt, "remaining": remaining})


@job("pause_monitor")
def pause_monitor(vici, ctx: JobContext, campaigns: Optional[List[str]] = None, max_pause_seconds: int = 900,
                  allowed_codes: Optional[List[str]] = None, action: str = "report") -> JobResult:
    """Report agents paused too long (or with no/unknown pause code).

    action: "report" | "resume" (Agent API only) | "logout".
    seconds_in_status comes from the real-time screen (Selenium backend); the
    API's logged_in_agents doesn't expose it, so on the API only code checks run.
    """
    flagged = []
    for a in vici.logged_in_agents(campaigns):
        if a.status != "PAUSED":
            continue
        too_long = a.seconds_in_status is not None and a.seconds_in_status > int(max_pause_seconds)
        bad_code = allowed_codes is not None and a.pause_code not in allowed_codes
        if too_long or bad_code:
            flagged.append({"user": a.user, "pause_code": a.pause_code, "seconds": a.seconds_in_status})
            if action == "resume":
                try:
                    ctx.act(f"resume {a.user}", vici.resume_agent, a.user)
                except NotSupported as e:
                    ctx.actions.append(f"skip resume {a.user}: {e}")
            elif action == "logout":
                ctx.act(f"logout {a.user}", vici.logout_agent, a.user)
    return JobResult(summary=f"{len(flagged)} agent(s) flagged", data={"flagged": flagged}, alert=bool(flagged))


@job("dnc_sync")
def dnc_sync(vici, ctx: JobContext, csv_path: str, campaign_id: str = "SYSTEM_INTERNAL",
             phone_column: str = "phone_number") -> JobResult:
    """Push numbers from a CSV into a DNC list. Remembers what it already sent."""
    import csv
    done = set(ctx.state.get("sent", []))
    added = 0
    with open(csv_path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            raw = row.get(phone_column) or row.get("phone") or next(iter(row.values()), "")
            phone = normalize_phone(raw)
            if len(phone) < 6 or phone in done:
                continue
            ctx.act(f"add DNC {phone} -> {campaign_id}", vici.add_dnc, phone, campaign_id)
            done.add(phone)
            added += 1
    if not ctx.dry_run:
        ctx.state["sent"] = sorted(done)
    return JobResult(summary=f"{added} new DNC number(s) sent to {campaign_id}", data={"added": added})


@job("lead_drop_folder")
def lead_drop_folder(vici, ctx: JobContext, pattern: str, list_id: str, duplicate_check: Optional[str] = "DUPLIST",
                     archive_dir: str = "processed", mapping: Optional[dict] = None) -> JobResult:
    """Import every CSV matching ``pattern`` into ``list_id``, then move it to ``archive_dir``."""
    files = sorted(glob.glob(pattern))
    totals = {"files": 0, "added": 0, "skipped": 0, "failed": 0}
    for fp in files:
        leads = list(read_leads(fp, list_id=list_id, mapping=mapping))
        if ctx.dry_run:
            ctx.actions.append(f"[dry-run] import {len(leads)} lead(s) from {fp} into list {list_id}")
            continue
        res = vici.upload_leads(leads, list_id=list_id, duplicate_check=duplicate_check)
        ctx.actions.append(f"imported {fp}: {res.added} added, {res.skipped} skipped, {res.failed} failed")
        for k in ("added", "skipped", "failed"):
            totals[k] += getattr(res, k)
        totals["files"] += 1
        dest = Path(archive_dir)
        dest.mkdir(parents=True, exist_ok=True)
        shutil.move(fp, dest / Path(fp).name)
    return JobResult(summary=f"{totals['files']} file(s): {totals['added']} added, {totals['skipped']} skipped, "
                             f"{totals['failed']} failed", data=totals, alert=totals["failed"] > 0)


@job("recording_export")
def recording_export(vici, ctx: JobContext, dest_dir: str, agent_users: Optional[List[str]] = None,
                     lead_ids: Optional[List[str]] = None, date: Optional[str] = None,
                     min_duration: int = 0) -> JobResult:
    """QA pipeline starter: pull recordings and write a manifest.

    Looks up recordings for each agent (on ``date``, default yesterday) and/or
    each lead, downloads new ones into ``dest_dir/<date>/``, and appends to
    ``manifest.csv`` (recording_id, lead_id, user, start_time, duration, file).
    Hook transcription / scoring onto the manifest (see README, "custom jobs").
    Agent+date lookup needs the API backend; the Selenium backend supports lead_ids.
    """
    import csv
    import os
    from datetime import date as _date, timedelta
    day = date or (_date.today() - timedelta(days=1)).isoformat()
    seen = set(ctx.state.get("downloaded", []))
    recs = []
    for u in agent_users or []:
        recs += vici.recordings(agent_user=u, date=day)
    for lid in lead_ids or []:
        recs += vici.recordings(lead_id=lid)
    out_dir = os.path.join(dest_dir, day)
    manifest = os.path.join(dest_dir, "manifest.csv")
    new_rows = []
    for r in recs:
        if r.recording_id in seen or (r.duration is not None and r.duration < int(min_duration)):
            continue
        path = ctx.act(f"download recording {r.recording_id} (lead {r.lead_id}, {r.user})",
                       vici.download_recording, r, out_dir)
        seen.add(r.recording_id)
        new_rows.append([r.recording_id, r.lead_id, r.user, r.start_time, r.duration, path or ""])
    if new_rows and not ctx.dry_run:
        exists = os.path.exists(manifest)
        with open(manifest, "a", newline="") as f:
            w = csv.writer(f)
            if not exists:
                w.writerow(["recording_id", "lead_id", "user", "start_time", "duration", "file"])
            w.writerows(new_rows)
        ctx.state["downloaded"] = sorted(seen)
    return JobResult(summary=f"{len(new_rows)} new recording(s) for {day}", data={"new": len(new_rows), "found": len(recs)})
