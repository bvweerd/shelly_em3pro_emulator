# Shelly Pro 3EM Emulator

Emulates a Shelly Pro 3EM meter from Home Assistant DSMR data, for home batteries.
Users, protocols and release steps: `README.md`.

## Commands

- Run: `python -m src.main -c config.yaml` (copy `config.example.yaml`)
- Test: `pytest`; coverage: `pytest --cov=src --cov-report=term-missing`
- Lint, format and types: `pre-commit run --all-files`

## Data flow

`DataManager` polls Home Assistant in a thread and keeps one `MeterData`; the
servers read it with `get_data()` on each request. Each server has its own thread;
the main loop restarts servers that ended, so `start()` must be repeatable.

## Invariants

Real batteries act on the output.

- Never serve an old, partial or implausible reading as current. Check
  `MeterData.is_usable`; without a usable reading UDP is silent, HTTP gives nulls
  (energy counters keep their value) and Modbus an error.
- Positive power is consumption, negative is export.
- Everything received from the network is untrusted: limit its size, never raise
  out of a server loop, log it with `repr` at debug level. Never log the token.
- There are existing users: a change in options, ports, registers or device ID
  must keep working for them or get a migration in the README. A new MAC address
  or device ID makes the battery lose its meter.
- Never commit `config.yaml` or tokens.

## Conventions

- Must run on Python 3.12 and newer; the images use 3.15.
- Logging: `from ..config import get_logger` (structlog).
- A new option goes in `src/config/settings.py` (YAML and add-on),
  `config.example.yaml`, `addon/config.yaml` and `addon/translations/en.yaml`.
- The version is in `src/__init__.py` and `addon/config.yaml`; only change it for
  a release.
- Pull requests go to `dev`.

When compacting, keep the modified files, test errors, version and branch.
