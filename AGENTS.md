# V-Stat — Working Notes

## Environment

- Development happens in **WSL**; the ESP32's USB connection lives on the **Windows host**.
- The **gateway is an ESP32-C6 Super Mini** (4MB flash); the **node is an
  ESP32-S3 Super Mini (HW-747)**. Both enumerate as a native **USB JTAG/serial
  debug unit** (`USB Serial Device` in `usbipd list`), not a CP210x. In WSL they
  appear as `/dev/ttyACM0` (CP210x bridges appear as `/dev/ttyUSB0`).
- Gateway currently observed on the Windows host as **busid `2-9` (COM7)**;
  always re-check with `usbipd list` since the busid can change.

## Attaching the USB port from Windows (usbipd)

The device is shared on Windows but can drop out of WSL periodically (unplug,
WSL restart, idle). Re-attach it when the `/dev/ttyACM*` / `/dev/ttyUSB*` device
is missing.

```bash
# 1. List Windows-side USB devices (find the ESP32 USB JTAG/serial debug unit, check STATE)
/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe -NoProfile -Command "usbipd list"

# 2. If STATE is "Not shared", share it first from an ADMIN PowerShell:
#    usbipd bind --busid <BUSID>
/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe -NoProfile -Command "usbipd bind --busid 2-9"

# 3. Attach to WSL
/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe -NoProfile -Command "usbipd attach --wsl --busid 2-9"

# 4. Verify it appears
ls -la /dev/ttyACM0
```

Notes:

- If the attach succeeds but nothing appears, wait a second and check
  `dmesg | tail` for the new `ttyACM0` / `ttyUSB0` device.
- After flashing, the board does a hardware reset; the port may briefly vanish —
  re-run the attach above if ESPHome reports that the port is busy or missing.
- If the board does not enter the bootloader, hold **BOOT**, tap **RESET**,
  release **BOOT**, then retry the upload.

## Flashing

Build and upload the gateway over the attached serial port:

```bash
esphome upload vstat-gateway.yaml --device /dev/ttyACM0
```

To also stream logs after uploading:

```bash
esphome run vstat-gateway.yaml --device /dev/ttyACM0
```

The hydrometer nodes are **custom PlatformIO firmware** (`firmware/node/`), not
ESPHome. They have no Wi-Fi/OTA and flash over USB only:

```bash
pio run -d firmware/node -e vstat-node-1 -t upload --upload-port /dev/ttyACM0
# or -e vstat-node-2 for Hydrometer 2
```

The build script reads `espnow_key` from the repo-root `secrets.yaml` and generates
the ignored `firmware/node/include/secrets.h`. If the board deep-sleeps and drops
off USB, hold BOOT while plugging in (or BOOT + RESET) to stay in the bootloader.

## Configuration Notes

- Node firmware samples LSM6DS3 (low-power mode, then powers it down), DS18B20, and
  battery, sends one encrypted ESP-NOW packet in the gateway's packet_transport
  format, and deep-sleeps for 600s.
- Pump/entry: node `NODE_NAME` comes from the PlatformIO env (`vstat-node-1`, `vstat-node-2`).
- The gateway auto-learns the node's MAC over ESP-NOW (`auto_add_peer: true`).
- ESP-NOW requires both boards on the same 2.4 GHz channel; pin the AP to channel 6.
- SG calibration (`sg_offset`, `sg_scale`, `tilt_ref`) is now dynamic per hydrometer
  in Home Assistant via `number.v_stat_node_X_*` entities; no reflash needed.
- `secrets.yaml` is gitignored; see `secrets.example.yaml` for the required keys.
