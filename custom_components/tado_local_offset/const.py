"""Constants for the Tado Local Offset integration."""
from datetime import timedelta
from typing import Final

from homeassistant.const import Platform 

# Integration domain
DOMAIN: Final = "tado_local_offset"

# Platforms
PLATFORMS: Final = [
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.SWITCH,
]

# Configuration keys
CONF_ROOM_NAME: Final = "room_name"
CONF_TADO_DEVICE: Final = "tado_device"
CONF_TADO_CLIMATE_ENTITY: Final = "tado_climate_entity"
CONF_TADO_TEMP_SENSOR: Final = "tado_temp_sensor"
CONF_TADO_HUMIDITY_SENSOR: Final = "tado_humidity_sensor"
CONF_EXTERNAL_TEMP_SENSOR: Final = "external_temp_sensor"
CONF_WINDOW_SENSOR: Final = "window_sensor"
CONF_ENABLE_WINDOW_DETECTION: Final = "enable_window_detection"
CONF_ENABLE_TEMP_DROP_DETECTION: Final = "enable_temp_drop_detection"
CONF_TEMP_DROP_THRESHOLD: Final = "temp_drop_threshold"
CONF_ENABLE_BATTERY_SAVER: Final = "enable_battery_saver"
CONF_TOLERANCE: Final = "tolerance"
# <<< NEW (beta18, 1): per-entry tolerance for the PREHEAT-RESULT reached
# verdict and the target-crossing tracker (default 0.1, as verified since
# beta13). Purely a verdict metric: planner, learning and sending stay
# untouched. 
CONF_REACHED_TOLERANCE: Final = "reached_tolerance"
DEFAULT_REACHED_TOLERANCE: Final = 0.1
MIN_REACHED_TOLERANCE: Final = 0.0
MAX_REACHED_TOLERANCE: Final = 0.5
CONF_BACKOFF_MINUTES: Final = "backoff_minutes"
CONF_ENABLE_PREHEAT: Final = "enable_preheat"
CONF_LEARNING_BUFFER: Final = "learning_buffer"
CONF_MIN_PREHEAT_MINUTES: Final = "min_preheat_minutes"
CONF_MAX_PREHEAT_MINUTES: Final = "max_preheat_minutes"
CONF_WINDOW_OPEN_DELAY: Final = "window_open_delay"
CONF_SOLAR_SENSOR: Final = "solar_sensor"
CONF_WEATHER_SENSOR: Final = "weather_sensor"
CONF_OUTSIDE_TEMP_SENSOR: Final = "outside_temp_sensor"
CONF_MAX_HEATING_CYCLES: Final = "max_heating_cycles"
CONF_ENABLE_SATURATION_GUARD: Final = "enable_saturation_guard"

# Default values
DEFAULT_TEMP_DROP_THRESHOLD: Final = 1.0
DEFAULT_TOLERANCE: Final = 0.2
DEFAULT_BACKOFF_MINUTES: Final = 15
DEFAULT_LEARNING_BUFFER: Final = 10
DEFAULT_MIN_PREHEAT_MINUTES: Final = 15
DEFAULT_MAX_PREHEAT_MINUTES: Final = 120
DEFAULT_DESIRED_TEMP: Final = 20.0
DEFAULT_HEATING_RATE: Final = 0.5  # °C per hour
DEFAULT_WINDOW_OPEN_DELAY: Final = 120
DEFAULT_MAX_HEATING_CYCLES: Final = 10

# Update intervals
UPDATE_INTERVAL: Final = timedelta(seconds=30)
HISTORY_CHECK_INTERVAL: Final = timedelta(minutes=5)

# Limits
MIN_TEMP: Final = 5.0
MAX_TEMP: Final = 25.0
MIN_TOLERANCE: Final = 0.1
MAX_TOLERANCE: Final = 2.0
MIN_BACKOFF: Final = 5
MAX_BACKOFF: Final = 60
MAX_OFFSET: Final = 5.0  # Maximum allowed offset to prevent invalid targets
MIN_HEATING_RATE: Final = 0.1
MAX_HEATING_RATE: Final = 2.5
MAX_HEATING_CYCLES: Final = 20  # Keep max last 20 cycles for learning

# Cooling rate learning
DEFAULT_COOLING_RATE: Final = 0.15    # °C per hour (initial value; will be overwritten once the system has learnt the setting)
MAX_COOLING_RATE: Final = 1.0         # Faster drop = ventilation, no loss
COOLING_MIN_DURATION_HRS: Final = 0.5 # Minimum duration of a cooling phase
COOLING_MIN_DELTA: Final = 0.15       # Minimum drop in temperature (in °C) before a reading is recorded

# Temperature drop detection
TEMP_DROP_WINDOW_MINUTES: Final = 5
TEMP_DROP_RATE_THRESHOLD: Final = 0.15  # °C per minute

# Window detection delays
WINDOW_OPEN_DELAY_SECONDS: Final = 120
WINDOW_CLOSE_DELAY_SECONDS: Final = 120  # 2 minutes

# Attribute names
ATTR_OFFSET: Final = "temperature_offset"
ATTR_COMPENSATED_TARGET: Final = "compensated_target"
ATTR_HEATING_RATE: Final = "heating_rate"
ATTR_PREHEAT_MINUTES: Final = "preheat_minutes"
ATTR_LAST_COMPENSATION: Final = "last_compensation"
ATTR_WINDOW_OPEN: Final = "window_open"
ATTR_COMPENSATION_ACTIVE: Final = "compensation_active"
ATTR_IS_PREHEATING: Final = "is_preheating"

# Saturation Guard (offset windup protection when actuator range is exhausted)
SAT_GUARD_WINDOW_MINUTES: Final = 20   # observation window for the slope
SAT_GUARD_MIN_DURATION_HRS: Final = 0.25  # minimum window span before judging
SAT_GUARD_MAX_SLOPE: Final = 0.1      # °C/h – below this the room counts as "stalled"
SAT_GUARD_MIN_GAP: Final = 0.3        # °C – target must be at least this far away
SAT_GUARD_GRACE_MINUTES = 30        # <<< NEW: warm-up grace after preheat ignition
SAT_GUARD_RELEASE_VOTES = 2        # <<< NEW: consecutive non-stall cycles required
                                   # to release a freeze via "movement" alone
# <<< NEW (beta23, 1): release hysteresis for the heater-surface floor.
# Symmetric release (compensated >= floor) flapped at the target edge
# (21.12. 22:00-22:05: five active/released pairs in five minutes).
TARGET_FLOOR_RELEASE_MARGIN: Final = 0.2

# Service names
SERVICE_FORCE_COMPENSATION: Final = "force_compensation"
SERVICE_RESET_LEARNING: Final = "reset_learning"
SERVICE_SET_PREHEAT: Final = "set_preheat"

# Service parameters
ATTR_TARGET_TIME: Final = "target_time"
ATTR_TARGET_TEMPERATURE: Final = "target_temperature"

# Storage keys
STORAGE_KEY: Final = f"{DOMAIN}_storage"
STORAGE_VERSION: Final = 1

# Device info
MANUFACTURER: Final = "Tado Local Offset"
MODEL: Final = "Virtual Thermostat"
VERSION: Final = "2026.11.2-beta23"
