<p align="center">
  <img src="logo.png" alt="V-Stat logo" width="420">
</p>

<h1 align="center">V-Stat</h1>

<p align="center">ESP-NOW floating hydrometer + ESPHome gateway for Home Assistant.</p>

## Components

- **Node** (`vstat-node.yaml`) — deep-sleep ESP32-S3 measuring tilt, wine temperature, and battery voltage, sent over encrypted ESP-NOW.
- **Gateway** (`vstat-gateway.yaml`) — always-on ESP32-C6 receiving any number of nodes and relaying readings to Home Assistant.
- **Home Assistant integration** (`custom_components/vstat`) — local-push integration that dynamically creates a device per node, with a gateway Last Update heartbeat.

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

## Development

ESPHome configuration uses `secrets.yaml` (gitignored); see `secrets.example.yaml`.
