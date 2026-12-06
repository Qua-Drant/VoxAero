# 更新日志（Changelog）

本项目的所有重要变更均记录于此文件。格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。

## [Unreleased]

### 新增（Added）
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
