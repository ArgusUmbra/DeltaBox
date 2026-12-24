"""Baseline Environment Scan (BES) v1: a deterministic, offline session baseline built from an existing dual capture.

Read-only on RAW; reuses the tested receiver, stream, synchronisation and frozen broadcast-explanation components
without editing them; writes one immutable, content-addressed snapshot per scan to results/processed/bes/<bes_id>/.
A BES describes measurement conditions.  It is never a detection and never evidence that nothing was present.
Run with:  python -m deltabox.bes <setup-template|scan|verify|show> ...
"""
