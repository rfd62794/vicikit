# Inbound lab: Asterisk 22 call center on localhost (synthetic, no real phone network)

Part of the vicikit platform (`vicikit/modules/inbound`, contract in `docs/ARCHITECTURE.md`). Everything here is a lab:
fictional NXX-555-01xx numbers, invented people, a fake carrier (the box dials itself), listeners on loopback only.

```
 fake callers (sim.LiveSim / AMI Originate)                     host (your user)
        │  SIP INVITE 127.0.0.1:5060 (PJSIP endpoint "labpstn")  ┌──────────────────────────────────────┐
        ▼                                                        │ vicikit dashboard :8190  /m/inbound  │
 ┌───────────────  lab pod (own net+pid+mount ns, only `lo`)  ──┐│ MCP · CLI `vici inbound …`           │
 │ Asterisk 22.12  (/opt/ivrlab/asterisk)                       ││   ▲ reads events.sqlite → facts.sqlite│
 │  from-pstn → tenant-<line> → preroute gate ─AGI→┐            │└───┼──────────────────────────────────┘
 │  IVR menus (clinic, utility) · self-service     │ FastAGI    │    │ shared state dir (SQLite WAL)
 │  queue-enter → prerecord gate → MixMonitor → Queue()         │    │
 │  agent-sim: Local/<ext>@agent-sim (Custom:a<ext> devstate)   │    │
 │  AMI 127.0.0.1:5038 ──events──► bridge (python, in the pod) ─┼────┘  publishes vicikit.event/1
 └──────────────────────────────────────────────────────────────┘
```

## Run it
```bash
bash lab/inbound/up.sh            # pod + Asterisk + rendered config + bridge + dashboard (http://127.0.0.1:8190)
# traffic against the REAL lab (run inside the pod so it shares Asterisk's loopback):
bash lab/inbound/ns.sh runbox env PYTHONPATH=$PWD python -m vicikit -c config/inbound-lab.yaml inbound lab-sim --seconds 150 --rate 0.6 --storm-at 40
# or synthetic history with no telephony at all (system=sim):
python -m vicikit -c config/inbound-lab.yaml inbound simulate-history --days 3
python lab/inbound/shots.py       # screenshots → docs/screenshots/inbound/
```
Credentials live only in `/workspace/inbound-ivr-lab/credentials.env` (mode 600, git-ignored): AMI user/secret, agent SIP
password, dashboard admin/viewer passwords. Nothing secret is in YAML, the repo, the dialplan or the screenshots.

## Pieces
| file | job |
|---|---|
| `lab/inbound/ns.sh` | the pod: private loopback (so default ports 5060/5038 never clash with the VICIdial lab), `runbox` runs as you |
| `lab/inbound/build-asterisk.sh` | builds Asterisk 22 into its own prefix `/opt/ivrlab/asterisk` |
| `lab/inbound/install-config.sh` | renders `labgen` output into the pod's `/etc/asterisk` and reloads |
| `tenants.py` | topology: business lines, DIDs, IVR menus, queues, agent roster (single source of truth) |
| `labgen.py` | renders pjsip.conf / queues.conf / extensions.conf / manager.conf from the topology |
| `ami.py`, `agi.py` | dependency-free asyncio AMI client + FastAGI server |
| `mapper.py` | AMI/UserEvent → `vicikit.event/1` (pure, stateful, unit-tested) |
| `runtime.py` | the bridge: AMI → bus, FastAGI hooks (gates, CRM lookup, self-service data), callbacks, recordings |
| `store.py`, `stats.py` | per-call facts rebuilt from the event log; SLA, ASA/AHT, abandon %, IVR funnel, agents |
| `web.py`, `tools.py` | dashboard blueprint, MCP tools (`inbound_*`), CLI group (`vici inbound …`) |
| `sim.py` | `LiveSim` (drives Asterisk) and `OfflineSim` (history straight onto the bus) |

## What the dialplan does
* **Business lines** `clinic` (healthcare: appointments / billing / pharmacy refill self-service / Español / after-hours with urgent
  on-call) and `utility` (outage report with zip lookup → known-outage self-service, balance + pay-by-phone self-service, start/stop).
* **preroute gate** (FastAGI → `bus.gate("preroute")`): blocklisted ANI is rejected before routing; the compliance module registers its
  own handler on the same gate. **prerecord gate** decides whether MixMonitor starts (consent states).
* **Callback (virtual hold)**: if ≥ N callers are waiting the caller is offered a callback; accepting it hangs up, keeps their place
  as a `call.callback.requested` event, and the bridge dials them back (a new call, `callback_of` set, queue priority 5).
* **ACD**: `app_queue` strategies per queue, simulated agents with penalty-ordered skills, ring-no-answer, pause reasons, wrap-up.
* **VIP**: CRM lookup (synthetic contacts) sets `QUEUE_PRIO` so VIPs jump the queue; `contact_id` rides on every event.

## Events (see ARCHITECTURE §4)
`call.offered, call.ivr.enter|step|exit, call.queued, call.callback.offered|requested|placed, call.answered, call.abandoned,
call.dispositioned, call.ended, call.recording.ready, agent.state, compliance.decision (preroute/prerecord)`. `call_id` is
`asterisk:<linkedid>` (`sim:<n>` for simulated history); `system=freepbx` once a FreePBX GUI manages the box.

## Ports (all loopback)
pod: SIP 5060, AMI 5038, FastAGI 4574 · host forwards: 15038→AMI, 8180→pod :80 (FreePBX GUI, if installed), 18188→pod :8088 · dashboard 8190 · mock dialer 8099.

## Honest limits
Audio is stock Asterisk prompts (the "agents" say `hello-world`), recordings are real WAVs with that audio, there is no speech.
The agent side is simulated (Local channels); a softphone may register on 127.0.0.1 with the generated PJSIP credentials but is not wired into the queues.
FreePBX 17's source is downloaded and unpacked (`/workspace/inbound-ivr-lab/src/freepbx`) but its GUI is **not installed**: this lab is plain Asterisk 22 with generated config.
