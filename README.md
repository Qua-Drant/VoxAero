<p align="center">
  <img src="docs/media/voxaero-mark.svg" width="88" height="88" alt="VoxAero 双翼标志">
</p>

<h1 align="center">VoxAero · 维空智航</h1>

<p align="center">面向真实城市场景的体素化低空三维导航与空间智能体数字孪生调度平台<br>实景示范区：武汉大学信息学部（463 栋 OSM 白模）· 中山大学广州校区南校园（316 栋 OSM 白模），均含 SRTM 地形，顶栏一键切换</p>

<p align="center">
  <a href="https://github.com/Qua-Drant/VoxAero/actions/workflows/ci.yml"><img src="https://github.com/Qua-Drant/VoxAero/actions/workflows/ci.yml/badge.svg?branch=main" alt="CI"></a>
</p>

<p align="center">
  <strong>中文</strong> · <a href="README_EN.md">English</a>
</p>

<p align="center">
  <img alt="Python 3.11" src="https://img.shields.io/badge/Python-3.11-3776AB?style=flat-square&amp;logo=python&amp;logoColor=white">
  <img alt="FastAPI" src="https://img.shields.io/badge/API-FastAPI-009688?style=flat-square&amp;logo=fastapi&amp;logoColor=white">
  <img alt="CesiumJS 零构建" src="https://img.shields.io/badge/3D-CesiumJS%201.119-404F65?style=flat-square">
  <a href="docs/TEST_PLAN.md"><img alt="pytest 147 passed" src="https://img.shields.io/badge/Tests-147%20passed-2F6FB2?style=flat-square&amp;logo=pytest&amp;logoColor=white"></a>
  <a href="docs/TEST_PLAN.md#最近验证"><img alt="实景 3D A* 均值 17.15 ms" src="https://img.shields.io/badge/3D%20A*%20(485%20runs)-17.15%20ms%20avg-0E7490?style=flat-square"></a>
  <a href="LICENSE"><img alt="MITNC-1.0 License" src="https://img.shields.io/badge/License-MITNC--1.0-334155?style=flat-square"></a>
</p>

<p align="center">
  <a href="#系统架构与防幻觉设计">🏗️ 系统架构</a> ·
  <a href="#在线预览github-pages-离线导播模式">🌐 在线预览</a> ·
  <a href="#快速体验">🎮 快速体验</a> ·
  <a href="#快速开始免-api-key-开箱即用">🚀 快速开始</a> ·
  <a href="#配置大模型可选">🔧 配置模型</a> ·
  <a href="#核心指标与验证">📊 核心指标</a> ·
  <a href="#场景与数据契约">🗺️ 数据契约</a>
</p>

输入「从珞瑜门到青年宿舍楼」，调度台会识别同名入口并弹出消歧卡片，继而在真实地形与建筑包络约束下动态搜寻可安全起降、可接入航层的地面点。确认方案后，可点击 **「一键导播」** 或手动起飞，切换至 **VOXAERO-01 第一人称 AR-HUD** 观察虚拟三维航道框，并在巡航途中触发 **临时禁飞区动态绕飞** 与 **低电量（≥2% 落地余量）智能备降**。

![VoxAero 主界面，校园白模上的三维航线、左侧飞行遥测和右侧任务调度](docs/media/console-overview.webp)

<details>
<summary>🎬 观看 8 秒仿真动图 · 从同名消歧、候选预览到第一人称飞行</summary>

![VoxAero 操作录像，依次展示输入指令、确认西侧校门、预览路线、起飞和切换第一人称](docs/media/dispatch-demo.gif)

</details>

---

## 系统架构与防幻觉设计

低空物理空间对安全零容忍：**大语言模型擅长理解复杂自然语言意图，但不能直接生成坐标、高度或宣称某条航线“安全”。** VoxAero 采用 **「语义编排与物理求解严格解耦」** 的架构——模型只负责受约束的结构化意图提取，所有地名核对、地面选址、三维避障与电量预算均由确定性空间引擎闭环验证。

```mermaid
flowchart TB
    subgraph S1["1. 多模态输入与本地门控 · Input & Local Gate"]
        U["自然语言指令 / 地图点选 / 任务避让区"]
        G["本地请求门控 · 拦截闲聊、帮助与空域核验，零无效 Token 消耗"]
        U --> G
    end

    subgraph S2["2. 语义编排与反幻觉接地 · Planner & Reasoner"]
        LLM["OpenAI 兼容 Function Calling · Schema 枚举 + 原文逐字引用"]
        FB["确定性本地规则降级 (fallback_mock) · 免 API Key 开箱可用"]
        GR["物理接地校验 · 16 起降坪白名单 + 63 处 OSM 地标实景核验"]
        G -- "已配置 .env 模型" --> LLM
        G -- "免 Key 零配置运行" --> FB
        LLM -- "超时或参数越界自动接管" --> FB
        LLM --> GR
        FB --> GR
    end

    subgraph S3["3. 多轮消歧与动态选址 · Clarification & Siting"]
        SM["多轮同名消歧状态机 · SessionStore (LRU+TTL) 保留槽位与约束"]
        SITE["安全地面选址引擎 · 96m 加密搜索 → 用户确认后扩展至 168m"]
        GR -- "同名 / 缺失 / 模糊地标" --> SM
        SM -- "消歧卡片 / 方位 / 地图点选补答" --> GR
        GR -- "起终点与有序途经已确定" --> SITE
    end

    subgraph S4["4. 三维体素求解与安全预算 · 3D Voxel A* & Energy"]
        ENU["WGS84 → 局部 ENU 体素网格 · 18×18×10m 栅格 + 5m 建筑缓冲 + SRTM 地形"]
        ASTAR["3D A* 避障搜索与连续碰撞抽稀 · 30–60m 配送层 / 60–90m 巡检层"]
        BAT["合规与能量核算 · 最小物理净空 + 外部快照复核 + 低电量备降 ≥2% 余量"]
        SITE --> ENU --> ASTAR --> BAT
    end

    subgraph S5["5. 三维数字孪生与空中闭环 · CesiumJS Twin & Replan"]
        TWIN["CesiumJS 零构建三维孪生 · 463 栋白模 · 多方案比选 · 五幕一键导播"]
        HUD["VOXAERO-01 FPV AR-HUD · 虚拟航道框 · 降落十字靶标 · 实时净空告警"]
        EMG["空中突发应急 (POST /api/agent/replan) · 临时禁飞动态绕飞 / 低电量智能备降"]
        BAT -- "方案确认与 thought_steps 透明决策链" --> TWIN
        TWIN --> HUD
        TWIN -. "巡航注入阵风或低电量" .-> EMG
        EMG -. "从当前三维机位重算" .-> ENU
    end
```

### 四重物理安全防线（约束 LLM 幻觉）

1. **Schema 枚举 + 原文逐字引用接地**：`parse_dispatch_intent` 将起降坪和禁飞区限定为当前场景的白名单枚举；`extract_spatial_task` 要求模型逐字引用原句中的地标短语，后端核查其存在于用户输入且不复用其他槽位，杜绝编造地名或坐标。
2. **多轮状态机消歧而非盲猜**：遇到同名入口（如东/西两处「珞喻门」）、缺失起终点或未收录地标时，通过带 TTL 的 `SessionStore`（`clarification_token` 10 分钟有效）渲染交互式消歧卡片或开放地图点选，多轮补答保留已确认槽位、硬限高与避让区。
3. **96m / 168m 确定性地面选址与 ENU 3D A***：对非固定起降坪地标，先在 **96 米**内采样并自动剔除道路、水面、地形起伏超限（>1.5 m）、建筑净空不足或围栏内点位，验证垂直接入航层后才进入规划；近场无解时必须经用户显式确认才扩展至 **168 米**。所有巡航段在 **18×18×10 m 局部 ENU 体素**中做 3D A* 搜索，并经连续线段碰撞检测抽稀与拐角倒角平滑。
4. **空中动态重规划与 ≥2% 电量硬余量**：突发阵风/临时禁飞区从无人机当前实时三维机位重算绕飞并保留剩余途经点；低电量备降结合航时与累计爬升估算耗电，**强制要求落地余量 ≥ 2%**，不可达时诚实返回 `HTTP 409` 并悬停留痕，绝不输出冒险航线。

---

## 在线预览（GitHub Pages 离线导播模式）

无需安装 Python 环境或配置任何密钥，可直接在浏览器打开免后端静态三维预览（仓库启用 GitHub Pages 后由 [`.github/workflows/pages.yml`](.github/workflows/pages.yml) 自动构建发布至 `/VoxAero/` 子路径，如 `https://qua-drant.github.io/VoxAero/`）：

- **真实引擎离线快照**：构建期通过 [`scripts/export_static_demo.py`](scripts/export_static_demo.py) 调用真实 `create_app(LLMSettings())` 本地确定性引擎，预导出武大信息学部场景图层（`layers.json`）与多任务预计算航迹快照（`scenarios.json`），零后端暴露、零 API Key 依赖。
- **完整导播与闭环体验**：界面状态栏清晰标识 **「离线导播预览」**，支持 **五幕一键导播**、**中午配送 / 夜间巡检 / 应急演示 / 动态选址 / 多点比选预设**、**「珞瑜门」同名入口多轮消歧与候选点确认**，以及 **固定巡航检查点平滑对齐的突发阵风绕飞与低电量备降**（含绕飞后连续备降与时间轴回放）。
- **底图静默降级与完整署名**：当在线 OSM 瓦片受限或离线不可达时，三维地球自动静默降级为深色底色 + SRTM 地形 + 463 栋建筑白模 + 自动补显 OSM 道路图层，并始终保留 **ODbL / NASA SRTM / SIL OFL** 完整署名。
- **武大 ⇄ 中大双场景**：顶栏校区名即场景切换控件，离线预览同样收录中山大学南校园的图层、预设、「中山楼」消歧、五幕导播与应急检查点（`demo-data/scenes.json` 索引），可反复切换。
- **模式边界说明**：离线导播预览会禁用自由文本输入与任意地图点选；如需体验任意自然语言指令、地图自由点选起终点/避让区或接入实时大模型，请按下方 [快速开始](#快速开始免-api-key-开箱即用) 在本机启动完整 FastAPI 后端。

也可在本机一键生成并在 `/VoxAero/` 子路径下预览同款静态站点包：

```powershell
conda run -n VoxAero python -m scripts.export_static_demo --site-dir dist/VoxAero
conda run -n VoxAero python -m http.server 8080 --directory dist
# 浏览器访问 http://127.0.0.1:8080/VoxAero/
```

导出器只覆盖自己生成的目录（根目录带 `.voxaero-static-export` 标记），拒绝以 `data/`、`scenes/` 等场景输入目录或其父子目录为目标；旧版导出目录无标记时需先手动删除。站点包根目录的 `ATTRIBUTION.md` 列出软件、字体与每套示范区数据的许可与署名。

---

## 快速体验

> **30 秒极速预览**：启动服务后，点击右侧快捷演示栏的 **「一键导播」**，系统将自动演播 **五幕完整闭环**（多方案比选 → 垂直爬升与第三人称跟随 → 第一人称 AR-HUD 巡航 → 巡航中注入阵风临时禁飞区并同屏对比绕飞轨迹 → AR 降落靶标进近与时间轴回放），全程可随时手动接管。

也可以在调度框直接输入以下自然语言指令手动验证：

| 想验证的能力 | 推荐输入 |
| --- | --- |
| 同名地标多轮消歧 + 96m 动态安全选址 | **从珞瑜门到青年宿舍楼** |
| 有序多点飞越 + 多方案比选（最短耗时 / 最大净空 / 低能耗） | **从星空广场起飞，依次途经星湖、星湖南路，最后到信息学部操场巡检，比较多条航线** |
| 硬限高约束与航层冲突检测 | **从星湖南路出发，依次途经星湖、星空广场，最后到信息学部操场巡检，巡航高度60到80米** |
| 空域规则来源核验 | **核验图书馆静谧区是否禁飞** |

1. **多轮确认**：地名存在歧义或未收录时，在右侧卡片选择方位选项、描述附近地标或点击「地图点选」；地图同步区分原地标与可行落点的偏移距离。
2. **比选与起飞**：点击「采用候选 / 采用航线」→「确认并开始仿真」，可随时在「全局总览」「第三人称跟随」「第一人称」间切换。
3. **突发应急与复盘**：巡航中打开右上角「突发应急」，触发临时禁飞区绕飞或低电量备降；停机后展开底部「最近任务记录」拖动时间轴逐秒回放。

---

## 快速开始（免 API Key 开箱即用）

系统采用 **零构建前端（原生 ES Modules + CesiumJS 1.119）+ 零 Cesium Ion Token + 免 API Key 本地确定性规则引擎**，克隆后三条命令即可体验全部三维可视化、多轮消歧、3D A* 避障与应急重规划能力。

需要本机已安装 Conda 和支持 WebGL 的浏览器。

**Windows (PowerShell)：**

```powershell
git clone https://github.com/Qua-Drant/VoxAero.git
cd VoxAero
conda create -n VoxAero python=3.11 -y
conda run -n VoxAero pip install -r requirements.txt
conda run --no-capture-output -n VoxAero uvicorn backend.main:app --reload
```

**macOS / Linux (bash / zsh)：**

```bash
git clone https://github.com/Qua-Drant/VoxAero.git
cd VoxAero
conda create -n VoxAero python=3.11 -y
conda run -n VoxAero pip install -r requirements.txt
conda run --no-capture-output -n VoxAero uvicorn backend.main:app --reload
```

启动后打开浏览器访问 [http://127.0.0.1:8000/](http://127.0.0.1:8000/)（端口冲突时加 `--port 8001`）。右侧状态栏显示绿色 **「本地规则」** 即表示免密钥模式已就绪；开发接口文档见 [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)。

---

## 配置大模型（可选）

不配置 `.env` 即可 100% 流畅运行。如需启用真实大模型的 OpenAI 兼容 Function Calling（增强高口语表达的语义泛化），复制模板并填入本机密钥后重启服务：

```powershell
# PowerShell
if (!(Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
```

```bash
# macOS / Linux
[ -f .env ] || cp .env.example .env
```

| 环境变量 | 说明 |
| --- | --- |
| `LLM_API_KEY` | 模型服务密钥（仅保留在本机 `.env`，已被 `.gitignore` 忽略） |
| `LLM_BASE_URL` | OpenAI 兼容接口地址，例如 `https://api.openai.com/v1` 或阿里云百炼区域地址 |
| `LLM_MODEL` | 支持 Function Calling 的模型标识，例如 `qwen-flash`、`deepseek-chat`、`gpt-4o-mini` |

系统环境变量优先于 `.env`。访问 [http://127.0.0.1:8000/api/health](http://127.0.0.1:8000/api/health) 可确认运行模式：`live_llm` 表示已启用真实模型，`fallback_mock` 表示免密本地规则模式。当模型请求超时、返回非法 JSON 或输出无法通过场景接地核验时，系统会在当次请求中无缝降级至本地确定性规则并如实记录于 `thought_steps`。

---

## 核心指标与验证

所有自动化测试与性能基准均可免 API Key 在本机复现，完整用例清单与历史基线见 [docs/TEST_PLAN.md](docs/TEST_PLAN.md)。

| 验证项目 | 实测结果（当前主干） | 备注 / 对照基线 |
| --- | --- | --- |
| **自动化回归测试（`pytest`）** | **147 / 147 全部通过**（`-W error::DeprecationWarning`） | 覆盖几何、ENU、3D A*、多轮消歧、选址、有序途经、应急预算、会话管理与静态快照导出、多区域场景注册与中大示范区（早期 `f23fb45` 基线为 63 项） |
| **武大实景 3D A* 性能基准** | **485 次平均 17.15 ms**（最大 `98.05 ms`） | 16 起降坪全部有向点对 × 双航层 + 5 次动态绕飞，远低于 `500 ms` 实时约束（`f23fb45` 基线 `22.09 ms`） |
| **中大南校园 3D A* 全点对** | **112 次零碰撞，单次均 < 500 ms**（构建自检与 `pytest` 同口径） | 8 起降坪全部有向点对 × 双航层，耗时见 `pytest -s tests/test_sysu_scene.py` |
| **Mock 场景规划基准** | **65 次平均 14.26 ms**（最大 `65.65 ms`） | 受控几何夹具全组合验证 |
| **30 用例语义对照评测** | 本地规则 武大 **28/30** · 中大 **28/30** · `qwen-flash`（武大）**30/30** | 6 项非调度请求本地门控零消耗拦截；24 项调用模型 `fallback = 0`，均值 `795.28 ms` |

```powershell
# 全量 147 项回归测试 + 485 次实景基准
conda run --no-capture-output -n VoxAero pytest -q -s

# 仅运行实景 485 次 3D A* 性能基准
conda run --no-capture-output -n VoxAero pytest -q -s tests/test_real_scene.py -k real_scene_performance

# 免 API Key 运行 30 用例本地规则评测（默认武大，--scene sysu_south 评测中大）
conda run --no-capture-output -n VoxAero python -m scripts.evaluate_dispatch --local-only
conda run --no-capture-output -n VoxAero python -m scripts.evaluate_dispatch --local-only --scene sysu_south
```

---

## 技术栈与核心模块

| 层次 | 选型与核心实现 | 关键文件 |
| --- | --- | --- |
| **后端服务与契约** | Python 3.11 + FastAPI + Uvicorn + Pydantic v2，集中提供 REST API、OpenAPI 文档、场景版本一致性校验（`scene_version` 冲突返回 `409`）与前端静态托管 | [backend/main.py](backend/main.py) · [backend/schemas.py](backend/schemas.py) · [backend/config.py](backend/config.py) |
| **Agent 编排与状态机** | OpenAI Python SDK Function Calling + 本地门控分类 + 硬/软高度约束解析 + `SessionStore`（线程安全 LRU+TTL，消歧/候选 `10 min`，活跃任务 `4 h`） | [backend/core/agent.py](backend/core/agent.py) · [backend/core/spatial_dispatch.py](backend/core/spatial_dispatch.py) · [backend/core/intent.py](backend/core/intent.py) · [backend/core/session.py](backend/core/session.py) |
| **三维空间与算法** | NumPy + Shapely 2.x + `STRtree`；WGS84→ECEF→局部 ENU 投影、18×18×10 m 体素栅格、双线性 SRTM 地形净空检查、26 邻域 3D A*、连续碰撞抽稀与拐角倒角、外部空域快照基准换算 | [backend/core/airspace.py](backend/core/airspace.py) · [backend/core/planner.py](backend/core/planner.py) · [backend/core/terrain.py](backend/core/terrain.py) · [backend/core/rules.py](backend/core/rules.py) |
| **零构建三维前端** | 原生 HTML5 + ES6 Modules + CSS Design Tokens + CesiumJS 1.119（OSM 暗色底图 + 离线静默降级，零 Token）；含 `VOXAERO-01` GLB 模型、FPV Canvas AR-HUD、AGL 垂直剖面 SVG、任务时间轴回放、五幕自动导播与在线/离线双模客户端 | [frontend/index.html](frontend/index.html) · [frontend/js/api_client.js](frontend/js/api_client.js) · [frontend/js/map3d.js](frontend/js/map3d.js) · [frontend/js/drone_sim.js](frontend/js/drone_sim.js) · [frontend/js/ar_hud.js](frontend/js/ar_hud.js) · [frontend/js/demo_director.js](frontend/js/demo_director.js) |

### 主要 REST 接口

| 接口 | 作用 |
| --- | --- |
| `GET /api/health` | 返回服务元数据（`service: "VoxAero"`）与当前运行模式（`live_llm` / `fallback_mock`） |
| `GET /api/scenes` | 列出已注册示范区（默认场景 + `scenes/*/`）及其边界、要素计数与界面配置 |
| `GET /api/layers/all?scene=<id>` | 返回建筑、起降坪、禁飞区、道路、地标、SRTM 地形、航层配置及 `scene_version`；省略 `scene` 时为默认场景 |
| `POST /api/agent/dispatch` | 处理自然语言调度、多轮地标补答、候选航线生成与空域规则核验 |
| `POST /api/agent/confirm-candidate` | 按 `candidate_token` 与选项编号确定性复核航线，签发 `mission_token` |
| `POST /api/agent/replan` | 从空中实时三维坐标执行临时禁飞动态绕飞或低电量智能备降（保留 ≥2% 落地余量） |
| `POST /api/agent/restart-mission` | 仿真重置时清除历史临时围栏并签发新一轮任务会话 |

各 `POST` 接口均可携带可选 `scene_id`，省略时作用于默认场景，未知场景返回 `404`。

---

## 场景与数据契约

默认读取 `data/` 中的武汉大学信息学部实景数据，支持通过 `VOXAERO_SCENE_DIR` 环境变量零改代码切换其他城市/园区数据目录：

| 文件 | 数据契约（WGS84 / EPSG:4326，高度单位：米） |
| --- | --- |
| `whu_buildings.geojson` | `Polygon`，必需字段 `id`、`name`、`category`、`height`（地形启用时含 `base_alt` 与 `collision_top_alt`） |
| `vertiports.geojson` | `Point`，必需字段 `id`、`name`、`type`（`logistics` / `inspection` / `emergency`）、`altitude` |
| `nofly_zones.geojson` | `Polygon`，必需字段 `id`、`name`、`min_alt`、`max_alt`、`reason` |

```powershell
$env:VOXAERO_SCENE_DIR = 'D:\scenes\custom-campus'
conda run -n VoxAero uvicorn backend.main:app --port 8002
```

场景的边界、原点、别名、预设与导播词由同目录的 `scene.json` 描述；没有清单的旧目录仍按 v1.0.0 方式加载。

### 多区域示范区

`scenes/<id>/` 下的示范区与默认场景并行注册、按需加载，会话与 `scene_version` 相互隔离。新增示范区只需写一份 spec 并运行通用构建器，它会自动拼接覆盖范围所需的 SRTM 瓦片并在写出前完成全点对 < 500 ms 自检：

```powershell
conda run -n VoxAero python -m scripts.build_scene --spec scenes/specs/sysu_south.json --download
```

详细数据来源、`scene.json` 字段、高程基准、外部空域快照（`airspace_rules.geojson`）导入规范及重建步骤请参阅 [data/README.md](data/README.md)。

---

## 许可证与第三方署名

- 本项目源代码按 **[MITNC-1.0（MIT + NO CLAUDE License）](LICENSE)** 源码可见许可提供（`SPDX-License-Identifier: LicenseRef-MITNC-1.0`，`Copyright (c) 2026 Qua-Drant`）。
- 场景矢量数据（建筑轮廓、道路、地标）衍生自 OpenStreetMap，按 **ODbL 1.0** 署名 `© OpenStreetMap contributors`；高程数据来自 Mapzen / AWS Open Data 的 NASA SRTM 瓦片（SRTM courtesy of the U.S. Geological Survey）；静态预览包随附 `ATTRIBUTION.md` 与各示范区数据说明；前端内置字体遵循各自 **SIL OFL 1.1** 许可（详见 [frontend/assets/fonts/README.md](frontend/assets/fonts/README.md)）。
