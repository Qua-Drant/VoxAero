"""低空空域分层、能耗模型与运行时环境配置。"""

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import dotenv_values

from backend.schemas import LLMMode, MissionType, SceneManifest

PROJECT_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_DIR / "data"
SCENES_DIR = PROJECT_DIR / "scenes"
FRONTEND_DIR = PROJECT_DIR / "frontend"

HORIZONTAL_RESOLUTION_M = 18.0
VERTICAL_RESOLUTION_M = 10.0
CEILING_M = 100.0
BUILDING_BUFFER_M = 5.0
CLEARANCE_COST_FACTOR = 0.25
LAYER_DEVIATION_COST_FACTOR = 0.06
SMOOTH_CLEARANCE_M = 8.0
CORNER_CHAMFER_M = 12.0
BATTERY_PERCENT_PER_SECOND = 0.10
BATTERY_PERCENT_PER_CLIMB_M = 0.02
BATTERY_RESERVE_PERCENT = 2.0


def load_default_manifest() -> SceneManifest | None:
    """从默认场景目录加载 scene.json，供向后兼容边界常量读取。"""
    manifest_path = DATA_DIR / "scene.json"
    if not manifest_path.is_file():
        return None
    return SceneManifest.model_validate_json(manifest_path.read_bytes())


_DEFAULT_MANIFEST = load_default_manifest()
STUDY_BOUNDS: tuple[float, float, float, float] = (
    _DEFAULT_MANIFEST.bounds.as_tuple if _DEFAULT_MANIFEST else (0.0, 0.0, 0.01, 0.01)
)
ORIGIN_LON_LAT: tuple[float, float] = (
    (_DEFAULT_MANIFEST.origin.lon, _DEFAULT_MANIFEST.origin.lat) if _DEFAULT_MANIFEST else (0.005, 0.005)
)


@dataclass(frozen=True)
class AirspaceLayer:
    id: str
    name: str
    min_alt: float
    max_alt: float

    @property
    def midpoint(self) -> float:
        return (self.min_alt + self.max_alt) / 2


GROUND_LAYER = AirspaceLayer("ground", "地面干扰与树冠缓冲区", 0.0, 30.0)
DELIVERY_LAYER = AirspaceLayer("delivery", "物流配送主航道层", 30.0, 60.0)
INSPECTION_LAYER = AirspaceLayer("inspection", "安防巡检与高速通道层", 60.0, 90.0)
AIRSPACE_LAYERS = (GROUND_LAYER, DELIVERY_LAYER, INSPECTION_LAYER)
MISSION_LAYERS: dict[MissionType, AirspaceLayer] = {
    "delivery": DELIVERY_LAYER,
    "inspection": INSPECTION_LAYER,
}


@dataclass(frozen=True)
class LLMSettings:
    api_key: str = field(default="", repr=False)
    base_url: str = "https://api.openai.com/v1"
    model: str = ""

    @classmethod
    def from_environment(cls) -> "LLMSettings":
        file_values = dotenv_values(PROJECT_DIR / ".env")
        return cls(
            api_key=(os.getenv("LLM_API_KEY", file_values.get("LLM_API_KEY")) or "").strip(),
            base_url=(os.getenv("LLM_BASE_URL", file_values.get("LLM_BASE_URL")) or "").strip() or cls.base_url,
            model=(os.getenv("LLM_MODEL", file_values.get("LLM_MODEL")) or "").strip(),
        )

    @property
    def mode(self) -> LLMMode:
        return "live_llm" if self.api_key and self.model else "fallback_mock"
