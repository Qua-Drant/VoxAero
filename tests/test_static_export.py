"""Verification of zero-key static Pages snapshot export and subpath-safe frontend assets."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend.config import FRONTEND_DIR, LLMSettings, PROJECT_DIR
from backend.main import create_app
from backend.schemas import DispatchNotice, DispatchResult, ReplanResult, SpatialChoices
from scripts import export_static_demo
from backend.config import SCENES_DIR
from backend.schemas import SceneManifest
from scripts.export_static_demo import PRESET_QUERIES, build_static_site, normalize_query, scene_queries

ROOT_ASSET_PATTERN = re.compile(r"(?<![.\w/])/(?:assets|css|js|api)/")


def test_frontend_has_no_root_relative_asset_paths_and_online_runtime_config():
    for file_path in FRONTEND_DIR.rglob("*"):
        if not file_path.is_file() or file_path.suffix not in {".html", ".css", ".js"}:
            continue
        text = file_path.read_text(encoding="utf-8")
        match = ROOT_ASSET_PATTERN.search(text)
        assert match is None, f"Forbidden root-relative asset path in {file_path}: {match.group(0)}"

    with TestClient(create_app(LLMSettings())) as client:
        resp = client.get("/runtime-config.json")
        assert resp.status_code == 200
        assert resp.json() == {"mode": "online", "apiBase": "api"}


def test_export_static_demo_rejects_unsafe_output_directories(monkeypatch: pytest.MonkeyPatch):
    import shutil

    monkeypatch.setattr(shutil, "rmtree", lambda *a, **kw: pytest.fail("shutil.rmtree must not run on unsafe path"))
    monkeypatch.setattr(shutil, "copytree", lambda *a, **kw: pytest.fail("shutil.copytree must not run on unsafe path"))
    monkeypatch.setattr(export_static_demo, "export_snapshots", lambda *a, **kw: ({}, {}))

    home = Path.home().resolve()
    root = Path(PROJECT_DIR.resolve().anchor)
    unsafe_targets = [
        Path("."),
        PROJECT_DIR,
        PROJECT_DIR.parent,
        home,
        root,
        PROJECT_DIR / "frontend",
        PROJECT_DIR / "frontend" / "js",
        PROJECT_DIR / "backend",
        PROJECT_DIR / "data",
        PROJECT_DIR / "scripts",
        PROJECT_DIR / "tests",
        PROJECT_DIR / "docs",
        PROJECT_DIR / "third_party",
        PROJECT_DIR / ".git",
        PROJECT_DIR / ".github",
    ]
    if home.parent != home:
        unsafe_targets.append(home.parent)

    for target in unsafe_targets:
        with pytest.raises(ValueError, match="unsafe|protected|禁止|不允许|安全"):
            build_static_site(target)
        assert PROJECT_DIR.is_dir()
        assert (PROJECT_DIR / "frontend" / "index.html").is_file()


@pytest.fixture(scope="module")
def exported_site(tmp_path_factory):
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("LLM_API_KEY", raising=False)
        patch.delenv("LLM_MODEL", raising=False)
        site_dir = tmp_path_factory.mktemp("pages") / "VoxAero"
        return site_dir, build_static_site(site_dir)


def test_export_static_demo_generates_aligned_offline_bundle(exported_site):
    site_dir, stats = exported_site
    assert stats["dispatches"] == len(PRESET_QUERIES)
    assert stats["clarifications"] >= 2
    assert stats["confirmations"] >= 8
    assert stats["checkpoints"] >= 20

    assert (site_dir / ".nojekyll").is_file()
    assert (site_dir / "LICENSE").is_file()
    assert (site_dir / "LICENSE").read_text(encoding="utf-8") == (PROJECT_DIR / "LICENSE").read_text(encoding="utf-8")
    assert (site_dir / "index.html").is_file()
    assert (site_dir / "js" / "api_client.js").is_file()
    assert (site_dir / "assets" / "voxaero-01.glb").is_file()

    runtime = json.loads((site_dir / "runtime-config.json").read_text(encoding="utf-8"))
    assert runtime == {
        "mode": "static_preview",
        "layersUrl": "demo-data/layers.json",
        "scenariosUrl": "demo-data/scenarios.json",
    }

    layers = json.loads((site_dir / "demo-data" / "layers.json").read_text(encoding="utf-8"))
    scenarios = json.loads((site_dir / "demo-data" / "scenarios.json").read_text(encoding="utf-8"))
    assert scenarios["scene_version"] == layers["scene_version"]
    assert scenarios["health"] == {"service": "VoxAero", "status": "ok", "llm_mode": "static_preview"}

    _verify_scene_bundle(scenarios, PRESET_QUERIES)


def test_export_static_demo_bundles_every_registered_scene(exported_site):
    site_dir, stats = exported_site
    index = json.loads((site_dir / "demo-data" / "scenes.json").read_text(encoding="utf-8"))
    assert index["default_scene_id"] == "whu"
    assert [scene["id"] for scene in index["scenes"]] == ["whu", "sysu_south"]
    assert index["files"] == {
        "whu": {"layersUrl": "demo-data/layers.json", "scenariosUrl": "demo-data/scenarios.json"},
        "sysu_south": {
            "layersUrl": "demo-data/sysu_south/layers.json",
            "scenariosUrl": "demo-data/sysu_south/scenarios.json",
        },
    }
    manifest = SceneManifest.model_validate_json((SCENES_DIR / "sysu_south" / "scene.json").read_bytes())
    layers = json.loads((site_dir / index["files"]["sysu_south"]["layersUrl"]).read_text(encoding="utf-8"))
    scenarios = json.loads((site_dir / index["files"]["sysu_south"]["scenariosUrl"]).read_text(encoding="utf-8"))
    assert layers["scene_id"] == "sysu_south" and layers["scene"]["ui"]["area_label"] == "中大南校园"
    assert scenarios["scene_version"] == layers["scene_version"]
    assert stats["scenes"]["sysu_south"]["dispatches"] == len(scene_queries(manifest))
    assert all(entry["body"].get("scene_id") == "sysu_south" for entry in scenarios["dispatches"].values())
    _verify_scene_bundle(scenarios, scene_queries(manifest))


def _verify_scene_bundle(scenarios: dict, queries: tuple[str, ...]) -> None:
    dispatches = scenarios["dispatches"]
    confirmations = scenarios["confirmations"]
    segments = scenarios["segments"]

    base_segment_keys: set[str] = set()
    for query in queries:
        entry = dispatches[normalize_query(query)]
        assert entry["status_code"] == 200
        body = entry["body"]
        status = body["status"]
        if status == "planned":
            DispatchResult.model_validate(body)
            assert entry["segment_key"] in segments
            base_segment_keys.add(entry["segment_key"])
        elif status == "choose_endpoints":
            choices = SpatialChoices.model_validate(body)
            for opt in choices.options:
                conf = confirmations[f"{choices.candidate_token}::{opt.id}"]
                assert conf["status_code"] == 200
                DispatchResult.model_validate(conf["body"])
                assert conf["segment_key"] in segments
                base_segment_keys.add(conf["segment_key"])
        elif status == "needs_spatial_location":
            notice = DispatchNotice.model_validate(body)
            assert notice.clarification is not None
            for opt in notice.clarification.options:
                reply_key = f"{notice.clarification_token}::{normalize_query(opt.reply)}"
                assert reply_key in scenarios["clarifications"]
                reply_entry = scenarios["clarifications"][reply_key]
                assert reply_entry["status_code"] == 200
                reply_choices = SpatialChoices.model_validate(reply_entry["body"])
                for cand in reply_choices.options:
                    conf = confirmations[f"{reply_choices.candidate_token}::{cand.id}"]
                    assert conf["status_code"] == 200
                    DispatchResult.model_validate(conf["body"])
                    assert conf["segment_key"] in segments
                    base_segment_keys.add(conf["segment_key"])
        else:
            DispatchNotice.model_validate(body)

    for seg_key in base_segment_keys:
        checkpoints = segments[seg_key]["checkpoints"]
        assert checkpoints, f"Expected cruise checkpoints for {seg_key}"
        has_wind = False
        has_low_bat = False
        for cp in checkpoints:
            pos = cp["current_pos"]
            if "wind_gust" in cp["emergencies"]:
                has_wind = True
                wind = cp["emergencies"]["wind_gust"]
                assert wind["status_code"] == 200
                replan = ReplanResult.model_validate(wind["body"])
                first_wp = replan.waypoints[0]
                assert first_wp.lon == pytest.approx(pos["lon"], abs=1e-7)
                assert first_wp.lat == pytest.approx(pos["lat"], abs=1e-7)
                assert first_wp.alt == pytest.approx(pos["alt"], abs=1e-4)
                detour_seg = segments[wind["next_segment_key"]]
                assert any("low_battery" in dcp["emergencies"] for dcp in detour_seg["checkpoints"])
            if "low_battery" in cp["emergencies"]:
                has_low_bat = True
                low = cp["emergencies"]["low_battery"]
                assert low["status_code"] == 200
                diversion = ReplanResult.model_validate(low["body"])
                first_wp = diversion.waypoints[0]
                assert first_wp.lon == pytest.approx(pos["lon"], abs=1e-7)
                assert first_wp.lat == pytest.approx(pos["lat"], abs=1e-7)
                assert first_wp.alt == pytest.approx(pos["alt"], abs=1e-4)
                assert diversion.arrival_battery_percent is not None and diversion.arrival_battery_percent >= 2.0
        assert has_wind and has_low_bat, f"Expected both wind_gust and low_battery checkpoints on {seg_key}"
