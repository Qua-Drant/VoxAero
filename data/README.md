# 武大信息学部场景数据

- 建筑轮廓、路网和地标取自 OpenStreetMap。衍生地理数据标注 © OpenStreetMap contributors，按 ODbL 1.0 提供。每个建筑或参考地物带 `osm_ref`，文件头记录原始提取范围和 SHA-256。[OpenStreetMap 许可](https://www.openstreetmap.org/copyright)
- 地形取自 Mapzen Terrain Tiles 的 `N30E114` Skadi 瓦片，使用 NASA SRTM 约 30 m 高程（SRTM courtesy of the U.S. Geological Survey，由美国地质调查局 USGS 提供）。经纬度为 WGS84，源高程为 EGM96。场景 `alt` 是相对于裁切网格最低高程 27 m 的模型米值，航层和围栏使用同一基准。[AWS Terrain Tiles](https://registry.opendata.aws/terrain-tiles/) · [Mapzen 数据来源](https://github.com/tilezen/joerd/blob/master/docs/attribution.md)
- `osm_height` 表示 OSM 高度标签，`osm_levels_estimate` 表示按 OSM 楼层估算，`footprint_estimate` 表示仅供显示的轮廓估高。缺少高度或楼层依据的建筑在碰撞规划中封闭至航高上限。`base_alt` 和 `height` 共同定义模型屋面，`collision_top_alt` 可扩大包络。校内外类别无法确认时使用 `other`。
- `VP01` 至 `VP16` 是依据地标放置的仿真起降坪。新增地面坪分布在广场、运动场、校园入口与公交站附近，重建时检查地形起伏、建筑净空、围栏和道路。`VP03` 屋面高度取 4 层估算值，地面坪使用插值地形高度。三处电子围栏是按地物定义的仿真规则。建筑和地形可用于数字孪生演示，现场使用需补充现场测量与授权信息。

## 动态选址和空域核验

- 地名从本地场景和 `whu_places.geojson` 解析，支持广场、运动场、校门、道路、公交站和水体。可输入「从信息学部附近找一个可起飞的地面点，去图书馆西侧巡检，绕开静谧区」，也可输入 `[经度, 纬度]` 或在地图点选。地图点选和明确坐标按原位置校验；区域描述会生成附近的地面候选。
- 可输入「从星空广场起飞，依次途经星湖、星湖南路，最后到信息学部操场巡检，比较多条航线」。最多支持 3 个有序空中途经点。按起终点偏移、任务要求、净空和航程比较，预计耗时仅供参考。道路和公交站等用于定位，系统在附近筛选地面坪；水面可作飞越参考点。
- 从候选中选择一组后，服务端复核该方案的路线。临时起降点和用户圈定的避让区绑定到任务会话。候选窗口为 10 分钟，确认后的应急上下文保留 4 小时，服务重启会清除会话。最近任务回放保留当次飞行的点位和围栏。
- 可用「核验图书馆静谧区是否禁飞」查询已加载规则，也可先点选位置再输入「核验这里的空域」。报告区分场景围栏、任务避让和外部快照。地面候选使用数字孪生地形进行仿真筛选，屋顶选址及运行授权需要独立可靠的数据。

### 导入外部空域快照

将有来源依据的规则转为 `airspace_rules.geojson`，放在当前场景数据目录并重启服务。文件是 WGS84 的 `FeatureCollection`，每个围栏使用 `Polygon` 与现有 `id/name/min_alt/max_alt/reason` 字段。根节点的 `rule_source` 包含：

| 字段 | 要求 |
| --- | --- |
| `name`、`url`、`version` | 数据来源名称、原始链接、快照版本 |
| `horizontal_datum` | `EPSG:4326` |
| `vertical_datum` | `EGM96` 或 `scene_relative`。后者需要匹配场景的 `reference_elevation_m` |
| `coverage_bbox` | `[西, 南, 东, 北]` |
| `valid_from`、`valid_until` | 带时区的 ISO 8601 有效期 |

围栏可另填 `effective_from` 和 `effective_until`，默认采用快照时段。导入时会将 EGM96 高度换算到场景基准。为让暂停、改航和回放使用同一几何，导入围栏会作为当前仿真的保守限制。查询会说明规则登记时段，路线仅在数据覆盖整个航迹和预计飞行时段时显示「外部空域快照已复核」。数据缺失、格式不符、越界或过期时显示「外部空域待核验」。

## 场景清单 scene.json

`scene.json`（`schema_version: 1`）描述场景的全部地域性配置，后端不再硬编码校区信息：

| 字段 | 说明 |
| --- | --- |
| `id`、`name`、`short_name` | 场景标识（字母数字、`_`、`-`）、全称与顶栏短名 |
| `bounds`、`origin` | WGS84 研究范围与局部 ENU 原点 |
| `files` | 六类数据文件名，仅允许目录内相对文件名 |
| `grid`、`ceiling_m` | 体素水平/垂直分辨率与航高上限，总体素数须 ≤ 150,000 |
| `aliases`、`text_normalizations` | 起降坪/围栏/地标别名与常见错别字规范化（如「珞瑜」→「珞喻」） |
| `default_departure` | 「从信息学部起飞」这类区域指代对应的默认起降坪 |
| `ui` | 地名、输入提示、一键预设与五幕导播指令和解说词 |

没有 `scene.json` 的目录仍可加载：旧版 `whu_*` 文件名沿用武大默认语义，中性文件名（`buildings.geojson` 等）自动推导范围、原点和起降坪别名。

## 多区域示范区

`scenes/<scene_id>/` 下每个含 `scene.json` 的目录会注册为扩展示范区，与默认场景独立持有空域、会话和 `scene_version`，不影响 `data/` 与原测试。当前收录中山大学广州校区南校园（`scenes/sysu_south/`），数据署名与 SHA-256 见该目录 `ATTRIBUTION.md`。

- 选址依据：2026-12-06 只读对比同等约 2.4 × 2.1 km 的 OSM 提取，南校园片区建筑 907 栋（含高度/楼层 342 栋）、命名节点 335 个、地形平坦；珠海校区同口径 92 栋（10 栋）、70 个，且依山地形落差大。提取范围、SHA-256、统计口径与示范区裁切计数见 `scenes/specs/sysu_selection.json`，可用 `python -m scripts.survey_campus` 复跑。
- 城区 SRTM 在河面和空洞处有孤立负值，构建器以裁切网格 1% 分位为模型基准并把更低噪声截平，避免整体抬高相对高程。南校园的 SRTM 含树冠与建筑表面信号，地形读数仅用于仿真。

新示范区写一份 spec（参考 `scenes/specs/sysu_south.json`：`scene` 清单、`nofly_zones` 与 `vertiports` 的 OSM 锚点），再运行通用构建器。首次构建加 `--download` 获取 OSM 提取与覆盖范围的 Skadi 瓦片（跨整数经纬度时自动拼接）到 `third_party/<id>_sources/`：

```powershell
conda run -n VoxAero python -m scripts.build_scene --spec scenes/specs/sysu_south.json --download
```

构建在临时目录完成自检后才写入输出目录：体素预算、起降坪贴地或屋顶同源、双航层垂直接入、全部起降坪有序点对双航层 3D A* 零碰撞且单次 < 500 ms。

构建器的写入与来源边界：

- spec 的 `cache_dir` 必须是 `third_party/` 的子目录，`output` 必须是 `scenes/` 的子目录，途经路径不得为符号链接或目录联接；`--output` 目标只能不存在、为空或仅含构建器产物，产物集校验完成后整体换位发布。
- 只从 `api.openstreetmap.org` 与 `s3.amazonaws.com` 的固定 HTTPS 地址下载并拒绝重定向；OSM 提取 ≤ 64 MB、拒绝 DTD/实体且根元素须为 `<osm>`，HGT 压缩包 ≤ 32 MB、有界解压且尺寸须为 1201² 或 3601²，覆盖范围最多 4 块瓦片。源数据先校验格式再原子写入缓存，缓存每次读取复核。
- spec 的 `source_sha256` 可固定可版本化的输入（如 Skadi 瓦片）；实时 OSM 提取会随编辑变化，摘要记录在 `ATTRIBUTION.md`。

## 重建

从资产的 `source` 地址取得源 OSM XML 和压缩 HGT。先写到临时目录并验收，再替换正式场景文件。地形和建筑的缓存会在服务启动时加载。

```powershell
conda run -n VoxAero python -m scripts.build_whu_scene --osm third_party/whu_sources/whu.osm --dem third_party/whu_sources/N30E114.hgt.gz --output third_party/whu_sources/candidate
```

## 对照 Mock 场景

从项目根目录启动另一端口，访问 `http://127.0.0.1:8001`。主预览读取 `data/` 的默认实景。

```powershell
$env:VOXAERO_SCENE_DIR = 'tests/fixtures/mock_scene'
conda run -n VoxAero uvicorn backend.main:app --port 8001
```

停止对照服务后，用 `Remove-Item Env:VOXAERO_SCENE_DIR` 恢复该终端的默认场景设置。
