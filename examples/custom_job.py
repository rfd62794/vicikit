"""Registering your own automation for the job runner.

Import this module before building the JobRunner (or add it to a plugin
module your entry point imports), then reference `type: callback_cleanup`
in the client YAML.
"""
from vicikit.jobs import JobContext, JobResult, job


@job("callback_cleanup")
def callback_cleanup(vici, ctx: JobContext, lead_ids, new_status="NA"):
    """Example: move stale CALLBK leads back into the dialable pool."""
    moved = 0
    for lid in lead_ids:
        lead = vici.get_lead(lid)
        if lead and lead.status in ("CALLBK", "CBHOLD"):
            ctx.act(f"lead {lid}: {lead.status} -> {new_status}", vici.update_lead, lid,
                    {"status": new_status}, reset_lead=True)
            moved += 1
    return JobResult(summary=f"{moved} callback lead(s) recycled")


@job("transcribe_new_recordings")
def transcribe_new_recordings(vici, ctx: JobContext, manifest_csv: str):
    """Hook for a transcription/QA step after `recording_export`.
    Plug in your speech-to-text of choice where marked."""
    import csv
    done = set(ctx.state.get("transcribed", []))
    todo = [r for r in csv.DictReader(open(manifest_csv)) if r["recording_id"] not in done and r["file"]]
    for r in todo:
        ctx.act(f"transcribe {r['file']}", lambda path: None, r["file"])   # <- call your STT here
        done.add(r["recording_id"])
    ctx.state["transcribed"] = sorted(done)
    return JobResult(summary=f"{len(todo)} recording(s) queued for transcription")
