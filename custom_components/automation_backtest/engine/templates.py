"""Render HA-style Jinja templates against the *historical* state machine.

Only a well-defined subset of Home Assistant's template API is implemented.
Anything else raises UnsupportedFeature, so the run is reported as
'uncertain' instead of silently giving a wrong answer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from jinja2 import StrictUndefined, UndefinedError
from jinja2.sandbox import ImmutableSandboxedEnvironment

from .history import SimulatedStates, StateSnapshot
from .util import UnsupportedFeature, to_float

_NO_DEFAULT = object()
# Attributes the jinja sandbox probes for; must not resolve to entity lookups.
_SANDBOX_PROBES = {"unsafe_callable", "alters_data"}


class _DomainStates:
    def __init__(self, states: SimulatedStates, domain: str) -> None:
        self._states = states
        self._domain = domain

    def __getattr__(self, object_id: str) -> StateSnapshot | None:
        if object_id.startswith("_") or object_id in _SANDBOX_PROBES:
            raise AttributeError(object_id)
        return self._states.get(f"{self._domain}.{object_id}")

    def __iter__(self):
        return iter(sorted(self._states.all(self._domain), key=lambda s: s.entity_id))


class _StatesProxy:
    """Supports both states('light.x') and states.light.x.state."""

    def __init__(self, states: SimulatedStates) -> None:
        self._states = states

    def __call__(self, entity_id: str, rounded: bool = False, with_unit: bool = False) -> str:
        snap = self._states.get(entity_id)
        return snap.state if snap else "unknown"

    def __getattr__(self, domain: str) -> _DomainStates:
        if domain.startswith("_") or domain in _SANDBOX_PROBES:
            raise AttributeError(domain)
        return _DomainStates(self._states, domain)

    def __iter__(self):
        return iter(sorted(self._states.all(), key=lambda s: s.entity_id))


def _num(cast: Callable[[Any], Any]):
    def convert(value: Any, default: Any = _NO_DEFAULT) -> Any:
        try:
            return cast(float(value)) if cast is int else cast(value)
        except (TypeError, ValueError):
            if default is _NO_DEFAULT:
                raise UnsupportedFeature(
                    f"Template could not convert {value!r} and no default was given"
                ) from None
            return default

    return convert


def _bool(value: Any, default: Any = _NO_DEFAULT) -> Any:
    text = str(value).strip().lower()
    if text in ("true", "on", "yes", "1", "enable"):
        return True
    if text in ("false", "off", "no", "0", "disable", "none"):
        return False
    if default is _NO_DEFAULT:
        raise UnsupportedFeature(f"Template could not convert {value!r} to bool")
    return default


def _as_timestamp_filter(value: Any, default: Any = _NO_DEFAULT) -> Any:
    if isinstance(value, datetime):
        return value.timestamp()
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        if default is _NO_DEFAULT:
            raise UnsupportedFeature(f"as_timestamp could not parse {value!r}") from None
        return default


@dataclass
class AreaIndex:
    """Snapshot of the area/device registries, for area_id(), area_entities() & co."""

    entity_area: dict[str, str] = field(default_factory=dict)  # own area, else the device's
    entity_device: dict[str, str] = field(default_factory=dict)
    device_area: dict[str, str] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)  # area_id -> name

    def area_id(self, lookup: Any) -> str | None:
        if not isinstance(lookup, str) or not lookup:
            return None
        low = lookup.lower()
        for aid, name in self.names.items():  # Home Assistant tries the name first
            if name.lower() == low:
                return aid
        if lookup in self.entity_area:
            return self.entity_area[lookup]
        if lookup in self.device_area:
            return self.device_area[lookup]
        return None

    def _area(self, lookup: Any) -> str | None:
        if isinstance(lookup, str) and lookup in self.names:
            return lookup
        return self.area_id(lookup)

    def area_name(self, lookup: Any) -> str | None:
        aid = self._area(lookup)
        return self.names.get(aid) if aid else None

    def area_entities(self, lookup: Any) -> list[str]:
        aid = self._area(lookup)
        return sorted(e for e, a in self.entity_area.items() if aid and a == aid)

    def area_devices(self, lookup: Any) -> list[str]:
        aid = self._area(lookup)
        return sorted(d for d, a in self.device_area.items() if aid and a == aid)

    def device_id(self, entity_id: Any) -> str | None:
        return self.entity_device.get(entity_id) if isinstance(entity_id, str) else None

    def device_entities(self, device: Any) -> list[str]:
        return sorted(e for e, d in self.entity_device.items() if d == device)

    def neighbours(self, entity_ids: set[str]) -> set[str]:
        """Every entity sharing an area or a device with one of these (history to load)."""
        areas = {self.entity_area[e] for e in entity_ids if e in self.entity_area}
        devices = {self.entity_device[e] for e in entity_ids if e in self.entity_device}
        return {e for e, a in self.entity_area.items() if a in areas} | {
            e for e, d in self.entity_device.items() if d in devices
        }


def _regex(fn):
    def run(value: Any, find: str = "", ignorecase: bool = False) -> bool:
        return bool(fn(find, str(value), re.IGNORECASE if ignorecase else 0))

    return run


def _regex_replace(value: Any = "", find: str = "", replace: str = "", ignorecase: bool = False) -> str:
    return re.sub(find, replace, str(value), flags=re.IGNORECASE if ignorecase else 0)


def _is_number(value: Any) -> bool:
    if isinstance(value, bool):
        return False
    try:
        float(value)
    except (TypeError, ValueError):
        return False
    return True


class TemplateRenderer:
    """Renders templates for one simulated instant."""

    def __init__(self, tz=None, areas: AreaIndex | None = None) -> None:
        self._tz = tz  # now()/today_at() are local time in Home Assistant
        self._areas = areas or AreaIndex()
        self._env = ImmutableSandboxedEnvironment(undefined=StrictUndefined)
        a = self._areas
        registry = {
            "area_id": a.area_id,
            "area_name": a.area_name,
            "area_entities": a.area_entities,
            "area_devices": a.area_devices,
            "device_id": a.device_id,
            "device_entities": a.device_entities,
        }
        self._registry = registry
        self._env.filters.update(
            {
                "float": _num(float),
                "int": _num(int),
                "bool": _bool,
                "as_timestamp": _as_timestamp_filter,
                "is_defined": lambda v: v,
                "regex_match": _regex(re.match),
                "regex_search": _regex(re.search),
                "regex_replace": _regex_replace,
                "is_number": _is_number,
                **registry,
            }
        )
        self._env.tests.update(
            {
                "match": _regex(re.match),
                "search": _regex(re.search),
                "is_number": _is_number,
                "contains": lambda seq, value: value in seq,
            }
        )
        self._cache: dict[str, Any] = {}

    def render(
        self,
        template: str,
        states: SimulatedStates,
        now: datetime,
        variables: dict[str, Any] | None = None,
    ) -> str:
        compiled = self._cache.get(template)
        if compiled is None:
            try:
                compiled = self._env.from_string(template)
            except Exception as err:  # noqa: BLE001 - jinja syntax errors
                raise UnsupportedFeature(f"Template error: {err}") from err
            self._cache[template] = compiled
        if self._tz is not None and now.tzinfo is not None:
            now = now.astimezone(self._tz)

        def state_attr(entity_id: str, name: str) -> Any:
            snap = states.get(entity_id)
            return snap.attributes.get(name) if snap else None

        def is_state(entity_id: str, value: Any) -> bool:
            snap = states.get(entity_id)
            if snap is None:
                return False
            if isinstance(value, (list, tuple)):
                return snap.state in value
            return snap.state == value

        def is_state_attr(entity_id: str, name: str, value: Any) -> bool:
            return state_attr(entity_id, name) == value

        def has_value(entity_id: str) -> bool:
            snap = states.get(entity_id)
            return snap is not None and snap.state not in ("unknown", "unavailable")

        def today_at(value: str = "00:00") -> datetime:
            hh, mm, *ss = (int(p) for p in value.split(":"))
            return now.replace(hour=hh, minute=mm, second=ss[0] if ss else 0, microsecond=0)

        def as_timestamp(value: Any, default: Any = _NO_DEFAULT) -> Any:
            if isinstance(value, datetime):
                return value.timestamp()
            try:
                return datetime.fromisoformat(str(value)).timestamp()
            except ValueError:
                if default is _NO_DEFAULT:
                    raise UnsupportedFeature(f"as_timestamp could not parse {value!r}") from None
                return default

        def as_datetime(value: Any, default: Any = _NO_DEFAULT) -> Any:
            if isinstance(value, datetime):
                return value
            try:
                return datetime.fromisoformat(str(value))
            except ValueError:
                if default is _NO_DEFAULT:
                    raise UnsupportedFeature(f"as_datetime could not parse {value!r}") from None
                return default

        def iif(cond: Any, if_true: Any = True, if_false: Any = False, if_none: Any = _NO_DEFAULT) -> Any:
            if cond is None and if_none is not _NO_DEFAULT:
                return if_none
            return if_true if cond else if_false

        # Tests bound to this instant's states (select('is_state', 'on') & co.).
        self._env.tests.update({"is_state": is_state, "is_state_attr": is_state_attr, "has_value": has_value})
        self._env.filters.update({"is_state": is_state, "is_state_attr": is_state_attr, "has_value": has_value,
                                  "state_attr": state_attr})
        context: dict[str, Any] = {
            **self._registry,
            "is_number": _is_number,
            "states": _StatesProxy(states),
            "state_attr": state_attr,
            "is_state": is_state,
            "is_state_attr": is_state_attr,
            "has_value": has_value,
            "now": lambda: now,
            "utcnow": lambda: now.astimezone(timezone.utc),
            "today_at": today_at,
            "as_timestamp": as_timestamp,
            "as_datetime": as_datetime,
            "timedelta": timedelta,
            "float": _num(float),
            "int": _num(int),
            "bool": _bool,
            "iif": iif,
            "min": min,
            "max": max,
            "abs": abs,
            "round": round,
        }
        context.update(variables or {})
        try:
            return compiled.render(context)
        except UnsupportedFeature:
            raise
        except UndefinedError as err:
            raise UnsupportedFeature(f"Template uses something not available in simulation: {err}") from err
        except Exception as err:  # noqa: BLE001
            raise UnsupportedFeature(f"Template failed: {err}") from err

    def render_bool(self, template: str, states, now, variables=None) -> bool:
        result = self.render(template, states, now, variables).strip().lower()
        if result in ("true", "on", "yes", "1"):
            return True
        number = to_float(result)
        if number is not None:
            return number != 0
        return False


def template_uses_now(template: str) -> bool:
    return "now()" in template or "utcnow()" in template or "today_at" in template
