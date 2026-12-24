"""Slot wait for the v5 acquisition engine, scheduler_v3 (Phase 009K, ALT-1).  acquisition._sleep_until (v1, pinned)
is unchanged and remains the wait of acquisition / acquisition_v2.

wait_until(t) returns at the first perf_counter reading >= t:
  1 if more than FINAL_S remains: ONE coarse time.sleep(d - FINAL_S)   (as v1's coarse phase)
  2 then: time.sleep(0) until t   (v1: repeated time.sleep(<= 0.5 ms), whose wake overshoot of about 0.6 ms typical /
    1 ms p99 on Windows produced most of the lateness tail; time.sleep(0) gives up the GIL and the CPU slice on every
    iteration without a timer wait)
Bounded: the yielding phase ends at t and never exceeds FINAL_S per slot (about 6 % of one core at 25 ms dwell when
nothing else is runnable).  It never returns before t; any lateness remains measured exactly as before (the caller's
perf_counter after the wait minus the scheduled start): no slot is relabelled and no timestamp is changed.
009K evidence (part2_lab): with the P0 thread set and recorder/monitor-like siblings, 2412-slot p99 1.21-1.40 ms
(v1) -> 0.41-0.49 ms; callback, probe, monitor, recorder and retune-margin measures unchanged; competing busy
processes' throughput -5 to -6 % under all-core saturation."""
import time

VERSION = "scheduler_v3/1"
FINAL_S = 0.0015


def wait_until(t, clock=time.perf_counter, sleep=time.sleep):
    d = t - clock()
    if d > FINAL_S:
        sleep(d - FINAL_S)
    while clock() < t:
        sleep(0)
