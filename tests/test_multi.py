from datetime import timezone

from conftest import ts
from engine import backtest, interactions
from engine.multi import condition_at

START, END = ts("2026-11-10 00:00"), ts("2026-11-11 00:00")
UTC = timezone.utc

HISTORY = [
    ("input_boolean.morning", "2026-11-09 23:00", "off"),
    ("input_boolean.morning", "2026-11-10 07:00", "on"),
    ("input_boolean.night", "2026-11-09 23:00", "off"),
    ("input_boolean.night", "2026-11-10 22:00", "on"),
    ("input_boolean.check", "2026-11-09 23:00", "off"),
    ("input_boolean.check", "2026-11-10 23:00", "on"),
    ("cover.blind", "2026-11-09 23:00", "closed"),
    ("cover.blind", "2026-11-10 07:00:02", "open"),
    ("cover.blind", "2026-11-10 22:00:03", "closed"),
    ("light.xmas", "2026-11-09 23:00", "on"),
]


def on(entity):
    return [{"trigger": "state", "entity_id": entity, "to": "on"}]


OPEN = {"triggers": on("input_boolean.morning"),
        "actions": [{"action": "cover.open_cover", "target": {"entity_id": "cover.blind"}}]}
NIGHT = {"triggers": on("input_boolean.night"),
         "actions": [{"action": "light.turn_off", "target": {"entity_id": "light.xmas"}},
                     {"action": "cover.close_cover", "target": {"entity_id": "cover.blind"}}]}
LIGHTS = {"triggers": [{"trigger": "state", "entity_id": "cover.blind", "to": "closed"}],
          "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.xmas"}},
                      {"action": "automation.turn_off", "target": {"entity_id": "automation.open"}}]}
CHECK = {"triggers": on("input_boolean.check"),
         "conditions": [{"condition": "and", "conditions": [
             {"condition": "state", "entity_id": "cover.blind", "state": "open"}]}],
         "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.xmas"}}]}


def run_all(make_history, configs):
    store = make_history(HISTORY)
    items = [{"id": f"automation.{name}", "config": cfg, "result": backtest(cfg, store, START, END)}
             for name, cfg in configs]
    return interactions(items, UTC)


def test_links_and_shared(make_history):
    out = run_all(make_history, [("open", OPEN), ("night", NIGHT), ("lights", LIGHTS)])
    links = {(lk["from"], lk["to"], lk["kind"]): lk["entities"] for lk in out["links"]}
    assert links[(0, 2, "trigger")] == ["cover.blind"]
    assert links[(1, 2, "trigger")] == ["cover.blind"]
    assert links[(2, 0, "automation")] == ["automation.open"]
    assert (2, 1, "trigger") not in links
    assert out["shared"] == {"cover.blind": [0, 1], "light.xmas": [1, 2]}


def test_chain_and_overrides(make_history):
    out = run_all(make_history, [("open", OPEN), ("night", NIGHT), ("lights", LIGHTS)])
    chains = [(c["kind"], c["from"], c["to"], c["entity"], c["time"][11:19]) for c in out["chains"]]
    assert chains == [("triggered", 1, 2, "cover.blind", "22:00:03")]
    over = [(o["entity"], o["first"], o["then"], o["state"], o["close"]) for o in out["overrides"]]
    assert ("cover.blind", 0, 1, "closed", False) in over
    assert ("light.xmas", 1, 2, "on", True) in over
    assert out["counts"]["close_overrides"] == 1


def test_blocked_by_other_automation(make_history):
    out = run_all(make_history, [("open", OPEN), ("night", NIGHT), ("check", CHECK)])
    blocked = [c for c in out["chains"] if c["kind"] == "blocked"]
    assert len(blocked) == 1
    assert (blocked[0]["from"], blocked[0]["to"], blocked[0]["state"]) == (1, 2, "closed")
    assert blocked[0]["time"][11:16] == "23:00"


def test_condition_at():
    conds = CHECK["conditions"]
    assert condition_at(conds, "condition/0/conditions/0")["entity_id"] == "cover.blind"
    assert condition_at(conds, "condition/3") is None
    assert condition_at(conds, "action/0") is None


def test_effects_in_step_dict(make_history):
    result = backtest(NIGHT, make_history(HISTORY), START, END)
    step = result.runs[0].actions[1].as_dict(UTC)
    assert step["effects"] == {"cover.blind": "closed"}


def test_close_overrides_survive_the_cap(make_history, monkeypatch):
    import engine.multi as multi
    monkeypatch.setattr(multi, "MAX_ITEMS", 1)
    out = run_all(make_history, [("open", OPEN), ("night", NIGHT), ("lights", LIGHTS)])
    assert out["counts"]["overrides"] == 2
    assert [o["close"] for o in out["overrides"]] == [False, True]
