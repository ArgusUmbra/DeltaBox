"""RX-B audio re-derived from recorded RX-B IQ with the validated demodulator (derived data, never source of record).

RX-B was never demodulated by the app, so there is no RX-B audio index.  Each RX-B slot's valid bytes follow the
recorded attribution rule, [valid_from_accepted, next accepted_at_request) (select.rx_b_valid_bytes), demodulated from
reset as the app does for RX-A.  The live classification of RX-A can differ from this rule by a retune race;
attribution_check measures that difference on RX-A, where both are known, and the result is reported with the data.
Only slots whose valid bytes lie entirely inside the recorded RX-B window are derived."""
import json
import os

import numpy as np

from . import fmref
from .evidence import sha256_file
from .select import rx_b_valid_bytes
from .validate_demod import runs_from_index

VERSION = "rxb_audio/1"


def rx_a_timeline_bytes(tla, slot):
    return rx_b_valid_bytes(tla, slot)          # the same rule, applied to RX-A's timeline


def attribution_check(session):
    """RX-A: recorded (live) valid runs from the audio index vs the timeline rule, per slot"""
    runs, _ = runs_from_index(session.audio_index() or [])
    tla = session.timeline("RX-A")
    diffs = []
    for slot, b0, b1, *_ in runs:
        t = rx_a_timeline_bytes(tla, slot)
        if t is None:
            continue
        diffs.append({"slot": slot, "start_diff_bytes": b0 - t[0], "end_diff_bytes": b1 - t[1]})
    sd = [abs(d["start_diff_bytes"]) for d in diffs]; ed = [abs(d["end_diff_bytes"]) for d in diffs]
    return {"slots": len(diffs), "start_equal": sum(1 for x in sd if x == 0), "end_equal": sum(1 for x in ed if x == 0),
            "start_max_abs_bytes": max(sd, default=None), "end_max_abs_bytes": max(ed, default=None),
            "end_diff_histogram": {str(k): v for k, v in sorted(_hist([d["end_diff_bytes"] for d in diffs]).items())},
            "note": "positive end difference = the live run ended after the timeline rule (bytes after the retune request "
                    "classified valid before the request was registered); the rule is applied unchanged to RX-B"}


def _hist(v):
    h = {}
    for x in v:
        h[x] = h.get(x, 0) + 1
    return h


def derive(session, validation, out_dir):
    """write derived/rx_b_redemod.s16le + rx_b_redemod_index.jsonl + derivation; returns the derivation record"""
    if validation.get("verdict") != "VALIDATED":
        raise RuntimeError("demodulator not validated on this session: RX-B audio is not derived")
    p = fmref.FmParams.from_manifest(session.manifest)
    tlb = session.timeline("RX-B")
    win = session.iq_window("RX-B")
    os.makedirs(os.path.join(out_dir, "derived"), exist_ok=True)
    pcm_path = os.path.join(out_dir, "derived", "rx_b_redemod.s16le")
    idx_path = os.path.join(out_dir, "derived", "rx_b_redemod_index.jsonl")
    n_out, slots = 0, []
    with open(pcm_path, "xb") as fp, open(idx_path, "x", encoding="utf-8") as fi:
        for slot in sorted(tlb or {}):
            vb = rx_b_valid_bytes(tlb, slot)
            if vb is None or win is None or vb[0] < win[0] or vb[1] > win[1]:
                continue
            hi = vb[0] + ((vb[1] - vb[0]) & ~1)
            y = fmref.to_int16(fmref.demod_run(session.iq_bytes("RX-B", vb[0], hi), p))
            fp.write(y.astype("<i2").tobytes())
            fi.write(json.dumps({"slot": slot, "hz": tlb[slot]["planned_hz"], "bytes": [vb[0], hi],
                                 "sample_from": n_out, "sample_to": n_out + len(y), "warmup_zeros": p.warmup}) + "\n")
            slots.append(slot); n_out += len(y)
    rec = {"schema": "derivation/1", "kind": "REDEMODULATED",
           "sources": [session.ref("rx_B.iq.u8", bytes=list(win) if win else None), session.ref("timeline_B.jsonl", slots=[min(slots), max(slots)] if slots else [])],
           "operations": [{"op": "attribution", "rule": "[valid_from_accepted, next accepted_at_request) of timeline_B, status OK, inside the IQ window"},
                          {"op": "fm_demodulate_from_reset", "parameters": p.to_map()},
                          {"op": "quantise_int16", "rule": "floor(float32(v) * 32767f + 0.5) (as M4AudioRecorder)"}],
           "tool": {"module": "vpr_response.rxb_audio", "version": VERSION, "port": fmref.VERSION},
           "validation": {"validate_demod": validation.get("version"), "verdict": validation.get("verdict"),
                          "runs_compared": validation.get("runs_compared"), "max_abs_lsb": validation.get("max_abs_lsb_overall")},
           "attribution_check_rx_a": attribution_check(session),
           "output": [{"file": "derived/rx_b_redemod.s16le", "sha256": sha256_file(pcm_path), "bytes": os.path.getsize(pcm_path), "samples": n_out},
                      {"file": "derived/rx_b_redemod_index.jsonl", "sha256": sha256_file(idx_path), "bytes": os.path.getsize(idx_path)}],
           "slots": len(slots), "note": "derived data: REDEMODULATED from sealed RX-B IQ; not a recording of playback"}
    with open(os.path.join(out_dir, "derived", "rx_b_redemod.derivation.json"), "x", encoding="utf-8") as f:
        json.dump(rec, f, indent=1)
    return rec


def load_derived(out_dir):
    idx = [json.loads(l) for l in open(os.path.join(out_dir, "derived", "rx_b_redemod_index.jsonl"), encoding="utf-8")]
    pcm = np.fromfile(os.path.join(out_dir, "derived", "rx_b_redemod.s16le"), dtype="<i2")
    return {r["slot"]: (r, pcm[r["sample_from"]:r["sample_to"]]) for r in idx}
