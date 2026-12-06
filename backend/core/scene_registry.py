"""多区域场景注册表：每个场景独立持有空域、调度智能体、会话存储与场景版本，无全局可变状态竞争。"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from threading import Lock

from openai import OpenAI

from backend.config import AIRSPACE_LAYERS, BATTERY_PERCENT_PER_CLIMB_M, BATTERY_PERCENT_PER_SECOND, LLMSettings
from backend.core.agent import DispatchAgent
from backend.core.airspace import Airspace
from backend.schemas import SceneFeatureCounts, SceneListResponse, SceneManifest, SceneSummary

MANIFEST_FILENAME = "scene.json"


class UnknownSceneError(KeyError):
    """请求了未注册的场景标识。"""


@dataclass(frozen=True)
class SceneRuntime:
    scene_id: str
    directory: Path
    airspace: Airspace
    agent: DispatchAgent

    @property
    def manifest(self) -> SceneManifest:
        return self.airspace.manifest

    @property
    def scene_version(self) -> str:
        return self.airspace.scene_version

    def summary(self) -> SceneSummary:
        geojson = self.airspace.geojson
        manifest = self.manifest

        def count(key: str) -> int:
            return len(geojson.get(key, {}).get("features", []))

        return SceneSummary(
            id=self.scene_id,
            name=manifest.name,
            short_name=manifest.short_name,
            bounds=manifest.bounds.as_tuple,
            origin=(manifest.origin.lon, manifest.origin.lat),
            ceiling_m=manifest.ceiling_m,
            grid=manifest.grid,
            scene_version=self.scene_version,
            stats=SceneFeatureCounts(
                buildings=count("buildings"),
                vertiports=count("vertiports"),
                nofly_zones=count("nofly_zones"),
                roads=count("roads"),
                places=count("places"),
                has_terrain="terrain" in geojson,
            ),
            ui=manifest.ui,
        )

    def layers_payload(self) -> dict:
        """在保持 v1.0.0 字段完全兼容的基础上附带当前场景元数据。"""
        manifest = self.manifest
        return {
            **self.airspace.geojson,
            "airspace_layers": [asdict(layer) for layer in AIRSPACE_LAYERS],
            "bounds": manifest.bounds.as_tuple,
            "origin": (manifest.origin.lon, manifest.origin.lat),
            "battery_model": {
                "per_second": BATTERY_PERCENT_PER_SECOND,
                "per_climb_m": BATTERY_PERCENT_PER_CLIMB_M,
            },
            "scene_id": self.scene_id,
            "scene": self.summary().model_dump(mode="json"),
            "scene_version": self.scene_version,
        }


class SceneRegistry:
    """管理默认场景与 scenes/*/ 扩展示范区；场景按需懒加载并逐场景加锁构建。"""

    def __init__(
        self,
        default_directory: Path,
        settings: LLMSettings,
        llm_client: OpenAI | None = None,
        scenes_dir: Path | None = None,
    ) -> None:
        self.settings = settings
        self.llm_client = llm_client
        self._lock = Lock()
        self._runtimes: dict[str, SceneRuntime] = {}
        default = self._build(Path(default_directory))
        self.default_scene_id = default.scene_id
        self._runtimes[default.scene_id] = default
        self._directories: dict[str, Path] = {default.scene_id: default.directory}
        if scenes_dir is not None and Path(scenes_dir).is_dir():
            for child in sorted(Path(scenes_dir).iterdir()):
                manifest_path = child / MANIFEST_FILENAME
                # 点号开头目录为构建器原子发布用的暂存/备份目录，不注册为示范区。
                if child.name.startswith(".") or not child.is_dir() or not manifest_path.is_file():
                    continue
                manifest = SceneManifest.model_validate_json(manifest_path.read_bytes())
                # 与默认场景或先注册场景同名时保留先注册者，避免标识冲突。
                self._directories.setdefault(manifest.id, child)

    def _build(self, directory: Path) -> SceneRuntime:
        airspace = Airspace.from_directory(directory)
        agent = DispatchAgent(airspace, self.settings, self.llm_client)
        return SceneRuntime(airspace.manifest.id, directory, airspace, agent)

    @property
    def scene_ids(self) -> tuple[str, ...]:
        return tuple(self._directories)

    def has(self, scene_id: str) -> bool:
        return scene_id in self._directories

    def get(self, scene_id: str | None = None) -> SceneRuntime:
        key = self.default_scene_id if scene_id is None else scene_id
        if key not in self._directories:
            raise UnknownSceneError(key)
        runtime = self._runtimes.get(key)
        if runtime is not None:
            return runtime
        with self._lock:
            runtime = self._runtimes.get(key)
            if runtime is None:
                runtime = self._build(self._directories[key])
                if runtime.scene_id != key:
                    raise ValueError(f"场景目录 {self._directories[key]} 的清单标识与注册标识不一致")
                self._runtimes[key] = runtime
        return runtime

    def listing(self) -> SceneListResponse:
        return SceneListResponse(
            default_scene_id=self.default_scene_id,
            scenes=[self.get(scene_id).summary() for scene_id in self.scene_ids],
        )
