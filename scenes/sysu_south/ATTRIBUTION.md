# 中山大学广州校区南校园低空示范区（sysu_south）数据署名与校验

本目录由 `scripts/build_scene.py` 生成，请勿手工编辑；如需修改请调整 spec 后重建。

- 建筑轮廓、路网与地标衍生自 OpenStreetMap，© OpenStreetMap contributors，按 [ODbL 1.0](https://opendatacommons.org/licenses/odbl/1-0/) 提供。
- 地形取自 Mapzen Terrain Tiles（AWS Open Data）Skadi 瓦片，高程源为 NASA SRTM（EGM96），SRTM courtesy of the U.S. Geological Survey（由美国地质调查局 USGS 提供），[数据来源说明](https://github.com/tilezen/joerd/blob/master/docs/attribution.md)。
- 起降坪与电子围栏为依据实景地物放置的仿真规则，不代表真实运行授权。

## 源数据 SHA-256

| 来源 | SHA-256 |
| --- | --- |
| https://api.openstreetmap.org/api/0.6/map?bbox=113.2904,23.0961,113.3029,23.1059 | `e8adfe6b2630c7b2bf2fb473ff28697029d39c6e865c9a01476b525135732a16` |
| https://s3.amazonaws.com/elevation-tiles-prod/skadi/N23/N23E113.hgt.gz | `1e3aa02d34d4f73f099a39a647ad6a09579e12208c0036f995e5ed73291403a2` |

## 产物 SHA-256

| 文件 | SHA-256 |
| --- | --- |
| `buildings.geojson` | `ebeadeab7484b11579795327297f8a5637309f5813d74218c68b059503765fcd` |
| `vertiports.geojson` | `e754e19a6c33427ef1f0e1bb41e90d7bf965d8971b01cba50666a92c52c7731f` |
| `nofly_zones.geojson` | `2f13898051447aaf8176df424fcceb3a1d79232de71884415b6b4874742537b6` |
| `roads.geojson` | `65c515dece89fa02afadcfb3c7efa115daa8d2abf8b586257d53fc0f722d446d` |
| `places.geojson` | `c90b4e789fbe42f9b1458be203dfafc985d75a3e1c088f857045084e1ae26a23` |
| `terrain.json` | `e33b3503b050d87874e148e47ebbef64201685b1630a9c99e926686fa39d2b28` |
| `scene.json` | `8aee13cb13cb3212bd0256bf7cb9ece03d9b9c0a84412fdbf9c95c25d6b67db6` |

## 构建自检

- 体素 36850，起降坪 8，建筑 316，围栏 3。
- 全部起降坪有序点对 × 双航层共 112 次 3D A* 零碰撞，单次均低于 500 ms（耗时随机器浮动，见构建输出与 pytest）。
