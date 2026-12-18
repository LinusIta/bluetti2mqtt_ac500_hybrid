# AC500 Hybrid Secure — technical preview 0.1.0-beta14

Independent add-on. The existing `bluetti2mqtt_ac500_hybrid` is untouched and does not require a Bluetti license.

## Changes in 0.1.0-beta14 (2026-12-18)

- Restore AC input voltage and frequency, AC output mode, DC output power, internal AC voltage and frequency, the PV1 current alias, and split-phase state using the original MQTT state topics.
- BLE register 80 is now the sole publisher of AC input frequency; a real zero is published during a blackout rather than retaining the previous TCP value.
- Group contiguous FC03 reads into blocks of at most three registers: 33 registers in 18 requests (beta13: 25 registers in 21 requests).
- Hardware test on an AC500 during a grid outage: voltage and frequency at zero, inverter output mode, coherent internal voltage/frequency, complete 33-register polls before and after encrypted session renewal. This is a short test, not long-term validation.
- No changes to the encrypted transport, write policy, or B300 pack scanning.

## Requirements

Linux x86-64 Bluetti encrypted Bluetooth module V1.0.0-L and your **own** authorization, obtained from Bluetti. Place these **original** files in Home Assistant `/config/bluetti_secure/`:

- `_bluetti_crypt.so`
- `bluetti_crypt.py`
- `bluetti_device_licence.csv` (rename your personal authorization CSV locally)

No binary or license is committed. On startup the original Linux library is checked against the exact tested SHA256 and copied to `/run/bluetti_secure_module`, where AC500 register map entries 3019 and 170–172 are added. The originals remain untouched. The local patch replaces mappings 6184–6185 and 6181–6182, and MUST NOT be applied to other models or library versions.

## Test procedure

The add-on is experimental. Stop the legacy add-on before starting Secure: both use the same BLE interface and MQTT topics. Configure MAC, serial, Modbus host and MQTT settings, with `allow_writes: false` initially. **Do not use this as a production replacement yet.**

The source intentionally retains MQTT state prefix `bluetti/state/AC500-<serial>/` and command prefix `bluetti/command/AC500-<serial>/`.

## Tested separately on AC500

Encrypted BLE authentication; repeated FC03 queries; register 3019 FC16 change with subsequent FC03 confirmation; FC03 170 x3. Beta14 has been tested on an AC500 as described above; broad device and long-term validation are still pending.

## Known omissions

B300 pack scanning, comprehensive legacy sensor discovery and full state parity are not fully implemented in beta14. Other control writes are encryption-accepted but not hardware-validated. A missing FC16 acknowledgement is not proof of failure; read-back is required, and uncertain writes are never retried automatically.

**Never include personal authorization files or proprietary vendor binaries in public commits or issues.**
