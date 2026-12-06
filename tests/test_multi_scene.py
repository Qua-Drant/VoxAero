"""多区域场景契约、无清单目录兼容、场景注册表会话隔离与多场景路由测试。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from backend.config import DATA_DIR, LLMSettings
from backend.core.airspace import Airspace
from backend.core.planner import RoutePlanner
from backend.main import create_app
from backend.schemas import MAX_SCENE_VOXELS, BuildingProperties, SceneManifest

MOCK_DATA = Path(__file__).resolve().parent / "fixtures" / "mock_scene"
DEFAULT_MANIFEST = json.loads((DATA_DIR / "scene.json").read_text(encoding="utf-8"))
NEUTRAL_NAMES = {
    "whu_buildings.geojson": "buildings.geojson",
    "vertiports.geojson": "vertiports.geojson",
    "nofly_zones.geojson": "nofly_zones.geojson",
}


def _manifest(**overrides) -> dict:
    payload = json.loads(json.dumps(DEFAULT_MANIFEST))
    payload.update(overrides)
    return payload


def _neutral_copy(target: Path) -> Path:
    target.mkdir(parents=True, exist_ok=True)
    for source, name in NEUTRAL_NAMES.items():
        shutil.copy(MOCK_DATA / source, target / name)
    return target


def _alt_scene(root: Path) -> Path:
    scene_dir = _neutral_copy(root / "alt")
    manifest = _manifest(
        id="alt", name="对照示范区", short_name="对照 · 示范区",
        files={"buildings": "buildings.geojson", "vertiports": "vertiports.geojson",
               "nofly_zones": "nofly_zones.geojson"},
    )
    (scene_dir / "scene.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return root


def test_default_manifest_contract_and_voxel_budget():
    manifest = SceneManifest.model_validate(DEFAULT_MANIFEST)
    nx, ny, nz = manifest.voxel_shape()
    assert manifest.id == "whu" and manifest.schema_version == 1
    assert nx * ny * nz <= MAX_SCENE_VOXELS
    assert manifest.text_normalizations == {"珞瑜": "珞喻"}
    assert manifest.default_departure.area_aliases == {"信息学部": "VP01"}
    legacy_key = {key: value for key, value in _manifest(version=1).items() if key != "schema_version"}
    assert SceneManifest.model_validate(legacy_key).schema_version == 1


@pytest.mark.parametrize("bounds", [
    {"min_lon": 114.30, "min_lat": 30.50, "max_lon": 114.40, "max_lat": 30.56},
])
def test_manifest_rejects_voxel_budget_overflow(bounds):
    with pytest.raises(ValidationError, match="150000"):
        SceneManifest.model_validate(_manifest(bounds=bounds, origin={"lon": 114.35, "lat": 30.53}))
    with pytest.raises(ValidationError, match="150000"):
        SceneManifest.model_validate(_manifest(grid={"horizontal_resolution_m": 4.0, "vertical_resolution_m": 2.0}))


@pytest.mark.parametrize("filename", [
    "../secret.geojson", "..\\secret.geojson", "/etc/passwd", "C:\\Windows\\win.ini", "sub/../../x.geojson", "",
])
def test_manifest_rejects_path_traversal_filenames(filename):
    files = dict(DEFAULT_MANIFEST["files"], buildings=filename)
    with pytest.raises(ValidationError):
        SceneManifest.model_validate(_manifest(files=files))


@pytest.mark.parametrize("field, value", [
    ("bounds", {"min_lon": 114.36, "min_lat": 30.524, "max_lon": 114.349, "max_lat": 30.533}),
    ("origin", {"lon": 120.0, "lat": 30.5}),
    ("ceiling_m", -5),
    ("grid", {"horizontal_resolution_m": 0, "vertical_resolution_m": 10}),
])
def test_manifest_rejects_invalid_geometry_contract(field, value):
    with pytest.raises(ValidationError):
        SceneManifest.model_validate(_manifest(**{field: value}))


def test_building_category_extension_keeps_campus_values():
    for category in ("teaching", "lab", "dorm", "canteen", "library", "office", "commercial", "residential",
                     "public", "medical", "sports", "service", "other"):
        assert BuildingProperties(id="b", name="b", height=10, category=category).category == category
    with pytest.raises(ValidationError):
        BuildingProperties(id="b", name="b", height=10, category="castle")


def test_legacy_whu_directory_inherits_default_semantics():
    scene = Airspace.from_directory(MOCK_DATA)
    assert scene.manifest.id == "whu"
    assert scene.manifest.files.buildings == "whu_buildings.geojson"
    assert scene.manifest.bounds == SceneManifest.model_validate(DEFAULT_MANIFEST).bounds
    assert scene.manifest.aliases.vertiports["VP01"][-1] == "食堂"


def test_neutral_filename_directory_without_manifest(tmp_path):
    scene_dir = _neutral_copy(tmp_path / "custom-campus")
    scene = Airspace.from_directory(scene_dir)
    assert scene.manifest.files.buildings == "buildings.geojson"
    assert scene.manifest.id == "custom-campus"
    west, south, east, north = scene.manifest.bounds.as_tuple
    for pad in scene.vertiports.values():
        assert west <= pad.position.lon <= east and south <= pad.position.lat <= north
    route = RoutePlanner(scene).plan_3d_route("VP01", "VP03", "delivery")
    assert route.waypoints[0].phase == "takeoff" and route.waypoints[-1].phase == "landing"


def test_directory_missing_required_layer_is_rejected(tmp_path):
    shutil.copy(MOCK_DATA / "vertiports.geojson", tmp_path / "vertiports.geojson")
    with pytest.raises(FileNotFoundError):
        Airspace.from_directory(tmp_path)


@pytest.fixture(scope="module")
def multi_client(tmp_path_factory):
    scenes_root = _alt_scene(tmp_path_factory.mktemp("scenes"))
    with TestClient(create_app(LLMSettings(), directory=MOCK_DATA, scenes_dir=scenes_root)) as api:
        yield api


def test_scene_listing_and_scoped_layers(multi_client):
    listing = multi_client.get("/api/scenes").json()
    assert listing["default_scene_id"] == "whu"
    assert [item["id"] for item in listing["scenes"]] == ["whu", "alt"]
    alt = listing["scenes"][1]
    assert alt["short_name"] == "对照 · 示范区" and alt["stats"]["vertiports"] == 6
    assert alt["ui"]["presets"] and alt["scene_version"]
    default_layers = multi_client.get("/api/layers/all").json()
    alt_layers = multi_client.get("/api/layers/all", params={"scene": "alt"}).json()
    assert default_layers["scene_id"] == "whu" and alt_layers["scene_id"] == "alt"
    assert alt_layers["scene"]["id"] == "alt" and alt_layers["scene_version"] == alt["scene_version"]
    assert alt_layers["scene_version"] != default_layers["scene_version"]
    for key in ("buildings", "vertiports", "nofly_zones", "airspace_layers", "bounds", "origin", "battery_model"):
        assert key in alt_layers
    assert multi_client.get("/api/layers/all", params={"scene": "nowhere"}).status_code == 404
    assert multi_client.get("/api/layers/all", params={"scene": "constructor"}).status_code == 404


@pytest.mark.parametrize("path, payload", [
    ("/api/agent/dispatch", {"query": "从 VP01 配送至 VP03"}),
    ("/api/agent/confirm-candidate", {"candidate_token": "x", "option_id": "choice-1"}),
    ("/api/agent/restart-mission", {"mission_token": "x"}),
    ("/api/agent/replan", {"current_pos": {"lon": 114.355, "lat": 30.528, "alt": 70}, "target_id": "VP05",
                           "emergency_type": "low_battery"}),
])
def test_unknown_scene_id_returns_404_on_every_post(multi_client, path, payload):
    response = multi_client.post(path, json={**payload, "scene_id": "__proto__"})
    assert response.status_code == 404 and "未知场景" in response.json()["detail"]


def test_dispatch_sessions_are_isolated_per_scene(multi_client):
    query = "把午餐送到测国重，避开图书馆禁飞区"
    first = multi_client.post("/api/agent/dispatch", json={"query": query})
    assert first.status_code == 422
    token = first.json()["clarification_token"]
    assert first.json()["scene_id"] == "whu"
    leaked = multi_client.post("/api/agent/dispatch", json={"query": "食堂", "clarification_token": token,
                                                             "scene_id": "alt"})
    assert leaked.json()["status"] == "clarification_closed" and leaked.json()["scene_id"] == "alt"
    resumed = multi_client.post("/api/agent/dispatch", json={"query": "食堂", "clarification_token": token})
    assert resumed.status_code == 200, resumed.text
    planned = resumed.json()
    assert planned["status"] == "planned" and planned["scene_id"] == "whu"

    alt_layers = multi_client.get("/api/layers/all", params={"scene": "alt"}).json()
    stale = multi_client.post("/api/agent/dispatch", json={
        "query": "从 VP01 配送至 VP03", "scene_id": "alt", "scene_version": planned["scene_version"],
    })
    assert stale.status_code == 409
    alt_plan = multi_client.post("/api/agent/dispatch", json={
        "query": "从 VP01 配送至 VP03", "scene_id": "alt", "scene_version": alt_layers["scene_version"],
    })
    assert alt_plan.status_code == 200 and alt_plan.json()["scene_id"] == "alt"

    position = next(point for point in planned["waypoints"] if point["phase"] == "cruise")
    cross = multi_client.post("/api/agent/replan", json={
        "current_pos": {key: position[key] for key in ("lon", "lat", "alt")}, "target_id": "VP03",
        "emergency_type": "low_battery", "mission_token": planned["mission_token"], "scene_id": "alt",
    })
    assert cross.status_code == 409
    restart = multi_client.post("/api/agent/restart-mission", json={
        "mission_token": planned["mission_token"], "scene_id": "alt",
    })
    assert restart.status_code == 409
    restart = multi_client.post("/api/agent/restart-mission", json={"mission_token": planned["mission_token"]})
    assert restart.status_code == 200 and restart.json()["scene_id"] == "whu"
    registry = multi_client.app.state.registry
    assert registry.get("alt").agent is not registry.get("whu").agent
    assert registry.get("alt").agent.pending is not registry.get("whu").agent.pending


CAMPUS_TERMS = ("信息学部", "珞瑜", "珞喻", "星湖", "星空广场", "测国重", "武大", "武汉大学", "中山楼", "中山大学", "康乐园")


def test_frontend_shell_carries_no_campus_specific_defaults():
    """区域内容全部来自场景清单：前端初始 HTML 与脚本不内置任何校区地名、预设或导播路线。"""
    from backend.config import FRONTEND_DIR

    for path in [FRONTEND_DIR / "index.html", *sorted((FRONTEND_DIR / "js").glob("*.js"))]:
        text = path.read_text(encoding="utf-8")
        hits = [term for term in CAMPUS_TERMS if term in text]
        assert not hits, f"{path.name} 内置校区文案 {hits}"


def test_neutral_scene_without_ui_exposes_no_presets_or_director(tmp_path):
    scene_dir = _neutral_copy(tmp_path / "custom-campus")
    with TestClient(create_app(LLMSettings(), directory=scene_dir, scenes_dir=None)) as client:
        ui = client.get("/api/layers/all").json()["scene"]["ui"]
    assert ui["presets"] == [] and ui["director"] is None
    # 地名标签由该目录自身要素推导（夹具含「信息学部」字样），其余提示文案必须为通用内容。
    generic = {key: value for key, value in ui.items() if key not in {"area_label", "short_prefix"}}
    assert not [term for term in CAMPUS_TERMS if term in json.dumps(generic, ensure_ascii=False)]
    from scripts.export_static_demo import scene_queries

    assert scene_queries(SceneManifest.model_validate(Airspace.from_directory(scene_dir).manifest.model_dump())) == ()
