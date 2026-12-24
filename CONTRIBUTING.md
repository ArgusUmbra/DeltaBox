# Contributing to DeltaBox

Thank you for helping. You don't need to share any particular view of the paranormal to take part.

## Useful contributions

- **Hardware reports:** phone model, Android version, receiver model, hub, storage, and what worked or failed.
- **Bug reports:** app version, exact steps, what you expected and what happened.
- **Experiments:** your question, setup, controls and settings, and *all* results, including failures and null results.
- **Code and documentation:** small, focused changes. Open an issue first for anything large.

## Before you post anything

Session files can identify you or your location. The list of strong FM channels alone can point to a city. See [location privacy](docs/LOCATION_PRIVACY.md).

- Don't post raw IQ, full recordings, per-channel levels or `manifest.json` files publicly unless you accept that.
- Remove names, addresses, coordinates, device serials and personal file paths.
- Don't post recordings of people who haven't agreed to it.

## Code changes

1. Follow the build steps in the [README](README.md).
2. Run the tests that cover your change:

   ```powershell
   cd android; .\gradlew.bat testDebugUnitTest; cd ..
   .venv\Scripts\python -m pytest
   ```

3. Say which tests you ran, and whether you tested on real hardware. [Testing](docs/TESTING.md) covers known skips.

By contributing, you agree that your work is licensed under GPL-3.0-or-later and that you have the right to submit it. Development happens in a separate maintainer repository, so an accepted change may arrive here as part of a later update. You will be credited.

Please keep these rules:

- **Don't change acquisition timing, thresholds, sealing or file schemas as a side effect.** Propose those changes separately, with evidence. New behavior gets a new version identifier.
- **Don't edit historical results or verdicts.** Add a new, dated result instead.
- **Don't edit files under `third_party/` or `drivers/_src/`.** The build requires unmodified upstream sources.
- Mark simulated data as simulated.
- Describe what was measured. Don't present an unexplained signal as communication, or a broadcast as proof that nothing else happened.
