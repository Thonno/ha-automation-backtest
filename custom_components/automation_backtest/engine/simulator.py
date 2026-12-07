"""Replay an automation config over recorded history without executing actions."""

from __future__ import annotations

import ast
import heapq
from dataclasses import dataclass, field
from datetime import datetime, timezone, tzinfo
from typing import Any

from .actions import ActionSimulator, Step, Timeline, action_list, controlled_entities, dry_run
from .conditions import ConditionTrace, EvalContext, evaluate_conditions
from .history import HistoryStore, SimulatedStates, StateChange, StateSnapshot
from .templates import TemplateRenderer
from .triggers import BaseTrigger, Firing, TriggerOutput, build_trigger
from .util import UnsupportedFeature, as_list, iso

EXECUTED = "executed"
BLOCKED = "blocked"
UNCERTAIN = "uncertain"

# Ordering for events that share a timestamp: timers and schedules first
# (they represent time passing up to this instant), then state changes.
_PRIO_DOWNTIME, _PRIO_TIMER, _PRIO_SCHEDULED, _PRIO_CHANGE = -1, 0, 1, 2


@dataclass
class Run:
    time: datetime
    trigger_index: int
    trigger_id: str
    trigger_platform: str
    description: str
    status: str
    conditions: list[ConditionTrace] = field(default_factory=list)
    variables: dict[str, Any] = field(default_factory=dict, repr=False)
    actions: list[Step] = field(default_factory=list)
    action_note: str | None = None

    @property
    def blocked_by(self) -> ConditionTrace | None:
        for trace in self.conditions:
            if trace.result is False and trace.condition not in ("and", "or", "not"):
                return trace
        for trace in self.conditions:
            if trace.result is False:
                return trace
        return None

    @property
    def uncertain_because(self) -> ConditionTrace | None:
        return next((t for t in self.conditions if t.result is None), None)

    def as_dict(self, tz: tzinfo) -> dict[str, Any]:
        out: dict[str, Any] = {
            "time": iso(self.time.astimezone(tz)),
            "status": self.status,
            "trigger": {
                "index": self.trigger_index,
                "id": self.trigger_id,
                "platform": self.trigger_platform,
                "description": self.description,
            },
            "conditions": [t.as_dict() for t in self.conditions],
        }
        if self.status == BLOCKED and self.blocked_by:
            out["blocked_by"] = self.blocked_by.as_dict()
        if self.status == UNCERTAIN and self.uncertain_because:
            out["uncertain_because"] = self.uncertain_because.as_dict()
        if self.actions:
            out["actions"] = [s.as_dict(tz) for s in self.actions]
        if self.action_note:
            out["action_note"] = self.action_note
        return out


@dataclass
class BacktestResult:
    start: datetime
    end: datetime
    tz: tzinfo
    runs: list[Run] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    unsupported_triggers: list[dict[str, Any]] = field(default_factory=list)
    downtime: list[tuple[datetime, datetime]] = field(default_factory=list)
    controlled: list[str] = field(default_factory=list)
    simulated: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def count(self, status: str) -> int:
        return sum(1 for r in self.runs if r.status == status)

    def summary(self) -> dict[str, int]:
        return {
            "triggered": len(self.runs),
            "executed": self.count(EXECUTED),
            "blocked": self.count(BLOCKED),
            "uncertain": self.count(UNCERTAIN),
        }

    def as_dict(self, include_runs: bool = True, max_runs: int | None = None) -> dict[str, Any]:
        runs = self.runs if max_runs is None else self.runs[:max_runs]
        out: dict[str, Any] = {
            "period": {"start": iso(self.start.astimezone(self.tz)), "end": iso(self.end.astimezone(self.tz))},
            "summary": self.summary(),
            "warnings": list(self.warnings),
            "unsupported_triggers": list(self.unsupported_triggers),
            "restarts": [
                {"stopped": iso(a.astimezone(self.tz)), "started": iso(b.astimezone(self.tz))}
                for a, b in self.downtime
            ],
            "controlled": list(self.controlled),
            "simulated": dict(self.simulated),
        }
        if include_runs:
            out["runs"] = [r.as_dict(self.tz) for r in runs]
            if max_runs is not None and len(self.runs) > max_runs:
                out["truncated"] = len(self.runs) - max_runs
        return out


def normalize_automation(config: dict[str, Any]) -> tuple[list[dict], list[Any]]:
    triggers = as_list(config.get("triggers", config.get("trigger")))
    conditions = as_list(config.get("conditions", config.get("condition")))
    return triggers, conditions


MAX_CHAIN = 20  # what-if: an automation run caused by this many simulated commands in a row = loop
MAX_SIMULATED_CHANGES = 20_000


@dataclass
class Loop:
    """A chain of simulated commands that kept triggering automations (what-if)."""

    time: datetime
    chain: list[int]  # automation indexes, oldest first
    entity_id: str
    count: int = 1  # how many times the same automations looped

    def as_dict(self, tz: tzinfo) -> dict[str, Any]:
        return {"time": iso(self.time.astimezone(tz)), "chain": list(self.chain), "entity": self.entity_id,
                "count": self.count}


@dataclass
class GroupResult:
    results: list[BacktestResult]
    loops: list[Loop] = field(default_factory=list)
    simulated: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    truncated: bool = False


def backtest(
    config: dict[str, Any],
    history: HistoryStore,
    start: datetime,
    end: datetime,
    tz: tzinfo = timezone.utc,
    downtime: list[tuple[datetime, datetime]] | None = None,
    sun: Any = None,
    events: list[Any] | None = None,
) -> BacktestResult:
    """Replay `config` over [start, end] and report every would-be run.

    `downtime` lists (stopped, started) intervals in which Home Assistant was
    not running automations (restarts). Like the real thing, triggers do not
    fire then, pending `for:` timers are lost, and triggers re-attach to the
    current states once HA has started again.
    """
    return _replay([config], history, start, end, tz, downtime, sun, events, shared=False).results[0]


def backtest_group(
    configs: list[dict[str, Any]],
    history: HistoryStore,
    start: datetime,
    end: datetime,
    tz: tzinfo = timezone.utc,
    downtime: list[tuple[datetime, datetime]] | None = None,
    sun: Any = None,
    events: list[Any] | None = None,
) -> GroupResult:
    """What-if: several automations in one simulated world.

    The actions of each run are simulated as soon as it fires, and the commands
    they send become state changes that every automation sees (triggers,
    conditions, templates). `history` should not contain the real effects of
    these automations any more (see runner), or they would count twice.
    """
    return _replay(configs, history, start, end, tz, downtime, sun, events, shared=True)


class _Unit:
    def __init__(self, idx: int, config: dict[str, Any], result: BacktestResult) -> None:
        self.idx = idx
        self.config = config
        self.result = result
        self.conditions: list[Any] = []
        self.triggers: list[BaseTrigger] = []
        self.disabled: set[int] = set()
        self.sim: ActionSimulator | None = None


def _replay(configs, history, start, end, tz, downtime, sun, events, shared: bool) -> GroupResult:
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("start and end must be timezone-aware")
    if end <= start:
        raise ValueError("end must be after start")

    windows = sorted(
        (a, b) for a, b in (downtime or []) if b > start and a <= end and b > a
    )
    renderer = TemplateRenderer(tz, getattr(history, "areas", None))
    states = SimulatedStates(history, start)
    ctx = EvalContext(states=states, now=start, tz=tz, renderer=renderer, sun=sun)
    group = GroupResult(results=[])

    timeline = None
    if shared:
        targets = sorted({e for c in configs if action_list(c) for e in controlled_entities(c)})
        timeline = Timeline(history, targets, start, merged=True)

    units: list[_Unit] = []
    for idx, config in enumerate(configs):
        result = BacktestResult(start=start, end=end, tz=tz, downtime=windows)
        group.results.append(result)
        unit = _Unit(idx, config, result)
        units.append(unit)
        raw_triggers, unit.conditions = normalize_automation(config)
        if not raw_triggers:
            result.warnings.append("Automation has no triggers")
            continue
        for t_idx, raw in enumerate(raw_triggers):
            if not isinstance(raw, dict):
                result.unsupported_triggers.append({"index": t_idx, "reason": "invalid trigger"})
                continue
            if raw.get("enabled") is False:
                continue
            try:
                trig = build_trigger(raw, t_idx)
                trig.on_start(ctx)
            except UnsupportedFeature as err:
                result.unsupported_triggers.append(
                    {"index": t_idx, "platform": raw.get("trigger") or raw.get("platform"), "reason": str(err)}
                )
                continue
            unit.triggers.append(trig)
        if not unit.triggers:
            result.warnings.append("None of the triggers can be simulated")
        if shared and action_list(config):
            unit.sim = ActionSimulator(config, history, start, end, tz, sun, timeline=timeline)

    queue: list[tuple] = []
    seq = 0
    stops_or_starts: list[Any] = []

    def push(when: datetime, prio: int, payload: tuple) -> None:
        nonlocal seq
        seq += 1
        heapq.heappush(queue, (when, prio, seq, payload))

    for change in history.changes_between(start, end):
        push(change.time, _PRIO_CHANGE, ("change", change, ()))
    for event in events or []:
        if start < event.time <= end:
            # stop is handled with the 'down' marker, started with the 'up' marker
            if event.event_type in ("homeassistant_stop", "homeassistant_started"):
                stops_or_starts.append(event)
            else:
                push(event.time, _PRIO_CHANGE, ("event", event))
    for unit in units:
        for trig in unit.triggers:
            try:
                for when in trig.scheduled_times(start, end, tz):
                    push(when, _PRIO_SCHEDULED, ("scheduled", unit, trig))
            except UnsupportedFeature as err:
                unit.result.unsupported_triggers.append(
                    {"index": trig.index, "platform": trig.platform, "reason": str(err)}
                )
                unit.disabled.add(trig.index)

    chain: tuple[int, ...] = ()  # what-if: automations that led to the change being handled
    simulated_changes = 0
    looped: dict[tuple[int, ...], Loop] = {}
    cur_entity = ""

    def act(unit: _Unit, run: Run, run_chain: tuple[int, ...]) -> None:
        """What-if: simulate the actions now and queue their commands as state changes."""
        nonlocal simulated_changes
        if unit.sim is None or run.status != EXECUTED:
            return
        if len(run_chain) >= MAX_CHAIN:
            key = tuple(sorted(set(run_chain) | {unit.idx}))
            run.action_note = "loop"
            if key in looped:
                looped[key].count += 1
            else:
                looped[key] = Loop(run.time, list(run_chain[-8:]) + [unit.idx], cur_entity)
                group.loops.append(looped[key])
            return
        run_idx = len(unit.result.runs) - 1
        mark = len(timeline.log)
        steps, note = unit.sim.simulate(unit.idx * 1_000_000 + run_idx, run.time, run.variables)
        run.actions, run.action_note = steps, note
        for when_w, eid, snap in timeline.log[mark:]:
            if simulated_changes >= MAX_SIMULATED_CHANGES:
                group.truncated = True
                return
            simulated_changes += 1
            push(when_w, _PRIO_CHANGE, ("sim", eid, run_chain + (unit.idx,), snap))

    def handle(unit: _Unit, trig: BaseTrigger, output: TriggerOutput) -> None:
        for timer in output.timers:
            if timer.time <= end:
                push(timer.time, _PRIO_TIMER, ("timer", unit, trig, timer.key, timer.token))
        for firing in output.firings:
            run = _evaluate_run(trig, firing, unit.conditions, ctx, unit.config)
            unit.result.runs.append(run)
            if shared:
                act(unit, run, chain)

    def safe(unit: _Unit, trig: BaseTrigger, fn, *args) -> None:
        if trig.index in unit.disabled:
            return
        try:
            handle(unit, trig, fn(*args))
        except UnsupportedFeature as err:
            unit.disabled.add(trig.index)
            unit.result.warnings.append(
                f"Trigger {trig.index} ({trig.platform}) stopped at {iso(ctx.now.astimezone(tz))}: {err}"
            )

    def each(fn, *args) -> None:
        for unit in units:
            for trig in unit.triggers:
                safe(unit, trig, getattr(trig, fn), *args)

    offline = False
    for down, up in windows:
        if down <= start < up:
            offline = True
        else:
            push(down, _PRIO_DOWNTIME, ("down",))
        if up <= end:
            push(up, _PRIO_DOWNTIME, ("up",))

    def rearm(unit: _Unit, trig: BaseTrigger) -> None:
        if trig.index in unit.disabled:
            return
        try:
            trig.rearm(ctx)
        except UnsupportedFeature as err:
            unit.disabled.add(trig.index)
            unit.result.warnings.append(f"Trigger {trig.index} ({trig.platform}) could not re-arm: {err}")

    while queue:
        when, _prio, _seq, payload = heapq.heappop(queue)
        ctx.now = when
        kind = payload[0]
        chain = ()
        cur_entity = ""
        if kind == "down":
            for event in stops_or_starts:  # clean stop: shutdown triggers still run
                if event.event_type == "homeassistant_stop" and abs((event.time - when).total_seconds()) < 1:
                    each("on_event", event, ctx)
            offline = True
            for unit in units:
                for trig in unit.triggers:
                    trig.cancel_pending()
        elif kind == "up":
            offline = False
            for unit in units:
                for trig in unit.triggers:
                    rearm(unit, trig)
            for event in stops_or_starts:
                if event.event_type == "homeassistant_started" and abs((event.time - when).total_seconds()) < 1:
                    each("on_event", event, ctx)
        elif kind == "event":
            if not offline:
                each("on_event", payload[1], ctx)
        elif kind in ("change", "sim"):
            if kind == "change":
                change = payload[1]
                if timeline is not None and change.entity_id in timeline:
                    # what the automations wrote may differ: compare with the simulated state
                    change = _apply_write(states, change.entity_id, change.new, when)
            else:
                _, eid, chain, snap = payload
                change = _apply_write(states, eid, snap, when) if timeline.holds(eid, snap) else None
            if change is None:
                continue
            cur_entity = change.entity_id
            states.apply(change)
            if not offline:
                each("on_change", change, ctx)
        elif offline:
            continue  # time triggers and 'for:' timers do not run while HA is down
        elif kind == "scheduled":
            _, unit, trig = payload
            safe(unit, trig, trig.on_scheduled, ctx)
        else:  # timer
            _, unit, trig, key, token = payload
            safe(unit, trig, trig.on_timer, key, token, ctx)

    for unit in units:
        result = unit.result
        result.runs.sort(key=lambda r: (r.time, r.trigger_index))
        if not action_list(unit.config):
            continue
        if shared:
            result.controlled = unit.sim.targets if unit.sim else []
            continue
        sim, outcomes = dry_run(unit.config, result.runs, history, start, end, tz, sun)
        for run, (steps, note) in zip(result.runs, outcomes):
            run.actions, run.action_note = steps, note
        result.controlled = sim.targets
        result.simulated = sim.series()
    if timeline is not None:
        group.simulated = {eid: timeline.series(eid, end, tz) for eid in timeline._times}
        for result in group.results:
            result.simulated = {eid: group.simulated[eid] for eid in result.controlled if eid in group.simulated}
    return group


def _apply_write(states: SimulatedStates, entity_id: str, new: StateSnapshot | None, when: datetime) -> StateChange | None:
    """The change one write makes to the simulated state machine, or None if nothing changes."""
    if new is None:
        return None
    old = states.get(entity_id)
    if old is not None and old.state == new.state and old.attributes == new.attributes:
        return None
    if old is not None and old.state == new.state:
        new = StateSnapshot(new.entity_id, new.state, new.attributes, old.last_changed, when)
    elif new.last_updated != when:
        new = StateSnapshot(new.entity_id, new.state, new.attributes, when, when)
    return StateChange(when, entity_id, old, new)


def wanted_event_types(config: dict[str, Any]) -> set[str]:
    """Recorded event types the triggers of `config` listen to."""
    wanted: set[str] = set()
    for idx, raw in enumerate(as_list(config.get("triggers", config.get("trigger")))):
        if not isinstance(raw, dict) or raw.get("enabled") is False:
            continue
        try:
            wanted |= set(build_trigger(raw, idx).event_types)
        except UnsupportedFeature:
            continue
    if wanted & {"homeassistant_stop", "homeassistant_started"}:
        wanted |= {"homeassistant_stop", "homeassistant_started"}
    return wanted


def _native(text: str) -> Any:
    """Like Home Assistant's native types: '20.0' -> 20.0, "['a']" -> ['a'], 'on' stays 'on'."""
    try:
        value = ast.literal_eval(text.strip())
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return text
    return text if isinstance(value, str) else value


def _render_value(value: Any, ctx: EvalContext, variables: dict[str, Any]) -> Any:
    if isinstance(value, str) and ("{{" in value or "{%" in value):
        return _native(ctx.renderer.render(value, ctx.states, ctx.now, variables))
    if isinstance(value, dict):
        return {k: _render_value(v, ctx, variables) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_value(v, ctx, variables) for v in value]
    return value


def _automation_variables(config: dict[str, Any] | None, firing: Firing, ctx: EvalContext) -> dict[str, Any]:
    """trigger_variables + variables of the automation, rendered in order after the trigger.

    One that cannot be rendered stays undefined: a template using it is then 'not simulated'."""
    variables = dict(firing.variables)
    for key in ("trigger_variables", "variables"):
        block = (config or {}).get(key)
        if not isinstance(block, dict):
            continue
        for name, value in block.items():
            try:
                variables[name] = _render_value(value, ctx, variables)
            except UnsupportedFeature:
                variables.pop(name, None)
    return variables


def _evaluate_run(trig: BaseTrigger, firing: Firing, conditions: list, ctx: EvalContext,
                  config: dict[str, Any] | None = None) -> Run:
    variables = _automation_variables(config, firing, ctx)
    ctx.variables = variables
    try:
        passed, traces = evaluate_conditions(conditions, ctx)
    finally:
        ctx.variables = {}
    status = EXECUTED if passed is True else BLOCKED if passed is False else UNCERTAIN
    return Run(
        time=firing.time,
        trigger_index=trig.index,
        trigger_id=trig.trigger_id,
        trigger_platform=trig.platform,
        description=firing.description,
        status=status,
        conditions=traces,
        variables=variables,
    )
