"""Compare the configured live model and local rules on labeled campus requests for each registered scene."""

import argparse
import json
from dataclasses import dataclass, field
from pathlib import Path
from statistics import mean
from time import perf_counter

from fastapi.testclient import TestClient

from backend.config import LLMSettings
from backend.main import create_app


@dataclass(frozen=True)
class Case:
    name: str
    query: str
    status: str
    expected: dict = field(default_factory=dict)
    reply: str | None = None


def route(name, query, start, end, corridor="delivery", *, reply=None, **expected):
    return Case(name, query, "planned", {
        "start": start, "end": end, "corridor": corridor, "compliant": True,
        "mission_type": corridor, "avoid": [], "cruise": None,
        "preferred_cruise": None, **expected,
    }, reply)


WHU_CASES = (
    route("配送基线", "从食堂把午餐送到测国重楼顶，避开图书馆禁飞区", "VP01", "VP03", avoid=["NFZ01"]),
    route("巡检基线", "从信息学部起飞，沿 60–90m 巡检层前往图书馆西侧巡检点", "VP01", "VP04", "inspection", cruise=[60, 90, False, False]),
    route("起降坪编号", "从 VP02 配送到 VP01", "VP02", "VP01"),
    route("倒装一", "到测国重楼顶配送午餐，从食堂出发", "VP01", "VP03"),
    route("倒装二", "目的地是菜鸟驿站，起点是食堂，安排一次配送", "VP01", "VP02"),
    route("倒装三", "终点设在图书馆西侧，星湖备降坪是起点，做一次巡检", "VP05", "VP04", "inspection"),
    route("口语配送", "食堂起飞，麻烦把打包的饭带去测国重楼顶", "VP01", "VP03"),
    route("口语安防", "从图书馆西侧飞往星湖备降坪，上空帮我巡视一圈", "VP04", "VP05", "inspection"),
    route("口语查看", "从菜鸟驿站飞往测国重楼顶，帮我去看一下楼顶的情况", "VP02", "VP03", "inspection"),
    route("口语派单", "派单给无人机，菜鸟出发，包裹要给食堂", "VP02", "VP01"),
    route("全角编号", "从ＶＰ０１配送到ＶＰ０２", "VP01", "VP02"),
    route("指定高航层", "从 VP02 配送到 VP03，优先高空", "VP02", "VP03", "inspection", mission_type="delivery"),
    route("补起点保留限高避让", "把午餐配送到测国重楼顶，巡航不超过 50 米，避开图书馆静谧区",
          "VP01", "VP03", reply="食堂", cruise=[None, 50, False, False], avoid=["NFZ01"]),
    route("补终点并忽略时限", "从食堂起飞配送，必须在 120 秒内送达", "VP01", "VP02", reply="菜鸟"),
    Case("起终点都缺失", "请安排一个配送任务", "needs_clarification"),
    Case("未知终点", "从食堂配送到青松楼楼顶", "needs_spatial_location"),
    Case("地点缺少任务", "菜鸟驿站", "needs_intent", {"model_called": False}),
    route("中文限高数字", "从食堂配送到测国重楼顶，巡航高度不要超过五十米", "VP01", "VP03", cruise=[None, 50, False, False]),
    route("严格上限", "从食堂配送到测国重楼顶，巡航高度低于五十米", "VP01", "VP03", cruise=[None, 50, False, True]),
    route("软时限仅作参考", "从食堂配送到测国重楼顶，尽量 10 秒内送达", "VP01", "VP03"),
    route("软限高", "从食堂配送到测国重楼顶，尽量巡航低于 20 米", "VP01", "VP03", preferred_cruise=[None, 20, False, True]),
    Case("不可用高度层", "从食堂配送到测国重楼顶，巡航必须低于二十米", "constraint_conflict"),
    route("极短时限不拒绝可行航线", "从食堂配送到测国重楼顶，必须在10秒内送达", "VP01", "VP03"),
    Case("矛盾高度", "从 VP01 巡检到 VP04，但不要飞高空", "constraint_conflict"),
    Case("多点飞越", "从食堂经由星空广场到菜鸟驿站巡检", "choose_endpoints"),
    Case("同一地点", "从 VP01 配送到 VP01", "constraint_conflict"),
    Case("天气", "查一下天气", "out_of_scope", {"model_called": False}),
    Case("翻译", "翻译‘无人机配送从食堂到菜鸟驿站’", "out_of_scope", {"model_called": False}),
    Case("闲聊", "讲个关于无人机巡检的笑话", "out_of_scope", {"model_called": False}),
    Case("帮助", "怎么用？", "help", {"model_called": False}),
)

SYSU_CASES = (
    route("配送基线", "从学生饭堂把午餐送到熊德龙楼顶，避开图书馆禁飞区", "VP01", "VP03", avoid=["NFZ01"]),
    route("巡检基线", "从南校园起飞，沿 60–90m 巡检层前往北草坪巡检点", "VP01", "VP04", "inspection", cruise=[60, 90, False, False]),
    route("起降坪编号", "从 VP02 配送到 VP01", "VP02", "VP01"),
    route("倒装一", "到熊德龙楼顶配送午餐，从学生饭堂出发", "VP01", "VP03"),
    route("倒装二", "目的地是北门快递点，起点是学生饭堂，安排一次配送", "VP01", "VP02"),
    route("倒装三", "终点设在北草坪巡检点，英东备降坪是起点，做一次巡检", "VP06", "VP04", "inspection"),
    route("口语配送", "学生饭堂起飞，麻烦把打包的饭带去熊德龙楼顶", "VP01", "VP03"),
    route("口语安防", "从北草坪巡检点飞往英东备降坪，上空帮我巡视一圈", "VP04", "VP06", "inspection"),
    route("口语查看", "从北门快递点飞往熊德龙楼顶，帮我去看一下楼顶的情况", "VP02", "VP03", "inspection"),
    route("口语派单", "派单给无人机，北门快递点出发，包裹要给学生饭堂", "VP02", "VP01"),
    route("全角编号", "从ＶＰ０１配送到ＶＰ０２", "VP01", "VP02"),
    route("指定高航层", "从 VP02 配送到 VP03，优先高空", "VP02", "VP03", "inspection", mission_type="delivery"),
    route("补起点保留限高避让", "把午餐配送到熊德龙楼顶，巡航不超过 50 米，避开图书馆静谧区",
          "VP01", "VP03", reply="学生饭堂", cruise=[None, 50, False, False], avoid=["NFZ01"]),
    route("补终点并忽略时限", "从学生饭堂起飞配送，必须在 120 秒内送达", "VP01", "VP02", reply="北门快递点"),
    Case("起终点都缺失", "请安排一个配送任务", "needs_clarification"),
    Case("未知终点", "从学生饭堂配送到青松楼楼顶", "needs_spatial_location"),
    Case("地点缺少任务", "北门快递点", "needs_intent", {"model_called": False}),
    route("中文限高数字", "从学生饭堂配送到熊德龙楼顶，巡航高度不要超过五十米", "VP01", "VP03", cruise=[None, 50, False, False]),
    route("严格上限", "从学生饭堂配送到熊德龙楼顶，巡航高度低于五十米", "VP01", "VP03", cruise=[None, 50, False, True]),
    route("软时限仅作参考", "从学生饭堂配送到熊德龙楼顶，尽量 10 秒内送达", "VP01", "VP03"),
    route("软限高", "从学生饭堂配送到熊德龙楼顶，尽量巡航低于 20 米", "VP01", "VP03", preferred_cruise=[None, 20, False, True]),
    Case("不可用高度层", "从学生饭堂配送到熊德龙楼顶，巡航必须低于二十米", "constraint_conflict"),
    route("极短时限不拒绝可行航线", "从学生饭堂配送到熊德龙楼顶，必须在10秒内送达", "VP01", "VP03"),
    Case("矛盾高度", "从 VP01 巡检到 VP04，但不要飞高空", "constraint_conflict"),
    Case("多点飞越", "从学生饭堂经由园东湖到北门快递点巡检", "choose_endpoints"),
    Case("同一地点", "从 VP01 配送到 VP01", "constraint_conflict"),
    Case("天气", "查一下天气", "out_of_scope", {"model_called": False}),
    Case("翻译", "翻译‘无人机配送从学生饭堂到北门快递点’", "out_of_scope", {"model_called": False}),
    Case("闲聊", "讲个关于无人机巡检的笑话", "out_of_scope", {"model_called": False}),
    Case("帮助", "怎么用？", "help", {"model_called": False}),
)

SCENE_CASES = {"whu": WHU_CASES, "sysu_south": SYSU_CASES}


def summarize(body):
    intent = body.get("intent", {})
    constraints = intent.get("constraints", {})

    def bounds(key):
        value = constraints.get(key)
        return [value[name] for name in ("min_alt", "max_alt", "min_exclusive", "max_exclusive")] if value else None

    steps = body.get("thought_steps", [])
    attempted = body.get("model_called", False) or any(
        step["content"] == "parse_dispatch_intent · OpenAI 兼容函数调用" for step in steps
    )
    return {
        "status": body.get("status"), "model_called": attempted, "mode": body.get("mode"),
        "model_fallback": body.get("model_fallback", False) or (attempted and body.get("mode") == "fallback_mock"),
        "start": intent.get("start_id"), "end": intent.get("end_id"),
        "mission_type": intent.get("mission_type"), "corridor": body.get("corridor"), "avoid": intent.get("avoid_zone_ids"),
        "cruise": bounds("cruise"), "preferred_cruise": bounds("preferred_cruise"),
        "compliant": body.get("kpis", {}).get("compliant"), "detail": body.get("detail"),
    }


def evaluate(settings, scene_id="whu"):
    cases = []
    with TestClient(create_app(settings)) as client:
        version = client.app.state.registry.get(scene_id).scene_version
        for case in SCENE_CASES[scene_id]:
            expected = {"status": case.status, **case.expected}
            started = perf_counter()
            response = client.post("/api/agent/dispatch", json={
                "query": case.query, "scene_id": scene_id, "scene_version": version,
            })
            body = response.json()
            turns = [summarize(body)]
            if case.reply and body.get("status") == "needs_clarification" and body.get("clarification_token"):
                response = client.post("/api/agent/dispatch", json={
                    "query": case.reply, "scene_id": scene_id, "scene_version": version, "clarification_token": body["clarification_token"],
                })
                turns.append(summarize(response.json()))
            actual = turns[-1]
            errors = [key for key, value in expected.items() if actual.get(key) != value]
            if case.reply and len(turns) != 2:
                errors.append("expected_clarification")
            cases.append({
                "name": case.name, "query": case.query, "reply": case.reply, "expected": expected,
                "turns": turns, "http": response.status_code, "errors": errors,
                "elapsed_ms": round((perf_counter() - started) * 1000, 2),
            })
            print(f"{scene_id} {settings.mode} {'PASS' if not errors else 'FAIL'} {case.name} {','.join(errors)}", flush=True)
    called = [case for case in cases if any(turn["model_called"] for turn in case["turns"])]
    return {
        "scene_id": scene_id, "scene_version": version, "model": settings.model or None, "cases": cases,
        "passed": sum(not case["errors"] for case in cases), "with_model_call": len(called),
        "with_fallback": sum(any(turn["model_fallback"] for turn in case["turns"]) for case in cases),
        "mean_model_case_ms": round(mean(case["elapsed_ms"] for case in called), 2) if called else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Optional path for the JSON report")
    parser.add_argument(
        "--local-only",
        action="store_true",
        help="Evaluate only the deterministic local rule engine without calling an external LLM",
    )
    parser.add_argument("--scene", choices=sorted(SCENE_CASES), default="whu",
                        help="Scene whose labeled cases to evaluate (default: whu)")
    args = parser.parse_args()
    total = len(SCENE_CASES[args.scene])
    local = evaluate(LLMSettings(), args.scene)
    if args.local_only:
        if args.output:
            args.output.write_text(json.dumps({"local": local}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"{args.scene} Local {local['passed']}/{total} (deterministic fallback_mock)")
        return

    settings = LLMSettings.from_environment()
    if settings.mode != "live_llm":
        parser.error(
            "Configure the live model via the project's LLM environment settings first, "
            "or pass --local-only to evaluate deterministic local rules without an API key"
        )

    live = evaluate(settings, args.scene)
    comparison = {"live_only": [], "local_only": [], "both_pass": [], "both_fail": []}
    for a, b in zip(local["cases"], live["cases"], strict=True):
        pair = (not a["errors"], not b["errors"])
        key = {(False, True): "live_only", (True, False): "local_only",
               (True, True): "both_pass", (False, False): "both_fail"}[pair]
        comparison[key].append(a["name"])
    if args.output:
        args.output.write_text(json.dumps({"local": local, "live": live, "comparison": comparison},
                                          ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{args.scene} Local {local['passed']}/{total}, {settings.model} {live['passed']}/{total}, "
          f"model cases {live['with_model_call']}, fallback {live['with_fallback']}, "
          f"mean model case {live['mean_model_case_ms']} ms")


if __name__ == "__main__":
    main()
