"""Hybrid sweep v5: continuous-session engine (Phase 008Y).  SOFTWARE AND SIMULATION ONLY so far: the only data
sources are simulated USB streams (synthetic or tiled from immutable recorded IQ); no receiver is opened.

Four processes (design: results/processed/phase6_task008x_sustained_sim_architecture/part4_v5_design):
  acquisition (P0, acquisition.py)  owns the (simulated) receivers; USB callbacks copy into shared-memory rings;
                                    the engine schedules 25 ms slots continuously across cycles
  recorder    (P1, recorder.py)     drains the rings into checksummed segment files and an fsync'd journal
  monitor     (P2, monitor.py)      provisional live measurements per window, bounded loss certification,
                                    optional reclaimable extract spool
  supervisor  (P3, supervisor.py)   storage preflight, heartbeats, restarts, ordered / forced shutdown, clock anchors
Post-run: reconcile.py (verified reconciliation and accounting), recover.py (crash recovery of a session directory).
v4 (hybrid_v4, spool_v4, live_monitor_v4, loss_bounded) and every earlier engine are unchanged and still used where
named (loss_bounded, spool_v3.slot_ranges, live_monitor.classify_live, obs_stream.measure_fast, tuning)."""

VERSION = "v5/0.1"
RUN_SCHEMA = "deltabox.sweep.run/3"
LIVE_SCHEMA = "deltabox.sweep.live_obs/2"
