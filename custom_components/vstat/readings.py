"""Permanent SQLite archive for V-Stat readings."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
import os
import sqlite3
import tempfile
import threading
import time

CORE_SENSOR_ORDER = (
    "specific_gravity",
    "tilt",
    "wine_temperature",
    "battery",
    "battery_voltage",
)


def iso_to_ms(value: str | None) -> int | None:
    if not value:
        return None
    try:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)
    except (TypeError, ValueError):
        return None


class ReadingStore:
    """Append-only SQLite store for every gateway payload."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None

    @property
    def path(self) -> Path:
        return self._path

    def open(self) -> None:
        with self._lock:
            if self._conn is not None:
                return
            self._path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self._path), check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS packets (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  received_at TEXT NOT NULL,
                  node TEXT NOT NULL,
                  mac TEXT,
                  node_timestamp TEXT,
                  payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS readings (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  packet_id INTEGER NOT NULL REFERENCES packets(id) ON DELETE CASCADE,
                  ts_ms INTEGER NOT NULL,
                  ts TEXT NOT NULL,
                  node TEXT NOT NULL,
                  mac TEXT,
                  sensor TEXT NOT NULL,
                  state TEXT,
                  value REAL,
                  unit TEXT,
                  device_class TEXT,
                  state_class TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS ux_readings_node_ts_sensor
                  ON readings(node, ts_ms, sensor);
                CREATE INDEX IF NOT EXISTS ix_readings_ts ON readings(ts_ms);
                CREATE INDEX IF NOT EXISTS ix_readings_node_ts ON readings(node, ts_ms);
                """
            )
            conn.commit()
            self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def insert_payload(self, payload: dict, received_at: str) -> None:
        node = str(payload.get("node") or "unknown")
        mac = payload.get("mac") or ""
        node_timestamp = payload.get("timestamp") or received_at
        ts_ms = iso_to_ms(node_timestamp)
        if ts_ms is None:
            ts_ms = iso_to_ms(received_at) or int(time.time() * 1000)
            node_timestamp = received_at
        sensors = payload.get("sensors")
        if not isinstance(sensors, dict):
            sensors = {}

        with self._lock:
            conn = self._conn
            if conn is None:
                return
            with conn:
                cursor = conn.execute(
                    "INSERT INTO packets(received_at, node, mac, node_timestamp, payload) VALUES(?,?,?,?,?)",
                    (
                        received_at,
                        node,
                        mac,
                        str(node_timestamp),
                        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    ),
                )
                packet_id = cursor.lastrowid
                for sensor_id, meta in sensors.items():
                    if not isinstance(sensor_id, str) or not isinstance(meta, dict):
                        continue
                    state = meta.get("state")
                    state_text = None if state is None else str(state)
                    numeric = None
                    try:
                        candidate = float(state)
                        if math.isfinite(candidate):
                            numeric = candidate
                    except (TypeError, ValueError):
                        pass
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO readings(
                          packet_id, ts_ms, ts, node, mac, sensor, state, value,
                          unit, device_class, state_class
                        ) VALUES(?,?,?,?,?,?,?,?,?,?,?)
                        """,
                        (
                            packet_id,
                            ts_ms,
                            str(node_timestamp),
                            node,
                            mac,
                            sensor_id,
                            state_text,
                            numeric,
                            meta.get("unit_of_measurement"),
                            meta.get("device_class"),
                            meta.get("state_class"),
                        ),
                    )

    def recompute_specific_gravity(
        self,
        node: str,
        sg_offset: float,
        sg_scale: float,
        tilt_ref: float,
        start_ms: int | None = None,
        end_ms: int | None = None,
    ) -> int:
        if not (
            math.isfinite(sg_offset)
            and math.isfinite(sg_scale)
            and math.isfinite(tilt_ref)
        ):
            return 0
        with self._lock:
            conn = self._conn
            if conn is None:
                return 0
            def norm(value: str) -> str:
                return "".join(ch for ch in str(value).lower() if ch.isalnum())
            has_node = conn.execute(
                "SELECT 1 FROM readings WHERE node = ? LIMIT 1", (node,)
            ).fetchone()
            if has_node is None:
                target = norm(node)
                for (candidate,) in conn.execute("SELECT DISTINCT node FROM readings"):
                    if norm(candidate) == target:
                        node = candidate
                        break
                else:
                    return 0
            where = [
                "sg.node = ?",
                "t.node = sg.node",
                "sg.sensor = 'specific_gravity'",
                "t.sensor = 'tilt'",
                "t.packet_id = sg.packet_id",
            ]
            params: list = [node]
            if start_ms is not None:
                where.append("sg.ts_ms >= ?")
                params.append(start_ms)
            if end_ms is not None:
                where.append("sg.ts_ms <= ?")
                params.append(end_ms)
            rows = conn.execute(
                "SELECT sg.id, t.value FROM readings AS sg "
                "JOIN readings AS t ON t.packet_id = sg.packet_id "
                f"WHERE {' AND '.join(where)}",
                params,
            ).fetchall()
            updates = []
            for row_id, tilt in rows:
                if tilt is None or not math.isfinite(tilt):
                    continue
                sg = sg_offset + sg_scale * (tilt - tilt_ref)
                if not math.isfinite(sg):
                    continue
                updates.append((f"{sg:.4f}", sg, row_id))
            if not updates:
                return 0
            with conn:
                conn.executemany(
                    "UPDATE readings SET state = ?, value = ? WHERE id = ?",
                    updates,
                )
            return len(updates)

    def delete_readings(self, node: str, start_ms: int, end_ms: int) -> int:
        with self._lock:
            conn = self._conn
            if conn is None:
                return 0
            with conn:
                cursor = conn.execute(
                    "DELETE FROM readings WHERE node = ? AND ts_ms >= ? AND ts_ms <= ?",
                    (node, start_ms, end_ms),
                )
                deleted = cursor.rowcount
                conn.execute(
                    "DELETE FROM packets WHERE id NOT IN (SELECT DISTINCT packet_id FROM readings)"
                )
            return deleted

    def snapshot_bytes(self) -> bytes:
        with self._lock:
            conn = self._conn
            if conn is None:
                return b""
            fd, path = tempfile.mkstemp(suffix=".sqlite3", prefix="vstat-snapshot-")
            os.close(fd)
            try:
                dest = sqlite3.connect(path)
                try:
                    conn.backup(dest)
                finally:
                    dest.close()
                with open(path, "rb") as handle:
                    return handle.read()
            finally:
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def export_history(
        self,
        node: str | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
        sensors: list[str] | None = None,
    ) -> list[list[dict]]:
        where = []
        params: list = []
        if node:
            where.append("node = ?")
            params.append(node)
        if start_ms is not None:
            where.append("ts_ms >= ?")
            params.append(start_ms)
        if end_ms is not None:
            where.append("ts_ms <= ?")
            params.append(end_ms)
        if sensors:
            placeholders = ",".join("?" for _ in sensors)
            where.append(f"sensor IN ({placeholders})")
            params.extend(sensors)
        clause = f" WHERE {' AND '.join(where)}" if where else ""

        with self._lock:
            conn = self._conn
            if conn is None:
                return []
            rows = conn.execute(
                "SELECT ts_ms, ts, node, sensor, state FROM readings"
                + clause
                + " ORDER BY node ASC, sensor ASC, ts_ms ASC",
                params,
            ).fetchall()

        series: dict[str, list[dict]] = {}
        for _ts_ms, ts, row_node, sensor, state in rows:
            entity_id = f"sensor.{row_node}_{sensor}"
            item = {"state": "" if state is None else str(state), "last_changed": ts}
            if entity_id not in series:
                item["entity_id"] = entity_id
                series[entity_id] = [item]
            else:
                series[entity_id].append(item)
        return list(series.values())

    def export_csv(
        self,
        node: str | None = None,
        start_ms: int | None = None,
        end_ms: int | None = None,
        batch_lookup=None,
    ) -> str:
        where = []
        params: list = []
        if node:
            where.append("node = ?")
            params.append(node)
        if start_ms is not None:
            where.append("ts_ms >= ?")
            params.append(start_ms)
        if end_ms is not None:
            where.append("ts_ms <= ?")
            params.append(end_ms)
        clause = f" WHERE {' AND '.join(where)}" if where else ""

        with self._lock:
            conn = self._conn
            if conn is None:
                return ""
            rows = conn.execute(
                "SELECT ts_ms, node, mac, sensor, state FROM readings"
                + clause
                + " ORDER BY ts_ms ASC, node ASC, sensor ASC",
                params,
            ).fetchall()

        groups: dict[tuple[int, str, str], dict[str, str]] = {}
        sensor_names: set[str] = set(CORE_SENSOR_ORDER)
        for ts_ms, row_node, mac, sensor, state in rows:
            key = (ts_ms, row_node, mac or "")
            group = groups.setdefault(key, {})
            group[sensor] = "" if state is None else str(state)
            sensor_names.add(sensor)

        ordered_sensors = [s for s in CORE_SENSOR_ORDER if s in sensor_names]
        ordered_sensors += sorted(sensor_names - set(CORE_SENSOR_ORDER))
        header_names = {
            sensor: ("wine_temperature_f" if sensor == "wine_temperature" else sensor)
            for sensor in ordered_sensors
        }
        header = ["timestamp", "node", "mac", "batch"] + [header_names[s] for s in ordered_sensors]
        lines = [",".join(header)]

        def esc(value) -> str:
            if value is None or value == "":
                return ""
            text = str(value)
            if any(ch in text for ch in (",", '"', "\n", "\r")):
                return '"' + text.replace('"', '""') + '"'
            return text

        def csv_sensor_value(sensor: str, value: str) -> str:
            if sensor == "wine_temperature" and value != "":
                try:
                    return f"{float(value) * 9 / 5 + 32:.1f}"
                except (TypeError, ValueError):
                    return value
            return value

        for (ts_ms, row_node, mac), values in sorted(groups.items(), key=lambda item: (item[0][0], item[0][1])):
            stamp = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).isoformat()
            batch_name = ""
            if batch_lookup is not None:
                try:
                    batch_name = batch_lookup(row_node, ts_ms) or ""
                except Exception:  # noqa: BLE001
                    batch_name = ""
            row = [esc(stamp), esc(row_node), esc(mac), esc(batch_name)]
            row += [esc(csv_sensor_value(sensor, values.get(sensor, ""))) for sensor in ordered_sensors]
            lines.append(",".join(row))
        return "\n".join(lines) + ("\n" if len(lines) > 1 else "")
