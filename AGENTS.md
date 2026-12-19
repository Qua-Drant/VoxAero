# AGENTS.md — VoxAero 维护期开发规范

> 说明：项目初始 20 KB 建项规格已完整归档至 [`docs/INITIAL_SPEC_ARCHIVE.md`](docs/INITIAL_SPEC_ARCHIVE.md)。日常维护与功能迭代以本精简规范为准。

## 1. 项目定位与目录
- **VoxAero（维空智航）**：面向真实城市场景的体素化低空三维导航与空间智能体数字孪生调度平台（示范场景：武汉大学信息学部、中山大学广州校区南校园；呼号 `VOXAERO-01`）。
- 核心目录：`backend/`（FastAPI 服务、ENU 体素 3D A*、多轮消歧与应急重规划）、`frontend/`（原生 ES6 Modules + CesiumJS 1.119 CDN 数字孪生与 FPV AR-HUD）、`data/`（GeoJSON 与 SRTM 局部高程）、`scripts/`（场景/模型构建、离线导播导出与评测）、`tests/`（算法、实景与调度回归测试）。

## 2. 环境与架构硬约束
- **Conda 环境强约束**：所有依赖安装、测试与服务启动必须使用本机独立 Conda 环境 `VoxAero`（Python 3.11），统一通过 `conda run -n VoxAero <command>` 执行；若环境已存在直接复用，受限时停止并提示用户，**严禁**在 `base` 或系统默认 Python 安装依赖、跑测试或静默回退。
- **零构建前端**：`frontend/` 必须保持原生 HTML5 + ES6 Modules + CSS Design Tokens + CesiumJS CDN 架构，由 FastAPI 托管；**禁止**引入 Webpack、Vite、React/Vue 脚手架或打包工具，**禁止**使用根相对路径（`/assets/`、`/css/`、`/js/`、`/api/`，须兼容 GitHub Pages 子路径）。
- **零 Cesium Ion Token**：禁止强依赖 Cesium Ion Token；默认使用免费深色底图与本地 SRTM / 椭球地形，离线或瓦片不可达时自动静默降级并正常渲染三维白模。
- **LLM 双模式与确定性兜底**：支持 `LLM_API_KEY`、`LLM_BASE_URL`、`LLM_MODEL` 调用 OpenAI 兼容 Function Calling；必须保留内置确定性本地规则兜底引擎（`fallback_mock`），未配 Key 或超时自动降级并输出同格式 `thought_steps`。语义编排与物理求解严格解耦：地名核验、地面选址、3D A* 避障与低电量备降（≥2% 落地余量）一律由后端确定性引擎闭环验证。
- **范围与安全底线**：**严禁**硬编码个人 API Key 或付费地图 Token；**严禁**提交 `.env`、`__pycache__/`、`.pytest_cache/`；不引入用户登录鉴权、外部数据库/中间件（MySQL/Redis/Docker）或真实无人机硬件 SDK。

## 3. 本地验收命令
提交 PR 前必须在 `VoxAero` 环境中跑通以下检查（与 `.github/workflows/ci.yml` 对齐）：

```powershell
conda run -n VoxAero pytest
conda run -n VoxAero python -m pytest -q -W error::DeprecationWarning
```

- 改动 `frontend/` 时，同步检查 `node --check frontend/js/*.js` 且确认 `frontend/` 中无 `/assets/`、`/css/`、`/js/`、`/api/` 根相对路径。
- 改动离线演示导出或双场景数据时，同步验证 `conda run -n VoxAero python -m scripts.export_static_demo --site-dir dist/VoxAero`。

## 4. Git 与 PR 分支纪律
- 在独立 worktree 与特性分支（如 `feat/...`、`fix/...`、`docs/...`）开发，遵循 Conventional Commits 风格，**不加 AI 署名（Co-Authored-By 等）**。
- 不再采用历史规格中的「每轮自动在当前分支 `git commit`」做法；所有改动均须本地全检通过后提交至特性分支并开 PR，PR 描述写明改了什么与验证结果。
- 严禁直推 `main`、强推或改写已推送历史、自行合并或批准 PR、打 tag 或修改分支保护配置。
