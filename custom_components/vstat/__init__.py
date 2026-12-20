"""V-Stat gateway integration."""

from __future__ import annotations

import asyncio
import logging
import socket
from datetime import timedelta
from urllib.parse import urlparse

from aiohttp import web

from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_time_interval

from .const import (
    CONF_WEBHOOK_ID,
    DOMAIN,
    RUNTIME_ADD_ENTITIES,
    RUNTIME_ENTITIES,
    RUNTIME_GATEWAY_ENTITY,
    RUNTIME_WEBHOOK_ID,
)
from .sensor import VStatGatewayHeartbeatSensor, VStatSensor, friendly_node_name, slugify

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor"]

WEBHOOK_NAME = "V-Stat Gateway"
UDP_CONFIG_PORT = 39711
UDP_BROADCAST_INTERVAL = timedelta(seconds=10)
RUNTIME_UNSUB_BROADCAST = "unsub_broadcast"


def _local_ip() -> str | None:
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("8.8.8.8", 80))
        return probe.getsockname()[0]
    except OSError:
        return None
    finally:
        probe.close()


def _base_url(hass: HomeAssistant) -> str:
    internal = getattr(hass.config, "internal_url", None)
    port = 8123
    if internal:
        parsed = urlparse(internal)
        if parsed.port:
            port = parsed.port
    ip = _local_ip()
    if ip:
        return f"http://{ip}:{port}"
    if internal:
        return internal.rstrip("/")
    external = getattr(hass.config, "external_url", None)
    if external:
        return external.rstrip("/")
    return f"http://homeassistant.local:{port}"


async def _async_broadcast_config(hass: HomeAssistant, entry: ConfigEntry) -> None:
    if entry.entry_id not in hass.data.get(DOMAIN, {}):
        return
    webhook_id = entry.data[CONF_WEBHOOK_ID]
    message = f"VSTAT1 {_base_url(hass)} {webhook_id}".encode()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.setblocking(False)
        loop = asyncio.get_running_loop()
        await loop.sock_sendto(sock, message, ("255.255.255.255", UDP_CONFIG_PORT))
    except OSError as err:
        _LOGGER.debug("V-Stat UDP config broadcast failed: %s", err)
    finally:
        sock.close()


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    domain_data = hass.data.setdefault(DOMAIN, {})
    runtime = {
        RUNTIME_ENTITIES: {},
        RUNTIME_ADD_ENTITIES: None,
        RUNTIME_GATEWAY_ENTITY: None,
        RUNTIME_WEBHOOK_ID: entry.data[CONF_WEBHOOK_ID],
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

    async def _periodic_broadcast(_now) -> None:
        await _async_broadcast_config(hass, entry)

    runtime[RUNTIME_UNSUB_BROADCAST] = async_track_time_interval(
        hass,
        _periodic_broadcast,
        UDP_BROADCAST_INTERVAL,
    )
    await _async_broadcast_config(hass, entry)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        runtime = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if runtime is not None:
            unsub = runtime.get(RUNTIME_UNSUB_BROADCAST)
            if unsub is not None:
                unsub()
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
        _handle_node_update(hass, runtime, payload)

    return web.Response(text="ok")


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

    new_entities = []
    for sensor_id, meta in sensors.items():
        if not isinstance(sensor_id, str) or not isinstance(meta, dict):
            continue
        state = meta.get("state")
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
