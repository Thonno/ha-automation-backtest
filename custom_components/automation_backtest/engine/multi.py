"""Several automations on the same history: how they touch each other.

Each automation is replayed on its own (on the real history); this module only
reads the results side by side:

- links: A's actions control an entity that B uses in a trigger or a condition
  (or B itself, e.g. automation.turn_off) -> A can start or stop B;
- shared: entities controlled by more than one of them;
- chains: a B run that started right after A's simulated command on one of the
  trigger entities of that run (A probably triggered B), or a B run blocked by a
  condition whose entity was last commanded by A;
- overrides: on a shared entity, B commands a different state after A did.
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import datetime, timedelta
from typing import Any

from .actions import controlled_entities
from .references import extract_entities
from .simulator import BLOCKED, EXECUTED, BacktestResult, normalize_automation
from .util import as_list, iso, parse_duration

CHAIN_WINDOW = timedelta(seconds=60)  # trigger fired at most this long after the command (+ its `for`)
CLOSE = timedelta(minutes=5)  # an override this soon after the other command is flagged
MAX_ITEMS = 200


def _trigger_entities(triggers: list[Any]) -> list[set[str]]:
    return [extract_entities(t) if isinstance(t, dict) else set() for t in triggers]


def _trigger_for(trigger: Any) -> timedelta:
    if not isinstance(trigger, dict):
        return timedelta(0)
    try:
        return parse_duration(trigger.get("for")) or timedelta(0)
    except Exception:  # noqa: BLE001 - templates and odd values: no extra delay
        return timedelta(0)


def condition_at(conditions: list[Any], path: str | None) -> Any:
    """The condition config at a trace path such as condition/1/conditions/0."""
    if not path:
        return None
    parts = path.split("/")
    if parts[0] != "condition":
        return None
    node: Any = conditions
    for part in parts[1:]:
        if part.isdigit():
            items = as_list(node)
            idx = int(part)
            if idx >= len(items):
                return None
            node = items[idx]
        elif isinstance(node, dict) and part in node:
            node = node[part]
        else:
            return None
    return node


def _effects(result: BacktestResult) -> list[tuple[datetime, str, str, int]]:
    """(time, entity, state, run index) of every simulated command of executed runs."""
    out = []
    for idx, run in enumerate(result.runs):
        if run.status != EXECUTED:
            continue
        for step in run.actions or []:
            for eid, state in step.effects.items():
                out.append((step.time, eid, state, idx))
    return out


def interactions(items: list[dict[str, Any]], tz) -> dict[str, Any]:
    """items: [{"id": automation entity_id, "config": resolved config, "result": BacktestResult}]."""
    info = []
    for item in items:
        triggers, conditions = normalize_automation(item["config"])
        info.append({
            "id": item.get("id"),
            "controlled": set(controlled_entities(item["config"])),
            "triggers": triggers,
            "trigger_entities": _trigger_entities(triggers),
            "conditions": conditions,
            "condition_entities": extract_entities({"conditions": conditions}),
            "effects": _effects(item["result"]),
            "result": item["result"],
        })

    # --- static links ---------------------------------------------------------
    links = []
    for i, a in enumerate(info):
        for j, b in enumerate(info):
            if i == j:
                continue
            on_trigger = a["controlled"] & set().union(*b["trigger_entities"]) if b["trigger_entities"] else set()
            for kind, ents in (
                ("trigger", on_trigger),
                ("condition", a["controlled"] & b["condition_entities"]),
                ("automation", a["controlled"] & ({b["id"]} if b["id"] else set())),
            ):
                if ents:
                    links.append({"from": i, "to": j, "kind": kind, "entities": sorted(ents)})

    shared: dict[str, list[int]] = {}
    for i, a in enumerate(info):
        for eid in a["controlled"]:
            shared.setdefault(eid, []).append(i)
    shared = {eid: owners for eid, owners in sorted(shared.items()) if len(owners) > 1}

    # all commands per entity, in time order: (time, automation, state)
    commands: dict[str, list[tuple[datetime, int, str]]] = {}
    for i, a in enumerate(info):
        for when, eid, state, _run in a["effects"]:
            commands.setdefault(eid, []).append((when, i, state))
    for seq in commands.values():
        seq.sort(key=lambda c: (c[0], c[1]))
    times = {eid: [c[0] for c in seq] for eid, seq in commands.items()}

    def last_command(eid: str, before: datetime) -> tuple[datetime, int, str] | None:
        seq = commands.get(eid)
        if not seq:
            return None
        pos = bisect_right(times[eid], before) - 1
        return seq[pos] if pos >= 0 else None

    # --- chains -------------------------------------------------------------------
    chains = []
    for j, b in enumerate(info):
        for idx, run in enumerate(b["result"].runs):
            if run.trigger_index is None or run.trigger_index >= len(b["triggers"]):
                continue
            if run.status == BLOCKED and run.blocked_by is not None:
                node = condition_at(b["conditions"], run.blocked_by.path)
                ents = extract_entities(node) if node is not None else set()
                best = None
                for eid in ents:
                    cmd = last_command(eid, run.time)
                    if cmd and cmd[1] != j and (best is None or cmd[0] > best[1][0]):
                        best = (eid, cmd)
                if best:
                    eid, (when, i, state) = best
                    chains.append(_chain("blocked", i, j, eid, state, when, run, idx, tz))
            ents = b["trigger_entities"][run.trigger_index]
            limit = CHAIN_WINDOW + _trigger_for(b["triggers"][run.trigger_index])
            best = None
            for eid in ents:
                cmd = last_command(eid, run.time)
                if cmd and cmd[1] != j and run.time - cmd[0] <= limit and (best is None or cmd[0] > best[1][0]):
                    best = (eid, cmd)
            if best:
                eid, (when, i, state) = best
                chains.append(_chain("triggered", i, j, eid, state, when, run, idx, tz))
    chains.sort(key=lambda c: c["time"])

    # --- overrides on shared entities ----------------------------------------------
    overrides = []
    for eid in shared:
        prev = None
        for when, i, state in commands.get(eid, []):
            if prev and prev[1] != i and prev[2] != state:
                delta = when - prev[0]
                overrides.append({
                    "entity": eid,
                    "first": prev[1], "first_time": iso(prev[0].astimezone(tz)), "first_state": prev[2],
                    "then": i, "time": iso(when.astimezone(tz)), "state": state,
                    "delta_seconds": int(delta.total_seconds()),
                    "close": delta <= CLOSE,
                })
            prev = (when, i, state)
    overrides.sort(key=lambda o: o["time"])
    close = [o for o in overrides if o["close"]]
    # conflicts (close ones) are never cut by the cap of the ordinary hand-overs
    shown = sorted(close[:MAX_ITEMS] + [o for o in overrides if not o["close"]][:MAX_ITEMS], key=lambda o: o["time"])

    return {
        "links": links,
        "shared": shared,
        "chains": chains[:MAX_ITEMS],
        "overrides": shown,
        "counts": {"chains": len(chains), "overrides": len(overrides), "close_overrides": len(close)},
    }


def _chain(kind, i, j, eid, state, when, run, idx, tz) -> dict[str, Any]:
    return {
        "kind": kind, "from": i, "to": j, "entity": eid, "state": state,
        "cause": iso(when.astimezone(tz)), "time": iso(run.time.astimezone(tz)),
        "status": run.status, "run": idx, "description": run.description,
    }


__all__ = ["CHAIN_WINDOW", "CLOSE", "condition_at", "interactions"]
