"""for_each over TRVs with area-based window check (like 'Riscaldamento - Sync TRV')."""

from conftest import ts
from engine import backtest, extract_entities
from engine.actions import controlled_entities
from engine.history import SimulatedStates
from engine.templates import AreaIndex, TemplateRenderer

START, END = ts("2026-11-10 00:00"), ts("2026-11-10 12:00")

AREAS = AreaIndex(
    entity_area={
        "climate.trv_cucina": "cucina",
        "climate.trv_soggiorno": "soggiorno",
        "climate.trv_studio": "studio",
        "binary_sensor.finestra_cucina": "cucina",
        "binary_sensor.movimento_cucina": "cucina",
    },
    entity_device={"climate.trv_cucina": "dev1"},
    device_area={"dev1": "cucina"},
    names={"cucina": "Cucina", "soggiorno": "Soggiorno", "studio": "Studio"},
)

CONDITION = (
    "{% set aperte = area_entities(area_id(repeat.item)) | select('match','binary_sensor\\\\.') "
    "| select('is_state','on') | list %}"
    "{% set finestre = aperte | select('is_state_attr','device_class','window') | list %}"
    "{{ state_attr(repeat.item,'temperature') | float(0) != target_temp | float(0) "
    "and not (repeat.item.startswith('climate.trv_') and finestre | count > 0) }}"
)

CONFIG = {
    "triggers": [{"trigger": "state", "entity_id": "input_select.preset"}],
    "variables": {"target_temp": "{{ 20 }}"},
    "actions": [
        {
            "repeat": {
                "for_each": ["climate.trv_cucina", "climate.trv_soggiorno", "climate.trv_studio"],
                "sequence": [
                    {"condition": "template", "alias": "check", "value_template": CONDITION},
                    {
                        "action": "climate.set_temperature",
                        "target": {"entity_id": "{{ repeat.item }}"},
                        "data": {"temperature": "{{ target_temp }}"},
                        "continue_on_error": True,
                    },
                ],
            }
        }
    ],
}

ROWS = [
    ("input_select.preset", "2026-11-09 23:00", "eco"),
    ("input_select.preset", "2026-11-10 08:00", "comfort"),
    ("climate.trv_cucina", "2026-11-09 23:00", "heat", {"temperature": 17}),
    ("climate.trv_soggiorno", "2026-11-09 23:00", "heat", {"temperature": 17}),
    ("climate.trv_studio", "2026-11-09 23:00", "unavailable", {}),
    ("binary_sensor.finestra_cucina", "2026-11-09 23:00", "on", {"device_class": "window"}),
    ("binary_sensor.movimento_cucina", "2026-11-09 23:00", "on", {"device_class": "motion"}),
]


def _run(make_history):
    store = make_history(ROWS)
    store.areas = AREAS
    return backtest(CONFIG, store, START, END)


def test_each_item_is_shown_and_a_false_condition_ends_only_its_iteration(make_history):
    result = _run(make_history)
    steps = result.runs[0].actions
    rows = [(s.kind, s.label, s.result) for s in steps]
    assert ("iteration", "climate.trv_cucina", "done") in rows
    assert ("iteration", "climate.trv_soggiorno", "done") in rows
    assert ("iteration", "climate.trv_studio", "done") in rows
    # cucina: window open -> condition false, but the loop goes on
    i = rows.index(("iteration", "climate.trv_cucina", "done"))
    assert rows[i + 1] == ("condition", "check", "skipped")
    # soggiorno: set to 20
    j = rows.index(("iteration", "climate.trv_soggiorno", "done"))
    assert rows[j + 2][0] == "service" and rows[j + 2][2] == "done"
    assert "climate.trv_soggiorno" in steps[j + 2].detail
    # studio: unavailable -> Home Assistant skips it
    k = rows.index(("iteration", "climate.trv_studio", "done"))
    assert rows[k + 2][2] == "skipped"
    assert "unavailable" in steps[k + 2].detail


def test_for_each_items_are_controlled_and_their_history_loaded():
    assert controlled_entities(CONFIG) == ["climate.trv_cucina", "climate.trv_soggiorno", "climate.trv_studio"]
    found = extract_entities(CONFIG, include_actions=True)
    assert {"climate.trv_cucina", "climate.trv_studio"} <= found
    assert "climate.trv_" not in found  # a string prefix, not an entity


def test_area_functions_and_tests(make_history):
    store = make_history(ROWS)
    states = SimulatedStates(store, START)
    r = TemplateRenderer(None, AREAS)
    assert r.render("{{ area_id('climate.trv_cucina') }}", states, START) == "cucina"
    assert r.render("{{ area_id('Cucina') }}", states, START) == "cucina"
    assert r.render("{{ area_name('climate.trv_soggiorno') }}", states, START) == "Soggiorno"
    assert r.render("{{ 'climate.trv_cucina' | area_name }}", states, START) == "Cucina"
    assert r.render("{{ device_id('climate.trv_cucina') }}", states, START) == "dev1"
    assert r.render("{{ area_devices('cucina') }}", states, START) == "['dev1']"
    assert r.render(
        "{{ area_entities('Cucina') | select('is_state', 'on') | select('is_state_attr', 'device_class', 'window') | list }}",
        states, START,
    ) == "['binary_sensor.finestra_cucina']"
    assert r.render("{{ area_entities(area_id('climate.nope')) }}", states, START) == "[]"
    assert AREAS.neighbours({"climate.trv_cucina"}) == {
        "climate.trv_cucina", "binary_sensor.finestra_cucina", "binary_sensor.movimento_cucina"
    }


def test_condition_in_choose_branch_ends_only_the_branch(make_history):
    config = {
        "triggers": [{"trigger": "state", "entity_id": "input_select.preset"}],
        "actions": [
            {"choose": [{"conditions": [], "sequence": [{"condition": "template", "value_template": "{{ false }}"}]}]},
            {"action": "climate.set_temperature", "target": {"entity_id": "climate.trv_soggiorno"},
             "data": {"temperature": 21}},
        ],
    }
    result = backtest(config, make_history(ROWS), START, END)
    assert result.runs[0].actions[-1].kind == "service"
    assert result.runs[0].actions[-1].result == "done"
