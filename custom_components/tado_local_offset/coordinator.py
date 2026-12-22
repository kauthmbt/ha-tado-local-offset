"""Data update coordinator for Tado Local Offset."""
# pyright: reportMissingImports=false, reportMissingModuleSource=false
from __future__ import annotations
import asyncio  
import logging
from dataclasses import dataclass, field, KW_ONLY
from datetime import datetime, timedelta
from homeassistant.util import dt as dt_util
from typing import Any

from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN, SERVICE_SET_TEMPERATURE
from homeassistant.const import (
    ATTR_ENTITY_ID,
    ATTR_TEMPERATURE,
    STATE_ON,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.storage import Store
# ------------------------------------

from .const import (
    ATTR_OFFSET,
    ATTR_COMPENSATED_TARGET,
    ATTR_HEATING_RATE,
    ATTR_PREHEAT_MINUTES,
    CONF_BACKOFF_MINUTES,
    CONF_ENABLE_BATTERY_SAVER,
    CONF_ENABLE_PREHEAT,
    CONF_ENABLE_TEMP_DROP_DETECTION,
    CONF_ENABLE_WINDOW_DETECTION,
    CONF_EXTERNAL_TEMP_SENSOR,
    CONF_LEARNING_BUFFER,
    CONF_MAX_PREHEAT_MINUTES,
    CONF_MIN_PREHEAT_MINUTES,
    CONF_ROOM_NAME,
    CONF_TADO_CLIMATE_ENTITY,
    CONF_TADO_HUMIDITY_SENSOR,
    CONF_TADO_TEMP_SENSOR,
    CONF_TEMP_DROP_THRESHOLD,
    CONF_TOLERANCE,
    CONF_WINDOW_SENSOR,
    CONF_SOLAR_SENSOR,
    CONF_MAX_HEATING_CYCLES,
    CONF_WEATHER_SENSOR,
    CONF_OUTSIDE_TEMP_SENSOR,
    CONF_REACHED_TOLERANCE,           # <<< NEW (beta18, 1)
    DEFAULT_DESIRED_TEMP,
    DEFAULT_HEATING_RATE,
    DEFAULT_MAX_HEATING_CYCLES,
    DEFAULT_COOLING_RATE,
    DOMAIN,
    MAX_HEATING_CYCLES,
    MAX_HEATING_RATE,
    MAX_OFFSET,
    MAX_TEMP,
    MIN_TEMP,
    MAX_COOLING_RATE,
    COOLING_MIN_DURATION_HRS,
    COOLING_MIN_DELTA,
    TEMP_DROP_RATE_THRESHOLD,
    TEMP_DROP_WINDOW_MINUTES,
    UPDATE_INTERVAL,
    CONF_WINDOW_OPEN_DELAY,
    CONF_ENABLE_SATURATION_GUARD,      # <<< NEW: Saturation Guard (v14)
    SAT_GUARD_WINDOW_MINUTES,          # <<< NEW
    SAT_GUARD_MIN_DURATION_HRS,        # <<< NEW
    SAT_GUARD_MAX_SLOPE,               # <<< NEW
    SAT_GUARD_MIN_GAP,                 # <<< NEW
    SAT_GUARD_GRACE_MINUTES,           # <<< NEW
    SAT_GUARD_RELEASE_VOTES,           # <<< NEW
    TARGET_FLOOR_RELEASE_MARGIN,       # <<< NEW (beta23, 1)
)

STORAGE_KEY = f"{DOMAIN}_storage"
STORAGE_VERSION = 1

_LOGGER = logging.getLogger(__name__) 

# =========================================================
# Weather-Forecast-Cache: {entity_id: (timestamp_utc, forecast_list)}
# Shared by ALL room coordinators -> no duplicate calls happening at the same time.
_WEATHER_FORECAST_CACHE: dict[str, tuple[datetime, list[dict[str, Any]]]] = {}

WEATHER_CACHE_TTL_SECONDS = 1800  # Forecast no more than 30 minutes old
WEATHER_CACHE_LOCK = asyncio.Lock()
# =========================================================

# <<< NEW (beta15, C): Order-gated anchor fallback. "Jay" (HomeKit bridge)
# intermittently never reports hvac_action="heating" while the room is
# physically rising (verified 09.12.: 33 rows idle at ~1.25°C/h). Rise must
# exceed the learned cooling drift by this margin to count as real heating.
FALLBACK_RISE_THRESHOLD = 0.20   # °C/h above cooling_rate
# <<< NEW (beta20, 1): tiny negative sensor noise (e.g. -0.001) prints as
# "-0.00" with %.2f. Cosmetic only - clamp the display value to 0.0.
def _no_neg_zero(value: float) -> float:
    """Return 0.0 for small negative values so %.2f never logs '-0.00'."""
    return 0.0 if -0.005 < value < 0 else value

async def async_get_hourly_forecast_cached(
    hass: HomeAssistant, weather_entity: str
) -> list[dict[str, Any]] | None:
    """Retrieves the hourly forecast for a weather entity using a TTL cache.

    Returns None if the entity is missing or unavailable, or if the
    forecast call fails – Never raises an exception.
    """
    # Check availability BEFORE the service call runs (saves on log spam
    # during HA startup, while the weather integration is still loading)
    state = hass.states.get(weather_entity)
    if state is None or state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None

    now = dt_util.utcnow()

    # Cache-Hit?
    cached = _WEATHER_FORECAST_CACHE.get(weather_entity)
    if cached and (now - cached[0]).total_seconds() < WEATHER_CACHE_TTL_SECONDS:
        return cached[1]

    async with WEATHER_CACHE_LOCK:
        # Double-check after lock acquisition (parallel spaces wait here)
        cached = _WEATHER_FORECAST_CACHE.get(weather_entity)
        if cached and (now - cached[0]).total_seconds() < WEATHER_CACHE_TTL_SECONDS:
            return cached[1]

        try:
            response = await hass.services.async_call(
                "weather",
                "get_forecasts",
                {"entity_id": weather_entity, "type": "hourly"},
                blocking=True,
                return_response=True,
            )
        except Exception as err:
            _LOGGER.warning("Forecast call for %s failed: %s", weather_entity, err)
            return None

        if not response or weather_entity not in response:
            return None

        forecast = response[weather_entity].get("forecast", [])
        if not forecast:
            return None

        _WEATHER_FORECAST_CACHE[weather_entity] = (now, forecast)
        return forecast


@dataclass
class TadoLocalOffsetData:
    """Data structure for coordinator."""

    external_temp: float | None = None
    tado_temp: float | None = None
    tado_target: float = DEFAULT_DESIRED_TEMP
    desired_temp: float = DEFAULT_DESIRED_TEMP
    offset: float = 0.0
    compensated_target: float = DEFAULT_DESIRED_TEMP
    hvac_mode: str = "off"
    hvac_action: str = "idle"
    window_open: bool = False
    heating_rate: float = DEFAULT_HEATING_RATE
    cooling_rate: float = DEFAULT_COOLING_RATE
    
    # Combined preheat attributes (no duplicates)
    preheat_minutes: int = 0
    is_preheating: bool = False
    preheat_order_target: float | None = None
    last_learning_rate: float | None = None
    
    compensation_enabled: bool = True
    battery_saver_enabled: bool = True
    window_override: bool = False
    target_time: Any | None = None
    target_temperature: float = 0.0
    saturation_guard_enabled: bool = False
    
    # This is a special marker for Python 3.13.
    _: KW_ONLY 
    
    last_update: datetime = field(default_factory=dt_util.utcnow)
    heating_history: list[Any] = field(default_factory=list)
    cooling_history: list[Any] = field(default_factory=list)
    # Using datetime for the timestamp as it's more robust
    next_preheat_start: datetime | None = field(default=None)

class TadoLocalOffsetCoordinator(DataUpdateCoordinator[TadoLocalOffsetData]):
    """Class to manage fetching Tado Local Offset data."""

    def __init__(self, hass: HomeAssistant, entry: dict[str, Any]) -> None:
        """Initialize the coordinator."""
        self._store = Store(hass, STORAGE_VERSION, f"{STORAGE_KEY}_{entry.entry_id}")
        self._last_reported_mins = -1 # Initial value that ensures that an update is performed the first time

        self._kalman_x: float | None = None  # Filtered State
        self._kalman_p: float = 1.0          # Estimation Error Inertia
        self._kalman_q: float = 0.02         # Process Noise (How Fast Does Room Temperature Actually Change?)
        self._kalman_r: float = 0.15         # Sensor Noise (How much does the sensor “flicker”?)
        
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{entry.data[CONF_ROOM_NAME]}",
            update_interval=UPDATE_INTERVAL,
        )

        self.entry = entry
        self.room_name = entry.data[CONF_ROOM_NAME]

        def get_conf(key, default=None):
            return entry.options.get(key, entry.data.get(key, default))
            
        self.tado_climate_entity = get_conf(CONF_TADO_CLIMATE_ENTITY)
        self.tado_temp_sensor = get_conf(CONF_TADO_TEMP_SENSOR)
        self.tado_humidity_sensor = get_conf(CONF_TADO_HUMIDITY_SENSOR)
        self.external_temp_sensor = get_conf(CONF_EXTERNAL_TEMP_SENSOR)

        if not self.tado_climate_entity or not self.external_temp_sensor:
            _LOGGER.warning(
                "Configuration for room ‘%s’ incomplete or sensors not yet ready. Setup will continue.", 
                self.room_name
            )

        
        # Configuration - First check Options (UI change), then Data (initial setup), then Default
        self.backoff_minutes = entry.options.get(CONF_BACKOFF_MINUTES, entry.data.get(CONF_BACKOFF_MINUTES, 15))
        self.min_preheat_minutes = entry.options.get(CONF_MIN_PREHEAT_MINUTES, entry.data.get(CONF_MIN_PREHEAT_MINUTES, 15))
        self.max_preheat_minutes = entry.options.get(CONF_MAX_PREHEAT_MINUTES, entry.data.get(CONF_MAX_PREHEAT_MINUTES, 120))
        self.max_heating_cycles = entry.options.get(CONF_MAX_HEATING_CYCLES, entry.data.get(CONF_MAX_HEATING_CYCLES, DEFAULT_MAX_HEATING_CYCLES))

        # Boolean Values 
        self.enable_temp_drop_detection = entry.options.get(CONF_ENABLE_TEMP_DROP_DETECTION, entry.data.get(CONF_ENABLE_TEMP_DROP_DETECTION, False))
        self.enable_preheat = entry.options.get(CONF_ENABLE_PREHEAT, entry.data.get(CONF_ENABLE_PREHEAT, False))
        from .const import DEFAULT_TEMP_DROP_THRESHOLD, DEFAULT_TOLERANCE, DEFAULT_LEARNING_BUFFER, DEFAULT_REACHED_TOLERANCE
        
        self.temp_drop_threshold = entry.options.get(CONF_TEMP_DROP_THRESHOLD, entry.data.get(CONF_TEMP_DROP_THRESHOLD, DEFAULT_TEMP_DROP_THRESHOLD))
        self.tolerance = entry.options.get(CONF_TOLERANCE, entry.data.get(CONF_TOLERANCE, DEFAULT_TOLERANCE))
        self.learning_buffer = entry.options.get(CONF_LEARNING_BUFFER, entry.data.get(CONF_LEARNING_BUFFER, DEFAULT_LEARNING_BUFFER))
        # <<< NEW (beta18, 1): per-entry reached tolerance for the RESULT
        # verdict + crossing tracker (options-first, default 0.1). Bad: 0.2.
        self.reached_tolerance = float(
            entry.options.get(CONF_REACHED_TOLERANCE, entry.data.get(CONF_REACHED_TOLERANCE, DEFAULT_REACHED_TOLERANCE))
        )
        # Internal state
        self._last_compensation_time: datetime | None = None
        self._last_sent_compensated_target: float | None = None
        self._cycle_learned: bool = False
        # <<< NEW (beta22, 1): announce-once latch for the heater-surface floor
        self._target_floor_active: bool = False
        # --- Outlier-burst tracking (heating) ---
        # A burst phase can span many 30 s cycles with rates above the
        # plausibility cap. Track it once instead of logging every cycle:
        # first occurrence -> INFO, subsequent rejections -> silent,
        # summary line when the burst ends (rate drops below the cap).
        self._outlier_burst_active: bool = False
        self._outlier_peak: float = 0.0
        self._outlier_started: datetime | None = None
        self._outlier_count: int = 0
        # <<< NEW (beta17): quality-gate rejects are common in mild phases
        # (one 30 s test per cycle while the anchor exists). Promoted to
        # INFO in beta16, which flooded the log (observed 16.12.: ~150
        # "Cycle ignored" lines for the bathroom alone). Same pattern as
        # the burst bookkeeping: announce once, count silently, summarize
        # at phase end.
        self._gate_reject_announced: bool = False
        self._gate_reject_count: int = 0
        # <<< NEW (beta15, C): order-gated anchor fallback — rise-tracking frame.
        # Arms while a compensated preheat order is latched and no anchor
        # exists yet; reset alongside the anchors on every discard path.
        self._rise_tracking_start: datetime | None = None
        self._rise_tracking_temp: float | None = None
        self._cooling_cycle_learned: bool = False   # <<< NEW: Latch for cooling learning
        self._heating_start_time: datetime | None = None
        self._heating_start_temp: float | None = None
        # <<< NEW (beta14): first-target-crossing tracker for the phase-end
        # completion. Clip anchor: measure anchor -> crossing, never anchor ->
        # window end (excludes hold periods and SpeedComfort overshoot tails
        # so phase-end samples stay in the same class as regular completions).
        self._heating_target_crossed_at: datetime | None = None
        self._heating_target_crossed_temp: float | None = None
        self._cooling_start_time: datetime | None = None
        self._cooling_start_temp: float | None = None
        self._heating_external_start_temp: float | None = None 
        self._temp_history: list[tuple[datetime, float]] = []
        self._is_heating = False 
        # Marks whether storage data has been loaded for THIS process run.
        # Prevents a legitimate (deliberately emptied) history from being
        # mistaken for "not loaded yet" and refilled from disk.
        self._data_loaded: bool = False
        # Timestamp of the last VALIDATED end of ventilation (for learning lockout)
        self._window_closed_at: datetime | None = None
        # --- Preheat phase latch (v13) ---
        # Once ignited, the phase ignores the recomputed start_time until
        # target_time is reached (or the order changes/is cleared).
        # Separate from data.is_preheating, which doubles as the "suspend"
        # signal while a window is open (binary stays honest, latch survives).
        self._preheat_latched: bool = False
        self._latched_order_key: tuple | None = None
        self._preheat_ignited_at: datetime | None = None

        # --- Saturation Guard (v14) ---
        # Prevents offset windup when the valve is saturated (room stops
        # responding to further increases of the compensated target).
        self.enable_saturation_guard = entry.options.get(
            CONF_ENABLE_SATURATION_GUARD,
            entry.data.get(CONF_ENABLE_SATURATION_GUARD, False),
        )
        self._sat_history: list[tuple[datetime, float]] = []
        self._sat_frozen_offset: float | None = None
        # <<< NEW: consecutive non-stall votes before a freeze is released.
        # Prevents freeze/release flip-flop when the slope oscillates right
        # at the stall border (observed: 30-second freeze/release cycles).
        self._sat_release_votes: int = 0
        # <<< NEW: No stall verdict until the actuator/radiator warm-up has
        # had a fair chance to reach the external sensor (UTC-based).
        self._sat_grace_until: datetime | None = None
        # Cooldown after compensation to let HomeKit state propagate (seconds)
        self._external_change_cooldown: float = 90.0

        # Initialize data
        self.data = TadoLocalOffsetData()
        
        self.data.saturation_guard_enabled = self.enable_saturation_guard

        self.data.battery_saver_enabled = entry.options.get(
            CONF_ENABLE_BATTERY_SAVER, 
            entry.data.get(CONF_ENABLE_BATTERY_SAVER, True)
        )

        # --- Window-Sensor ---
        conf_window = entry.options.get(
            CONF_WINDOW_SENSOR, 
            entry.data.get(CONF_WINDOW_SENSOR, [])
        )
        
        if conf_window is None:
            self.window_sensor = []
        elif isinstance(conf_window, str):
            self.window_sensor = [conf_window]
        else:
            self.window_sensor = conf_window
        
        if isinstance(self.window_sensor, str):
            if self.window_sensor == "":
                self.window_sensor = []
            else:
                self.window_sensor = [self.window_sensor]

        self.enable_window_detection = entry.options.get(
            CONF_ENABLE_WINDOW_DETECTION,
            entry.data.get(CONF_ENABLE_WINDOW_DETECTION, False)
        )

    def _filter_temperature(self, measurement: float) -> float:
        """Prevents sensor jumps using Kalman filtering."""
        if self._kalman_x is None:
            self._kalman_x = measurement
            return measurement
            
        # 1. Prediction-Update
        self._kalman_p = self._kalman_p + self._kalman_q
        
        # 2. Calculate the Kalman gain
        kalman_gain = self._kalman_p / (self._kalman_p + self._kalman_r)
        
        # 3. Update Estimation
        self._kalman_x = self._kalman_x + kalman_gain * (measurement - self._kalman_x)
        
        # 4. Update estimation errors
        self._kalman_p = (1.0 - kalman_gain) * self._kalman_p
        
        return self._kalman_x

    def _fmt_outside_temp(self) -> str:
        """Outdoor temperature for log correlation ('n/a' if unavailable)."""
        sensor = (
            self.entry.options.get(CONF_OUTSIDE_TEMP_SENSOR)
            or self.entry.data.get(CONF_OUTSIDE_TEMP_SENSOR)
        )
        if sensor:
            st = self.hass.states.get(sensor)
            if st and st.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                try:
                    return f"{float(st.state):.1f}"
                except (ValueError, TypeError):
                    pass
        return "n/a"
        
    async def async_get_weather_correction_factor(self, target_minutes: float) -> float:
        """Correction factor from the weather forecast for the preheating phase.

        >1.0 = getting colder -> preheat longer;
        <1.0 = getting warmer -> preheat for a shorter time.
        Errors or missing data always result in a value of 1.0 (neutral value).
        """
        weather_entity = (
            self.entry.options.get(CONF_WEATHER_SENSOR)
            or self.entry.data.get(CONF_WEATHER_SENSOR)
        )
        if not weather_entity:
            return 1.0

        forecast = await async_get_hourly_forecast_cached(self.hass, weather_entity)
        if not forecast:
            return 1.0

        base_temp = forecast[0].get("temperature")
        if base_temp is None:
            return 1.0

        # Find the forecast temperature for the current time (now + target_minutes).
        # forecasts[0] refers to the coming hour, so the index must be >= 1.
        future_index = min(max(int(target_minutes / 60), 1), len(forecast) - 1)
        future_temp = forecast[future_index].get("temperature", base_temp)
        if future_temp is None:
            return 1.0

        temp_diff = future_temp - base_temp

        if temp_diff > 1.0:
            return max(0.8, 1.0 - (temp_diff * 0.05))
        if temp_diff < -1.0:
            return min(1.15, 1.0 + (abs(temp_diff) * 0.03))
        return 1.0
        
    async def _async_update_data(self) -> TadoLocalOffsetData:
        """Fetch data from sensors and calculate compensation."""
        try:
            if not self._data_loaded:
                await self.async_load_data()
            if not self.external_temp_sensor or not self.tado_temp_sensor or not self.tado_climate_entity:
                _LOGGER.debug("Sensors for %s not yet fully initialized", self.room_name)
                return self.data
                
            # Get current sensor states
            external_temp_state = self.hass.states.get(self.external_temp_sensor)
            tado_temp_state = self.hass.states.get(self.tado_temp_sensor)
            tado_climate_state = self.hass.states.get(self.tado_climate_entity)

            # Validate states
            if not external_temp_state or not tado_temp_state or not tado_climate_state:
                _LOGGER.warning("[%s] Setup pending: Sensors not yet found in HA (External: %s, Tado: %s)", 
                                self.room_name, self.external_temp_sensor, self.tado_temp_sensor)
                return self.data

            if (tado_temp_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN) or 
                external_temp_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN) or
                tado_climate_state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)):
                
                _LOGGER.debug("One of the sensors is not yet providing any values (status: unknown/unavailable).")
                return self.data

            # Parse temperatures
            try:
                external_temp = float(external_temp_state.state)
                tado_temp = float(tado_temp_state.state)
                
                if tado_temp < 5.0 or external_temp < 5.0:
                    _LOGGER.warning("Received implausible values for %s (Tado: %.1f, External: %.1f)", 
                                    self.room_name, tado_temp, external_temp)
                    return self.data

                # 1. Run the external sensor through the Kalman filter
                filtered_external_temp = self._filter_temperature(external_temp)
                
                # 2. Calculate the predictive solar factor (MPC approach)
                solar_modifier = 0.0
                solar_entity_id = self.entry.options.get(CONF_SOLAR_SENSOR) or self.entry.data.get(CONF_SOLAR_SENSOR)
                
                if solar_entity_id:
                    solar_state = self.hass.states.get(solar_entity_id)
                    if solar_state and solar_state.state not in ("unknown", "unavailable"):
                        try:
                            solar_watt = float(solar_state.state)
                            # For every 100 W/m², proactively reduce the offset by 0.05°C
                            solar_modifier = solar_watt * 0.0005 
                        except ValueError:
                            _LOGGER.warning("[%s] Solar sensor state is not a valid number: %s", self.room_name, solar_state.state)

                # 3. Save values in the data object (Now filtered!)
                self.data.external_temp = filtered_external_temp
                self.data.tado_temp = tado_temp
                
                # 4. Calculate the final offset right here (including solar priority for ground floor/upper floors)
                # Basement: solar_modifier is 0.0 -> normal difference
                # Ground floor/upper floors: Subtracts the solar value; Tado closes the valve earlier
                self.data.offset = filtered_external_temp - tado_temp + solar_modifier
                
                _LOGGER.debug(
                    "[%s] Temps updated. External (Filtered): %.2f°C, Solar-Mod: %.2f°C, Final Offset: %.2f", 
                    self.room_name, filtered_external_temp, solar_modifier, self.data.offset
                )
                self._evaluate_saturation_freeze()
                    
            except (ValueError, TypeError) as err:
                _LOGGER.error("Error parsing temperature for %s: %s", self.room_name, err)
                return self.data

            # Update data
            # The target temperature attribute can legitimately be None when
            # the Tado/HomeKit entity is switched off (no active setpoint).
            # Skip this cycle gracefully instead of crashing the whole update
            # (float(None) would raise TypeError -> UpdateFailed -> setup retry).
            raw_tado_target = tado_climate_state.attributes.get("temperature")
            if raw_tado_target is None:
                _LOGGER.debug(
                    "[%s] Tado climate entity has no target temperature "
                    "(state: %s) – skipping cycle until setpoint is available",
                    self.room_name,
                    str(tado_climate_state.state),
                )
                return self.data

            self.data.tado_target = float(raw_tado_target)
            raw_state = str(tado_climate_state.state).lower()
            
            if raw_state == "off":
                self.data.hvac_mode = "off"
            else:
                self.data.hvac_mode = "heat"
            self.data.hvac_action = tado_climate_state.attributes.get("hvac_action", "idle")
            self.data.last_update = dt_util.utcnow()
            
            current_hvac = self.data.hvac_action
            
            # --- Live-Learning (only Preheat)---
            if current_hvac == "heating" and self.data.is_preheating:
                if self._heating_start_time is None:
                    self._heating_start_time = dt_util.utcnow()
                    self._heating_start_temp = self.data.external_temp
                    _LOGGER.info(
                        "[%s] Heating cycle learning started at %.2f°C (External)",
                        self.room_name, self.data.external_temp,
                    )
                elif not self._cycle_learned:
                    self._calculate_instant_heating_rate(self.data.external_temp)
                # <<< NEW (beta15, C): normal path owns the anchor -> drop any
                # half-built rise frame so it can never pair with it later.
                self._rise_tracking_start = None
                self._rise_tracking_temp = None

            # <<< NEW (beta15, C): order-gated anchor fallback. The HomeKit
            # bridge on "Jay" intermittently never flips hvac_action to
            # "heating" although the room rises (09.12.: 33 rows idle at
            # ~1.25°C/h -> no anchor, no learning start, phase-end mute).
            # While a compensated preheat order is live, track the external
            # rise; if it clearly outpaces the learned cooling drift, adopt
            # the rise frame AS the anchor — retrospectively, so the rate
            # measures from where the rise began, not from detection time.
            elif self.data.is_preheating and self._heating_start_time is None:
                now_utc = dt_util.utcnow()
                if self._rise_tracking_start is None:
                    self._rise_tracking_start = now_utc
                    self._rise_tracking_temp = self.data.external_temp
                else:
                    _rise_h = (now_utc - self._rise_tracking_start).total_seconds() / 3600.0
                    _rise_rate = (
                        (self.data.external_temp - self._rise_tracking_temp) / _rise_h
                        if self.data.external_temp is not None
                        else 0.0
                    )
                    if (
                        _rise_h >= 0.25
                        and _rise_rate >= (self.data.cooling_rate or 0.0) + FALLBACK_RISE_THRESHOLD
                    ):
                        self._heating_start_time = self._rise_tracking_start
                        self._heating_start_temp = self._rise_tracking_temp
                        _LOGGER.info(
                            "[%s] Heating cycle learning started at %.2f°C (External, "
                            "fallback: no hvac 'heating' report)",
                            self.room_name, self._rise_tracking_temp,
                        )
            elif not self.data.is_preheating:
                # Preheat phase completed (CASE A/C, order consumed, window)
                # -> Discard anchor. Short modulation pauses WITH is_preheating
                #    leave the anchors in place (phase continues).
                self._heating_start_time = None
                self._heating_start_temp = None
                # <<< NEW: a stale crossing must never pair with fresh anchors
                self._heating_target_crossed_at = None
                self._heating_target_crossed_temp = None
                # <<< NEW (beta15, C): discard the rise frame with the anchors
                self._rise_tracking_start = None
                self._rise_tracking_temp = None
            
            # <<< NEW (beta14, B4): record WHEN the room first crosses the preheat
            # target. Deliberately NOT gated on hvac_action == "heating":
            # in mild nights Tado's own sensor is satisfied early and the room
            # reaches target on radiator/thermal aftermath while idle.
            # <<< NEW (beta19, 1): no longer gated on _cycle_learned. A regular
            # completion fires before the crossing in most nights (Bad 19.12.:
            # commit 07:22 at ~20.55, end 20.87 -> "reached, crossed: never").
            # Diagnostic only: phase-end learning is separately gated on
            # "not _cycle_learned" in CASE A, so this cannot feed a sample.
            if (
                self.data.is_preheating
                and self._heating_start_temp is not None
                and self._heating_target_crossed_at is None
                and self.data.external_temp is not None
                and self.data.target_temperature > 0
                and self.data.external_temp >= self.data.target_temperature - self.reached_tolerance
            ):
                self._heating_target_crossed_at = dt_util.utcnow()
                self._heating_target_crossed_temp = self.data.external_temp

            # --- Live Cooling Learning (mirror image of Heating) ---
            # Cooling phases are learnt only without active heating, with the
            # window closed and outside the stabilisation phase following ventilation.
            now_cc = dt_util.utcnow()
            in_calm_phase = (
                self._window_closed_at is not None
                and (now_cc - self._window_closed_at).total_seconds() < 15 * 60
            )
            if current_hvac != "heating" and not self.data.window_open and not in_calm_phase:
                if self._cooling_start_time is None:
                    self._cooling_start_time = now_cc
                    self._cooling_start_temp = self.data.external_temp
                    self._cooling_cycle_learned = False  # New phase -> re-arm the latch
                elif not self._cooling_cycle_learned:
                    self._calculate_instant_cooling_rate(self.data.external_temp)
            else:
                # Heating on, window open, or idle mode -> Skip cycle
                self._cooling_start_time = None
                self._cooling_start_temp = None

            # Detect external target temperature changes (schedules, manual, app)
            # and sync back to desired_temp before compensation runs
            external_change = self._detect_external_target_change()

            # Update temperature history for drop detection
            self._update_temp_history(external_temp)

            # --- WINDOW LOGIC START ---
            old_window_state = self.data.window_open
            self.data.window_open = self._check_window_open()

            # ACTION 1: Window just OPENED -> Set Tado to 5.0°C (Frost Protection)
            if self.data.window_open and not old_window_state:
                _LOGGER.info("[%s] Window buffer expired. Setting Tado to 5.0°C frost protection.", self.room_name)
                await self.hass.services.async_call(
                    "climate", "set_temperature",
                    {"entity_id": self.tado_climate_entity, "temperature": 5.0},
                    blocking=False
                )
                return self.data # End cycle

            # ACTION 2: Window just CLOSED -> Restore heating immediately
            elif not self.data.window_open and old_window_state:
                _LOGGER.info("[%s] Window closed. Heating will be restored immediately.", self.room_name)
                # Trigger for the learning lockout: Only when ventilation has genuinely ceased
                # (delay passed -> window_open was True) does the 15-minute
                # stabilisation phase begin. Brief movements of doors or windows whilst the delay
                # was active used to unnecessarily suspend the learning process via `last_changed`
                self._window_closed_at = dt_util.utcnow()
                await self.async_calculate_and_apply_compensation(force=True)
                return self.data # End cycle
            # --- WINDOW LOGIC END ---
            # Calculate pre-heat time and trigger if necessary
            if self.enable_preheat:
                now = dt_util.now()
                

                # Proceed if target_time order exists
                if self.data.target_time is not None:
                    # FIX: Handle potential UTC/Local timestamp issues exactly as required
                    target_dt = datetime.combine(now.date(), self.data.target_time)
                    target_dt = dt_util.as_local(target_dt)
                    
                    # Calculate preheat minutes with weather forecast integrated
                    preheat_mins = await self._calculate_preheat_minutes(
                        self.data.target_temperature if self.data.target_temperature > 0 else None,
                        target_dt=target_dt,
                    )

                    self.data.preheat_minutes = preheat_mins
                    start_time = target_dt - timedelta(minutes=preheat_mins)
                    self.data.next_preheat_start = start_time
                    self.data.preheat_order_target = self.data.target_temperature # this attribute
                    # While latched, report the ACTUAL ignition time, not the
                    # recomputed estimate -> order_reached stays stable.
                    if self._preheat_latched and self._preheat_ignited_at is not None:
                        self.data.next_preheat_start = self._preheat_ignited_at



                    # --- STATE DECISION (v13: LATCH instead of CASE A/B/C) ---

                    # Job snapshot — detects external changes
                    # (set_preheat service, Schedule-Edit) during the phase.
                    order_key = (str(self.data.target_time), float(self.data.target_temperature))

                    # CASE A: Target window expired -> Reset (normal output)
                    if now >= target_dt:
                        # --- Log Semantics Fix: No more “target reached”
                        #     when the target is actually missed (08:00: 21.20 vs. 21.5) ---
                        _reached = self.data.external_temp is not None and (
                            self.data.external_temp >= self.data.target_temperature - self.reached_tolerance
                        )
                        _missed = max(
                            0.0,
                            (self.data.target_temperature or 0.0) - (self.data.external_temp or 0.0),
                        )
                        # <<< NEW (beta17): did the room cross the target at any
                        # point during the phase? Separates "never reached" from
                        # "reached, then lost" (observed 16.12., Buero: crossed
                        # at ~06:14 with +0.2, expired at 20.8 at window end).
                        _crossed = (
                            dt_util.as_local(self._heating_target_crossed_at).strftime("%H:%M")
                            if self._heating_target_crossed_at is not None
                            else "never"
                        )
                        _LOGGER.info(
                            "PREHEAT-RESULT [%s]: %s (temp %.2f vs target %.1f, missed by %.1f%s, "
                            "crossed: %s, ignited: %s)",
                            self.room_name,
                            (
                                "ignored (eco order)"
                                if (self.data.target_temperature or 0.0) < 7.0
                                else ("reached" if _reached else "window_expired")
                            ),                                
                            self.data.external_temp or 0.0,
                            self.data.target_temperature or 0.0,
                            _missed,
                            "\u00b0C" if _missed >= 0.05 else "",
                            _crossed,                       # <<< NEW (beta17)
                            self._preheat_ignited_at.strftime("%H:%M") if self._preheat_ignited_at else "never",
                        )
                        # --- Diagnostics: Making Unmeasured Bursts Visible ---
                        if self._preheat_latched and not self._cycle_learned:
                            # <<< NEW: last-chance learning. If the room did
                            # cross the target before window end, commit a
                            # clipped phase-end sample; only if even that
                            # fails, report the burst as unmeasured.
                            self._calculate_phase_end_heating_rate()
                            if not self._cycle_learned:
                                _dur = 0.0
                                _delta = 0.0
                                if self._heating_start_time is not None:
                                    _dur = (dt_util.utcnow() - self._heating_start_time).total_seconds() / 3600
                                    _delta = (self.data.external_temp or 0.0) - (self._heating_start_temp or 0.0)
                                _LOGGER.info(
                                    "[%s] Pre-heat phase ended unmeasured: %.2f h, \u0394%.2f\u00b0C, "
                                    "%d heating samples rejected below gates, reason: window_end",
                                    self.room_name, _dur, _delta,
                                    self._gate_reject_count,
                                )
                        _LOGGER.info("[%s] Pre-heat window ended. Resetting order to None.", self.room_name)
                        self.data.is_preheating = False
                        self._preheat_latched = False
                        self._latched_order_key = None
                        self._preheat_ignited_at = None
                        self.data.target_time = None  # The Fix: Clears the order
                        self.data.next_preheat_start = None
                        self.data.target_temperature = 0
                        self.data.preheat_order_target = None
                        # Persist the cleared order so it doesn't resurrect after a restart
                        self.hass.async_create_task(self._async_save_data())

                    # CASE L: Phase is running (latched) -> Ignore estimate
                    elif self._preheat_latched:
                        if order_key != self._latched_order_key:
                            # Task was replaced/modified externally -> Release the latch;
                            # The new task will trigger in the next cycle via CASE I,
                            # if its start_time has already been reached.
                            _LOGGER.info(
                                "[%s] Pre-heat order changed while latched. Releasing latch.",
                                self.room_name,
                            )
                            self._preheat_latched = False
                            self._latched_order_key = None
                            self._preheat_ignited_at = None
                            self.data.is_preheating = False
                        elif self.data.window_open:
                            # Suspend: Set `Binary` to `False`; the latch remains set.
                            # Learning anchors are discarded at the bottom of the learning block
                            # (is_preheating False) -> clean re-anchoring upon resume.
                            self.data.is_preheating = False
                        else:
                            # Main branch: just stay on. Fixes Gap (06:52),
                            # Hover (07:09–07:12) AND stranded-resume after ventilation.
                            self.data.is_preheating = True
                            self.data.desired_temp = self.data.target_temperature

                    # CASE I: Ignition (formerly CASE B) — the only place that
                    # reads start_time; NEVER again during the current phase.
                    elif now >= start_time:
                        if not self.data.window_open:
                            self._preheat_latched = True
                            self._latched_order_key = order_key
                            self._preheat_ignited_at = now
                            # <<< NEW: Start the Sat-Guard grace period at
                            # ignition (UTC, matching _evaluate_saturation_freeze).
                            self._sat_grace_until = dt_util.utcnow() + timedelta(
                                minutes=SAT_GUARD_GRACE_MINUTES
                            )
                            if not self.data.is_preheating:
                                # Reset the stall evaluation: the Sat-Guard window
                                # must not contain pre-ignition idle readings.
                                # A quiet night (0.00°C/h slope) would otherwise
                                # trigger a false freeze right after every ignition.
                                self._sat_history.clear()
                                # Release any freeze acquired from pre-ignition
                                # data so the early preheat phase gets the full
                                # actuator pressure until fresh (post-ignition)
                                # data justifies a new verdict.
                                if self._sat_frozen_offset is not None:
                                    _LOGGER.info(
                                        "[%s] Sat-Guard: releasing pre-ignition freeze "
                                        "at %.2f (stall data reset at ignition)",
                                        self.room_name, self._sat_frozen_offset,
                                    )
                                    self._sat_frozen_offset = None
                                _ignition_delta = self.data.target_temperature - (self.data.external_temp or 0.0)
                                _LOGGER.info("[%s] Pre-heat phase started. Target: %.1f°C, DeltaT: %.2f°C (latched until %s)",
                                             self.room_name, self.data.target_temperature,
                                             _ignition_delta, target_dt.strftime("%H:%M"))
                                self._cycle_learned = False          # Release Latch
                                self._heating_start_time = None      # Fresh Anchoring at Heat Onset
                                self._heating_start_temp = None
                                # <<< NEW: fresh burst bookkeeping per phase
                                self._heating_target_crossed_at = None
                                self._heating_target_crossed_temp = None
                                # <<< NEW (beta15, C): fresh rise frame per phase
                                self._rise_tracking_start = None
                                self._rise_tracking_temp = None
                                self._outlier_burst_active = False
                                self._outlier_peak = 0.0
                                self._outlier_started = None
                                self._outlier_count = 0
                                # <<< NEW (beta17): fresh gate-reject bookkeeping
                                self._gate_reject_announced = False
                                self._gate_reject_count = 0
                                self.hass.async_create_task(
                                    self.async_force_compensation()
                                )
                            self.data.is_preheating = True
                            self.data.desired_temp = self.data.target_temperature
                        else:
                            # Window open: track that we should preheat, but don't set temperature
                            self.data.is_preheating = False

                    # CASE W: Outside the window (not lit) -> wait
                    else:
                        self.data.is_preheating = False
                else:
                    # No order active
                    self.data.is_preheating = False
                    self.data.next_preheat_start = None

            # --- COMPENSATION & EXTERNAL CHANGE (ORIGINAL LOGIC) ---
            if external_change:
                _LOGGER.debug("[%s] External change detected, re-applying compensation", self.room_name)
                await self.async_calculate_and_apply_compensation()
            elif not self.data.window_open:
                await self.async_calculate_and_apply_compensation()

        except Exception as err:
            _LOGGER.error("[%s] Error updating data: %s", self.room_name, err)
            raise UpdateFailed(f"Error communicating with Tado: {err}") from err

        return self.data

    def _detect_external_target_change(self) -> bool:
        """Detects changes to the Tado thermostat (app, schedule, settings)."""
        tado_target = self.data.tado_target

        # Check cooling time after making your own changes
        if self._last_compensation_time:
            elapsed = (dt_util.utcnow() - self._last_compensation_time).total_seconds()
            if elapsed < self._external_change_cooldown:
                return False

        # Initial synchronization at startup
        if self._last_sent_compensated_target is None:
            if abs(self.data.desired_temp - tado_target) > 0.1:
                # Same inverse-compensation formula as the adoption branch
                # (sign + clamp). The old '-' variant inflated desired by
                # ~|offset| after EVERY restart: during preheat phases CASE L
                # masked it within one cycle, but in eco/idle windows the
                # slightly-too-high desired was actually sent (rounding made
                # it look benign in the logs).
                self.data.desired_temp = max(
                    MIN_TEMP, min(MAX_TEMP, round(tado_target + self.data.offset, 1))
                )
            return False

        # Detection of an external change (threshold value 0.4°C)
        if abs(tado_target - self._last_sent_compensated_target) > 0.4:
            # Inverse of the compensation: compensated = desired - offset
            # => desired = tado_target + offset. (The old '-' inverted the
            # offset sign, inflating desired by 2x|offset| on every adoption;
            # live case 02.12.: tado 23.0, offset -2.4 -> 25.4 instead of ~20.6.)
            new_desired = max(MIN_TEMP, min(MAX_TEMP, round(tado_target + self.data.offset, 1)))

            _LOGGER.info(
                "External change for %s: Tado target=%.1f°C -> New target: %.1f°C",
                self.room_name, tado_target, new_desired
            )

            self.data.desired_temp = new_desired
            # <<< NEW: keep the bookkeeping anchored at what Tado reports,
            # NOT None. Setting None re-armed the 0.1-threshold initial-sync
            # branch and allowed chained adoptions (runaway amplifier).
            self._last_sent_compensated_target = tado_target
            return True

        return False

    def _update_temp_history(self, current_temp: float) -> None:
        """Update temperature history for drop detection."""
        now = dt_util.utcnow()
        self._temp_history.append((now, current_temp))

        # Remove old entries (older than drop window)
        cutoff_time = now - timedelta(minutes=TEMP_DROP_WINDOW_MINUTES)
        self._temp_history = [
            (time, temp) for time, temp in self._temp_history
            if time > cutoff_time
        ]

    def _check_window_open(self) -> bool:
        """Check if any window is open via sensors or temperature drop."""
        # 1. Check physical sensors
        if self.enable_window_detection and self.window_sensor:
            sensors = self.window_sensor
            if isinstance(sensors, str):
                sensors = [sensors]
            
            from .const import CONF_WINDOW_OPEN_DELAY, DEFAULT_WINDOW_OPEN_DELAY
            
            # Get value from options or use default
            open_delay = self.entry.options.get(CONF_WINDOW_OPEN_DELAY, DEFAULT_WINDOW_OPEN_DELAY)
            
            now = dt_util.utcnow()

            for sensor_id in sensors:
                window_state = self.hass.states.get(sensor_id)
                if window_state and window_state.state == STATE_ON:
                    open_duration = (now - window_state.last_changed).total_seconds()
                    
                    if open_duration >= open_delay:
                        _LOGGER.debug("[%s] Window open detected (duration: %.0fs): %s", 
                                     self.room_name, open_duration, sensor_id)
                        return True
                    else:
                        _LOGGER.debug("[%s] Window open but waiting for delay (%.0fs/%.0fs)", 
                                     self.room_name, open_duration, float(open_delay))

        # 2. Temperature drop detection
        if self.enable_temp_drop_detection:
            # If a fall was detected, return True
            if self._detect_temperature_drop():
                _LOGGER.debug("Window open detected by drop in temperature")
                return True

        return False

    def _detect_temperature_drop(self) -> bool:
        """Detect window opening via sudden temperature drop."""
        if len(self._temp_history) < 2:
            return False

        # Only detect when heating
        if self.data.hvac_action != "heating":
            return False

        # Get oldest temperature in window
        oldest_temp = self._temp_history[0][1]
        current_temp = self.data.external_temp

        # Calculate drop
        temp_drop = oldest_temp - current_temp

        # Calculate drop rate (°C per minute)
        time_diff_minutes = TEMP_DROP_WINDOW_MINUTES
        drop_rate = temp_drop / time_diff_minutes if time_diff_minutes > 0 else 0

        # Trigger conditions
        return (
            temp_drop > self.temp_drop_threshold and
            drop_rate > TEMP_DROP_RATE_THRESHOLD
        )

    def _evaluate_saturation_freeze(self) -> None:
        """Freeze the offset while the heating actuator range is exhausted.

        Core idea: if the compensated target has already been raised but the
        filtered room temperature shows no measurable movement over
        SAT_GUARD_WINDOW_MINUTES, lowering the offset further achieves
        nothing – it only cements the tado_temp drift (radiant heat at the
        valve body) that later resurfaces as overshoot once the saturated
        phase ends.
        """
        if not self.enable_saturation_guard:
            if self._sat_frozen_offset is not None:
                self._sat_frozen_offset = None
            return

        now = dt_util.utcnow()
        self._sat_history.append((now, self.data.external_temp))
        cutoff = now - timedelta(minutes=SAT_GUARD_WINDOW_MINUTES)
        self._sat_history = [(t, v) for t, v in self._sat_history if t > cutoff]

        # <<< NEW: Grace period after preheat ignition. Valve actuation,
        # radiator warm-up and the Kalman lag make any stall verdict
        # physically unreliable in the first minutes of a heating phase.
        # Collect data, but don't judge yet.
        if self._sat_grace_until is not None and now < self._sat_grace_until:
            if self._sat_frozen_offset is not None:
                _LOGGER.debug(
                    "[%s] Sat-Guard: freeze released during grace period",
                    self.room_name,
                )
                self._sat_frozen_offset = None
            return

        if len(self._sat_history) < 2:
            return

        span_hrs = (self._sat_history[-1][0] - self._sat_history[0][0]).total_seconds() / 3600
        if span_hrs < SAT_GUARD_MIN_DURATION_HRS:
            # Window too short for a reliable verdict
            if self._sat_frozen_offset is not None:
                _LOGGER.debug(
                    "[%s] Sat-Guard: window too short (%.0f min), releasing freeze",
                    self.room_name, span_hrs * 60,
                )
                self._sat_frozen_offset = None
            return

        slope = (self._sat_history[-1][1] - self._sat_history[0][1]) / span_hrs
        gap = self.data.desired_temp - (self.data.external_temp or 0.0)

        stalled = abs(slope) < SAT_GUARD_MAX_SLOPE
        near_target = gap <= SAT_GUARD_MIN_GAP

        if self._sat_frozen_offset is None:
            if stalled and not near_target and self.data.hvac_action == "heating":
                self._sat_frozen_offset = self.data.offset
                self._sat_release_votes = 0
                _LOGGER.info(
                    "[%s] Saturation suspected: no movement (%.2f°C/h over %.0f min) "
                    "with %.2f°C to target -> freezing offset at %.2f",
                    self.room_name, slope, span_hrs * 60, gap, self._sat_frozen_offset,
                )
        else:
            if near_target or self.data.hvac_action != "heating":
                # HARD release: the freeze can no longer serve any purpose
                # (target within reach, or heating phase over).
                _LOGGER.info(
                    "[%s] Sat-Guard released (hard): slope %.2f°C/h, gap %.2f°C, action %s",
                    self.room_name, slope, gap, self.data.hvac_action,
                )
                self._sat_frozen_offset = None
                self._sat_release_votes = 0
            elif not stalled:
                # SOFT release candidate: brief slope noise at the stall
                # border must not flip the freeze on and off. Require
                # SAT_GUARD_RELEASE_VOTES consecutive moving cycles first.
                self._sat_release_votes += 1
                if self._sat_release_votes >= SAT_GUARD_RELEASE_VOTES:
                    _LOGGER.info(
                        "[%s] Sat-Guard released: slope %.2f°C/h, gap %.2f°C, action %s",
                        self.room_name, slope, gap, self.data.hvac_action,
                    )
                    self._sat_frozen_offset = None
                    self._sat_release_votes = 0
                else:
                    _LOGGER.debug(
                        "[%s] Sat-Guard: movement vote %d/%d",
                        self.room_name, self._sat_release_votes, SAT_GUARD_RELEASE_VOTES,
                    )
            else:
                # Stall persisted (or returned) before reaching the vote
                # threshold -> keep holding, restart the count.
                self._sat_release_votes = 0

        if self._sat_frozen_offset is not None:
            # Freeze = do not let the offset sink any further (the direction
            # that increases pressure). max() covers both offset signs,
            # because the compensated target rises whenever the offset falls.
            raw_offset = self.data.offset
            self.data.offset = max(raw_offset, self._sat_frozen_offset)
            if self.data.offset != raw_offset:
                _LOGGER.debug(
                    "[%s] Sat-Guard active: raw offset %.2f -> held at %.2f",
                    self.room_name, raw_offset, self.data.offset,
                )

    async def _calculate_preheat_minutes(self, target_temp: float | None = None, target_dt: datetime | None = None) -> int:
        """Calculate minutes needed to reach desired temperature."""
        # 1. Relevant target temperature
        check_temp = target_temp if target_temp is not None else self.data.desired_temp

        # 2. Current room temperature (with safety fallback)
        room_now = self.data.external_temp
        if room_now is None or room_now < 15.0:
            room_now = self.data.tado_temp

        # 3. Exit conditions (the "eco filter")
        if check_temp is None or check_temp < 7.0:
            self._last_reported_mins = 0
            return 0

        room_delta = check_temp - room_now

        # Already warm enough / gap too small -> no nervous jumping
        if room_delta <= 0.2:
            self._last_reported_mins = 0
            return 0

        # 4. Static weather factor from OUTDOOR temperature.
        #    Priority: dedicated outside sensor > weather entity > neutral.
        weather_factor = 1.0
        out_temp: float | None = None

        # 4a) Dedicated outside sensor (highest priority)
        outside_sensor = (
            self.entry.options.get(CONF_OUTSIDE_TEMP_SENSOR)
            or self.entry.data.get(CONF_OUTSIDE_TEMP_SENSOR)
        )
        if outside_sensor:
            out_state = self.hass.states.get(outside_sensor)
            if out_state and out_state.state not in (STATE_UNKNOWN, STATE_UNAVAILABLE):
                try:
                    out_temp = float(out_state.state)
                except (ValueError, TypeError):
                    out_temp = None
                    _LOGGER.warning(
                        "[%s] Outside sensor %s delivered invalid state: %s",
                        self.room_name, outside_sensor, out_state.state,
                    )

        # 4b) Fallback: current outdoor temperature from the weather entity
        if out_temp is None:
            weather_entity = (
                self.entry.options.get(CONF_WEATHER_SENSOR)
                or self.entry.data.get(CONF_WEATHER_SENSOR)
            )
            if weather_entity:
                w_state = self.hass.states.get(weather_entity)
                if w_state and w_state.attributes.get("current_temperature") is not None:
                    try:
                        out_temp = float(w_state.attributes["current_temperature"])
                    except (ValueError, TypeError):
                        out_temp = None

        # 4c) Compute the factor if we have ANY outdoor temperature
        if out_temp is not None:
            diff_outside = max(0.0, 18.0 - out_temp)
            # Room-specific cooling sensitivity
            r_rate = (
                0.05
                if any(k in self.room_name.lower() for k in ("office", "büro", "keller"))
                else 0.03
            )
            weather_factor = 1.0 + (diff_outside * r_rate)

        # 5. Core duration calculation
        safe_heating_rate = self.data.heating_rate if self.data.heating_rate > 0.1 else 1.5
        minutes_raw = (room_delta / safe_heating_rate) * 60 * weather_factor

        # Dynamic correction from the weather FORECAST (cached, shared)
        weather_factor_dynamic = await self.async_get_weather_correction_factor(minutes_raw)
        # Take cooling loss into account during the lead-in period (fixed-point, 3 iterations).
        # If there is no stock history, the term is skipped -> no default value.
        cool_lead_hrs = 0.0
        if (
            target_dt is not None
            and self.data.cooling_history
            and (self.data.cooling_rate or 0.0) > 0.02
        ):
            for _ in range(3):
                cool_lead_hrs = max(
                    0.0,
                    (target_dt - dt_util.now()).total_seconds() / 3600 - minutes_raw / 60,
                )
                effective_delta = room_delta + (self.data.cooling_rate or 0.0) * cool_lead_hrs
                minutes_raw = (effective_delta / safe_heating_rate) * 60 * weather_factor
        minutes_raw *= weather_factor_dynamic

        buffered = minutes_raw * (1 + self.learning_buffer / 100)
        new_val = int(max(self.min_preheat_minutes, min(self.max_preheat_minutes, buffered)))

        # 6. Spam filter & logging
        if (
            abs(new_val - self._last_reported_mins) >= 2
            or (new_val > 0 and self._last_reported_mins <= 0)
            or (new_val == 0 and self._last_reported_mins > 0)
        ):
            self._last_reported_mins = new_val
            # <<< NEW: While the preheat phase is latched, the recomputed
            # estimate is ignored by the state machine anyway -> suppress
            # the 30-second countdown flood in the INFO log.
            if not self._preheat_latched:
                _LOGGER.info(
                    "PREHEAT-ADJUST [%s]: Delta %.2f\u00b0C (Target %.1f, Cool +%.2f\u00b0C @ rate %.2f) -> WF %.2f (out: %s) / dyn WF %.2f -> %d Min",
                    self.room_name, room_delta, check_temp,
                    (self.data.cooling_rate or 0.0) * cool_lead_hrs,
                    self.data.cooling_rate or 0.0,
                    weather_factor,
                    f"{out_temp:.1f}" if out_temp is not None else "n/a",
                    weather_factor_dynamic,
                    new_val,
                )

        # IMPORTANT: Always return the currently calculated value,
        # not _last_reported_mins—otherwise, next_preheat_start will jump.
        return new_val
    
    async def async_set_desired_temperature(self, temperature: float) -> None:
        """Set desired temperature and trigger compensation immediately."""
        self.data.desired_temp = max(MIN_TEMP, min(MAX_TEMP, temperature))
        # Mandatory compensation update
        await self.async_calculate_and_apply_compensation(force=True)

    async def async_calculate_and_apply_compensation(self, force: bool = False) -> None:
        """Calculates the temperature correction and sends it, rounded, to Tado."""
        now = dt_util.utcnow()

        # 1. Preliminary check: Should anything be sent at all?
        if not force:
            if not self.data.compensation_enabled:
                return

            if self.data.window_open and not self.data.window_override:
                _LOGGER.debug("Compensation skipped: Window/door is open")
                return

            if self.data.battery_saver_enabled and self._last_compensation_time:
                if now < self._last_compensation_time + timedelta(minutes=self.backoff_minutes):
                    _LOGGER.debug("Battery Saver: Waiting period not yet expired")
                    return

        # 2. Calculate target value with “hard braking”
        if self.data.external_temp >= self.data.desired_temp:
            compensated_target = float(self.data.desired_temp)
            if self.data.desired_temp <= MIN_TEMP + 0.5:
                # Frost protection (5.0°C) – "Target reached" would be misleading here
                _LOGGER.debug(
                    "[%s] Frost protection active (room %.1f >= %.1f). Holding %.1f",
                    self.room_name, self.data.external_temp, self.data.desired_temp, compensated_target,
                )
            else:
                _LOGGER.debug("[%s] Target reached (%.1f >= %.1f). Fix at %.1f",
                             self.room_name, self.data.external_temp, self.data.desired_temp, compensated_target)

            force_send_due_to_target_reached = True
        else:
            raw_target = self.data.desired_temp - self.data.offset
            # <<< NEW (beta16, 1): 0.1° raster instead of 0.5. The Tado/HomeKit
            # chain verifiably accepts 0.1 setpoints (verified 16.12.: echo of
            # 22.1/22.2 exact). The old *2/2 rounding swallowed sub-0.5 target
            # fine-tuning (21.2 order landed in the same bucket as 21.0 when
            # raw sat below the .25 border) and had a banker's-rounding edge
            # at exact .25 boundaries (22.25 -> 22.0).
            compensated_target = round(raw_target, 1)
            force_send_due_to_target_reached = False
            
            _LOGGER.debug("[%s] Heating active. Target: %.1f, Offset: %.1f -> Compensated: %.1f",
                         self.room_name, self.data.desired_temp, self.data.offset, compensated_target)
        # <<< NEW (beta22, 1): heater-surface floor. Since the radiator-side
        # measurement reference (04.12.) the "offset" can be dominated by a
        # cold radiator surface. While heating, never let the compensated
        # target fall below the current room temperature; a target under the
        # room cannot start heating. Eco/off (hard-braking branch) untouched.
        if not force_send_due_to_target_reached and self.data.external_temp is not None:
            _floor = round(self.data.external_temp, 1)
            
            # <<< NEW (beta23, 1): hysteresis on the floor latch. Release only
            # when compensated clearly exceeds the floor (margin), otherwise
            # hold and keep raising to _floor - symmetric release flapped at
            # the target edge (21.12. 22:00-22:05: five pairs in five minutes).
            if self._target_floor_active:
                if compensated_target >= _floor + TARGET_FLOOR_RELEASE_MARGIN:
                    self._target_floor_active = False
                    _LOGGER.info(
                        "[%s] Target floor released: compensated %.1f >= room %.1f + %.1f",
                        self.room_name, compensated_target, _floor,
                        TARGET_FLOOR_RELEASE_MARGIN,
                    )
                else:
                    compensated_target = _floor
            elif compensated_target < _floor:
                self._target_floor_active = True
                _LOGGER.info(
                    "[%s] Target floor active: compensated %.1f < room %.1f "
                    "-> raised to %.1f (offset %.2f)",
                    self.room_name, compensated_target, _floor, _floor, self.data.offset,
                )
                compensated_target = _floor
                
        elif self._target_floor_active:
            self._target_floor_active = False
            _LOGGER.info("[%s] Target floor released (heating demand ended)", self.room_name)
        compensated_target = max(MIN_TEMP, min(MAX_TEMP, compensated_target))

        # 3. Tolerance check
        current_tado_target = self.data.tado_target
        diff = abs(compensated_target - current_tado_target)

        if not force and not force_send_due_to_target_reached and diff < self.tolerance:
            _LOGGER.debug("[%s] Change too small (%.2f < %.2f), no update necessary", self.room_name, diff, self.tolerance)

            return

        # 4. The actual command to the thermostat
        try:
            await self.hass.services.async_call(
                "climate",
                "set_temperature",
                {
                    "entity_id": self.tado_climate_entity,
                    "temperature": compensated_target,
                },
                blocking=False, # CHANGED to False
            )
            self._last_sent_compensated_target = compensated_target
            self._last_compensation_time = now
            self.data.compensated_target = compensated_target
        except Exception as err:
            _LOGGER.error("Error sending to Tado (%s): %s", self.room_name, err)
            
    async def async_force_compensation(self) -> None:
        """Force compensation, bypassing all checks except window."""
        # Still respect window detection unless overridden
        if self.data.window_open and not self.data.window_override:
            self.logger.info("[%s] Cannot force compensation: window is open", self.room_name)
            return

        await self.async_calculate_and_apply_compensation(force=True)

    async def async_reset_learning(self) -> None:
        """Reset heating and cooling cycle history and learning data."""
        self.data.heating_history.clear()
        self.data.heating_rate = DEFAULT_HEATING_RATE
        self._heating_start_time = None
        self._heating_start_temp = None
        # <<< NEW (beta15, C): reset the fallback rise frame too
        self._rise_tracking_start = None
        self._rise_tracking_temp = None
        self.data.cooling_history.clear()
        self.data.cooling_rate = DEFAULT_COOLING_RATE
        self._cooling_start_time = None
        self._cooling_start_temp = None
        self._cooling_cycle_learned = False   # <<< NEW
        self._cycle_learned = False
        # <<< NEW (beta17): reset gate-reject bookkeeping
        self._gate_reject_announced = False
        self._gate_reject_count = 0
        # Persist the emptied state immediately (awaited, not as a fire-and-
        # forget task) so the old values cannot return via the next storage
        # load and the reset survives a Home Assistant restart.
        await self._async_save_data()
        self.logger.info("Reset learning data for %s", self.room_name)

    def set_compensation_enabled(self, enabled: bool) -> None:
        """Enable or disable compensation."""
        self.data.compensation_enabled = enabled

    def set_battery_saver(self, enabled: bool) -> None:
        """Enable or disable battery saver mode."""
        self.data.battery_saver_enabled = enabled

    def set_window_override(self, override: bool) -> None:
        """Set window detection override."""
        self.data.window_override = override
    
    def set_saturation_guard(self, enabled: bool) -> None:
        """Enable or disable the saturation guard at runtime."""
        self.data.saturation_guard_enabled = enabled
        self.enable_saturation_guard = enabled
        if not enabled:
            self._sat_frozen_offset = None

    def _commit_heating_sample(self, rate: float, tag: str, ignition_deltat: float, outside: str) -> None:
        """Commits ONE learning sample to the heating history.
        Shared by _calculate_instant_heating_rate (tag='')
        and _calculate_phase_end_heating_rate (tag=' (phase-end)').
        Consolidates the commit blocks that were deliberately
        duplicated since beta14 ('Keep both blocks in sync!').
        Log format: unified on the instant variant (terminated with '.');
        the old phase-end variant used ':' — grep on 'phase-end' still matches.
        """
        self._cycle_learned = True
        self.data.heating_history.append(rate)
        if len(self.data.heating_history) > self.max_heating_cycles:
            self.data.heating_history.pop(0)
        self.data.heating_rate = sum(self.data.heating_history) / len(self.data.heating_history)
        self.hass.async_create_task(self._async_save_data())
        _LOGGER.info(
            "[%s] Heating cycle completed%s. Rate: %.2f°C/h (avg of %d cycles: %.2f°C/h), "
            "started at %.1f°C, ignition DeltaT: %.2f°C, out: %s",
            self.room_name, tag, rate,
            len(self.data.heating_history), self.data.heating_rate,
            self._heating_start_temp,
            ignition_deltat,
            outside,
        )

    def _calculate_instant_heating_rate(self, current_external_temp: float) -> float | None:
        """Measure the heating rates ONLY in the preheat mode (one sample per phase)."""
        # Gate: Learn only during the active preheat phase
        if not self.data.is_preheating:
            return None
        # Latch: Only ONE sample per phase — repeated sampling distorts
        # the history toward late-phase rates (delta shrinks -> rate decreases)
        if self._cycle_learned:
            return None

        if self._heating_start_time is None or self._heating_start_temp is None:
            return None

        # --- Lockout period after window closure (calming phase)  ---
        # Linked to ACTION 2 (confirmed end of ventilation), not to the raw
        # sensor timestamp: A brief opening of the door (< window_open_delay) has never
        # triggered window_open=True and must not interrupt the learning process.
        now = dt_util.utcnow()
        if (
            self._window_closed_at is not None
            and (now - self._window_closed_at).total_seconds() < 15 * 60
        ):
            _LOGGER.debug(
                "[%s] Learning paused (validated ventilation ended %.1f min ago)",
                self.room_name,
                (now - self._window_closed_at).total_seconds() / 60,
            )
            return None
        # 1. DEFINE VARIABLES
        # <<< NEW (beta21, 1): target-crossing clip - same sample class as the
        # phase-end path. Late HomeKit "heating" reports dilute the sample with
        # hold time (20.12. : anchor 08:05:59, crossing 08:37, completion
        # 09:43 -> 0.80°C / 1.62h = 0.49°C/h though the room rose at ~1.55°C/h).
        # Once the crossing is known, measure anchor -> crossing, else anchor -> now.
        if (
            self._heating_target_crossed_at is not None
            and self._heating_target_crossed_temp is not None
        ):
            duration_hrs = (
                self._heating_target_crossed_at - self._heating_start_time
            ).total_seconds() / 3600
            temp_diff = self._heating_target_crossed_temp - self._heating_start_temp
        else:
            duration_hrs = (now - self._heating_start_time).total_seconds() / 3600
            temp_diff = current_external_temp - self._heating_start_temp
        instant_rate = temp_diff / duration_hrs if duration_hrs > 0 else 0.0

        # 2. FILTER (to prevent too small/wrong numbers)
        if duration_hrs < 0.25 or temp_diff < 0.2 or instant_rate < 0.4:
            # <<< HOTFIX (beta17): the dampening belongs HERE. This gate runs
            # every 30 s cycle while the anchor exists and flooded the log
            # (observed 17.12.: ~40 "Cycle ignored" lines per room, while the
            # phase-end variant stayed silent all night). Announce once per
            # phase, then count silently; the CASE A summary reads the count.
            self._gate_reject_count += 1
            if not self._gate_reject_announced:
                self._gate_reject_announced = True
                _LOGGER.info(
                    "[%s] Heating sample below quality gates - suppressing further "
                    "gate reports this phase (Duration: %.2fh, Delta: %.2f°C, "
                    "Rate: %.2f°C/h)",
                    self.room_name, duration_hrs, _no_neg_zero(temp_diff), _no_neg_zero(instant_rate),
                )
            return None

        # 3. SECURITY-FILTER
        if instant_rate > MAX_HEATING_RATE:
            if not self._outlier_burst_active:
                # First occurrence in this phase -> announce once
                self._outlier_burst_active = True
                self._outlier_peak = instant_rate
                self._outlier_started = now
                self._outlier_count = 1
                _LOGGER.info(
                    "[%s] Heating rate above plausibility cap: rejecting samples "
                    "while rate > %.1f °C/h (first %.2f °C/h observed)",
                    self.room_name, MAX_HEATING_RATE, instant_rate,
                )
            else:
                # Ongoing burst -> track silently
                self._outlier_count += 1
                if instant_rate > self._outlier_peak:
                    self._outlier_peak = instant_rate
            return None
        elif self._outlier_burst_active:
            # Rate dropped below the cap -> burst ends, emit summary
            _burst_min = 0.0
            if self._outlier_started is not None:
                _burst_min = (now - self._outlier_started).total_seconds() / 60
            _LOGGER.info(
                "[%s] Heating burst ended: %d samples rejected, peak %.2f °C/h "
                "over %.0f min (cap %.1f °C/h)",
                self.room_name, self._outlier_count, self._outlier_peak,
                _burst_min, MAX_HEATING_RATE,
            )
            self._outlier_burst_active = False
            self._outlier_peak = 0.0
            self._outlier_started = None
            self._outlier_count = 0

        # 4. COMMIT (shared helper, formerly inline block)
        self._commit_heating_sample(
            instant_rate,
            "",
            (self.data.target_temperature or 0.0) - (self._heating_start_temp or 0.0),
            self._fmt_outside_temp(),
        )
        return instant_rate

    def _calculate_phase_end_heating_rate(self) -> float | None:
        """Fallback learning when the valve closed before the regular completion.

        Mild nights (observed 3x on Jay): Tado's own sensor is satisfied early,
        hvac_action leaves "heating" and the normal completion path never fires,
        yet the room reaches target via radiator/fan aftermath. Called once from
        CASE A (window end). Measures anchor -> FIRST TARGET CROSSING (clip):
        the hold period after crossing and the SpeedComfort overshoot tail are
        excluded, keeping the sample in the same class as regular completions.
        All regular quality gates apply (duration, delta, min/max rate).
        """
        if self._cycle_learned:
            return None
        if (
            self._heating_start_time is None
            or self._heating_start_temp is None
            or self._heating_target_crossed_at is None
            or self._heating_target_crossed_temp is None
        ):
            return None

        duration_hrs = (
            self._heating_target_crossed_at - self._heating_start_time
        ).total_seconds() / 3600
        temp_diff = self._heating_target_crossed_temp - self._heating_start_temp
        instant_rate = temp_diff / duration_hrs if duration_hrs > 0 else 0.0

        # Same quality gates as the regular completion (steps 2 + 3);
        # single-shot -> no burst bookkeeping needed here.
        if duration_hrs < 0.25 or temp_diff < 0.2 or instant_rate < 0.4:
            # <<< NEW (beta17): announce once per phase, then count silently
            self._gate_reject_count += 1
            if not self._gate_reject_announced:
                self._gate_reject_announced = True
                _LOGGER.info(
                    "[%s] Heating sample below quality gates - suppressing further "
                    "gate reports this phase (Duration: %.2fh, Delta: %.2f°C, "
                    "Rate: %.2f°C/h)",
                    self.room_name, duration_hrs, _no_neg_zero(temp_diff), _no_neg_zero(instant_rate),
                )
            return None
        if instant_rate > MAX_HEATING_RATE:
            _LOGGER.debug(
                "[%s] Phase-end sample ignored - rate %.2f°C/h exceeds cap %.1f",
                self.room_name, instant_rate, MAX_HEATING_RATE,
            )
            return None

        # Commit (shared helper, formerly duplicated inline block)
        self._commit_heating_sample(
            instant_rate,
            " (phase-end)",
            (self.data.target_temperature or 0.0) - (self._heating_start_temp or 0.0),
            self._fmt_outside_temp(),
        )
        return instant_rate
        
    @staticmethod
    def _trimmed_mean(values: list) -> float:
        """Robust average for learned rate histories (cooling).

        Ventilation artefacts (door left ajar, quick burst airing) can slip
        past the MAX_COOLING_RATE plausibility filter and badly distort a
        plain mean — observed factor ~2 in the bathroom history
        (single 0.98 sample lifted the mean from ~0.14 to ~0.25).
        Trim the lowest and highest sample before averaging; keep the
        plain mean for small histories where trimming would discard
        too much of the signal.
        NOTE: heating deliberately stays on the plain mean for now to
        preserve the ongoing two-week observation baseline.
        """
        if len(values) < 3:
            return sum(values) / len(values)
        ordered = sorted(values)
        trimmed = ordered[1:-1]
        return sum(trimmed) / len(trimmed)

    def _calculate_instant_cooling_rate(self, current_temp: float) -> float | None:
        """Determine the cooling rate from phases without active heating (case-specific)."""
        if self._cooling_start_time is None or self._cooling_start_temp is None:
            return None

        # Defensive redundancy: The call site already rejects window-open and
        # the calm phase. This second check mirrors the heating-rate function
        # and protects the sample if this method is ever called elsewhere.
        now = dt_util.utcnow()
        if (
            self._window_closed_at is not None
            and (now - self._window_closed_at).total_seconds() < 15 * 60
        ):
            return None

        duration_hrs = (now - self._cooling_start_time).total_seconds() / 3600
        temp_diff = self._cooling_start_temp - current_temp  # positive = cooling

        # Accumulation phase: Criteria not yet met -> continue monitoring
        if duration_hrs < COOLING_MIN_DURATION_HRS or temp_diff < COOLING_MIN_DELTA:
            return None

        instant_rate = temp_diff / duration_hrs

        # Plausibility check: Rapid heat loss occurs through ventilation and doors, not thermal loss
        if instant_rate > MAX_COOLING_RATE:
            _LOGGER.debug(
                "[%s] Cooling cycle ignored - rate %.2f°C/h exceeds max %.1f (likely ventilation)",
                self.room_name, instant_rate, MAX_COOLING_RATE,
            )
            return None

        # Latch: accept ONE sample per cooling phase (mirrors heating's _cycle_learned).
        # Without this, every 30 s cycle appends a near-identical value once the
        # thresholds are met, flooding the history with correlated samples.
        self._cooling_cycle_learned = True
        
        self.data.cooling_history.append(instant_rate)
        if len(self.data.cooling_history) > self.max_heating_cycles:
            self.data.cooling_history.pop(0)

        self.data.cooling_rate = self._trimmed_mean(self.data.cooling_history)
        self.hass.async_create_task(self._async_save_data())

        _LOGGER.info(
            "[%s] Cooling rate learned: %.3f°C/h (cycle: %.2fh, -%.2f°C, avg of %d cycles)",
            self.room_name, instant_rate, duration_hrs, temp_diff, len(self.data.cooling_history),
        )
        return instant_rate
        
    async def async_load_data(self) -> None:
        """Loads the historical heating rate from JSON storage at start-up."""
        stored_data = await self._store.async_load()
        if stored_data and "history" in stored_data:
            self.data.heating_history = stored_data["history"]
            # --- NEW: Calculate the average immediately upon loading ---
            if self.data.heating_history:
                self.data.heating_rate = sum(self.data.heating_history) / len(self.data.heating_history)
                
            _LOGGER.info(
                "Historical heating data for %s loaded. Current rate: %.4f °C/h", 
                self.room_name, self.data.heating_rate
            )
            
        cooling_hist = (stored_data or {}).get("cooling_history")
        if cooling_hist:
            self.data.cooling_history = cooling_hist
            self.data.cooling_rate = self._trimmed_mean(cooling_hist)
            _LOGGER.info(
                "Historical cooling data for %s loaded. Current rate: %.4f °C/h",
                self.room_name, self.data.cooling_rate,
            )
        # --- Restore preheat order (survives restarts) ---
        if stored_data and "preheat_order" in stored_data:
            order = stored_data["preheat_order"]
            raw_time = order.get("target_time")
            if raw_time is not None:
                # Store/JSON serializes `datetime.time` into a string (ISO format),
                # so we need to deserialize it after loading:
                if isinstance(raw_time, str):
                    parsed = dt_util.parse_time(raw_time)
                    if parsed is None:
                        _LOGGER.warning(
                            "[%s] Stored preheat time '%s' invalid, discarding order",
                            self.room_name, raw_time,
                        )
                        self.data.target_time = None
                        self.data.target_temperature = 0.0
                    else:
                        self.data.target_time = parsed
                        self.data.target_temperature = order.get("target_temperature", 0.0)
                else:
                    self.data.target_time = raw_time
                    self.data.target_temperature = order.get("target_temperature", 0.0)

                if self.data.target_time is not None:
                    _LOGGER.info(
                        "Restored preheat order for %s: %s @ %.1f°C",
                        self.room_name, self.data.target_time,
                        self.data.target_temperature or 0.0,
                    )

        # Storage has been read for this run; from now on an empty
        # history means "deliberately reset", not "not loaded yet".
        self._data_loaded = True
        self.async_update_listeners()

    async def _async_save_data(self) -> None:
        """Saves the current history and preheat order permanently."""
        await self._store.async_save({
            "history": self.data.heating_history,
            "cooling_history": self.data.cooling_history,
            "preheat_order": {
                "target_time": self.data.target_time,
                "target_temperature": self.data.target_temperature,
            },
        })