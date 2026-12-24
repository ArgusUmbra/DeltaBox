# Hardware, limitations and troubleshooting

## Tested hardware

| Part | Tested | Not tested |
|---|---|---|
| Phone | Pixel 8 Pro | Every other phone. The app requires Android 10 or later and 64-bit ARM. |
| Receivers | Two RTL-SDR Blog V3 (R820T2) | RTL-SDR Blog V4, other RTL2832U receivers, more than two receivers |
| Storage | USB drive (exFAT) through Android's folder picker | microSD cards |
| Audio | USB headphones, phone speaker | Bluetooth, which adds delay |

Use an externally powered USB hub. The phone should not power both receivers.

## Receivers with the same serial number

Many RTL-SDR receivers ship with the serial `00000001`. DeltaBox uses serials to remember which receiver is RX-A and which is RX-B, and won't confirm the roles if they match.

To change one, connect **only that receiver** to a computer and use `rtl_eeprom` from the rtl-sdr tools:

```sh
rtl_eeprom -s SDR002
```

Unplug it and plug it back in afterwards. This permanently writes to the receiver's EEPROM, so follow the tool's prompts carefully. DeltaBox itself never writes to a receiver's EEPROM.

## Known limitations

**Radio and timing**
- The receivers have independent clocks. There is no phase coherence or sample-level alignment.
- RTL-SDR streams carry no sequence numbers. Matching byte counts don't prove that no samples were lost.
- Level differences between receivers include antenna, gain, cable, oscillator and USB effects. They don't show direction.
- On long runs, USB data has sometimes arrived more than 30 ms late. The cause is unknown.
- 200 ms is the only dwell time validated on hardware. Shorter and longer dwells are provisional.

**App**
- Opening a one-hour baseline's audio history takes about 8 seconds, with no progress display.
- The READY badge can be out of date after a drive is unplugged. Tap **Verify storage** before starting.
- Some storage errors show a technical name such as `IllegalStateException`. Reconnect the drive and verify again.

**Not verified on hardware**
- Starting VPR with a long baseline.
- START being refused while the drive is disconnected.
- Removing the drive while history is loading.
- Continuous baselines up to the 120-minute limit.

**Interpretation**
- The voice classifier is a simple rule set. Broadcast speech triggers it constantly.
- VPR candidates are items to review, not identifications.

## Troubleshooting

| Problem | Try |
|---|---|
| Build says a third-party source is missing, or a checkout is at the wrong commit | Repeat the library steps in the [README](../README.md) exactly |
| Receivers don't appear | Check hub power, reconnect the hub, and allow USB access for each receiver |
| Receiver roles can't be confirmed | The serials probably match. See above. |
| Storage is refused | Choose a folder on a removable drive, free up space, then tap **Verify storage** |
| VPR won't start | Make and activate a new baseline. It must be under 24 hours old and use the same settings and setup label. |
| A channel sounds silent or distorted | Try another gain. One gain setting rarely suits the whole band. |
