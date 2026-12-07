"""Shared plumbing: read an automation, load history, run the engine."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, tzinfo
from typing import Any

from homeassistant.components.recorder import get_instance, history
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

from .const import ATTR_AUTOMATION, ATTR_CONFIG, ATTR_DAYS, ATTR_END, ATTR_START, MAX_DAYS
from .engine import BacktestResult, HistoryStore, StateSnapshot, backtest, extract_entities, wanted_event_types
from .engine.references import uses_area_functions
from .engine.templates import AreaIndex
from .engine.simulator import GroupResult, backtest_group
from .engine.purpose import entity_filter, is_purpose
from .restarts import async_get_downtime, async_get_effects, async_get_events
from .engine.sun import EVENTS as SUN_EVENTS, days_between, table_provider

_LOGGER = logging.getLogger(__name__)
_REGISTRY_ID = re.compile(r"^[0-9a-f]{32}$")


async def automation_config(hass: HomeAssistant, data: dict[str, Any]) -> dict[str, Any]:
    if ATTR_CONFIG in data:
        return resolve_registry_ids(hass, data[ATTR_CONFIG])
    entity_id = data.get(ATTR_AUTOMATION)
    if not entity_id:
        raise ServiceValidationError("Provide either 'automation' or 'config'")
    return resolve_registry_ids(hass, raw_automation_config(hass, entity_id))


def raw_automation_config(hass: HomeAssistant, entity_id: str) -> dict[str, Any]:
    """The automation config exactly as stored (registry ids kept, for the HA editor)."""
    component = hass.data.get("automation")
    entity = component.get_entity(entity_id) if component else None
    raw = getattr(entity, "raw_config", None) if entity else None
    if not raw:
        raise ServiceValidationError(f"Could not read the configuration of {entity_id}")
    return dict(raw)


def editable_part(config: dict[str, Any]) -> dict[str, list]:
    """Triggers, conditions and actions, normalised to the plural keys."""
    def as_list(value: Any) -> list:
        if value is None:
            return []
        return list(value) if isinstance(value, list) else [value]

    return {
        "triggers": as_list(config.get("triggers", config.get("trigger"))),
        "conditions": as_list(config.get("conditions", config.get("condition"))),
        "actions": as_list(config.get("actions", config.get("action"))),
    }


def resolve_registry_ids(hass: HomeAssistant, config: Any) -> Any:
    """UI device triggers store entity registry ids; turn them back into entity_ids."""
    registry = er.async_get(hass)

    def walk(node: Any, key: str | None = None) -> Any:
        if isinstance(node, dict):
            return {k: walk(v, k) for k, v in node.items()}
        if isinstance(node, list):
            return [walk(v, key) for v in node]
        if key == "entity_id" and isinstance(node, str) and _REGISTRY_ID.match(node):
            return er.async_resolve_entity_id(registry, node) or node
        return node

    return walk(config)


def period(hass: HomeAssistant, data: dict[str, Any]) -> tuple[datetime, datetime, tzinfo]:
    tz = dt_util.get_time_zone(hass.config.time_zone) or dt_util.UTC

    def aware(value: datetime) -> datetime:
        return value.replace(tzinfo=tz) if value.tzinfo is None else value

    end = aware(data[ATTR_END]) if ATTR_END in data else dt_util.now()
    start = aware(data[ATTR_START]) if ATTR_START in data else end - timedelta(days=data[ATTR_DAYS])
    if end <= start:
        raise ServiceValidationError("'end' must be after 'start'")
    if end - start > timedelta(days=MAX_DAYS):
        raise ServiceValidationError(f"The window can be at most {MAX_DAYS} days")
    return dt_util.as_utc(start), dt_util.as_utc(end), tz


def sun_table(hass: HomeAssistant, start: datetime, end: datetime, tz: tzinfo) -> dict:
    """Sun events per local day, computed by Home Assistant itself (same times as live)."""
    from homeassistant.helpers.sun import get_astral_event_date

    table: dict[str, dict[str, datetime | None]] = {}
    for day in days_between(start, end, tz):
        table[day.isoformat()] = {}
        for event in SUN_EVENTS:
            try:
                table[day.isoformat()][event] = get_astral_event_date(hass, event, day)
            except Exception:  # noqa: BLE001 - polar day/night or no location
                table[day.isoformat()][event] = None
    return table


def prepare(hass: HomeAssistant, config: dict[str, Any]) -> dict[str, Any]:
    """Resolve purpose-specific and device/area/label targets to entity lists."""
    return resolve_action_targets(hass, resolve_purpose_targets(hass, config))


def area_index(hass: HomeAssistant) -> AreaIndex:
    """Area/device registries as plain dicts, for area_id(), area_entities() & co. in templates."""
    ent_reg, dev_reg, area_reg = er.async_get(hass), dr.async_get(hass), ar.async_get(hass)
    index = AreaIndex(names={a.id: a.name for a in area_reg.async_list_areas()})
    index.device_area = {d.id: d.area_id for d in dev_reg.devices.values() if d.area_id}
    for entry in ent_reg.entities.values():
        if entry.device_id:
            index.entity_device[entry.entity_id] = entry.device_id
        area = entry.area_id or index.device_area.get(entry.device_id or "")
        if area:
            index.entity_area[entry.entity_id] = area
    return index


async def _load(
    hass: HomeAssistant,
    configs: list[dict[str, Any]],
    start: datetime,
    end: datetime,
    overrides: dict[str, Any] | None = None,
    drop: set[tuple[str, float]] | None = None,
) -> tuple[HistoryStore, list[str]]:
    """History of every entity the configs use; pinned entities fixed; `drop` = (entity, ts) to leave out."""
    wanted = set().union(*(extract_entities(c, include_actions=True) for c in configs)) | set(overrides or {})
    areas = area_index(hass)
    if any(uses_area_functions(c) for c in configs):
        wanted |= areas.neighbours(wanted)  # e.g. the windows in the room of each TRV
    entity_ids = sorted(wanted)
    store = HistoryStore()
    store.areas = areas
    missing: list[str] = []
    if entity_ids:
        recorded = await get_instance(hass).async_add_executor_job(
            lambda: history.get_significant_states(
                hass,
                start,
                end,
                entity_ids,
                include_start_time_state=True,
                significant_changes_only=False,
            )
        )
        for entity_id in entity_ids:
            states = recorded.get(entity_id) or []
            if not states and entity_id not in (overrides or {}):
                missing.append(entity_id)
            for state in states:
                if (
                    drop
                    and state.last_updated > start  # what they did before the window stays real
                    and (entity_id, round(state.last_updated.timestamp(), 3)) in drop
                ):
                    continue
                store.add(
                    StateSnapshot(
                        entity_id=entity_id,
                        state=state.state,
                        attributes=dict(state.attributes),
                        last_changed=state.last_changed,
                        last_updated=state.last_updated,
                    )
                )
    for entity_id, value in (overrides or {}).items():
        store.pin(entity_id, value, start - timedelta(days=3650))
    return store, missing


def _warn(result: BacktestResult, events, event_types, downtime, missing) -> None:
    if events is None:
        result.warnings.append("Could not read events from the recorder: event triggers were not replayed")
    elif event_types - {"homeassistant_stop", "homeassistant_started"} and not events:
        result.warnings.append(
            "No recorded events of type " + ", ".join(sorted(event_types))
            + " in this window (the recorder may exclude them)"
        )
    if downtime is None:
        result.warnings.append(
            "Could not read Home Assistant restarts from the recorder: "
            "runs around restarts may be over-counted"
        )
    if missing:
        result.warnings.append(
            "No recorded history for: " + ", ".join(missing)
            + " (excluded from recorder, purged, or not existing in this window)"
        )


async def run(
    hass: HomeAssistant,
    config: dict[str, Any],
    start: datetime,
    end: datetime,
    tz: tzinfo,
    overrides: dict[str, Any] | None = None,
) -> BacktestResult:
    config = prepare(hass, config)
    store, missing = await _load(hass, [config], start, end, overrides)
    downtime = await async_get_downtime(hass, start, end)
    sun = table_provider(sun_table(hass, start, end, tz))
    event_types = wanted_event_types(config)
    events = await async_get_events(hass, event_types, start, end) if event_types else []
    result = await hass.async_add_executor_job(
        backtest, config, store, start, end, tz, downtime or [], sun, events or []
    )
    _warn(result, events, event_types, downtime, [e for e in missing if e in extract_entities(config, include_actions=True)])
    _LOGGER.debug("Backtest: %s", result.summary())
    return result


async def run_group(
    hass: HomeAssistant,
    configs: list[dict[str, Any]],
    automation_ids: list[str],
    start: datetime,
    end: datetime,
    tz: tzinfo,
    overrides: dict[str, Any] | None = None,
) -> tuple[GroupResult, list[str]]:
    """What-if: the configs in one simulated world, without the real effects of `automation_ids`."""
    configs = [prepare(hass, c) for c in configs]
    notes: list[str] = []
    drop = await async_get_effects(hass, automation_ids, start, end)
    if drop is None:
        notes.append(
            "Could not tell apart in the recorder what these automations really did: "
            "their real commands stay in the history and may count twice"
        )
    store, missing = await _load(hass, configs, start, end, overrides, drop or set())
    downtime = await async_get_downtime(hass, start, end)
    sun = table_provider(sun_table(hass, start, end, tz))
    event_types = set().union(*(wanted_event_types(c) for c in configs))
    events = await async_get_events(hass, event_types, start, end) if event_types else []
    group = await hass.async_add_executor_job(
        backtest_group, configs, store, start, end, tz, downtime or [], sun, events or []
    )
    for config, result in zip(configs, group.results):
        _warn(result, events, wanted_event_types(config), downtime,
              [e for e in missing if e in extract_entities(config, include_actions=True)])
    if drop:
        notes.append(f"{len(drop)} recorded state changes made by these automations were replaced by the simulation")
    return group, notes


_ICONS = {"executed": "✅", "blocked": "⛔", "uncertain": "❔"}


def timeline(result: BacktestResult, limit: int) -> list[str]:
    lines = []
    for run in result.runs[:limit]:
        when = run.time.astimezone(result.tz).strftime("%a %d/%m %H:%M:%S")
        line = f"{_ICONS.get(run.status, '')} {when}  {run.description}"
        if run.status == "blocked" and run.blocked_by:
            line += f"  — blocked by {run.blocked_by.condition}: {run.blocked_by.detail}"
        elif run.status == "uncertain" and run.uncertain_because:
            line += f"  — uncertain: {run.uncertain_because.detail}"
        lines.append(line)
    return lines


# --- purpose-specific triggers/conditions: target -> entities ------------------


def _as_set(value: Any) -> set[str]:
    if value is None:
        return set()
    return {v for v in (value if isinstance(value, list) else [value]) if isinstance(v, str)}


def target_entities(hass: HomeAssistant, target: dict[str, Any], primary_only: bool = True) -> set[str]:
    """Entities behind a target (entity/device/area/floor/label), like HA does."""
    ent_reg, dev_reg, area_reg = er.async_get(hass), dr.async_get(hass), ar.async_get(hass)
    entities = {er.async_resolve_entity_id(ent_reg, e) or e for e in _as_set(target.get("entity_id"))}
    devices = _as_set(target.get("device_id"))
    areas = _as_set(target.get("area_id"))
    floors = _as_set(target.get("floor_id"))
    labels = _as_set(target.get("label_id"))

    if floors:
        areas |= {a.id for a in area_reg.async_list_areas() if a.floor_id in floors}
    if labels:
        areas |= {a.id for a in area_reg.async_list_areas() if labels & set(a.labels)}
        devices |= {d.id for d in dev_reg.devices.values() if labels & set(d.labels)}

    if devices or areas or labels:
        for entry in ent_reg.entities.values():
            if primary_only and (entry.entity_category is not None or entry.hidden_by is not None):
                continue  # HA skips config/diagnostic and hidden entities for indirect targets
            device = dev_reg.async_get(entry.device_id) if entry.device_id else None
            in_area = entry.area_id in areas or (
                entry.area_id is None and device is not None and device.area_id in areas
            )
            if entry.device_id in devices or in_area or labels & set(entry.labels):
                entities.add(entry.entity_id)
    return entities


def _device_class(hass: HomeAssistant, entity_id: str) -> str | None:
    state = hass.states.get(entity_id)
    if state is not None and state.attributes.get("device_class"):
        return state.attributes["device_class"]
    entry = er.async_get(hass).async_get(entity_id)
    return (entry.device_class or entry.original_device_class) if entry else None


def resolve_purpose_targets(hass: HomeAssistant, config: Any) -> Any:
    """Add `_entities` to purpose-specific triggers/conditions (vacuum.started_cleaning, ...)."""

    def resolve(node: dict[str, Any], name: str) -> dict[str, Any]:
        wanted = entity_filter(name, node)
        allowed, primary_only = wanted if wanted is not None else (None, True)
        found = target_entities(hass, node.get("target") or {}, primary_only)
        if allowed is not None:
            found = {
                e for e in found
                if (domain := e.split(".", 1)[0]) in allowed
                and (allowed[domain] is None or _device_class(hass, e) in allowed[domain])
            }
        return {**node, "_entities": sorted(found)}

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(v) for v in node]
        if not isinstance(node, dict):
            return node
        out = {k: walk(v) for k, v in node.items()}
        name = out.get("trigger") or out.get("platform") or out.get("condition")
        if is_purpose(name) and "target" in out:
            out = resolve(out, name)
        return out

    return walk(config)


# --- action targets given as device/area/floor/label ------------------------------

_DOMAINLESS = {"homeassistant"}


def resolve_action_targets(hass: HomeAssistant, config: Any) -> Any:
    """Add `_entities` to service calls whose target is a device/area/floor/label."""
    if not isinstance(config, dict):
        return config

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(v) for v in node]
        if not isinstance(node, dict):
            return node
        out = {k: walk(v) for k, v in node.items()}
        service = out.get("action", out.get("service"))
        target = out.get("target")
        if isinstance(service, str) and "." in service and isinstance(target, dict) and any(
            k in target for k in ("device_id", "area_id", "floor_id", "label_id")
        ):
            domain = service.split(".", 1)[0]
            found = target_entities(hass, {k: v for k, v in target.items() if k != "entity_id"})
            if domain not in _DOMAINLESS:
                found = {e for e in found if e.split(".", 1)[0] == domain}
            out["_entities"] = sorted(found)
        return out

    key = "actions" if "actions" in config else "action"
    if key not in config:
        return config
    return {**config, key: walk(config[key])}
