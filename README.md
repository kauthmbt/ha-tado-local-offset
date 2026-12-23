# Tado Local Offset

A custom Home Assistant integration that provides temperature compensation for Tado smart radiator thermostats connected through the **HomeKit Controller** integration — entirely local, no Tado cloud API involved.

The integration creates a **virtual thermostat** per room that displays the true room temperature (from an external sensor) and writes a compensated setpoint to the real Tado thermostat, so the room — not the thermostat's built-in sensor — determines when heating stops.

> **Fork notice:** This repository is a fork of [czepter/ha-tado-local-offset](https://github.com/czepter/ha-tado-local-offset) (MIT). Since the fork it has grown considerably: adaptive preheat planning with a latched state machine, heater-surface target floor, saturation guard, reached-tolerance verdicts, cooling-rate learning and a diagnostics log. See [Differences from upstream](#differences-from-upstream).

---

## Features

### Core

- **Virtual thermostat layer** — a climate entity showing the real room temperature from an external sensor
- **Automatic compensation** — offset calculated from the difference between room sensor and Tado sensor, applied to the setpoint sent to the Tado thermostat
- **UI configuration** — config flow and options flow, no YAML
- **Multi-room** — one config entry per room, independent settings

### Heating control

- **Preheat planner** — starts heating before a scheduled change so the target is reached at the requested time
  - Latched state machine: the ignition time is fixed once the phase starts; recomputed estimates never reschedule a running phase
  - Min/max preheat duration, learning safety buffer (%)
  - Static weather factor from the outdoor temperature, dynamic correction from a weather forecast entity
  - Cooling-loss lead-in (fixed-point estimate from the learned cooling rate)
  - Door/window suspend: an open window pauses the phase without losing the latch
  - **Phase-end completion** — if the valve closes early (mild nights) the heating rate is still sampled, clipped at the first target crossing
  - **Anchor fallback** — if the thermostat never reports `hvac_action: heating` although the room rises, the rise itself becomes the measurement anchor
- **Adaptive learning** — one sample per heating phase and per cooling phase
  - Heating: plain mean, quality gates (≥ 0.25 h, ≥ 0.2 °C, ≥ 0.4 °C/h), plausibility cap 2.5 °C/h, burst suppression
  - Cooling: trimmed mean (robust against ventilation artefacts)
- **Saturation guard** — freezes the offset while the room no longer responds to further target increases (valve saturated); warm-up grace period after ignition, release votes to prevent flip-flop
- **Target floor** — while heating, the compensated target is never allowed to fall below the current room temperature (a target under the room cannot start heating); release hysteresis 0.2 °C. Mitigates the "cold radiator surface" offset when the Tado sensor is the radiator-side reference

### Comfort and safety

- **Window detection** — physical binary sensors (with open delay) and/or temperature-drop detection
- **Battery saver** — minimum interval between compensation updates plus a tolerance check that skips small changes
- **Eco / frost protection** — when the target is below 7 °C the planner stays silent; the setpoint is clamped to 5–25 °C

### Diagnostics

- `PREHEAT-RESULT` log line per room per phase: reached / window_expired, final temperature vs. target, missed by, whether the target was crossed during the phase (`crossed: HH:MM`), ignition time
- Gate-reject summaries (announce once per phase, count silently, summarize at phase end)
- `Target floor active` / `released` events
- Reached tolerance per room: a configurable verdict tolerance (`reached_tolerance`, default 0.1 °C) so small misses can still count as reached without changing planner, learning or sending

---

## Requirements

| What | Why |
|---|---|
| Tado smart radiator thermostat integrated via **HomeKit Controller** | Actuator + setpoint control, local |
| External temperature sensor per room | The actual room temperature used for compensation and learning |
| Window/door sensors (optional) | Immediate heating shutoff |
| Outdoor sensor, weather entity (optional) | Weather factors for the preheat planner |
| Solar sensor (optional) | Proactive offset correction with solar irradiation |

---

## Installation

### HACS (custom repository)

1. HACS → three-dot menu → **Custom repositories**
2. Add this repository's URL, category **Integration**
3. Install *Tado Local Offset* and restart Home Assistant

### Manual

Copy `custom_components/tado_local_offset` into your Home Assistant `custom_components` directory and restart.

---

## Configuration

### Setup flow

| Step | Fields |
|---|---|
| 1. Basic | Room name, Tado device (HomeKit), external temperature sensor |
| 2. Sensor mapping | Tado climate entity, Tado internal temperature/humidity sensor, weather entity, solar sensor |
| 3. Window detection | Enable window detection, window/door sensors, open delay (s), temperature-drop detection, drop threshold |
| 4. Advanced | Tolerance, backoff, battery saver, preheat on/off, learning buffer (%), min/max preheat time, max learning cycles |

A **Reconfigure** flow lets you change the sensor entities of an existing room (e.g. after renaming the HomeKit thermostat).

### Options flow

- **General settings:** tolerance, backoff, battery saver
- **Window detection:** as above
- **Advanced settings & preheat:** solar sensor, weather entity, outdoor sensor, preheat on/off, learning buffer (%), min/max preheat, max learning cycles, saturation guard, **reached tolerance**

### Options reference

| Option | Default | Notes |
|---|---|---|
| `tolerance` | 0.2 °C | Minimum setpoint difference before an update is sent (0.1–2.0) |
| `backoff_minutes` | 15 | Minimum time between updates when battery saver is on (5–60) |
| `learning_buffer` | 10 % | Safety margin added to the computed preheat duration |
| `min_preheat_minutes` / `max_preheat_minutes` | 15 / 120 | Bounds of the preheat duration |
| `max_heating_cycles` | 10 (max 20) | Size of the rate history |
| `temp_drop_threshold` | 1.0 °C | Temperature drop that counts as "window open" (over 5 min, 0.15 °C/min) |
| `window_open_delay` | 120 s | Debounce before a window sensor triggers |
| `enable_saturation_guard` | off | Freeze offset on actuator saturation |
| `reached_tolerance` | 0.1 °C | Verdict tolerance for `PREHEAT-RESULT` and the crossing tracker (0.0–0.5) |

---

## Entities

Per room (entity IDs depend on your room name):

**Climate** — `climate.<room>_tado_local_offset`; state attributes: `preheat_order_target`, `next_preheat_start`, `preheat_minutes`, `last_learning_rate`

**Sensors** — `temperature_offset`, `heating_rate` (°C/h), `preheat_time`, `compensated_target`, `last_compensation`, `cooling_rate`, `next_preheat`

**Binary sensors** — `is_preheating`, `window_open`, `compensation_active`

**Numbers** — `desired_temperature`, `tolerance`, `backoff_minutes`, `max_heating_cycles`

**Switches** — `battery_saver`, `window_override`, `compensation_enabled`, `saturation_guard`

---

## Services

### `tado_local_offset.force_compensation`
Send the compensation immediately, bypassing the backoff timer.

### `tado_local_offset.reset_learning`
Clear the learned heating/cooling history for a room.

### `tado_local_offset.set_preheat`
Schedule a preheat order: target time and target temperature; the start time is computed from the learned rate.

```yaml
service: tado_local_offset.set_preheat
data:
  entity_id: climate.living_room_tado_local_offset
  target_time: "07:00:00"
  target_temperature: 21.5
```

---

## How it works

### Compensation

```
offset            = external_temp − tado_temp + solar_modifier
compensated_target = desired_temp − offset          (heating)
```

The setpoint is rounded to 0.1 °C and clamped to 5–25 °C. It is sent only when the difference to the current Tado setpoint reaches `tolerance`.

**Example:** desired 21.0 °C, room sensor 20.0 °C, Tado sensor 22.0 °C (2 °C too warm)
→ offset = 20 − 22 = −2.0 °C → compensated target = 21.0 − (−2.0) = **23.0 °C**. When the Tado sensor reads 23.0 °C the room is at 21.0 °C.

**Hard braking:** if the room is already at or above the desired temperature, the target is set directly to the desired value (no compensation) and sent.

**Target floor:** in the heating branch the compensated target is raised to the current room temperature if it would fall below — this happens when the offset is positive (Tado sensor colder than the room, typically a cold radiator surface). Release only after the target exceeds the floor by 0.2 °C.

**Saturation guard:** if the room shows no measurable movement for 20 minutes while heating and the target is still ≥ 0.3 °C away, the offset is frozen (not allowed to sink further) until the room moves again or the phase ends.

### Preheat

1. A preheat order stores `target_time` and `target_temperature`.
2. Duration = (target − room) / learned heating rate × 60 × weather factors × (1 + buffer), clamped to min/max.
3. Weather factors: static from outdoor temperature (more correction for rooms named office/Büro/Keller), dynamic from the hourly weather forecast (0.8–1.15).
4. At the ignition time the phase latches: it runs until the target time, ignoring recomputed start times; an open window suspends it.
5. Rate learning: one sample per phase at first target crossing; if the valve closes early, a phase-end sample is committed at the crossing.

### Window detection

- Physical sensors: `on` for longer than the open delay → heating off, Tado set to 5 °C frost protection
- Temperature drop: a drop above the threshold within 5 minutes while heating counts as an open window
- After closing: restore heating immediately; learning pauses for 15 minutes (stabilisation)

---

## Automations

```yaml
automation:
  - alias: "Bedroom morning preheat"
    triggers:
      - trigger: time
        at: "05:30:00"
    actions:
      - action: tado_local_offset.set_preheat
        data:
          entity_id: climate.bedroom_tado_local_offset
          target_time: "07:00:00"
          target_temperature: 21.0
```

---

## Troubleshooting

| Symptom | Check |
|---|---|
| Room not reaching target | `sensor.<room>_temperature_offset` stability; `compensated_target`; whether the Tado `hvac_action` ever becomes `heating`; log line `PREHEAT-RESULT` |
| Preheat starts but nothing happens | Look for `Target floor active` (target raised to room), or a positive offset that pulls the target under the room; check `hvac_action` on the Tado entity |
| `window_expired` with `crossed: never` | Room truly never reached the target during the phase |
| `reached` but `crossed: never` | Normal when the phase ends before the first crossing; the crossing tracker is independent of the learning latch |
| Too many updates / battery | Increase `tolerance` (e.g. 0.3–0.5), increase `backoff_minutes`, keep battery saver on |
| Preheat inaccurate | Let learning stabilise (7–14 days); check `heating_rate` (°C/h, typically 0.3–2.0); adjust `learning_buffer` |
| Window detection false positives | Increase `temp_drop_threshold`; use physical sensors only |

---

## Differences from upstream

- Heating/cooling rate learning with quality gates, burst suppression and cooling trim
- Preheat state machine (latch, carry-over, weather factors, buffer, phase-end completion, anchor fallback)
- Saturation guard and target floor
- Reached-tolerance verdict and `crossed:` diagnostics
- Reconfigure flow, options flow split into general / window / advanced
- Additional sensors: `cooling_rate`, `next_preheat`; entities for saturation guard and max learning cycles
- Localised (de/en) UI labels and descriptions

---

## License

MIT — see [LICENSE](LICENSE). Based on the work of the upstream project.

## Credits

- Original integration: [czepter/ha-tado-local-offset](https://github.com/czepter/ha-tado-local-offset)
- Home Assistant community
