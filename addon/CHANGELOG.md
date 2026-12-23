# Changelog

## Unreleased

- An old meter reading is no longer repeated as if it were current. Without a
  current reading the emulator behaves like a meter that is offline; the option
  `max_data_age` sets the limit (default 60 seconds).
- A configured power sensor that is unavailable makes the reading invalid; it used
  to count as 0 W.
- **Changed behaviour:** a sensor that you fill in now goes before the one that
  auto-discovery finds, also while `auto_discover` is on. It used to be a fallback
  only. Clear the sensor fields that you no longer want to use. If you fill in only
  the power sensor, it counts as net power: no discovered return is added to it.
- Auto-discovery knows the Dutch and French names of the DSMR integration, such as
  `energieverbruik` and `energieproductie`, and no longer takes production for
  consumption. The log says so when no sensor for returned power was found.
- Auto-discovery chooses more carefully. Check the chosen sensors in the log after
  the update.
- New option `single_phase_power_returned` for solar export on one phase.
- The Modbus server works again.
- UDP requests from public addresses are ignored.

Earlier versions: see the
[releases](https://github.com/bvweerd/shelly_em3pro_emulator/releases).
