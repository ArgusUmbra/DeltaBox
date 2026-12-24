"""Continuous Adaptive Baseline (CAB): architectural foundation only (Phase 008C).

Provides the observation interface, the bounded non-blocking queue with explicit drop accounting, the quarantine
gate, append-only hash-chained evaluation records and the provenance boundary to an immutable BES snapshot.
Adaptive learning / automatic baseline updating is NOT implemented and is not authorised.
"""
