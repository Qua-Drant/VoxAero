"""VoxAero HTTP API、多区域场景路由与零构建前端静态托管。"""

from contextlib import asynccontextmanager
from os import getenv
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from openai import OpenAI

from backend.config import DATA_DIR, FRONTEND_DIR, SCENES_DIR, LLMSettings
from backend.core.agent import AgentError
from backend.core.scene_registry import SceneRegistry, SceneRuntime, UnknownSceneError
from backend.schemas import (
    ConfirmSpatialRequest, DispatchNotice, DispatchRequest, DispatchResult, ReplanRequest, ReplanResult,
    RestartMissionRequest, SceneListResponse, SpatialChoices,
)


def create_app(
    settings: LLMSettings | None = None,
    *,
    llm_client: OpenAI | None = None,
    directory: Path | None = None,
    scenes_dir: Path | None = SCENES_DIR,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        scene_directory = directory if directory is not None else Path(getenv("VOXAERO_SCENE_DIR") or DATA_DIR)
        registry = SceneRegistry(scene_directory, settings or LLMSettings.from_environment(), llm_client, scenes_dir)
        app.state.registry = registry
        # 兼容 v1.0.0：app.state.agent 始终指向默认场景的调度智能体。
        app.state.agent = registry.get().agent
        yield

    app = FastAPI(title="VoxAero API", version="1.0.0", lifespan=lifespan)

    @app.middleware("http")
    async def revalidate_frontend(request: Request, call_next):
        response = await call_next(request)
        if request.url.path in {"/", "/runtime-config.json"} or request.url.path.startswith(("/js/", "/css/")):
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.exception_handler(AgentError)
    async def handle_agent_error(request: Request, exc: AgentError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={
                "detail": str(exc),
                "thought_steps": [step.model_dump(mode="json") for step in exc.steps],
                **({"temporary_nofly_zone": exc.hazard.model_dump(mode="json")} if exc.hazard else {}),
            },
        )

    def scene(request: Request, scene_id: str | None) -> SceneRuntime:
        try:
            return request.app.state.registry.get(scene_id)
        except UnknownSceneError as exc:
            raise HTTPException(status_code=404, detail=f"未知场景：{scene_id}") from exc

    def current_version(runtime: SceneRuntime, expected: str | None) -> str:
        version = runtime.scene_version
        if expected is not None and expected != version:
            raise HTTPException(status_code=409, detail="空域场景已更新，请刷新页面后重新调度。")
        return version

    def stamp(result, runtime: SceneRuntime, version: str):
        return result.model_copy(update={"scene_id": runtime.scene_id, "scene_version": version})

    @app.get("/runtime-config.json")
    def runtime_config() -> dict[str, str]:
        return {"mode": "online", "apiBase": "api"}

    @app.get("/api/health")
    def health(request: Request) -> dict[str, str]:
        return {"service": "VoxAero", "status": "ok", "llm_mode": request.app.state.agent.settings.mode}

    @app.get("/api/scenes")
    def scenes(request: Request) -> SceneListResponse:
        return request.app.state.registry.listing()

    @app.get("/api/layers/all")
    def layers(request: Request, scene_id: str | None = Query(default=None, alias="scene", max_length=64)) -> dict:
        return scene(request, scene_id).layers_payload()

    @app.post("/api/agent/dispatch")
    def dispatch(payload: DispatchRequest, request: Request) -> DispatchResult | DispatchNotice | SpatialChoices:
        runtime = scene(request, payload.scene_id)
        version = current_version(runtime, payload.scene_version)
        result = runtime.agent.dispatch(payload.query, payload.clarification_token, payload.spatial)
        result = stamp(result, runtime, version)
        if isinstance(result, DispatchNotice) and result.status in {"needs_clarification", "constraint_conflict"}:
            status = 422 if result.status == "needs_clarification" else 409
            return JSONResponse(status_code=status, content=result.model_dump(mode="json"))
        return result

    @app.post("/api/agent/confirm-candidate")
    def confirm_candidate(payload: ConfirmSpatialRequest, request: Request) -> DispatchResult | DispatchNotice:
        runtime = scene(request, payload.scene_id)
        version = current_version(runtime, payload.scene_version)
        return stamp(runtime.agent.spatial.confirm(payload), runtime, version)

    @app.post("/api/agent/restart-mission")
    def restart_mission(payload: RestartMissionRequest, request: Request) -> dict[str, str]:
        runtime = scene(request, payload.scene_id)
        current_version(runtime, payload.scene_version)
        token = runtime.agent.spatial.restart(payload.mission_token)
        if token is None:
            raise HTTPException(status_code=409, detail="本任务会话已失效，请重新规划。")
        return {"mission_token": token, "scene_id": runtime.scene_id}

    @app.post("/api/agent/replan")
    def replan(payload: ReplanRequest, request: Request) -> ReplanResult:
        runtime = scene(request, payload.scene_id)
        version = current_version(runtime, payload.scene_version)
        return stamp(runtime.agent.replan_emergency(payload), runtime, version)

    app.mount("/", StaticFiles(directory=FRONTEND_DIR, html=True), name="frontend")
    return app


app = create_app()
