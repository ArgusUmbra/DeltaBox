"""Selection of an interval of recorded playback audio (L2) -> response_event/1 with every contributing sweep step.

The audio index maps every recorded sample range to its slot, valid/muted state and RX-A accepted-byte range; the
timelines give tuning and telemetry per slot and receiver; dual_slots the RF of both receivers; the VPR rows the
baseline comparison.  Nothing is interpolated: a slot without a record is reported as missing."""
import hashlib

from . import schemas
from .evidence import find_span_index

TUNING_KEYS = ("planned_hz", "requested_hz", "readback_hz", "rc", "status", "t_request_ns", "t_ack_ns",
               "accepted_at_request", "accepted_at_ack", "valid_from_accepted")


def _tuning(row):
    if row is None:
        return None
    pll = row.get("pll") or {}
    ts = row.get("tuner_state") or {}
    doc = (ts.get("decoded") or {}).get("documented") or {}
    raw = ts.get("status_read_raw")
    out = {k: row.get(k) for k in TUNING_KEYS}
    out["pll"] = {"status": pll.get("status"), "retry": pll.get("retry"), "first_check_locked": pll.get("first_check_locked")}
    out["tuner_state"] = {"status_read_r4_raw": raw[4] if raw else None, "vco_fine_tune": doc.get("vco_fine_tune"),
                          "div_num": doc.get("div_num"), "status_read_errors": ts.get("status_read_errors")}
    return out


def rx_b_valid_bytes(timeline_b, slot):
    """RX-B valid bytes of [slot] by the recorded attribution rule: [valid_from_accepted, next accepted_at_request).
    The live classification can differ by a retune race (see rxb_audio.attribution_check)."""
    r = timeline_b.get(slot) if timeline_b else None
    n = timeline_b.get(slot + 1) if timeline_b else None
    if r is None or r.get("status") != "OK" or n is None:
        return None
    lo, hi = r["valid_from_accepted"], n["accepted_at_request"]
    return (lo, hi) if hi > lo else None


def select(session, sample_from, sample_to, created_by="OPERATOR_POSTHOC", operator=None, level="L2"):
    rows = session.audio_index()
    rate = session.audio_rate()
    sel = {"sample_from": int(sample_from), "sample_to": int(sample_to), "audio_rate": rate,
           "t_from_s": sample_from / rate, "t_to_s": sample_to / rate}
    if created_by not in schemas.CREATED_BY:
        raise ValueError(f"created_by {created_by!r} is not a response_event/1.1 value {schemas.CREATED_BY}")
    eid = hashlib.sha256(f"{session.seal_sha256}|{level}|{sample_from}|{sample_to}".encode()).hexdigest()[:16]
    event = {"schema": "response_event/1.1", "event_id": eid, "session": {"run_id": session.run_id, "seal_sha256": session.seal_sha256},
             "created_by": created_by, "audio_level": level, "selection": sel, "operator": operator or {}, "fragments": [],
             "problems": []}
    if rows is None:
        event["problems"].append("session has no audio index: no recorded audio to select from")
        return event
    total = rows[-1]["sample_to"] if rows else 0
    if sample_from < 0 or sample_to > total or sample_to <= sample_from:
        event["problems"].append(f"selection [{sample_from}, {sample_to}) outside the recorded audio [0, {total})")
        sample_from, sample_to = max(0, sample_from), min(total, sample_to)
        sel["clipped_to"] = [sample_from, sample_to]
    tla, tlb = session.timeline("RX-A"), session.timeline("RX-B")
    dual, vpr, cal, vad = (session.by_slot(n) for n in ("dual_slots.jsonl", "vpr_results.jsonl", "vpr_calibrated.jsonl", "vad_slots.jsonl"))
    frags, order = {}, []
    i = find_span_index(rows, sample_from)
    while i < len(rows) and rows[i]["sample_from"] < sample_to:
        r = rows[i]
        lo, hi = max(r["sample_from"], sample_from), min(r["sample_to"], sample_to)
        if hi > lo:
            s = r["slot"]
            if s not in frags:
                frags[s] = {"schema": "fragment/1", "slot": s, "audio": {"valid_sample_ranges": [], "muted_sample_ranges": [],
                                                                          "valid_samples": 0, "muted_samples": 0},
                            "rx_a_bytes": []}
                order.append(s)
            a = frags[s]["audio"]
            key = "valid" if r["valid"] else "muted"
            a[f"{key}_sample_ranges"].append([lo, hi]); a[f"{key}_samples"] += hi - lo
            if r["valid"]:
                frags[s]["rx_a_bytes"].append({"index_row": i, "bytes": [r["from_accepted"], r["to_accepted"]],
                                               "row_samples": [r["sample_from"], r["sample_to"]]})
        i += 1
    win_a, win_b = session.iq_window("RX-A"), session.iq_window("RX-B")
    for s in order:
        f = frags[s]
        ta = tla.get(s) if tla else None
        f["hz"] = (ta or {}).get("planned_hz")
        b_bytes = rx_b_valid_bytes(tlb, s)
        a_bytes = (min(x["bytes"][0] for x in f["rx_a_bytes"]), max(x["bytes"][1] for x in f["rx_a_bytes"])) if f["rx_a_bytes"] else None
        f["receivers"] = {"RX-A": {"identity": session.identity("RX-A"), "tuning": _tuning(ta)},
                          "RX-B": {"identity": session.identity("RX-B"), "tuning": _tuning(tlb.get(s) if tlb else None)}}
        f["rf"] = {"dual_slot": (dual or {}).get(s), "vpr": (vpr or {}).get(s), "vpr_calibrated": (cal or {}).get(s)}
        f["vad_rx_a"] = (vad or {}).get(s, {}).get("class") if vad else None
        f["iq"] = {"RX-A": {"window": win_a, "valid_bytes": a_bytes,
                            "inside": bool(win_a and a_bytes and a_bytes[0] >= win_a[0] and a_bytes[1] <= win_a[1])},
                   "RX-B": {"window": win_b, "valid_bytes": b_bytes, "rule": "timeline attribution",
                            "inside": bool(win_b and b_bytes and b_bytes[0] >= win_b[0] and b_bytes[1] <= win_b[1])}}
        f["evidence"] = [session.ref("audio_index.jsonl", rows=[x["index_row"] for x in f["rx_a_bytes"]]),
                         session.ref("audio_A.s16le", samples=f["audio"]["valid_sample_ranges"]),
                         session.ref("timeline_A.jsonl", slot=s), session.ref("timeline_B.jsonl", slot=s),
                         session.ref("dual_slots.jsonl", slot=s)]
        event["fragments"].append(f)
    event["n_slots"] = len(order)
    event["frequencies_hz"] = [frags[s].get("hz") for s in order]
    return event


def select_time(session, t_from_s, t_to_s, **kw):
    r = session.audio_rate()
    return select(session, int(round(t_from_s * r)), int(round(t_to_s * r)), **kw)
