# Changelog

## Unreleased

- An old meter reading is no longer repeated as if it were current. Without a
  current reading the emulator behaves like a meter that is offline; the option
  `max_data_age` sets the limit (default 60 seconds).
- A configured power sensor that is unavailable makes the reading invalid; it used
  to count as 0 W.
- Auto-discovery chooses more carefully. Check the chosen sensors in the log after
  the update.
- New option `single_phase_power_returned` for solar export on one phase.
- The Modbus server works again.
- UDP requests from public addresses are ignored.

Earlier versions: see the
[releases](https://github.com/bvweerd/shelly_em3pro_emulator/releases).
