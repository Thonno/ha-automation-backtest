# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [2.1.0] - 2026-12-07

### Added
- **Filter by category**: the automation picker (and the list of the Together tab) can be filtered by your automation categories, or show only the uncategorized ones.
- **One row per item in `repeat: for_each`**: every item of the loop gets its own header in the simulated actions, so you can see what each one would have done (e.g. *TRV living room → 20°*, *TRV kitchen: window open, skipped*).
- **Area and device templates**: `area_id`, `area_name`, `area_entities`, `area_devices`, `device_id`, `device_entities` (from your registries), `regex_match/search/replace` and the tests `match`, `search`, `is_state`, `is_state_attr`, `has_value`, `is_number`, `contains` (e.g. `select('is_state', 'on')`). The history of the entities in the same areas is loaded when a template uses them.
- The automation's own `variables` (and `trigger_variables`) are rendered after the trigger, so conditions and actions can use them.

### Fixed
- A condition that is false inside `repeat`, `choose`, `if`, `sequence` or `parallel` now ends only that block (the next loop item still runs), as in Home Assistant, instead of the whole run. Inside a block it is shown as *Skipped*.
- A service call whose target comes from a template (e.g. `entity_id: "{{ repeat.item }}"`) is now simulated, and the `for_each` entities get their lanes.
- An unavailable target is shown as skipped (Home Assistant ignores it) instead of getting a simulated state.
- Fragments like `'climate.trv_'` in a template were taken for entities and gave a false *No recorded history* warning.

## [2.0.2] - 2026-11-29

### Fixed
- What-if: a loop was described by repeating the whole chain of automations; it now shows the cycle once (A → B → C → A).


## [2.0.1] - 2026-11-29

### Fixed
- What-if: two commands on the same entity at the same instant (e.g. one automation turns a light off and another turns it back on right away) were merged into the last one, so the automations triggered by the first change didn't run and some feedback loops were not detected. Every simulated command is now applied in order.


## [2.0.0] - 2026-11-29

### Added
- **What-if in the Together tab** ([#5](https://github.com/Thonno/ha-automation-backtest/issues/5), requested by @Aaroneisele55): tick *Simulate together* and the chosen automations run in one simulated world. The actions of each run are simulated as it starts, and the commands they send become state changes that every automation sees, so one automation can trigger or block another (in both directions). Their real commands are taken out of the recorded history, using the recorder's context ids, and replaced by the simulated ones.
- **Feedback loops** are detected: when the same automations keep triggering each other through simulated commands, the chain is stopped after 20 steps and reported with when it started, the entity and how many times it happened.
- **Try a change in the what-if**: edit one of the automations of the group (or build a new one, which joins the group) and see **before → after** for every automation: runs only before, only after, shifted, and the loops before and after the change. The simulated lanes of the controlled entities can be shown next to the real ones.
- **Fixed entities**: pin any entity to one value for the whole backtest instead of its recorded history, e.g. a configuration entity like `input_number.threshold` or `input_select.mode`. Conditions and templates see the fixed value; triggers on it don't fire. Available in every tab and as `overrides` in the `run` and `compare` actions and websocket commands.
- Websocket `automation_backtest/multi`: `whatif`, `draft` / `draft_yaml`, `draft_for`, `overrides`; the what-if response adds `loops`, `simulated`, `notes` and, with a draft, `before`.

### Fixed
- `now()` and `today_at()` in templates (conditions, template triggers, action data) used UTC instead of Home Assistant's time zone, so time-of-day templates were off by the UTC offset (e.g. one hour in Italy in winter). They now use local time, as in Home Assistant.

## [1.4.2] - 2026-11-29

### Changed
- **Together** tab: *Overrides* is now **Conflicting commands** and by default lists only the real conflicts (a shared entity set to a different state by another automation within 5 minutes). Ordinary hand-overs hours apart (e.g. a Night preset followed by the morning Comfort preset) are behind *Show all hand-overs*. Conflicts are never cut by the 200-item limit.
- A chain that starts within a second now reads "started right after" instead of "started 0 s after".

### Fixed
- Durations could read "10 h 60 min" instead of "11 h 0 min".
- Calling a script (`script.my_script`, `script.turn_on`) or `scene.turn_on` was shown as done ("no entity state to change"): it is now *not simulated*, as the README says, since what the script does is not replayed.
- Chart: the "· real" tag next to a controlled entity is shown only when its simulated lane is shown too (it was always there in the *Together* tab).


## [1.4.1] - 2026-11-29

### Fixed
- **Together** tab: the automation picked at the top of the panel did not count, so adding one more automation still said "Pick at least two automations". It is now always part of the list (shown as a chip, removable), and when you pick another one at the top it takes its place.


## [1.4.0] - 2026-11-29

### Added
- **Together tab: backtest several automations at once** ([#5](https://github.com/Thonno/ha-automation-backtest/issues/5), requested by @Aaroneisele55). Pick 2–6 saved automations: each one is replayed on the real history and all of them are shown on one timeline (one lane each, with the entities they watch and control), with a merged run list that can be filtered by automation.
- **Interactions** between the chosen automations:
  - *links* from the configuration: A controls an entity used in B's triggers or conditions, or turns B on/off;
  - entities controlled by more than one of them;
  - *chains* in the period: B started right after A's command on the entity of the trigger that fired (within 60 s plus the trigger's `for:`), or B was blocked by a condition on an entity last commanded by A;
  - *overrides*: B commands a shared entity to a different state after A did, flagged when it happens within 5 minutes.
  Clicking a time selects the run and zooms the chart on it.
- Websocket command `automation_backtest/multi`.
- Simulated action steps now include `effects` (entity → new state).


## [1.3.1] - 2026-11-24

### Fixed
- Draft editor on narrow screens: a trigger, condition or action whose header shows a long entity name pushed its ⋮ menu (and the drag handle) out of the card, so the menu could not be opened ([#4](https://github.com/Thonno/ha-automation-backtest/issues/4), reported by @Aaroneisele55). Long names are now shortened with an ellipsis, as in Home Assistant's own editor.

## [1.3.0] - 2026-11-23

### Added
- **Skip a condition for one backtest** ([#3](https://github.com/Thonno/ha-automation-backtest/issues/3), requested by @Aaroneisele55): a *Skip* button next to every failing condition in the run details, also inside the actions (`condition` steps, `if`, `choose`, `repeat while/until`). The backtest re-runs as if that condition were disabled, without touching the automation. Skipped conditions are listed above the results with *Restore* / *Restore all*, and they apply to *Compare* too (both versions).
- `skip_conditions` option for the `run` and `compare` actions (and websocket commands): a list of condition paths such as `condition/0` or `action/2/if/0`. The response includes `skipped_conditions`.

### Changed
- Action step paths now follow the configuration (`…/choose/0/sequence/1`, `…/repeat/sequence/0`, `…/parallel/0/sequence/0`).

### Fixed
- A disabled condition (`enabled: false`) inside `or` or `not` is now ignored, as in Home Assistant. Before it counted as passed, so an `or` with a disabled branch always passed.
- `enabled: false` on `and`/`or`/`not` shorthand conditions is no longer lost.

## [1.2.1] - 2026-11-20

### Added
- **All purpose-specific conditions of Home Assistant 2026.11**, including `select.is_option_selected` ([#1](https://github.com/Thonno/ha-automation-backtest/issues/1)) and `battery.is_charging` ([#2](https://github.com/Thonno/ha-automation-backtest/issues/2))reported by @Aaroneisele55. Also new: `battery.*`, `text.is_equal_to`, `climate.is_hvac_mode` / `is_target_temperature` / `is_target_humidity`, `humidifier.*`, `water_heater.*`, `counter.is_value`, `light.is_brightness`, `temperature.is_value`, `humidity.is_value`, `power.is_value`, `illuminance.*`, `moisture.*`, `air_quality.*`, `cover.<type>_is_open/closed`, `schedule.*`, `update.*`. Only `button.is_being_held` stays unsupported (the hold timing is not in the history).
- Numeric conditions convert units like Home Assistant does (°F/K → °C, kW → W, ppm ↔ µg/m³…) and ignore sensors that report a different unit than the one HA expects.
- GitHub issue templates: unsupported trigger/condition/action, bug report, feature request.
- CI workflow (`.github/workflows/validate.yml`): HACS validation, hassfest, pytest and `node --check` on the frontend.

### Fixed
- `motion`, `occupancy`, `moisture`, `vibration`, `illuminance`: the "not detected" conditions use HA's name `is_not_detected`.
- Purpose-specific conditions leave unavailable/unknown entities out of the *any/all* check, as HA does (before they counted as "not matching").
- `battery.*` conditions on a device or area also include its diagnostic entities, as HA does.
- Covers count as open while opening or closing (HA's `is_closed` attribute is used when present).

## [1.2.0] - 2026-11-20

### Added
- **Actions in the draft editor**: a *Then do* block next to *When* and *And if*, with Home Assistant's own visual editor (or YAML). Draft actions are dry-run in the backtest.
- **Save from the panel**: *Save as new automation* (name required; saving again updates the same automation) or *Save* over the existing one (second click to confirm). Uses Home Assistant's own automation config API.
- **Open in the HA editor with your draft**: *Create in the HA editor* / *Open in the HA editor with these changes* opens the automation editor pre-filled with the draft, unsaved.

### Changed
- `automation_backtest/config`, `to_yaml` and `from_yaml` now include `actions`. A draft that has its own actions only takes `mode` from the saved automation.

### Fixed
- *Create in the HA editor* opened an empty editor and the draft was lost.

## [1.1.0] - 2026-11-20

### Added
- **Dry-run of the actions** for every run that would have executed: service calls, `delay`, `choose`, `if`, `repeat`, `variables`, `stop`, `condition`, `parallel`, `event`. Nothing is ever executed.
- **Controlled entities in the chart**, with a *Real / Simulated / Both* switch. *Simulated* is the state the entity would have had if only this automation had driven it.
- *Actions (dry run)* section in the run details, with the time offset of each step.
- Simulated effects: on/off/toggle (light brightness included), covers, locks, climate, `input_*`, `number`, `select`, `text`, counters, timers, media players, vacuums, valves.
- `mode: single / restart / queued / parallel` taken into account for overlapping runs.
- Action targets given as device, area, floor or label are resolved to entities.
- Websocket `run` / `compare` accept `actions_from`: a draft without actions borrows them from the saved automation.

### Changed
- `wait_*`, scenes, scripts, device actions other than on/off and custom services are listed as *not simulated* instead of being guessed.

## [1.0.2] - 2026-11-20

### Fixed
- The ⋮ *Backtest* entries and the editor button were missing when the app or browser served a cached page: the panel now loads the menu script itself if it is missing.

## [1.0.1] - 2026-11-20

### Added
- *Backtest* button in the automation editor toolbar.
- Touch gestures on the chart: pinch to zoom, drag to move, double-tap to reset, plus − + ◀ ▶ buttons.

### Fixed
- ⋮ menu entries now work with every current frontend menu (`ha-dropdown`, `ha-md-menu`, `ha-list-item`).

## [1.0.0] - 2026-11-20

### Added
- First stable release: replay an automation over the recorder history without executing anything.
- Sidebar panel (admins only) with a timeline of every would-be run (executed, blocked, uncertain), the entities involved, thresholds and Home Assistant restarts.
- Full condition trace for each run, with the blocking condition highlighted.
- Drafts with Home Assistant's own editor (visual or YAML), new automations that don't exist yet, A/B comparison with shifted runs.
- ⋮ → *Backtest* in *Settings → Automations* and in the automation editor (unsaved changes included).
- Restarts modelled: no runs while Home Assistant was down, pending `for:` timers dropped.
- Actions `automation_backtest.run` and `automation_backtest.compare`.

[Unreleased]: https://github.com/Thonno/ha-automation-backtest/compare/v2.1.0...HEAD
[2.1.0]: https://github.com/Thonno/ha-automation-backtest/compare/v2.0.2...v2.1.0
[2.0.2]: https://github.com/Thonno/ha-automation-backtest/compare/v2.0.1...v2.0.2
[2.0.1]: https://github.com/Thonno/ha-automation-backtest/compare/v2.0.0...v2.0.1
[2.0.0]: https://github.com/Thonno/ha-automation-backtest/compare/v1.4.2...v2.0.0
[1.4.2]: https://github.com/Thonno/ha-automation-backtest/compare/v1.4.1...v1.4.2
[1.4.1]: https://github.com/Thonno/ha-automation-backtest/compare/v1.4.0...v1.4.1
[1.4.0]: https://github.com/Thonno/ha-automation-backtest/compare/v1.3.1...v1.4.0
[1.3.1]: https://github.com/Thonno/ha-automation-backtest/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/Thonno/ha-automation-backtest/compare/v1.2.1...v1.3.0
[1.2.1]: https://github.com/Thonno/ha-automation-backtest/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/Thonno/ha-automation-backtest/compare/v1.1.0...v1.2.0
[1.1.0]: https://github.com/Thonno/ha-automation-backtest/compare/v1.0.2...v1.1.0
[1.0.2]: https://github.com/Thonno/ha-automation-backtest/compare/v1.0.1...v1.0.2
[1.0.1]: https://github.com/Thonno/ha-automation-backtest/compare/v1.0.0...v1.0.1
[1.0.0]: https://github.com/Thonno/ha-automation-backtest/releases/tag/v1.0.0
