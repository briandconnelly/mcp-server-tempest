import math
from datetime import UTC, datetime
from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator

_CARDINAL_POINTS = (
    "N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
    "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW",
)  # fmt: skip


def _rfc3339(epoch: int | None) -> str | None:
    """RFC3339 UTC form of a Unix epoch-seconds timestamp."""
    if epoch is None:
        return None
    return datetime.fromtimestamp(epoch, tz=UTC).isoformat()


def _cardinal(degrees: float) -> str:
    """16-point compass direction for a bearing in degrees, matching the
    forecast's upstream `wind_direction_cardinal`. Sectors are 22.5° wide,
    centered on each point, and half-open: N is [348.75, 11.25), so exactly
    11.25° is NNE."""
    # Round half up, not round()'s half-to-even, so every sector boundary
    # resolves clockwise the same way.
    return _CARDINAL_POINTS[int((degrees % 360) / 22.5 + 0.5) % 16]


def _truncate_fractional(value: object) -> object:
    """Accept a fractional upstream value for an integer reading, truncating
    it (e.g. humidity 58.5 -> 58), so a single fractional reading can't reject
    the whole response. Only for readings that are integers by nature; a
    measurement that can be fractional is typed float and kept exact."""
    if isinstance(value, float) and math.isfinite(value):
        return int(value)
    return value


def _representable_epoch(value: int | None) -> int | None:
    """Reject epochs that can't be rendered as RFC3339, so a bad upstream
    value fails validation (upstream_invalid_response) instead of crashing
    the `*_at` computed fields while the response is built."""
    if value is not None:
        try:
            datetime.fromtimestamp(value, tz=UTC)
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError(f"epoch {value} is out of range") from exc
    return value


# Enums for better type safety
class DeviceType(str, Enum):
    TEMPEST = "ST"  # Tempest outdoor sensor
    AIR = "AR"  # Air sensor (temperature, humidity, pressure, lightning)
    SKY = "SK"  # Sky sensor (wind, rain, solar radiation, UV)
    HUB = "HB"  # Hub


class Environment(str, Enum):
    INDOOR = "indoor"
    OUTDOOR = "outdoor"


class PressureTrend(str, Enum):
    STEADY = "steady"
    RISING = "rising"
    FALLING = "falling"


class TemperatureUnit(str, Enum):
    FAHRENHEIT = "f"
    CELSIUS = "c"


class WindUnit(str, Enum):
    MPH = "mph"
    MPS = "mps"  # meters per second
    KPH = "kph"


class PressureUnit(str, Enum):
    INHG = "inhg"  # inches of mercury
    MB = "mb"  # millibars
    HPA = "hpa"  # hectopascals


class PrecipUnit(str, Enum):
    INCHES = "in"
    MILLIMETERS = "mm"


class DistanceUnit(str, Enum):
    MILES = "mi"
    KILOMETERS = "km"


class DirectionUnit(str, Enum):
    CARDINAL = "cardinal"
    DEGREES = "degrees"


class UnitSystem(str, Enum):
    IMPERIAL = "imperial"
    METRIC = "metric"


# Base Models
class APIStatus(BaseModel):
    """API response status information"""

    status_code: int = Field(description="Response status code (0 = SUCCESS)")
    status_message: str


class Units(BaseModel):
    """Unit specifications for measurements"""

    units_temp: TemperatureUnit
    units_wind: WindUnit
    units_pressure: PressureUnit
    units_precip: PrecipUnit
    units_distance: DistanceUnit
    units_direction: DirectionUnit | None = None
    units_other: UnitSystem


# Units of the numeric values in an observation payload. WeatherFlow's
# /observations/station endpoint reports SI/metric values; `station_units` in
# the same payload is the station owner's *display preference*, not the units
# of the observation values. Confirmed live 2026-09-27: an imperial-preference
# station returned air_temperature 12.5 beside units_temp "f" while the
# forecast snapshot read 12 °C.
OBSERVATION_VALUE_UNITS = Units(
    units_temp=TemperatureUnit.CELSIUS,
    units_wind=WindUnit.MPS,
    units_pressure=PressureUnit.MB,
    units_precip=PrecipUnit.MILLIMETERS,
    units_distance=DistanceUnit.KILOMETERS,
    units_direction=DirectionUnit.DEGREES,
    units_other=UnitSystem.METRIC,
)


class Location(BaseModel):
    """Geographic location information"""

    latitude: float
    longitude: float
    timezone: str = Field(description="IANA timezone identifier", examples=["America/Los_Angeles"])
    timezone_offset_minutes: int = Field(
        description=(
            "UTC offset in minutes (negative for west of UTC) in effect when "
            "this data was fetched; it changes across daylight-saving "
            "transitions. Use the IANA `timezone` for time calculations."
        )
    )


# Device Models
class DeviceMeta(BaseModel):
    """Device-specific metadata"""

    agl: float = Field(description="Height above ground level in meters")
    environment: Environment
    name: str = Field(description="Device name/serial number")
    wifi_network_name: str | None = None


class DeviceSettings(BaseModel):
    """Device-specific configuration settings"""

    show_precip_final: bool | None = None


class Device(BaseModel):
    """Weather station device information"""

    device_id: int
    device_type: DeviceType
    serial_number: str | None = Field(None, description="Device serial number (None if inactive)")
    firmware_revision: str
    hardware_revision: str

    @field_validator("firmware_revision", "hardware_revision", mode="before")
    @classmethod
    def _revision_as_text(cls, value: object) -> object:
        # Revisions are version labels; upstream sends them as strings, but a
        # bare number ("174" vs 174) names the same revision.
        return str(value) if type(value) is int else value

    device_meta: DeviceMeta
    device_settings: DeviceSettings | None = None


# Station Models
class StationMeta(BaseModel):
    """Station metadata"""

    elevation: float = Field(description="Station elevation in meters above sea level")
    share_with_wf: bool = Field(description="Whether data is shared with WeatherFlow")
    share_with_wu: bool = Field(description="Whether data is shared with Weather Underground")


class StationItem(BaseModel):
    """Station measurement item configuration"""

    item: str = Field(examples=["air_temperature_humidity"])
    station_id: int
    station_item_id: int
    location_id: int
    location_item_id: int
    device_id: int | None = Field(
        None, description="Device reporting this item; null when upstream names none"
    )
    sort: int | None = None


class StationCapability(BaseModel):
    """Station measurement capability"""

    capability: str
    device_id: int | None = None
    environment: Environment
    agl: float | None = Field(None, description="Height above ground level in meters")
    show_precip_final: bool | None = None


class WeatherStation(BaseModel):
    """Complete weather station information"""

    station_id: int
    name: str = Field(description="Internal name of the weather station", examples=["Seattle"])
    public_name: str = Field(
        description="Public display name of the station", examples=["Fairview Ave E"]
    )
    latitude: float
    longitude: float
    timezone: str = Field(description="IANA timezone identifier", examples=["America/Los_Angeles"])
    timezone_offset_minutes: int = Field(
        description=(
            "UTC offset in minutes (negative for west of UTC) in effect when "
            "this data was fetched; it changes across daylight-saving "
            "transitions. Use the IANA `timezone` for time calculations."
        )
    )
    created_epoch: int = Field(description="Unix timestamp when the station was created")
    last_modified_epoch: int = Field(description="Unix timestamp of last station modification")
    is_local_mode: bool
    station_meta: StationMeta
    devices: list[Device]
    station_items: list[StationItem]
    capabilities: list[StationCapability] | None = None


# Weather/Forecast Models
class DailyForecast(BaseModel):
    """Daily weather forecast"""

    air_temp_high: float
    air_temp_low: float
    day_num: int = Field(ge=1, le=31)
    day_start_local: int = Field(description="Unix timestamp for start of day in local time")
    month_num: int = Field(ge=1, le=12)
    icon: str = Field(examples=["clear-day"])
    conditions: str = Field(examples=["Clear"])
    precip_probability: int = Field(ge=0, le=100)
    precip_type: str | None = Field(None, examples=["rain"])
    precip_icon: str | None = None
    sunrise: int = Field(description="Unix timestamp for sunrise")
    sunset: int = Field(description="Unix timestamp for sunset")

    @field_validator(
        "day_num",
        "day_start_local",
        "month_num",
        "precip_probability",
        "sunrise",
        "sunset",
        mode="before",
    )
    @classmethod
    def _integer_reading(cls, value: object) -> object:
        return _truncate_fractional(value)

    @field_validator("day_start_local", "sunrise", "sunset")
    @classmethod
    def _epoch(cls, value: int) -> int | None:
        return _representable_epoch(value)

    @computed_field(description="RFC3339 UTC form of `day_start_local` (local midnight).")
    @property
    def day_start_at(self) -> str:
        return datetime.fromtimestamp(self.day_start_local, tz=UTC).isoformat()

    @computed_field(description="RFC3339 UTC form of `sunrise`.")
    @property
    def sunrise_at(self) -> str:
        return datetime.fromtimestamp(self.sunrise, tz=UTC).isoformat()

    @computed_field(description="RFC3339 UTC form of `sunset`.")
    @property
    def sunset_at(self) -> str:
        return datetime.fromtimestamp(self.sunset, tz=UTC).isoformat()


class HourlyForecast(BaseModel):
    """Hourly weather forecast"""

    air_temperature: float
    local_day: int
    local_hour: int = Field(ge=0, le=23)
    time: int = Field(description="Unix timestamp")
    precip: float = Field(ge=0, description="Precipitation amount")
    precip_probability: int = Field(ge=0, le=100)
    precip_type: str | None = None
    relative_humidity: int = Field(ge=0, le=100)
    sea_level_pressure: float
    wind_avg: float = Field(ge=0)
    wind_direction: float = Field(ge=0, le=360, description="Wind direction in degrees")
    wind_direction_cardinal: str = Field(examples=["NE"])
    wind_gust: float = Field(ge=0)
    conditions: str
    icon: str
    feels_like: float = Field(description="Apparent temperature")
    uv: float = Field(ge=0)

    @field_validator(
        "local_day", "local_hour", "time", "precip_probability", "relative_humidity", mode="before"
    )
    @classmethod
    def _integer_reading(cls, value: object) -> object:
        return _truncate_fractional(value)

    @field_validator("time")
    @classmethod
    def _epoch(cls, value: int) -> int | None:
        return _representable_epoch(value)

    @computed_field(description="RFC3339 UTC form of `time` (start of the forecast hour).")
    @property
    def starts_at(self) -> str:
        return datetime.fromtimestamp(self.time, tz=UTC).isoformat()


class CurrentConditions(BaseModel):
    """Current weather conditions"""

    air_temperature: float
    conditions: str
    feels_like: float = Field(description="Apparent temperature")
    icon: str
    relative_humidity: int = Field(ge=0, le=100)
    sea_level_pressure: float
    wind_avg: float = Field(ge=0)
    wind_gust: float = Field(ge=0)
    wind_direction: float = Field(ge=0, le=360, description="Wind direction in degrees")
    wind_direction_cardinal: str
    uv: int = Field(ge=0)
    time: int = Field(description="Unix timestamp of observation")
    # Additional measurements
    solar_radiation: float | None = None
    brightness: float | None = Field(None, description="Light intensity in lux")
    dew_point: float | None = None
    wet_bulb_temperature: float | None = None
    # Lightning data
    lightning_strike_last_epoch: int | None = Field(
        None, description="Unix timestamp of last lightning strike"
    )
    lightning_strike_last_distance: int | None = None
    lightning_strike_count: int | None = None
    lightning_strike_count_last_1hr: int | None = None
    lightning_strike_count_last_3hr: int | None = None
    # Precipitation accumulations
    precip_accum_last_1hr: float | None = None
    precip_accum_local_day: float | None = None
    precip_accum_local_yesterday: float | None = None

    @field_validator(
        "relative_humidity",
        "uv",
        "time",
        "lightning_strike_last_epoch",
        "lightning_strike_last_distance",
        "lightning_strike_count",
        "lightning_strike_count_last_1hr",
        "lightning_strike_count_last_3hr",
        mode="before",
    )
    @classmethod
    def _integer_reading(cls, value: object) -> object:
        return _truncate_fractional(value)

    @field_validator("time", "lightning_strike_last_epoch")
    @classmethod
    def _epoch(cls, value: int | None) -> int | None:
        return _representable_epoch(value)

    @computed_field(description="RFC3339 UTC form of `time`.")
    @property
    def observed_at(self) -> str:
        return datetime.fromtimestamp(self.time, tz=UTC).isoformat()

    @computed_field(
        description=(
            "RFC3339 UTC form of `lightning_strike_last_epoch`; null (omitted in "
            "summary mode) when no strike is recorded."
        )
    )
    @property
    def lightning_strike_last_at(self) -> str | None:
        return _rfc3339(self.lightning_strike_last_epoch)


class Forecast(BaseModel):
    """Weather forecast data"""

    daily: list[DailyForecast]
    hourly: list[HourlyForecast]


# Observation Models
class WeatherObservation(BaseModel):
    """Detailed weather observation.

    Every measurement is optional: stations omit readings they do not report
    (missing sensor, low-battery wind shutdown, firmware differences). An
    absent reading stays None and is omitted from tool output, so it is never
    confused with a measured zero.
    """

    timestamp: int = Field(description="Unix timestamp of the observation")
    air_temperature: float | None = None
    barometric_pressure: float | None = None
    station_pressure: float | None = Field(None, description="Station-level atmospheric pressure")
    pressure_trend: PressureTrend | None = None
    sea_level_pressure: float | None = Field(
        None, description="Sea level adjusted atmospheric pressure"
    )
    relative_humidity: int | None = Field(None, ge=0, le=100)
    precip: float | None = Field(None, ge=0, description="Current precipitation rate")
    precip_accum_last_1hr: float | None = Field(None, ge=0)
    precip_accum_local_day: float | None = Field(None, ge=0)
    precip_accum_local_day_final: float | None = Field(
        None, ge=0, description="Final precipitation total for current day"
    )
    precip_accum_local_yesterday: float | None = Field(None, ge=0)
    precip_accum_local_yesterday_final: float | None = Field(
        None, ge=0, description="Final precipitation total for yesterday"
    )
    precip_analysis_type_yesterday: int | None = None
    precip_minutes_local_day: int | None = Field(None, ge=0)
    precip_minutes_local_yesterday: int | None = Field(None, ge=0)
    precip_minutes_local_yesterday_final: int | None = Field(
        None, ge=0, description="Final minutes of precipitation yesterday"
    )
    wind_avg: float | None = Field(None, ge=0)
    wind_direction: int | None = Field(None, ge=0, le=360, description="Wind direction in degrees")
    wind_gust: float | None = Field(None, ge=0)
    wind_lull: float | None = Field(None, ge=0, description="Wind lull (minimum wind speed)")
    solar_radiation: float | None = Field(None, ge=0)
    uv: float | None = Field(None, ge=0)
    brightness: float | None = Field(None, ge=0, description="Light intensity in lux")
    lightning_strike_last_epoch: int | None = Field(
        None, description="Unix timestamp of last lightning strike"
    )
    lightning_strike_last_distance: int | None = None
    lightning_strike_count: int | None = Field(None, ge=0)
    lightning_strike_count_last_1hr: int | None = Field(None, ge=0)
    lightning_strike_count_last_3hr: int | None = Field(None, ge=0)
    feels_like: float | None = Field(
        None, description="Apparent temperature (heat index or wind chill)"
    )
    heat_index: float | None = None
    wind_chill: float | None = None
    dew_point: float | None = None
    wet_bulb_temperature: float | None = None
    wet_bulb_globe_temperature: float | None = None
    delta_t: float | None = Field(
        None, description="Delta T (difference between air temp and wet bulb temp)"
    )
    air_density: float | None = None

    @field_validator(
        "timestamp",
        "relative_humidity",
        "precip_analysis_type_yesterday",
        "precip_minutes_local_day",
        "precip_minutes_local_yesterday",
        "precip_minutes_local_yesterday_final",
        "wind_direction",
        "lightning_strike_last_epoch",
        "lightning_strike_last_distance",
        "lightning_strike_count",
        "lightning_strike_count_last_1hr",
        "lightning_strike_count_last_3hr",
        mode="before",
    )
    @classmethod
    def _integer_reading(cls, value: object) -> object:
        return _truncate_fractional(value)

    @field_validator("timestamp", "lightning_strike_last_epoch")
    @classmethod
    def _epoch(cls, value: int | None) -> int | None:
        return _representable_epoch(value)

    @computed_field(description="RFC3339 UTC form of `timestamp`.")
    @property
    def observed_at(self) -> str:
        return datetime.fromtimestamp(self.timestamp, tz=UTC).isoformat()

    @computed_field(
        description=(
            "RFC3339 UTC form of `lightning_strike_last_epoch`; null (omitted in "
            "summary mode) when no strike is recorded."
        )
    )
    @property
    def lightning_strike_last_at(self) -> str | None:
        return _rfc3339(self.lightning_strike_last_epoch)

    @computed_field(
        description=(
            "16-point compass form of `wind_direction` (e.g. NNE); the direction "
            "the wind blows from. Omitted when `wind_direction` is unavailable."
        )
    )
    @property
    def wind_direction_cardinal(self) -> str | None:
        return None if self.wind_direction is None else _cardinal(self.wind_direction)


# Main Response Models
class StationsResponse(BaseModel):
    """Response containing multiple weather stations"""

    stations: list[WeatherStation]
    status: APIStatus


class StationResponse(WeatherStation):
    """Response for a single weather station (inherits all WeatherStation fields)"""

    pass


class ForecastResponse(BaseModel):
    """Weather forecast response"""

    forecast: Forecast
    current_conditions: CurrentConditions
    # Upstream omits it; the fetcher passes the requested id alongside the
    # upstream payload, so the published schema can mark it required.
    station_id: int = Field(description="The station this forecast is for, echoed from the request")
    location_name: str = Field(examples=["Seattle"])
    latitude: float
    longitude: float
    timezone: str = Field(description="IANA timezone identifier", examples=["America/Los_Angeles"])
    timezone_offset_minutes: int = Field(
        description=(
            "UTC offset in minutes in effect when this forecast was fetched; it "
            "changes across daylight-saving transitions. Use the IANA "
            "`timezone` for time calculations."
        )
    )
    units: Units = Field(
        description=(
            "Units of the forecast values, as reported by WeatherFlow (metric "
            "by default). May differ from the station owner's display "
            "preference, which this result does not carry: read `station_units` "
            "from tempest_get_observation for it."
        )
    )
    # Truncation transparency. Populated by the get_forecast tool, not the
    # upstream API; defaults keep `ForecastResponse(**raw_upstream)` working.
    truncated: bool = Field(
        default=False,
        description=(
            "True iff fewer entries were returned than the effective target: "
            "the explicit hours/days, or the default depth (6 hourly / 2 daily) "
            "for an omitted axis. The only cause is an upstream shortfall: "
            "hours/days are honored as given in both summary and detailed "
            "modes, so no server-side cap can clip them."
        ),
    )
    requested_hours: int | None = Field(
        default=None,
        description="hours value the agent explicitly requested; omitted when not provided.",
    )
    requested_days: int | None = Field(
        default=None,
        description="days value the agent explicitly requested; omitted when not provided.",
    )
    returned_hours: int | None = Field(
        default=None, description="Number of hourly entries actually returned."
    )
    returned_days: int | None = Field(
        default=None, description="Number of daily entries actually returned."
    )
    truncation_hint: str | None = Field(
        default=None,
        description=(
            "Factual note, present only when truncated=true; states how many "
            "entries upstream supplied versus the requested or default count. Not a "
            "repair — the missing entries do not exist upstream."
        ),
    )


class ObservationResponse(BaseModel):
    """Weather observation response"""

    # Upstream never sends `units`, so it needs a default to parse — but the
    # handler always emits it, so publish it as required. Leaves `extra` unset
    # (test_runtime_models_remain_permissive still holds). ObservationResponse
    # has no other defaulted fields, so nothing else becomes required.
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)

    outdoor_keys: list[str] = Field(description="List of available outdoor measurement field names")
    obs: list[WeatherObservation]
    observation_available: bool = Field(
        default=False,
        description=(
            "False when the station returned no current reading (`obs` is "
            "empty): report that no current data is available rather than "
            "conditions. Judge a reading's age by `observed_at`."
        ),
    )
    station_id: int
    station_name: str = Field(examples=["Seattle"])
    public_name: str = Field(
        description="Public display name of the station", examples=["Lake Union"]
    )
    latitude: float
    longitude: float
    elevation: float = Field(description="Elevation of the station in meters")
    is_public: bool
    timezone: str = Field(description="IANA timezone identifier", examples=["America/Los_Angeles"])
    station_units: Units = Field(
        description=(
            "The station owner's display preference. NOT the units of the values "
            "in `obs`; read `units` for those and convert when presenting."
        )
    )
    units: Units = Field(
        default_factory=lambda: OBSERVATION_VALUE_UNITS.model_copy(),
        description="Units of the numeric values in `obs` (always metric/SI).",
    )
    status: APIStatus
