from conftest import ts
from engine import backtest, backtest_group

START, END = ts("2026-11-10 00:00"), ts("2026-11-11 00:00")

BASE = [
    ("input_boolean.night", "2026-11-09 23:00", "off"),
    ("input_boolean.night", "2026-11-10 22:00", "on"),
    ("cover.blind", "2026-11-09 23:00", "open"),  # the real closing is not in the history
    ("light.xmas", "2026-11-09 23:00", "off"),
    ("switch.a", "2026-11-09 23:00", "off"),
    ("switch.b", "2026-11-09 23:00", "off"),
    ("input_boolean.kick", "2026-11-09 23:00", "off"),
    ("input_boolean.kick", "2026-11-10 08:00", "on"),
]

NIGHT = {"triggers": [{"trigger": "state", "entity_id": "input_boolean.night", "to": "on"}],
         "actions": [{"action": "cover.close_cover", "target": {"entity_id": "cover.blind"}}]}
LIGHTS = {"triggers": [{"trigger": "state", "entity_id": "cover.blind", "to": "closed"}],
          "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.xmas"}}]}


def test_actions_of_one_trigger_another(make_history):
    history = make_history(BASE)
    assert backtest(LIGHTS, history, START, END).runs == []  # alone: the blind never closes
    group = backtest_group([NIGHT, LIGHTS], history, START, END)
    night, lights = group.results
    assert [r.status for r in night.runs] == ["executed"]
    assert [(r.time.strftime("%H:%M"), r.status) for r in lights.runs] == [("22:00", "executed")]
    assert lights.runs[0].actions[0].effects == {"light.xmas": "on"}
    assert [p["s"] for p in group.simulated["light.xmas"]] == ["off", "on"]
    assert group.loops == []


def test_conditions_see_the_other_automation(make_history):
    check = {"triggers": [{"trigger": "time", "at": "23:00:00"}],
             "conditions": [{"condition": "state", "entity_id": "cover.blind", "state": "open"}],
             "actions": [{"action": "light.turn_off", "target": {"entity_id": "light.xmas"}}]}
    history = make_history(BASE)
    assert backtest(check, history, START, END).runs[0].status == "executed"
    group = backtest_group([NIGHT, check], history, START, END)
    assert group.results[1].runs[0].status == "blocked"


PING = {"triggers": [{"trigger": "state", "entity_id": ["input_boolean.kick", "switch.b"]}],
        "actions": [{"action": "switch.toggle", "target": {"entity_id": "switch.a"}}], "mode": "queued"}
PONG = {"triggers": [{"trigger": "state", "entity_id": "switch.a"}],
        "actions": [{"action": "switch.toggle", "target": {"entity_id": "switch.b"}}], "mode": "queued"}


def test_feedback_loop_is_stopped_and_reported(make_history):
    group = backtest_group([PING, PONG], make_history(BASE), START, END)
    assert len(group.loops) == 1
    loop = group.loops[0]
    assert set(loop.chain) == {0, 1}
    assert loop.time.strftime("%H:%M") == "08:00"
    assert any(r.action_note == "loop" for res in group.results for r in res.runs)
    assert len(group.results[0].runs) < 30


def test_fixing_the_loop_in_a_draft(make_history):
    fixed = {**PONG, "conditions": [{"condition": "state", "entity_id": "switch.a", "state": "on"}]}
    group = backtest_group([PING, fixed], make_history(BASE), START, END)
    assert group.loops == []
    # kick -> a on -> b on -> a off -> pong blocked (a is off)
    assert [r.status for r in group.results[1].runs] == ["executed", "blocked"]


def test_pinned_entity(make_history):
    history = make_history(BASE)
    history.pin("input_boolean.night", "off", ts("2026-01-01 00:00"))
    assert backtest(NIGHT, history, START, END).runs == []
    check = {"triggers": [{"trigger": "time", "at": "12:00:00"}],
             "conditions": [{"condition": "state", "entity_id": "input_boolean.night", "state": "off", "for": {"hours": 24}}]}
    assert backtest(check, history, START, END).runs[0].status == "executed"


def test_same_instant_commands_and_loop_through_delay(make_history):
    """Found on a real HA: C turns the light off, the draft of A turns it on again at the same instant."""
    rows = [("input_boolean.motion", "2026-11-09 23:00", "off"), ("input_boolean.motion", "2026-11-10 08:00", "on"),
            ("input_boolean.light", "2026-11-09 23:00", "off"), ("input_boolean.fan", "2026-11-09 23:00", "off")]
    on = lambda e: {"action": "input_boolean.turn_on", "target": {"entity_id": e}}  # noqa: E731
    off = lambda e: {"action": "input_boolean.turn_off", "target": {"entity_id": e}}  # noqa: E731
    a = {"triggers": [{"trigger": "state", "entity_id": "input_boolean.motion", "to": "on"},
                      {"trigger": "state", "entity_id": "input_boolean.light", "to": "off"}],
         "actions": [on("input_boolean.light")]}
    b = {"triggers": [{"trigger": "state", "entity_id": "input_boolean.light", "to": "on", "id": "on"},
                      {"trigger": "state", "entity_id": "input_boolean.light", "to": "off", "id": "off"}],
         "actions": [{"choose": [{"conditions": [{"condition": "trigger", "id": "on"}], "sequence": [on("input_boolean.fan")]}],
                      "default": [off("input_boolean.fan")]}], "mode": "queued"}
    c = {"triggers": [{"trigger": "state", "entity_id": "input_boolean.fan", "to": "on"}],
         "actions": [{"delay": {"minutes": 1}}, off("input_boolean.light")]}
    group = backtest_group([a, b, c], make_history(rows), START, END)
    assert len(group.results[2].runs) > 1  # the fan went off and on again at 08:01
    assert len(group.loops) == 1 and set(group.loops[0].chain) == {0, 1, 2}
