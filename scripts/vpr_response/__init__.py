"""011A-M1: offline response dossier for DeltaBox VPR sessions (read-only on sealed evidence).

Modules: schemas (versioned formats), evidence (seal-verified read-only session access), select (interval ->
contributing slots and fragments), availability (per fragment / per question evidence availability), fmref (Python
port of the app's FmDemod), validate_demod (port vs recorded RX-A audio), rxb_audio (RX-B audio re-derived from IQ),
similarity (RX-A vs RX-B fragment comparison with mismatched-fragment controls), dossier (sealed response dossier).
Nothing here writes into a session folder; every output is created exclusively in a separate analysis folder."""
