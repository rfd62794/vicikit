# Speech analytics & QA coaching (`speechqa` module)

100% of calls transcribed **locally** (faster-whisper), diarized, scored against a configurable QA scorecard, scanned for
compliance phrases, and turned into a per-agent coaching queue. Everything runs on one box with open-source models;
nothing is sent to a cloud speech API. All audio in the lab is **synthetic** (Piper text-to-speech reading scripted calls
for the fictional lab agents), localhost only, no real phone network, no real people or numbers.

Enable it in the client YAML like any platform module:

```yaml
modules:
  speechqa: {engine: auto, model: base.en, threads: 4}   # engine: auto|whisper|script ; form: path/to/form.yaml
```

## Pipeline

```
call.recording.ready (bus)  ->  audio (ffmpeg, 16 kHz)  ->  faster-whisper (word timestamps, vocabulary prompt)
   -> diarization: dual-channel = channel is the speaker (+ per-channel VAD for talk-over / dead air)
                   mono mix     = pause-split utterances -> cepstra+pitch embedding -> 2-means -> name voices by language cues
   -> scorecard (11 criteria) + compliance watchlist
   -> QA store (SQLite, qa_*) + Parquet/DuckDB warehouse (qa_scores, qa_criteria, qa_flags)
   -> events: qa.transcript.ready, qa.scored, qa.flag (critical)   -> coaching queue
   -> dashboard /m/speechqa , CLI `vici speechqa` , MCP tools `speechqa_*`
```

* Consumer cursor `speechqa` on the durable bus: `vici speechqa worker` (or the dashboard's *Score new recordings*) scores
  every new `call.recording.ready`; re-running is idempotent. Missing files are reported, never fatal.
* The dialer/inbound modules only have to publish `call.recording.ready` (`uri: file:///…`). VICIdial's `-all` mono mixes and
  dual-channel recordings both work.

## Scorecard (`forms/default.yaml`, fictional/generic, YAML-editable)

| criterion | kind | notes |
|---|---|---|
| Greeting (name + company) | greeting | opening window, fuzzy company match |
| Recording disclosure | phrase | **critical** |
| Debt-collection disclosure (demo mini-Miranda) | phrase_all | **critical, auto-fail**, collections lists only |
| Objection handling | objections | acknowledge + respond, per customer objection |
| No prohibited / pressure language | prohibited | **critical**; time-stamped phrase hits |
| Do-not-call request honored | dnc | **critical, auto-fail**; customer cue -> agent must confirm |
| Professional close | closing | |
| Customer sentiment / agent tone | sentiment | lexicon polarity with negation, start vs end of call |
| Talk / listen balance | talk_listen | agent talk-time ratio vs ideal band |
| Dead air | dead_air | silences >= 4 s (union of both speakers) |
| Talking over the customer | interruptions | dual-channel only |

Phrase matching is **fuzzy** (windowed character similarity), so small-model slips ("recorded for quality" ->
"recorded for quality and training") still match. Weights are relative; critical failures create `qa.flag` events and
auto-fail criteria zero the call.

Compliance watchlist (customer side: legal threats, recording objections, wrong party, vulnerable-customer cues; agent
side: guarantee/threat language) lives in `engine.WATCHLIST`; hits are `major` flags (threats are `critical`).

## Coaching loop

Failed criteria roll up per agent into `qa_coaching` items (priority = severity x repeat count) with a one-line tip.
Supervisors assign/close items in the dashboard (admin, CSRF, audited), CLI or MCP. After an item closes, the coaching page
shows that criterion's pass rate **before -> after**. The synthetic data generator closes the loop too: agents with
closed items speak like their *coached* persona in later days, so the trend lines show a real, measurable improvement.
Supervisor calibration sessions (two simulated reviewers with opposite biases) report agreement and drift per criterion.

## Accuracy against ground truth

Every synthetic call carries the QA outcome a perfect reviewer would give, plus exact turn timings. `/m/speechqa/quality`
(`vici speechqa accuracy`) reports verdict agreement per criterion, recall on true failures, word error rate and
diarization accuracy (stereo vs mono).

## Interfaces

* **Dashboard** `/m/speechqa/`: Overview · Calls (filters, upload a file to score) · Call detail (audio player, talk timeline
  with dead air / talk-over / flags, scorecard with evidence, transcript with highlighted findings) · Agents · Coaching ·
  Compliance · Model accuracy · Scorecard.
* **CLI** `vici -c CFG speechqa seed-demo | worker | score FILE | report | coaching | accuracy | form`.
* **MCP** `speechqa_overview, _calls, _call, _agents, _agent, _flags, _coaching, _coaching_update*, _accuracy, _score_recording*,
  _process_queue*` (`*` = write; only exposed to admin clients when the server allows writes; campaign scope respected).
* **Warehouse** join example: `SELECT s.agent, avg(s.score) FROM qa_scores s JOIN qa_criteria c USING(call_id)
  WHERE c.criterion='dnc_handling' AND c.passed=0 GROUP BY 1`.

## Local models

* STT: `faster-whisper` `base.en` (int8, CPU) from `VICI_WHISPER_MODELS` (default `/workspace/models-speechqa/whisper`). A
  ~40 s call transcribes in ~1-2 s (both channels) on 8 vCPU. `small.en` is a drop-in upgrade (`model: small.en`).
* TTS (lab only): Piper voices in `VICI_PIPER_VOICES`; falls back to a tone synthesizer so tests run anywhere.
* Install: `pip install faster-whisper piper-tts` (+ `ffmpeg`), download the models once.

## Gotchas learned

* faster-whisper/CTranslate2 must be handed a **C-contiguous** float32 array: passing one channel of a stereo array
  (a strided view) silently produces garbage text. `stt.py` normalizes this.
* The dashboard's global 256 KB request cap stays on for every form; uploads use a raw body with the CSRF token in a header
  (`core.auth.verify_csrf` now reads the header first so the cap is not hit before the route can lift it for that body).
