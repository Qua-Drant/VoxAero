"""中山大学广州校区南校园示范区：构建产物契约、全点对 3D A* 性能与按场景调度/应急改航验收。"""

import json
import re
from hashlib import sha256
from itertools import pairwise

import numpy as np
import pytest
from fastapi.testclient import TestClient
from shapely.geometry import box, shape

from backend.config import PROJECT_DIR, SCENES_DIR, LLMSettings
from backend.core.airspace import Airspace
from backend.core.planner import RoutePlanner
from backend.main import create_app
from backend.schemas import DispatchResult, ReplanResult, SceneManifest
from scripts.build_scene import ATTRIBUTION_FILE, PLAN_BUDGET_MS, mosaic_heightmap, self_check, skadi_tiles
from test_planner_and_api import _crossing_hazard, _footprint_intersection, _verify_api_route

SYSU_DIR = SCENES_DIR / "sysu_south"
SYSU_SPEC = PROJECT_DIR / "scenes" / "specs" / "sysu_south.json"


@pytest.fixture(scope="module")
def scene():
    return Airspace.from_directory(SYSU_DIR)


@pytest.fixture(scope="module")
def client():
    with TestClient(create_app(LLMSettings())) as api:
        yield api


def _dispatch(client, query, **extra):
    return client.post("/api/agent/dispatch", json={"query": query, "scene_id": "sysu_south", **extra})


def test_manifest_matches_spec_and_stays_out_of_default_data(scene):
    manifest = SceneManifest.model_validate_json((SYSU_DIR / "scene.json").read_bytes())
    spec = json.loads(SYSU_SPEC.read_text(encoding="utf-8"))
    assert manifest == SceneManifest.model_validate({**spec["scene"], "files": manifest.files.model_dump()})
    assert manifest.id == "sysu_south" and scene.manifest == manifest
    assert int(np.prod(scene.grid.shape)) <= 150_000
    assert not any(SYSU_DIR.samefile(path) for path in (PROJECT_DIR / "data").iterdir())


def test_attribution_lists_licences_and_product_hashes():
    text = (SYSU_DIR / ATTRIBUTION_FILE).read_text(encoding="utf-8")
    assert "ODbL 1.0" in text and "SRTM" in text and "© OpenStreetMap contributors" in text
    hashes = dict(re.findall(r"\| `([\w.]+)` \| `([0-9a-f]{64})` \|", text))
    assert set(hashes) == {path.name for path in SYSU_DIR.iterdir() if path.name != ATTRIBUTION_FILE}
    for name, digest in hashes.items():
        # 构建器以 LF 写出；Windows 检出若启用 core.autocrlf 会转为 CRLF，按 LF 归一后核验。
        payload = (SYSU_DIR / name).read_bytes().replace(b"\r\n", b"\n")
        assert sha256(payload).hexdigest() == digest, name


def test_real_assets_are_wgs84_within_bounds(scene):
    aoi = box(*scene.manifest.bounds.as_tuple)
    for layer in ("buildings", "vertiports", "nofly_zones"):
        features = scene.geojson[layer]["features"]
        assert features and all(aoi.covers(shape(item["geometry"])) for item in features), layer
        assert scene.geojson[layer]["attribution"] == "© OpenStreetMap contributors (ODbL 1.0)"
    pads = [item["properties"] for item in scene.geojson["vertiports"]["features"]]
    assert len(pads) >= 8
    assert {pad["type"] for pad in pads} == {"logistics", "inspection", "emergency"}
    assert any(pad["placement"] == "simulated_roof_pad" for pad in pads)
    terrain = scene.geojson["terrain"]
    assert terrain["crs_horizontal"] == "EPSG:4326" and box(*terrain["bounds"]).covers(aoi)


def test_all_ordered_pad_pairs_are_collision_free_under_budget():
    report = self_check(SYSU_DIR)
    pads = report["pads"]
    assert report["runs"] == pads * (pads - 1) * 2
    assert report["max_ms"] < PLAN_BUDGET_MS
    print(f"SYSU all-pairs A* ({report['runs']} runs): mean {report['mean_ms']} ms, max {report['max_ms']} ms")


@pytest.mark.parametrize(("preset", "start", "end", "corridor"), [
    ("delivery", "VP01", "VP03", "delivery"),
    ("inspection", "VP01", "VP04", "inspection"),
    ("emergency", "VP02", "VP07", "inspection"),
])
def test_scene_presets_plan_compliant_routes(scene, client, preset, start, end, corridor):
    query = next(item.query for item in scene.manifest.ui.presets if item.id == preset)
    response = _dispatch(client, query, scene_version=scene.scene_version)
    assert response.status_code == 200, response.text
    plan = DispatchResult.model_validate(response.json())
    assert (plan.intent.start_id, plan.intent.end_id, plan.corridor) == (start, end, corridor)
    assert response.json()["scene_id"] == "sysu_south"
    field, _ = scene.with_hazards((), plan.intent.avoid_zone_ids)
    _verify_api_route(plan, scene, start, end, field)


def test_disambiguation_and_spatial_presets(scene, client):
    queries = {item.id: item.query for item in scene.manifest.ui.presets}
    ambiguous = _dispatch(client, queries["disambiguation"])
    assert ambiguous.status_code == 200 and ambiguous.json()["status"] == "needs_spatial_location"
    labels = [option["label"] for option in ambiguous.json()["clarification"]["options"]]
    assert labels == ["中山楼 · 西侧", "中山楼 · 东侧"]
    chosen = client.post("/api/agent/dispatch", json={
        "query": "西边那个", "scene_id": "sysu_south", "scene_version": scene.scene_version,
        "clarification_token": ambiguous.json()["clarification_token"],
    }).json()
    assert chosen["status"] == "choose_endpoints", chosen
    assert chosen["options"][0]["start"]["reference_name"] == "中山楼 · 西侧"
    for proposed in (chosen, *(_dispatch(client, queries[key]).json() for key in ("spatial", "route"))):
        assert proposed["status"] == "choose_endpoints" and proposed["options"], proposed
        confirmed = client.post("/api/agent/confirm-candidate", json={
            "candidate_token": proposed["candidate_token"], "option_id": proposed["options"][0]["id"],
            "scene_id": "sysu_south", "scene_version": scene.scene_version,
        })
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["status"] == "planned" and confirmed.json()["scene_id"] == "sysu_south"
    report = _dispatch(client, queries["airspace"]).json()
    assert report["status"] == "airspace_report" and "南校园图书馆静谧区" in report["detail"]


def test_typo_normalization_and_default_departure(client):
    body = _dispatch(client, "从怀仕堂附近找一个可起飞的地面点，去北草坪巡检点").json()
    assert body["status"] == "choose_endpoints"
    plan = _dispatch(client, "从南校园起飞，沿 60–90m 巡检层前往园东湖巡检点").json()
    assert plan["status"] == "planned" and plan["intent"]["start_id"] == "VP01"


@pytest.mark.parametrize("emergency_type", ["wind_gust", "temp_nofly"])
def test_temporary_restriction_and_low_battery_diversion(scene, client, emergency_type):
    baseline = RoutePlanner(scene).plan_3d_route("VP02", "VP07", "inspection")
    current, hazard = _crossing_hazard(scene, baseline)
    changed, _ = scene.with_hazards((hazard,))
    points = [scene.frame.to_local(point) for point in baseline.waypoints]
    assert any(_footprint_intersection(a, b, changed.obstacles[-1]) for a, b in pairwise(points))
    request = {"current_pos": current.model_dump(), "target_id": "VP07", "mission_type": "inspection",
               "scene_id": "sysu_south", "scene_version": scene.scene_version}
    detour = client.post("/api/agent/replan", json={
        **request, "emergency_type": emergency_type, "dynamic_hazard": hazard.model_dump(),
    })
    assert detour.status_code == 200, detour.text
    result = ReplanResult.model_validate(detour.json())
    assert result.temporary_nofly_zone and result.target_id == "VP07"
    _verify_api_route(result, scene, current, "VP07", changed)
    battery = client.post("/api/agent/replan", json={
        **request, "emergency_type": "low_battery", "active_hazards": [hazard.model_dump()],
    })
    assert battery.status_code == 200, battery.text
    diverted = ReplanResult.model_validate(battery.json())
    assert scene.vertiports[diverted.target_id].properties.type == "emergency"
    _verify_api_route(diverted, scene, current, diverted.target_id, changed)


def test_whu_version_is_rejected_by_sysu_scene(client):
    whu = client.get("/api/layers/all").json()["scene_version"]
    stale = _dispatch(client, "从 VP01 配送到 VP03", scene_version=whu)
    assert stale.status_code == 409


@pytest.mark.parametrize(("bbox", "expected"), [
    ((113.29, 23.09, 113.31, 23.11), ["N23E113"]),
    ((113.9, 22.9, 114.1, 23.1), ["N22E113", "N22E114", "N23E113", "N23E114"]),
    ((113.5, 22.5, 114.0, 23.0), ["N22E113"]),
    ((-0.1, -0.1, 0.1, 0.1), ["S01W001", "S01E000", "N00W001", "N00E000"]),
])
def test_skadi_tiles_cover_bbox_across_integer_degrees(bbox, expected):
    assert [name for _, _, name in skadi_tiles(bbox)] == expected


def test_mosaic_stitches_shared_tile_edges():
    step = 4
    lat = np.arange(step + 1)[:, None]
    lon = np.arange(step + 1)[None, :]
    # 西瓦片数值随列递增，东瓦片接续；两瓦片共享的边列数值一致。
    tiles = {
        "N22E113": np.broadcast_to(lon + 0 * lat, (step + 1, step + 1)).astype(np.int32),
        "N22E114": np.broadcast_to(lon + step + 0 * lat, (step + 1, step + 1)).astype(np.int32),
    }
    crop, bounds = mosaic_heightmap(tiles, (113.6, 22.2, 114.4, 22.8), margin=0)
    assert crop.shape == (5, 5)
    assert np.all(np.diff(crop, axis=1) == 1) and crop[0, 0] == 2 and crop[0, -1] == 6
    assert bounds[0] <= 113.6 and bounds[2] >= 114.4 and bounds[1] <= 22.2 and bounds[3] >= 22.8
    with pytest.raises(KeyError, match="N22E114"):
        mosaic_heightmap({"N22E113": tiles["N22E113"]}, (113.6, 22.2, 114.4, 22.8))
