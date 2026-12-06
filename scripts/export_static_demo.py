"""Export deterministic zero-backend static 3D preview assets and precomputed scenarios."""

from __future__ import annotations

import argparse
import json
import re
import shutil
from dataclasses import dataclass
from math import atan2, cos, dist, floor, hypot, radians, sin, sqrt
from pathlib import Path
from time import perf_counter

from fastapi.testclient import TestClient

from backend.config import DATA_DIR, FRONTEND_DIR, LLMSettings, PROJECT_DIR
from backend.main import create_app

WGS84_A = 6378137.0
WGS84_F = 1.0 / 298.257223563
WGS84_B = WGS84_A * (1.0 - WGS84_F)
WGS84_E2 = WGS84_F * (2.0 - WGS84_F)
WGS84_EP2 = (WGS84_A * WGS84_A - WGS84_B * WGS84_B) / (WGS84_B * WGS84_B)

SPEED_MPS = {"delivery": 12.0, "inspection": 15.0}
CLIMB_SPEED_MPS = 3.0
HAZARD_AHEAD_CANDIDATES = (7.0, 9.0, 5.0, 12.0, 15.0, 4.0, 3.0, 2.5, 18.0, 23.0)
TRAILING_PUNCTUATION = re.compile(r"[。.！!？?\s]+$")

PRESET_QUERIES = (
    "中午高峰配送：将餐食从信息学部食堂送至测国重楼顶，避开图书馆静谧区",
    "夜间高空安防巡检：从信息学部起飞，沿 60–90m 巡检层前往图书馆西侧巡检点",
    "应急航线演示：从 VP02 沿 60–90m 巡检层前往 VP03",
    "从星空广场起飞，依次途经星湖、星湖南路，最后到信息学部操场巡检，比较多条航线。",
    "从信息学部附近找一个可起飞的地面点，去图书馆西侧巡检，绕开静谧区。",
    "从珞瑜门到青年宿舍楼",
    "核验图书馆静谧区是否禁飞",
)


def normalize_query(query: str) -> str:
    return TRAILING_PUNCTUATION.sub("", query.strip())


def from_degrees(lon_deg: float, lat_deg: float, alt_m: float = 0.0) -> tuple[float, float, float]:
    lon = radians(lon_deg)
    lat = radians(lat_deg)
    sin_lat, cos_lat = sin(lat), cos(lat)
    radius = WGS84_A / sqrt(1.0 - WGS84_E2 * sin_lat * sin_lat)
    return (
        (radius + alt_m) * cos_lat * cos(lon),
        (radius + alt_m) * cos_lat * sin(lon),
        (radius * (1.0 - WGS84_E2) + alt_m) * sin_lat,
    )


def to_geographic(point: tuple[float, float, float]) -> dict[str, float]:
    x, y, z = point
    p = hypot(x, y)
    theta = atan2(z * WGS84_A, p * WGS84_B)
    lat = atan2(
        z + WGS84_EP2 * WGS84_B * (sin(theta) ** 3),
        p - WGS84_E2 * WGS84_A * (cos(theta) ** 3),
    )
    for _ in range(2):
        sin_lat = sin(lat)
        radius = WGS84_A / sqrt(1.0 - WGS84_E2 * sin_lat * sin_lat)
        lat = atan2(z + WGS84_E2 * radius * sin_lat, p)
    sin_lat = sin(lat)
    radius = WGS84_A / sqrt(1.0 - WGS84_E2 * sin_lat * sin_lat)
    alt = p / cos(lat) - radius
    lon = atan2(y, x)
    return {
        "lon": lon * 180.0 / 3.141592653589793,
        "lat": lat * 180.0 / 3.141592653589793,
        "alt": max(0.0, alt),
    }


def horizontal_gap(a: dict[str, float], b: dict[str, float]) -> float:
    return dist(from_degrees(a["lon"], a["lat"], 0.0), from_degrees(b["lon"], b["lat"], 0.0))


@dataclass(frozen=True)
class SimLeg:
    start: float
    end: float
    horizontal: float
    dz: float
    energy: float
    energy_before: float
    waypoint_index: int
    phase: str
    p0: tuple[float, float, float]
    p1: tuple[float, float, float]


class SimTrack:
    """Mirror frontend/js/drone_sim.js ECEF linear trajectory and battery drain."""

    def __init__(self, waypoints: list[dict], corridor: str, battery_model: dict[str, float]) -> None:
        self.waypoints = waypoints
        self.corridor = corridor
        self.origin = {k: float(waypoints[0][k]) for k in ("lon", "lat", "alt")}
        self.target = {k: float(waypoints[-1][k]) for k in ("lon", "lat", "alt")}
        points = [from_degrees(wp["lon"], wp["lat"], wp["alt"]) for wp in waypoints]
        legs: list[SimLeg] = []
        duration = 0.0
        used_battery = 0.0
        for index in range(1, len(waypoints)):
            horizontal = horizontal_gap(waypoints[index - 1], waypoints[index])
            dz = float(waypoints[index]["alt"]) - float(waypoints[index - 1]["alt"])
            seconds = max(horizontal / SPEED_MPS[corridor], abs(dz) / CLIMB_SPEED_MPS)
            if seconds == 0.0:
                continue
            energy = (
                seconds * float(battery_model["per_second"])
                + max(dz, 0.0) * float(battery_model["per_climb_m"])
            )
            legs.append(
                SimLeg(
                    start=duration,
                    end=duration + seconds,
                    horizontal=horizontal,
                    dz=dz,
                    energy=energy,
                    energy_before=used_battery,
                    waypoint_index=index,
                    phase=waypoints[index]["phase"],
                    p0=points[index - 1],
                    p1=points[index],
                )
            )
            duration += seconds
            used_battery += energy
        self.legs = tuple(legs)
        self.duration = duration
        self.used_battery = used_battery

    def at_cartesian(self, elapsed: float) -> tuple[float, float, float]:
        if elapsed <= 0.0:
            return self.legs[0].p0
        if elapsed >= self.duration:
            return self.legs[-1].p1
        for leg in self.legs:
            if elapsed < leg.end:
                ratio = (elapsed - leg.start) / (leg.end - leg.start)
                return tuple(a + (b - a) * ratio for a, b in zip(leg.p0, leg.p1, strict=True))
        return self.legs[-1].p1

    def at_geographic(self, elapsed: float) -> dict[str, float]:
        if elapsed <= 0.0:
            return dict(self.origin)
        if elapsed >= self.duration:
            return dict(self.target)
        return to_geographic(self.at_cartesian(elapsed))

    def energy_at(self, elapsed: float) -> float:
        for leg in self.legs:
            if elapsed < leg.end:
                ratio = max(0.0, elapsed - leg.start) / (leg.end - leg.start)
                return leg.energy_before + leg.energy * ratio
        return self.used_battery

    def is_cruise_at(self, timestamp: float) -> bool:
        return any(leg.phase == "cruise" and leg.start <= timestamp < leg.end for leg in self.legs)

    def candidate_hazards(
        self,
        elapsed: float,
        active_hazards: tuple[dict, ...] = (),
        protected_points: list[dict] | None = None,
    ) -> list[dict[str, float]]:
        current = self.at_geographic(elapsed)
        protected = protected_points or []
        candidates: list[dict[str, float]] = []
        for ahead in HAZARD_AHEAD_CANDIDATES:
            probe_time = elapsed + ahead
            if not self.is_cruise_at(probe_time):
                continue
            center = self.at_geographic(probe_time)
            margin = min(horizontal_gap(center, current), horizontal_gap(center, self.target))
            radius = min(28, floor(margin * 0.42))
            if radius < 14:
                continue
            if any(horizontal_gap(center, pt) < radius + 18 for pt in protected):
                continue
            if any(
                horizontal_gap(center, {"lon": hz["center_lon"], "lat": hz["center_lat"]})
                < hz["radius_m"] + radius + 9
                for hz in active_hazards
            ):
                continue
            candidates.append(
                {
                    "center_lon": center["lon"],
                    "center_lat": center["lat"],
                    "radius_m": float(radius),
                    "min_alt": 0.0,
                    "max_alt": 100.0,
                }
            )
        return candidates


def _sample_cruise_timestamps(track: SimTrack, *, step_s: float, max_count: int) -> list[float]:
    cruise_legs = [leg for leg in track.legs if leg.phase == "cruise" and leg.horizontal > 1.0]
    if not cruise_legs:
        return []
    first_start = cruise_legs[0].start
    last_end = cruise_legs[-1].end
    usable_end = last_end - 2.0
    if usable_end <= first_start + 1.0:
        mid = (first_start + last_end) / 2.0
        return [round(mid, 3)] if track.is_cruise_at(mid) else []

    raw_times: list[float] = []
    early = first_start + 0.5
    director_anchor = first_start + 3.4
    for anchor in (early, director_anchor):
        if anchor <= usable_end and any(
            leg.phase == "cruise" and leg.horizontal > 1.0 and leg.start + 0.3 <= anchor <= leg.end - 0.5
            for leg in cruise_legs
        ):
            raw_times.append(round(anchor, 3))

    cursor = director_anchor + step_s
    while cursor <= usable_end:
        if any(
            leg.phase == "cruise" and leg.horizontal > 1.0 and leg.start + 0.3 <= cursor <= leg.end - 0.5
            for leg in cruise_legs
        ):
            raw_times.append(round(cursor, 3))
        cursor += step_s

    deduped = sorted(set(raw_times))
    if len(deduped) <= max_count:
        return deduped
    indices = {0, len(deduped) - 1}
    if len(deduped) > 1 and abs(deduped[1] - round(director_anchor, 3)) < 1e-6:
        indices.add(1)
    remaining_slots = max_count - len(indices)
    if remaining_slots > 0:
        pool = [idx for idx in range(len(deduped)) if idx not in indices]
        for k in range(remaining_slots):
            pick = pool[floor(k * len(pool) / remaining_slots)]
            indices.add(pick)
    return [deduped[idx] for idx in sorted(indices)]


class ScenarioExporter:
    def __init__(self, client: TestClient, layers: dict) -> None:
        self.client = client
        self.layers = layers
        self.scene_version: str = layers["scene_version"]
        self.battery_model: dict[str, float] = layers["battery_model"]
        self.segment_counter = 0
        self.segments: dict[str, dict] = {}
        self.restarts: dict[str, dict] = {}

    def _next_segment_key(self) -> str:
        self.segment_counter += 1
        return f"seg-{self.segment_counter:03d}"

    def _fresh_mission_token(self, base_token: str | None, prior_hazards: tuple[dict, ...] = ()) -> str | None:
        if not base_token:
            return None
        spatial = self.client.app.state.agent.spatial
        cloned = spatial.restart(base_token)
        if cloned is None:
            raise RuntimeError(f"Mission token {base_token} expired during static export")
        from backend.schemas import DynamicHazard

        for hazard in prior_hazards:
            spatial.remember_hazard(cloned, DynamicHazard.model_validate(hazard))
        return cloned

    def build_route_segment(
        self,
        *,
        waypoints: list[dict],
        corridor: str,
        target_id: str,
        base_mission_token: str | None,
        avoid_zone_ids: list[str],
        cruise_limits: dict | None,
        route_visits: list[dict],
        initial_battery: float = 100.0,
        active_hazards: tuple[dict, ...] = (),
        include_wind_gust: bool = True,
        max_checkpoints: int = 7,
    ) -> str:
        segment_key = self._next_segment_key()
        if base_mission_token:
            self.restarts[base_mission_token] = {
                "status_code": 200,
                "body": {"mission_token": base_mission_token},
            }
        track = SimTrack(waypoints, corridor, self.battery_model)
        visit_schedule: list[dict] = []
        for visit in route_visits:
            leg = next((item for item in track.legs if item.waypoint_index == visit["waypoint_index"]), None)
            if leg is not None:
                wp = waypoints[visit["waypoint_index"]]
                visit_schedule.append(
                    {
                        "second": leg.end,
                        "lon": float(wp["lon"]),
                        "lat": float(wp["lat"]),
                        "alt": float(wp["alt"]),
                    }
                )

        timestamps = _sample_cruise_timestamps(
            track,
            step_s=4.5 if include_wind_gust else 6.0,
            max_count=max_checkpoints,
        )
        checkpoints: list[dict] = []
        for idx, elapsed_s in enumerate(timestamps):
            current_pos = track.at_geographic(elapsed_s)
            if current_pos["alt"] < 30.0:
                continue
            battery_here = round(max(0.0, initial_battery - track.energy_at(elapsed_s)), 4)
            completed_visits = sum(1 for item in visit_schedule if item["second"] <= elapsed_s)
            remaining_points = [item for item in visit_schedule if item["second"] > elapsed_s]
            emergencies: dict[str, dict] = {}

            if include_wind_gust:
                for hazard in track.candidate_hazards(elapsed_s, active_hazards, remaining_points):
                    isolated_token = self._fresh_mission_token(base_mission_token, active_hazards)
                    wind_payload = {
                        "current_pos": current_pos,
                        "scene_version": self.scene_version,
                        "target_id": target_id,
                        "mission_token": isolated_token,
                        "mission_type": corridor,
                        "emergency_type": "wind_gust",
                        "battery_percent": battery_here,
                        "dynamic_hazard": hazard,
                        "active_hazards": list(active_hazards),
                        "avoid_zone_ids": avoid_zone_ids,
                        "cruise_limits": cruise_limits,
                        "completed_visits": completed_visits,
                    }
                    wind_resp = self.client.post("/api/agent/replan", json=wind_payload)
                    if wind_resp.status_code == 200:
                        wind_body = wind_resp.json()
                        next_seg = self.build_route_segment(
                            waypoints=wind_body["waypoints"],
                            corridor=wind_body["corridor"],
                            target_id=wind_body["target_id"],
                            base_mission_token=base_mission_token,
                            avoid_zone_ids=avoid_zone_ids,
                            cruise_limits=cruise_limits,
                            route_visits=wind_body.get("route_visits", []),
                            initial_battery=battery_here,
                            active_hazards=(*active_hazards, hazard),
                            include_wind_gust=False,
                            max_checkpoints=3,
                        )
                        emergencies["wind_gust"] = {
                            "dynamic_hazard": hazard,
                            "status_code": wind_resp.status_code,
                            "body": wind_body,
                            "next_segment_key": next_seg,
                        }
                        break

            low_battery_value = round(min(battery_here, 14.0), 4)
            isolated_low_token = self._fresh_mission_token(base_mission_token, active_hazards)
            low_payload = {
                "current_pos": current_pos,
                "scene_version": self.scene_version,
                "target_id": target_id,
                "mission_token": isolated_low_token,
                "mission_type": corridor,
                "emergency_type": "low_battery",
                "battery_percent": low_battery_value,
                "active_hazards": list(active_hazards),
                "avoid_zone_ids": avoid_zone_ids,
                "cruise_limits": cruise_limits,
                "completed_visits": completed_visits,
            }
            low_resp = self.client.post("/api/agent/replan", json=low_payload)
            if low_resp.status_code == 200:
                emergencies["low_battery"] = {
                    "battery_percent": low_battery_value,
                    "status_code": low_resp.status_code,
                    "body": low_resp.json(),
                    "next_segment_key": None,
                }

            if emergencies:
                checkpoints.append(
                    {
                        "id": f"{segment_key}-cp{idx + 1:02d}",
                        "elapsed_s": elapsed_s,
                        "current_pos": current_pos,
                        "battery_at_checkpoint": battery_here,
                        "completed_visits": completed_visits,
                        "emergencies": emergencies,
                    }
                )

        self.segments[segment_key] = {
            "mission_token": base_mission_token,
            "corridor": corridor,
            "checkpoints": checkpoints,
        }
        return segment_key

    def register_planned_result(self, body: dict) -> str:
        intent = body["intent"]
        constraints = intent.get("constraints") or {}
        return self.build_route_segment(
            waypoints=body["waypoints"],
            corridor=body["corridor"],
            target_id=intent["end_id"],
            base_mission_token=body.get("mission_token"),
            avoid_zone_ids=list(intent.get("avoid_zone_ids") or ()),
            cruise_limits=constraints.get("cruise"),
            route_visits=body.get("route_visits") or [],
        )


def export_snapshots(scene_directory: Path | None = None) -> tuple[dict, dict]:
    app = create_app(LLMSettings(), directory=scene_directory)
    with TestClient(app) as client:
        layers_resp = client.get("/api/layers/all")
        if layers_resp.status_code != 200:
            raise RuntimeError(f"GET /api/layers/all failed with {layers_resp.status_code}")
        layers = layers_resp.json()
        scene_version = layers["scene_version"]
        exporter = ScenarioExporter(client, layers)

        dispatches: dict[str, dict] = {}
        clarifications: dict[str, dict] = {}
        confirmations: dict[str, dict] = {}

        def export_choices(choices_body: dict) -> None:
            candidate_token = choices_body["candidate_token"]
            for option in choices_body["options"]:
                option_id = option["id"]
                conf_resp = client.post(
                    "/api/agent/confirm-candidate",
                    json={
                        "candidate_token": candidate_token,
                        "option_id": option_id,
                        "scene_version": scene_version,
                    },
                )
                conf_body = conf_resp.json()
                seg_key = (
                    exporter.register_planned_result(conf_body)
                    if conf_resp.status_code == 200 and conf_body.get("status") == "planned"
                    else None
                )
                confirmations[f"{candidate_token}::{option_id}"] = {
                    "status_code": conf_resp.status_code,
                    "segment_key": seg_key,
                    "body": conf_body,
                }

        for query in PRESET_QUERIES:
            resp = client.post(
                "/api/agent/dispatch",
                json={"query": query, "scene_version": scene_version},
            )
            body = resp.json()
            seg_key = None
            status = body.get("status")

            if resp.status_code == 200 and status == "planned":
                seg_key = exporter.register_planned_result(body)
            elif resp.status_code == 200 and status == "choose_endpoints":
                export_choices(body)
            elif body.get("clarification") and body.get("clarification_token"):
                canonical_token = body["clarification_token"]
                options = body["clarification"].get("options") or []
                for idx, option in enumerate(options):
                    reply_text = option["reply"]
                    if idx == 0:
                        turn_token = canonical_token
                    else:
                        fresh = client.post(
                            "/api/agent/dispatch",
                            json={"query": query, "scene_version": scene_version},
                        ).json()
                        turn_token = fresh["clarification_token"]
                    reply_resp = client.post(
                        "/api/agent/dispatch",
                        json={
                            "query": reply_text,
                            "clarification_token": turn_token,
                            "scene_version": scene_version,
                        },
                    )
                    reply_body = reply_resp.json()
                    reply_seg = None
                    if reply_resp.status_code == 200 and reply_body.get("status") == "planned":
                        reply_seg = exporter.register_planned_result(reply_body)
                    elif reply_resp.status_code == 200 and reply_body.get("status") == "choose_endpoints":
                        export_choices(reply_body)
                    clarifications[f"{canonical_token}::{normalize_query(reply_text)}"] = {
                        "status_code": reply_resp.status_code,
                        "segment_key": reply_seg,
                        "body": reply_body,
                    }

            dispatches[normalize_query(query)] = {
                "status_code": resp.status_code,
                "segment_key": seg_key,
                "body": body,
            }

        scenarios = {
            "schema_version": 1,
            "scene_version": scene_version,
            "health": {
                "service": "VoxAero",
                "status": "ok",
                "llm_mode": "static_preview",
            },
            "dispatches": dispatches,
            "clarifications": clarifications,
            "confirmations": confirmations,
            "segments": exporter.segments,
            "restarts": exporter.restarts,
        }
        return layers, scenarios


PROTECTED_REPO_DIRS = (
    "frontend",
    "backend",
    "data",
    "scripts",
    "tests",
    "docs",
    "third_party",
    ".git",
    ".github",
)


def validate_output_dir(site_dir: Path) -> Path:
    resolved = site_dir.resolve()
    if resolved == resolved.parent:
        raise ValueError(f"Refusing unsafe filesystem root output directory: {resolved}")

    cwd = Path.cwd().resolve()
    if resolved == cwd:
        raise ValueError(f"Refusing unsafe current working directory output path: {resolved}")

    home = Path.home().resolve()
    if home.is_relative_to(resolved):
        raise ValueError(f"Refusing unsafe user home or ancestor directory: {resolved}")

    project_root = PROJECT_DIR.resolve()
    if project_root.is_relative_to(resolved):
        raise ValueError(f"Refusing unsafe project root or ancestor directory: {resolved}")

    for name in PROTECTED_REPO_DIRS:
        protected = (project_root / name).resolve()
        if resolved.is_relative_to(protected):
            raise ValueError(f"Refusing protected repository directory: {resolved}")

    return resolved


def build_static_site(site_dir: Path, *, scene_directory: Path | None = None) -> dict[str, int]:
    resolved_site_dir = validate_output_dir(site_dir)
    layers, scenarios = export_snapshots(scene_directory=scene_directory)
    if resolved_site_dir.exists():
        shutil.rmtree(resolved_site_dir)
    shutil.copytree(
        FRONTEND_DIR,
        resolved_site_dir,
        ignore=shutil.ignore_patterns("demo-data", "runtime-config.json", "__pycache__", ".DS_Store"),
    )
    shutil.copy2(PROJECT_DIR / "LICENSE", resolved_site_dir / "LICENSE")
    demo_dir = resolved_site_dir / "demo-data"
    demo_dir.mkdir(parents=True, exist_ok=True)
    layers_path = demo_dir / "layers.json"
    scenarios_path = demo_dir / "scenarios.json"
    runtime_path = resolved_site_dir / "runtime-config.json"

    layers_path.write_text(json.dumps(layers, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    scenarios_path.write_text(json.dumps(scenarios, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    runtime_path.write_text(
        json.dumps(
            {
                "mode": "static_preview",
                "layersUrl": "demo-data/layers.json",
                "scenariosUrl": "demo-data/scenarios.json",
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (resolved_site_dir / ".nojekyll").write_text("", encoding="utf-8")
    checkpoint_count = sum(len(seg["checkpoints"]) for seg in scenarios["segments"].values())
    return {
        "dispatches": len(scenarios["dispatches"]),
        "clarifications": len(scenarios["clarifications"]),
        "confirmations": len(scenarios["confirmations"]),
        "segments": len(scenarios["segments"]),
        "checkpoints": checkpoint_count,
        "layers_bytes": layers_path.stat().st_size,
        "scenarios_bytes": scenarios_path.stat().st_size,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--site-dir",
        type=Path,
        default=PROJECT_DIR / "dist" / "VoxAero",
        help="Target directory for the assembled static preview site (default: dist/VoxAero)",
    )
    parser.add_argument(
        "--scene-dir",
        type=Path,
        default=None,
        help="Optional scene directory override (defaults to data/ WHU real scene)",
    )
    args = parser.parse_args()
    started = perf_counter()
    stats = build_static_site(args.site_dir, scene_directory=args.scene_dir or DATA_DIR)
    elapsed = perf_counter() - started
    print(
        f"Static preview exported to {args.site_dir} in {elapsed:.2f}s · "
        f"{stats['dispatches']} dispatches, {stats['clarifications']} clarifications, "
        f"{stats['confirmations']} confirmations, {stats['segments']} segments, "
        f"{stats['checkpoints']} checkpoints "
        f"(layers={stats['layers_bytes'] // 1024} KB, scenarios={stats['scenarios_bytes'] // 1024} KB)"
    )


if __name__ == "__main__":
    main()
