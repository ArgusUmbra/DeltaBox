"""RESEARCH ONLY (Phase 5 Task 005B v0.2): Stage 2 confirmatory analysis of validation protocol v0.2.

Implements sections 2.3-5 of reports/phase5_task005b_validation_protocol_v02.md (registered, Stage 1) exactly as
written; the reading of the few points the text leaves open is fixed in xdop_v02_protocol.STAGE2_CHOICES before any
v0.2 data exist.  Detector under test: xdop-research-0.1 (z_x); comparator: frozen discriminate-1.0 (z_f).  Both are
used unchanged through deltabox.research.xdop; nothing is re-tuned.

Stages (python -m deltabox.research.xdop_v02_analysis <stage>), strictly in this order:
  manifest     write the Stage 2 code manifest (sha256 of this implementation and every deltabox module it imports)
  assignment   verify the registered protocol hash and print the section 2.3 roles
  yield        SEALED-SAFE: RAW manifest verification + gate-only yield of every gated session (no delay-Doppler map)
  calibrate    calibration sessions only: C1 transfer, C2 reproduction, C3 manifest, C4 offsets/yield, the section
               3.3 reference rates and the section 3.4 noise baseline -> calibration.json (Stage 2 addendum data)
  validate     --unseal: requires a passing calibration.json; writes the unseal-attempt marker first (refuses if one
               exists); runs section 5 ONCE on the validation sessions -> confirmatory.json with the decision
On real data, calibrate and validate also require (fail closed): no PENDING_DECISIONS; the frozen Phase 4 files equal
their pins; the manifest matches the code; and the manifest and the Stage 2 addendum are committed, tracked and
unmodified, with the addendum citing the manifest hash.
Sessions enter only through the capture ledger (xdop_v02_capture.admissible): historical recordings, and any run
not captured through the gate, are refused.  Outputs: results/processed/phase5_task005b_v02/ (gitignored).  Any
track-like result goes only to the withheld annex (section 0.7); the confirmatory stages produce counts and
statistics, never tracks.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import sys
import time

import numpy as np

from ..analysis import broadcast_003b as B3
from ..dsp import broadcast as BR
from ..dsp import discriminate as D
from ..provenance.runs import PROCESSED, ROOT
from . import xdop as XD
from . import xdop_fa as FA
from . import xdop_v02_capture as CAP
from . import xdop_v02_protocol as P
from . import xdop_v02_stats as S

VERSION = "xdop-v02-stage2-1.1"
OUT = os.path.join(PROCESSED, "phase5_task005b_v02")
MANIFEST_PATH = os.path.join(ROOT, "reports", "phase5_task005b_validation_protocol_v02_stage2_manifest.json")
LABEL = "CONFIRMATORY - protocol v0.2 Stage 2 (" + VERSION + "); the 005B NO-GO is final and unaffected"
DISTINCT = "DISTINCT_COMPONENT_CANDIDATE"
FEATURE_CAP = 200                  # discriminate.classify(max_features=200): a map at the cap has censored counts
UNSEAL_MARKER = "unseal_attempt.json"
CAPTURE_MODULES = ("deltabox.research.xdop_v02_capture", "deltabox.cli_dual", "deltabox.cli_hybrid",
                   "deltabox.devices.rtlsdr", "deltabox.devices.registry", "deltabox.devices.identity",
                   "deltabox.capture.dualfile", "deltabox.streaming.stream", "deltabox.streaming.recorder",
                   "deltabox.analysis.live_monitor", "deltabox.benchmarks.trigger", "deltabox.analysis.deaf")
CAPTURE_DATA = ("configs/devices.json", "configs/control_003c_protocol_v2.json")


# ===================================================================== data sources
class RawSource:
    """Gated v0.2 sessions read through the unchanged 003B CPI pipeline (2 s, smooth sync, guard 20)."""
    kind = "raw"

    def verify(self, rids):
        return B3.verify_all(list(rids))

    def starts(self, rid):
        return [int(k) for k in B3.starts_for(rid, P.T_S)[0]]

    def build(self, rid, k0):
        return B3.build(rid, k0, P.T_S)


class SynthSource:
    """Simulated sessions for tests: deterministic broadcast-like scenes, n_cpis per session."""
    kind = "synthetic"

    def __init__(self, sessions, n=262_144, targets=()):
        self.sessions, self.n, self.targets = dict(sessions), n, tuple(targets)

    def verify(self, rids):
        return {r: {"verified": True, "synthetic": True} for r in rids}

    def starts(self, rid):
        return list(range(self.sessions[rid][1]))

    def build(self, rid, k0):
        from ..dsp import sourcesim as SS
        seed = self.sessions[rid][0] * 1000 + k0
        c, _ = SS.scene(seed=seed, n=self.n, multipath=((1.0, 0.1), (7.0, 0.03)), targets=self.targets,
                        prog_kw=dict(n_tones=24))
        return dict(c, k0=k0)


def _pmap(fn, jobs, workers):
    if workers and workers > 1:
        with B3._pool() as ex:
            return list(ex.map(fn, jobs))
    return [fn(j) for j in jobs]


def _j(o):
    from .xdop_eval import _j as j
    return j(o)


def save(name, obj, out=OUT):
    os.makedirs(out, exist_ok=True)
    obj = dict(obj, label=LABEL, version=VERSION, protocol_id=P.PROTOCOL_ID, protocol_sha256=P.PROTOCOL_SHA256,
               algorithm=XD.config_record(), result_005b=P.RESULT_005B)
    path = os.path.join(out, name)
    with open(path, "w") as f:
        json.dump(_j(obj), f, indent=1)
    return path


def load(name, out=OUT):
    p = os.path.join(out, name)
    if not os.path.exists(p):
        return None
    with open(p) as f:
        return json.load(f)


# ===================================================================== Stage 2 manifest (C3)
def module_files():
    """Every deltabox source file this implementation imports, relative to ROOT.  Determined in a fresh interpreter
    (the result must not depend on what the calling process happens to have imported)."""
    import subprocess
    code = ("import importlib, sys\n"
            "for m in ('deltabox.research.xdop_v02_analysis', 'deltabox.research.xdop_eval', 'deltabox.dsp.sourcesim',"
            " 'deltabox.analysis.radar_input', 'deltabox.analysis.radar_003a', " + ", ".join(repr(m) for m in CAPTURE_MODULES)
            + "):\n"
            "    importlib.import_module(m)\n"
            "print('\\n'.join(sorted(getattr(v, '__file__', '') or '' for k, v in list(sys.modules.items())"
            " if k.startswith('deltabox'))))\n")
    env = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src"))
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, env=env, check=True)
    return sorted({os.path.relpath(f, ROOT).replace("\\", "/") for f in r.stdout.split("\n") if f.endswith(".py")})


def build_manifest():
    import scipy
    files = {p: P.lf_sha256(os.path.join(ROOT, p)) for p in module_files()}
    rec = {"schema": "deltabox.xdop.v02.stage2_manifest/1", "protocol_id": P.PROTOCOL_ID,
           "protocol_sha256": P.PROTOCOL_SHA256, "stage2_version": VERSION, "xdop_config_sha256": XD.config_record()["config_sha256"],
           "z_x": P.Z_X, "z_f": P.Z_F, "stage2_choices": P.STAGE2_CHOICES, "seeds": P.SEEDS,
           "files": files, "environment": {"python": sys.version.split()[0], "numpy": np.__version__,
                                            "scipy": scipy.__version__},
           "capture_data": {p: P.lf_sha256(os.path.join(ROOT, p)) for p in CAPTURE_DATA},
           "driver_binary": {P.DRIVER_PATH: _raw_sha(os.path.join(ROOT, P.DRIVER_PATH))},
           "frozen_pins": dict(P.FROZEN_PINS), "frozen_ref_commit": P.FROZEN_REF_COMMIT,
           "rules": {"A3_RULE": P.A3_RULE, "A8B_RULE": P.A8B_RULE, "A6_LOC_FRACTION": P.A6_LOC_FRACTION,
                     "N_NOISE_MAPS": P.N_NOISE_MAPS, "A3_MAX_EXCESS": P.A3_MAX_EXCESS, "A3_ALPHA": P.A3_ALPHA,
                     "A8B_TAIL": P.A8B_TAIL, "A8B_MIN_F50_TOTAL": P.A8B_MIN_F50_TOTAL,
                     "A8B_MIN_F50_CPIS": P.A8B_MIN_F50_CPIS, "A8B_UPPER": P.A8B_UPPER, "BOOT_B": P.BOOT_B,
                     "N_NOISE_MAPS_REGISTERED": P.N_NOISE_MAPS_REGISTERED},
           "amendment": {"id": P.AMENDMENT_ID, "path": os.path.relpath(P.AMENDMENT_PATH, ROOT).replace("\\", "/"),
                         "sha256": P.AMENDMENT_SHA256},
           "pending_decisions": list(P.PENDING_DECISIONS),
           "hash_rule": "sha256 of the file content with CRLF normalised to LF (= the git blob content)"}
    rec["manifest_sha256"] = CAP.canon_sha({k: v for k, v in rec.items() if k != "manifest_sha256"})
    return rec


def _raw_sha(path):
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def verify_manifest(path=MANIFEST_PATH):
    """C3: (ok, problems).  The recorded manifest must match the code as it is now, file for file."""
    if not os.path.exists(path):
        return False, ["Stage 2 manifest not written"]
    with open(path) as f:
        rec = json.load(f)
    probs = []
    if rec.get("manifest_sha256") != CAP.canon_sha({k: v for k, v in rec.items() if k != "manifest_sha256"}):
        probs.append("manifest record altered")
    if rec.get("protocol_sha256") != P.PROTOCOL_SHA256:
        probs.append("manifest bound to a different protocol")
    now = build_manifest()
    for k in ("stage2_version", "xdop_config_sha256", "z_x", "z_f", "stage2_choices", "seeds", "capture_data",
              "driver_binary", "frozen_pins", "frozen_ref_commit", "rules", "pending_decisions", "amendment"):
        if rec.get(k) != _j(now[k]):
            probs.append(f"{k} differs")
    a, b = rec.get("files", {}), now["files"]
    probs += [f"missing from manifest: {p}" for p in sorted(set(b) - set(a))]
    probs += [f"no longer imported: {p}" for p in sorted(set(a) - set(b))]
    probs += [f"changed: {p}" for p in sorted(set(a) & set(b)) if a[p] != b[p]]
    if rec.get("environment") != now["environment"]:
        probs.append(f"environment differs: {rec.get('environment')} vs {now['environment']}")
    return not probs, probs


def approval_status(manifest_path=MANIFEST_PATH, addendum_path=P.ADDENDUM_PATH, root=ROOT, cite=True):
    """(ok, problems): the manifest and the Stage 2 addendum are committed, tracked and unmodified (no staged or
    unstaged change), and the addendum cites the manifest hash.  Approval = the commit of both files."""
    import subprocess
    probs = []
    for path in (manifest_path, addendum_path):
        rel = os.path.relpath(path, root).replace("\\", "/")
        if not os.path.exists(path):
            probs.append(f"{rel}: missing")
            continue
        r = subprocess.run(["git", "ls-files", "--error-unmatch", rel], cwd=root, capture_output=True, text=True)
        if r.returncode != 0:
            probs.append(f"{rel}: not tracked (not committed)")
            continue
        r = subprocess.run(["git", "status", "--porcelain", "--", rel], cwd=root, capture_output=True, text=True)
        if r.returncode != 0 or r.stdout.strip():
            probs.append(f"{rel}: differs from the committed version")
    if not probs and cite:
        with open(manifest_path) as f:
            msha = json.load(f).get("manifest_sha256", "")
        with open(addendum_path, encoding="utf-8") as f:
            if not msha or msha not in f.read():
                probs.append("addendum does not cite the manifest_sha256")
    return not probs, probs


def lockdown(require_approval=True):
    """Problems that block calibration and validation on real data (empty = may proceed)."""
    probs = [f"pending decision: {d}" for d in P.PENDING_DECISIONS]
    if P.A3_RULE is None:
        probs.append("A3_RULE not set")
    probs += [f"rules: {x}" for x in P.amendment_rule_problems()]
    if P.AMENDMENT_SHA256 is None:
        probs.append("amendment 1 not bound (AMENDMENT_SHA256 unset)")
    elif not os.path.exists(P.AMENDMENT_PATH) or P.lf_sha256(P.AMENDMENT_PATH) != P.AMENDMENT_SHA256:
        probs.append("amendment 1 text differs from the bound version")
    ok_p, _ = P.verify_protocol()
    if not ok_p:
        probs.append("registered protocol text differs on disk")
    probs += [f"frozen: {x}" for x in P.verify_frozen()]
    ok_m, pm = verify_manifest()
    probs += [f"manifest: {x}" for x in pm] if not ok_m else []
    if require_approval:
        ok_a, pa = approval_status()
        probs += [f"approval: {x}" for x in pa] if not ok_a else []
        ok_b, pb = approval_status(addendum_path=P.AMENDMENT_PATH, cite=False)
        probs += [f"approval (amendment): {x}" for x in pb if "manifest" not in x] if not ok_b else []
    return probs


# ===================================================================== sessions and assignment
def session_plan(ledger, raw_root=None, state_dir=CAP.STATE_DIR):
    """{slot: {run_id, role, replaces}} for gated sessions S1-S6 and S7 (in the role of the session it replaces)."""
    from ..provenance.runs import RAW
    roles = P.roles()
    plan, probs = {}, []
    for slot in P.SLOTS + (P.RESERVE,):
        if slot not in ledger.get("sessions", {}):
            continue
        ok, pr = CAP.admissible(slot, ledger, raw_root or RAW, state_dir)
        if not ok:
            probs += pr
            continue
        e = ledger["sessions"][slot]
        plan[slot] = {"run_id": e["run_id"], "role": roles[e.get("replaces") or slot], "replaces": e.get("replaces"),
                      "start_local": e["start_local"]}
    return plan, probs


# ===================================================================== gate only (yield; sealed-safe)
def gate_suppression(c, cfg=XD.XCFG):
    """Broadcast-model suppression of one CPI computed exactly as discriminate.explain() does (mains line search on
    a small static fit, then the static + mains model), WITHOUT forming any delay-Doppler map."""
    cfg = dict(D.DEFAULT, **cfg)
    s, r_ext, o, N = c["s"], c["r_ext"], c["o"], c["N"]
    n0 = int(c.get("n0", 0))
    q = BR.relative_residual(BR.BroadcastModel(r_ext, o, N, B3.FS, n0=n0, static_taps=(-2, -1, 0, 1, 2)).fit(s).e,
                             r_ext, o, s)
    mains_hz, _ = BR.mains_frequency(q, n0, B3.FS, nominal=tuple(cfg["mains_nominal"]))
    st = tuple(range(cfg["static_taps"][0], cfg["static_taps"][1] + 1))
    model = BR.BroadcastModel(r_ext, o, N, B3.FS, n0=n0, static_taps=st, mains_hz=mains_hz if cfg["mains_h"] else None,
                              mains_h=cfg["mains_h"])
    return float(model.fit(s).info["suppression_db"])


def gate_reasons(c, suppression_db):
    """The frozen CPI quality gate (assess_quality) on reference coverage and model suppression."""
    q = B3.ref_quality(c)
    q["valid"] = True
    return D.assess_quality({"model_info": {"suppression_db": suppression_db}}, q, XD.XCFG)


def yield_job(args):
    src, rid, k0 = args
    c = src.build(rid, k0)
    sup = gate_suppression(c)
    why = gate_reasons(c, sup)
    return {"k0": k0, "assessable": not why, "why": why, "suppression_db": sup}


def evaluate_yield(per_slot, plan):
    """Section 2.4 yield rule and the single-replacement rule.  per_slot: {slot: n_assessable}."""
    out, failing = {}, []
    for slot, info in plan.items():
        need = P.YIELD_MIN[info["role"]]
        ok = per_slot[slot] >= need
        out[slot] = {"role": info["role"], "n_assessable": per_slot[slot], "required": need, "pass": ok,
                     "replaces": info.get("replaces")}
    base = [s for s in P.SLOTS if s in out]
    failing = [s for s in base if not out[s]["pass"]]
    complete = len(base) == len(P.SLOTS)
    r7 = out.get(P.RESERVE)
    if not complete:
        status = "INCOMPLETE (sessions missing)"
    elif not failing:
        status = "OK"
    elif len(failing) == 1 and r7 is None:
        status = f"RESERVE NEEDED: S7 replaces {failing[0]}"
    elif len(failing) == 1 and r7 is not None and r7["replaces"] == failing[0] and r7["pass"]:
        status = f"OK (S7 replaces {failing[0]})"
    else:
        status = "NOT RUN (insufficient yield)"
    return out, failing, status


def effective_sessions(plan, yield_status, failing):
    """{slot_used: role} after an S7 replacement (the replaced session is dropped)."""
    use = {s: v for s, v in plan.items() if s in P.SLOTS}
    if yield_status.startswith("OK (S7"):
        use.pop(failing[0])
        use[P.RESERVE] = plan[P.RESERVE]
    return use


def stage_yield(src, plan, workers=4, out=OUT):
    t0 = time.time()
    ver = src.verify([v["run_id"] for v in plan.values()])
    per, recs = {}, {}
    for slot, info in plan.items():
        st = src.starts(info["run_id"])
        res = _pmap(yield_job, [(src, info["run_id"], k) for k in st], workers)
        recs[slot] = {"run_id": info["run_id"], "n_valid": len(st), "assessable_k0": [r["k0"] for r in res if r["assessable"]],
                      "valid_k0": st, "gate": res}
        per[slot] = len(recs[slot]["assessable_k0"])
    ev, failing, status = evaluate_yield(per, plan)
    for s in ev:
        ev[s].update(n_valid=recs[s]["n_valid"], run_id=recs[s]["run_id"])
    rec = {"stage": "yield", "sealed_safe": "manifest verification and the frozen quality gate only; no delay-Doppler "
           "map, no detection output", "verified": ver, "sessions": ev, "failing": failing, "status": status,
           "per_session": recs, "seconds": round(time.time() - t0)}
    return rec, save("yield.json", rec, out)


# ===================================================================== map helpers
def cells(taus, freqs, fmax, near=3, T=P.T_S):
    """Cells per (region, zone) excluding the edge rows (|tau| > max - near) and edge columns (|f| > fmax - 2/T)."""
    taus, freqs = np.asarray(taus), np.asarray(freqs)
    edge_r = np.abs(taus) > np.abs(taus).max() - near
    edge_c = np.abs(freqs) > fmax - 2.0 / T
    rows = {"neg": int(np.sum((taus < -near) & ~edge_r)), "pos": int(np.sum((taus > near) & ~edge_r))}
    zc = {z: int(np.sum([zone(f, fmax, T) == z for f in freqs[~edge_c]])) for z, _, _ in P.ZONES}
    return {f"{r}_{z}": rows[r] * zc[z] for r in rows for z in zc}, rows


def zone(f, fmax=XD.FMAX, T=P.T_S):
    a = abs(f)
    for name, lo, hi in P.ZONES:
        hi = fmax - 2.0 / T if hi is None else hi
        if (a > lo or lo == 0.0) and a <= hi:
            return name
    return "edge_guard"


def region(tau, near=3, tau_max=P.TAU_MAX):
    """neg / pos search rows, 'near' (|tau| <= 3) or 'edge' (the edge rows |tau| > tau_max - near, which are also
    excluded from the cell counts)."""
    if abs(tau) > tau_max - near:
        return "edge"
    return "neg" if tau < -near else "pos" if tau > near else "near"


def capped(feats):
    return len(feats) >= FEATURE_CAP


def exceed(feats, z):
    """(tau, f, Z_res_db, label) of every classified feature with Z_res >= z (any label)."""
    zd = 10 * np.log10(z)
    return [(int(f["tau"]), float(f["f_hz"]), float(f["Z_res_db"]), f["label"]) for f in feats if f["Z_res_db"] >= zd]


def tally(exc, fmax, T=P.T_S):
    out = {}
    for t, f, _, _ in exc:
        k = f"{region(t)}_{zone(f, fmax, T)}"
        out[k] = out.get(k, 0) + 1
    return out


def map_pair(c, keep=False):
    ex = D.explain(c, B3.FS, XD.XCFG, keep_signals=keep)
    return ex, XD.slice_frozen(ex)


def ctrl_job(args):
    """Unrelated-reference map: surveillance of (rid_s, k_s), reference of (rid_r, k_r)."""
    src, rid_s, k_s, rid_r, k_r = args
    cs, cr = src.build(rid_s, k_s), src.build(rid_r, k_r)
    if len(cs["r_ext"]) != len(cr["r_ext"]) or cs["o"] != cr["o"] or cs["N"] != cr["N"]:
        raise ValueError("CPI geometry differs between sessions")
    cc = dict(cs, r_ext=cr["r_ext"])
    ex, exs = map_pair(cc)
    fx, _ = XD.classify(ex, P.Z_X, XD.ambiguity(cc, "x100"), "x100")
    ff, _ = XD.classify(exs, P.Z_F, XD.ambiguity(cc, "f50"), "f50")
    return {"s": [rid_s, k_s], "r": [rid_r, k_r], "cap_x": capped(fx), "cap_f": capped(ff),
            "max_pos_x": XD.max_stat(ex, "positive"),
            "max_pos_f": XD.max_stat(exs, "positive", "f50"), "exc_x": exceed(fx, P.Z_X), "exc_f": exceed(ff, P.Z_F),
            "suppression_db": ex["model_info"]["suppression_db"], "taus": list(map(int, ex["taus"])),
            "freqs_x": np.asarray(ex["freqs"]).tolist(), "freqs_f": np.asarray(exs["freqs"]).tolist()}


def noise_job(seed):
    from .xdop_eval import _noise_cpi
    c = _noise_cpi(seed)
    ex, exs = map_pair(c)
    return {"seed": seed, "max_pos_x": XD.max_stat(ex, "positive"), "max_pos_f": XD.max_stat(exs, "positive", "f50")}


REPRO_KEYS = ("O", "R", "Pred", "b", "b_obs", "retention_map", "retention_db")


def reproduction(c, ex=None):
    """C2 / A1 on one CPI: frozen explain() against the sliced +-100 Hz maps, and the z_f classification."""
    exf = D.explain(c, B3.FS, B3.CFG)
    exs = XD.slice_frozen(ex if ex is not None else XD.explain(c, "x100"))
    rel = 0.0
    for k in REPRO_KEYS:
        a, b = np.asarray(exf[k]), np.asarray(exs[k])
        if a.shape != b.shape:
            return {"rel_max": float("inf"), "labels_identical": False, "pass": False}
        den = max(float(np.max(np.abs(a))), 1e-300)
        rel = max(rel, float(np.max(np.abs(a - b))) / den)
    amb = XD.ambiguity(c, "f50")
    fa, sa = D.classify(exf, P.Z_F, amb, cfg=B3.CFG)
    fb, sb = D.classify(exs, P.Z_F, amb, cfg=B3.CFG)
    same = sa == sb and [(f["tau"], f["f_hz"], f["label"]) for f in fa] == [(f["tau"], f["f_hz"], f["label"]) for f in fb]
    return {"rel_max": rel, "labels_identical": bool(same), "pass": bool(rel <= P.C2_REL_TOL and same)}


def c2_job(args):
    src, rid, k0 = args
    return dict(reproduction(src.build(rid, k0)), rid=rid, k0=k0)


def real_job(args):
    """Full classification of one gate-valid validation CPI, x100 and f50, plus the mirror null."""
    src, rid, k0 = args
    c = src.build(rid, k0)
    ex, exs = map_pair(c)
    why = gate_reasons(c, ex["model_info"]["suppression_db"])
    ax, af = XD.ambiguity(c, "x100"), XD.ambiguity(c, "f50")
    fx, sx = XD.classify(ex, P.Z_X, ax, "x100", unassessable=why)
    ff, sf = XD.classify(exs, P.Z_F, af, "f50", unassessable=why)
    exm, axm = XD.mirrored(ex, ax)
    exsm, afm = XD.mirrored(exs, af)
    fmx, mx = XD.classify(exm, P.Z_X, axm, "x100", unassessable=why)
    fmf, mf = XD.classify(exsm, P.Z_F, afm, "f50", unassessable=why)
    dg = FA.direct_gain(c)
    return {"rid": rid, "k0": k0, "assessable": not why, "cap_x": capped(fx), "cap_f": capped(ff),
            "cap_mx": capped(fmx), "cap_mf": capped(fmf), "why": why, "suppression_db": ex["model_info"]["suppression_db"],
            "gate_suppression_db": gate_suppression(c), "exc_x": exceed(fx, P.Z_X), "exc_f": exceed(ff, P.Z_F),
            "distinct_x": [(int(f["tau"]), float(f["f_hz"])) for f in fx if f["label"] == DISTINCT],
            "distinct_f": [(int(f["tau"]), float(f["f_hz"])) for f in ff if f["label"] == DISTINCT],
            "mirror_distinct_x": int(mx[DISTINCT]), "mirror_distinct_f": int(mf[DISTINCT]),
            "cfo_res_hz": dg["cfo_res_hz"], "taus": list(map(int, ex["taus"])),
            "freqs_x": np.asarray(ex["freqs"]).tolist()}


# ===================================================================== injection
def zpeak_levels(R0, Rt, freqs, taus, tau, f, lv, fmax=None, bg_excl=5.0, tol_f=P.MATCH_TOL["f_hz"]):
    """xdop_fa.zmax_levels plus the position of the peak cell: (z_db[L], dtau[L], df[L]).  No column in the match
    window (an echo outside the map) -> z = -inf."""
    fr = np.asarray(freqs)
    sel = np.ones(len(fr), bool) if fmax is None else np.abs(fr) <= fmax
    fr = fr[sel]
    win = np.abs(fr - f) <= tol_f
    L = len(lv)
    if not win.any():
        return np.full(L, -np.inf), np.full(L, np.nan), np.full(L, np.nan)
    i = list(taus).index(tau)
    rows = slice(i - 1, i + 2)
    R0r, Rtr = np.asarray(R0)[rows][:, sel], np.asarray(Rt)[rows][:, sel]
    amp = 10 ** (np.asarray(lv) / 20)
    Pw = np.abs(R0r[None] + amp[:, None, None] * Rtr[None]) ** 2
    b = np.median(Pw[:, :, np.abs(fr) >= bg_excl], 2) / np.log(2)
    Z = (Pw[:, :, win] / b[:, :, None])
    flat = Z.reshape(L, -1)
    j = flat.argmax(1)
    r, cidx = np.unravel_index(j, Z.shape[1:])
    return 10 * np.log10(flat.max(1)), (r - 1).astype(float), fr[win][cidx] - f


def fractional_delay(c, d_of_block, blk=4096, pad=256):
    """y[n] = r_al(n - d) with a block-wise constant fractional delay d (samples), by the band-limited FFT shift
    dsp.align.frac_shift on a padded segment of the reference (zero outside the CPI's reference extent).
    d_of_block(b0, b1) -> delay for samples [b0, b1)."""
    from ..dsp import align as A
    N, o = c["N"], c["o"]
    r = np.asarray(c["r_ext"]).astype(np.complex128)
    out = np.empty(N, np.complex128)
    for b0 in range(0, N, blk):
        b1 = min(N, b0 + blk)
        d = float(d_of_block(b0, b1))
        i = int(np.floor(d))
        lo, hi = o + b0 - i - pad, o + b1 - i + pad
        seg = np.zeros(hi - lo, np.complex128)
        a0, a1 = max(lo, 0), min(hi, len(r))
        if a1 > a0:
            seg[a0 - lo:a1 - lo] = r[a0:a1]
        out[b0:b1] = A.frac_shift(seg, d - i)[pad:pad + (b1 - b0)]
    return out


def migrating_echo(c, g, tau0, f, lam=P.LAMBDA_M, blk=4096, pad=256):
    """Echo whose delay walks at the bistatic range rate -lambda f over the CPI (tau0 at mid-CPI), band-limited
    fractional delay per block (fractional_delay), Doppler phase as xdop.unit_echo."""
    N = c["N"]
    tt = (c["n0"] + np.arange(N)) / B3.FS
    rate = -lam * f / (P.C_LIGHT / B3.FS)                       # delay samples per second
    tm = tt.mean()
    x = fractional_delay(c, lambda b0, b1: tau0 + rate * ((tt[b0] + tt[b1 - 1]) / 2 - tm), blk, pad)
    return (g * x * np.exp(2j * np.pi * f * tt)).astype(np.complex64)


def inj_job(args):
    """Injection CPI: A1 reproduction, crossing-level inputs for every echo (x100, f50, and the migration arm),
    peak positions, residual frequency offset."""
    src, rid, k0, ech, lv, migrate = args
    t0 = time.time()
    c = src.build(rid, k0)
    ex = D.explain(c, B3.FS, XD.XCFG, keep_signals=True)
    rep = reproduction(c, ex)
    op = FA.r_operator(ex, c)
    g = ex["_fit"].g_direct
    zx, zf, px = [], [], []
    for _, tau, f in ech:
        Rt = op(XD.unit_echo(c, g, tau, f))
        z, dt_, df_ = zpeak_levels(ex["R"], Rt, ex["freqs"], ex["taus"], tau, f, lv)
        zx.append(z)
        px.append(np.stack([dt_, df_]))
        zf.append(zpeak_levels(ex["R"], Rt, ex["freqs"], ex["taus"], tau, f, lv, fmax=B3.CFG["fmax"])[0])
    zm = []
    for _, tau, f in (ech if migrate else []):
        Rt = op(migrating_echo(c, g, tau, f))
        zm.append(zpeak_levels(ex["R"], Rt, ex["freqs"], ex["taus"], tau, f, lv)[0])
    return {"rid": rid, "k0": k0, "repro": rep, "cfo_res_hz": FA.direct_gain(c)["cfo_res_hz"],
            "zx": np.array(zx, np.float32), "zf": np.array(zf, np.float32), "pos": np.array(px, np.float32),
            "zm": np.array(zm, np.float32), "seconds": round(time.time() - t0, 1)}


def sweep_job(args):
    """A9(b): injected residual frequency offset v on one CPI; x100 and a direct frozen explain."""
    src, rid, k0, v = args
    c = FA._perturb(src.build(rid, k0), "cfo_hz", v)
    ex = XD.explain(c, "x100")
    exf = D.explain(c, B3.FS, B3.CFG)
    why = gate_reasons(c, ex["model_info"]["suppression_db"])
    fx, sx = XD.classify(ex, P.Z_X, XD.ambiguity(c, "x100"), "x100", unassessable=why)
    ff, sf = D.classify(exf, P.Z_F, XD.ambiguity(c, "f50"), unassessable=why, cfg=B3.CFG)
    return {"rid": rid, "k0": k0, "v": v, "cap": capped(fx) or capped(ff), "sup_x": ex["model_info"]["suppression_db"],
            "sup_f": exf["model_info"]["suppression_db"], "gate_pass": not why,
            "distinct_x": int(sx[DISTINCT]), "distinct_f": int(sf[DISTINCT])}


# ===================================================================== pairing
def allocate(caps, total):
    """Deterministic allocation of `total` maps over session pairs with capacities `caps` (list, sorted pair order):
    equal shares (remainder to the first pairs), each capped; any shortfall moved, in order, to pairs with spare
    capacity.  None if sum(caps) < total (infeasible without reuse)."""
    k = len(caps)
    if k == 0 or sum(caps) < total:
        return None
    alloc = [min(c, total // k + (1 if i < total % k else 0)) for i, c in enumerate(caps)]
    short = total - sum(alloc)
    while short > 0:
        for i in range(k):
            if short and alloc[i] < caps[i]:
                alloc[i] += 1
                short -= 1
    return alloc


def cross_pairs(groups, total, seed_sel, seed_pair):
    """groups: {session: [k0...]}.  `total` cross-session maps: session i's surveillance is paired with session
    i+1's reference (cyclic, sorted names); the maps of pair i number alloc[i] <= min(|g_i|, |g_i+1|); the
    surveillance CPIs of each session and the reference CPIs of each session are drawn without replacement (seeded),
    so no CPI's surveillance or reference is used twice.  Returns (pairs, info); pairs = [] and info['feasible'] =
    False if the total cannot be formed without reuse."""
    rs, rp = np.random.default_rng(seed_sel), np.random.default_rng(seed_pair)
    names = sorted(groups)
    k = len(names)
    caps = [min(len(groups[names[i]]), len(groups[names[(i + 1) % k]])) for i in range(k)] if k > 1 else []
    alloc = allocate(caps, total)
    info = {"sessions": names, "valid": [len(groups[s]) for s in names], "capacity": caps, "alloc": alloc,
            "total": total, "feasible": alloc is not None}
    if alloc is None:
        return [], info
    out = []
    for i, s in enumerate(names):
        r = names[(i + 1) % k]
        n = alloc[i]
        surv = sorted(rs.choice(list(groups[s]), n, replace=False).tolist())
        ref = sorted(rs.choice(list(groups[r]), n, replace=False).tolist())
        perm = rp.permutation(n)
        out += [(s, surv[j], r, ref[perm[j]]) for j in range(n)]
    return out, info


# ===================================================================== calibration stage
def rates(maps, key, fmax):
    """Per-cell exceedance rate per (region, zone) over a set of control maps."""
    cl, _ = cells(maps[0]["taus"], maps[0]["freqs_x" if key == "exc_x" else "freqs_f"], fmax)
    tot = {}
    for m in maps:
        for k, v in tally(m[key], fmax).items():
            tot[k] = tot.get(k, 0) + v
    n = len(maps)
    return {k: {"count": tot.get(k, 0), "cells": cl[k], "maps": n, "rate": tot.get(k, 0) / (n * cl[k]) if cl[k] else None}
            for k in cl}


def stage_calibrate(src, plan_cal, yield_rec, workers=4, out=OUT, n_maps=P.N_CAL_MAPS, n_noise=P.N_NOISE_MAPS,
                    n_c2=P.N_C2_CPIS, require_manifest=True):
    """Calibration sessions only.  plan_cal: {slot: {run_id, role='calibration'}} (exactly two, different days)."""
    if any(v["role"] != "calibration" for v in plan_cal.values()) or len(plan_cal) != 2:
        raise RuntimeError("calibrate reads exactly the two calibration sessions")
    if src.kind == "raw" and not (n_maps == P.N_CAL_MAPS and n_noise == P.N_NOISE_MAPS and n_c2 == P.N_C2_CPIS
                                  and require_manifest):
        raise RuntimeError("registered parameters are fixed for real data")
    if load("calibration.json", out) is not None:
        raise RuntimeError("calibration.json exists: calibration is run once")
    if require_manifest:
        lk = lockdown()
        if lk:
            raise RuntimeError("locked: " + "; ".join(lk))
    t0 = time.time()
    ok3, probs3 = verify_manifest() if require_manifest else (True, ["manifest check skipped (test)"])
    rids = {s: v["run_id"] for s, v in plan_cal.items()}
    ver = src.verify(rids.values())
    valid = {rids[s]: yield_rec["per_session"][s]["valid_k0"] for s in plan_cal}
    pairs, pinfo = cross_pairs(valid, n_maps, P.SEEDS["cal_select"], P.SEEDS["cal_pair"])
    if not pinfo["feasible"]:
        rec = {"stage": "calibrate", "sessions": plan_cal, "verified": ver, "pairing": pinfo, "prerequisites_pass": False,
               "outcome": "STOPPED: C1 not evaluable (200 calibration maps cannot be formed without reuse)"}
        return rec, save("calibration.json", rec, out)
    maps = _pmap(ctrl_job, [(src, a, b, c_, d) for a, b, c_, d in pairs], workers)
    c1 = {}
    for name, key, zref in (("x100", "max_pos_x", P.Z_X), ("f50", "max_pos_f", P.Z_F)):
        m_eff = D.fit_meff([m[key] for m in maps])
        z = D.threshold(P.ALPHA, m_eff)
        d_db = abs(10 * np.log10(z) - 10 * np.log10(zref))
        c1[name] = {"m_eff": m_eff, "z_re": z, "z_re_db": 10 * np.log10(z), "z_registered_db": 10 * np.log10(zref),
                    "abs_diff_db": d_db, "pass": bool(d_db <= P.C1_TOL_DB)}
    c1["pass"] = c1["x100"]["pass"] and c1["f50"]["pass"]
    rng = np.random.default_rng(P.SEEDS["c2_select"])
    c2_cpis = [(rids[s], int(k)) for s in sorted(plan_cal) for k in
               rng.choice(yield_rec["per_session"][s]["assessable_k0"], n_c2 // 2, replace=False)]
    c2 = _pmap(c2_job, [(src, r, k) for r, k in c2_cpis], workers)
    seeds = np.random.default_rng(P.SEEDS["noise"]).integers(1, 2 ** 31, n_noise).tolist()
    noise = _pmap(noise_job, seeds, workers)
    ref_rates = {"x100": rates(maps, "exc_x", XD.FMAX), "f50": rates(maps, "exc_f", B3.CFG["fmax"])}
    c4 = {s: {"n_valid": yield_rec["sessions"][s]["n_valid"], "n_assessable": yield_rec["sessions"][s]["n_assessable"]}
          for s in plan_cal}
    sub = {s: [r for r in yield_rec["per_session"][s]["gate"] if r["assessable"]][:20] for s in plan_cal}
    for s in plan_cal:
        cf = [FA.direct_gain(src.build(rids[s], r["k0"]))["cfo_res_hz"] for r in sub[s]]
        c4[s]["residual_offset_hz"] = {"n": len(cf), "median_abs": float(np.median(np.abs(cf))) if cf else None,
                                       "p95_abs": float(np.percentile(np.abs(cf), 95)) if cf else None}
    c2r = {"n": len(c2), "rel_max": max(x["rel_max"] for x in c2), "labels_identical": all(x["labels_identical"] for x in c2),
           "pass": all(x["pass"] for x in c2)}
    caps = [{"s": m["s"], "r": m["r"], "x": m["cap_x"], "f": m["cap_f"]} for m in maps if m["cap_x"] or m["cap_f"]]
    rec = {"stage": "calibrate", "sessions": plan_cal, "verified": ver, "pairing": pinfo, "C1": c1, "C2": c2r,
           "C3": {"pass": ok3, "problems": probs3}, "C4": c4, "reference_rates": ref_rates,
           "reference_rates_capped_maps": caps, "noise_maps": noise, "control_maps": maps,
           "prerequisites_pass": bool(c1["pass"] and c2r["pass"] and ok3), "seconds": round(time.time() - t0)}
    if not c1["pass"]:
        rec["outcome"] = "STOPPED: calibration did not transfer (C1); z_x is not replaced"
    elif not c2r["pass"]:
        rec["outcome"] = "STOPPED: code fault (C2)"
    elif not ok3:
        rec["outcome"] = "STOPPED: code manifest mismatch (C3)"
    else:
        rec["outcome"] = "PREREQUISITES PASS"
    return rec, save("calibration.json", rec, out)


# ===================================================================== confirmatory criteria
def _cols(ech, group=None, tau=None, f=None):
    return [i for i, (g, t, ff) in enumerate(ech) if (group is None or g == group) and (tau is None or t == tau)
            and (f is None or ff == f)]


def a6_a7(C, ech, groups, delays=P.DELAYS):
    """A6 (i)-(iii) and A7 (i), (iii) on a crossing array C [cpi, echo]; groups = per-session CPI index arrays."""
    out = {"A6": {"i": {}, "iii": {}}, "A7": {"i": {}, "iii": {}}}
    ok6 = True
    for t in delays:
        ci_, co_ = _cols(ech, "inner", t), _cols(ech, "outer", t)
        Dv = C[:, co_].mean(1) - C[:, ci_].mean(1)
        est, dr = S.boot(lambda ix: Dv[ix].mean(), groups)
        ci = S.pct(dr, 0.90)
        p = S.within(ci, P.A6_MARGIN)
        out["A6"]["i"][str(t)] = {"mean_D": float(est), "ci90": ci.tolist(), "pass": p}
        ok6 &= p
    out["A6"]["i"]["pass"] = ok6
    inner_all, outer_all = _cols(ech, "inner"), _cols(ech, "outer")
    est, dr = S.boot(lambda ix: S.q90(C[ix][:, outer_all]) - S.q90(C[ix][:, inner_all]), groups)
    ci = S.pct(dr, 0.95)
    out["A6"]["ii"] = {"L90_outer_minus_inner": float(est), "ci95": ci.tolist(), "pass": S.within(ci, P.A6_L90_MARGIN)}
    Dall = np.mean([C[:, _cols(ech, "outer", t)].mean(1) - C[:, _cols(ech, "inner", t)].mean(1) for t in delays], 0)
    ok3 = True
    for si, g in enumerate(groups):
        m = float(Dall[g].mean())
        out["A6"]["iii"][str(si)] = {"mean_D": m, "pass": abs(m) <= P.A6_SESSION_MARGIN}
        ok3 &= abs(m) <= P.A6_SESSION_MARGIN
    out["A6"]["iii"]["pass"] = ok3
    ok7 = True
    for t in delays:
        for a, b in P.A7_CONTRASTS:
            ia, ib = _cols(ech, "boundary", t, a)[0], _cols(ech, "boundary", t, b)[0]
            d = C[:, ia] - C[:, ib]
            est, dr = S.boot(lambda ix: d[ix].mean(), groups)
            ci = S.pct(dr, 0.90)
            p = S.within(ci, P.A7_MARGIN)
            out["A7"]["i"][f"{t}|{a}|{b}"] = {"mean": float(est), "ci90": ci.tolist(), "pass": p}
            ok7 &= p
    out["A7"]["i"]["pass"] = ok7
    ok7c = True
    for (ta, fa), (tb, fb) in P.A7_HALF_BIN:
        ia = _cols(ech, "half_bin", ta, fa)
        ib = _cols(ech, None, tb, fb)
        ib = [i for i in ib if ech[i][0] != "half_bin"]
        if not ia or not ib:
            continue
        d = C[:, ia[0]] - C[:, ib[0]]
        est, dr = S.boot(lambda ix: d[ix].mean(), groups)
        ci = S.pct(dr, 0.90)
        p = S.within(ci, P.A7_MARGIN)
        out["A7"]["iii"][f"{ta}|{fa}|{fb}"] = {"mean": float(est), "ci90": ci.tolist(), "pass": p}
        ok7c &= p
    out["A7"]["iii"]["pass"] = ok7c
    return out


def localisation(Zx, pos, C, ech, lv, frac=P.A6_LOC_FRACTION):
    """A6(iv): per echo point, at the first grid level at or above its pooled L90, the fraction of the CPIs detected
    there whose peak cell is within |df| <= 0.125 Hz must be >= frac.  |dtau| <= 1 holds by construction (the
    detection window spans rows tau-1..tau+1); it is reported, not tested."""
    res, ok = {}, True
    for e, (g, t, f) in enumerate(ech):
        if g == "near_zero":
            continue
        l90 = S.q90(C[:, e])
        li = int(np.searchsorted(lv, l90 - 1e-9))
        if li >= len(lv):
            res[f"{t}|{f}"] = {"L90": l90, "pass": False, "why": "L90 above the level grid"}
            ok = False
            continue
        det = Zx[:, e, li] >= 10 * np.log10(P.Z_X)
        if not det.any():
            res[f"{t}|{f}"] = {"L90": l90, "pass": False, "why": "no detection at L90"}
            ok = False
            continue
        adt = np.abs(pos[det, e, 0, li])
        adf = np.abs(pos[det, e, 1, li])
        within = (adt <= P.A6_LOC["tau"]) & (adf <= P.A6_LOC["f_hz"] + 1e-9)
        fr = float(within.mean())
        p = fr >= frac
        res[f"{t}|{f}"] = {"L90": l90, "level": float(lv[li]), "n_detected": int(det.sum()), "n_within": int(within.sum()),
                           "fraction_within": fr, "max_abs_dtau": float(adt.max()), "tau_guaranteed": bool(adt.max() <= 1),
                           "median_abs_df_hz": float(np.median(adf)), "pass": bool(p)}
        ok &= p
    res["pass"] = bool(ok)
    return res


def a8(real, ref_rates, fmax=XD.FMAX, T=P.T_S, cal_capped=()):
    """A8a / A8b / A8c on the full classification of the gate-valid validation CPIs.  A capped map (validation, or a
    calibration control map for A8a's null) makes the affected criterion NOT EVALUABLE."""
    out = {}
    cap_x = [(r["rid"], r["k0"]) for r in real if r.get("cap_x")]
    cap_f = [(r["rid"], r["k0"]) for r in real if r.get("cap_f")]
    taus, fx = np.asarray(real[0]["taus"]), np.asarray(real[0]["freqs_x"])
    cl, rows = cells(taus, fx, fmax)
    edge_c = np.abs(fx) > fmax - 2.0 / T
    band = (np.abs(fx) > 6.0) & ~edge_c
    rr = ref_rates["x100"]
    bins = np.floor(fx[band] + 0.5).astype(int)
    w = {}
    for f, b in zip(fx[band], bins):
        z = zone(f, fmax, T)
        for reg in ("neg", "pos"):
            ref = rr[f"{reg}_{z}"]
            rate = (ref["count"] if ref["count"] else 0.5) / (ref["maps"] * ref["cells"])
            w[b] = w.get(b, 0.0) + rows[reg] * rate
    keys = sorted(w)
    obs = {k: 0 for k in keys}
    for r in real:
        for t, f, _, _ in r["exc_x"]:
            if region(t) in ("neg", "pos") and 6.0 < abs(f) <= fmax - 2.0 / T:
                obs[int(np.floor(f + 0.5))] += 1
    m = sum(obs.values())
    if m:
        q = S.max_bin_quantile(m, [w[k] for k in keys])
        mx = max(obs.values())
        p_i = mx <= q
    else:
        q, mx, p_i = None, 0, True
    # (ii) outer / mid per-cell rate ratio (both regions)
    n_cpi = len(real)
    cnt = lambda r, z: sum(1 for t, f, _, _ in r["exc_x"] if region(t) in ("neg", "pos") and zone(f, fmax, T) == z)  # noqa: E731
    ko = np.array([cnt(r, "outer") for r in real])
    km = np.array([cnt(r, "mid") for r in real])
    co = cl["neg_outer"] + cl["pos_outer"]
    cm = cl["neg_mid"] + cl["pos_mid"]
    tot = int(ko.sum() + km.sum())
    if tot == 0:
        ub, how, p_ii = None, "NOT EVALUABLE: no exceedances in either zone (ratio undefined)", False
    elif tot < 10:
        ub, how = S.poisson_ratio_upper(int(ko.sum()), co * n_cpi, int(km.sum()), cm * n_cpi), "exact Poisson"
        p_ii = ub is not None and ub <= P.A8A_RATIO_MAX
    else:
        groups = _groups(real)
        _, dr = S.boot(lambda ix: (ko[ix].sum() / co) / max(km[ix].sum() / cm, 1e-300) if km[ix].sum() else np.inf, groups)
        ub, how = float(S.pct(dr, 0.90)[1]), "CPI bootstrap"
        p_ii = bool(np.isfinite(ub) and ub <= P.A8A_RATIO_MAX)
    ev_a = not cap_x and not list(cal_capped)
    out["A8a"] = {"bins_observed": {str(k): v for k, v in obs.items()}, "total": m, "max_bin": mx, "q999_max_bin": q,
                  "i_pass": bool(p_i), "ratio_outer_mid": {"outer": int(ko.sum()), "mid": int(km.sum()), "upper90": ub,
                                                            "method": how, "pass": bool(p_ii)},
                  "evaluable": ev_a, "capped_maps": {"validation_x": cap_x, "calibration": list(cal_capped)},
                  "pass": bool(p_i and p_ii and ev_a)}
    # A8b
    groups = _groups(real)
    res_b, ok_b = {}, True
    for reg in ("neg", "pos"):
        for z in ("slow", "edge"):
            kx = np.array([sum(1 for t, f, _, _ in r["exc_x"] if region(t) == reg and zone(f, fmax, T) == z) for r in real])
            kf = np.array([sum(1 for t, f, _, _ in r["exc_f"] if region(t) == reg and zone(f, B3.CFG["fmax"], T) == z)
                           for r in real])
            kfc = np.array([sum(1 for t, f, zr, _ in r["exc_f"] if region(t) == reg and zone(f, B3.CFG["fmax"], T) == z
                                and zr >= 10 * np.log10(P.Z_X)) for r in real])
            amended = P.A8B_RULE == "bootstrap_t_one_sided"
            status, U, binfo = S.a8b_cell_decision(kx, kf, groups, P.A8B_MIN_F50_TOTAL, P.A8B_MIN_F50_CPIS)
            if kf.sum() == 0 or (amended and status.startswith("not_evaluable")):
                res_b[f"{reg}_{z}"] = {"x100": int(kx.sum()), "f50": int(kf.sum()), "pass": False, "status": status,
                                       "information": binfo,
                                       "note": "NOT EVALUABLE: f50 count zero (ratio undefined)" if kf.sum() == 0 else
                                       f"NOT EVALUABLE: {status} (fail closed; amendment 1 safeguard)"}
                ok_b = False
                continue
            if U is None:                                              # registered rule: limit reported, not decisive
                U, b2 = S.ratio_upper_bootstrap_t(kx, kf, groups)
                binfo = dict(binfo, **b2)
            est, dr = S.boot(lambda ix: kx[ix].sum() / kf[ix].sum() if kf[ix].sum() else np.inf, groups)
            ci = S.pct(dr, 0.90)                                       # registered percentile interval (secondary)
            fin = bool(np.all(np.isfinite(ci)))
            two = bool(fin and ci[0] >= P.A8B_RANGE[0] and ci[1] <= P.A8B_RANGE[1])
            bt_pass = status == "pass"
            p = {"registered_two_sided": two, "bootstrap_t_one_sided": bt_pass}.get(P.A8B_RULE, False)
            res_b[f"{reg}_{z}"] = {"x100": int(kx.sum()), "f50": int(kf.sum()), "ratio": float(est),
                                   "upper_bootstrap_t_96": U, "bootstrap_t": binfo, "status": status, "margin": P.A8B_UPPER,
                                   "rate_x_per_cell": float(kx.sum() / (n_cpi * cl[f"{reg}_{z}"])),
                                   "rate_f_per_cell": float(kf.sum() / (n_cpi * cl[f"{reg}_{z}"])),
                                   "pass": p,
                                   "secondary_not_decisive": {
                                       "registered_percentile_ci90": ci.tolist(), "registered_two_sided_pass": two,
                                       "percentile_upper_95": float(ci[1]),
                                       "common_threshold_f50_at_z_x": int(kfc.sum()),
                                       "common_threshold_ratio": float(kx.sum() / kfc.sum()) if kfc.sum() else None,
                                       "note": "a ratio below 1 reflects the higher x100 threshold; it is not evidence of "
                                               "better physical clutter rejection"}}
            ok_b &= p
    ev_b = not cap_x and not cap_f
    res_b.update(rule=P.A8B_RULE, evaluable=ev_b, capped_maps={"x": cap_x, "f": cap_f})
    res_b["pass"] = bool(ok_b and ev_b)
    out["A8b"] = res_b
    # A8c
    dx = [(t, f) for r in real for t, f in r["distinct_x"] if abs(t) > 3 and abs(f) <= 6.0]
    df_ = [(t, f) for r in real for t, f in r["distinct_f"] if abs(t) > 3 and abs(f) <= 6.0]
    slow_x = sum(1 for t, f in dx if abs(f) <= 3.0)
    out["A8c"] = {"x100_le6": len(dx), "f50_le6": len(df_), "x100_le3": slow_x,
                  "subzone_3_6_tau4_6": {"x100": sum(1 for t, f in dx if 3 < abs(f) <= 6 and 4 <= abs(t) <= 6),
                                         "f50": sum(1 for t, f in df_ if 3 < abs(f) <= 6 and 4 <= abs(t) <= 6)},
                  "i_pass": slow_x == 0, "ii_pass": len(dx) <= len(df_) + P.A8C_SLACK,
                  "evaluable": not cap_x and not cap_f}
    out["A8c"]["pass"] = bool(out["A8c"]["i_pass"] and out["A8c"]["ii_pass"] and out["A8c"]["evaluable"])
    return out


def a3(xe, fe, n_expected=P.N_NOISE_MAPS):
    """A3 on paired noise-map exceedance indicators.  Every reading is computed; the pass follows P.A3_RULE
    (amendment 1: the exact non-inferiority test), and is False for an unset rule or a map count other than
    n_expected."""
    xe, fe = np.asarray(xe, bool), np.asarray(fe, bool)
    n = len(xe)
    b, c = int(np.sum(xe & ~fe)), int(np.sum(fe & ~xe))
    mc = S.mcnemar(b, c)
    diff = float(xe.mean() - fe.mean()) if n else float("nan")
    up_cond = S.paired_diff_upper(b, c, n)
    p_ni = S.ni_exact_p(b, c, n, P.A3_MAX_EXCESS) if n else 1.0
    up_ni = S.ni_upper_bound(b, c, n) if n else float("inf")
    full = n == n_expected
    readings = {"noninferiority_exact": bool(full and p_ni <= P.A3_ALPHA),
                "registered_point_and_mcnemar": bool(full and diff <= P.A3_MAX_EXCESS and mc["one_sided_greater"] >= 0.05),
                "conditional_bound": bool(full and up_cond <= P.A3_MAX_EXCESS)}
    return {"n": n, "n_expected": n_expected, "x100_rate": float(xe.mean()) if n else None,
            "f50_rate": float(fe.mean()) if n else None, "x100_cp95": S.cp(int(xe.sum()), n),
            "f50_cp95": S.cp(int(fe.sum()), n), "diff": diff, "discordant": [b, c], "mcnemar": mc,
            "noninferiority_exact_p": p_ni, "diff_upper95_exact": up_ni, "diff_upper95_conditional": up_cond,
            "margin": P.A3_MAX_EXCESS, "alpha": P.A3_ALPHA, "readings": readings, "rule": P.A3_RULE,
            "decisive": "noninferiority_exact (amendment 1); the other readings are diagnostics only",
            "pass": bool(readings.get(P.A3_RULE, False))}


def load_json(path):
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


def _groups(recs):
    by = {}
    for i, r in enumerate(recs):
        by.setdefault(r["rid"], []).append(i)
    return [np.array(v) for _, v in sorted(by.items())]


def censor(z, lv):
    return S.crossing(z, lv, 10 * np.log10(P.Z_X))


def decide(crit, prereq_ok, prereq_why):
    if not prereq_ok:
        return prereq_why
    need = ["A1", "A2", "A3", "A4", "A5", "A6", "A7", "A8a", "A8b", "A8c"]
    failed = [k for k in need if not crit[k]["pass"]]
    if not crit["A9"]["must_hold_1"]:
        failed.append("A9(1)")
    if not crit["A9"]["must_hold_2"]:
        failed.append("A9(2)")
    return "VALIDATED (v0.2)" if not failed else "NOT VALIDATED (v0.2): failed " + ", ".join(failed)


def write_unseal_marker(out, record):
    """Create the unseal-attempt marker atomically (O_EXCL); RuntimeError if one exists.  An unsigned local file:
    it records every attempt but cannot prevent deletion or deliberate tampering."""
    os.makedirs(out, exist_ok=True)
    path = os.path.join(out, UNSEAL_MARKER)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise RuntimeError(f"an unseal attempt is already recorded ({path}); section 5 is run once") from None
    with os.fdopen(fd, "w") as f:
        json.dump(_j(record), f, indent=1)
    return path


def _git_head():
    import subprocess
    r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else None


def stage_validate(src, plan_val, yield_rec, cal_rec, unseal=False, workers=4, out=OUT, ech=None, lv=None,
                   n_inj_per=P.N_INJ_PER_SESSION, a2_total=P.A2_MAPS, a4_seeds=P.A4_SEEDS_PER_SCENE,
                   n_sweep=P.A9_SWEEP_CPIS, sweep=P.A9_SWEEP_HZ, migrate=True, require_manifest=True,
                   n_noise_check=P.N_NOISE_MAPS, min_low=20, ledger_state_dir=None):
    """Section 5, once.  Refuses unless unseal is set, the calibration prerequisites passed and (for raw data) the
    registered defaults are in force."""
    if not unseal:
        raise RuntimeError("validation sessions stay sealed; pass --unseal after C1-C3 have passed")
    if load("confirmatory.json", out) is not None:
        raise RuntimeError("confirmatory.json exists: section 5 is run once (no re-runs)")
    if os.path.exists(os.path.join(out, UNSEAL_MARKER)):
        raise RuntimeError("an unseal attempt is already recorded; section 5 is run once")
    if cal_rec is None or not cal_rec.get("prerequisites_pass"):
        raise RuntimeError("calibration prerequisites (C1-C3) not passed; nothing is unsealed")
    if require_manifest:
        lk = lockdown()
        if lk:
            raise RuntimeError("locked: " + "; ".join(lk))
    ech = list(P.echoes()) if ech is None else list(ech)
    lv = P.levels() if lv is None else np.asarray(lv, float)
    defaults = (ech == list(P.echoes()) and np.array_equal(lv, P.levels()) and n_inj_per == P.N_INJ_PER_SESSION
                and a2_total == P.A2_MAPS and a4_seeds == P.A4_SEEDS_PER_SCENE and n_sweep == P.A9_SWEEP_CPIS
                and tuple(sweep) == P.A9_SWEEP_HZ and migrate and len(plan_val) == 4 and min_low == 20
                and n_noise_check == P.N_NOISE_MAPS and require_manifest)
    if src.kind == "raw" and not defaults:
        raise RuntimeError("registered parameters are fixed for real data")
    if any(v["role"] != "validation" for v in plan_val.values()):
        raise RuntimeError("validate reads validation sessions only")
    marker = {"stage": "validate", "time_utc": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
              "git_head": _git_head(), "stage2_version": VERSION, "sessions": plan_val, "source": src.kind,
              "manifest_sha256": (load_json(MANIFEST_PATH) or {}).get("manifest_sha256"),
              "note": "written before any validation data are read; unsigned local record"}
    mpath = write_unseal_marker(out, marker)
    if ledger_state_dir is not None:
        led = CAP.load_ledger(ledger_state_dir)
        led["unseal_attempts"].append(dict(marker, marker_path=mpath))
        CAP.save_ledger(led, ledger_state_dir)
    t0 = time.time()
    rids = {s: v["run_id"] for s, v in plan_val.items()}
    ver = src.verify(rids.values())
    valid = {rids[s]: yield_rec["per_session"][s]["valid_k0"] for s in plan_val}
    assess = {rids[s]: yield_rec["per_session"][s]["assessable_k0"] for s in plan_val}
    # full classification of every gate-valid CPI (A5, A7(ii), A8)
    real = _pmap(real_job, [(src, r, k) for r in sorted(valid) for k in valid[r]], workers)
    # A2 cross-session unrelated references
    pairs, a2info = cross_pairs(valid, a2_total, P.SEEDS["a2_select"], P.SEEDS["a2_pair"])
    a2m = _pmap(ctrl_job, [(src, a, b, c_, d) for a, b, c_, d in pairs], workers)
    # injection CPIs
    rng = np.random.default_rng(P.SEEDS["inj_select"])
    inj_cpis = [(r, int(k)) for r in sorted(assess) for k in sorted(rng.choice(assess[r], n_inj_per, replace=False))]
    inj = _pmap(inj_job, [(src, r, k, ech, lv, migrate) for r, k in inj_cpis], workers)
    # A9(b) sweep
    rs = np.random.default_rng(P.SEEDS["a9_sweep"])
    sw_cpis = [inj_cpis[i] for i in sorted(rs.choice(len(inj_cpis), min(n_sweep, len(inj_cpis)), replace=False))]
    sw = _pmap(sweep_job, [(src, r, k, float(v)) for r, k in sw_cpis for v in sweep], workers)
    # A4 synthetic scenes
    from .xdop_eval import h4_job
    ra = np.random.default_rng(P.SEEDS["a4"])
    a4j = [(kind, int(sd), P.Z_X) for kind in P.A4_SCENES for sd in ra.integers(10_000, 2 ** 31, a4_seeds)]
    a4r = _pmap(h4_job, a4j, workers)
    crit = {}
    # A1
    crit["A1"] = {"n": len(inj), "rel_max": max(x["repro"]["rel_max"] for x in inj),
                  "pass": all(x["repro"]["pass"] for x in inj)}
    # A2
    ex_x = sum(m["max_pos_x"] >= P.Z_X for m in a2m)
    crit["A2"] = {"maps": len(a2m), "pairing": a2info, "x100_exceed": int(ex_x),
                  "f50_exceed_zf": int(sum(m["max_pos_f"] >= P.Z_F for m in a2m)),
                  "evaluable": bool(a2info["feasible"] and len(a2m) == a2_total),
                  "pass": bool(a2info["feasible"] and len(a2m) == a2_total and ex_x <= P.A2_MAX)}
    # A3 (noise maps recorded at calibration)
    nm = cal_rec["noise_maps"]
    xe = np.array([m["max_pos_x"] >= P.Z_X for m in nm])
    fe = np.array([m["max_pos_f"] >= P.Z_F for m in nm])
    crit["A3"] = a3(xe, fe, n_noise_check)
    # A4
    nd = sum(1 for r in a4r if r["summary"][DISTINCT] > 0)
    a4cap = [(r["kind"], r["seed"]) for r in a4r if sum(r["summary"].get(lb, 0) for lb in D.LABELS) >= FEATURE_CAP]
    crit["A4"] = {"maps": len(a4r), "maps_with_distinct": nd, "capped_maps": a4cap, "evaluable": not a4cap,
                  "pass": bool(nd <= P.A4_MAX and not a4cap)}
    # A5
    ass = [r for r in real if r["assessable"]]
    mx = np.array([r["mirror_distinct_x"] > 0 for r in ass])
    mf = np.array([r["mirror_distinct_f"] > 0 for r in ass])
    mc5 = S.mcnemar(int(np.sum(mx & ~mf)), int(np.sum(mf & ~mx)))
    a5cap = [(r["rid"], r["k0"]) for r in ass if r.get("cap_mx") or r.get("cap_mf")]
    crit["A5"] = {"cpis": len(ass), "x100_frac": float(mx.mean()) if len(ass) else None,
                  "f50_frac": float(mf.mean()) if len(ass) else None, "mcnemar": mc5, "capped_maps": a5cap,
                  "evaluable": bool(len(ass) > 0 and not a5cap),
                  "pass": bool(len(ass) > 0 and not a5cap and mx.mean() <= P.A5_MAX_FRAC and mc5["two_sided"] >= 0.05)}
    # A6 / A7 (x100 decisive; f50 reported)
    Zx = np.stack([x["zx"] for x in inj]).astype(float)
    Zf = np.stack([x["zf"] for x in inj]).astype(float)
    pos = np.stack([x["pos"] for x in inj]).astype(float)
    Cx, Cf = censor(Zx, lv), S.crossing(Zf, lv, 10 * np.log10(P.Z_F))
    groups = _groups(inj)
    delays = tuple(sorted({t for g, t, _ in ech if g == "inner"}))
    r67 = a6_a7(Cx, ech, groups, delays)
    loc = localisation(Zx, pos, Cx, ech, lv)
    r67["A6"]["iv"] = loc
    edge = [(r["rid"], t, f) for r in real for t, f in r["distinct_x"] if abs(f) > XD.FMAX - 2.0 / P.T_S]
    capx = [(r["rid"], r["k0"]) for r in real if r.get("cap_x")]
    r67["A7"]["ii"] = {"distinct_in_edge_guard": len(edge), "capped_maps": capx, "evaluable": not capx,
                       "pass": not edge and not capx}
    crit["A6"] = dict(r67["A6"], **{"pass": all(r67["A6"][k]["pass"] for k in ("i", "ii", "iii", "iv"))})
    crit["A7"] = dict(r67["A7"], **{"pass": all(r67["A7"][k]["pass"] for k in ("i", "ii", "iii"))})
    f50_rep = a6_a7(Cf, ech, groups, delays)
    gate_mismatch = [(r["rid"], r["k0"]) for r in real if r["assessable"] != (r["k0"] in set(assess[r["rid"]]))]
    # A8
    crit.update(a8(real, cal_rec["reference_rates"], cal_capped=[tuple(m["s"]) for m in
                                                                 cal_rec.get("reference_rates_capped_maps", []) if m["x"]]))
    # A9
    cfo = np.array([x["cfo_res_hz"] for x in inj])
    strat = np.abs(cfo) * P.T_S
    low = np.where(strat < P.A9_STRATA[0])[0]
    a9 = {"strata": {"lt_0.012": int(np.sum(strat < P.A9_STRATA[0])),
                     "0.012_0.05": int(np.sum((strat >= P.A9_STRATA[0]) & (strat <= P.A9_STRATA[1]))),
                     "gt_0.05": int(np.sum(strat > P.A9_STRATA[1]))}}
    if len(low) >= min_low:
        sub = [np.array([j for j, i in enumerate(low) if i in set(g)]) for g in groups]
        sub = [g for g in sub if len(g)]
        r_low = a6_a7(Cx[low], ech, sub, delays)
        same = (r_low["A6"]["i"]["pass"] == r67["A6"]["i"]["pass"]) and (r_low["A7"]["i"]["pass"] == r67["A7"]["i"]["pass"])
        a9["stratum_low"] = {"n": int(len(low)), "A6_i_pass": r_low["A6"]["i"]["pass"], "A7_i_pass": r_low["A7"]["i"]["pass"]}
        a9["must_hold_1"] = bool(same)
    else:
        a9["stratum_low"] = {"n": int(len(low)), "why": f"fewer than {min_low} CPIs"}
        a9["must_hold_1"] = False
    base = {(x["rid"], x["k0"]): x["sup_x"] for x in sw if x["v"] == 0.0}
    agree = all(abs(x["sup_x"] - x["sup_f"]) <= P.A9_AGREE_DB for x in sw)
    sinc_dev = []
    for x in sw:
        S0 = base[(x["rid"], x["k0"])]
        pred = -10 * np.log10(10 ** (-S0 / 10) + 1 - np.sinc(x["v"] * P.T_S) ** 2)
        sinc_dev.append(abs(x["sup_x"] - pred))
    extra = [x for x in sw if x["gate_pass"] and x["distinct_x"] > 0 and x["distinct_f"] == 0]
    swcap = [(x["rid"], x["k0"], x["v"]) for x in sw if x.get("cap")]
    a9["sweep"] = {"cases": len(sw), "max_abs_x_minus_f_db": max(abs(x["sup_x"] - x["sup_f"]) for x in sw),
                   "max_abs_sinc2_dev_db": float(max(sinc_dev)), "x100_only_distinct_gate_pass": len(extra),
                   "capped_maps": swcap}
    a9["must_hold_2"] = bool(agree and max(sinc_dev) <= P.A9_SINC_DB and not extra and not swcap)
    if migrate:
        Zm = np.stack([x["zm"] for x in inj]).astype(float)
        a9["migration_reported"] = a6_a7(censor(Zm, lv), ech, groups, delays)
    crit["A9"] = a9
    crit["A9"]["pass"] = bool(a9["must_hold_1"] and a9["must_hold_2"])
    prereq_ok = yield_rec["status"].startswith("OK") and cal_rec["prerequisites_pass"]
    outcome = decide(crit, prereq_ok, yield_rec["status"] if not yield_rec["status"].startswith("OK") else cal_rec["outcome"])
    rec = {"stage": "validate", "sessions": plan_val, "verified": ver, "registered_defaults": bool(defaults),
           "criteria": crit, "f50_reported": f50_rep, "gate_consistency": {"yield_vs_map_gate_mismatches": gate_mismatch},
           "feature_cap": {"cap": FEATURE_CAP, "validation_maps": [(r["rid"], r["k0"], [k for k in ("cap_x", "cap_f", "cap_mx",
                                                                                           "cap_mf") if r.get(k)])
                                                                  for r in real if any(r.get(k) for k in ("cap_x", "cap_f",
                                                                                                         "cap_mx", "cap_mf"))]},
           "capture_log": CAP.capture_log(CAP.load_ledger(ledger_state_dir)) if ledger_state_dir else None,
           "unseal_marker": mpath,
           "outcome": outcome, "result_005b": P.RESULT_005B,
           "n_real_cpis": len(real), "n_injection_cpis": len(inj), "seconds": round(time.time() - t0)}
    np.savez_compressed(os.path.join(out, "injection.npz"), Zx=Zx, Zf=Zf, pos=pos, Cx=Cx, Cf=Cf,
                        levels=lv, k0=np.array([x["k0"] for x in inj]))
    return rec, save("confirmatory.json", rec, out)


# ===================================================================== CLI
def _plan():
    led = CAP.load_ledger()
    plan, probs = session_plan(led)
    for p in probs:
        print("  refused:", p)
    return plan


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m deltabox.research.xdop_v02_analysis")
    ap.add_argument("stage", choices=["manifest", "lockdown", "assignment", "yield", "calibrate", "validate"])
    ap.add_argument("--unseal", action="store_true")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--rewrite", action="store_true", help="manifest: regenerate an UNCOMMITTED manifest")
    a = ap.parse_args(argv)
    if a.stage == "lockdown":
        lk = lockdown()
        print("calibrate / validate on real data: " + ("UNLOCKED" if not lk else "LOCKED"))
        for p in lk:
            print("  -", p)
        return 0 if not lk else 1
    if a.stage == "manifest":
        if os.path.exists(MANIFEST_PATH) and a.rewrite:
            import subprocess
            rel = os.path.relpath(MANIFEST_PATH, ROOT)
            if subprocess.run(["git", "ls-files", "--error-unmatch", rel], cwd=ROOT, capture_output=True).returncode == 0:
                print("REFUSED: the manifest is committed (approved); a new manifest needs a new, versioned file")
                return 2
        elif os.path.exists(MANIFEST_PATH):
            ok, probs = verify_manifest()
            print(f"manifest exists ({MANIFEST_PATH}); matches current code: {ok}")
            for p in probs:
                print("  -", p)
            return 0 if ok else 1
        rec = build_manifest()
        with open(MANIFEST_PATH, "w", newline="\n") as f:
            json.dump(rec, f, indent=1, sort_keys=True)
            f.write("\n")
        print(f"wrote {MANIFEST_PATH}: {len(rec['files'])} files, manifest_sha256 {rec['manifest_sha256']}")
        return 0
    ok, sha = P.verify_protocol()
    if not ok:
        print(f"REFUSED: protocol text on disk differs from the registered version ({sha})")
        return 2
    if a.stage == "assignment":
        print(f"protocol sha256 {sha} (registered), index {P.assignment_index()}")
        for s, r in P.roles().items():
            print(f"  {s} day {P.DAY_OF_SLOT[s]} {r}")
        return 0
    plan = _plan()
    src = RawSource()
    if a.stage == "yield":
        rec, path = stage_yield(src, plan, a.workers)
        print(rec["status"], path)
        return 0
    yr = load("yield.json")
    if yr is None or not yr["status"].startswith("OK"):
        print("REFUSED: yield rule not satisfied:", None if yr is None else yr["status"])
        return 2
    use = effective_sessions(plan, yr["status"], yr["failing"])
    if a.stage == "calibrate":
        rec, path = stage_calibrate(src, {s: v for s, v in use.items() if v["role"] == "calibration"}, yr, a.workers)
        print(rec["outcome"], path)
        return 0
    rec, path = stage_validate(src, {s: v for s, v in use.items() if v["role"] == "validation"}, yr, load("calibration.json"),
                               unseal=a.unseal, workers=a.workers, ledger_state_dir=CAP.STATE_DIR)
    print(rec["outcome"], path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
