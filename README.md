# Shelly Pro 3EM Emulator

[![CI](https://github.com/bvweerd/shelly_em3pro_emulator/actions/workflows/ci.yml/badge.svg)](https://github.com/bvweerd/shelly_em3pro_emulator/actions/workflows/ci.yml)
[![Release](https://github.com/bvweerd/shelly_em3pro_emulator/actions/workflows/release.yml/badge.svg)](https://github.com/bvweerd/shelly_em3pro_emulator/actions/workflows/release.yml)

Lets a home battery (Marstek Venus, Jupiter, B2500) read your smart meter without
extra hardware. It reads the DSMR sensors in Home Assistant and presents them as
a Shelly Pro 3EM energy meter over UDP, HTTP/WebSocket, Modbus TCP and mDNS.
Runs as a Home Assistant add-on or a Docker container.

## Install

### Home Assistant add-on

1. **Settings → Add-ons → ⋮ → Repositories**: add
   `https://github.com/bvweerd/shelly_em3pro_emulator`.
2. Install **Shelly Pro 3EM Emulator** and start it. The connection to Home
   Assistant is automatic and the options explain themselves.
3. If the battery does not find the emulator, set `mdns_host` to the LAN address
   of the Home Assistant machine.

### Docker

```bash
mkdir shelly-emulator && cd shelly-emulator
base=https://raw.githubusercontent.com/bvweerd/shelly_em3pro_emulator/main
curl -o docker-compose.yml $base/docker-compose.example.yml
curl -o config.yaml $base/config.example.yaml
# Set homeassistant.url and homeassistant.token in config.yaml
docker compose up -d
```

- Create the token in your Home Assistant profile, under *Long-lived access
  tokens*. Use an administrator: only then can the emulator see that a meter
  still reports when its value does not change (see [Safety](#safety)).
- Keep `network_mode: host`; UDP broadcasts do not reach a bridged container.
- The container runs as user 1000, which must be able to read `config.yaml`
  (`sudo chown 1000 config.yaml`), or set `user:` in the compose file. Versions
  up to 2.1.1 ran as root.

Without Docker (Python 3.12 or newer):
`pip install -r requirements.txt && python -m src.main -c config.yaml`.

### Battery

In the Marstek app, choose **Shelly Pro 3EM** as energy meter, enter the address
of the emulator if it is not found, and set the battery to *Self-Adaptation*.

| Marstek firmware | UDP port |
|---|---|
| Venus, Jupiter, B2500 up to v224 | 1010 |
| B2500 from v226 | 2220 |
| Unicast after discovery | 22222 |

## Configuration

[`config.example.yaml`](config.example.yaml) lists every option.

**Auto-discovery** (`dsmr.auto_discover`, default) recognises the names of the
Home Assistant DSMR integration in English, Dutch and French, and some other common
names. In another language, fill in the sensors yourself. The
log shows which sensors were chosen: check them once, above all that the *return*
sensors are there if you have solar panels.

**Manual entities**: fill in `three_phase` or `single_phase`. They go before the
discovered ones; set `auto_discover` to `false` to use nothing else. Give both `power` and `power_returned`, unless `power` is a net
value that goes negative on export.

Units (W/kW/MW, Wh/kWh/MWh) are converted. What the meter does not supply is
filled in: 230 V, 50 Hz, a missing current from the power, and the energy total
from the two tariffs. Apparent power and power factor are calculated.

### Power spoofing

For testing: while `spoof.enable_sensor` is `on`, the emulator reports the value
of `spoof.power_entity` in W (positive is consumption, negative is export),
divided over three phases. Energy counters accumulate along and return to the
real values afterwards. Any entity with state `on` works as the switch, such as
an `input_boolean`.

> **Warning:** the battery acts on the spoofed value as if it were real.

## Safety

Batteries regulate on this output, so the emulator never repeats an old value as
if it were current. The reading is dropped when a configured power sensor is
unavailable, when a value is impossible, or when the meter has not reported for
`max_data_age` seconds (default 60). Then:

| Interface | Without a current reading |
|---|---|
| UDP | no answer, like a meter that is offline |
| HTTP, WebSocket | `null` measurements with the error `power_meter_failure`; the energy counters keep their last value |
| Modbus | exception 4 (device failure) for the meter registers |

What a battery does without a meter is up to its firmware; this was not tested on
real batteries. If the token is not from an administrator, a value that does not
change is trusted for 5 minutes at least.

The protocols have no authentication, just like a real Shelly with default
settings: anyone on your network can read the meter values. Do not forward the
ports to the internet. UDP only answers private addresses, at most 20 times per
second per client.

## Protocols

| Protocol | Port | Contents |
|---|---|---|
| UDP JSON-RPC | 1010, 2220, 22222 | `EM.GetStatus`, `EM1.GetStatus`, `EM.GetCTTypes`, `Shelly.GetDeviceInfo` |
| HTTP, WebSocket | 8812 in the example and the add-on | `/shelly`, `/rpc`, `/rpc/<method>`; `Shelly.ListMethods` lists the methods |
| Modbus TCP | 502 | [EM](https://shelly-api-docs.shelly.cloud/gen2/ComponentsAndServices/EM/) and [EMData](https://shelly-api-docs.shelly.cloud/gen2/ComponentsAndServices/EMData/) registers, read-only |
| mDNS | 5353 | `_shelly._tcp`, `_http._tcp` |

Positive power is consumption, negative is export.

Modbus registers are available in two layouts:

- the documented number minus 30000 (total power: 1013), low word first, as on a
  real device according to a third-party client;
- the documented number itself (31013), high word first, as in earlier versions
  of the emulator.

### Shelly integration of Home Assistant

> **Warning:** for testing only. The emulator gets its data from Home Assistant,
> so adding it there makes a loop.

Add it by hand with its address and HTTP port: discovery by Home Assistant
[always tries port 80](https://github.com/home-assistant/core/blob/dev/homeassistant/components/shelly/config_flow.py).

## Compatibility

| Meter | Country | Status |
|---|---|---|
| DSMR 5.0 | NL | Tested with Home Assistant as the client |
| DSMR 4.2 | NL | Expected to work |
| DSMR 4.0 | BE, LU | Partial: other entity names, manual entities may be needed |
| DSMR 2.2 to 3.0 | NL | Unknown |

No combination with a Marstek battery has been recorded yet. Please report yours
in an issue.

## Troubleshooting

| Problem | Check |
|---|---|
| A server does not start | Is its port free? The log names it; the emulator retries every minute. |
| Battery does not find the emulator | `mdns_host` (`servers.mdns.host` in YAML) set to the LAN address; same subnet; host network mode; firewall for the UDP ports; Bluetooth to the battery disconnected during setup. |
| No meter data | The log gives the reason. Test the token: `curl -H "Authorization: Bearer TOKEN" http://HA_IP:8123/api/` |
| Wrong or missing sensors | Compare the log with *Developer tools → States*; use manual entities. |

`python tools/validate_emulator.py --host 192.168.1.100` checks the Modbus and
UDP answers of a running emulator; see `--help`.

## Development

```bash
pip install -r requirements-dev.txt
pre-commit install
pytest
pre-commit run --all-files
```

Pull requests go to `dev`, with
[Conventional Commits](https://www.conventionalcommits.org/) titles.

To release: set the new version in `src/__init__.py` and `addon/config.yaml` on
`dev` (Home Assistant offers the add-on version that the default branch names),
then push a tag `v1.2.3`. The release workflow tests, builds the images
`ghcr.io/bvweerd/shelly_em3pro_emulator` (tags `1.2.3`, `1.2`, `1`, `latest`) and
`…-addon` (`1.2.3`, `latest`), and makes the GitHub release.

## License

[MIT](LICENSE)
