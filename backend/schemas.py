"""空间要素契约、多区域场景清单（SceneManifest v1）与调度响应模型。"""

from __future__ import annotations

from datetime import datetime
from math import ceil, cos, floor, radians, sin, sqrt
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AliasChoices,
    BaseModel,
    Field,
    FiniteFloat,
    StringConstraints,
    model_validator,
)

MAX_SCENE_VOXELS = 150_000

_WGS84_A = 6_378_137.0
_WGS84_F = 1 / 298.257223563
_WGS84_E2 = _WGS84_F * (2 - _WGS84_F)


def _validate_safe_filename(value: str) -> str:
    cleaned = value.strip()
    if not cleaned or "\x00" in cleaned:
        raise ValueError("场景文件名不能为空或包含空字符")
    if cleaned.startswith(("/", "\\", "~")) or ":" in cleaned:
        raise ValueError(f"场景文件禁止使用绝对路径或盘符路径：{value}")
    posix_path = PurePosixPath(cleaned)
    win_path = PureWindowsPath(cleaned)
    if (
        posix_path.is_absolute()
        or win_path.is_absolute()
        or any(part in {"", ".", ".."} for part in (*posix_path.parts, *win_path.parts))
    ):
        raise ValueError(f"场景文件禁止包含路径穿越段：{value}")
    return cleaned


def _project_bounds_enu(
    min_lon: float,
    min_lat: float,
    max_lon: float,
    max_lat: float,
    origin_lon: float,
    origin_lat: float,
) -> tuple[float, float, float, float]:
    def surface_ecef(lon_deg: float, lat_deg: float) -> tuple[float, float, float]:
        lam, phi = radians(lon_deg), radians(lat_deg)
        sin_p, cos_p = sin(phi), cos(phi)
        normal = _WGS84_A / sqrt(1.0 - _WGS84_E2 * sin_p * sin_p)
        return (
            normal * cos_p * cos(lam),
            normal * cos_p * sin(lam),
            normal * (1.0 - _WGS84_E2) * sin_p,
        )

    lam0, phi0 = radians(origin_lon), radians(origin_lat)
    ox, oy, oz = surface_ecef(origin_lon, origin_lat)
    ex, ey = -sin(lam0), cos(lam0)
    nx, ny, nz = -sin(phi0) * cos(lam0), -sin(phi0) * sin(lam0), cos(phi0)
    easts: list[float] = []
    norths: list[float] = []
    for lon in (min_lon, max_lon):
        for lat in (min_lat, max_lat):
            px, py, pz = surface_ecef(lon, lat)
            dx, dy, dz = px - ox, py - oy, pz - oz
            easts.append(dx * ex + dy * ey)
            norths.append(dx * nx + dy * ny + dz * nz)
    return min(easts), min(norths), max(easts), max(norths)


Longitude = Annotated[FiniteFloat, Field(ge=-180, le=180)]
Latitude = Annotated[FiniteFloat, Field(ge=-90, le=90)]
NonnegativeMeters = Annotated[FiniteFloat, Field(ge=0)]
PositiveMeters = Annotated[FiniteFloat, Field(gt=0)]
NonemptyString = Annotated[str, Field(min_length=1)]
SceneIdString = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$"),
]
SafeRelativeFilename = Annotated[str, AfterValidator(_validate_safe_filename)]

BuildingCategory = Literal[
    "teaching",
    "lab",
    "dorm",
    "canteen",
    "library",
    "office",
    "commercial",
    "residential",
    "public",
    "medical",
    "sports",
    "service",
    "other",
]
MissionType = Literal["delivery", "inspection"]
FlightPhase = Literal["takeoff", "cruise", "landing", "transition"]
EmergencyType = Literal["wind_gust", "temp_nofly", "low_battery"]
LLMMode = Literal["live_llm", "fallback_mock"]
PresetIcon = Literal["package", "aircraft", "warning", "pin", "pad", "route", "zone", "agent"]
DispatchNoticeType = Literal[
    "help",
    "out_of_scope",
    "needs_intent",
    "needs_clarification",
    "clarification_closed",
    "constraint_conflict",
    "needs_spatial_location",
    "airspace_report",
]


class FeatureProperties(BaseModel, frozen=True):
    id: NonemptyString
    name: NonemptyString


class BuildingProperties(FeatureProperties):
    height: PositiveMeters
    category: BuildingCategory
    base_alt: NonnegativeMeters = 0
    collision_top_alt: NonnegativeMeters | None = None

    @model_validator(mode="after")
    def check_collision_height(self) -> BuildingProperties:
        if self.collision_top_alt is not None and self.collision_top_alt < self.base_alt + self.height - 1e-8:
            raise ValueError("The collision ceiling must cover the modeled roof")
        return self


class VertiportProperties(FeatureProperties):
    type: Literal["logistics", "inspection", "emergency"]
    altitude: NonnegativeMeters
    host_building_id: NonemptyString | None = None


class AltitudeRange(BaseModel, frozen=True):
    min_alt: NonnegativeMeters
    max_alt: NonnegativeMeters

    @model_validator(mode="after")
    def check_altitude_order(self) -> AltitudeRange:
        if self.max_alt <= self.min_alt:
            raise ValueError("max_alt must be greater than min_alt")
        return self


class NoFlyProperties(FeatureProperties, AltitudeRange):
    reason: NonemptyString


class DynamicHazard(AltitudeRange):
    center_lon: Longitude
    center_lat: Latitude
    radius_m: PositiveMeters


class GroundPoint(BaseModel, frozen=True):
    lon: Longitude
    lat: Latitude


class SceneBounds(BaseModel, frozen=True):
    min_lon: Longitude
    min_lat: Latitude
    max_lon: Longitude
    max_lat: Latitude

    @model_validator(mode="after")
    def check_bounds_order(self) -> SceneBounds:
        if self.min_lon >= self.max_lon or self.min_lat >= self.max_lat:
            raise ValueError("场景经纬度边界必须满足 min_lon < max_lon 且 min_lat < max_lat")
        return self

    @property
    def as_tuple(self) -> tuple[float, float, float, float]:
        return (self.min_lon, self.min_lat, self.max_lon, self.max_lat)


class SceneFiles(BaseModel, frozen=True):
    buildings: SafeRelativeFilename = "buildings.geojson"
    vertiports: SafeRelativeFilename = "vertiports.geojson"
    nofly_zones: SafeRelativeFilename = "nofly_zones.geojson"
    roads: SafeRelativeFilename | None = None
    places: SafeRelativeFilename | None = None
    terrain: SafeRelativeFilename | None = None


class SceneGrid(BaseModel, frozen=True):
    horizontal_resolution_m: PositiveMeters = 18.0
    vertical_resolution_m: PositiveMeters = 10.0


class SceneAliases(BaseModel, frozen=True):
    vertiports: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    nofly_zones: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    landmarks: dict[str, str] = Field(default_factory=dict)


class SceneDefaultDeparture(BaseModel, frozen=True):
    pad_id: NonemptyString | None = None
    area_aliases: dict[str, str] = Field(default_factory=dict)


class ScenePreset(BaseModel, frozen=True):
    id: NonemptyString
    label: NonemptyString
    query: NonemptyString
    icon: PresetIcon = "route"
    auto_play: bool = False
    show_in_composer: bool = True
    welcome_label: str | None = None
    welcome_emoji: str | None = None


class DirectorChapter(BaseModel, frozen=True):
    step: Annotated[int, Field(ge=1, le=5)]
    title: NonemptyString
    caption: NonemptyString


class SceneDirectorConfig(BaseModel, frozen=True):
    query: NonemptyString
    chapters: tuple[DirectorChapter, ...] = ()


class SceneUI(BaseModel, frozen=True):
    area_label: str = "低空示范区"
    short_prefix: str = ""
    placeholder: str = "例如：从 VP01 巡检至 VP04"
    clarify_placeholder: str = "例如：VP01"
    help_example: str = ""
    clarify_example: str = ""
    disambiguation_label: str = "同名地标消歧"
    presets: tuple[ScenePreset, ...] = ()
    director: SceneDirectorConfig | None = None


class SceneManifest(BaseModel, frozen=True):
    schema_version: Literal[1] = Field(default=1, validation_alias=AliasChoices("schema_version", "version"))
    id: SceneIdString
    name: NonemptyString
    short_name: NonemptyString
    bounds: SceneBounds
    origin: GroundPoint
    files: SceneFiles = Field(default_factory=SceneFiles)
    grid: SceneGrid = Field(default_factory=SceneGrid)
    ceiling_m: PositiveMeters = 100.0
    aliases: SceneAliases = Field(default_factory=SceneAliases)
    text_normalizations: dict[str, str] = Field(default_factory=dict)
    default_departure: SceneDefaultDeparture = Field(default_factory=SceneDefaultDeparture)
    ui: SceneUI = Field(default_factory=SceneUI)

    @model_validator(mode="after")
    def validate_origin_and_voxel_budget(self) -> SceneManifest:
        lon_span = self.bounds.max_lon - self.bounds.min_lon
        lat_span = self.bounds.max_lat - self.bounds.min_lat
        lon_pad = max(0.05, lon_span)
        lat_pad = max(0.05, lat_span)
        if not (
            self.bounds.min_lon - lon_pad <= self.origin.lon <= self.bounds.max_lon + lon_pad
            and self.bounds.min_lat - lat_pad <= self.origin.lat <= self.bounds.max_lat + lat_pad
        ):
            raise ValueError("局部 ENU 原点 origin 超出场景范围 bounds 的合理邻域")
        west, south, east, north = _project_bounds_enu(
            self.bounds.min_lon,
            self.bounds.min_lat,
            self.bounds.max_lon,
            self.bounds.max_lat,
            self.origin.lon,
            self.origin.lat,
        )
        nx = floor((east - west) / self.grid.horizontal_resolution_m + 0.5)
        ny = floor((north - south) / self.grid.horizontal_resolution_m + 0.5)
        nz = ceil(self.ceiling_m / self.grid.vertical_resolution_m)
        if nx <= 0 or ny <= 0 or nz <= 0:
            raise ValueError("场景体素网格维度必须大于 0")
        total_voxels = nx * ny * nz
        if total_voxels > MAX_SCENE_VOXELS:
            raise ValueError(f"场景总体素数 {total_voxels} 超过契约硬上限 {MAX_SCENE_VOXELS}")
        return self

    def voxel_shape(self) -> tuple[int, int, int]:
        west, south, east, north = _project_bounds_enu(
            self.bounds.min_lon,
            self.bounds.min_lat,
            self.bounds.max_lon,
            self.bounds.max_lat,
            self.origin.lon,
            self.origin.lat,
        )
        return (
            floor((east - west) / self.grid.horizontal_resolution_m + 0.5),
            floor((north - south) / self.grid.horizontal_resolution_m + 0.5),
            ceil(self.ceiling_m / self.grid.vertical_resolution_m),
        )


class SceneFeatureCounts(BaseModel, frozen=True):
    buildings: int
    vertiports: int
    nofly_zones: int
    roads: int = 0
    places: int = 0
    has_terrain: bool = False


class SceneSummary(BaseModel, frozen=True):
    id: str
    name: str
    short_name: str
    bounds: tuple[float, float, float, float]
    origin: tuple[float, float]
    ceiling_m: float
    grid: SceneGrid
    scene_version: str
    stats: SceneFeatureCounts
    ui: SceneUI


class SceneListResponse(BaseModel, frozen=True):
    default_scene_id: str
    scenes: list[SceneSummary]


class RouteReference(GroundPoint):
    name: NonemptyString
    osm_ref: str | None = None


class RouteVisit(RouteReference):
    waypoint_index: Annotated[int, Field(ge=1)]


class Position(GroundPoint):
    alt: NonnegativeMeters


class TaskAvoidance(GroundPoint):
    radius_m: Annotated[FiniteFloat, Field(ge=5, le=250)]


class SpatialOptions(BaseModel, frozen=True):
    start: GroundPoint | None = None
    end: GroundPoint | None = None
    avoid: Annotated[tuple[TaskAvoidance, ...], Field(max_length=3)] = ()


class AirspaceCheck(BaseModel, frozen=True):
    status: Literal["pending", "source_checked"] = "pending"
    detail: str = "当前使用场景空域规则，外部空域数据待核验。"
    source_name: str | None = None
    source_url: str | None = None
    source_version: str | None = None
    valid_until: datetime | None = None


class Waypoint(Position):
    """Phase describes the segment arriving at this waypoint."""

    phase: FlightPhase


class RoutePlan(BaseModel):
    waypoints: list[Waypoint]
    distance_m: NonnegativeMeters
    visit_indices: tuple[int, ...] = ()


class CruiseLimits(BaseModel, frozen=True):
    min_alt: NonnegativeMeters | None = None
    max_alt: NonnegativeMeters | None = None
    min_exclusive: bool = False
    max_exclusive: bool = False

    def allows(self, altitude: float) -> bool:
        if self.min_alt is not None and (altitude < self.min_alt or self.min_exclusive and altitude == self.min_alt):
            return False
        if self.max_alt is not None and (altitude > self.max_alt or self.max_exclusive and altitude == self.max_alt):
            return False
        return True


class DispatchConstraints(BaseModel, frozen=True):
    cruise: CruiseLimits | None = None
    preferred_cruise: CruiseLimits | None = None


OptionalSceneId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)] | None


class DispatchRequest(BaseModel):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    scene_id: OptionalSceneId = None
    scene_version: str | None = None
    clarification_token: Annotated[str, StringConstraints(min_length=1, max_length=80)] | None = None
    spatial: SpatialOptions | None = None


class DispatchCandidate(BaseModel):
    mission_type: MissionType
    start_id: NonemptyString | None = None
    end_id: NonemptyString | None = None
    avoid_zone_ids: tuple[str, ...] = ()
    prefer_high_altitude: bool = False


class DispatchIntent(DispatchCandidate):
    start_id: NonemptyString
    end_id: NonemptyString
    constraints: DispatchConstraints = Field(default_factory=DispatchConstraints)
    via: tuple[RouteReference, ...] = ()


class RestartMissionRequest(BaseModel):
    mission_token: Annotated[str, StringConstraints(min_length=1, max_length=80)]
    scene_id: OptionalSceneId = None
    scene_version: str | None = None


class ReplanRequest(BaseModel):
    current_pos: Position
    target_id: NonemptyString
    emergency_type: EmergencyType
    scene_id: OptionalSceneId = None
    mission_type: MissionType | None = None
    dynamic_hazard: DynamicHazard | None = None
    active_hazards: Annotated[tuple[DynamicHazard, ...], Field(max_length=20)] = ()
    avoid_zone_ids: Annotated[tuple[str, ...], Field(max_length=20)] = ()
    scene_version: str | None = None
    cruise_limits: CruiseLimits | None = None
    battery_percent: Annotated[FiniteFloat, Field(ge=0, le=100)] | None = None
    completed_visits: Annotated[int, Field(ge=0, le=3)] = 0
    mission_token: Annotated[str, StringConstraints(min_length=1, max_length=80)] | None = None

    @model_validator(mode="after")
    def check_hazard(self) -> ReplanRequest:
        if self.emergency_type != "low_battery" and self.dynamic_hazard is None:
            raise ValueError("dynamic_hazard is required for wind_gust and temp_nofly")
        return self


class ThoughtStep(BaseModel):
    step: int
    role: Literal["thought", "action", "observation"]
    content: str


class RouteKPIs(BaseModel):
    distance_m: NonnegativeMeters
    estimated_seconds: NonnegativeMeters
    ground_estimated_seconds: NonnegativeMeters
    time_saving_percent: FiniteFloat | None
    min_clearance_m: NonnegativeMeters | None
    compliant: bool
    compliance_percent: Annotated[FiniteFloat, Field(ge=0, le=100)]
    estimated_battery_percent: NonnegativeMeters = 0


class AssessedRoute(RoutePlan):
    kpis: RouteKPIs
    flight_seconds: NonnegativeMeters


class MissionResult(BaseModel):
    airspace_check: AirspaceCheck | None = None
    corridor: MissionType
    waypoints: list[Waypoint]
    kpis: RouteKPIs
    thought_steps: list[ThoughtStep]
    scene_id: str | None = None
    scene_version: str | None = None
    route_visits: tuple[RouteVisit, ...] = ()


class DispatchResult(MissionResult):
    status: Literal["planned"] = "planned"
    mode: LLMMode
    model_called: bool = False
    model_fallback: bool = False
    intent: DispatchIntent
    start_name: str
    end_name: str
    cruise_altitude_m: NonnegativeMeters | None = None
    mission_token: str | None = None
    task_sites: tuple[TaskSite, ...] = ()
    task_zones: tuple[HazardFeature, ...] = ()


class LocationOption(BaseModel):
    label: str
    reply: str
    point: GroundPoint


class LocationSlot(BaseModel):
    key: str
    label: str
    phrase: str
    resolved_name: str | None = None


class LocationClarification(BaseModel):
    slot: str
    label: str
    slots: list[LocationSlot]
    options: list[LocationOption]
    map_pick: bool
    expand_search: bool = False


class DispatchNotice(BaseModel):
    status: DispatchNoticeType
    detail: str
    thought_steps: list[ThoughtStep]
    mode: LLMMode | None = None
    model_called: bool = False
    clarification_token: str | None = None
    clarification: LocationClarification | None = None
    scene_id: str | None = None
    scene_version: str | None = None
    airspace_check: AirspaceCheck | None = None


class HazardPolygon(BaseModel):
    type: Literal["Polygon"] = "Polygon"
    coordinates: list[list[tuple[float, float]]]


class HazardFeature(BaseModel):
    type: Literal["Feature"] = "Feature"
    properties: NoFlyProperties
    geometry: HazardPolygon


class TaskSite(BaseModel, frozen=True):
    id: str
    name: str
    position: Position
    reference_name: str
    offset_m: NonnegativeMeters
    reference_position: GroundPoint | None = None


class SpatialRouteOption(BaseModel):
    id: str
    start: TaskSite
    end: TaskSite
    corridor: MissionType
    waypoints: list[Waypoint]
    kpis: RouteKPIs
    airspace_check: AirspaceCheck
    recommendation: str
    route_label: str = "可行航线"
    planning_note: str | None = None
    route_visits: tuple[RouteVisit, ...] = ()
    highlights: tuple[str, ...] = ()


class SpatialChoices(BaseModel):
    status: Literal["choose_endpoints"] = "choose_endpoints"
    choice_type: Literal["sites", "routes"] = "sites"
    detail: str
    candidate_token: str
    scene_id: str | None = None
    scene_version: str | None = None
    mode: LLMMode
    model_called: bool
    thought_steps: list[ThoughtStep]
    options: list[SpatialRouteOption]
    rejected: dict[str, int]
    task_zones: tuple[HazardFeature, ...] = ()


class ConfirmSpatialRequest(BaseModel):
    candidate_token: Annotated[str, StringConstraints(min_length=1, max_length=80)]
    option_id: Annotated[str, StringConstraints(min_length=1, max_length=24)]
    scene_id: OptionalSceneId = None
    scene_version: str | None = None


class ReplanResult(MissionResult):
    emergency_type: EmergencyType
    original_target_id: str
    target_id: str
    temporary_nofly_zone: HazardFeature | None = None
    arrival_battery_percent: NonnegativeMeters | None = None
