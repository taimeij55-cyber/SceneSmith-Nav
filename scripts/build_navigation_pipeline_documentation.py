"""Rebuild the evidence-backed navigation pipeline report from retained run logs."""

import ast
import csv
import hashlib
import json
import re

from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / "outputs/nav_natural_demo"
DOCS = ROOT / "docs"
FINAL = RUN / "final"
STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3}) - (.*?) - (\w+) - (.*)$")


def read(p):
    return json.loads(p.read_text())


def ts(s):
    return datetime.strptime(s, "%Y-%m-%d %H:%M:%S,%f")


def fmt(s):
    return f"{s:.3f}s（{int(s//60)}分{s%60:05.2f}秒）"


def table(headers, rows):
    def cell(x):
        return str(x).replace("|", "\\|").replace("\n", " ")

    return "\n".join(
        [
            "| " + " | ".join(map(cell, headers)) + " |",
            "| " + " | ".join(["---"] * len(headers)) + " |",
        ]
        + ["| " + " | ".join(map(cell, r)) + " |" for r in rows]
    )


def write_csv(path, records):
    keys = list(dict.fromkeys(k for row in records for k in row))
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(records)


def link(p, line=None):
    rel = p.relative_to(ROOT)
    return f'[{rel}{":"+str(line) if line else ""}](../{rel}{"#L"+str(line) if line else ""})'


def make_docx(markdown, output):
    # Minimal native Word document; no optional python-docx dependency required.
    ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    ET.register_namespace("w", ns)

    def w(tag):
        return "{" + ns + "}" + tag

    doc = ET.Element(w("document"))
    body = ET.SubElement(doc, w("body"))
    code = False
    active_table = None
    for line in markdown.splitlines():
        if line.startswith("```"):
            code = not code
            continue
        if line.startswith("|") and re.fullmatch(r"[| :\-]+", line):
            continue
        if line.startswith("|"):
            new_table = active_table is None
            if new_table:
                active_table = ET.SubElement(body, w("tbl"))
                tp = ET.SubElement(active_table, w("tblPr"))
                ET.SubElement(tp, w("tblW"), {w("w"): "15000", w("type"): "dxa"})
                borders = ET.SubElement(tp, w("tblBorders"))
                for side in ["top", "left", "bottom", "right", "insideH", "insideV"]:
                    ET.SubElement(
                        borders,
                        w(side),
                        {w("val"): "single", w("sz"): "4", w("color"): "CCCCCC"},
                    )
            row = ET.SubElement(active_table, w("tr"))
            if new_table:
                ET.SubElement(ET.SubElement(row, w("trPr")), w("tblHeader"))
            for value in re.split(r"(?<!\\)\|", line.strip("|")):
                cell = ET.SubElement(row, w("tc"))
                para = ET.SubElement(cell, w("p"))
                run = ET.SubElement(para, w("r"))
                rp = ET.SubElement(run, w("rPr"))
                ET.SubElement(
                    rp, w("rFonts"), {w("ascii"): "Calibri", w("eastAsia"): "宋体"}
                )
                ET.SubElement(rp, w("sz"), {w("val"): "16"})
                if new_table:
                    ET.SubElement(rp, w("b"))
                text = ET.SubElement(run, w("t"))
                text.text = re.sub(
                    r"\[([^]]+)\]\(([^)]+)\)", r"\1", value.strip()
                ).replace("\\|", "|")
            continue
        active_table = None
        p = ET.SubElement(body, w("p"))
        props = ET.SubElement(p, w("pPr"))
        if line.startswith("#"):
            level = min(3, len(line) - len(line.lstrip("#")))
            ET.SubElement(props, w("pStyle"), {w("val"): f"Heading{level}"})
            line = line.lstrip("#").strip()
        run = ET.SubElement(p, w("r"))
        rp = ET.SubElement(run, w("rPr"))
        ET.SubElement(rp, w("rFonts"), {w("ascii"): "Calibri", w("eastAsia"): "宋体"})
        ET.SubElement(
            rp, w("sz"), {w("val"): "18" if line.startswith("|") or code else "21"}
        )
        text = ET.SubElement(
            run, w("t"), {"{http://www.w3.org/XML/1998/namespace}space": "preserve"}
        )
        text.text = re.sub(r"\[([^]]+)\]\(([^)]+)\)", r"\1（\2）", line)
    section = ET.SubElement(body, w("sectPr"))
    ET.SubElement(section, w("pgSz"), {w("w"): "16838", w("h"): "11906"})
    ET.SubElement(
        section,
        w("pgMar"),
        {w("top"): "720", w("bottom"): "720", w("left"): "720", w("right"): "720"},
    )
    styles = f"""<w:styles xmlns:w="{ns}"><w:style w:type="paragraph" w:styleId="Normal"><w:name w:val="Normal"/></w:style>"""
    for i in range(1, 4):
        styles += f'<w:style w:type="paragraph" w:styleId="Heading{i}"><w:name w:val="heading {i}"/><w:basedOn w:val="Normal"/><w:pPr><w:outlineLvl w:val="{i-1}"/></w:pPr><w:rPr><w:b/><w:sz w:val="{34-4*i}"/></w:rPr></w:style>'
    styles += "</w:styles>"
    with ZipFile(output, "w", ZIP_DEFLATED) as z:
        z.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/><Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/></Types>',
        )
        z.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>',
        )
        z.writestr(
            "word/_rels/document.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>',
        )
        z.writestr(
            "word/document.xml",
            ET.tostring(doc, encoding="utf-8", xml_declaration=True),
        )
        z.writestr("word/styles.xml", styles)


def main():
    state = read(FINAL / "scene_state.json")
    plan = read(FINAL / "anchored_plan.json")
    gt = read(FINAL / "nav_gt.json")
    manifest = read(FINAL / "stage2_manifest.json")
    s1 = read(RUN / "stage1/run_summary.json")
    s2 = read(RUN / "stage2/run_summary.json")
    stages = [("all", "stage1", RUN / "stage1/layout_attempt_1/stage1.log")]
    for r in state["rooms"]:
        stages.append((r, "stage2", RUN / f"stage2/room_{r}/stage2.log"))
    for r in state["rooms"]:
        for stage in ["stage3_wall", "stage4_ceiling", "stage5_manipulands"]:
            stages.append((r, stage, FINAL / f"room_{r}/{stage}/stage.log"))
    events, acquisitions, placements, sources, furniture_windows = [], [], [], [], []
    for room, stage, path in stages:
        lines = path.read_text(errors="replace").splitlines()
        parsed = []
        pending, registered, uid_start = None, None, {}
        scope = None
        last_tool_time = None
        for lineno, line in enumerate(lines, 1):
            m = STAMP.match(line)
            if not m:
                continue
            t, logger, level, msg = m.groups()
            e = {
                "timestamp": t,
                "room_id": room,
                "stage": stage,
                "level": level,
                "message": msg,
                "source": str(path.relative_to(ROOT)),
                "line": lineno,
            }
            parsed.append(e)
            if "Tool called:" in msg:
                last_tool_time = t
            if any(
                k in msg
                for k in [
                    "Tool called:",
                    "Successfully ",
                    "Prepared SAM3D object loaded:",
                    "Populating furniture:",
                    "postprocessing",
                    "Simulation completed",
                    "simulation completed",
                    "CRITIQUE SCORES",
                ]
            ) or level in {"ERROR", "WARNING"}:
                events.append(e)
            match = re.search(r"Starting .* asset acquisition for (\d+) items", msg)
            if match:
                pending = {"start": t, "count": int(match[1])}
            match = re.search(r"SAM3D Objects (?:needs (\S+) in|cache hit: (\S+))", msg)
            if match:
                uid_start[match[1] or match[2]] = t
            match = re.search(r"Registered asset (\S+) \((.*?)\)", msg)
            if match:
                registered = (match[1], match[2], t)
            match = re.search(r"Prepared SAM3D object loaded: (.*?) -> (\S+)", msg)
            if match:
                uid = match[2]
                start = uid_start.get(uid)
                acquisitions.append(
                    {
                        "room_id": room,
                        "stage": stage,
                        "asset_id": registered[0] if registered else "",
                        "name": registered[1] if registered else "",
                        "query": match[1],
                        "object_uid": uid,
                        "batch_request_time": pending["start"] if pending else "",
                        "batch_items": pending["count"] if pending else "",
                        "local_load_start": start or "",
                        "registered_time": registered[2] if registered else "",
                        "loaded_time": t,
                        "local_load_seconds": (
                            round((ts(t) - ts(start)).total_seconds(), 3)
                            if start
                            else ""
                        ),
                        "source": str(path.relative_to(ROOT)),
                        "line": lineno,
                    }
                )
            if msg.startswith("Populating furniture:"):
                if scope:
                    scope["end"] = t
                    furniture_windows.append(scope)
                scope = {
                    "room_id": room,
                    "furniture_id": msg.split(": ", 1)[1],
                    "start": t,
                    "source": str(path.relative_to(ROOT)),
                    "line": lineno,
                }
            # Record direct tool-placement evidence only, not prose in critic replies.
            if "Successfully placed" in msg:
                obj = None
                match = re.search(r"as object '([^']+)'", msg)
                if match:
                    obj = match[1]
                else:
                    match = re.search(r" as (\S+)(?: on|$)", msg)
                    if match:
                        obj = match[1]
                if obj:
                    placements.append(
                        {
                            **e,
                            "object_id": obj,
                            "support_context": scope["furniture_id"] if scope else "",
                            "tool_to_success_seconds": (
                                round((ts(t) - ts(last_tool_time)).total_seconds(), 3)
                                if last_tool_time
                                else ""
                            ),
                        }
                    )
            if ("Successfully created" in msg or "Created arrangement" in msg) and (
                "stack" in msg.lower() or "arrangement" in msg.lower()
            ):
                match = re.search(r"\b(stack_\d+|filled_container_\d+|pile_\d+)\b", msg)
                if match:
                    duration = re.search(r" in ([\d.]+)s", msg)
                    placements.append(
                        {
                            **e,
                            "object_id": match[1],
                            "support_context": scope["furniture_id"] if scope else "",
                            "tool_to_success_seconds": (
                                float(duration[1]) if duration else ""
                            ),
                        }
                    )
        if scope:
            scope["end"] = parsed[-1]["timestamp"]
            furniture_windows.append(scope)
        sources.append(
            {
                "path": str(path.relative_to(ROOT)),
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "first": parsed[0]["timestamp"],
                "last": parsed[-1]["timestamp"],
                "lines": len(lines),
                "http_200_responses": sum(
                    "HTTP Request: POST https://api.deepseek.com/responses"
                    in e["message"]
                    and "200 OK" in e["message"]
                    for e in parsed
                ),
                "tool_calls": sum("Tool called:" in e["message"] for e in parsed),
            }
        )
    for scope in furniture_windows:
        scope["seconds"] = (ts(scope["end"]) - ts(scope["start"])).total_seconds()
    # Match final objects to registered templates by the geometry file, not by guessed names.
    registries = []
    for room, stage, path in stages:
        if stage == "stage1":
            continue
        for file in path.parent.glob("generated_assets/*/asset_registry.json"):
            for asset_id, asset in read(file).items():
                registries.append((room, stage, asset_id, asset))
    objects, members = [], []
    for room, data in state["rooms"].items():
        surfaces = {
            sf["surface_id"]: oid
            for oid, o in data["objects"].items()
            for sf in o.get("support_surfaces", [])
        }
        native_room = next(
            r for r in state["layout"]["placed_rooms"] if r["room_id"] == room
        )
        offset = [
            native_room["position"][0] + native_room["width"] / 2,
            native_room["position"][1] + native_room["depth"] / 2,
        ]
        for oid, obj in data["objects"].items():
            info = obj.get("placement_info") or {}
            meta = obj["metadata"]
            candidates = [
                r
                for r in registries
                if r[0] == room
                and r[3].get("geometry_path")
                and obj.get("geometry_path")
                and Path(r[3]["geometry_path"]).name == Path(obj["geometry_path"]).name
                and Path(r[3]["geometry_path"]).parent.name
                == Path(obj["geometry_path"]).parent.name
            ]
            registered = next(
                (
                    a
                    for a in acquisitions
                    if candidates
                    and a["room_id"] == room
                    and a["stage"] == candidates[0][1]
                    and a["asset_id"] == candidates[0][2]
                ),
                None,
            )
            ph = [
                p for p in placements if p["room_id"] == room and p["object_id"] == oid
            ]
            tr = obj["transform"]["translation"]
            record = {
                "room_id": room,
                "object_id": oid,
                "name": obj["name"],
                "object_type": obj["object_type"],
                "stage": (
                    candidates[0][1]
                    if candidates
                    else (
                        "stage1"
                        if obj["object_type"] == "wall"
                        else "composite_or_priority"
                    )
                ),
                "asset_id": candidates[0][2] if candidates else "",
                "object_uid": meta.get("object_uid", ""),
                "asset_loaded_time": registered["loaded_time"] if registered else "",
                "local_load_seconds": (
                    registered["local_load_seconds"] if registered else ""
                ),
                "first_placement_time": ph[0]["timestamp"] if ph else "",
                "first_placement_tool_seconds": (
                    ph[0].get("tool_to_success_seconds", "") if ph else ""
                ),
                "last_placement_time": ph[-1]["timestamp"] if ph else "",
                "placement_events": len(ph),
                "support_surface_id": info.get("parent_surface_id", ""),
                "support_object_id": surfaces.get(info.get("parent_surface_id"), ""),
                "placement_method": info.get("placement_method", ""),
                "nav_kind": meta.get("nav_kind", ""),
                "immutable": obj["immutable"],
                "nav_locked": meta.get("nav_locked", False),
                "local_xyz": tr,
                "world_xyz": [tr[0] + offset[0], tr[1] + offset[1], tr[2]],
                "rotation_wxyz": obj["transform"]["rotation_wxyz"],
                "bbox_min": obj["bbox_min"],
                "bbox_max": obj["bbox_max"],
                "description": obj["description"],
            }
            objects.append(record)
            for key in ["member_assets", "fill_assets"]:
                for i, member in enumerate(meta.get(key, [])):
                    members.append(
                        {
                            "room_id": room,
                            "composite_object_id": oid,
                            "member_group": key,
                            "index": i,
                            "asset_id": member.get("asset_id", ""),
                            "name": member.get("name", ""),
                            "transform": member.get("transform", {}),
                            "geometry_path": member.get("geometry_path", ""),
                        }
                    )
            if "container_asset" in meta:
                member = meta["container_asset"]
                members.append(
                    {
                        "room_id": room,
                        "composite_object_id": oid,
                        "member_group": "container_asset",
                        "index": 0,
                        "asset_id": member.get("asset_id", ""),
                        "name": member.get("name", ""),
                        "transform": member.get("transform", {}),
                        "geometry_path": member.get("geometry_path", ""),
                    }
                )
    evidence = {
        "run": str(RUN.relative_to(ROOT)),
        "instruction": plan["instruction"],
        "stage1": s1,
        "stage2": s2,
        "stage35": read(FINAL / "pipeline_timings.json"),
        "sources": sources,
        "asset_acquisitions": acquisitions,
        "objects": objects,
        "composite_members": members,
        "events": events,
        "furniture_windows": furniture_windows,
        "verification": gt["verification"],
    }
    (DOCS / "navigation_pipeline_evidence.json").write_text(
        json.dumps(evidence, ensure_ascii=False, indent=2)
    )
    for name, records in [
        ("navigation_objects", objects),
        ("navigation_asset_times", acquisitions),
        ("navigation_events", events),
        ("navigation_composite_members", members),
    ]:
        write_csv(DOCS / (name + ".csv"), records)
    parts = []

    def add(s):
        parts.append(s.strip())

    add(
        """# SceneSmith 导航场景生成全流程详解与逐物体实测记录

更新日期：2026-11-27（Asia/Shanghai）。主样本：`outputs/nav_natural_demo`。本报告基于保留的原始日志、配置快照、最终场景状态和当前源码重建；不是仅根据 Prompt 解释理想流程。

阅读顺序：先看第 1–4 节理解运行边界与数据契约，再看第 5–12 节的实现；第 13–17 节给出逐家具、逐资产、逐场景物体、支撑与复合关系；最后是产物、CLI、性能与证据索引。Markdown 表格最适合检索对象 ID，配套 CSV 适合排序统计，Word 文档适合离线阅读。

## 1. 事实口径：当前源码、历史实测、未记录信息必须分开

本次实测场景生成于 2026-11-26；机器人视频于之后独立渲染。当前源码已接入自动视频，因此未来新运行在生成 3D 场景和导航验收之后还要等待视频完成。历史 `pipeline_timings.json` 只包含六个 Stage 3–5 条目，没有记录视频，不应将它解释为从 Prompt 到视频的完整总时间。

“生成一个物体”至少有五种含义：① LLM 决定需要它；② 查询候选并选择已有资产；③ 复制/缩放资产并登记模板；④ 把实例放入场景；⑤ 检查、移动、重建、物理处理后保留在最终场景。它们发生时间不同。当前主配置使用 SAM3D Objects 预生成资产检索，不能把它说成每件家具都重新运行 SAM3D 扩散生成网络。

本报告中的时间按日志字面时间记录，未对历史主机时钟做未经证实的时区转换；更新日期采用客户端 Asia/Shanghai。单调时钟 `seconds` 用于阶段耗时，日志时间用于事件顺序。没有调用起止配对的 Stage 0、整屋导出、最终验收与早先视频，不编造精确秒数。

逐资产“局部加载耗时”从该资产 UID 的 needs/cache hit 日志到 loaded 日志，主要包括缓存提取、文件复制、缩放和登记，不能代表完整检索、LLM 重排与决策时间。批次请求到完成是共享等待窗口，不可对每个资产分别求和。HTTP 200 日志通常是响应头到达时间，流式响应还可能在继续，既不是完整推理结束时刻也不是独立模型耗时。

最终 JSON 中的对象数量不等于资产模板数量、不等于物理刚体数量，也不等于 Blender 网格数。一个模板可多次实例化；stack/filled_container 可把多个成员合为一个场景对象；建筑门窗与地板也可能在 layout/模型结构中而不在 rooms.objects 计数里。"""
    )
    add(
        "## 2. 主样本结果与机器人参数\n\n导航指令：`"
        + plan["instruction"]
        + "`。\n\n"
        + table(["参数", "值"], [(k, v) for k, v in plan["robot_profile"].items()])
        + "\n\n"
        + table(["验收指标", "实测值"], gt["verification"].items())
    )
    add(
        table(
            [
                "房间",
                "wall",
                "furniture",
                "wall_mounted",
                "ceiling_mounted",
                "manipuland",
                "合计",
            ],
            [
                [r]
                + [
                    Counter(o["object_type"] for o in d["objects"].values())[t]
                    for t in [
                        "wall",
                        "furniture",
                        "wall_mounted",
                        "ceiling_mounted",
                        "manipuland",
                    ]
                ]
                + [len(d["objects"])]
                for r, d in state["rooms"].items()
            ],
        )
    )
    add(
        """机器人 agent_radius=0.25m 是硬碰撞半径；safe_distance=0.50m 是希望维持的路径净空半径；robot_height=0.60m 与 z_min=0.03m 定义障碍高度切片。相机高度 0.50m 是成像参数，不是碰撞体高度。门洞至少 1.20m。验收 min_clearance 是路径采样点到占据栅格单元的欧氏距离，不是家具中心距，也不是三维网格最近距离。"""
    )
    add(
        """## 3. 总体执行顺序：先建筑、再家具、再逐房间补全

```mermaid
flowchart TD
 P[自然语言指令] --> B[Stage 0 NavBlueprint]
 B --> L[Stage 1 房间布局]
 B --> A[确定性路径放线]
 L --> A
 A --> F[Stage 2 全部房间的家具]
 F --> H3[玄关 Stage 3 墙面]
 H3 --> H4[玄关 Stage 4 吊顶]
 H4 --> H5[玄关 Stage 5 小物体]
 H5 --> R3[客厅 Stage 3 墙面]
 R3 --> R4[客厅 Stage 4 吊顶]
 R4 --> R5[客厅 Stage 5 小物体]
 R5 --> E[整屋装配 blend/glb]
 E --> V[二维占据验收与 nav_gt]
 V --> C[当前新增：导航第一人称视频]
```

注意 Stage 2 先遍历所有房间；Stage 3–5 则按房间循环，先完成玄关 3→4→5，再做客厅 3→4→5。不是全屋 Stage 3 结束再统一 Stage 4。房间顺序来自 room_id_map 的真实房间值去重顺序，而非硬编码玄关/客厅。

同一 Stage 5 房间也不是全部小物体都摆完才交给模型看：先 VLM 选要布置的家具，之后每件家具分别观察、设计、摆放、批评和修改，期间可以反复渲染观察。一个 generate_assets 请求可能批量选十几种资产，实例却分几轮放置。并行候选选择与串行实例摆放并不矛盾。"""
    )
    timing_rows = (
        [
            ["Stage 1 布局", "全局", s1[0]["layout_seconds"]],
            ["Stage 1 放线及预览", "全局", s1[0]["anchor_and_preview_seconds"]],
        ]
        + [["Stage 2", x["room_id"], x["seconds"]] for x in s2]
        + [[x["stage"], x["room_id"], x["seconds"]] for x in evidence["stage35"]]
    )
    total = sum(r[2] for r in timing_rows)
    add(
        "## 4. 有记录的阶段耗时\n\n"
        + table(
            ["阶段", "作用域", "秒", "分秒", "占已记录阶段合计"],
            [
                [r, s, f"{t:.3f}", fmt(t), f"{t/total*100:.2f}%"]
                for r, s, t in timing_rows
            ],
        )
        + f"\n\n以上串行阶段计时合计 **{fmt(total)}**。不含未记录的 Stage 0、阶段间初始化、最终整屋导出/验收与后补视频，不能称为完整端到端精确总耗时。"
    )
    add(
        """## 5. Stage 0：从自然语言到 NavBlueprint

入口 `NavigationPlanner.plan(instruction)`；`pipeline.main()` 从 --prompt 启动时先实例化 RobotProfile，再调用规划器。--blueprint 则从 JSON 读入并校验，跳过这次 LLM 调用。

输入是自然语言指令、机器人尺寸与安全距离、规划 system prompt；输出是 Pydantic v2 NavBlueprint。LLM 决定语义拆分、房间与连接、运动段、地标 query、相对关系和布局文字，Python 负责契约校验。JSON 解析、语义约束失败会按规划器既有重试逻辑反馈给模型；不会直接开始摆家具。

rooms 的 ID 是抽象导航房间 ID；transitions 描述跨房间连接；segments 按 seg_id 表示 straight、cross_doorway、turn_left/right/around 等顺序动作；landmarks 的 anchor_seg_id 与 relation 把目标或沿路参照物绑定到路径；layout_prompt_en 仅面向建筑布局；distractor_blacklist 保存地标相似词。

layout_prompt_en 约束只描述房间类型、风格、空间形态、连接顺序与宽敞无门扇门洞，不提前虚构绝对东南西北和具体家具坐标。Stage 0 中的 ahead_of_end 是相对终点前方，还不是世界 XY。

schema.py 进行房间引用、过门连通、动作长度/转角、地标绑定等校验；过门前一段 end_blocking 必须 none；wall_or_furniture_ahead 前向探测范围为 [0.45,1.00]m，与其他平移段距离阈值 0.25m，避免把折返中途的来路当成可放障碍的尽头；正常转弯不应被旧 [0.15,0.85]m 探针误杀。landmark_ahead 必须存在相同 anchor_seg_id 的 ahead_of_end 地标，侧面 target 不能冒充前方目标；地标原始 asset_query 自动小写去重并入黑名单。

本次 Stage 0 没有独立持久化的调用起止计时，故不填过去文档中的 15–25 秒猜测。蓝图保存在 stage1/blueprint.json，可审查模型实际输出。"""
    )
    add(
        "## 5.1 本次实际运动段\n\n"
        + table(
            [
                "seg_id",
                "真实房间",
                "action",
                "start_xy",
                "end_xy",
                "yaw_deg",
                "实际长度m",
            ],
            [
                [
                    s[k]
                    for k in [
                        "seg_id",
                        "room_id",
                        "action",
                        "start_xy",
                        "end_xy",
                        "yaw_deg",
                        "effective_length_m",
                    ]
                ]
                for s in plan["anchored_segments"]
            ],
        )
    )
    add(
        """## 6. Stage 1：原生户型、材质、门洞与确定性放线

`stage1_runner.run(blueprint,out_dir)` 保存蓝图，调用 `generate_layout`。后者先 import bpy 再加载 Drake 相关类，使用 Hydra config_hssd_navigation，按蓝图房间数选择 native mode，透传 min_door_width，记录 floor_plan_config.yaml 和 layout_prompt.txt。

`StatefulFloorPlanAgent.generate_house_layout(prompt, output_dir)` 调用原生 Planner/Designer/Critic 工作流。Designer 使用创建房间、调整大小、放置房间、增加门窗、设墙高和材料等工具；校验连接和建筑布局；Critic 基于当前状态和渲染反馈；随后生成房间 SDF、地板/墙体 glTF、原生 floor_plan.blend。LLM 负责布局选择，Python 几何工具负责实际建筑结构，不是 LLM 直接输出可信网格。

`HouseLayout` 包含 rooms 语义规格、placed_rooms 实际房间位置宽深、每面墙的 start/end 与 openings、doors 连通 room_a/room_b、room_materials 和 room_geometries。placed_rooms 为全局布局坐标；room_geometries/RoomScene 是按房间中心组织的局部几何。门洞开口宽度、位置和两房连接必须来自真实输出，不能仅相信 Prompt 中“有门”。

### 6.1 本次材质与当前 AmbientCG 行为的区别

本次保存的 `final/layout/floor_plan_config.yaml` 显示 use_retrieval_server=false，因此虽然日志有 get_material("warm ceramic tile floor") 等描述，resolver 当时只是从内置石膏与木材中选取，不能宣称本次已做全库 CLIP 检索。

当前 config_hssd_navigation 已启用 use_retrieval_server=true，stage1_runner 会启动 MaterialsRetrievalServer、等待就绪，然后让 MaterialResolver._get_from_server 查询 AmbientCG。本地 data/materials 与 embeddings 有 1949 种材质；CLIP 文本向量匹配预计算材质向量，返回材质目录，拷贝纹理到场景输出，应用墙/地板几何。外墙也通过原生材料流程记录。资产家具的纹理来自其自身 SAM3D 资产，不会被此建筑材料检索自动重贴。

材质服务使用本机 7008 端口；已缓存 CLIP 权重和材质时可本地推理，未缓存模型/数据另需下载。--stage2-dir 续跑会沿用原布局纹理，不会回到 Stage 1 重新贴材质。

### 6.2 几何适配与放线

extract_layout_2d 将真实房间转 Room2D，多房间开口转 Doorway2D（中心、指向 to_room 的法向、宽度、连通房间），合成 Layout2D。anchor_blueprint_to_layout 返回 AnchoredNavPlan。

单房间搜索 0/90/180/270 度初始朝向和 0.25m 网格起点，计算整条路径，将平移段按 safe_distance 外扩成胶囊禁放区，验证位于房间内；优先净空更大且阻挡段靠真实墙。必要时尝试 0.9、0.8、0.7 比例，straight 不得短于 0.8m。内部转角仍可为 45° 等任意蓝图角度，四个正交方向只约束初始朝向候选。

跨房间按类型与门洞连通匹配 room_id_map，第一条 cross_doorway 以真实门洞中心为中点，门洞法向为朝向；逆向积分前半程，正向积分后半程。普通直行可缩短以满足房间边界与安全余量，不能把过门段随意移开门洞。首次布局无法放线时仅允许重跑一次 Stage 1，并在 Prompt 中写入具体几何缺失原因。

### 6.3 地标和阻挡区规则

ahead_of_end 的最小偏距=safe_distance+0.30m=0.80m，地标中心离墙至少 0.35m。优先给路径终点保留 max(dist_m,0.80)+0.35m 前方空间；若这样会把直行压缩到 0.8m 以下，可回退到最小偏距 0.80m。最终位置同时满足地标偏距与墙边界余量。

侧面地标在段中点取样，target 取靠终点 80% 处，侧移至少 max(dist_m,safe_distance+0.25)。yaw 面向路径停靠点。wall_or_furniture_ahead 如终点前方 0.5–1.1m 有真实墙则记 blocked_by_wall；否则生成前方约 0.65–0.95m 的阻挡区，留给 Stage 2 实体家具表达“前方尽头”。

输出 anchored_plan.json 的所有走廊与地标位置都是世界坐标；corridor_preview.png 只验几何计划，不表示真实家具已经生成。"""
    )
    add(
        "## 6.4 本次房间和门洞的真实几何\n\n"
        + table(
            ["room_id", "position（布局角点）", "width", "depth"],
            [
                [r[k] for k in ["room_id", "position", "width", "depth"]]
                for r in state["layout"]["placed_rooms"]
            ],
        )
        + "\n\n"
        + table(
            ["door_id", "room_a", "room_b", "width", "height"],
            [
                [d.get(k) for k in ["id", "room_a", "room_b", "width", "height"]]
                for d in state["layout"]["doors"]
            ],
        )
    )
    add(
        """## 7. Stage 2：关键物先落位、家具 Agent 再填充

`stage2_runner.run(stage1_dir,out_dir)` 读取最后一次成功布局，复制到 stage2/layout，以真实 HouseLayout 构造每个 RoomScene。使用 config_sam3d_objects_158 的 backend 参数，而非把其中餐厅 Prompt 当成当前导航指令。运行时 fallback_source=None，所以当前导航适配器真正缺资产时不会自动转 HSSD；资产管理器具备 HSSD fallback 能力，不代表本入口启用了它。

每房间先装 Stage2Constraints，再运行 preplace。floor 地标检索 asset_query；surface 地标在 Stage 2 只检索 support_asset_query 放支撑家具。阻挡区不是写一句“前面有东西”，而是检索与房间风格、尺寸、机器人高度切片相符的家具，将真实包围盒放入指定区域。当前通用检索和尺寸由几何与上下文驱动，不能写成“客厅一律放某个固定物体”。

_place 获取真实 bbox、转为世界坐标投影；若侵入走廊，沿路径到锚点的外方向推离，保留房间内约束；过大、互相重叠或无法满足边界时直接报错。落位后 immutable=True，metadata.nav_locked=True，记录 nav_kind 与 manifest。地标模板获取不被同类干扰规则排除；阻挡物仍要满足其区域交集与导航约束。

随后 `StatefulFurnitureAgent.add_furniture` 让 Planner 组织 Designer 初始设计、Critic 检查与改进。Designer 可检索批量家具、add、move、snap、rescale、remove；模型选择的是语义与操作，真正添加是 RoomScene 与家具工具修改状态。每次会触发可选导航钩子。最终实例的位置可以与第一次 add 日志不同，因为后续 snap/移动/缩放和优化会改变它。

### 7.1 当前 Prompt 压缩与硬几何的分工

build_stage2_nav_prompt_block 把世界坐标减当前房间中心，输出 room-local XY 两位小数。只列精确胶囊与该房间相交的 straight/cross_doorway；每段一行：seg_id、action、yaw、起终点、clearance_radius。锁定物每个一行，无锁定物明确 none；surface 承重家具 kind=surface_support。无需 LLM 自己换算 world offset，也不再塞 67 顶点长数组和独立 Route JSON。

Python 碰撞拦截仍用完整精确多边形，并没有把圆弧几何替换成显示用直线或 AABB。bbox_projection 旋转三维包围盒并在 [z_min,robot_height] 裁切，再与世界走廊相交。高于机器人且无低处几何的挂件可放行；低矮家具压线直接拒绝。家具还必须在房间内，且不与其他家具占地正面积重叠。

### 7.2 当前黑名单的真实含义

is_blacklisted_asset 是小写、分词、词组匹配，并可读取原始检索元数据。当前 asset_manager.generate_assets(nav_plan=...) 不再全局删除命中模板；它补充 intrinsic_asset_metadata。真正约束由 violates_landmark_proximity 执行：非锁定物的完整二维 footprint 与同房间地标锚点距离 <1.50m，且命中 blacklist 时拒绝。远处允许自然存在同类背景资产。最终 verifier 同样执行此规则。

因此 blacklist_clean=true 的准确解释是“地标周围排除区内没有命中干扰项”，不能写成“全屋不存在任何同类物体”。仅 Prompt 提示不能取代 Python 硬约束；命名不同但原始资产类型相同也应依据元数据检查。

### 7.3 锁定与恢复

Stage2Constraints.check_mutable、check_rescale、check_restore 与 RoomScene 工具挂钩保护对象。后续阶段 FinalNavigationConstraints 对锁定对象快照检查 transform、bbox、scale、geometry/SDF 路径、immutable 与 metadata；HSM 可以补充 support_surfaces，但不能借此移动对象。Drake 导出/物理合并对 nav_locked 对象也做固定与保留处理。

输出：每房间 scene_state、资产 registry 与网格/SDF、stage2_manifest.json、全屋 checkpoint scene_state.json、stage2_preview.png 和 run_summary。预览中的蓝色为锁定地标或支撑家具，橙色阻挡物，灰色背景家具，黄色走廊。"""
    )
    add(
        "## 7.4 本次关键物清单\n\n```json\n"
        + json.dumps(manifest, ensure_ascii=False, indent=2)
        + "\n```"
    )
    add(
        """## 8. Stage 3：墙面物体

`pipeline.continue_stage35` 为房间构造 StatefulWallAgent，调用 add_wall_objects(scene,nav_plan,nav_layout,nav_manifest)。prepare_navigation 会移除旧注入块、按当前房间重新生成局部坐标约束，避免恢复旧世界坐标长 Prompt。

Planner/Designer/Critic 接受房间建筑墙面、已有家具、图像观察和锁定记录。墙面检索通过原生资产管理器；真实 wall_id 和墙面坐标决定安装面，wall_tools 放置并写入状态。装饰画、镜子、时钟是在家具之后产生，所以可参考沙发与餐桌位置，不反过来为墙画移动锁定地标。

低处墙面物体只要 bbox 高度与机器人切片有交集并侵入走廊，就会被 FinalNavigationConstraints 拒绝；高处画框自然放行。同类干扰仍按当前 1.50m 地标邻域规则。普通墙面摆放还受原生墙面范围、开口和碰撞规则约束。候选、失败、被移除的挂画不一定出现在最终清单；日志保留首次创建和后来删除。

## 9. Stage 4：吊顶物体

`StatefulCeilingAgent.add_ceiling_objects(scene)` 按原生接口运行，不新增导航 kwargs。输入包含该房间完整建筑、家具与墙面物体，模型可选择吊灯、吸顶灯并调整位置。原生 ceiling_tools 负责真实天花板位置与高度。

没有额外导航参数不代表最终完全豁免：pipeline 每阶段结束都会遍历对象调用导航上下文检查，最终 occupancy 也会重新切片；如果异常低垂部件进入机器人高度和走廊仍可能失败。多数正常吊顶灯在机器人高度之上，故不会占据导航切片。装饰灯具网格不等于 Blender 中可发光的 LIGHT 对象，视频渲染另有室内补光。

## 10. Stage 5：每件家具分别补充小物体

`StatefulManipulandAgent.add_manipulands` 先处理 surface 地标，再分析背景家具。VLM SceneAnalyzer 从多视角场景挑出适合装饰的家具及建议物品/关联上下文。当前样本选了书架、茶几、餐桌、边几、沙发；这是本次模型输出，不是固定房间到物品映射。

每件家具处理流程：① extract_and_propagate_support_surfaces（HSM）取得真实支撑面；② _setup_furniture_context 确定家具、相邻对象、表面；③ 可选 context image；④ 初始化 checkpoint、创建该家具的 Planner/Designer/Critic 与工具；⑤ _run_furniture_workflow；⑥ 如场景改变，必要时额外最终 critique；⑦ _finalize_scene_and_scores；⑧ apply_per_furniture_postprocessing；再处理下一件家具。

“max_critique_rounds=1”不是只调一次模型：初始设计、observe、资产重排、工具往返、批评、修改、最终状态改变后的 critique、会话压缩都可能继续调用模型。同样也不是同时装饰所有家具。后面的逐家具时间窗口包含完整工作流与紧随的物理后处理；末件还可能含清理收尾，不能把该时间简单均摊到每个小物体。

### 10.1 floor 与 surface 地标的不同生命周期

floor 地标在 Stage 2 已生成并锁定，Stage 5 不重复生成。surface 地标 Stage 2 先放承重家具并记录 support_object_id，Stage 5 的 preplace_surface_landmarks 找到该支撑，提取表面并选适合的上层大表面，用 asset_query 检索地标模板，调用原生 _place_manipuland_on_surface_impl，再设置 immutable/nav_locked 并回写 manifest 最终 object_id/位置/朝向。没有支撑面或无法落位会暴露异常；本次仅有 floor target，所以 surface 路径为当前实现说明而非此样本已执行事件。

### 10.2 真实支撑关系

placement_info.parent_surface_id 不是家具 ID，需要通过同房间家具 support_surfaces.surface_id 反查承重对象。position_2d/rotation_2d 在支撑面的局部坐标下，SupportSurface.to_world_pose 合成实际室内位姿；最终 RoomScene 坐标再加房间中心才是整屋世界坐标。

书架可能有多个层板，S_0、S_1、S_2 分别对应不同高度；同房间表面 ID 的映射要以最终 JSON 为准，不可凭名称猜。茶几放书、遥控器和摆件，餐桌放碗/花瓶/蜡烛，沙发放抱枕和毯子只是本次布置结果，泛化逻辑仍来自视觉、Prompt 和支撑几何。

### 10.3 堆叠、容器与复合对象

普通 surface_placement 一件实例直接登记。create_stack/arrangement 等工具可以创建 stack_N 或 filled_container_N；metadata.member_assets、container_asset、fill_assets 保存内部模板、成员位姿、模型名。它们既有父支撑面关系，也有内部成员关系。一次 create_stack 可能消耗物理仿真并复用同一种书/盘子多份，不应把每个内部成员当成单独 generate_assets 调用。

### 10.4 为什么小物体耗时高

反复渲染（家具选择、局部观察、修改后观察）、多 Agent 工具往返、批量语义重排、支撑表面提取、堆叠仿真、移除重摆、最终 critique、每家具 IK 碰撞投影与物理沉降会叠加。本次客厅 Stage 5 约 3653 秒，不能只用“物体数多”解释，也不能全部归因于 GPU 资产生成。本次日志有多次精细摆放、删除与重建、比较 checkpoint。

当前没有因先前讨论自动关闭 per_furniture_postprocessing；快速模式曾被建议，但应以当前合成配置/实际日志为准，不能把建议写成已实现优化。若以后关闭后处理，还要单独处理 stack/fill/pile 工具内部仿真。最终导航净空、地标锁定与邻域干扰验收不应为了省装饰仿真而关闭。"""
    )
    add(
        """## 11. 资产获取、模型调用与并行边界

AssetManager.generate_assets → _retrieve_sam3d_objects → Sam3DObjects.search/select/copy_to → _create_scene_object → AssetRegistry。search 基于元数据和词项匹配排序，类别/尺寸限制参与候选；select 可用 LLM 重排 top-k。当前通常 top_k=16、parallel_workers=4，精确配置见 furniture_config 与对应阶段配置。

并行线程提交 select，全部完成后按原请求顺序消费结果并复制/登记模板，使 ID 与落盘顺序稳定。因此日志中 Registered asset A→B→C 是消费顺序，不能推断三个 LLM 选择完全串行。SAM3D Objects needs 某 tar 只表示进入需要该 shard 的路径，即使本地 tar 已完整也可能产生此日志，不能据此把全部秒数叫下载时间。

预生成资产已包含 glTF、纹理、SDF/物理参数，当前路径跳过在线网格生成、canonicalization 和重新凸分解；启动了原生 ConvexDecompositionServer 不等于每件准备资产都做凸分解。资产复制到运行目录后可独立缩放，不修改共享库或其他实例。metadata.asset_source/object_uid 可追溯原始资产。

模型分工：DeepSeek 经 OpenAI 风格接口负责 Planner、Designer、Critic、候选重排、VLM 观察相关推理与可能的会话压缩；CLIP 服务用于 AmbientCG 材质检索；HSM 用于支撑面几何提取；Blender 渲染用于提供观察图；Drake/优化求解器进行几何与物理检查；Shapely/numpy/scipy 进行确定性放线和栅格验收。资产来自预生成库，不意味着所有阶段无模型调用。

下表仅统计每份独立阶段日志中的 DeepSeek responses HTTP 200 行与 Tool called 行，未重复计入复制到 final 的 Stage 1/2 日志。单个 HTTP 请求不能仅凭 endpoint 判定是哪位 Agent，故不伪造逐 Agent 精确 API 时长。"""
    )
    add(
        table(
            ["房间", "阶段", "日志首时刻", "日志末时刻", "HTTP200行", "Tool调用行"],
            [
                [
                    r,
                    s,
                    src["first"],
                    src["last"],
                    src["http_200_responses"],
                    src["tool_calls"],
                ]
                for (r, s, _), src in zip(stages, sources)
            ],
        )
    )
    add(
        """## 12. 整屋导出、终态验收和自动导航视频

### 12.1 3D 场景如何保存

RoomScene 内保存对象局部位姿与资产路径；HouseScene.to_state_dict 返回 layout+rooms。HouseScene.assemble(cfg=cfg) 生成 combined_house/house.dmd.yaml、house_furniture_welded.dmd.yaml、house_state.json、sceneeval_state.json 与 package.xml，并通过配置驱动导出 house.blend/house.glb。当前 pipeline 明确检查 blend 和 glb 是否存在，缺一报错。历史最早样本只有原生状态后补 .blend，与当前自动导出行为不同。

house.dmd.yaml 是装配描述，不是单文件三角网格；scene_state.json 是状态与引用，不是贴图；.blend 是 Blender 工程；.glb 是便于跨工具导入的二进制 glTF 场景。模型数与场景对象数可因建筑、复合对象、材质拆网格而不同。GLB 保存可视几何/材质/变换，但不能替代含导航语义和支撑元数据的 nav_gt/scene_state。

### 12.2 0.05m 占据栅格

verifier.build_occupancy_grid 覆盖所有房间边界并标记房间外占据，墙体使用原生 room_geometry 的真实变换 bbox，利用 placed-room openings 的门位置和宽度扣除可通过的落地门洞。窗户和不足以容纳机器人高度的开口不能一律当门洞清空。所有非结构对象依据旋转三维 bbox 与 [0.03,0.60]m 切片投影入栅格。

这是包围盒保守几何，不是逐三角网格真实切片，也不是可见性图。栅格单元与障碍有正面积交集才占据，避免纯边界接触平白多占一列。minimum_clearance 计算采样点到占据格矩形的距离，使用空间索引加速。

### 12.3 路径与地标验收

sample_waypoints 对平移段按不超过 0.20m 间距采样，保留转向 yaw。hard_clearance_ok 比较 agent_radius=0.25m，safe_clearance_ok 比较 safe_distance=0.50m。passed=hard AND landmarks_complete AND blacklist_clean；safe 指标单独报告，不单独控制通过。因此 safe=false 时可能 passed=true 且 issues 有安全距离提醒。

地标须能在最终场景找到对应 object_id，且 immutable 和 nav_locked 均正确；surface 地标还要验证其 parent_surface 属于 manifest 中的 support_object_id。blacklist_clean 按当前同房间 1.50m 邻域规则检查。nav_gt 输出 instruction、profile、room map、start pose、世界 waypoints、最终地标 3D 位姿、栅格元数据和 verification。

局限：采样验收不是连续三维动力学可达性证明，不检查机器人转弯半径、非完整运动学、悬挂物高于切片处是否影响相机，也不保证目标在每一帧可见。导航指令、几何验收和渲染可见性应分别理解。

### 12.4 视频渲染新增为默认后处理

当前 pipeline 在完成导出和 verify_scene 后，以 sys.executable 子进程启动 scripts/render_nav_video.py，避免与原生 Agent 的 bpy/Drake 运行状态混用。subprocess.run(check=True) 失败会显式中断；日志位于 final/navigation_video/render.log。源码没有将 verification.passed=false 作为视频前的硬停止条件，因此不应把“产生视频”当成“验收必然成功”。

脚本读 final/anchored_plan.json 和 combined_house/house.blend。相机高 0.50m、水平朝向与路径 yaw 一致，90° 视场角、near clip=0.03m；直行 0.40m/s，原地转向 nominal 45°/s，三次 smoothstep 缓入缓出（瞬时速度不恒定）；开头静止 1 秒、终点静止 2 秒，20FPS、960×540。当前样本路径 6.35m，视频 418 帧、20.9 秒。视频运动时长由离散帧四舍/向上取整影响，不应用 6.35/0.4 单独当全部时长。

Cycles CPU、8 samples、降噪、16 threads，保留模型材质，每房间增加面积补光以便低视角看清室内。装饰灯具并不自动等于真实发光灯。源 house.blend 不覆盖；输出 MP4(H.264)、camera_trajectory.json、三个 preview PNG。preview_turn 当前取时间中点帧，不保证恰好为转弯中点。

历史这个视频是之后单独渲染，只有播放时长与文件验证，没有可信的 pipeline 渲染耗时字段；当前未来运行会在 pipeline_timings 加 room_id=__house__、stage=navigation_video 条目。视频渲染会增加总耗时，评测须分别报告场景生成耗时与视频交付耗时。"""
    )
    add(
        "## 13. Stage 5 逐承重家具处理顺序和时间窗口\n\n时间从 Populating furniture 开始，到下一件家具开始（末件到日志结尾）。包含当前家具工作流、后处理及可能清理；不是单个 LLM 推理时间。\n\n"
        + table(
            ["房间", "处理家具", "开始", "窗口结束", "窗口秒数", "证据"],
            [
                [
                    x["room_id"],
                    x["furniture_id"],
                    x["start"],
                    x["end"],
                    f"{x['seconds']:.3f}",
                    link(ROOT / x["source"], x["line"]),
                ]
                for x in furniture_windows
            ],
        )
    )
    add(
        "## 14. 逐资产模板获取记录\n\n以下覆盖日志中成功 loaded 的模板，包括最后未保留或只作为复合成员的模板。批次请求时间是共享调用起点，局部加载起点在候选选择之后；局部耗时未含整个模型决策。按记录时间全局排序，不能解释为所有选择请求串行。\n\n"
        + table(
            [
                "房间/阶段",
                "模板ID",
                "原库UID",
                "批次请求",
                "局部起点",
                "loaded",
                "局部秒",
                "证据",
            ],
            [
                [
                    a["room_id"] + "/" + a["stage"],
                    a["asset_id"],
                    a["object_uid"],
                    a["batch_request_time"],
                    a["local_load_start"],
                    a["loaded_time"],
                    a["local_load_seconds"],
                    link(ROOT / a["source"], a["line"]),
                ]
                for a in sorted(acquisitions, key=lambda a: a["loaded_time"])
            ],
        )
    )
    add(
        """## 15. 最终逐物体清单、最早落位时间与支撑关系

下面每一行来自最终 scene_state.json，因而包括 113 个最终对象，而非只列“好看的例子”。局部加载秒数匹配同房间/阶段 registry 的几何路径；共享一个模板的多个实例会重复显示同一加载耗时，统计时必须按模板去重。

首次落位来自原生工具 Successfully placed/created 的直接日志。没有匹配时写“未记录/非直接放置”，包括建筑墙、导航预放置和部分复合创建；不能用文件修改时间代替。当前对象 ID 可能在工作流中被删除后重用，所以“首次”是该 ID 在该房间日志里的最早放置事件，不保证是最终幸存生命周期的精确起点。最终坐标来自 JSON，不是首次落位坐标。最后移动/物理更新另见事件 CSV。

墙面安装关系优先看日志的 on wall 与原生放置数据，不伪造 surface 支撑；普通家具和墙体没有 parent_surface_id 是正常情况。"""
    )
    for room in state["rooms"]:
        add(
            "### 15."
            + str(list(state["rooms"]).index(room) + 1)
            + " "
            + room
            + "\n\n"
            + table(
                [
                    "对象ID",
                    "类别/阶段",
                    "资产模板",
                    "loaded",
                    "局部加载秒",
                    "最早直接落位",
                    "支撑对象/面",
                    "nav锁定",
                    "最终世界XYZ",
                ],
                [
                    [
                        o["object_id"],
                        o["object_type"] + "/" + o["stage"],
                        o["asset_id"] or "非独立模板/未匹配",
                        o["asset_loaded_time"] or "未记录",
                        o["local_load_seconds"],
                        o["first_placement_time"] or "未记录/非直接放置",
                        (o["support_object_id"] or "—")
                        + "/"
                        + (o["support_surface_id"] or "—"),
                        str(o["nav_locked"]) + "/" + o["nav_kind"],
                        [round(v, 4) for v in o["world_xyz"]],
                    ]
                    for o in objects
                    if o["room_id"] == room
                ],
            )
        )
    add(
        "## 16. 支撑关系树：承重家具 → 表面 → 小物体\n\n只列已在最终状态反查到的明确 surface 关系。空间邻近关系不等于承重或父子关系。"
    )
    groups = defaultdict(list)
    for o in objects:
        if o["support_object_id"]:
            groups[
                (o["room_id"], o["support_object_id"], o["support_surface_id"])
            ].append(o["object_id"])
    add(
        table(
            ["房间", "承重家具", "支撑面", "最终子对象"],
            [[*k, ", ".join(v)] for k, v in groups.items()],
        )
    )
    add(
        "## 17. 复合对象内部成员展开\n\n这些成员不是新增 rooms.objects 记录，不应与对象总数相加后宣称场景 JSON 有更多对象。成员 metadata.transform 沿用原生存储坐标语义，不在本报告中擅自再加一次父变换；其 world 解释应结合复合 SDF 模型结构。\n\n"
        + table(
            [
                "房间",
                "复合对象",
                "成员组/序号",
                "模板ID",
                "成员名",
                "原生记录 translation",
            ],
            [
                [
                    m["room_id"],
                    m["composite_object_id"],
                    str(m["member_group"]) + "/" + str(m["index"]),
                    m["asset_id"],
                    m["name"],
                    m["transform"].get("translation", ""),
                ]
                for m in members
            ],
        )
    )
    add(
        "## 18. 成功放置的详细时间顺序（含后来被删除的尝试）\n\n下表是工具实际成功执行顺序，不是最终对象列表；同一 ID 重建可出现多次。放置操作秒数为最近一次 Tool called 到成功行的间隔，复合对象优先使用日志显式报告的 in Ns；仅度量这次放置工具，非资产检索或整个物体生命周期，多个工具交错时不能视为严格独立性能基准。完整 Tool、异常、postprocessing 等事件见 navigation_events.csv。\n\n"
        + table(
            [
                "时刻",
                "房间/阶段",
                "对象ID",
                "当时承重家具上下文",
                "放置操作秒数",
                "执行结果与证据",
            ],
            [
                [
                    p["timestamp"],
                    p["room_id"] + "/" + p["stage"],
                    p["object_id"],
                    p["support_context"],
                    p.get("tool_to_success_seconds", ""),
                    p["message"] + " " + link(ROOT / p["source"], p["line"]),
                ]
                for p in sorted(placements, key=lambda p: p["timestamp"])
            ],
        )
    )
    add(
        "## 19. 本次物理仿真与错误证据\n\n下表是日志显式报告的仿真耗时事件，可能是子操作且可能包含同一工作流内部步骤，不能与整个 Stage 5 时长再相加；它们用于定位慢操作。警告/失败不代表最终失败，要结合之后修复和最终 verification。\n\n"
        + table(
            ["时间", "房间/阶段", "事件", "证据"],
            [
                [
                    e["timestamp"],
                    e["room_id"] + "/" + e["stage"],
                    e["message"],
                    link(ROOT / e["source"], e["line"]),
                ]
                for e in events
                if re.search(r"[Ss]imulation completed in", e["message"])
            ],
        )
    )
    errors = [
        e
        for e in events
        if e["level"] == "ERROR" and not "No active trace" in e["message"]
    ]
    add(
        "### 19.1 实际错误行（不包含通用 No active trace 提示）\n\n"
        + table(
            ["时间", "阶段", "错误摘要", "证据"],
            [
                [
                    e["timestamp"],
                    e["stage"],
                    e["message"][:400],
                    link(ROOT / e["source"], e["line"]),
                ]
                for e in errors
            ],
        )
    )
    add(
        """## 20. 文件契约与恢复边界

| 产物 | 输入来源/写入时刻 | 下游消费者 |
| --- | --- | --- |
| stage1/blueprint.json | Stage 0 结构化语义 | Stage 1 生成与放线、人工复查 |
| stage1/layout_attempt_N/house_layout.json | 原生建筑 Agent | 几何提取器、Stage 2 HouseLayout |
| stage1/anchored_plan.json | 确定性放线 | Stage 2–5、verifier、视频 |
| stage1/corridor_preview.png | 房间+路径+锚点 | 人工几何验收 |
| stage2/scene_state.json | 家具阶段全房间状态 | --stage2-dir 恢复 |
| stage2/stage2_manifest.json | 优先关键物真实ID | Stage 3–5 锁定与 surface 地标 |
| final/room_*/stage*/stage.log | 各阶段运行 | 时序/调用/失败重建 |
| final/scene_state.json | 最终原生房间状态 | 导出、验收、重建场景 |
| final/combined_house/house.blend / house.glb | 整屋装配 | Blender / glTF 工具 |
| final/nav_gt.json | 终态验收 | 导航训练/评测、可追溯标签 |
| final/occupancy_grid.npy | 高度切片光栅化 | 二维碰撞评测 |
| final/final_verify.png | 栅格+路径+地标 | 人工终态验收 |
| final/navigation_video/robot_navigation.mp4 | 相机路径渲染 | 视频检查与展示 |
| final/navigation_video/camera_trajectory.json | 每帧位置与yaw | 相机真值/复现 |
| final/pipeline_timings.json | 阶段单调时钟 | 性能评估（旧运行字段较少） |
| full_pipeline_summary.log | 当前汇总器 | 摘要，不替代原始日志 |

继续生成时复制 Stage 2 到独立 final，重新基准化绝对资产路径和 glTF 相对 URI；不能在源 checkpoint 内直接覆盖。合并布局中的房间中心偏移加到对象位姿，避免所有房间家具重叠在局部原点。新视频渲染不修改源 blend。

清理旧 outputs 后仍保留当前 nav_natural_demo 与测试依赖的 nav_blueprints、nav_stage1/sample_02、nav_stage2/sample_02。本报告不依赖已删除的旧餐厅原始输出；原有旧报告可作为历史记录，但不再用无法重查的数据推导当前实测结论。"""
    )
    add(
        """## 21. 可直接使用的运行命令

```bash
cd /home/lifan/diffusion-mnist-main/scenesmith

# 单房间或跨房间都由语义蓝图决定；新运行包含自动视频
.venv/bin/python -m scenesmith.navigation.pipeline \\
  --prompt "从玄关直走穿过门进入客厅，左转直走，在落地灯前面停下" \\
  --out-dir outputs/nav_pipeline/new_scene \\
  --robot-height 0.6 --safe-distance 0.5 --min-door-width 1.2

# 跳过 Stage 0；不要引用已经清理的旧 outputs 路径
.venv/bin/python -m scenesmith.navigation.pipeline \\
  --blueprint outputs/nav_natural_demo/stage1/blueprint.json \\
  --out-dir outputs/nav_pipeline/from_blueprint

# 只从家具完成后续跑；仍会执行 Stage 3–5、导出、验收和视频
.venv/bin/python -m scenesmith.navigation.pipeline \\
  --stage2-dir outputs/nav_natural_demo/stage2 \\
  --out-dir outputs/nav_pipeline/resumed

# 已有完整场景，只重新拍视频（不重新生成家具）
.venv/bin/python scripts/render_nav_video.py \\
  --final-dir outputs/nav_natural_demo/final \\
  --camera-height 0.50 --speed 0.40 --turn-speed 45 \\
  --fps 20 --width 960 --height 540

# 先渲染三个检查画面
.venv/bin/python scripts/render_nav_video.py \\
  --final-dir outputs/nav_natural_demo/final --preview-only

# 重新生成本说明文档及机器可读证据，不调用模型 API
.venv/bin/python scripts/build_navigation_pipeline_documentation.py
```

机器人参数覆盖不是重新规划全部场景的同义词。--stage2-dir 修改 safe_distance 会重建 keepout 多边形，但已生成家具不自动重新执行 Stage 2；后续硬检查可因新净空更严而拒绝。min_door_width 需检查已有门洞。相机高度未作为 pipeline CLI 的单独选项暴露，默认由自动渲染调用固定为本次参数；独立视频脚本可覆盖。

多场景可用独立进程和不同 out-dir，但当前没有统一批处理调度、GPU隔离与所有共享端口/缓存并发验收；不能仅凭资产检索有4线程就称支持稳定多场景并行。"""
    )
    add(
        """## 22. 性能评估建议与本次可以确认的瓶颈

至少分别报告：① Prompt→最终 scene/GT；② 单独视频渲染；③ 总交付时间；④ 最终对象数、复合成员数、资产模板数；⑤ 路径通过率和最小净空；⑥ 模型调用计数与冷/热缓存状态。不能把后补视频播放时长当渲染耗时，也不能把加载模板平均秒数当整场生成速度。

当前样本客厅 Stage 5 明显占比最高。优先检查逐家具窗口、批量请求间隔、重复 observe/critique、stack重建、显式 Simulation completed 时间。若做快速导航模式，应在相同指令与相同输出质量口径下对比，可减少背景小物体、关闭每家具投影/沉降、限制复杂堆叠，保留导航地标、真实走廊切片和终态验收；这些是候选优化，不在本报告中宣称已经生效。

CPU 视频成本独立于资产生成成本：本脚本每帧Cycles低采样渲染仍需若干时间，418帧需要逐帧计算，未来可以研究 persistent data、GPU渲染或降低分辨率/帧率，但更改后必须同时记录渲染设置，不能与旧视频质量混比。

## 23. 全部证据与再生成说明

配套文件：

- navigation_pipeline_evidence.json：包含阶段摘要、日志 SHA256、资产、对象、成员、事件和逐家具窗口。
- navigation_objects.csv：逐最终对象的本地/世界位置、支撑、锁定、资产匹配和时间。
- navigation_asset_times.csv：模板获取批次、局部加载区间、UID与原始行号。
- navigation_events.csv：工具调用、成功操作、物理阶段和异常事件，可按时间或房间排序。
- navigation_composite_members.csv：stack、filled_container等成员展开。

这些附件位于 docs/，只包含证据记录，不复制网格、纹理、权重、凭据或整个输出库。记录的原始日志行号可直接定位。Word 版以可检索文本呈现同一内容；Markdown 中的相对源码/日志链接适合仓库内阅读。"""
    )
    add(
        table(
            ["原始日志", "SHA256", "日志行数"],
            [[link(ROOT / s["path"]), s["sha256"], s["lines"]] for s in sources],
        )
    )
    modules = [
        "navigation/pipeline.py",
        "navigation/planner.py",
        "navigation/schema.py",
        "navigation/stage1_runner.py",
        "navigation/corridor_anchor.py",
        "navigation/stage2_runner.py",
        "navigation/stage2_constraints.py",
        "navigation/stage35_constraints.py",
        "navigation/verifier.py",
        "agent_utils/asset_manager.py",
        "agent_utils/sam3d_objects.py",
        "floor_plan_agents/stateful_floor_plan_agent.py",
        "furniture_agents/stateful_furniture_agent.py",
        "wall_agents/stateful_wall_agent.py",
        "ceiling_agents/stateful_ceiling_agent.py",
        "manipuland_agents/stateful_manipuland_agent.py",
        "agent_utils/physical_feasibility.py",
        "agent_utils/house.py",
    ]
    symbols = []
    for m in modules:
        p = ROOT / "scenesmith" / m
        tree = ast.parse(p.read_text())
        for n in tree.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                symbols.append([m, n.name, link(p, n.lineno)])
            if isinstance(n, ast.ClassDef):
                for f in n.body:
                    if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
                        not f.name.startswith("_")
                        or any(
                            k in f.name
                            for k in [
                                "run",
                                "create",
                                "retrieve",
                                "place",
                                "export",
                                "setup",
                                "finalize",
                            ]
                        )
                    ):
                        symbols.append([m, n.name + "." + f.name, link(p, f.lineno)])
    add(
        "## 24. 当前源码函数索引（自动读取 AST，避免过期手写行号）\n\n"
        + table(["模块", "函数/方法", "当前源码位置"], symbols)
    )
    add(
        """## 25. 逐阶段输入、输出与触发模型的精确契约

| 阶段 | 直接输入 | 持久化输出 | 触发模型/工具的时机 | 不由本阶段决定的事情 |
| --- | --- | --- | --- | --- |
| Stage 0 | instruction、RobotProfile、system prompt | stage1/blueprint.json | plan 发起结构化规划；失败反馈重试 | 不创建建筑网格，不选真实家具实例 |
| Stage 1 Layout | blueprint.layout_prompt_en、门宽和模式配置 | house_layout.json、room_geometry、floor glTF/SDF、floor_plan.blend、配置和日志 | native Planner→Designer→Critic；创建/调整房间、门窗和材料 | 不将自然语言运动长度直接当建筑最终尺寸 |
| 放线 | NavBlueprint、真实 Layout2D | AnchoredNavPlan、corridor_preview | 无LLM，Shapely几何积分与候选搜索 | 不会自动生成阻挡家具网格 |
| Stage 2 预放置 | world anchors、blocking_zones、layout、asset_manager | 锁定地标/承重家具/阻挡实例、manifest | query/尺寸请求、SAM3D候选LLM重排、原生放置 | surface目标本体留到Stage 5 |
| Stage 2 背景家具 | 已有关键物RoomScene、room.prompt、局部导航约束、检索配置 | 家具checkpoint、registry、全屋scene_state、preview | Planner组织设计批次，Designer检索/摆放，Critic观察/修正 | 锁定物不能随设计修改 |
| Stage 3 | 该房间家具+建筑+导航锁定与局部约束 | wall_mounted对象、stage状态与日志 | 墙面Designer/Critic、资产选择、observe | 不替代Stage 2重摆关键家具 |
| Stage 4 | 当前房间家具、墙面与建筑 | ceiling_mounted对象 | 原生天花板Agent、资产与放置工具 | 不重写导航蓝图 |
| Stage 5 目标预放置 | surface landmark、support_object_id、支撑面 | 最终目标object_id/位姿/锁定记录 | 提取支撑面、尺寸推理、资产检索、原生surface工具 | 本次floor目标不经过这条分支 |
| Stage 5 背景小物体 | 完整房间Scene、VLM选家具结果、每家具表面和邻居上下文 | manipuland/复合对象、各家具checkpoint、scores | 每家具独立Agent循环、重排、observe、stack/arrangement、物理后处理 | 不将所有小物体作为一个单次LLM输出 |
| 整屋装配 | HouseScene(layout+rooms)、各mesh/SDF和纹理 | DMD、house_state、SceneEval、blend、glb | native导出服务与Blender导入保存；不需要LLM重新设计 | 可视文件不等价导航GT |
| 终态验收 | 最终scene_state、plan、manifest | occupancy_grid、nav_gt、final_verify | 确定性Python光栅化和距离计算，无LLM | 不证明连续动力学/摄影可见性 |
| 视频 | 已导出house.blend、anchored_plan、固定相机运动参数 | MP4、camera_trajectory、预览、render.log | bpy/Cycles逐帧渲染，无外部API | 不重新放家具、不覆盖原blend |

### 25.1 Agent之间实际传递的对象

Planner是工具调用调度者，Designer负责提出和执行设计操作，Critic输出评分与修正意见；SceneAnalyzer负责在Stage 5先选择待装饰家具及相邻语境。Planner调用request_initial_design进入Designer，必要时request_critique进入Critic，再触发设计更改。共享的是运行中的RoomScene、原生资产registry、渲染缓存与会话/checkpoint；不是每个Agent各自维护互不相干的场景副本。

渲染图在observe或Critic需要观察时产生；纯几何检查与JSON状态查询不等于一次VLM图像推理。AssetManager内部候选重排也是模型调用，但不是新建一个“家具Agent”。同一请求可对应多个API往返，因此日志HTTP次数、Agent轮数、物体数量三者不相等。

### 25.2 关系类型不能混用

房间包含关系由rooms和room_id_map表达；门连通关系由room_a/room_b与实际开口表达；运动顺序由seg_id表达；地标语义关系由anchor_seg_id/relation表达；真实承重关系由placement_info.parent_surface_id反查support_object_id；复合成员由metadata展开；墙面安装由wall工具日志/几何表达；“沙发旁边的边几”“茶几面向沙发”等设计关系可能只存在Prompt/上下文与最终空间位置，不一定有永久的显式edge字段。报告只把有结构证据的关系标为确定性关系。
"""
    )
    add(
        "## 26. 本次 Stage 0 完整蓝图与实际布局 Prompt\n\n以下是持久化真实输入，便于把指令、语义段和最终世界路径逐项对照。\n\n```json\n"
        + json.dumps(read(RUN / "stage1/blueprint.json"), ensure_ascii=False, indent=2)
        + "\n```\n\n实际传给 Layout 的 Prompt：\n\n```text\n"
        + (RUN / "stage1/layout_attempt_1/layout_prompt.txt").read_text()
        + "\n```"
    )
    add(
        "## 27. 本次建筑材质实值与保存后的房间提示词\n\n"
        + table(
            ["room_id", "墙面材质ID", "地面材质ID"],
            [
                [
                    rid,
                    m.get("wall_material", {}).get("material_id"),
                    m.get("floor_material", {}).get("material_id"),
                ]
                for rid, m in state["layout"].get("room_materials", {}).items()
            ],
        )
    )
    for rid, room in state["rooms"].items():
        add(
            "### "
            + rid
            + " 最终 text_description\n\n此字段是保存后的房间提示文本，不等于全部会话消息；各Agent还会动态加入工具说明、图像、任务和当前状态。\n\n```text\n"
            + room.get("text_description", "")
            + "\n```"
        )
    content = "\n\n".join(parts) + "\n"
    target = DOCS / "scenesmith_pipeline_documentation.md"
    target.write_text(content)
    # Keep the older root copy in sync only when it actually exists.
    root_copy = ROOT / "scenesmith_pipeline_documentation.md"
    if root_copy.is_file():
        root_copy.write_text(content)
    make_docx(content, DOCS / "scenesmith_pipeline_documentation.docx")
    print(
        json.dumps(
            {
                "markdown": str(target),
                "characters": len(content),
                "lines": len(content.splitlines()),
                "final_objects": len(objects),
                "asset_load_records": len(acquisitions),
                "placement_events": len(placements),
                "events": len(events),
                "composite_members": len(members),
                "recorded_stage_seconds": total,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
