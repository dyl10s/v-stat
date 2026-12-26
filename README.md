<p align="center">
  <img src="logo.png" alt="V-Stat logo" width="420">
</p>

<h1 align="center">V-Stat</h1>

<p align="center">ESP-NOW floating hydrometer + ESPHome gateway for Home Assistant.</p>

## Components

- **Node** (`firmware/node/`) — custom PlatformIO C++ firmware for the offline ESP32-S3 edge hydrometer: samples tilt, wine temperature, and battery, sends one encrypted ESP-NOW packet, powers down the IMU, and deep-sleeps for ~10 minutes.
- **Gateway** (`vstat-gateway.yaml`) — always-on ESP32-C6 ESPHome device receiving any number of nodes and relaying readings to Home Assistant.
- **Home Assistant integration** (`custom_components/vstat`) — local-push integration that dynamically creates a device per node, with a gateway Last Update heartbeat.

## Flash a hydrometer node

```bash
# Build + flash Hydrometer 1 (or use -e vstat-node-2)
pio run -d firmware/node -e vstat-node-1 -t upload --upload-port /dev/ttyACM0
```

`firmware/node` reads `espnow_key` from the repo-root `secrets.yaml` at build time and generates the ignored `include/secrets.h`. Nodes have no Wi-Fi/OTA; enter the bootloader by holding BOOT while plugging in (or BOOT + RESET).

## Install the integration

### HACS

1. HACS → Integrations → ⋮ → **Custom repositories**
2. Add `https://github.com/dyl10s/v-stat` as type **Integration**
3. Install **V-Stat** and restart Home Assistant
4. Settings → Devices & Services → **Add Integration** → **V-Stat**

The gateway is configured automatically over the local network. If it is on a new Wi-Fi network, join its fallback AP `V-Stat Gateway Fallback` and use the captive portal to provision Wi-Fi.

After setup, create a dashboard for the V-Stat web UI:

1. Settings → Dashboards → **Add Dashboard** → **New dashboard from scratch**
2. Title: `V-Stat`, URL: `vstat`, show in sidebar
3. Edit dashboard → ⋮ → **Raw configuration editor** → paste the contents of [`docs/vstat-dashboard.yaml`](docs/vstat-dashboard.yaml) → Save
4. Optionally set **V-Stat** as a user's default dashboard in Profile → Preferences

The V-Stat web UI includes the live fermentation dashboard and a **Setup & Calibration** tab.

### Manual

Copy `custom_components/vstat` into your Home Assistant `config/custom_components/` directory and restart.

## Battery life testing

Two identical nodes ran overnight in tap water for the **Night Test** batches at
the 10 s report interval to measure actual battery drain. Readings were sampled
roughly every 10 s (median 10.0 s) and stored via the gateway.

| Node | Test window (UTC) | Battery start | Battery end | Drop | Drain rate | Samples |
| --- | --- | --- | --- | --- | --- | --- |
| `vstat-node-1` | 2026-12-23 05:00:31 → 14:15:41 (9h15m) | 4.02 V / 80% | 3.99 V / 76% | 30 mV / 4% | -3.0 mV/h / -0.43%/h | 3195 |
| `vstat-node-2` | 2026-12-23 04:53:45 → 14:15:39 (9h22m) | 3.96 V / 71% | 3.94 V / 68% | 20 mV / 3% | -2.0 mV/h / -0.31%/h | 3234 |

Projected runtime to the firmware's 0% point (3.60 V), assuming wake-dominated
energy use:

| Node | 10 s | 300 s (5 min) | 600 s (10 min) |
| --- | --- | --- | --- |
| `vstat-node-1` | ~5.5–7.5 days (~6 days) | ~5.5–7.5 months | ~11–15 months |
| `vstat-node-2` | ~7–9 days (~8 days) | ~7–9 months | ~14–18 months |

Notes:

- Battery percentages come from the firmware curve in `firmware/node/src/main.cpp`
  (3.60 V = 0%, 4.20 V = 100%); voltage telemetry is rounded to 0.01 V and
  battery to 1%, so these estimates are rough (~±30–50%).
- Scaling assumes most energy is spent per wake/transmit; deep-sleep current,
  self-discharge, and cell aging set a floor, so longer intervals eventually
  yield diminishing returns.
- **300 s** is a good default for fermentation monitoring (~6–9 months); **600 s**
  targets roughly a year or more. Reducing wake overhead (I²C scan and the
  250 ms config-listen window in `firmware/node/src/main.cpp`) would extend
  runtime further.

## Development

ESPHome configuration uses `secrets.yaml` (gitignored); see `secrets.example.yaml`.
