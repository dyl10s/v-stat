"""Persistent fermentation batch tracking for V-Stat."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

STORAGE_VERSION = 1
STORAGE_KEY = "vstat.batches"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()

def _normalize_iso(value) -> str | None:
    try:
        text = str(value).strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None



class BatchManager:
    """Store batches (fermentation runs) per hydrometer node."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self._store: Store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.data: dict = {"nodes": {}}
        self._loaded = False

    async def async_load(self) -> None:
        if self._loaded:
            return
        loaded = await self._store.async_load()
        if isinstance(loaded, dict) and isinstance(loaded.get("nodes"), dict):
            self.data = {"nodes": loaded["nodes"]}
        self._loaded = True

    async def async_save(self) -> None:
        await self._store.async_save(self.data)

    def _node(self, node: str) -> dict:
        nodes = self.data.setdefault("nodes", {})
        nd = nodes.setdefault(node, {"batches": [], "active_id": None})
        nd.setdefault("batches", [])
        nd.setdefault("active_id", None)
        return nd

    def active_batch(self, node: str) -> dict | None:
        nd = self._node(node)
        active_id = nd.get("active_id")
        if not active_id:
            return None
        for batch in nd["batches"]:
            if batch.get("id") == active_id:
                return batch
        return None

    def list_batches(self, node: str) -> list[dict]:
        return list(self._node(node)["batches"])

    async def async_start_batch(
        self,
        node: str,
        name: str | None = None,
        starting_gravity: float | None = None,
    ) -> dict:
        now = _now_iso()
        nd = self._node(node)
        active = self.active_batch(node)
        if active is not None:
            active["ended_at"] = now
        batch = {
            "id": uuid.uuid4().hex,
            "name": (name or "").strip() or f"Batch {len(nd['batches']) + 1}",
            "started_at": now,
            "ended_at": None,
            "starting_gravity": starting_gravity,
        }
        nd["batches"].append(batch)
        nd["active_id"] = batch["id"]
        await self.async_save()
        return batch

    async def async_stop_batch(self, node: str) -> dict | None:
        active = self.active_batch(node)
        if active is None:
            return None
        active["ended_at"] = _now_iso()
        self._node(node)["active_id"] = None
        await self.async_save()
        return active

    async def async_resume_batch(self, node: str, batch_id: str) -> dict | None:
        nd = self._node(node)
        target = next((batch for batch in nd["batches"] if batch.get("id") == batch_id), None)
        if target is None:
            return None
        active = self.active_batch(node)
        if active is not None and active.get("id") != batch_id:
            active["ended_at"] = _now_iso()
        target["ended_at"] = None
        nd["active_id"] = batch_id
        await self.async_save()
        return target

    async def async_update_batch(self, node: str, batch_id: str, changes: dict) -> dict | None:
        nd = self._node(node)
        target = next((batch for batch in nd["batches"] if batch.get("id") == batch_id), None)
        if target is None:
            return None
        for key in ("name", "started_at", "ended_at"):
            if key not in changes:
                continue
            value = changes[key]
            if key in ("started_at", "ended_at"):
                if value in (None, ""):
                    if key == "ended_at":
                        target[key] = None
                    continue
                normalized = _normalize_iso(value)
                if normalized is None:
                    continue
                target[key] = normalized
            else:
                text = str(value).strip()
                if text:
                    target[key] = text
        await self.async_save()
        return target

    async def async_delete_batch(self, node: str, batch_id: str) -> bool:
        nd = self._node(node)
        before = len(nd["batches"])
        nd["batches"] = [batch for batch in nd["batches"] if batch.get("id") != batch_id]
        if len(nd["batches"]) == before:
            return False
        if nd.get("active_id") == batch_id:
            nd["active_id"] = None
        await self.async_save()
        return True

    async def async_set_active_og(self, node: str, value: float | None) -> None:
        active = self.active_batch(node)
        if active is None:
            return
        active["starting_gravity"] = round(float(value), 4) if value is not None else None
        await self.async_save()

    def snapshot(self) -> dict:
        return {
            "nodes": {
                node: {
                    "batches": list(nd.get("batches", [])),
                    "active_id": nd.get("active_id"),
                }
                for node, nd in self.data.get("nodes", {}).items()
            }
        }
