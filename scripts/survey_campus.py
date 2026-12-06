"""候选校区只读对照：统计 OSM 提取中的建筑、带高度/楼层建筑、命名地物数量与提取范围，输出可复跑的选址记录。

用法::

    conda run -n VoxAero python -m scripts.survey_campus third_party/survey/gz.osm third_party/survey/zh.osm

统计口径与选址记录 ``scenes/specs/sysu_selection.json`` 一致：
- ``buildings``：带 ``building`` 标签的 way 与 multipolygon relation；
- ``buildings_with_height``：其中带 ``height`` 或 ``building:levels`` 标签者；
- ``named_nodes``：带 ``name`` 标签的 node（地标/POI 密度）。
"""

from __future__ import annotations

import argparse
import json
from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree

from scripts.build_scene import validate_osm_payload


def survey(path: Path, bbox: tuple[float, float, float, float] | None = None) -> dict:
    """统计 OSM 提取；给定 bbox 时只计入节点均值（建筑）或坐标（命名节点）落在范围内的要素。"""
    payload = path.read_bytes()
    validate_osm_payload(payload)
    root = ElementTree.fromstring(payload)
    bounds = root.find("bounds")
    nodes = {node.attrib["id"]: (float(node.attrib["lon"]), float(node.attrib["lat"])) for node in root.findall("node")}

    def inside(points) -> bool:
        points = [point for point in points if point is not None]
        if bbox is None:
            return True
        if not points:
            return False
        lon = sum(point[0] for point in points) / len(points)
        lat = sum(point[1] for point in points) / len(points)
        return bbox[0] <= lon <= bbox[2] and bbox[1] <= lat <= bbox[3]

    ways = {way.attrib["id"]: way for way in root.findall("way")}

    def way_points(way):
        return [nodes.get(nd.attrib["ref"]) for nd in way.findall("nd")]

    buildings = with_height = 0
    for element in [*ways.values(), *root.findall("relation")]:
        tags = {tag.attrib["k"]: tag.attrib["v"] for tag in element.findall("tag")}
        if "building" not in tags or (element.tag == "relation" and tags.get("type") != "multipolygon"):
            continue
        if element.tag == "way":
            points = way_points(element)
        else:
            points = [point for member in element.findall("member[@type='way']")
                      if member.attrib["ref"] in ways for point in way_points(ways[member.attrib["ref"]])]
        if not inside(points):
            continue
        buildings += 1
        with_height += "height" in tags or "building:levels" in tags
    named_nodes = sum(1 for node in root.findall("node")
                      if node.find("tag[@k='name']") is not None and inside([nodes[node.attrib["id"]]]))
    return {
        "file": path.name,
        "count_bbox": None if bbox is None else list(bbox),
        "sha256": sha256(payload).hexdigest(),
        "bbox": None if bounds is None else [float(bounds.attrib[key]) for key in ("minlon", "minlat", "maxlon", "maxlat")],
        "osm_timestamp": root.attrib.get("timestamp"),
        "buildings": buildings,
        "buildings_with_height": with_height,
        "named_nodes": named_nodes,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("osm", type=Path, nargs="+", help="候选校区 OSM 提取文件")
    parser.add_argument("--bbox", type=float, nargs=4, metavar=("W", "S", "E", "N"), help="只统计落在该范围内的要素")
    args = parser.parse_args()
    bbox = tuple(args.bbox) if args.bbox else None
    print(json.dumps([survey(path, bbox) for path in args.osm], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
