# 更新日志（Changelog）

本项目的所有重要变更均记录于此文件。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [1.1.0] - 2026-12-07

### 新增（Added）
- **阶段 B · 多区域场景引擎与中山大学南校园示范区**：
  - 新增 `SceneManifest`（`scene.json` v1）场景契约：边界/原点/文件名/体素网格/航高上限/别名/文本规范化/默认出发地/界面预设与五幕导播词，契约层强制总体素 ≤ 150,000；武大硬编码全部迁入 `data/scene.json`，无清单目录兼容旧 `whu_*` 与中性文件名。
  - 新增无全局竞争的 `SceneRegistry`：默认场景（`data/` 或 `VOXAERO_SCENE_DIR`）+ `scenes/*/` 懒加载，每场景独立空域、智能体、会话存储与 `scene_version`；新增 `GET /api/scenes`，`GET /api/layers/all?scene=<id>`，各 POST 接口支持可选 `scene_id`（未知场景 `404`）。
  - 新增 `scripts/build_scene.py --spec`：按任意经纬度范围推导并拼接跨整数经纬度 Skadi HGT 瓦片，城区 SRTM 以 1% 分位为模型基准，构建尾声自检体素预算、起降坪高程同源与双航层接入、全部起降坪有序点对双航层 3D A* 零碰撞且单次 < 500 ms，并生成含 ODbL/SRTM 署名与 SHA-256 的 `ATTRIBUTION.md`；`build_whu_scene.py` 保留为武大兼容入口。
  - 新增 `scenes/sysu_south/` 中山大学广州校区南校园（康乐园）1.2 × 1.0 km 实景示范区：316 栋 OSM 建筑、8 处起降坪（含熊德龙活动中心楼顶）、3 处围栏、专属别名/预设/「中山楼消歧」与五幕导播词。
  - 前端顶栏校区标题改为场景切换控件：切换时停机、退出导播与回放、清空会话与选点，原地替换同一 `Cesium.Viewer` 的地形、数据源与 ENU 坐标架（不重建 WebGL 上下文），并按 `scene.ui` 刷新标题、预设与导播词；支持 `?scene=<id>` 直达。
  - `export_static_demo.py` 导出全部注册场景（默认场景沿用 `demo-data/` 根路径，其余写入 `demo-data/<id>/`，索引 `demo-data/scenes.json`），`/VoxAero/` 离线预览同样支持武大 ⇄ 中大双场景导播/预设/消歧/应急。
  - `evaluate_dispatch.py` 新增 `--scene`，中大 30 用例与武大一一对照。
  - 新增 `scripts/survey_campus.py` 与 `scenes/specs/sysu_selection.json`，记录两校区 OSM 对照的提取范围、时间、SHA-256 与可复跑计数。
- **阶段 B 审查返工（安全与一致性）**：
  - 静态导出拒绝以场景输入目录（`data/`、`scenes/`、自定义场景及其父子目录）为目标，只覆盖带 `.voxaero-static-export` 归属标记的自产目录。
  - 场景构建器限制缓存/产物写入根、拒绝链接与未识别目录并整体换位发布；下载仅限固定 HTTPS 主机、拒绝重定向，限制下载/解压/解析规模与瓦片数，支持 `source_sha256` 固定输入。
  - 前端预设、欢迎示例与导播指令只来自场景清单 `ui`，未配置的场景隐藏入口，切换时整体重置，初始页面不再内置武大文案。
  - 地图、场景署名与文档补充「SRTM courtesy of the U.S. Geological Survey」；静态站点包随附根 `ATTRIBUTION.md` 与各示范区数据说明。
- **免后端 GitHub Pages 3D 离线导播预览**：
  - 新增 `frontend/js/api_client.js`，按相对路径读取构建产物 `runtime-config.json` 自动切换在线 FastAPI 后端模式与静态离线导播模式，保持本地无配置开发体验不变。
  - 新增 `scripts/export_static_demo.py`，免 LLM API Key 调用真实 `create_app(LLMSettings())` 确定性引擎导出 `layers.json` 与 `scenarios.json`（覆盖五幕自动导播、配送/巡检/应急/动态选址/多点比选预设、「珞瑜门」多轮同名消歧及候选确认、固定巡航检查点上的阵风绕飞与低电量备降重规划）。
  - 新增 `.github/workflows/pages.yml` 静态站点构建与部署工作流，遵循最小权限原则（仅 `deploy` job 授予 `pages: write` 与 `id-token: write`）。
  - 新增 `tests/test_static_export.py` 静态预览导出契约、检查点坐标对齐与前端相对路径门禁测试。
  - 离线预览模式下清晰标识「离线导播预览」，禁用自由文本输入与任意地图选点，补齐「珞瑜门消歧」等一键交互入口，并在界面内置本地启动完整后端命令指引。
- **底图静默降级与完整署名**：`frontend/js/map3d.js` 在 OSM 在线瓦片加载失败时自动静默降级为深色地球 + SRTM 地形 + 建筑白模并自动补显 OSM 道路图层，全程保留 ODbL / NASA SRTM / SIL OFL 署名。

### 变更（Changed）
- **子路径 `/VoxAero/` 静态托管兼容**：将 `frontend/index.html`、`frontend/css/tokens.css`、`frontend/js/map3d.js` 与前端 API 请求路径全部改为相对路径，消除根路径硬编码。
- **CI 门禁与运行时升级**：`.github/workflows/ci.yml` 升级至兼容 Node 24 的官方 Actions（`checkout@v7`、`setup-python@v7`、`setup-node@v7`），补充 `timeout-minutes: 15`、前端 `node --check` 语法检查、禁止 `/assets/` `/css/` `/js/` 绝对根路径 grep 门禁，以及 `pytest -W error::DeprecationWarning` 零弃用告警门禁。
- **依赖与文档完善**：收紧 `requirements.txt` 中 `fastapi>=0.115.12,<1` 以彻底消除 Starlette/httpx 测试客户端弃用告警；为 `README_EN.md` 补齐 CI 徽章，并在中英双语 README 补充在线预览说明。

### 核心基线能力（Core Baseline）
- **武汉大学信息学部三维实景数字孪生**：463 栋 OSM 真实建筑轮廓、16 处地面与屋顶起降坪、3 处静态禁飞/限高电子围栏、OSM 道路与 63 处校园地标、NASA SRTM 双线性插值地形高程。
- **局部 ENU 三维体素 A* 避障与安全预算**：18×18×10 m 体素栅格、5 m 建筑水平与垂直包络缓冲、30–60 m 配送层与 60–90 m 巡检层约束、防擦碰视线抽稀与拐角倒角、低电量备降强制 ≥2% 落地电量余量。
- **防幻觉空间智能体与五幕导播**：OpenAI 兼容 Function Calling 与免密钥确定性规则双模引擎、多轮地标消歧与 96 m / 168 m 动态安全地面选址、有序多点飞越与多目标航线同屏比选、`VOXAERO-01` 第一人称 AR-HUD 虚拟航道框与五幕自动导播。
