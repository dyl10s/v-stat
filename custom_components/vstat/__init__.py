"""V-Stat gateway integration."""

from __future__ import annotations

import asyncio
import logging
import socket
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlparse

from aiohttp import web
from zeroconf import ServiceStateChange
from zeroconf.asyncio import AsyncServiceBrowser

from homeassistant.components import frontend, http, webhook, zeroconf as ha_zeroconf
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.event import async_track_time_interval

from .const import (
    CONF_WEBHOOK_ID,
    DOMAIN,
    RUNTIME_ADD_ENTITIES,
    RUNTIME_ADD_NUMBERS,
    RUNTIME_ENTITIES,
    RUNTIME_GATEWAY_ENTITY,
    RUNTIME_NUMBERS,
    RUNTIME_WEBHOOK_ID,
)
from .number import VStatStartingGravity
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
PANEL_JS = (WEB_DIR / "panel.js").read_text(encoding="utf-8")
ICON_PNG = (BRAND_DIR / "icon.png").read_bytes()

PANELS = (
    ("vstat", "V-Stat", "mdi:glass-wine", "vstat-cellar-panel"),
    ("vstat-setup", "V-Stat Setup", "mdi:cog", "vstat-config-panel"),
)


class VStatWebView(http.HomeAssistantView):
    url = "/api/vstat/web"
    name = "api:vstat:web"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        return web.Response(text=WEB_INDEX_HTML, content_type="text/html")


class VStatPanelJsView(http.HomeAssistantView):
    url = "/api/vstat/panel.js"
    name = "api:vstat:panel"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        return web.Response(text=PANEL_JS, content_type="application/javascript")


class VStatIconView(http.HomeAssistantView):
    url = "/api/vstat/icon.png"
    name = "api:vstat:icon"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        return web.Response(body=ICON_PNG, content_type="image/png")


def _register_panels(hass: HomeAssistant) -> None:
    for url_path, title, icon, element in PANELS:
        panel_config = {
            "_panel_custom": {
                "name": element,
                "embed_iframe": False,
                "trust_external": False,
                "handle_safe_area": True,
                "module_url": "/api/vstat/panel.js",
            }
        }
        frontend.async_register_built_in_panel(
            hass,
            component_name="custom",
            sidebar_title=title,
            sidebar_icon=icon,
            frontend_url_path=url_path,
            config=panel_config,
            require_admin=False,
            update=frontend.async_panel_exists(hass, url_path),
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
    message = f"VSTAT1 {'|'.join(_candidate_urls(hass))} {webhook_id}".encode()

    hosts = set(runtime.get(RUNTIME_GATEWAY_HOSTS, set()))
    if not hosts:
        return
    loop = asyncio.get_running_loop()
    sent = False
    for host in hosts:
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
    if "_views" not in domain_data:
        hass.http.register_view(VStatWebView())
        hass.http.register_view(VStatPanelJsView())
        hass.http.register_view(VStatIconView())
        domain_data["_views"] = True
    _register_panels(hass)

    runtime = {
        RUNTIME_ENTITIES: {},
        RUNTIME_ADD_ENTITIES: None,
        RUNTIME_NUMBERS: {},
        RUNTIME_ADD_NUMBERS: None,
        RUNTIME_GATEWAY_ENTITY: None,
        RUNTIME_WEBHOOK_ID: entry.data[CONF_WEBHOOK_ID],
        RUNTIME_GATEWAY_HOSTS: set(),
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
        for url_path, _, _, _ in PANELS:
            frontend.async_remove_panel(hass, url_path, warn_if_unknown=False)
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

    numbers: dict = runtime.get(RUNTIME_NUMBERS, {})
    add_numbers = runtime.get(RUNTIME_ADD_NUMBERS)
    if add_numbers is not None and node_slug not in numbers:
        number_entity = VStatStartingGravity(node_slug, node_name)
        numbers[node_slug] = number_entity
        add_numbers([number_entity])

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
