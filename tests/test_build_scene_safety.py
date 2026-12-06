"""通用场景构建器的写入边界（G1）与源数据来源/规模边界（G2）测试，全部离线运行。"""

from __future__ import annotations

import gzip
import json
import urllib.error
from hashlib import sha256
from pathlib import Path

import pytest

from backend.config import PROJECT_DIR, SCENES_DIR
from scripts import build_scene
from scripts.build_scene import (
    CACHE_ROOT,
    HGT_SOURCE,
    OSM_SOURCE,
    OUTPUT_ROOT,
    acquire,
    bounded_gunzip,
    check_output_target,
    check_source_url,
    contained_dir,
    decode_hgt,
    publish,
    validate_osm_payload,
    verify_source,
)

SPEC = PROJECT_DIR / "scenes" / "specs" / "sysu_south.json"
OSM_OK = b'<?xml version="1.0" encoding="UTF-8"?>\n<osm version="0.6"><node id="1" lat="23.1" lon="113.3"/></osm>\n'


def small_hgt() -> bytes:
    return gzip.compress(b"\x00\x01" * (1201 * 1201))


def write_spec(tmp_path: Path, **overrides) -> Path:
    spec = json.loads(SPEC.read_text(encoding="utf-8"))
    spec.update(overrides)
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# G1 写入边界
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("relative", ["../outside", "third_party", "data/cache", "scenes/x", "third_party/../data",
                                      str(PROJECT_DIR / "third_party" / "abs")])
def test_cache_dir_must_be_strict_child_of_third_party(relative):
    with pytest.raises(ValueError):
        contained_dir(relative, CACHE_ROOT, "cache_dir")


@pytest.mark.parametrize("relative", ["scenes", "data", "scenes/../data/whu", "../scenes/x", "third_party/x"])
def test_output_must_be_strict_child_of_scenes(relative):
    with pytest.raises(ValueError):
        contained_dir(relative, OUTPUT_ROOT, "output")


def test_contained_dir_accepts_conventional_layout():
    assert contained_dir("third_party/sysu_south_sources", CACHE_ROOT, "cache_dir") == PROJECT_DIR / "third_party" / "sysu_south_sources"
    assert contained_dir("scenes/sysu_south", OUTPUT_ROOT, "output") == SCENES_DIR / "sysu_south"


def test_output_target_rejects_protected_and_foreign_directories(tmp_path: Path):
    for target in (PROJECT_DIR, PROJECT_DIR.parent, PROJECT_DIR / "data", PROJECT_DIR / "frontend" / "js",
                   PROJECT_DIR / "scenes", PROJECT_DIR / "third_party", PROJECT_DIR / ".git"):
        with pytest.raises(ValueError):
            check_output_target(target)
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "notes.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match="未识别"):
        check_output_target(foreign)
    nested = tmp_path / "nested"
    (nested / "sub").mkdir(parents=True)
    with pytest.raises(ValueError, match="未识别"):
        check_output_target(nested)
    managed = tmp_path / "managed"
    managed.mkdir()
    (managed / "scene.json").write_text("{}", encoding="utf-8")
    (managed / "ATTRIBUTION.md").write_text("x", encoding="utf-8")
    assert check_output_target(managed) == managed.resolve()
    assert check_output_target(tmp_path / "fresh") == (tmp_path / "fresh").resolve()
    # 内置示范区目录只含构建器产物，可原位重建。
    assert check_output_target(SCENES_DIR / "sysu_south")


@pytest.mark.parametrize("override", [{"output": "data/evil"}, {"output": "../evil"}, {"cache_dir": "../outside"},
                                      {"cache_dir": "scenes/sysu_south"}])
def test_build_rejects_spec_paths_before_any_io(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, override):
    monkeypatch.setattr(build_scene, "acquire", lambda *a, **kw: pytest.fail("must not touch sources"))
    with pytest.raises(ValueError):
        build_scene.build(write_spec(tmp_path, **override))


def test_build_refuses_unrecognized_cli_output_and_tile_overflow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(build_scene, "acquire", lambda *a, **kw: pytest.fail("must not touch sources"))
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / "draft.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="未识别"):
        build_scene.build(SPEC, output=foreign)
    assert (foreign / "draft.json").is_file()
    monkeypatch.setattr(build_scene, "MAX_TILES", 0)
    with pytest.raises(ValueError, match="瓦片"):
        build_scene.build(SPEC, output=tmp_path / "out")


def test_publish_swaps_whole_product_set_and_leaves_no_staging(tmp_path: Path):
    staging = tmp_path / "staging"
    staging.mkdir()
    (staging / "scene.json").write_text("new", encoding="utf-8")
    target = tmp_path / "scenes" / "demo"
    target.mkdir(parents=True)
    (target / "scene.json").write_text("old", encoding="utf-8")
    (target / "terrain.json").write_text("stale", encoding="utf-8")
    publish(staging, target)
    assert sorted(path.name for path in target.iterdir()) == ["scene.json"]
    assert (target / "scene.json").read_text(encoding="utf-8") == "new"
    assert [path.name for path in target.parent.iterdir()] == ["demo"]


def test_registry_ignores_dot_prefixed_staging_directories(tmp_path: Path):
    from backend.config import LLMSettings
    from backend.core.scene_registry import SceneRegistry

    scenes = tmp_path / "scenes"
    staging = scenes / ".sysu_south.incoming-abc"
    staging.mkdir(parents=True)
    (staging / "scene.json").write_bytes((SCENES_DIR / "sysu_south" / "scene.json").read_bytes())
    registry = SceneRegistry(PROJECT_DIR / "data", LLMSettings(), scenes_dir=scenes)
    assert registry.scene_ids == (registry.default_scene_id,)


# ---------------------------------------------------------------------------
# G2 来源与规模边界
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", ["http://api.openstreetmap.org/api/0.6/map", "https://example.com/x.hgt.gz",
                                 "https://s3.amazonaws.com:8443/x", "https://user@s3.amazonaws.com/x",
                                 "file:///etc/passwd"])
def test_source_url_must_be_fixed_https_host(url):
    with pytest.raises(ValueError):
        check_source_url(url)


def test_source_templates_pass_and_redirects_are_refused():
    check_source_url(build_scene.SKADI_URL.format(folder="N23", name="N23E113"))
    check_source_url(build_scene.OSM_MAP_URL.format(w=113.29, s=23.09, e=113.30, n=23.10))
    handler = build_scene._RefuseRedirect()
    request = build_scene.urllib.request.Request("https://s3.amazonaws.com/x")
    with pytest.raises(urllib.error.HTTPError, match="拒绝重定向"):
        handler.redirect_request(request, None, 302, "Found", {}, "https://evil.example/x")


def test_hgt_decompression_and_shape_are_bounded():
    assert decode_hgt(small_hgt()).shape == (1201, 1201)
    bomb = gzip.compress(bytes(build_scene.MAX_HGT_RAW_BYTES + 4096))
    with pytest.raises(ValueError, match="上限"):
        bounded_gunzip(bomb, build_scene.MAX_HGT_RAW_BYTES)
    with pytest.raises(ValueError, match="上限"):
        decode_hgt(bomb)
    with pytest.raises(ValueError, match="1201"):
        decode_hgt(gzip.compress(b"\x00" * 1000))
    with pytest.raises(ValueError, match="不完整"):
        decode_hgt(small_hgt()[:-64])


def test_osm_payload_is_validated_before_parsing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    validate_osm_payload(OSM_OK)
    for payload in (b'<?xml version="1.0"?><!DOCTYPE osm [<!ENTITY a "x">]><osm>&a;</osm>',
                    b"<html><body>rate limited</body></html>", b"not xml"):
        with pytest.raises(ValueError):
            validate_osm_payload(payload)
    monkeypatch.setattr(build_scene, "MAX_OSM_BYTES", 16)
    with pytest.raises(ValueError, match="上限"):
        validate_osm_payload(OSM_OK)
    path = tmp_path / "map.osm"
    path.write_bytes(OSM_OK)
    with pytest.raises(ValueError, match="上限"):
        build_scene.OsmMap(path)


def test_acquire_validates_then_atomically_caches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    hgt = small_hgt()
    path = tmp_path / "N23E113.hgt.gz"
    with pytest.raises(FileNotFoundError):
        acquire("https://s3.amazonaws.com/x", path, HGT_SOURCE, {}, allow_download=False)

    monkeypatch.setattr(build_scene, "download", lambda url, limit: b"<html>error</html>")
    with pytest.raises(ValueError):
        acquire("https://s3.amazonaws.com/x", path, HGT_SOURCE, {}, allow_download=True)
    assert not path.exists() and not list(tmp_path.iterdir())

    monkeypatch.setattr(build_scene, "download", lambda url, limit: hgt)
    with pytest.raises(ValueError, match="SHA-256"):
        acquire("https://s3.amazonaws.com/x", path, HGT_SOURCE, {path.name: "0" * 64}, allow_download=True)
    assert not path.exists()

    pinned = {path.name: sha256(hgt).hexdigest()}
    assert acquire("https://s3.amazonaws.com/x", path, HGT_SOURCE, pinned, allow_download=True) == hgt
    assert sorted(p.name for p in tmp_path.iterdir()) == [path.name]
    # 已缓存文件每次读取同样复核摘要，被篡改的缓存不会进入构建。
    path.write_bytes(small_hgt()[:-64])
    with pytest.raises(ValueError):
        acquire("https://s3.amazonaws.com/x", path, HGT_SOURCE, pinned, allow_download=False)


def test_verify_source_enforces_kind_limit_and_spec_pins_builtin_tile():
    with pytest.raises(ValueError, match="上限"):
        verify_source(b"x" * (OSM_SOURCE.limit + 1), OSM_SOURCE, "map.osm", {})
    spec = json.loads(SPEC.read_text(encoding="utf-8"))
    attribution = (SCENES_DIR / "sysu_south" / "ATTRIBUTION.md").read_text(encoding="utf-8")
    for name, digest in spec["source_sha256"].items():
        assert name.endswith(".hgt.gz")
        assert f"{name} | `{digest}`" in attribution


# ---------------------------------------------------------------------------
# S1 选址对照可追溯
# ---------------------------------------------------------------------------


def test_campus_survey_counts_and_selection_record(tmp_path: Path):
    from scripts.survey_campus import survey

    extract = tmp_path / "campus.osm"
    extract.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<osm version="0.6"><bounds minlat="0" minlon="0" maxlat="1" maxlon="1"/>'
        '<node id="1" lat="0.1" lon="0.1"/><node id="2" lat="0.1" lon="0.2"/><node id="3" lat="0.2" lon="0.2"/>'
        '<node id="4" lat="0.9" lon="0.9"><tag k="name" v="远处地标"/></node>'
        '<node id="5" lat="0.15" lon="0.15"><tag k="name" v="图书馆"/></node>'
        '<way id="10"><nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="1"/><tag k="building" v="yes"/>'
        '<tag k="building:levels" v="4"/></way>'
        '<way id="11"><nd ref="1"/><nd ref="2"/><nd ref="3"/><nd ref="1"/><tag k="highway" v="path"/></way>'
        '<relation id="20"><member type="way" ref="11" role="outer"/><tag k="type" v="multipolygon"/>'
        '<tag k="building" v="university"/></relation></osm>\n',
        encoding="utf-8",
    )
    full = survey(extract)
    assert (full["buildings"], full["buildings_with_height"], full["named_nodes"]) == (2, 1, 2)
    assert full["bbox"] == [0.0, 0.0, 1.0, 1.0]
    crop = survey(extract, (0.0, 0.0, 0.5, 0.5))
    assert (crop["buildings"], crop["named_nodes"]) == (2, 1)

    record = json.loads((PROJECT_DIR / "scenes" / "specs" / "sysu_selection.json").read_text(encoding="utf-8"))
    spec = json.loads(SPEC.read_text(encoding="utf-8"))["scene"]["bounds"]
    assert record["chosen"]["scene_bbox"] == [spec["min_lon"], spec["min_lat"], spec["max_lon"], spec["max_lat"]]
    for candidate in record["candidates"]:
        assert len(candidate["sha256"]) == 64 and len(candidate["extract_bbox"]) == 4
        assert {"buildings", "buildings_with_height", "named_nodes"} <= candidate.keys()
    readme = (PROJECT_DIR / "data" / "README.md").read_text(encoding="utf-8")
    gz, zh = record["candidates"]
    assert f"{gz['buildings']} 栋（含高度/楼层 {gz['buildings_with_height']} 栋）" in readme
    assert f"{zh['buildings']} 栋（{zh['buildings_with_height']} 栋）" in readme
