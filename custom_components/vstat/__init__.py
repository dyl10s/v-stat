"""V-Stat gateway integration."""

from __future__ import annotations

import asyncio
import logging
import math
import socket
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse

import voluptuous as vol
from aiohttp import web
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser

from homeassistant.components import http, webhook, zeroconf as ha_zeroconf
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .batches import BatchManager
from .const import (
    CONF_WEBHOOK_ID,
    DOMAIN,
    RUNTIME_ADD_ENTITIES,
    RUNTIME_ADD_NUMBERS,
    RUNTIME_CALIBRATION,
    RUNTIME_ENTITIES,
    RUNTIME_GATEWAY_ENTITY,
    RUNTIME_NODE_VALUES,
    RUNTIME_NUMBERS,
    RUNTIME_WEBHOOK_ID,
)
from .number import VStatNumber
from .readings import ReadingStore, iso_to_ms
from .sensor import VStatGatewayHeartbeatSensor, VStatSensor, friendly_node_name, slugify

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "number"]

WEBHOOK_NAME = "V-Stat Gateway"
UDP_CONFIG_PORT = 39711
UDP_BROADCAST_INTERVAL = timedelta(seconds=10)
VSTAT_MDNS_TYPE = "_vstat._tcp.local."
RUNTIME_UNSUB_BROADCAST = "unsub_broadcast"
RUNTIME_GATEWAY_HOSTS = "gateway_hosts"
RUNTIME_ZC_BROWSER = "zc_browser"

BASE_DIR = Path(__file__).parent
WEB_DIR = BASE_DIR / "web"
BRAND_DIR = BASE_DIR / "brand"
WEB_INDEX_HTML = (WEB_DIR / "index.html").read_text(encoding="utf-8")
ICON_PNG = (BRAND_DIR / "icon.png").read_bytes()


class VStatWebView(http.HomeAssistantView):
    url = "/api/vstat/web"
    name = "api:vstat:web"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        return web.Response(
            text=WEB_INDEX_HTML,
            content_type="text/html",
            headers={"Cache-Control": "no-store"},
        )


class VStatIconView(http.HomeAssistantView):
    url = "/api/vstat/icon.png"
    name = "api:vstat:icon"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        return web.Response(body=ICON_PNG, content_type="image/png")


class VStatBatchesView(http.HomeAssistantView):
    url = "/api/vstat/batches"
    name = "api:vstat:batches"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        manager = self._hass.data.get(DOMAIN, {}).get("_batch_manager")
        return web.json_response(manager.snapshot() if manager else {"nodes": {}})


class VStatDatabaseView(http.HomeAssistantView):
    url = "/api/vstat/database.sqlite3"
    name = "api:vstat:database"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        store: ReadingStore | None = self._hass.data.get(DOMAIN, {}).get("_reading_store")
        if store is None:
            return web.Response(status=503, text="reading store unavailable")
        data = await self._hass.async_add_executor_job(store.snapshot_bytes)
        return web.Response(
            body=data,
            content_type="application/x-sqlite3",
            headers={"Content-Disposition": 'attachment; filename="vstat.sqlite3"'},
        )


class VStatReadingsJsonView(http.HomeAssistantView):
    url = "/api/vstat/readings.json"
    name = "api:vstat:readings_json"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        store: ReadingStore | None = self._hass.data.get(DOMAIN, {}).get("_reading_store")
        if store is None:
            return web.json_response({"series": []}, status=503)
        node = request.query.get("node") or None
        start_ms = iso_to_ms(request.query.get("start"))
        end_ms = iso_to_ms(request.query.get("end"))
        sensors_raw = request.query.get("sensors")
        sensors = [s for s in sensors_raw.split(",") if s] if sensors_raw else None
        series = await self._hass.async_add_executor_job(
            store.export_history, node, start_ms, end_ms, sensors
        )
        return web.json_response(series)


class VStatReadingsCsvView(http.HomeAssistantView):
    url = "/api/vstat/readings.csv"
    name = "api:vstat:readings"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        domain_data = self._hass.data.get(DOMAIN, {})
        store: ReadingStore | None = domain_data.get("_reading_store")
        manager = domain_data.get("_batch_manager")
        if store is None:
            return web.Response(status=503, text="reading store unavailable")

        node = request.query.get("node") or None
        start_ms = iso_to_ms(request.query.get("start"))
        end_ms = iso_to_ms(request.query.get("end"))

        def normalize_node(value: str) -> str:
            return "".join(ch for ch in str(value).lower() if ch.isalnum())

        windows: dict[str, list[tuple[int, int, str]]] = {}
        if manager is not None:
            for node_key in manager.data.get("nodes", {}):
                items = []
                for batch in manager.list_batches(node_key):
                    start = iso_to_ms(batch.get("started_at"))
                    end = iso_to_ms(batch.get("ended_at")) or int(datetime.now(timezone.utc).timestamp() * 1000)
                    if start is not None:
                        items.append((start, end, batch.get("name") or ""))
                windows[normalize_node(node_key)] = items

        def batch_lookup(node_key: str, ts_ms: int) -> str:
            for start, end, name in windows.get(normalize_node(node_key), []):
                if start <= ts_ms <= end:
                    return name
            return ""

        csv_text = await self._hass.async_add_executor_job(
            store.export_csv, node, start_ms, end_ms, batch_lookup
        )
        return web.Response(
            text=csv_text,
            content_type="text/csv",
            headers={"Content-Disposition": "inline; filename=vstat-export.csv"},
        )


def _normalize_node_key(value: str) -> str:
    return "".join(ch for ch in str(value).lower() if ch.isalnum())


def _get_number_entity(hass: HomeAssistant, node: str, key: str):
    target = _normalize_node_key(node)
    for runtime in hass.data.get(DOMAIN, {}).values():
        if not isinstance(runtime, dict):
            continue
        numbers = runtime.get(RUNTIME_NUMBERS, {})
        entity = numbers.get(f"{node}:{key}")
        if entity is not None:
            return entity
        for storage_key, candidate in numbers.items():
            if not storage_key.endswith(f":{key}"):
                continue
            node_key = storage_key.rsplit(":", 1)[0]
            if _normalize_node_key(node_key) == target:
                return candidate
    return None


def _get_active_og_value(hass: HomeAssistant, node: str) -> float | None:
    entity = _get_number_entity(hass, node, "starting_gravity")
    if entity is None:
        return None
    value = getattr(entity, "native_value", None)
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None


def _set_number_native_value(entity, value) -> None:
    if entity is None:
        return
    entity._attr_native_value = value
    if getattr(entity, "hass", None) is not None:
        entity.async_write_ha_state()


def _register_batch_services(hass: HomeAssistant, manager: BatchManager) -> None:
    async def async_handle_start_batch(call: ServiceCall) -> None:
        node = str(call.data["node"])
        active = manager.active_batch(node)
        current_og = _get_active_og_value(hass, node)
        if active is not None and current_og is not None:
            await manager.async_set_active_og(node, current_og)

        if "starting_gravity" in call.data:
            starting = call.data.get("starting_gravity")
        elif active is not None:
            starting = None
        else:
            starting = current_og

        await manager.async_start_batch(
            node,
            call.data.get("name"),
            float(starting) if starting is not None else None,
        )
        _set_number_native_value(_get_number_entity(hass, node, "starting_gravity"), starting)

    async def async_handle_stop_batch(call: ServiceCall) -> None:
        node = str(call.data["node"])
        current_og = _get_active_og_value(hass, node)
        if current_og is not None:
            await manager.async_set_active_og(node, current_og)
        await manager.async_stop_batch(node)

    async def async_handle_resume_batch(call: ServiceCall) -> None:
        node = str(call.data["node"])
        batch_id = str(call.data["batch_id"])
        active = manager.active_batch(node)
        if active is not None and active.get("id") != batch_id:
            current_og = _get_active_og_value(hass, node)
            if current_og is not None:
                await manager.async_set_active_og(node, current_og)
        batch = await manager.async_resume_batch(node, batch_id)
        if batch is not None:
            _set_number_native_value(
                _get_number_entity(hass, node, "starting_gravity"),
                batch.get("starting_gravity"),
            )

    async def async_handle_delete_batch(call: ServiceCall) -> None:
        await manager.async_delete_batch(str(call.data["node"]), str(call.data["batch_id"]))

    async def async_handle_update_batch(call: ServiceCall) -> None:
        changes = {
            key: call.data[key]
            for key in ("name", "started_at", "ended_at")
            if key in call.data
        }
        await manager.async_update_batch(
            str(call.data["node"]), str(call.data["batch_id"]), changes
        )

    async def async_handle_delete_readings(call: ServiceCall) -> None:
        store: ReadingStore | None = hass.data.get(DOMAIN, {}).get("_reading_store")
        start_ms = iso_to_ms(call.data.get("start"))
        end_ms = iso_to_ms(call.data.get("end"))
        if store is None or start_ms is None or end_ms is None:
            return
        await hass.async_add_executor_job(
            store.delete_readings, str(call.data["node"]), start_ms, end_ms
        )

    async def async_handle_recompute_gravity(call: ServiceCall) -> None:
        store: ReadingStore | None = hass.data.get(DOMAIN, {}).get("_reading_store")
        if store is None:
            return
        node = str(call.data["node"])
        start_ms = iso_to_ms(call.data.get("start"))
        end_ms = iso_to_ms(call.data.get("end"))

        def calibration(key: str, default: float) -> float:
            if key in call.data:
                return float(call.data[key])
            entity = _get_number_entity(hass, node, key)
            value = getattr(entity, "native_value", None) if entity is not None else None
            if isinstance(value, (int, float)) and math.isfinite(value):
                return float(value)
            return default

        await hass.async_add_executor_job(
            store.recompute_specific_gravity,
            node,
            calibration("sg_offset", 1.0),
            calibration("sg_scale", 0.0),
            calibration("tilt_ref", 0.0),
            start_ms,
            end_ms,
        )

    hass.services.async_register(
        DOMAIN,
        "start_batch",
        async_handle_start_batch,
        schema=vol.Schema(
            {
                vol.Required("node"): str,
                vol.Optional("name"): str,
                vol.Optional("starting_gravity"): vol.Coerce(float),
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        "stop_batch",
        async_handle_stop_batch,
        schema=vol.Schema({vol.Required("node"): str}),
    )
    hass.services.async_register(
        DOMAIN,
        "resume_batch",
        async_handle_resume_batch,
        schema=vol.Schema(
            {
                vol.Required("node"): str,
                vol.Required("batch_id"): str,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        "delete_batch",
        async_handle_delete_batch,
        schema=vol.Schema(
            {
                vol.Required("node"): str,
                vol.Required("batch_id"): str,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        "update_batch",
        async_handle_update_batch,
        schema=vol.Schema(
            {
                vol.Required("node"): str,
                vol.Required("batch_id"): str,
                vol.Optional("name"): str,
                vol.Optional("started_at"): str,
                vol.Optional("ended_at"): str,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        "delete_readings",
        async_handle_delete_readings,
        schema=vol.Schema(
            {
                vol.Required("node"): str,
                vol.Required("start"): str,
                vol.Required("end"): str,
            }
        ),
    )
    hass.services.async_register(
        DOMAIN,
        "recompute_specific_gravity",
        async_handle_recompute_gravity,
        schema=vol.Schema(
            {
                vol.Required("node"): str,
                vol.Optional("start"): str,
                vol.Optional("end"): str,
                vol.Optional("sg_offset"): vol.Coerce(float),
                vol.Optional("sg_scale"): vol.Coerce(float),
                vol.Optional("tilt_ref"): vol.Coerce(float),
            }
        ),
    )


def _local_ip() -> str | None:
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        return probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()


def _candidate_urls(hass: HomeAssistant) -> list[str]:
    urls: list[str] = []
    internal = getattr(hass.config, "internal_url", None)
    external = getattr(hass.config, "external_url", None)
    for candidate in (internal, external):
        if candidate:
            cleaned = candidate.rstrip("/")
            if cleaned not in urls:
                urls.append(cleaned)

    port = 8123
    http_obj = getattr(hass, "http", None)
    if http_obj is not None and getattr(http_obj, "server_port", None):
        port = http_obj.server_port
    ip = _local_ip()
    if ip:
        local = f"http://{ip}:{port}"
        if local not in urls:
            urls.append(local)
    if not urls:
        urls.append("http://homeassistant.local:8123")
    return urls


async def _async_broadcast_config(hass: HomeAssistant, entry: ConfigEntry) -> None:
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if runtime is None:
        return
    webhook_id = entry.data[CONF_WEBHOOK_ID]
    messages = [f"VSTAT1 {'|'.join(_candidate_urls(hass))} {webhook_id}".encode()]
    intervals = []
    for key, entity in runtime.get(RUNTIME_NUMBERS, {}).items():
        if not key.endswith(":report_interval"):
            continue
        attrs = getattr(entity, "_attr_extra_state_attributes", {}) or {}
        node_name = attrs.get("node")
        value = getattr(entity, "native_value", None)
        if (
            isinstance(node_name, str)
            and isinstance(value, (int, float))
            and math.isfinite(value)
        ):
            intervals.append(f"{node_name}={int(round(value))}")
    if intervals:
        messages.append(("VSTAT2 " + ",".join(intervals)).encode())

    hosts = set(runtime.get(RUNTIME_GATEWAY_HOSTS, set()))
    if not hosts:
        return
    loop = asyncio.get_running_loop()
    sent = False
    for host in hosts:
        for message in messages:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setblocking(False)
                await loop.sock_sendto(sock, message, (host, UDP_CONFIG_PORT))
                sent = True
            except OSError as err:
                _LOGGER.debug("V-Stat UDP config send to %s failed: %s", host, err)
            finally:
                sock.close()
    if not sent:
        _LOGGER.debug("V-Stat UDP config was not delivered to any gateway")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    domain_data = hass.data.setdefault(DOMAIN, {})
    manager = domain_data.get("_batch_manager")
    if manager is None:
        manager = BatchManager(hass)
        await manager.async_load()
        domain_data["_batch_manager"] = manager
    if "_services_registered" not in domain_data:
        _register_batch_services(hass, manager)
        domain_data["_services_registered"] = True
    if "_reading_store" not in domain_data:
        store = ReadingStore(hass.config.path("vstat.sqlite3"))
        await hass.async_add_executor_job(store.open)
        domain_data["_reading_store"] = store
    if "_views" not in domain_data:
        hass.http.register_view(VStatWebView())
        hass.http.register_view(VStatIconView())
        hass.http.register_view(VStatBatchesView(hass))
        hass.http.register_view(VStatReadingsCsvView(hass))
        hass.http.register_view(VStatReadingsJsonView(hass))
        hass.http.register_view(VStatDatabaseView(hass))
        domain_data["_views"] = True

    calibration_store = Store(hass, 1, "vstat.calibration")
    calibration = await calibration_store.async_load()
    if not isinstance(calibration, dict):
        calibration = {}

    runtime = {
        RUNTIME_ENTITIES: {},
        RUNTIME_ADD_ENTITIES: None,
        RUNTIME_NUMBERS: {},
        RUNTIME_ADD_NUMBERS: None,
        RUNTIME_NODE_VALUES: {},
        RUNTIME_CALIBRATION: calibration,
        RUNTIME_GATEWAY_ENTITY: None,
        RUNTIME_WEBHOOK_ID: entry.data[CONF_WEBHOOK_ID],
        RUNTIME_GATEWAY_HOSTS: set(),
        "calibration_store": calibration_store,
        "entry": entry,
    }
    domain_data[entry.entry_id] = runtime

    device_registry = dr.async_get(hass)
    device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "gateway")},
        manufacturer="V-Stat",
        name="V-Stat Gateway",
        model="ESP-NOW Gateway",
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    webhook.async_register(
        hass,
        DOMAIN,
        WEBHOOK_NAME,
        entry.data[CONF_WEBHOOK_ID],
        _async_handle_webhook,
    )

    aiozc = await ha_zeroconf.async_get_async_instance(hass)

    def _on_service(
        zeroconf, service_type: str, name: str, state_change: ServiceStateChange
    ) -> None:
        if state_change in (ServiceStateChange.Added, ServiceStateChange.Updated):
            hass.async_create_task(
                _async_resolve_gateway(hass, entry, runtime, aiozc, service_type, name)
            )

    runtime[RUNTIME_ZC_BROWSER] = AsyncServiceBrowser(
        aiozc.zeroconf, VSTAT_MDNS_TYPE, handlers=[_on_service]
    )

    async def _periodic_broadcast(_now) -> None:
        await _async_broadcast_config(hass, entry)

    runtime[RUNTIME_UNSUB_BROADCAST] = async_track_time_interval(
        hass,
        _periodic_broadcast,
        UDP_BROADCAST_INTERVAL,
    )
    await _async_broadcast_config(hass, entry)
    return True


async def _async_resolve_gateway(
    hass: HomeAssistant,
    entry: ConfigEntry,
    runtime: dict,
    aiozc,
    service_type: str,
    name: str,
) -> None:
    info = await aiozc.async_get_service_info(service_type, name)
    if info is None:
        return
    hosts = runtime.setdefault(RUNTIME_GATEWAY_HOSTS, set())
    for address in info.parsed_addresses():
        if address not in hosts:
            hosts.add(address)
            _LOGGER.debug("Discovered V-Stat gateway at %s", address)
    if hosts:
        await _async_broadcast_config(hass, entry)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        runtime = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if runtime is not None:
            unsub = runtime.get(RUNTIME_UNSUB_BROADCAST)
            if unsub is not None:
                unsub()
            browser = runtime.get(RUNTIME_ZC_BROWSER)
            if browser is not None:
                browser.async_cancel()
        webhook.async_unregister(hass, entry.data[CONF_WEBHOOK_ID])
    return unload_ok


async def _async_handle_webhook(
    hass: HomeAssistant, webhook_id: str, request: web.Request
) -> web.Response:
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return web.Response(status=400, text="invalid json")

    runtime = None
    for candidate in hass.data.get(DOMAIN, {}).values():
        if isinstance(candidate, dict) and candidate.get(RUNTIME_WEBHOOK_ID) == webhook_id:
            runtime = candidate
            break
    if runtime is None:
        return web.Response(status=404, text="not configured")

    payload_type = payload.get("type")
    if payload_type == "heartbeat":
        timestamp = payload.get("timestamp")
        entity = runtime.get(RUNTIME_GATEWAY_ENTITY)
        if entity is not None and timestamp:
            entity.set_timestamp(timestamp)
    elif payload_type == "node":
        _apply_calibrated_specific_gravity(runtime, payload)
        store = hass.data.get(DOMAIN, {}).get("_reading_store")
        if store is not None:
            try:
                await hass.async_add_executor_job(
                    store.insert_payload,
                    payload,
                    datetime.now(timezone.utc).isoformat(),
                )
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Failed to archive V-Stat reading")
        _handle_node_update(hass, runtime, payload)

    return web.Response(text="ok")


def _parse_state_float(state) -> float | None:
    if state is None:
        return None
    try:
        value = float(state)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _calibration_value(runtime: dict, node_slug: str, key: str, default: float) -> float:
    entity = runtime.get(RUNTIME_NUMBERS, {}).get(f"{node_slug}:{key}")
    if entity is not None:
        value = getattr(entity, "native_value", None)
        if isinstance(value, (int, float)) and math.isfinite(value):
            return float(value)
    saved = runtime.get(RUNTIME_CALIBRATION, {}).get(node_slug, {})
    value = saved.get(key)
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return default


def _compute_sg_state(runtime: dict, node_slug: str) -> str:
    tilt = runtime.get(RUNTIME_NODE_VALUES, {}).get(node_slug, {}).get("tilt")
    if tilt is None:
        return "nan"
    offset = _calibration_value(runtime, node_slug, "sg_offset", 1.0)
    scale = _calibration_value(runtime, node_slug, "sg_scale", 0.0)
    tilt_ref = _calibration_value(runtime, node_slug, "tilt_ref", 0.0)
    sg = offset + scale * (tilt - tilt_ref)
    return "nan" if not math.isfinite(sg) else f"{sg:.4f}"


def _apply_calibrated_specific_gravity(runtime: dict, payload: dict) -> None:
    node_name = payload.get("node")
    sensors = payload.get("sensors")
    if not isinstance(node_name, str) or not isinstance(sensors, dict):
        return
    tilt_meta = sensors.get("tilt")
    if not isinstance(tilt_meta, dict):
        return
    tilt = _parse_state_float(tilt_meta.get("state"))
    if tilt is None:
        return
    node_slug = slugify(node_name)
    if not node_slug:
        return
    runtime.setdefault(RUNTIME_NODE_VALUES, {}).setdefault(node_slug, {})["tilt"] = tilt
    sg_state = _compute_sg_state(runtime, node_slug)
    sg_meta = sensors.get("specific_gravity")
    if isinstance(sg_meta, dict):
        sg_meta["state"] = sg_state
    else:
        sensors["specific_gravity"] = {
            "state": sg_state,
            "name": "Specific Gravity",
            "state_class": "measurement",
        }


def _save_node_calibration(hass: HomeAssistant, runtime: dict, node_slug: str) -> None:
    numbers = runtime.get(RUNTIME_NUMBERS, {})
    values = {}
    for key in ("sg_offset", "sg_scale", "tilt_ref"):
        entity = numbers.get(f"{node_slug}:{key}")
        if entity is None:
            continue
        value = getattr(entity, "native_value", None)
        if isinstance(value, (int, float)) and math.isfinite(value):
            values[key] = float(value)
    if not values:
        return
    runtime.setdefault(RUNTIME_CALIBRATION, {})[node_slug] = values
    store = runtime.get("calibration_store")
    if store is not None:
        hass.async_create_task(store.async_save(runtime[RUNTIME_CALIBRATION]))


def _calibration_changed(hass: HomeAssistant, runtime: dict, node_slug: str) -> None:
    _save_node_calibration(hass, runtime, node_slug)
    _recompute_specific_gravity(runtime, node_slug)


def _recompute_specific_gravity(runtime: dict, node_slug: str) -> None:
    entity = runtime.get(RUNTIME_ENTITIES, {}).get(f"{node_slug}_specific_gravity")
    if entity is not None:
        entity.set_value(_compute_sg_state(runtime, node_slug))


def _ensure_number_entities(
    hass: HomeAssistant, runtime: dict, node_slug: str, node_name: str
) -> None:
    add_numbers = runtime.get(RUNTIME_ADD_NUMBERS)
    if add_numbers is None:
        return
    numbers: dict = runtime.setdefault(RUNTIME_NUMBERS, {})
    new_entities = []

    def ensure(key: str, entity: VStatNumber) -> None:
        storage_key = f"{node_slug}:{key}"
        if storage_key not in numbers:
            numbers[storage_key] = entity
            new_entities.append(entity)

    def og_changed(value: float, slug: str = node_slug) -> None:
        manager = hass.data.get(DOMAIN, {}).get("_batch_manager")
        if manager is not None:
            hass.async_create_task(manager.async_set_active_og(slug, value))

    ensure(
        "starting_gravity",
        VStatNumber(
            node_slug, node_name, "starting_gravity", "Starting Gravity", "mdi:flask",
            0.980, 1.200, 0.001,
            on_change=og_changed,
        ),
    )
    cal_specs = (
        ("sg_offset", "SG Offset", "mdi:scale-balance", 0.800, 1.300, 0.001, 1.000),
        ("sg_scale", "SG Scale", "mdi:angle-acute", -0.050, 0.050, 0.000001, 0.0),
        ("tilt_ref", "Tilt Reference", "mdi:axis-arrow", -180.0, 180.0, 0.01, 0.0),
    )
    saved_calibration = runtime.get(RUNTIME_CALIBRATION, {}).get(node_slug, {})
    for key, name, icon, min_value, max_value, step, default in cal_specs:
        saved = saved_calibration.get(key)
        initial = (
            float(saved)
            if isinstance(saved, (int, float)) and math.isfinite(saved)
            else default
        )
        ensure(
            key,
            VStatNumber(
                node_slug, node_name, key, name, icon,
                min_value, max_value, step, initial,
                on_change=lambda _value, slug=node_slug: _calibration_changed(hass, runtime, slug),
            ),
        )

    def report_interval_changed(_value, slug=node_slug):
        entry = runtime.get("entry")
        if entry is not None:
            hass.async_create_task(_async_broadcast_config(hass, entry))

    ensure(
        "report_interval",
        VStatNumber(
            node_slug, node_name, "report_interval", "Report Interval (s)", "mdi:timer-sand",
            10, 86400, 1, 10,
            on_change=report_interval_changed,
        ),
    )
    if new_entities:
        add_numbers(new_entities)


def _handle_node_update(hass: HomeAssistant, runtime: dict, payload: dict) -> None:
    node_name = payload.get("node")
    sensors = payload.get("sensors")
    if not isinstance(node_name, str) or not node_name or not isinstance(sensors, dict):
        return

    node_slug = slugify(node_name)
    if not node_slug:
        return
    node_mac = payload.get("mac") or ""
    friendly = friendly_node_name(node_name)
    entities: dict = runtime[RUNTIME_ENTITIES]
    add_entities = runtime.get(RUNTIME_ADD_ENTITIES)
    if add_entities is None:
        return

    _ensure_number_entities(hass, runtime, node_slug, node_name)

    if "tilt" in sensors and isinstance(sensors["tilt"], dict):
        tilt_value = _parse_state_float(sensors["tilt"].get("state"))
        runtime.setdefault(RUNTIME_NODE_VALUES, {}).setdefault(node_slug, {})["tilt"] = tilt_value

    new_entities = []
    for sensor_id, meta in sensors.items():
        if not isinstance(sensor_id, str) or not isinstance(meta, dict):
            continue
        state = meta.get("state")
        if sensor_id == "specific_gravity":
            state = _compute_sg_state(runtime, node_slug)
        if state is None:
            continue
        key = f"{node_slug}_{sensor_id}"
        entity = entities.get(key)
        if entity is None:
            entity = VStatSensor(node_slug, node_name, friendly, node_mac, sensor_id, meta)
            entities[key] = entity
            entity.set_value(state)
            new_entities.append(entity)
        else:
            entity.set_value(state)
    if new_entities:
        add_entities(new_entities)
