"""加载 WGS84 场景空间数据并在局部 ENU 坐标系中构建三维体素障碍场。"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from hashlib import sha256
from math import atan2, ceil, cos, degrees, dist, floor, hypot, pi, radians, sin, sqrt
from pathlib import Path
from typing import Iterator

import numpy as np
import shapely
from shapely.errors import GEOSException
from shapely.geometry import LineString, Point, Polygon, shape
from shapely.geometry.polygon import orient
from shapely.strtree import STRtree

from backend.config import (
    BUILDING_BUFFER_M,
    CEILING_M,
    DATA_DIR,
    HORIZONTAL_RESOLUTION_M,
    VERTICAL_RESOLUTION_M,
    load_default_manifest,
)
from backend.core.rules import RuleSource, normalize_rules
from backend.core.terrain import CONTACT_TOLERANCE_M, TerrainSurface
from backend.schemas import (
    AirspaceCheck,
    BuildingProperties,
    DynamicHazard,
    GroundPoint,
    HazardFeature,
    HazardPolygon,
    NoFlyProperties,
    Position,
    SceneAliases,
    SceneBounds,
    SceneDefaultDeparture,
    SceneFiles,
    SceneGrid,
    SceneManifest,
    SceneUI,
    VertiportProperties,
)

LocalPoint = tuple[float, float, float]
Voxel = tuple[int, int, int]
Bounds = tuple[float, float, float, float]

WGS84_A = 6_378_137.0
WGS84_F = 1 / 298.257223563
WGS84_E2 = WGS84_F * (2 - WGS84_F)
WGS84_AXES = np.array([WGS84_A, WGS84_A, WGS84_A * (1 - WGS84_F)])

_AREA_PREFIX_RE = re.compile(r"^([\u4e00-\u9fff]{2,8}?(?:校区|校园|学部|园区))(.+)$")
_PAD_SUFFIX_RE = re.compile(r"(?:应急备降坪|备降坪|起降坪|停机坪|物流站|巡检点|仿真坪)$")
_ZONE_SUFFIX_RE = re.compile(r"^(.{2,}?)(静谧区|禁飞区|限飞区|限高区|保护区|管控区)$")
_SIDE_SUFFIX_RE = re.compile(r"[东西南北](?:侧|段|区|面)$")


class LocalENU:
    """以切平面原点为基准的局部东-北-天（ENU）坐标投影。"""

    def __init__(self, lon: float, lat: float) -> None:
        self.origin_lon = float(lon)
        self.origin_lat = float(lat)
        lam, phi = radians(lon), radians(lat)
        self.origin = self._surface_ecef(np.array([[lon, lat]]))[0]
        self.east = np.array([-sin(lam), cos(lam), 0.0])
        self.north = np.array([-sin(phi) * cos(lam), -sin(phi) * sin(lam), cos(phi)])
        self.up = np.array([cos(phi) * cos(lam), cos(phi) * sin(lam), sin(phi)])
        self.horizontal_axes = np.stack((self.east, self.north), axis=1)

    @staticmethod
    def _surface_ecef(lon_lat: np.ndarray) -> np.ndarray:
        lam, phi = np.radians(lon_lat).T
        normal_radius = WGS84_A / np.sqrt(1 - WGS84_E2 * np.sin(phi) ** 2)
        return np.column_stack((
            normal_radius * np.cos(phi) * np.cos(lam),
            normal_radius * np.cos(phi) * np.sin(lam),
            normal_radius * (1 - WGS84_E2) * np.sin(phi),
        ))

    def project_xy(self, lon_lat: np.ndarray) -> np.ndarray:
        return (self._surface_ecef(lon_lat) - self.origin) @ self.horizontal_axes

    def to_local(self, position: Position) -> LocalPoint:
        east, north = self.project_xy(np.array([[position.lon, position.lat]]))[0]
        return float(east), float(north), position.alt

    def to_position(self, point: LocalPoint) -> Position:
        east, north, height = point
        tangent = self.origin + self.east * east + self.north * north
        scaled_point = tangent / WGS84_AXES
        scaled_up = self.up / WGS84_AXES
        a = float(scaled_up @ scaled_up)
        b = float(scaled_point @ scaled_up)
        c = float(scaled_point @ scaled_point) - 1
        x, y, z = tangent - self.up * c / (b + sqrt(b * b - a * c))
        return Position(
            lon=degrees(atan2(y, x)),
            lat=degrees(atan2(z, hypot(x, y) * (1 - WGS84_E2))),
            alt=height,
        )


@dataclass(frozen=True)
class Obstacle:
    id: str
    footprint: Polygon
    min_alt: float
    max_alt: float
    surface_footprint: Polygon | None = None
    surface_min_alt: float | None = None
    surface_max_alt: float | None = None

    @classmethod
    def from_hazard(cls, hazard: DynamicHazard, frame: LocalENU, index: int) -> "Obstacle":
        center = frame.to_local(Position(lon=hazard.center_lon, lat=hazard.center_lat, alt=0))
        quad_segs = 24
        radius = hazard.radius_m / cos(pi / (4 * quad_segs))
        return cls(
            f"dynamic-{index}",
            Point(center[:2]).buffer(radius, quad_segs=quad_segs),
            hazard.min_alt,
            hazard.max_alt,
        )

    def to_feature(self, frame: LocalENU, *, feature_id: str | None = None, name: str, reason: str) -> HazardFeature:
        ring = [frame.to_position((x, y, 0)) for x, y in orient(self.footprint).exterior.coords]
        return HazardFeature(
            properties=NoFlyProperties(
                id=feature_id or self.id,
                name=name,
                reason=reason,
                min_alt=self.min_alt,
                max_alt=self.max_alt,
            ),
            geometry=HazardPolygon(coordinates=[[(point.lon, point.lat) for point in ring]]),
        )


class ObstacleField:
    def __init__(self, obstacles: tuple[Obstacle, ...], terrain: TerrainSurface | None = None) -> None:
        self.obstacles = obstacles
        self.index = STRtree([obstacle.footprint for obstacle in obstacles])
        self.terrain = terrain

    def segment_clear(
        self,
        start: LocalPoint,
        end: LocalPoint,
        *,
        roof_access: Obstacle | None = None,
    ) -> bool:
        """检查连续三维线段是否与闭合障碍包络及地形无碰撞。"""
        if self.terrain is not None and not self.terrain.segment_clear(start, end):
            return False
        vertical = start[:2] == end[:2]
        projected = Point(start[:2]) if vertical else LineString([start[:2], end[:2]])
        z0, z1 = start[2], end[2]
        for index in self.index.query(projected, predicate="intersects"):
            obstacle = self.obstacles[index]
            if vertical and obstacle is roof_access and min(z0, z1) + BUILDING_BUFFER_M >= obstacle.max_alt:
                continue
            if max(z0, z1) < obstacle.min_alt or min(z0, z1) > obstacle.max_alt:
                continue
            if vertical or z0 == z1:
                return False

            dz = z1 - z0
            t0, t1 = sorted(((obstacle.min_alt - z0) / dz, (obstacle.max_alt - z0) / dz))
            dx, dy = end[0] - start[0], end[1] - start[1]
            a, b = max(0.0, t0), min(1.0, t1)
            entry = (start[0] + a * dx, start[1] + a * dy)
            exit = (start[0] + b * dx, start[1] + b * dy)
            overlap = Point(entry) if entry == exit else LineString([entry, exit])
            if obstacle.footprint.intersects(overlap):
                return False
        return True

    def segment_clearance(
        self, start: LocalPoint, end: LocalPoint, *, roof_access: Obstacle | None = None
    ) -> float:
        """计算航段到物理建筑或电子围栏表面的最小三维净空下界（单位：米）。"""
        vertical = start[:2] == end[:2]
        trace = Point(start[:2]) if vertical else LineString([start[:2], end[:2]])
        low, high = sorted((start[2], end[2]))
        spacing = 0.0
        if not vertical and low != high:
            length = dist(start, end)
            divisions = ceil(length / 2)
            spacing = length / divisions
            positions = np.linspace(start, end, divisions + 1)
            samples = shapely.points(positions[:, :2])
            heights = positions[:, 2]

        best = float("inf")
        for obstacle in self.obstacles:
            if vertical and obstacle is roof_access:
                continue
            surface = obstacle.surface_footprint if obstacle.surface_footprint is not None else obstacle.footprint
            min_alt = obstacle.surface_min_alt if obstacle.surface_min_alt is not None else obstacle.min_alt
            max_alt = obstacle.surface_max_alt if obstacle.surface_max_alt is not None else obstacle.max_alt
            horizontal = trace.distance(surface)
            vertical_gap = max(min_alt - high, low - max_alt, 0)
            lower_bound = hypot(horizontal, vertical_gap)
            if lower_bound >= best:
                continue
            if spacing:
                xy = shapely.distance(samples, surface)
                z = np.maximum(np.maximum(min_alt - heights, heights - max_alt), 0)
                lower_bound = max(lower_bound, float(np.hypot(xy, z).min()) - spacing / 2)
            best = min(best, lower_bound)
        return best

    def capped_clearance(self, start: LocalPoint, end: LocalPoint, cap_m: float) -> float:
        """利用 STRtree 空间剪枝计算带上限的物理净空。"""
        if cap_m <= 0:
            return 0.0
        vertical = start[:2] == end[:2]
        trace = Point(start[:2]) if vertical else LineString([start[:2], end[:2]])
        candidates = self.index.query(trace, predicate="dwithin", distance=cap_m)
        if not len(candidates):
            return cap_m
        low, high = sorted((start[2], end[2]))
        samples = heights = None
        spacing = 0.0
        if not vertical and low != high:
            length = dist(start, end)
            divisions = ceil(length / 2)
            spacing = length / divisions
            positions = np.linspace(start, end, divisions + 1)
            samples = shapely.points(positions[:, :2])
            heights = positions[:, 2]
        best = cap_m
        for index in candidates:
            obstacle = self.obstacles[index]
            surface = obstacle.surface_footprint if obstacle.surface_footprint is not None else obstacle.footprint
            min_alt = obstacle.surface_min_alt if obstacle.surface_min_alt is not None else obstacle.min_alt
            max_alt = obstacle.surface_max_alt if obstacle.surface_max_alt is not None else obstacle.max_alt
            lower_bound = hypot(trace.distance(surface), max(min_alt - high, low - max_alt, 0.0))
            if spacing and lower_bound < best:
                xy = shapely.distance(samples, surface)
                z = np.maximum(np.maximum(min_alt - heights, heights - max_alt), 0)
                lower_bound = max(lower_bound, float(np.hypot(xy, z).min()) - spacing / 2)
            best = min(best, lower_bound)
        return best

    def has_clearance(self, start: LocalPoint, end: LocalPoint, minimum_m: float) -> bool:
        return minimum_m <= 0 or self.capped_clearance(start, end, minimum_m) >= minimum_m


@dataclass(frozen=True)
class Vertiport:
    properties: VertiportProperties
    position: Position
    roof_obstacle: Obstacle | None


def _features(
    document: dict, layer: str, geometry_type: str
) -> Iterator[tuple[dict, Point | Polygon]]:
    if (
        not isinstance(document, dict)
        or document.get("type") != "FeatureCollection"
        or not isinstance(document.get("features"), list)
    ):
        raise ValueError(f"{layer} must be a GeoJSON FeatureCollection")
    seen = set()
    for feature in document["features"]:
        if not isinstance(feature, dict) or feature.get("type") != "Feature":
            raise ValueError(f"{layer} contains an invalid GeoJSON Feature")
        raw_geometry = feature.get("geometry")
        if not isinstance(raw_geometry, dict) or raw_geometry.get("type") != geometry_type:
            raise ValueError(f"{layer} features must have {geometry_type} geometry")
        properties = feature.get("properties")
        if not isinstance(properties, dict):
            raise ValueError(f"{layer} features must have a properties object")
        feature_id = properties.get("id")
        if not isinstance(feature_id, str) or not feature_id or feature_id in seen:
            raise ValueError(f"{layer} feature IDs must be nonempty and unique")
        seen.add(feature_id)
        geometry = shape(raw_geometry)
        if geometry.is_empty or not geometry.is_valid or shapely.get_coordinate_dimension(geometry) != 2:
            raise ValueError(f"{layer} contains an invalid 2D geometry for {feature_id}")
        min_lon, min_lat, max_lon, max_lat = geometry.bounds
        if not (-180 <= min_lon <= max_lon <= 180 and -90 <= min_lat <= max_lat <= 90):
            raise ValueError(f"{layer} has coordinates outside WGS84 bounds for {feature_id}")
        yield properties, geometry


class VoxelGrid:
    """局部东-北-天（ENU）三维闭合体素网格。"""

    def __init__(
        self,
        bounds: Bounds,
        *,
        xy_size: float = HORIZONTAL_RESOLUTION_M,
        z_size: float = VERTICAL_RESOLUTION_M,
        ceiling_m: float = CEILING_M,
    ) -> None:
        self.bounds = bounds
        self.xy_size = xy_size
        self.z_size = z_size
        self.ceiling_m = ceiling_m
        west, south, east, north = bounds
        self.shape = (
            floor((east - west) / self.xy_size + 0.5),
            floor((north - south) / self.xy_size + 0.5),
            ceil(ceiling_m / self.z_size),
        )

    def center(self, voxel: Voxel) -> LocalPoint:
        i, j, k = voxel
        west, south, _, _ = self.bounds
        return (
            west + (i + 0.5) * self.xy_size,
            south + (j + 0.5) * self.xy_size,
            (k + 0.5) * self.z_size,
        )

    def nearby(self, point: LocalPoint, level: int) -> Iterator[Voxel]:
        west, south, _, _ = self.bounds
        i = floor((point[0] - west) / self.xy_size)
        j = floor((point[1] - south) / self.xy_size)
        for x in range(max(0, i - 1), min(self.shape[0], i + 2)):
            for y in range(max(0, j - 1), min(self.shape[1], j + 2)):
                yield x, y, level

    def rasterize(self, obstacles: tuple[Obstacle, ...]) -> np.ndarray:
        blocked = np.zeros(self.shape, dtype=bool)
        west, south, _, _ = self.bounds
        levels = np.arange(self.shape[2]) * self.z_size
        for obstacle in obstacles:
            min_x, min_y, max_x, max_y = obstacle.footprint.bounds
            x0 = max(0, floor((min_x - west) / self.xy_size) - 1)
            x1 = min(self.shape[0], floor((max_x - west) / self.xy_size) + 1)
            y0 = max(0, floor((min_y - south) / self.xy_size) - 1)
            y1 = min(self.shape[1], floor((max_y - south) / self.xy_size) + 1)
            height_hits = (levels <= obstacle.max_alt) & (levels + self.z_size >= obstacle.min_alt)
            if x0 >= x1 or y0 >= y1 or not height_hits.any():
                continue
            x = west + np.arange(x0, x1)[:, None] * self.xy_size
            y = south + np.arange(y0, y1)[None, :] * self.xy_size
            cells = shapely.box(x, y, x + self.xy_size, y + self.xy_size)
            footprint_hits = shapely.intersects(obstacle.footprint, cells)
            blocked[x0:x1, y0:y1] |= footprint_hits[..., None] & height_hits
        return blocked


def _manifest_from_local_frame(
    frame: LocalENU,
    bounds: Bounds,
    *,
    ceiling_m: float = CEILING_M,
    xy_size: float = HORIZONTAL_RESOLUTION_M,
    z_size: float = VERTICAL_RESOLUTION_M,
) -> SceneManifest:
    west, south, east, north = bounds
    corners = [
        frame.to_position((x, y, 0.0))
        for x in (west, east)
        for y in (south, north)
    ]
    lons = [pt.lon for pt in corners]
    lats = [pt.lat for pt in corners]
    eps = 1e-6
    return SceneManifest(
        id="inline",
        name="内联测试空域",
        short_name="内联空域",
        bounds=SceneBounds(
            min_lon=min(lons) - eps,
            min_lat=min(lats) - eps,
            max_lon=max(lons) + eps,
            max_lat=max(lats) + eps,
        ),
        origin=GroundPoint(lon=frame.origin_lon, lat=frame.origin_lat),
        grid=SceneGrid(horizontal_resolution_m=xy_size, vertical_resolution_m=z_size),
        ceiling_m=ceiling_m,
    )


def _probe_compat_files(directory: Path) -> tuple[SceneFiles, bool]:
    """探测无 scene.json 目录中的中性文件名或旧版 whu_* 文件名。"""
    legacy_flag = False

    def pick_required(candidates: tuple[str, ...], label: str) -> str:
        nonlocal legacy_flag
        for name in candidates:
            if (directory / name).is_file():
                if name.startswith("whu_"):
                    legacy_flag = True
                return name
        raise FileNotFoundError(f"场景目录 {directory} 缺少必需文件（尝试了 {', '.join(candidates)}）[{label}]")

    def pick_optional(candidates: tuple[str, ...]) -> str | None:
        nonlocal legacy_flag
        for name in candidates:
            if (directory / name).is_file():
                if name.startswith("whu_"):
                    legacy_flag = True
                return name
        return None

    return (
        SceneFiles(
            buildings=pick_required(("buildings.geojson", "whu_buildings.geojson"), "buildings"),
            vertiports=pick_required(("vertiports.geojson", "whu_vertiports.geojson"), "vertiports"),
            nofly_zones=pick_required(("nofly_zones.geojson", "whu_nofly_zones.geojson"), "nofly_zones"),
            roads=pick_optional(("roads.geojson", "whu_roads.geojson")),
            places=pick_optional(("places.geojson", "whu_places.geojson")),
            terrain=pick_optional(("terrain.json", "whu_terrain.json")),
        ),
        legacy_flag,
    )


def _derive_feature_bounds(layers: dict[str, dict]) -> tuple[float, float, float, float]:
    min_lon, min_lat = float("inf"), float("inf")
    max_lon, max_lat = float("-inf"), float("-inf")
    for key in ("buildings", "vertiports", "nofly_zones", "roads", "places"):
        doc = layers.get(key)
        if not isinstance(doc, dict) or not isinstance(doc.get("features"), list):
            continue
        for item in doc["features"]:
            geom_raw = item.get("geometry") if isinstance(item, dict) else None
            if not isinstance(geom_raw, dict):
                continue
            geom = shape(geom_raw)
            if geom.is_empty:
                continue
            bx0, by0, bx1, by1 = geom.bounds
            min_lon = min(min_lon, bx0)
            min_lat = min(min_lat, by0)
            max_lon = max(max_lon, bx1)
            max_lat = max(max_lat, by1)
    if not (min_lon < max_lon and min_lat < max_lat):
        raise ValueError("无法从场景要素推导有效经纬度范围")
    return min_lon, min_lat, max_lon, max_lat


def _derive_compat_semantics(layers: dict[str, dict]) -> tuple[SceneAliases, SceneDefaultDeparture, str]:
    """对无 scene.json 的目录按中文园区通用场站构词法推导别名与默认出发指代。"""
    place_names = {
        str(item.get("properties", {}).get("name", "")).strip().casefold()
        for item in layers.get("places", {}).get("features", [])
        if isinstance(item, dict)
    }
    prefix_counts: Counter[str] = Counter()
    for key in ("vertiports", "buildings"):
        for item in layers.get(key, {}).get("features", []):
            raw_name = str(item.get("properties", {}).get("name", "")).strip()
            match = _AREA_PREFIX_RE.match(raw_name)
            if match:
                prefix_counts[match.group(1)] += 1
    area_prefix = prefix_counts.most_common(1)[0][0] if prefix_counts and prefix_counts.most_common(1)[0][1] >= 2 else ""

    pad_features = [
        item["properties"]
        for item in layers.get("vertiports", {}).get("features", [])
        if isinstance(item, dict) and isinstance(item.get("properties"), dict)
    ]
    default_pad_id: str | None = None
    area_aliases: dict[str, str] = {}
    if pad_features:
        logistics_first = next((p["id"] for p in pad_features if p.get("type") == "logistics" and p.get("id")), None)
        default_pad_id = logistics_first or pad_features[0].get("id")
        if area_prefix and default_pad_id:
            area_aliases[area_prefix] = default_pad_id

    candidate_pad_map: defaultdict[str, set[str]] = defaultdict(set)
    existing_pad_names = {str(p.get("name", "")).strip().casefold() for p in pad_features}
    for props in pad_features:
        pad_id = str(props.get("id", "")).strip()
        name = str(props.get("name", "")).strip()
        if not pad_id or not name:
            continue
        forms: list[str] = []
        stem = _PAD_SUFFIX_RE.sub("", name).strip()
        if stem and stem != name:
            if stem.casefold() not in place_names:
                forms.append(stem)
        if name.endswith("应急备降坪"):
            core = name[: -len("应急备降坪")].strip()
            if core:
                forms.append(f"{core}备降坪")
                side_stripped = _SIDE_SUFFIX_RE.sub("", core).strip()
                if side_stripped and side_stripped != core:
                    forms.append(f"{side_stripped}备降坪")
        for base in (name, stem):
            if not base:
                continue
            roof_stripped = re.sub(r"(?:楼顶|屋顶)$", "", base).strip()
            if len(roof_stripped) >= 2 and roof_stripped != base and roof_stripped.casefold() not in place_names:
                forms.append(roof_stripped)
            if area_prefix and base.startswith(area_prefix):
                local_name = base[len(area_prefix) :].strip()
                if len(local_name) >= 2 and local_name.casefold() not in place_names:
                    forms.append(local_name)
                    short_canteen = local_name.replace("学生", "").replace("第一", "").replace("一", "")
                    if len(short_canteen) >= 2 and short_canteen != local_name and short_canteen.casefold() not in place_names:
                        forms.append(short_canteen)
        for alias in dict.fromkeys(forms):
            folded = alias.casefold()
            if folded and folded not in existing_pad_names:
                candidate_pad_map[folded].add(pad_id)

    pad_aliases: defaultdict[str, list[str]] = defaultdict(list)
    for folded, owners in candidate_pad_map.items():
        if len(owners) == 1:
            pad_aliases[next(iter(owners))].append(folded)

    zone_features = [
        item["properties"]
        for item in layers.get("nofly_zones", {}).get("features", [])
        if isinstance(item, dict) and isinstance(item.get("properties"), dict)
    ]
    candidate_zone_map: defaultdict[str, set[str]] = defaultdict(set)
    existing_zone_names = {str(z.get("name", "")).strip().casefold() for z in zone_features}
    for props in zone_features:
        zone_id = str(props.get("id", "")).strip()
        name = str(props.get("name", "")).strip()
        if not zone_id or not name:
            continue
        match = _ZONE_SUFFIX_RE.match(name)
        if match:
            core, suffix = match.group(1).strip(), match.group(2).strip()
            if len(core) >= 2:
                candidate_zone_map[core.casefold()].add(zone_id)
            if suffix == "静谧区":
                candidate_zone_map[suffix.casefold()].add(zone_id)
    zone_aliases: defaultdict[str, list[str]] = defaultdict(list)
    for folded, owners in candidate_zone_map.items():
        if len(owners) == 1 and folded not in existing_zone_names:
            zone_aliases[next(iter(owners))].append(folded)

    return (
        SceneAliases(
            vertiports={k: tuple(v) for k, v in pad_aliases.items()},
            nofly_zones={k: tuple(v) for k, v in zone_aliases.items()},
        ),
        SceneDefaultDeparture(pad_id=default_pad_id, area_aliases=area_aliases),
        area_prefix,
    )


def _build_compat_manifest(directory: Path, files: SceneFiles, legacy_flag: bool, layers: dict[str, dict]) -> SceneManifest:
    f_west, f_south, f_east, f_north = _derive_feature_bounds(layers)
    default_manifest = load_default_manifest() if legacy_flag else None
    terrain = layers.get("terrain")
    terrain_bounds = terrain.get("bounds") if isinstance(terrain, dict) else None

    if (
        default_manifest is not None
        and default_manifest.bounds.min_lon <= f_west
        and f_east <= default_manifest.bounds.max_lon
        and default_manifest.bounds.min_lat <= f_south
        and f_north <= default_manifest.bounds.max_lat
        and (
            not isinstance(terrain_bounds, list)
            or (
                terrain_bounds[0] <= default_manifest.bounds.min_lon
                and default_manifest.bounds.max_lon <= terrain_bounds[2]
                and terrain_bounds[1] <= default_manifest.bounds.min_lat
                and default_manifest.bounds.max_lat <= terrain_bounds[3]
            )
        )
    ):
        # v1.0.0 旧版武大单场景目录：完整沿用默认清单的边界、原点与语义配置，仅替换探测到的文件名。
        return default_manifest.model_copy(update={"files": files})
    else:
        lon_pad = max(0.0006, min(0.0012, (f_east - f_west) * 0.08))
        lat_pad = max(0.0006, min(0.0012, (f_north - f_south) * 0.08))
        west = round(f_west - lon_pad, 6)
        south = round(f_south - lat_pad, 6)
        east = round(f_east + lon_pad, 6)
        north = round(f_north + lat_pad, 6)
        if isinstance(terrain_bounds, list) and len(terrain_bounds) == 4:
            tw, ts, te, tn = (float(v) for v in terrain_bounds)
            if tw <= f_west and f_east <= te and ts <= f_south and f_north <= tn:
                west = max(west, tw)
                south = max(south, ts)
                east = min(east, te)
                north = min(north, tn)
        bounds = SceneBounds(min_lon=west, min_lat=south, max_lon=east, max_lat=north)
        origin = GroundPoint(lon=round((west + east) / 2, 6), lat=round((south + north) / 2, 6))
        text_norms = {}

    aliases, default_departure, area_prefix = _derive_compat_semantics(layers)
    raw_id = re.sub(r"[^A-Za-z0-9_-]+", "-", directory.name).strip("-_") or "custom"
    if not raw_id[0].isalnum():
        raw_id = f"scene-{raw_id}"
    scene_id = raw_id[:64]
    short_name = area_prefix or directory.name or "自定义示范区"
    return SceneManifest(
        id=scene_id,
        name=f"{short_name}低空场景",
        short_name=short_name,
        bounds=bounds,
        origin=origin,
        files=files,
        grid=SceneGrid(
            horizontal_resolution_m=HORIZONTAL_RESOLUTION_M,
            vertical_resolution_m=VERTICAL_RESOLUTION_M,
        ),
        ceiling_m=CEILING_M,
        aliases=aliases,
        text_normalizations=text_norms,
        default_departure=default_departure,
        ui=SceneUI(area_label=short_name, short_prefix=area_prefix),
    )


def _read_scene_file(directory: Path, filename: str) -> bytes:
    root = directory.resolve()
    target = (root / filename).resolve()
    if not target.is_relative_to(root):
        raise ValueError(f"拒绝读取越出场景目录的文件：{filename}")
    if not target.is_file():
        raise FileNotFoundError(f"场景数据文件不存在：{target}")
    return target.read_bytes()


class Airspace:
    def __init__(
        self,
        frame: LocalENU,
        bounds: Bounds,
        field: ObstacleField,
        vertiports: dict[str, Vertiport],
        geojson: dict[str, dict] | None = None,
        scene_version: str | None = None,
        manifest: SceneManifest | None = None,
    ) -> None:
        self.manifest = manifest or _manifest_from_local_frame(frame, bounds)
        self.frame = frame
        self.grid = VoxelGrid(
            bounds,
            xy_size=self.manifest.grid.horizontal_resolution_m,
            z_size=self.manifest.grid.vertical_resolution_m,
            ceiling_m=self.manifest.ceiling_m,
        )
        self.field = field
        self.vertiports = vertiports
        self.geojson = {} if geojson is None else geojson
        self.scene_version = scene_version
        self.rule_source: RuleSource | None = None
        self.rule_issue: str | None = None
        self.static_voxels = self.grid.rasterize(field.obstacles)
        if field.terrain is not None:
            self.static_voxels |= field.terrain.voxel_mask(self.grid)
        self.static_voxels.flags.writeable = False

    @classmethod
    def from_directory(cls, directory: Path = DATA_DIR) -> "Airspace":
        version = sha256()
        manifest_path = directory / "scene.json"
        if manifest_path.is_file():
            manifest_bytes = _read_scene_file(directory, "scene.json")
            manifest = SceneManifest.model_validate_json(manifest_bytes)
            version.update(b"manifest\0" + manifest_bytes)
            sources: dict[str, str] = {
                "buildings": manifest.files.buildings,
                "vertiports": manifest.files.vertiports,
                "nofly_zones": manifest.files.nofly_zones,
            }
            for key in ("terrain", "roads", "places"):
                configured = getattr(manifest.files, key)
                if configured is not None:
                    sources[key] = configured
            layers = {}
            for key, filename in sources.items():
                payload = _read_scene_file(directory, filename)
                version.update(key.encode() + b"\0" + payload)
                layers[key] = json.loads(payload)
        else:
            compat_files, legacy_flag = _probe_compat_files(directory)
            sources = {
                "buildings": compat_files.buildings,
                "vertiports": compat_files.vertiports,
                "nofly_zones": compat_files.nofly_zones,
            }
            for key in ("terrain", "roads", "places"):
                configured = getattr(compat_files, key)
                if configured is not None:
                    sources[key] = configured
            layers = {}
            for key, filename in sources.items():
                payload = _read_scene_file(directory, filename)
                version.update(key.encode() + b"\0" + payload)
                layers[key] = json.loads(payload)
            manifest = _build_compat_manifest(directory, compat_files, legacy_flag, layers)

        frame = LocalENU(manifest.origin.lon, manifest.origin.lat)
        west, south, east, north = manifest.bounds.as_tuple
        bounds = shapely.transform(shapely.box(west, south, east, north), frame.project_xy).bounds
        terrain = TerrainSurface(layers["terrain"], frame) if "terrain" in layers else None
        rule_source = rule_issue = None
        rules_path = directory / "airspace_rules.geojson"
        if rules_path.is_file():
            payload = _read_scene_file(directory, "airspace_rules.geojson")
            version.update(b"external_airspace\0" + payload)
            try:
                source, rules = normalize_rules(json.loads(payload), layers.get("terrain"))
                merged = {**layers["nofly_zones"], "features": layers["nofly_zones"]["features"] + rules}
                for props, _ in _features(merged, "airspace_rules.geojson", "Polygon"):
                    NoFlyProperties.model_validate(props)
                layers["nofly_zones"] = merged
                rule_source = source
            except (ValueError, KeyError, TypeError, AttributeError, GEOSException):
                rule_issue = "外部空域快照格式、坐标基准或高度范围有误，待核验。"

        ceiling_m = manifest.ceiling_m
        buildings = []
        for data, geometry in _features(layers["buildings"], sources["buildings"], "Polygon"):
            properties = BuildingProperties.model_validate(data)
            footprint = shapely.transform(geometry, frame.project_xy)
            roof = properties.base_alt + properties.height
            surface_top = max(roof, properties.collision_top_alt or 0)
            top = max(roof + BUILDING_BUFFER_M, properties.collision_top_alt or 0)
            obstacle = Obstacle(
                properties.id,
                footprint.buffer(BUILDING_BUFFER_M),
                0,
                top,
                surface_footprint=footprint,
                surface_min_alt=properties.base_alt,
                surface_max_alt=surface_top,
            )
            buildings.append((roof, footprint, obstacle))

        obstacles = [obstacle for _, _, obstacle in buildings]
        for data, geometry in _features(layers["nofly_zones"], sources["nofly_zones"], "Polygon"):
            zone = NoFlyProperties.model_validate(data)
            footprint = shapely.transform(geometry, frame.project_xy)
            obstacles.append(Obstacle(zone.id, footprint, zone.min_alt, zone.max_alt))

        vertiports = {}
        for data, geometry in _features(layers["vertiports"], sources["vertiports"], "Point"):
            properties = VertiportProperties.model_validate(data)
            position = Position(lon=geometry.x, lat=geometry.y, alt=properties.altitude)
            east_m, north_m, _ = frame.to_local(position)
            pad_point = Point(east_m, north_m)
            if terrain and position.alt < terrain.elevation(east_m, north_m) - CONTACT_TOLERANCE_M:
                raise ValueError(f"{properties.id} is below the terrain")
            overlaps = [(height, obstacle) for height, footprint, obstacle in buildings if footprint.covers(pad_point)]
            if any(position.alt < height - 1e-8 for height, _ in overlaps):
                raise ValueError(f"{properties.id} is below an intersecting building roof")
            roofs = [
                (height, obstacle)
                for height, obstacle in overlaps
                if 0 <= position.alt - height <= BUILDING_BUFFER_M
                and obstacle.max_alt <= min(ceiling_m, height + BUILDING_BUFFER_M + 1e-8)
            ]
            if not roofs:
                roofs = [
                    (height, obstacle)
                    for height, obstacle in overlaps
                    if 0 <= position.alt - height <= BUILDING_BUFFER_M
                    and obstacle.max_alt <= height + BUILDING_BUFFER_M
                ]
            roof = max(roofs, key=lambda match: match[0])[1] if roofs else None
            if properties.host_building_id and (roof is None or roof.id != properties.host_building_id):
                raise ValueError(f"{properties.id} does not match its designated roof")
            vertiports[properties.id] = Vertiport(properties, position, roof)

        scene = cls(
            frame,
            bounds,
            ObstacleField(tuple(obstacles), terrain),
            vertiports,
            layers,
            version.hexdigest(),
            manifest=manifest,
        )
        scene.rule_source, scene.rule_issue = rule_source, rule_issue
        return scene

    def check_airspace(self, points: list[GroundPoint], seconds: float = 0) -> AirspaceCheck:
        if self.rule_source:
            return self.rule_source.check(points, seconds)
        if self.rule_issue:
            return AirspaceCheck(detail=self.rule_issue)
        return AirspaceCheck()

    def with_hazards(
        self, hazards: tuple[DynamicHazard, ...], avoid_zone_ids: tuple[str, ...] = ()
    ) -> tuple[ObstacleField, np.ndarray]:
        if not hazards and not avoid_zone_ids:
            return self.field, self.static_voxels
        dynamic = tuple(
            Obstacle.from_hazard(hazard, self.frame, index)
            for index, hazard in enumerate(hazards, start=1)
        )
        ceiling_m = self.manifest.ceiling_m
        static_by_id = {obstacle.id: obstacle for obstacle in self.field.obstacles}
        full_height = tuple(
            Obstacle(zone_id, static_by_id[zone_id].footprint, 0, ceiling_m)
            for zone_id in dict.fromkeys(avoid_zone_ids)
            if static_by_id[zone_id].min_alt > 0 or static_by_id[zone_id].max_alt < ceiling_m
        )
        extra = dynamic + full_height
        if not extra:
            return self.field, self.static_voxels
        field = ObstacleField(self.field.obstacles + extra, self.field.terrain)
        blocked = self.static_voxels | self.grid.rasterize(extra)
        return field, blocked
