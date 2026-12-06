"""通用场景离线构建器：按 spec.json 将 OSM 地图提取与跨经纬度 Skadi HGT 瓦片拼接为 VoxAero 场景目录。

用法::

    conda run -n VoxAero python -m scripts.build_scene --spec scenes/specs/sysu_south.json [--download]

构建尾声内置确定性自检门禁：Airspace 体素预算、起降坪高程同源与双航层垂直接入、
全部起降坪有序点对 N × (N - 1) 双航层 3D A* 零碰撞且单次 < 500 ms。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.request
import zlib
from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
from itertools import pairwise, permutations
from math import ceil, floor, sqrt
from pathlib import Path
from statistics import mean
from time import perf_counter
from urllib.parse import urlsplit
from xml.etree import ElementTree

import numpy as np
import shapely
from shapely.geometry import LineString, Point, Polygon, box, mapping
from shapely.ops import polygonize, polylabel, unary_union
from shapely.strtree import STRtree

from backend.config import BUILDING_BUFFER_M, MISSION_LAYERS, PROJECT_DIR
from backend.core.airspace import Airspace, LocalENU
from backend.core.planner import RoutePlanner
from backend.core.terrain import TerrainSurface
from backend.schemas import SceneManifest

SKADI_URL = "https://s3.amazonaws.com/elevation-tiles-prod/skadi/{folder}/{name}.hgt.gz"
OSM_MAP_URL = "https://api.openstreetmap.org/api/0.6/map?bbox={w},{s},{e},{n}"
USER_AGENT = {"User-Agent": "VoxAero-scene-builder/1.1 (+https://github.com/Qua-Drant/VoxAero)"}
HGT_VOID = -32768
OUTPUT_FILES = {
    "buildings": "buildings.geojson",
    "vertiports": "vertiports.geojson",
    "nofly_zones": "nofly_zones.geojson",
    "roads": "roads.geojson",
    "places": "places.geojson",
    "terrain": "terrain.json",
}
PLAN_BUDGET_MS = 500.0
DATUM_PERCENTILE = 1.0
ATTRIBUTION_FILE = "ATTRIBUTION.md"

# 写入边界：spec 中的缓存目录只能落在 third_party/ 下，产物目录只能落在 scenes/ 下（均为严格子目录）。
CACHE_ROOT = PROJECT_DIR / "third_party"
OUTPUT_ROOT = PROJECT_DIR / "scenes"
MANAGED_OUTPUTS = frozenset({*OUTPUT_FILES.values(), "scene.json", ATTRIBUTION_FILE})
PROTECTED_DIRS = ("backend", "data", "docs", "frontend", "scripts", "tests", ".git", ".github")

# 来源与规模边界：仅接受固定 HTTPS 主机、拒绝重定向，并限制下载、解压与解析规模。
ALLOWED_SOURCE_HOSTS = frozenset({"api.openstreetmap.org", "s3.amazonaws.com"})
MAX_OSM_BYTES = 64 * 1024 * 1024
MAX_HGT_GZ_BYTES = 32 * 1024 * 1024
HGT_SIZES = (1201, 3601)
MAX_HGT_RAW_BYTES = 3601 * 3601 * 2
MAX_TILES = 4
DOWNLOAD_TIMEOUT_S = 120


# ---------------------------------------------------------------------------
# Skadi HGT 瓦片推导与跨整数经纬度拼接
# ---------------------------------------------------------------------------


def skadi_tile_name(lat_floor: int, lon_floor: int) -> str:
    """按瓦片西南角整数经纬度生成 Skadi 瓦片名，例如 (22, 113) -> N22E113。"""
    return (
        f"{'N' if lat_floor >= 0 else 'S'}{abs(lat_floor):02d}"
        f"{'E' if lon_floor >= 0 else 'W'}{abs(lon_floor):03d}"
    )


def skadi_tiles(bbox: tuple[float, float, float, float]) -> list[tuple[int, int, str]]:
    """推导覆盖任意经纬度范围所需的全部 1° × 1° 瓦片（含恰好落在整数边界的情形）。"""
    west, south, east, north = bbox
    if not (west < east and south < north):
        raise ValueError("瓦片推导范围必须满足 west < east 且 south < north")
    tiles = []
    for lat in range(floor(south), floor(north) + (0 if north == floor(north) else 1)):
        for lon in range(floor(west), floor(east) + (0 if east == floor(east) else 1)):
            tiles.append((lat, lon, skadi_tile_name(lat, lon)))
    return tiles


def bounded_gunzip(payload: bytes, limit: int) -> bytes:
    """有界解压 gzip：解压结果超过 limit 字节即拒绝，避免压缩炸弹耗尽内存。"""
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    raw = inflater.decompress(payload, limit + 1)
    if len(raw) > limit or inflater.unconsumed_tail:
        raise ValueError(f"Skadi HGT 解压后超过 {limit} 字节上限")
    if not inflater.eof:
        raise ValueError("Skadi HGT gzip 数据不完整")
    return raw


def decode_hgt(payload: bytes) -> np.ndarray:
    if len(payload) > MAX_HGT_GZ_BYTES and payload[:2] == b"\x1f\x8b":
        raise ValueError(f"Skadi HGT 压缩包超过 {MAX_HGT_GZ_BYTES} 字节上限")
    raw = bounded_gunzip(payload, MAX_HGT_RAW_BYTES) if payload[:2] == b"\x1f\x8b" else payload
    if len(raw) not in {size * size * 2 for size in HGT_SIZES}:
        raise ValueError("Skadi HGT 瓦片尺寸必须为 1201² 或 3601²")
    samples = np.frombuffer(raw, dtype=">i2")
    size = int(round(sqrt(len(samples))))
    return samples.reshape(size, size)


def validate_osm_payload(payload: bytes) -> None:
    """确认 OSM XML 格式与规模：限制字节数、拒绝 DTD/实体声明、根元素必须为 <osm>。"""
    if len(payload) > MAX_OSM_BYTES:
        raise ValueError(f"OSM 提取超过 {MAX_OSM_BYTES} 字节上限")
    if b"<!DOCTYPE" in payload or b"<!ENTITY" in payload:
        raise ValueError("OSM 提取包含 DTD/实体声明，拒绝解析")
    head = payload[:1024].lstrip()
    if head.startswith(b"<?xml"):
        head = head[head.find(b"?>") + 2:].lstrip()
    if not head.startswith(b"<osm"):
        raise ValueError("OSM 提取根元素必须为 <osm>")


def mosaic_heightmap(
    tiles: dict[str, bytes | np.ndarray], bbox: tuple[float, float, float, float], margin: int = 2
) -> tuple[np.ndarray, tuple[float, float, float, float]]:
    """把跨整数经纬度的相邻瓦片无缝拼接后裁切到 bbox（含 margin 像元外扩），返回网格与其经纬度范围。

    相邻瓦片共享边缘像元行/列，拼接时按全局像元索引写入，重叠像元取后写入者（数值一致）。
    """
    needed = skadi_tiles(bbox)
    grids = {}
    for _, _, name in needed:
        if name not in tiles:
            raise KeyError(f"缺少覆盖范围所需的 Skadi 瓦片 {name}")
        value = tiles[name]
        grids[name] = value if isinstance(value, np.ndarray) else decode_hgt(value)
    sizes = {grid.shape[0] for grid in grids.values()}
    if len(sizes) != 1:
        raise ValueError("拼接瓦片分辨率必须一致")
    step = sizes.pop() - 1
    lats = sorted({lat for lat, _, _ in needed})
    lons = sorted({lon for _, lon, _ in needed})
    lat_top, lon_left = lats[-1] + 1, lons[0]
    mosaic = np.full((len(lats) * step + 1, len(lons) * step + 1), HGT_VOID, dtype=np.int32)
    for lat, lon, name in needed:
        row0 = (lat_top - (lat + 1)) * step
        col0 = (lon - lon_left) * step
        mosaic[row0:row0 + step + 1, col0:col0 + step + 1] = grids[name]
    west, south, east, north = bbox
    x0 = max(0, floor((west - lon_left) * step) - margin)
    x1 = min(mosaic.shape[1] - 1, ceil((east - lon_left) * step) + margin)
    y0 = max(0, floor((lat_top - north) * step) - margin)
    y1 = min(mosaic.shape[0] - 1, ceil((lat_top - south) * step) + margin)
    crop = mosaic[y0:y1 + 1, x0:x1 + 1]
    if (crop == HGT_VOID).any():
        raise ValueError("拼接后的地形在场景范围内存在空洞")
    bounds = (lon_left + x0 / step, lat_top - y1 / step, lon_left + x1 / step, lat_top - y0 / step)
    return crop, bounds


def terrain_asset(tiles: dict[str, bytes], bbox, sources: list[str]) -> dict:
    crop, bounds = mosaic_heightmap(tiles, bbox)
    # 城区 SRTM 在河面与空洞填补处常出现孤立负值；以 1% 分位为模型基准并把更低的噪声截平到基准，
    # 避免个别噪声像元整体抬高场景相对高程、挤占 30–60 m 物流航层。
    datum = int(np.floor(np.percentile(crop, DATUM_PERCENTILE)))
    crop = np.maximum(crop, datum)
    digest = sha256()
    for name in sorted(tiles):
        digest.update(name.encode() + b"\0" + (tiles[name] if isinstance(tiles[name], bytes) else b""))
    return {
        "crs_horizontal": "EPSG:4326",
        "source_vertical_datum": "EGM96",
        "reference_elevation_m": datum,
        "bounds": list(bounds),
        "elevations_m": (crop - datum).tolist(),
        "source": sources[0] if len(sources) == 1 else sources,
        "sha256_source": digest.hexdigest(),
    }


# ---------------------------------------------------------------------------
# OSM 解析与要素清洗
# ---------------------------------------------------------------------------


def measure(value):
    match = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(m|ft|')?", (value or "").strip(), re.IGNORECASE)
    if not match:
        return None
    amount = float(match[1]) * (0.3048 if match[2] in {"ft", "'"} else 1)
    return amount if amount > 0 else None


def tags(element):
    return {tag.attrib["k"]: tag.attrib["v"] for tag in element.findall("tag")}


def name_of(data):
    return (data.get("name:zh") or data.get("name") or "").strip()


CATEGORY_RULES = (
    ("library", ("图书馆",), {"library"}),
    ("lab", ("实验", "研究院", "研究所", "研究中心"), {"laboratory"}),
    ("canteen", ("食堂", "餐厅", "饭堂"), set()),
    ("dorm", ("宿舍", "公寓", "学生村", "园区"), {"dormitory"}),
    ("medical", ("医院", "医务", "卫生", "诊所"), {"hospital", "clinic"}),
    ("sports", ("体育馆", "游泳馆", "健身"), {"sports_hall", "stadium", "sports_centre"}),
    ("teaching", ("教学楼", "学院", "教学", "讲堂", "礼堂", "楼"), {"university", "school", "college"}),
    ("office", ("办公", "行政", "大楼"), {"office", "government"}),
    ("commercial", ("超市", "商店", "银行", "商场"), {"commercial", "retail", "supermarket"}),
    ("residential", ("住宅", "小区", "家属"), {"residential", "apartments", "house", "detached"}),
    ("public", ("中心", "博物馆", "纪念"), {"civic", "public", "church", "temple"}),
    ("service", ("配电", "锅炉", "泵房", "车库", "门卫"), {"service", "garage", "garages", "shed", "kiosk", "roof"}),
)


def category(data):
    name, kind = name_of(data), data.get("building")
    if re.search(r"宿舍|\d舍", name):
        return "dorm"
    for label, words, kinds in CATEGORY_RULES:
        if kind in kinds or any(word in name for word in words):
            return label
    return "other"


def modeled_height(data, area):
    explicit = measure(data.get("height"))
    if explicit:
        return round(explicit, 1), "osm_height"
    levels = measure(data.get("building:levels"))
    if levels:
        floor_height = 3.9 if category(data) in {"lab", "teaching", "library", "office", "public"} else 3.2
        return round(levels * floor_height, 1), "osm_levels_estimate"
    if data.get("building") in {"shed", "garage", "garages", "roof", "kiosk"}:
        return 3.5, "footprint_estimate"
    return round(max(5, min(24, sqrt(area) * .44)), 1), "footprint_estimate"


def parts(geometry, kind):
    if geometry.geom_type == kind and not geometry.is_empty:
        yield geometry
    elif hasattr(geometry, "geoms"):
        for part in geometry.geoms:
            yield from parts(part, kind)


def feature(geometry, **properties):
    return {"type": "Feature", "properties": properties, "geometry": mapping(geometry)}


def collection(items, **meta):
    entries = ",\n".join(json.dumps(item, ensure_ascii=False, separators=(",", ":")) for item in items)
    header = json.dumps({"type": "FeatureCollection", **meta}, ensure_ascii=False)
    return header[:-1] + ', "features": [\n' + entries + "\n]}\n"


class OsmMap:
    def __init__(self, path: Path) -> None:
        if path.stat().st_size > MAX_OSM_BYTES:
            raise ValueError(f"OSM 提取超过 {MAX_OSM_BYTES} 字节上限")
        payload = path.read_bytes()
        validate_osm_payload(payload)
        root = ElementTree.fromstring(payload)
        if root.tag != "osm":
            raise ValueError("OSM 提取根元素必须为 <osm>")
        self.node_elements = {e.attrib["id"]: e for e in root.findall("node")}
        self.nodes = {key: (float(e.attrib["lon"]), float(e.attrib["lat"])) for key, e in self.node_elements.items()}
        self.ways = {e.attrib["id"]: e for e in root.findall("way")}
        self.relations = {e.attrib["id"]: e for e in root.findall("relation")}

    def line(self, identifier):
        ids = [point.attrib["ref"] for point in self.ways[identifier].findall("nd")]
        if len(ids) < 2 or any(node not in self.nodes for node in ids):
            raise ValueError(f"Missing geometry for way {identifier}")
        return LineString([self.nodes[node] for node in ids])

    def polygon(self, identifier):
        ring = self.line(identifier)
        if not ring.is_closed:
            raise ValueError(f"Open ring in polygon way {identifier}")
        return shapely.make_valid(Polygon(ring))

    def multipolygon(self, identifier):
        members = [e for e in self.relations[identifier].findall("member") if e.attrib["type"] == "way"]
        rings = {"outer": [], "inner": []}
        for member in members:
            role = member.attrib.get("role") or "outer"
            if role in rings and member.attrib["ref"] in self.ways:
                try:
                    rings[role].append(self.line(member.attrib["ref"]))
                except ValueError:
                    continue
        outer = list(polygonize(unary_union(rings["outer"])))
        inner = list(polygonize(unary_union(rings["inner"])))
        if not outer:
            raise ValueError(f"Unclosed multipolygon relation {identifier}")
        outline = unary_union(outer).difference(unary_union(inner))
        return shapely.make_valid(outline), [e.attrib["ref"] for e in members]

    def geometry(self, reference: str):
        """按 `node/ID`、`way/ID`、`relation/ID` 引用解析 WGS84 几何。"""
        kind, _, key = reference.partition("/")
        if kind == "node":
            return Point(self.nodes[key])
        if kind == "way":
            try:
                return self.polygon(key)
            except ValueError:
                return self.line(key)
        if kind == "relation":
            return self.multipolygon(key)[0]
        raise ValueError(f"无法解析的 OSM 引用：{reference}")

    def find(self, name: str, kinds: tuple[str, ...] = ("node", "way", "relation")) -> list[str]:
        found = []
        for kind, elements in (("node", self.node_elements), ("way", self.ways), ("relation", self.relations)):
            if kind not in kinds:
                continue
            for key, element in elements.items():
                if name_of(tags(element)) == name:
                    found.append(f"{kind}/{key}")
        return found


def place_kind(data):
    if data.get("leisure") in {"park", "garden", "pitch", "sports_centre", "playground", "stadium", "track"}:
        return "open_area"
    if data.get("place") == "square" or data.get("highway") == "pedestrian" and data.get("area") == "yes":
        return "open_area"
    if data.get("natural") == "water" or data.get("water"):
        return "water"
    if data.get("barrier") in {"gate", "lift_gate"} or data.get("entrance"):
        return "entrance"
    if data.get("highway") == "bus_stop" or data.get("public_transport") == "platform":
        return "transit"
    if data.get("highway") not in {None, "construction", "proposed"}:
        return "road"
    return None


@dataclass
class SceneBuilder:
    spec: dict
    osm: OsmMap
    terrain: TerrainSurface
    frame: LocalENU
    aoi: Polygon
    ceiling_m: float

    def to_xy(self, geometry):
        return shapely.transform(geometry, self.frame.project_xy)

    def to_wgs84(self, geometry):
        def inverse(points):
            coords = [self.frame.to_position((x, y, 0)) for x, y in points]
            return np.asarray([(p.lon, p.lat) for p in coords])
        return shapely.transform(geometry, inverse)

    # --- 建筑 -------------------------------------------------------------
    def buildings(self):
        candidates, used = [], set()
        for key, element in self.osm.relations.items():
            props = tags(element)
            if props.get("building") not in {None, "no"} and props.get("type") == "multipolygon":
                try:
                    geometry, members = self.osm.multipolygon(key)
                except ValueError:
                    continue
                candidates.append((f"relation/{key}", props, geometry))
                used.update(members)
        for key, element in self.osm.ways.items():
            props = tags(element)
            if key not in used and props.get("building") not in {None, "no"}:
                try:
                    candidates.append((f"way/{key}", props, self.osm.polygon(key)))
                except ValueError:
                    continue
        overrides = self.spec.get("building_overrides", {})
        result = []
        for identifier, data, geometry in candidates:
            data = {**data, **overrides.get(identifier, {})}
            source_xy = self.to_xy(geometry)
            height, source = modeled_height(data, source_xy.area)
            for index, polygon in enumerate(parts(geometry.intersection(self.aoi), "Polygon"), start=1):
                xy = self.to_xy(polygon)
                if xy.area < 4.0:
                    continue
                outline = np.asarray(xy.exterior.coords)
                base = round(float(self.terrain.elevation(outline[:, 0], outline[:, 1]).min()), 3)
                item = feature(
                    shapely.orient_polygons(polygon),
                    id=f"osm-{identifier.replace('/', '-')}-{index:02d}",
                    name=name_of(data) or "OSM " + identifier,
                    category=category(data),
                    height=height,
                    base_alt=base,
                    height_source=source,
                    osm_ref=identifier,
                )
                if source == "footprint_estimate":
                    item["properties"]["collision_top_alt"] = max(self.ceiling_m, round(base + height, 3))
                result.append((item, xy))
        return result

    # --- 道路与地标 ---------------------------------------------------------
    def roads(self):
        for key, element in self.osm.ways.items():
            data = tags(element)
            highway = data.get("highway")
            if not highway or highway in {"proposed", "construction"} or data.get("area") == "yes":
                continue
            try:
                line = self.osm.line(key).intersection(self.aoi)
            except ValueError:
                continue
            for index, segment in enumerate(parts(line, "LineString"), start=1):
                yield feature(segment, id=f"osm-way-{key}-{index:02d}", name=name_of(data), highway=highway)

    def places(self):
        named_roads = defaultdict(list)
        points = defaultdict(list)
        renames = self.spec.get("place_renames", {})
        for key, element in self.osm.node_elements.items():
            data = tags(element)
            name, kind = renames.get(f"node/{key}", name_of(data)), place_kind(data)
            if not name or kind not in {"open_area", "entrance", "transit"}:
                continue
            point = Point(self.osm.nodes[key])
            if not self.aoi.covers(point):
                continue
            if kind == "transit" and not name.endswith("站"):
                name += "公交站"
            if any(point.distance(previous) < .00038 for previous in points[name]):
                continue
            points[name].append(point)
            yield feature(point, id=f"node/{key}", name=name, kind=kind, osm_ref=f"node/{key}")
        for key, element in self.osm.ways.items():
            data = tags(element)
            name, kind = renames.get(f"way/{key}", name_of(data)), place_kind(data)
            if not name or kind not in {"open_area", "water", "road", "entrance"}:
                continue
            if kind == "road":
                try:
                    named_roads[name].append((key, self.osm.line(key).intersection(self.aoi)))
                except ValueError:
                    pass
                continue
            try:
                geometry = self.osm.polygon(key).intersection(self.aoi)
            except ValueError:
                continue
            for index, polygon in enumerate(parts(geometry, "Polygon"), 1):
                yield feature(polygon, id=f"way/{key}-{index}", name=name, kind=kind, osm_ref=f"way/{key}")
        for name, segments in named_roads.items():
            lines = [part for _, geometry in segments for part in parts(geometry, "LineString")]
            if lines:
                reference = next(f"way/{key}" for key, geometry in segments if list(parts(geometry, "LineString")))
                yield feature(unary_union(lines), id=reference, name=name, kind="road", osm_ref=reference)
        for key, element in self.osm.relations.items():
            data = tags(element)
            name, kind = renames.get(f"relation/{key}", name_of(data)), place_kind(data)
            if data.get("type") != "multipolygon" or not name or kind not in {"open_area", "water"}:
                continue
            try:
                geometry, _ = self.osm.multipolygon(key)
            except (KeyError, ValueError):
                continue
            for index, polygon in enumerate(parts(geometry.intersection(self.aoi), "Polygon"), 1):
                yield feature(polygon, id=f"relation/{key}-{index}", name=name, kind=kind, osm_ref=f"relation/{key}")
        for extra in self.spec.get("extra_places", []):
            point = Point(extra["lonlat"])
            yield feature(point, id=extra["id"], name=extra["name"], kind=extra.get("kind", "entrance"),
                          osm_ref=extra.get("osm_ref", extra["id"]))

    # --- 禁飞区 -------------------------------------------------------------
    def nofly_zones(self):
        zones, restricted = [], []
        for zone in self.spec["nofly_zones"]:
            geometries = [self.to_xy(self.osm.geometry(ref)) for ref in zone["osm"]]
            shape_xy = unary_union(geometries)
            if zone.get("hull", False):
                shape_xy = shape_xy.convex_hull
            shape_xy = shape_xy.buffer(zone.get("buffer_m", 0)) if zone.get("buffer_m") else shape_xy
            if shape_xy.geom_type != "Polygon":
                shape_xy = max(parts(shape_xy, "Polygon"), key=lambda poly: poly.area)
            shape_xy = shape_xy.intersection(self.to_xy(self.aoi))
            if shape_xy.geom_type != "Polygon":
                shape_xy = max(parts(shape_xy, "Polygon"), key=lambda poly: poly.area)
            shape_xy = shapely.Polygon(shape_xy.exterior)
            zones.append(feature(
                shapely.orient_polygons(self.to_wgs84(shape_xy)), id=zone["id"], name=zone["name"],
                min_alt=float(zone.get("min_alt", 0.0)), max_alt=float(zone["max_alt"]),
                reason=zone.get("reason", "依实景地物设置的仿真围栏"), osm_ref=";".join(zone["osm"]),
            ))
            restricted.append(shape_xy)
        return zones, restricted

    # --- 起降坪 -------------------------------------------------------------
    def vertiports(self, buildings, restricted):
        index = STRtree([xy for _, xy in buildings])
        restrictions = unary_union(restricted) if restricted else Polygon()
        aoi_xy = self.to_xy(self.aoi).buffer(-12)
        roadbed = unary_union([
            self.to_xy(shapely.geometry.shape(road["geometry"])).buffer(6)
            for road in self.roads() if road["properties"]["highway"] not in {"footway", "path", "steps", "cycleway"}
        ])
        waters = unary_union([
            self.to_xy(shapely.geometry.shape(place["geometry"])).buffer(4)
            for place in self.places() if place["properties"]["kind"] == "water"
        ])
        pads: list[dict] = []

        def safe_point(anchor, *, within=None, occupied=None, search=95):
            x, y = anchor.coords[0]
            dx, dy = np.meshgrid(np.arange(-search, search + 1, 2), np.arange(-search, search + 1, 2))
            candidates = shapely.points(np.column_stack((x + dx.ravel(), y + dy.ravel())))
            nearest = index.nearest(candidates)
            clear = shapely.distance(candidates, index.geometries[nearest])
            valid = (clear >= BUILDING_BUFFER_M + 7) & ~shapely.intersects(restrictions.buffer(6), candidates)
            valid &= shapely.covers(aoi_xy, candidates)
            valid &= ~shapely.intersects(roadbed.union(waters), candidates)
            if within is not None:
                valid &= shapely.covers(within, candidates)
            if occupied is not None and not occupied.is_empty:
                valid &= ~shapely.intersects(occupied, candidates)
            samples = np.array([self.terrain.elevation(shapely.get_x(candidates) + a, shapely.get_y(candidates) + b)
                                for a, b in ((5, 0), (-5, 0), (0, 5), (0, -5))])
            valid &= np.ptp(samples, axis=0) <= 1.5
            if not valid.any():
                raise ValueError("No safe candidate within the landmark surroundings")
            ranked = candidates[valid]
            return ranked[int(np.argmin(shapely.distance(ranked, anchor)))]

        by_ref = {item["properties"]["osm_ref"]: (item, xy) for item, xy in buildings}
        for pad in self.spec["vertiports"]:
            near = unary_union([self.to_xy(shapely.geometry.shape(p["geometry"])).buffer(22) for p in pads])
            if pad.get("placement") == "roof":
                item, outline = by_ref[pad["osm"]]
                data = item["properties"]
                if data["height_source"] == "footprint_estimate":
                    raise ValueError(f"{pad['id']} 屋顶起降坪需要 OSM 高度或楼层依据")
                roof = polylabel(outline, tolerance=.15)
                pads.append(feature(
                    self.to_wgs84(roof), id=pad["id"], name=pad["name"], type=pad["type"],
                    altitude=round(data["base_alt"] + data["height"], 3), osm_ref=pad["osm"],
                    placement="simulated_roof_pad", host_building_id=data["id"], altitude_source=data["height_source"],
                ))
                continue
            if "lonlat" in pad:
                anchor_xy, within = self.to_xy(Point(pad["lonlat"])), None
                reference = pad.get("osm", "spec")
            else:
                geometry = self.to_xy(self.osm.geometry(pad["osm"]))
                reference = pad["osm"]
                within = geometry if geometry.geom_type in {"Polygon", "MultiPolygon"} else None
                if within is not None and pad.get("half"):
                    minx, miny, maxx, maxy = within.bounds
                    cx, cy = within.centroid.x, within.centroid.y
                    half = {"west": box(minx, miny, cx, maxy), "east": box(cx, miny, maxx, maxy),
                            "south": box(minx, miny, maxx, cy), "north": box(minx, cy, maxx, maxy)}[pad["half"]]
                    within = within.intersection(half)
                anchor_xy = within.representative_point() if within is not None else geometry.centroid
            try:
                chosen = safe_point(anchor_xy, within=within, occupied=near, search=pad.get("search_m", 95))
            except ValueError:
                chosen = safe_point(anchor_xy, occupied=near, search=pad.get("search_m", 95) + 40)
            alt = ceil((float(self.terrain.elevation(chosen.x, chosen.y)) + .04) * 100) / 100
            pads.append(feature(
                self.to_wgs84(chosen), id=pad["id"], name=pad["name"], type=pad["type"], altitude=alt,
                osm_ref=reference, placement="simulated_ground_pad",
            ))
        return pads


# ---------------------------------------------------------------------------
# 构建尾声确定性自检门禁
# ---------------------------------------------------------------------------


def self_check(output: Path) -> dict:
    scene = Airspace.from_directory(output)
    nx, ny, nz = scene.grid.shape
    report = {"voxels": nx * ny * nz, "pads": len(scene.vertiports)}
    if report["voxels"] > 150_000:
        raise AssertionError(f"体素数 {report['voxels']} 超过 150,000")
    buildings = {item["properties"]["id"]: item["properties"] for item in scene.geojson["buildings"]["features"]}
    planner = RoutePlanner(scene)
    for pad in scene.vertiports.values():
        x, y, alt = scene.frame.to_local(pad.position)
        if pad.properties.host_building_id:
            host = buildings[pad.properties.host_building_id]
            if abs(alt - (host["base_alt"] + host["height"])) > 1e-3:
                raise AssertionError(f"{pad.properties.id} 屋顶高程与建筑顶面不同源")
        elif abs(alt - float(scene.field.terrain.elevation(x, y))) > .06:
            raise AssertionError(f"{pad.properties.id} 地面高程与 SRTM 地形不贴合")
        for corridor, layer in MISSION_LAYERS.items():
            levels = planner.cruise_levels(layer)
            if not planner.can_access_pad(pad, levels, scene.field, scene.static_voxels):
                raise AssertionError(f"{pad.properties.id} 无法垂直接入 {corridor} 航层")
    timings = []
    for start, end in permutations(scene.vertiports, 2):
        for corridor in MISSION_LAYERS:
            begin = perf_counter()
            route = planner.plan_3d_route(start, end, corridor)
            elapsed = (perf_counter() - begin) * 1000
            timings.append(elapsed)
            if elapsed >= PLAN_BUDGET_MS:
                raise AssertionError(f"{start}->{end} {corridor} 规划耗时 {elapsed:.1f} ms 超过 500 ms")
            points = [scene.frame.to_local(point) for point in route.waypoints]
            for index, ((a, b), waypoint) in enumerate(zip(pairwise(points), route.waypoints[1:], strict=True)):
                roof = (scene.vertiports[start].roof_obstacle if waypoint.phase == "takeoff"
                        else scene.vertiports[end].roof_obstacle if waypoint.phase == "landing" else None)
                if not scene.field.segment_clear(a, b, roof_access=roof):
                    raise AssertionError(f"{start}->{end} {corridor} 第 {index} 航段发生碰撞")
    report.update(runs=len(timings), mean_ms=round(mean(timings), 2), max_ms=round(max(timings), 2))
    return report


# ---------------------------------------------------------------------------
# 构建入口
# ---------------------------------------------------------------------------


class _RefuseRedirect(urllib.request.HTTPRedirectHandler):
    """拒绝任何 HTTP 重定向：最终来源必须就是固定模板给出的 HTTPS 地址。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401 - urllib 接口
        raise urllib.error.HTTPError(req.full_url, code, f"拒绝重定向到 {newurl}", headers, fp)


_OPENER = urllib.request.build_opener(_RefuseRedirect)


def check_source_url(url: str) -> None:
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.hostname not in ALLOWED_SOURCE_HOSTS or parts.username or parts.port:
        raise ValueError(f"源数据地址必须为固定 HTTPS 主机 {sorted(ALLOWED_SOURCE_HOSTS)}：{url}")


def download(url: str, limit: int) -> bytes:
    """按固定来源下载并限制响应字节数（Content-Length 与实际读取均受限）。"""
    check_source_url(url)
    request = urllib.request.Request(url, headers=USER_AGENT)
    with _OPENER.open(request, timeout=DOWNLOAD_TIMEOUT_S) as response:
        check_source_url(response.geturl())
        declared = response.headers.get("Content-Length")
        if declared is not None and int(declared) > limit:
            raise ValueError(f"{url} 声明大小 {declared} 字节超过 {limit} 字节上限")
        chunks, total = [], 0
        while chunk := response.read(1 << 20):
            total += len(chunk)
            if total > limit:
                raise ValueError(f"{url} 响应超过 {limit} 字节上限")
            chunks.append(chunk)
    return b"".join(chunks)


@dataclass(frozen=True)
class SourceKind:
    limit: int
    validate: object  # Callable[[bytes], object]


OSM_SOURCE = SourceKind(MAX_OSM_BYTES, validate_osm_payload)
HGT_SOURCE = SourceKind(MAX_HGT_GZ_BYTES, decode_hgt)


def verify_source(payload: bytes, kind: SourceKind, name: str, pinned: dict[str, str]) -> None:
    """先确认格式与规模，再按 spec.source_sha256 固定摘要（若提供）核验输入。"""
    if len(payload) > kind.limit:
        raise ValueError(f"{name} 超过 {kind.limit} 字节上限")
    kind.validate(payload)
    expected = pinned.get(name)
    if expected is not None and sha256(payload).hexdigest() != expected.lower():
        raise ValueError(f"{name} SHA-256 与 spec.source_sha256 固定值不符")


def acquire(url: str, path: Path, kind: SourceKind, pinned: dict[str, str], *, allow_download: bool) -> bytes:
    """读取缓存或下载源数据：校验通过后才以原子替换写入缓存，缓存文件同样每次复核。"""
    if path.is_symlink():
        raise ValueError(f"拒绝读取符号链接缓存 {path}")
    if path.is_file():
        if path.stat().st_size > kind.limit:
            raise ValueError(f"{path.name} 超过 {kind.limit} 字节上限")
        payload = path.read_bytes()
        verify_source(payload, kind, path.name, pinned)
        return payload
    if not allow_download:
        raise FileNotFoundError(f"缺少源数据 {path}，可加 --download 自动获取")
    payload = download(url, kind.limit)
    verify_source(payload, kind, path.name, pinned)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + ".part")
    partial.write_bytes(payload)
    os.replace(partial, path)
    return payload


def sha256_file(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def _reject_links(path: Path, stop: Path) -> None:
    """路径自身及其到 stop 之间的每一级既有目录都不能是符号链接或目录联接。"""
    base = stop.resolve()
    current = path
    while current != stop and current.parent != current:
        expected = base / current.relative_to(stop)
        if current.is_symlink() or (
            current.exists() and os.path.normcase(str(current.resolve())) != os.path.normcase(str(expected))
        ):
            raise ValueError(f"拒绝经由符号链接/联接写入：{current}")
        current = current.parent


def contained_dir(relative: str, root: Path, label: str) -> Path:
    """spec 中的相对目录必须解析为 root 的严格子目录，且途经路径不含链接。"""
    candidate = Path(relative)
    if candidate.is_absolute() or candidate.drive or ".." in candidate.parts:
        raise ValueError(f"{label} 必须是 {root.name}/ 下的相对路径：{relative}")
    path = PROJECT_DIR / candidate
    root_resolved = root.resolve()
    resolved = path.resolve()
    if resolved == root_resolved or not resolved.is_relative_to(root_resolved):
        raise ValueError(f"{label} 必须位于 {root.relative_to(PROJECT_DIR)}/ 的子目录：{relative}")
    _reject_links(path, PROJECT_DIR)
    return path


def check_output_target(target: Path) -> Path:
    """产物目录只能是空目录、不存在或仅含构建器自身产物的目录，且不得覆盖仓库关键目录。"""
    if target.is_symlink():
        raise ValueError(f"拒绝写入符号链接产物目录：{target}")
    resolved = target.resolve()
    project = PROJECT_DIR.resolve()
    if resolved == resolved.parent or project.is_relative_to(resolved) or resolved in (OUTPUT_ROOT.resolve(), CACHE_ROOT.resolve()):
        raise ValueError(f"拒绝以项目根、其祖先或产物/缓存根作为产物目录：{resolved}")
    for name in PROTECTED_DIRS:
        if resolved.is_relative_to((project / name).resolve()):
            raise ValueError(f"拒绝写入受保护目录：{resolved}")
    if resolved.exists():
        if not resolved.is_dir():
            raise ValueError(f"产物路径不是目录：{resolved}")
        unknown = sorted(child.name for child in resolved.iterdir()
                         if child.is_dir() or child.is_symlink() or child.name not in MANAGED_OUTPUTS)
        if unknown:
            raise ValueError(f"拒绝覆盖含未识别内容的目录 {resolved}：{unknown[:5]}")
    return resolved


def publish(staging_dir: Path, target: Path) -> None:
    """整体发布产物集：同级暂存目录写齐后与旧目录原子换位，失败时还原旧目录。"""
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    incoming = Path(tempfile.mkdtemp(prefix=f".{target.name}.incoming-", dir=parent))
    backup = None
    try:
        for child in staging_dir.iterdir():
            shutil.copy2(child, incoming / child.name)
        if target.exists():
            backup = parent / f".{target.name}.previous-{incoming.name.rsplit('-', 1)[-1]}"
            os.replace(target, backup)
        try:
            os.replace(incoming, target)
        except OSError:
            if backup is not None:
                os.replace(backup, target)
                backup = None
            raise
    finally:
        if incoming.exists():
            shutil.rmtree(incoming)
        if backup is not None and backup.exists():
            shutil.rmtree(backup)


def build(spec_path: Path, *, download: bool = False, output: Path | None = None, check: bool = True) -> dict:
    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    scene_spec = dict(spec["scene"])
    scene_spec["files"] = dict(OUTPUT_FILES)
    manifest = SceneManifest.model_validate(scene_spec)
    bbox = manifest.bounds.as_tuple
    cache = contained_dir(spec.get("cache_dir", f"third_party/{manifest.id}_sources"), CACHE_ROOT, "cache_dir")
    target = contained_dir(spec["output"], OUTPUT_ROOT, "output") if output is None else output
    check_output_target(target)
    pinned = {str(key): str(value) for key, value in spec.get("source_sha256", {}).items()}

    dem_bbox = (bbox[0] - .002, bbox[1] - .002, bbox[2] + .002, bbox[3] + .002)
    tile_specs = skadi_tiles(dem_bbox)
    if len(tile_specs) > MAX_TILES:
        raise ValueError(f"覆盖范围需要 {len(tile_specs)} 块 Skadi 瓦片，超过 {MAX_TILES} 块上限")

    osm_path = cache / "map.osm"
    osm_url = OSM_MAP_URL.format(w=bbox[0] - .0004, s=bbox[1] - .0004, e=bbox[2] + .0004, n=bbox[3] + .0004)
    acquire(osm_url, osm_path, OSM_SOURCE, pinned, allow_download=download)
    tiles, dem_urls = {}, []
    for _, _, name in tile_specs:
        url = SKADI_URL.format(folder=name[:3], name=name)
        tiles[name] = acquire(url, cache / f"{name}.hgt.gz", HGT_SOURCE, pinned, allow_download=download)
        dem_urls.append(url)

    frame = LocalENU(manifest.origin.lon, manifest.origin.lat)
    terrain_json = terrain_asset(tiles, dem_bbox, dem_urls)
    terrain = TerrainSurface(terrain_json, frame)
    builder = SceneBuilder(spec, OsmMap(osm_path), terrain, frame, box(*bbox), manifest.ceiling_m)
    buildings = builder.buildings()
    zones, restricted = builder.nofly_zones()
    pads = builder.vertiports(buildings, restricted)
    source = {"source": osm_url, "attribution": "© OpenStreetMap contributors (ODbL 1.0)",
              "sha256_source": sha256_file(osm_path)}
    products = {
        OUTPUT_FILES["buildings"]: collection((item for item, _ in buildings), **source),
        OUTPUT_FILES["vertiports"]: collection(pads, **source),
        OUTPUT_FILES["nofly_zones"]: collection(zones, **source),
        OUTPUT_FILES["roads"]: collection(builder.roads(), **source),
        OUTPUT_FILES["places"]: collection(builder.places(), **source),
        OUTPUT_FILES["terrain"]: json.dumps(terrain_json, separators=(",", ":")) + "\n",
        "scene.json": json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
    }
    sources = [(osm_url, sha256_file(osm_path))]
    sources += [(url, sha256(tiles[name]).hexdigest()) for url, (_, _, name) in zip(dem_urls, tile_specs, strict=True)]
    with tempfile.TemporaryDirectory() as staging:
        staging_dir = Path(staging)
        for filename, contents in products.items():
            (staging_dir / filename).write_text(contents, encoding="utf-8", newline="\n")
        report = self_check(staging_dir) if check else {}
        report.update({
            "buildings": len(buildings), "zones": len(zones),
            "sha256": {name: sha256_file(staging_dir / name) for name in products},
        })
        (staging_dir / ATTRIBUTION_FILE).write_text(
            attribution(manifest, sources, report), encoding="utf-8", newline="\n")
        # 发布前再核一次：自检耗时期间目标目录可能被替换为链接或写入他人数据。
        check_output_target(target)
        publish(staging_dir, target)
    return report


def attribution(manifest: SceneManifest, sources: list[tuple[str, str]], report: dict) -> str:
    """生成场景目录署名与校验清单：ODbL / SRTM 来源、源数据与产物 SHA-256。"""
    lines = [
        f"# {manifest.name}（{manifest.id}）数据署名与校验",
        "",
        "本目录由 `scripts/build_scene.py` 生成，请勿手工编辑；如需修改请调整 spec 后重建。",
        "",
        "- 建筑轮廓、路网与地标衍生自 OpenStreetMap，© OpenStreetMap contributors，按 "
        "[ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/) 提供。",
        "- 地形取自 Mapzen Terrain Tiles（AWS Open Data）Skadi 瓦片，高程源为 NASA SRTM（EGM96），"
        "SRTM courtesy of the U.S. Geological Survey（由美国地质调查局 USGS 提供），"
        "[数据来源说明](https://github.com/tilezen/joerd/blob/master/docs/attribution.md)。",
        "- 起降坪与电子围栏为依据实景地物放置的仿真规则，不代表真实运行授权。",
        "",
        "## 源数据 SHA-256",
        "",
        "| 来源 | SHA-256 |",
        "| --- | --- |",
        *(f"| {url} | `{digest}` |" for url, digest in sources),
        "",
        "## 产物 SHA-256",
        "",
        "| 文件 | SHA-256 |",
        "| --- | --- |",
        *(f"| `{name}` | `{digest}` |" for name, digest in report["sha256"].items()),
    ]
    if "runs" in report:
        lines += [
            "",
            "## 构建自检",
            "",
            f"- 体素 {report['voxels']}，起降坪 {report['pads']}，建筑 {report['buildings']}，围栏 {report['zones']}。",
            f"- 全部起降坪有序点对 × 双航层共 {report['runs']} 次 3D A* 零碰撞，"
            f"单次均低于 {PLAN_BUDGET_MS:.0f} ms（耗时随机器浮动，见构建输出与 pytest）。",
        ]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--download", action="store_true", help="缺失时从 OSM API 与 Skadi 自动下载源数据到缓存目录")
    parser.add_argument("--output", type=Path, help="覆盖 spec 中的输出目录")
    parser.add_argument("--skip-check", action="store_true", help="跳过自检门禁（不建议）")
    args = parser.parse_args()
    report = build(args.spec, download=args.download, output=args.output, check=not args.skip_check)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
