import ast
import hashlib
import json
import re
import xml.etree.ElementTree as ET
import zipfile

from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs"
OLD = "2026-11-21/22-03-08"
NEW = "2026-11-24/13-29-54"
STAMP = "%Y-%m-%d %H:%M:%S,%f"


def duration(s):
    h, m, x = s.split(":")
    return int(h) * 3600 + int(m) * 60 + float(x)


def fmt(s):
    s = round(s)
    return f"{s//3600:02d}:{s%3600//60:02d}:{s%60:02d}"


def collect(run):
    root = ROOT / "outputs" / run
    p = root / "experiment.log"
    lines = p.read_text().splitlines()
    full = (root / "scene_000/scene.log").read_text().splitlines()
    stages = {}
    windows = {}
    sources = {}
    markers = [
        ("户型设计", "House layout generated in"),
        ("家具布置", "Furniture added to room"),
        ("墙面物体", "Wall objects added to room"),
        ("天花板物体", "Ceiling objects added to room"),
        ("小物体", "Manipulands added to room"),
    ]
    for name, marker in markers:
        i, line = next((i, l) for i, l in enumerate(lines, 1) if marker in l)
        seconds = duration(line.rsplit(" in ", 1)[1])
        end = datetime.strptime(line[:23], STAMP)
        stages[name] = seconds
        windows[name] = (end - timedelta(seconds=seconds), end)
        sources[name] = {"log": str(p.relative_to(ROOT)), "line": i, "record": line}
    i, line = next(
        (i, l) for i, l in enumerate(lines, 1) if "Final post-processing completed" in l
    )
    stages["最终物理后处理"] = float(re.search(r"in ([\d.]+) seconds", line)[1])
    sources["最终物理后处理"] = {
        "log": str(p.relative_to(ROOT)),
        "line": i,
        "record": line,
    }
    i, line = next(
        (i, l)
        for i, l in enumerate(lines, 1)
        if "Scene generation completed successfully in" in l
    )
    total = duration(line.rsplit(" in ", 1)[1])
    sources["合计"] = {"log": str(p.relative_to(ROOT)), "line": i, "record": line}
    stages["衔接、阶段保存与导出等"] = total - sum(stages.values())
    waits = {k: 0.0 for k in stages}
    pending = {}
    spans = []
    for i, line in enumerate(lines, 1):
        m = re.search(r"SAM3D Objects needs (\S+) in (\S+\.tar)", line)
        if m:
            pending[m[1]] = (datetime.strptime(line[:23], STAMP), m[2], i)
        if "Prepared SAM3D object loaded:" in line:
            uid = line.rsplit(" -> ", 1)[-1]
            if uid in pending:
                start, shard, source_line = pending.pop(uid)
                end = datetime.strptime(line[:23], STAMP)
                seconds = (end - start).total_seconds()
                if seconds > 60:
                    name = next(
                        n
                        for n in ["家具布置", "墙面物体", "天花板物体", "小物体"]
                        if windows[n][0] <= start <= windows[n][1]
                    )
                    waits[name] += seconds
                    spans.append(
                        dict(
                            asset=uid,
                            shard=shard,
                            start=str(start),
                            end=str(end),
                            seconds=seconds,
                            stage=name,
                            start_line=source_line,
                            end_line=i,
                        )
                    )
    api = {}
    for name, (a, b) in windows.items():
        api[name] = sum(
            "HTTP Request: POST https://api.deepseek.com" in l
            and "200 OK" in l
            and a <= datetime.strptime(l[:23], STAMP) <= b
            for l in full
        )
    state_path = next(
        root.glob("scene_000/room_*/scene_states/final_scene/scene_state.json")
    )
    state = json.loads(state_path.read_text())
    result = dict(
        run=run,
        stages_seconds=stages,
        download_estimates_seconds=waits,
        total_seconds=total,
        api_success_by_stage=api,
        api_success_scene_log=sum(
            "HTTP Request: POST https://api.deepseek.com" in l and "200 OK" in l
            for l in full
        ),
        api_success_experiment_log=sum(
            "HTTP Request: POST https://api.deepseek.com" in l and "200 OK" in l
            for l in lines
        ),
        sources=sources,
        download_intervals=spans,
        counts=dict(Counter(o["object_type"] for o in state["objects"].values())),
        object_count=len(state["objects"]),
        collision_compute_count=len(
            re.findall(
                r"Computed scene collisions in ([\d.]+) seconds", "\n".join(lines)
            )
        ),
        collision_compute_seconds=sum(
            float(x)
            for x in re.findall(
                r"Computed scene collisions in ([\d.]+) seconds", "\n".join(lines)
            )
        ),
        collision_reuse=sum("Reusing collision results" in l for l in lines),
        drake_reuse=sum("Reusing Drake collision diagram" in l for l in lines),
        blender_reuse=sum("Reusing Blender export server" in l for l in lines),
        batch4=sum("SAM3D batch retrieval used 4 workers" in l for l in lines),
        windows={k: [str(a), str(b)] for k, (a, b) in windows.items()},
    )
    return result


old, new = collect(OLD), collect(NEW)
index = {}
referenced = {}


def F(file, qual):
    p = ROOT / file
    if file not in index:
        mapping = {}

        def walk(node, prefix=""):
            for child in getattr(node, "body", []):
                if isinstance(
                    child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
                ):
                    key = prefix + child.name
                    mapping[key] = child.lineno
                    walk(child, key + ".")

        walk(ast.parse(p.read_text()))
        index[file] = mapping
    assert qual in index[file], (file, qual)
    key = (file, qual)
    if key not in referenced:
        referenced[key] = f"S{len(referenced)+1:02d}"
    return f"`{qual}()`〔{referenced[key]}〕"


E = "scenesmith/experiments/indoor_scene_generation.py"
B = "scenesmith/agent_utils/base_stateful_agent.py"
A = "scenesmith/agent_utils/asset_manager.py"
S = "scenesmith/agent_utils/sam3d_objects.py"
R = "scenesmith/agent_utils/rendering.py"
P = "scenesmith/agent_utils/physical_feasibility.py"
C = "scenesmith/agent_utils/performance_cache.py"
HOUSE = "scenesmith/agent_utils/house.py"
ROOM = "scenesmith/agent_utils/room.py"

stage_rows = []
compare = []
api_rows = []
for name, sec in new["stages_seconds"].items():
    win = new["windows"].get(name)
    interval = (
        (win[0][11:19] + "—" + win[1][11:19])
        if win
        else (
            "14:29:05—14:38:49"
            if name == "最终物理后处理"
            else "分散在阶段之间及最后导出"
        )
    )
    stage_rows.append(
        f'| {name} | {interval} | {fmt(sec)} | {sec/new["total_seconds"]*100:.1f}% |'
    )
    baseline = old["stages_seconds"][name] - old["download_estimates_seconds"][name]
    change = (baseline - sec) / baseline * 100
    compare.append(
        f'| {name} | {fmt(old["stages_seconds"][name])} | {fmt(baseline)} | {fmt(sec)} | {"缩短" if change>=0 else "增加"} {abs(change):.1f}% |'
    )
for name in new["api_success_by_stage"]:
    api_rows.append(
        f'| {name} | {old["api_success_by_stage"][name]} | {new["api_success_by_stage"][name]} |'
    )
net_old = old["total_seconds"] - sum(old["download_estimates_seconds"].values())
counts_table = "\n".join(f"| {name} | {n} |" for name, n in new["counts"].items())
md = f"""# SceneSmith 当前室内生成全流程说明

版本日期：2026-11-25。范围：本工作区当前的 SAM3D Objects 成品库餐厅流程。交付形式：Markdown 与 Word，正文内容一致。

## 1. 阅读范围与结论

本文说明从自然语言需求到可在 Blender 打开的完整场景，逐步列出主函数、模型调用时机、Agent 分工、输入输出、物理检查、渲染与各阶段耗时。函数编号〔Sxx〕对应末尾的源码路径和行号。本文覆盖实际主路径和关键工具，不逐行枚举所有数学辅助函数。

耗时主样本是 `outputs/{NEW}/`：该次完整生成成功，餐厅最终导出时间为 2026-11-24 14:41:53，场景流程完成时间为 14:41:54，场景生成耗时为 **{fmt(new['total_seconds'])}**。实验外层还包含配置与服务初始化、关闭等工作，日志记录外层耗时 `01:11:59.360708`。两者起止范围不同，不能混用。

对照样本是 `outputs/{OLD}/`，首次完整生成总计 **{fmt(old['total_seconds'])}**，其中约 **{fmt(sum(old['download_estimates_seconds'].values()))}** 是分片下载和伴随加载等待。扣除这一估算区间后约 **{fmt(net_old)}**。本次相对减少约 **{fmt(net_old-new['total_seconds'])}**，缩短约 **{(net_old-new['total_seconds'])/net_old*100:.1f}%**，不是把十倍以上的缓存收益都归入程序优化。

11 月 24 日晚间新代理试跑未留下完整成功记录，不用于统计完整生成时间。代理开关是在主样本之后添加的；本文会说明当前启动方式，但不把代理切换计作这次效率提升。

### 1.1 当前需求原文

> A dining room with a long table set for 12 people. Each setting has a small plate stacked on a large plate, a glass, a fork, and a knife.

本次没有给该提示词额外加木纹、墙面描述。材质检索由配置启用，具体描述由户型 Agent 在运行中提出。本文不修改提示词、不重新生成场景，也不发起付费 API 请求。

### 1.2 当前真正使用的资源

| 内容 | 当前来源或执行方 | 是否在本地执行 |
|---|---|---|
| 规划、设计、评审、部分视觉分析、资产候选重排、会话摘要 | DeepSeek API，配置模型名 `deepseek-flash` | 否，服务器调用远端 API |
| 物体成品资产 | `nepfaff/scenesmith-sam3d-objects` 固定版本 | 本地检索和加载，缺文件时才下载 |
| 墙面与地板材质 | ambientCG 本地贴图库与预计算 CLIP 索引 | 是 |
| 材质语义检索 | OpenCLIP `ViT-H-14-378-quickgelu`，`dfn5b` 权重 | 是，通常使用 GPU |
| 几何、碰撞、约束求解和物理仿真 | Python 工具、FCL/Drake 等 | 是，以 CPU 计算为主 |
| 观察图像和 Blender 场景导出 | Drake 场景桥接与 Blender 服务 | 是 |

“SAM3D Objects”在这里指重建好的成品对象库，不是在每次生成时运行 Meta SAM3D 重建模型。耗时样本中的四个物体布置阶段都使用此来源，未启用替补。2026-11-25 起当前配置新增 HSSD 自动补检：SAM3D 无候选，或选择器明确返回无合适对象时，转向 HSSD。Objaverse 尚未接入此补检链。继承配置名称包含 HSSD 本身不会启用该功能；当前通过 `sam3d_objects.fallback_source: hssd` 显式启用。

## 2. 从入口到结果的总调用链

```text
run_sam3d_objects.sh
  → main.run：选择 DeepSeek、传递性能开关
  → run_local：合成配置、建立日志、构建实验
  → generate_scenes：启动必要服务、读取 prompt
  → _generate_single_scene
      → _generate_floor_plan_worker（独立子进程）
          → 户型 Planner / Designer / Critic
          → ambientCG 检索、墙地面与门窗几何
      → _run_sequential_room_generation
          → _generate_room
              → 家具 Planner / Designer / Critic
              → 家具物理后处理与检查点
              → 墙面物体 Planner / Designer / Critic
              → 天花板物体 Planner / Designer / Critic
              → 小物体：选支撑家具 → 逐家具工作流
              → 最终防穿透投影 + 正向仿真
              → 单房间最终状态与 Blender 导出
      → HouseScene.assemble：合并阶段快照和最终场景
  → 服务清理；检查进程是否真正退出
```

该样本是一个房间，因此房间串行执行。五个阶段也按先后依赖执行。4 路并行只发生在同一批独立的物体候选选择，不代表五个 Agent 同时修改一个场景。

## 3. 启动、配置继承与服务准备

### 3.1 入口和配置解析

启动脚本是 [scripts/run_sam3d_objects.sh](../scripts/run_sam3d_objects.sh)。它切换到项目目录，确认已保存的 DeepSeek 凭据可用，设置可见 GPU、Matplotlib 缓存、代理绕过本机地址、Hugging Face 下载参数，再启动 `main.py`。凭据通过本地私有文件或环境变量加载；本文不记录任何 Key。

主要函数：{F('main.py','run')} 设置 provider 与传给子进程的性能开关；{F('main.py','run_local')} 解析配置、创建输出和日志、保存 `resolved_config.yaml`；{F('scenesmith/experiments/base_experiment.py','BaseExperiment.exec_task')} 分派 `generate_scenes` 任务。

配置继承顺序为：

```text
config_sam3d_objects_158.yaml
  → config_hssd_navigation.yaml
    → config_deepseek.yaml
      → config.yaml 与各 Agent / experiment 基础配置
```

各层 `defaults` 中 `_self_` 的位置决定覆盖顺序。当前顶层文件覆盖了四个阶段的物体来源，也把 `floor_plan_agent.materials.use_retrieval_server` 设为 `true`。未覆盖的通用设置继续继承。`resolved_config.yaml` 是某次运行的最终配置证据，比只看一个源 YAML 更可靠。

| 当前重要配置 | 含义 |
|---|---|
| `start_stage: floor_plan`、`stop_stage: manipuland` | 执行完整五阶段 |
| `floor_plan_agent.mode: room` | 单房间模式，当前是餐厅 |
| `general_asset_source: sam3d_objects` | 家具、墙面、天花板、小物体均检索成品库 |
| `top_k: 16`、`llm_rerank: true` | 程序召回最多 16 个候选，再调用 DeepSeek 选 ID |
| `parallel_workers: 4` | 同批独立候选选择最多 4 路 |
| `router.enabled: false` | 当前成品库路径不走通用资产路由策略 |
| `max_critique_rounds: 1` | 五阶段保留评审改进预算；不等于每阶段只有一次 API 调用 |
| `experiment.materials_retrieval_server.data_path: data/materials` | 材质实际贴图目录，位于 experiment 的检索服务配置下 |
| `embeddings_path: data/materials/embeddings` | 材质向量索引目录 |

### 3.2 实验与服务启动

{F(E,'IndoorSceneGenerationExperiment.generate_scenes')} 读取 YAML 中的 prompt，确定阶段和并行方式，依次调用各来源的服务启动逻辑，再运行场景生成。{F(E,'IndoorSceneGenerationExperiment._start_materials_server')} 在需要材质检索时建立本机服务，默认端口 `7008`。

当前 SAM3D 成品路径不需要启动在线 SAM3D 重建服务，也没有重新生成参考图片。虽然部分 Agent 基类仍可能启动 Blender 验证服务或凸分解服务，当前成品资产分支复用已有 SDF 和碰撞体，不执行那套重新清理、重建和凸分解流程。

材质服务通过 {F('scenesmith/agent_utils/materials_retrieval_server/server_manager.py','MaterialsRetrievalServer.start')} 启动，读取索引并提供本机 HTTP 接口。服务日志中“ready”不代表所有神经网络推理已经预热；当前 CLIP 模型由第一次文本查询触发实际加载，应以 `Loaded OpenCLIP model` 等记录确认。

### 3.3 代理的边界

当前脚本可接受 `SCENESMITH_PROXY_URL=http://10.5.25.98:7897`，为该脚本及子进程设置 HTTP/HTTPS 代理；不会修改其他进程的环境。`127.0.0.1` 和 `localhost` 被放入代理绕过名单，所以 Blender、材质服务等本机通信直接连接。

代理只参与联网，不参与本地碰撞和渲染。DeepSeek 本身不强制要求代理，但该服务器此前直连超时。若代理依赖电脑或 SSH 隧道，关闭电脑仍会影响任务；使用独立服务器代理后，还必须保证该代理本身持续可用。

## 4. 五个阶段 Agent 与内部角色

“五个 Agent”是五个业务阶段，不是只有五次模型调用。每个阶段内部通常各有一组 Planner、Designer、Critic，均由当前配置的 DeepSeek 模型承担不同角色。

| 阶段 Agent | 主入口 | 负责什么 | 不负责什么 |
|---|---|---|---|
| 户型 `floor_plan_agent` | `generate_house_layout` | 房间尺寸、墙体、门窗、连接关系、墙地面材质与几何 | 不负责往墙上挂装饰物 |
| 家具 `furniture_agent` | `add_furniture` | 桌椅、柜子、落地灯等大件的选择和摆放 | 不逐个摆餐具 |
| 墙面 `wall_agent` | `add_wall_objects` | 挂画、镜子、钟、壁灯等墙面安装物体 | 不决定墙体基础材质 |
| 天花板 `ceiling_agent` | `add_ceiling_objects` | 吊灯、吸顶灯等天花板安装物体 | 不生成在线重建模型 |
| 小物体 `manipuland_agent` | `add_manipulands` | 在指定支撑面放置餐具、花瓶、装饰物，处理叠放和容器组合 | 不把全部物体无约束地一次撒入房间 |

内部角色分工：

- **Planner**：组织初始设计、评审、修改和完成条件；调用 `request_initial_design`、`request_critique`、`request_design_change` 等工具。它不是物理求解器。小物体阶段 Planner 还可访问部分直接设计工具，不能把三种角色理解为绝对互斥权限。
- **Designer**：把需求变成实际工具调用，例如生成资产请求、设定房间尺寸、摆放物体、移动物体、观察和检查。
- **Critic**：读取状态、观察图像、调用只读检查工具，返回结构化评分和修改意见。Critic 不等同于 Drake，也不是单纯读一张最终图后打分。

公共框架 {F(B,'BaseStatefulAgent._create_planner_tools')} 建立工作流工具；{F(B,'BaseStatefulAgent._request_initial_design_impl')} 运行初始 Designer；{F(B,'BaseStatefulAgent._request_critique_impl')} 执行评审与评分保存；{F(B,'BaseStatefulAgent._request_design_change_impl')} 执行改进；{F(B,'BaseStatefulAgent._finalize_scene_and_scores')} 处理最终评审、评分与必要的检查点回退。

运行 Designer、Planner、Critic 的关键模型入口是 Agents SDK 的 `Runner.run`。它可能经历多轮“模型返回工具调用 → 本地执行 → 把结果交回模型”，而不是调用一次模型就生成完整房间。

### 4.1 模型具体在什么时候调用

| 位置 | 输入 | 模型/计算 | 输出 |
|---|---|---|---|
| Planner 工作流决策 | prompt、当前任务、上次结果 | DeepSeek | 下一步调用哪个工具或哪个角色 |
| Designer 设计与修改 | 场景状态、候选资产、工具反馈；按需含图像 | DeepSeek | 摆放、移动、检索、观察等工具调用 |
| Critic 评审 | 当前状态、渲染图、检查结果 | DeepSeek | 结构化分数、问题和改进建议 |
| 成品资产候选重排 | 名称、描述、尺寸、最多 16 个候选 UID | DeepSeek，当前是文字候选而非逐个看模型图片 | 一个存在的 UID，或拒绝合适性 |
| 选择要布置小物体的家具 | 场景图、家具列表、原始需求 | DeepSeek 视觉分析 | 家具 ID、必需/可选物品和风格约束 |
| 选择邻近上下文家具 | 距离过滤后的候选与场景信息 | 按当前上下文开关调用 DeepSeek | 当前桌面观察时要包含的椅子等 |
| 历史会话摘要 | 较早的对话文本 | DeepSeek，沿用当前 Agent 模型 | 压缩后的上下文 |
| ambientCG 文本语义查询 | 如“oak wood floor” | 本地 CLIP 文本编码 + 向量相似度 | 材质候选 ID |
| 支撑面、碰撞、投影、仿真、渲染 | 几何、位姿、物理参数 | 本地程序、Drake、Blender | 数值结果或图像；这些计算本身不调用 LLM |

模型路由由 {F('scenesmith/utils/llm_provider.py','agent_model')} 与 `llm_client_kwargs` 决定，底层通过 OpenAI 兼容客户端访问 DeepSeek；库名包含 `openai` 不等于在调用 OpenAI 模型。同步视觉/候选分析走 {F('scenesmith/agent_utils/vlm_service.py','VLMService.create_completion')}。会话摘要走 {F('scenesmith/agent_utils/turn_trimming_session.py','TurnTrimmingSession._summarize_turn')}，其请求也应计入成功 API 记录，不能漏算。

### 4.2 评审输出、重试和回退

{F(B,'BaseStatefulAgent._run_critic_with_retries')} 针对 Critic 的结构化 JSON 解析失败最多尝试三次，要求重新返回完整且符合 schema 的评分。这里重跑的是只读评审，不会再次复制摆放家具。认证、连接等其他异常不属于这项 JSON 重试的覆盖范围；API 客户端自身可能另有短重试，仍可能最终退出。

评审结果会保存到 scores.yaml。框架比较前后分数，并根据配置决定是否恢复较好检查点；场景从上次评审后没有变化时，可以跳过重复的最终评审。这些机制说明一次“评审改进轮数1”仍可能包含初评、修改、终评及重试等多次模型交互，不能按五阶段乘一来估算 API 次数。

## 5. 阶段一：户型、门窗和材质

**实际耗时：{fmt(new['stages_seconds']['户型设计'])}；完整场景日志记录 55 次成功 DeepSeek 请求。** 其中包含角色交互、设计修改、检查、几何生成和导出，不是纯 LLM 等待时间。

入口 {F(E,'_generate_floor_plan_worker')} 在独立子进程中创建户型 Agent；核心是 {F('scenesmith/floor_plan_agents/stateful_floor_plan_agent.py','StatefulFloorPlanAgent.generate_house_layout')}。

执行步骤：

1. 初始化 `HouseLayout`，设置输出位置和原始需求，创建 Planner、Designer、Critic 及其工具。
2. Designer 通过 {F('scenesmith/floor_plan_agents/tools/floor_plan_tools.py','FloorPlanTools._generate_room_specs_impl')} 等工具提出房间尺寸和规格。门窗分别由 `DoorWindowMixin` 中的实现处理；多房间连接能力存在，但主样本只有一个餐厅。
3. 通过 {F('scenesmith/floor_plan_agents/tools/floor_plan_tools.py','FloorPlanTools._get_material_impl')} 检索材质，再用 {F('scenesmith/floor_plan_agents/tools/floor_plan_tools.py','FloorPlanTools._set_room_materials_impl')} 设置房间材料。
4. `validate`、ASCII 或图像观察支持 Critic 检查尺寸、连接、开口和布局约束，Planner 决定修改或结束。
5. {F('scenesmith/floor_plan_agents/stateful_floor_plan_agent.py','StatefulFloorPlanAgent._generate_all_room_geometries')} 生成墙、地板、门窗几何，内部调用 `_generate_room_geometry`、`_generate_single_wall`、`_generate_floor_geometry` 等方法，保存户型和房间资源。
6. 输出 `house_layout.json`、`floor_plans/` 下的几何、渲染和户型导出，随后交给房间物体流程。

### 5.1 ambientCG 候选如何产生

{F('scenesmith/floor_plan_agents/tools/materials_resolver.py','MaterialsResolver.get_material')} 在开启检索时调用 `_get_from_server`，通过 `MaterialsRetrievalClient.retrieve_materials` 向本机 `7008` 发送请求。{F('scenesmith/agent_utils/materials_retrieval_server/retrieval.py','MaterialsRetriever.retrieve')} 调用 {F('scenesmith/agent_utils/clip_embeddings.py','get_text_embedding')}，计算归一化文本向量，与预计算图像向量比较相似度。

主样本索引为 **1949 × 1024**。该客户端当前一次请求 `num_candidates=1`，所以实际日志是 `top_k=1`；不要只看到服务默认 `use_top_k=5` 就认定每次有五个候选交给 LLM。

主样本记录的三个候选为：地板 `WoodFloor005`、内墙 `PaintedPlaster006`、外墙 `Bricks007`。工具把材质 ID 交给 Agent，Agent 将其应用于相应表面。材质文件复制进运行输出以支持场景自包含。

贴图通常包含 Color、Normal/NormalGL、Roughness；资源中存在 Displacement 不代表当前生成链自动使用了真实几何位移。{F('scenesmith/floor_plan_agents/tools/wall_geometry.py','apply_pbr_material')} 把支持的材质信息写入几何外观。家具仍使用其成品资产的贴图，不会因为打开 ambientCG 就自动被覆盖成新木纹。

## 6. 成品资产检索、缓存与实例化：四个物体阶段共用

公共入口是 {F(A,'AssetManager.generate_assets')}。当来源为 `sam3d_objects`，直接进入 {F(A,'AssetManager._retrieve_sam3d_objects')}，不会先走被关闭的通用 router。当前新增的 HSSD 补检在该函数内处理语义无匹配，并复用 `AssetManager._retrieve_hssd_assets()`；网络、JSON 或文件错误不会被当成无匹配。HSSD 使用 `data/preprocessed` 完整索引，检索前过滤未下载的模型；目前后端为 metadata 关键词/类别匹配与尺寸排序，并非 CLIP。该补检在历史耗时样本之后新增，尚无完整场景耗时对照。

### 6.1 从描述到候选 UID

- Designer 的工具请求提供物体描述、类别、短名称和希望的尺寸。
- {F(S,'Sam3DObjects.search')} 先按类别过滤，针对资产名称和描述执行词元匹配、IDF 加权和尺寸比例惩罚。**这部分是关键词检索，不是 CLIP Embedding 检索。**
- {F(S,'Sam3DObjects.select')} 把最多 16 个候选的 ID、名称、描述和尺寸交给 DeepSeek，要求选择存在的 UID。不同物体类型不应仅凭颜色相似就混用。
- 内存选择缓存可复用同一次 Agent 生命周期内相同的描述、类别与尺寸。它不是所有运行共享的永久选择结果库。

### 6.2 4 路并行具体在哪里

当前先在主线程初始化元数据和关键词索引，再把同批独立候选选择送入最多 4 个线程。相同描述与尺寸的重复请求在同批共享一个 Future。每个 Future 的失败按原请求索引记录，不把整批成功资产全部丢掉。

候选选择并行完成后，仍按输入顺序提取/复制资产、建立 SceneObject 和注册 ID。这样避免并发写场景或导致同名物体编号顺序改变。它不会让 Planner 或不同阶段并发修改 RoomScene，也不会减少 Critic 预算。

### 6.3 TAR 分片与本地缓存

{F(S,'Sam3DObjects.materialize')} 检查准备标记；缺少对象时定位其 TAR 分片，只提取该对象目录，并保留 glTF、纹理、二进制依赖、SDF、碰撞体等。对象级文件锁防止同时提取同一资产造成目录损坏。

当前完整库为 28 个分片、约 63.19 GB，保存在 `data/scenesmith_sam3d/repository/data/`。可直接复用已下载文件，不需要在每次场景生成前解压全库。提取后的对象缓存位于 `data/scenesmith_sam3d/objects/`。

{F(S,'Sam3DObjects.copy_to')} 把选定资产复制到本次运行的 `generated_assets/`；尺寸调整作用于运行副本的 SDF，保留比例，不污染公共缓存。{F(A,'AssetManager._create_scene_object')} 将几何路径、边界、类型、缩放和来源 UID 注册为场景可用资产。

“可用资产”与“已摆入房间的实例”不同：一把椅子资产可以实例化成十二把椅子。资产 UID、运行内资产 ID、场景实例 ID 也不应混为一谈。

## 7. 阶段二：家具布置及阶段后处理

**Agent 阶段耗时：{fmt(new['stages_seconds']['家具布置'])}；55 次成功 DeepSeek 请求。** 这段计时包含该 Agent 的初始化与工作流清理，不包含随后单独的家具后处理和检查点导出；它们被计入“衔接、阶段保存与导出等”。

{F(E,'_generate_room')} 建立房间 `RoomScene`，把墙加入对象集合，地板主要由 `room_geometry` 承载，避免重复加入碰撞体。随后构建家具 Agent，调用 {F('scenesmith/furniture_agents/stateful_furniture_agent.py','StatefulFurnitureAgent.add_furniture')}。

流程是：Planner 请求初始设计 → Designer 检索资产、布置与观察 → Critic 评审 → Planner 请求必要修改 → 保存最终评分。家具工具 {F('scenesmith/furniture_agents/tools/furniture_tools.py','FurnitureTools._generate_assets_impl')} 进入共用资产检索；{F('scenesmith/furniture_agents/tools/furniture_tools.py','FurnitureTools._add_furniture_to_scene_impl')} 把资产实例化到指定位置；`_move_furniture_impl` 等负责移动、删除或缩放。

几何工具执行边界、姿态和碰撞处理，可能应用配置中的微小摆放噪声。LLM 负责选择目标位置与调整策略，本地程序计算实际几何结果。

主样本最后包含一张长餐桌、十二把椅子、一件餐边柜和一盏落地灯，共 **15 个 furniture 实例**。家具布局后的独立物理仿真耗时约 **65 秒**。随后保存 `scene_after_furniture` 状态和 `scene.blend`，作为后续阶段起点及恢复依据。

## 8. 阶段三、四：墙面物体与天花板物体

### 8.1 墙面物体

**阶段耗时：{fmt(new['stages_seconds']['墙面物体'])}；47 次成功 DeepSeek 请求。**

{F('scenesmith/wall_agents/stateful_wall_agent.py','StatefulWallAgent.add_wall_objects')} 从 `house_layout.json` 和房间几何提取四面可安装墙面，清理该阶段渲染缓存，建立墙面 Planner / Designer / Critic。{F('scenesmith/wall_agents/stateful_wall_agent.py','StatefulWallAgent._run_wall_workflow')} 驱动整个循环。

Designer 按墙面局部坐标选择高度、水平位置和旋转，检索 `wall_mounted` 类别资产，再调用 {F('scenesmith/wall_agents/tools/wall_tools.py','WallTools._place_wall_object_impl')} 等工具摆放。工具观察通常包括房间上下文图和逐墙正交图；评审检查遮挡、墙边界与家具关系。主样本最终有 **6 个 wall_mounted 实例**，包括画、镜子和钟等。

输出检查点是 `scene_after_wall_objects`。这里摆的是墙上的物品；墙面本身材质已经在户型阶段完成。

### 8.2 天花板物体

**阶段耗时：{fmt(new['stages_seconds']['天花板物体'])}；32 次成功 DeepSeek 请求。**

{F('scenesmith/ceiling_agents/stateful_ceiling_agent.py','StatefulCeilingAgent.add_ceiling_objects')} 取得天花板可安装表面，{F('scenesmith/ceiling_agents/stateful_ceiling_agent.py','StatefulCeilingAgent._run_ceiling_workflow')} 驱动三角色设计、观察、检查、评审和修改。物体来源仍为成品库，但类别是 `ceiling_mounted`。

主样本最终有 **6 个 ceiling_mounted 实例**，输出检查点 `scene_after_ceiling_objects`。吊灯模型可见不等于自动具有真实发光照明能力，最终渲染的光源设置仍由 Blender 渲染配置决定。

## 9. 阶段五：小物体、支撑与组合

**阶段总耗时：{fmt(new['stages_seconds']['小物体'])}；81 次成功 DeepSeek 请求，约占总耗时 45%。**

入口 {F('scenesmith/manipuland_agents/stateful_manipuland_agent.py','StatefulManipulandAgent.add_manipulands')} 分两步：先分析哪些家具需要物体，再逐件家具执行工作流。不是先把所有小物体摆完，最后只看一次图。

### 9.1 先选择家具和上下文

{F('scenesmith/manipuland_agents/stateful_manipuland_agent.py','StatefulManipulandAgent._analyze_furniture_for_placement')} 调用 {F('scenesmith/agent_utils/scene_analyzer.py','SceneAnalyzer.analyze_furniture_for_manipulands')}，把场景观察图、家具清单和原始需求交给 DeepSeek，得到需要布置的家具、必需/可选物品与风格说明。

{F('scenesmith/agent_utils/scene_analyzer.py','SceneAnalyzer.select_context_furniture')} 先通过距离等规则筛选邻近家具，再按配置调用模型选择上下文。餐桌周围的椅子可以保留在观察中，帮助判断餐具是否对应座位。

本次选中了 `dining_table_12_0` 和 `sideboard_walnut_0`，并非对每把椅子、每盏灯都开启完整小物体工作流。

### 9.2 提取支撑面

{F(ROOM,'extract_and_propagate_support_surfaces')} 使用支撑面提取配置，进入 {F('scenesmith/agent_utils/support_surface_extraction.py','extract_support_surfaces_from_mesh')} 等实现，识别近水平可放置区域、边界和上方净空；需要时处理关节链接坐标传播。

它计算的是几何支撑，不是调用 LLM 猜一个桌面高度。主样本中：

| 家具 | 支撑面提取耗时 | 支撑面积 | 记录的净空 |
|---|---|---|---|
| 长餐桌 | 2.75 秒 | 4.86 平方米 | 0.49 米 |
| 餐边柜 | 3.21 秒 | 0.71 平方米 | 0.49 米 |

因此，支撑关系确实增加约束复杂度，但本次“支撑面提取”本身只花约 6 秒，不能把 33 分钟都归因于它。更大的代价来自支撑约束下的摆放、观察、修正、组合处理和仿真。

### 9.3 每件家具的模型工作流

{F('scenesmith/manipuland_agents/stateful_manipuland_agent.py','StatefulManipulandAgent._setup_furniture_context')} 建立当前家具和支撑面上下文；`_setup_furniture_agents` 为每件家具创建新的角色和会话，以控制上下文长度；{F('scenesmith/manipuland_agents/stateful_manipuland_agent.py','StatefulManipulandAgent._run_furniture_workflow')} 运行 Planner。

Designer 可分批添加、移动物体，按需调用 `observe_scene` 和 `check_physics`。没有硬编码“每摆一件看一次”或“每五件看一次”；调用节奏由模型输出和工具反馈共同决定。Critic 评审后可能再修改与观察。

{F('scenesmith/manipuland_agents/tools/manipuland_tools.py','ManipulandTools._place_manipuland_on_surface_impl')} 使用支撑面局部坐标、物体边界和凸包等信息检查摆放，防止超出表面或不合理穿透。叠盘、装容器等走专门的组合工具：

- {F('scenesmith/manipuland_agents/tools/manipuland_tools.py','ManipulandTools._create_stack_impl')}：创建叠放组合，调用栈摆放与稳定性相关实现。
- {F('scenesmith/manipuland_agents/tools/manipuland_tools.py','ManipulandTools._fill_container_impl')}：处理容器和填充物的内部边界及投影/仿真。
- `_create_arrangement_impl`、`_create_pile_impl`：代码提供的其他组合能力；是否实际使用应看本次工具调用日志，不能仅凭函数存在就认为都执行过。

### 9.4 本次小物体内部时间线

| 子步骤 | 实际时间段 | 约耗时 | 说明 |
|---|---|---|---|
| 初始分析、上下文和准备 | 13:56:29—13:57:46 | 1分17秒 | 包含家具选择等，不全是模型网络等待 |
| 餐桌支撑面与设计评审循环 | 13:57:46—14:21:10 | 23分23秒 | 支撑面提取约 2.75 秒；其他为检索、摆放、模型交互、渲染与检查等 |
| 餐桌独立后处理及衔接 | 14:21:10—14:23:31 | 2分22秒 | 投影 21.12 秒，正向仿真约 120.03 秒 |
| 餐边柜支撑面与设计评审循环 | 14:23:31—14:28:51 | 5分19秒 | 支撑面提取约 3.21 秒 |
| 餐边柜独立后处理及收尾 | 14:28:51—14:29:04 | 约14秒 | 投影 0.75 秒，仿真 12.85 秒 |

以上按日志边界切分，四舍五入可能有秒级差异。{F(P,'apply_per_furniture_postprocessing')} 在各家具布置完成后执行投影与仿真，再把更新传播回完整场景。

本次小物体顶层记录为 **57 个**。其中 `stack_2` 是包含两个盘子的组合对象，十二个组合对应二十四个盘子；所以不能把顶层小物体 57 直接当成可见独立餐具的总数。最终记录有十二个叠盘组合、十二把叉、十二把刀、十二个杯子，另有烛台和装饰组合等。

## 10. 碰撞检查、防穿透投影与仿真的区别

### 10.1 Agent 主动检查：返回诊断

工具路径是各阶段的 `check_physics` → {F('scenesmith/agent_utils/physics_tools.py','check_physics_violations')} → {F('scenesmith/agent_utils/physics_validation.py','compute_scene_collisions')} → Drake 几何查询。

模型负责调用工具和解释反馈，本地程序负责数值计算。检查不仅可以报告物体间穿透，还会依据阶段和配置处理薄覆盖物边界、门窗通行净空等问题。返回结果供 Agent 决定移动或重摆，检查本身不等于自动修好所有问题。

普通物体穿透报告阈值默认约 0.001 米；家具与地板接触容差约 0.05 米，当前小物体与其所属支撑家具接触容差约 0.02 米。它们适用于不同过滤条件，不代表全场允许任意 5 厘米穿透。计算结果还会按当前 Agent 和家具上下文筛选。本次优化未改变这些数值。

### 10.2 后处理：尝试修正状态

{F(P,'apply_physical_feasibility_postprocessing')} 组织两部分：

1. {F(P,'apply_non_penetration_projection')} 调用约束求解，在边界和固定旋转等设置下修正穿透。核心求解入口包括 {F(P,'solve_non_penetration_ik')}。
2. {F(P,'apply_forward_simulation')} 执行正向动力学，让物体沉降，并按配置检查或移除掉落物体。

最终阶段使用 `weld_furniture=True`，大件家具固定，主要让小物体调整。这与家具阶段需要处理大件位置的方式不同。

主样本最终后处理在 **14:29:05** 开始：投影约 **77.84 秒**，随后模拟 15 秒的物理时间，实际计算约 **504.59 秒（8分25秒）**，整个最终后处理约 **584.13 秒（9分44秒）**。

“模拟 15 秒”是虚拟世界时间，不是承诺 15 秒完成。物体和碰撞接触多、组合复杂时，实际 CPU 计算可能长得多。不能仅凭 GPU 利用率低或这一段日志静止几分钟就认定卡死。

## 11. 观察渲染与 Blender 导出的执行链

### 11.1 给 Agent 看的是多次中间观察

`observe_scene` 工具调用 {F('scenesmith/agent_utils/rendering_manager.py','RenderingManager.render_scene')}。它基于场景和观察参数判断缓存命中，否则调用 {F(R,'render_scene_for_agent_observation')}。

核心顺序：构建 Drake plant/scene graph → 配置相机和视角 → 导出/发送 glTF 场景 → 本机 Blender 服务导入 → 渲染 PNG → 工具把图像及相关状态提供给模型。

Drake 构建入口是 {F('scenesmith/agent_utils/drake_utils.py','create_drake_plant_and_scene_graph_from_scene')}。它不是“Drake 自己挑椅子并规划布局”：Agent 决策，工具更新 RoomScene，Drake 加载这个状态供几何、物理和场景桥接使用。

家具和小物体观察通常包含一张俯视图与多个侧视图，墙面阶段包含上下文图和逐墙正交图。当前基础配置俯视图 1024×1024、侧视图 512×512、侧视数 4；具体工具可能使用不同布局。阶段内 `renders_001`、`renders_002` 表示一次次观察，不是一个固定的最终摄影机镜头。

Blender 叠加观察路径使用 {F('scenesmith/agent_utils/blender/renderer.py','BlenderRenderer._setup_overlay_rendering')}，该路径采用 EEVEE。不同辅助渲染函数可能采用不同引擎，不能笼统说所有渲染都是 Cycles 或全部 CPU；应以实际函数和设备日志为准。CLIP 是独立的本地 GPU 推理工作。

### 11.2 保存状态不等于完成渲染

{F('scenesmith/utils/logging.py','ConsoleLogger.log_scene')} 主要保存场景状态、SDF/指令等记录；{F(E,'_export_scene_blend_file')} 再调用 {F(R,'save_scene_as_blend')} 导出单房间 Blender 文件。

`save_scene_as_blend` 通过 Drake glTF 客户端触发 Blender `/save_blend` 端点，Blender 的 {F('scenesmith/agent_utils/blender/renderer.py','BlenderRenderer.save_blend_file')} 重置当前场景、导入 glTF 并保存 `.blend`。这一步保存工程，不等于同时输出一张高质量最终 PNG。

全房屋输出由 {F(HOUSE,'HouseScene.assemble')} 生成阶段筛选后的 Drake 指令、状态 JSON 和 SceneEval 状态，再由 `HouseScene._export_blend` 调用 {F(R,'save_directive_as_blend')}。主样本虽只有一间房，仍走这个统一合并出口。

本次最后四个合并导出分别为家具、加墙面、加天花板、全物体版本。最终 `house.blend` 在 14:41:53 保存，大小 **343,151,876 字节（约343 MB）**。

### 11.3 额外摄影图、视频和导航数据

`scenesmith_camera_showcase.py` 是生成后另行运行的展示程序，读取已有 `.blend` 并设置镜头或视频；它不属于本次 72 分钟自动生成耗时。`scene_to_vln_path.py` 和 `render_vln_rgbd.py` 也是后续路径与采集脚本，本餐厅主流程没有自动把它们作为第六阶段执行。

如果要测“单张最终图片渲染耗时”，应从现成 `.blend` 固定相机、引擎、分辨率和采样后单独计时；不能把完整生成流程的 72 分钟称作“一张图的渲染时间”。

## 12. 主样本时间、调用量和输出统计

### 12.1 阶段时间表

| 阶段 | 时间范围（2026-11-24） | 耗时 | 占场景流程比例 |
|---|---|---|---|
{chr(10).join(stage_rows)}
| 合计 | 13:30:02—14:41:54 | {fmt(new['total_seconds'])} | 100% |

表中阶段时间采用实验日志明确的阶段计时；“衔接、阶段保存与导出等”为总耗时减去前六项的余额，其中包含家具独立后处理、阶段快照、导出等，不能再与这些子步骤重复相加。分钟级展示由秒数四舍五入，各行相加可能出现秒级差异。

### 12.2 成功 API 请求数

| 阶段 | 首次运行 | 本次运行 |
|---|---|---|
{chr(10).join(api_rows)}
| 全场景合计 | {old['api_success_scene_log']} | {new['api_success_scene_log']} |

统计源为各自 `scene_000/scene.log` 中 DeepSeek `/responses` 的 `200 OK` 请求记录，不把同一条同步写入 main.log、experiment.log、room.log 的内容重复相加。早先对话中的 312／215 来自主日志，未含户型子进程；完整场景口径应更正为 **371／270**，成功请求数减少约 **27.2%**。

这些数字不是“工具调用次数”，也不是可靠的计费条目总数：一次模型响应可以含多个工具调用，未得到成功响应的请求也未计入此表。现有普通 HTTP 日志主要记录响应时间点，没有每个请求的开始与结束配对，因此不能精确给出全部 LLM 网络等待累计分钟数，更不能直接拿阶段总时间当纯推理时间。

### 12.3 场景对象记录

| 顶层对象类别 | 数量 |
|---|---|
{counts_table}
| 合计 | {new['object_count']} |

其中 wall 为房间墙对象；地板通常单独由 room_geometry 管理。叠盘、填充容器等组合在顶层可能只记一项，内部还有成员。上表不是 glTF 网格总数，也不是所有独立餐具数量。

### 12.4 本次可观察的优化命中

| 指标 | 首次运行 | 本次运行 |
|---|---|---|
| 显式执行的碰撞计算记录 | {old['collision_compute_count']} 次 | {new['collision_compute_count']} 次 |
| 碰撞计算记录累计时间 | {old['collision_compute_seconds']:.2f} 秒 | {new['collision_compute_seconds']:.2f} 秒 |
| 相同场景碰撞结果复用 | {old['collision_reuse']} 次 | {new['collision_reuse']} 次 |
| Drake 碰撞结构复用日志 | {old['drake_reuse']} 次 | {new['drake_reuse']} 次 |
| Blender 导出服务复用日志 | {old['blender_reuse']} 次 | {new['blender_reuse']} 次 |
| 4 路候选检索批次日志 | {old['batch4']} 次 | {new['batch4']} 次 |

碰撞统计是该函数日志的累计值，不能覆盖所有几何检查，也不能与其所属阶段时间再次相加。Drake 结构复用本次没有命中记录，不宣称它贡献了实测收益。

## 13. 优化前后的分阶段对比

| 阶段 | 首次实际（含下载） | 首次扣除下载估算后 | 本次 | 相比扣除下载后的变化 |
|---|---|---|---|---|
{chr(10).join(compare)}
| 合计 | {fmt(old['total_seconds'])} | {fmt(net_old)} | {fmt(new['total_seconds'])} | 缩短 {(net_old-new['total_seconds'])/net_old*100:.1f}% |

首次下载估算：按串行资产日志中“needs 某分片”到“对应对象 loaded”的十八个长区间统计，合计 **{fmt(sum(old['download_estimates_seconds'].values()))}**。它包括少量提取与复制等待，并非底层网络字节计时器，因此扣除后的值是近似基线。详细区间和日志行号保存在配套 evidence.json 中。本次没有观测到此类长下载等待区间，但不能据此断言从未发出元数据网络检查。

这不是严格 A/B 实验：两次场景顶层对象分别为 **96 和88**，LLM 规划、资产选择、修改次数不同，本次还新启用了 ambientCG；API、机器负载、物理接触复杂度也会影响耗时。因此只能说“这两次观察到约22%的净耗时缩短”，不能证明任何 prompt 都固定快22%，也不能把所有差异都算成缓存代码的收益。

墙面阶段本次反而较慢，说明模型工作流随机性和修改内容仍能抵消局部并行收益。最终仿真也没有被调短，其变快同时受布局和物体接触条件变化影响。

## 14. 这轮性能修改的边界与回退

- **候选选择并行**：见第6节，4路、去重、顺序注册；只有同批独立选择并行。
- **碰撞结果缓存**：{F(C,'cache_collision_results')} 比较完整序列化状态、相关文件元数据与查询参数，只保留最近成功结果，返回副本；异常不缓存。
- **资源变动判定**：{F(C,'scene_fingerprint')} 把位姿、关节/对象状态、路径和资源文件大小/时间信息纳入键，并跟踪本地 SDF 引用依赖。遇到无法确定的 URI 依赖时跳过复用。它不是每次都对全部大文件做内容哈希。
- **Drake 结构复用**：{F(C,'collision_query')} 只复用相同场景；阈值变化时重新求查询结果，物体移动仍重建结构，不是动态更新所有刚体位姿的高级缓存。
- **Blender 导出进程复用**：{F(R,'_blend_export_server')} 复用同设置进程，每次仍重置与导入当前场景；异常或输出未创建时丢弃服务；{F(R,'cleanup_exports_after')} 在房间/场景返回时清理，进程退出还有清理钩子。它不等于持久缓存所有 Blender 模型。

本次保留原始 prompt、物体数量自由度、评审预算、观察分辨率、视图数量、采样、碰撞阈值和仿真时长。没有通过降低这些设置换取速度。调大并行数也不能绕过 API 限流或消除顺序布局依赖。

开关位置在 `experiment.performance`，候选并行数在共享 `sam3d_objects` 配置中。设三个复用开关为 false，且 parallel_workers 为1，可保留代码但回到原执行方式。

修改前备份位于 `outputs/performance_backup_20261123_154730/`，其中 restore.py 会恢复清单中的七个工作文件。恢复会覆盖这些文件之后新增的修改，因此不能在已有新改动时不加检查地直接执行。资产、已有输出和私有凭据不被该恢复脚本删除。

## 15. 结果文件、查看方式与恢复

主样本目录结构：

```text
outputs/2026-11-24/13-29-54/
  resolved_config.yaml                  # 当次最终配置
  experiment.log                       # 主进程日志；不含全部子进程细节
  scene_000/
    scene.log                          # 包含户型子进程等的场景日志
    house_layout.json                  # 房间与连接定义
    floor_plans/                       # 墙地面、开口等生成资源
    room_dining_room/
      generated_assets/                # 选中对象的运行副本
      scene_renders/                   # Agent 的中间观察图与评分
      scene_states/
        scene_after_furniture/
        scene_after_wall_objects/
        scene_after_ceiling_objects/
        final_scene_pre_projection/
        final_scene/
    combined_house_after_furniture/
    combined_house_after_wall_objects/
    combined_house_after_ceiling/
    combined_house/
      house.blend                      # 完整 Blender 工程
      house.dmd.yaml                   # 自由家具等导出指令
      house_furniture_welded.dmd.yaml   # 固定家具版本指令
      house_state.json
      sceneeval_state.json
```

`scene_renders/furniture/renders_003/0_side.png` 之类路径表示家具阶段第3次观察中的某张侧视图，并非必然包含最后全部餐具。最终 `.blend` 在 Blender 的实体视图中可能只显示灰色，应切换材质预览或渲染视图检查外观；高质量最终摄影图需要另设镜头和渲染。

阶段恢复由 {F(E,'_copy_checkpoint_for_stage')} 拷贝与改写所需状态/路径，`_generate_room` 按 start_stage 加载上一阶段检查点。墙面开始用 `wall_mounted`，天花板开始用 `ceiling_mounted`，小物体开始用 `manipuland`；它们与部分日志中的 wall_objects / ceiling_objects 文案不完全同名。恢复时把已完成阶段作为起点数据，不必重新下载资产，但仍可能重新调用后续 Agent。

恢复不是对任意一条 LLM 中间回复逐字续接。失败阶段若未形成专门检查点，通常从它的上一完成阶段重跑。家具评审失败另有 furniture_pending_review 与 furniture_review_only 路径。`reuse_completed_rooms` 的特殊快速复用目前针对家具完成且只运行到家具的场景，不应误认为能跳过任意未完成全流程。

## 16. 后台、退出与已知限制

前台命令即使设置新代理也不会自动转后台；需要 `nohup`、日志重定向、断开标准输入和末尾 `&`，或使用 tmux 等会话管理。`/usr/bin/time` 的总耗时通常在被测进程真正退出时才写入。模型 Key 保存在服务器，不依赖 VS Code，但网络代理可能依赖其他机器。

本次日志虽然记录全部场景完成，材质服务关闭仍出现 `Shutdown endpoint returned status 500`、`Server thread did not stop gracefully`，之后旧主进程曾占用 GPU 显存与7008端口。这是已观察到的清理问题，**本轮 Blender 复用优化没有修复材质 Flask 线程的关闭机制**。所以“生成成功”“主进程退出”“GPU释放”是三件需要分别确认的事。空的外层计时文件不等于场景没有完成。

恢复和排障时应区分：

| 现象 | 可能所处环节 | 应依据什么判断 |
|---|---|---|
| APIConnectionError、ConnectError | 代理、DNS、TCP/TLS或远端连接 | 请求日志、代理连通性；不能直接认定余额不足 |
| 7008不可用 | 本机材质服务端口 | 监听进程和端口绑定状态；不是外部代理7897 |
| 最终仿真几分钟不更新 | 本地物理计算 | CPU活动、日志最后阶段与预计计算规模 |
| ALL SCENES COMPLETED后GPU仍占用 | 进程/服务清理 | 进程状态、GPU PID、端口监听，而不是只看成功字样 |
| 墙地面有纹理而家具细节仍弱 | 家具原材质与导出/灯光 | 资产贴图、UV、节点及渲染；ambientCG当前只接户型材料 |

不能从本次文档推断原论文所有效果都已复现，也不能把完整生成成功等同于所有视觉细节、交通/导航可通行性或VLN训练数据都已验证。本文验证的是当前餐厅生成链与已保存输出。

## 17. 提示词位置与日常修改边界

场景需求在 `configurations/config_sam3d_objects_158.yaml` 的 experiment.prompts。五阶段系统提示词分别位于：

| 阶段 | 系统提示词目录 | 主要文件 |
|---|---|---|
| 户型 | `scenesmith/prompts/data/floor_plan_agent/` | designer_agent、planner_agent、critic_agent 及初始/评审指令 YAML |
| 家具 | `scenesmith/prompts/data/furniture_agent/` | designer_agent、stateful_planner_agent、stateful_critic_agent 等 |
| 墙面 | `scenesmith/prompts/data/wall_agent/` | designer_agent、stateful_planner_agent、stateful_critic_agent 等 |
| 天花板 | `scenesmith/prompts/data/ceiling_agent/` | designer_agent、stateful_planner_agent、stateful_critic_agent 等 |
| 小物体 | `scenesmith/prompts/data/manipuland_agent/` | designer_agent、planner_agent、critic_agent、家具分析与上下文选择提示词 |

日常换场景、选已有资产来源或修改材质服务路径，主要改场景配置；不需要每次改五个 Agent 的系统提示词。要永久改变设计/评审规则时再改对应系统提示词；新增来源自动替补、物体材质改造、在线材质按需下载等能力则需要程序接口，不是往 prompt 加一句就自动具备。

## 18. 证据与函数导航

主要证据：

- [主样本实验日志](../outputs/{NEW}/experiment.log)、[完整场景日志](../outputs/{NEW}/scene_000/scene.log)、[当次最终配置](../outputs/{NEW}/resolved_config.yaml)。
- [首次实验日志](../outputs/{OLD}/experiment.log)、[首次完整场景日志](../outputs/{OLD}/scene_000/scene.log)。
- [本次最终房间状态](../outputs/{NEW}/scene_000/room_dining_room/scene_states/final_scene/scene_state.json)、[最终 Blender 文件](../outputs/{NEW}/scene_000/combined_house/house.blend)。
- 配套 `scene_generation_workflow_evidence.json` 保存阶段计时、下载估算区间、统计口径、日志行号与所引源码 SHA-256，便于复核。源码行号只对应本文生成时的工作区，未来改代码后可能移动。

### 18.1 关键计时记录的日志位置

| 记录 | 日志文件 | 行号 |
|---|---|---|
"""
for label, source in new["sources"].items():
    md += f'| 本次：{label} | `{source["log"]}` | {source["line"]} |\n'
md += "\n### 18.2 函数与源码位置\n\n| 编号 | 函数或方法 | 源码与行号 |\n|---|---|---|\n"
for (file, qual), ref in referenced.items():
    md += f"| {ref} | `{qual}()` | [{file}](../{file})，第 {index[file][qual]} 行 |\n"
md += "\n上述链接从项目 docs 目录出发。Word 阅读者若已将文档下载到其他机器，可根据文件路径与函数名在项目中检索。\n"
OUT.mkdir(exist_ok=True)
(OUT / "scene_generation_workflow_zh.md").write_text(md)
evidence = {
    "document_date": "2026-11-25",
    "scope": "SAM3D Objects prepared asset restaurant workflow",
    "old": old,
    "new": new,
    "functions": [
        dict(reference=ref, file=f, function=q, line=index[f][q])
        for (f, q), ref in referenced.items()
    ],
    "source_sha256": {
        f: hashlib.sha256((ROOT / f).read_bytes()).hexdigest() for f in index
    },
}
(OUT / "scene_generation_workflow_evidence.json").write_text(
    json.dumps(evidence, ensure_ascii=False, indent=2)
)
print("MARKDOWN", len(md), "chars; function references", len(referenced))

# Word export using standard OOXML, without changing the project's dependencies.
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
CT = "http://schemas.openxmlformats.org/package/2006/content-types"
ET.register_namespace("w", W)
ET.register_namespace("r", REL)


def we(name, attrs=None):
    return ET.Element(
        "{" + W + "}" + name,
        {"{" + W + "}" + k: str(v) for k, v in (attrs or {}).items()},
    )


def add(parent, name, attrs=None):
    e = we(name, attrs)
    parent.append(e)
    return e


doc = we("document")
body = add(doc, "body")
rels = ET.Element("{" + PKG + "}Relationships")
for rid, target, typ in [
    ("rIdStyles", "styles.xml", "styles"),
    ("rIdNumbering", "numbering.xml", "numbering"),
    ("rIdSettings", "settings.xml", "settings"),
    ("rIdHeader", "header1.xml", "header"),
    ("rIdFooter", "footer1.xml", "footer"),
]:
    ET.SubElement(
        rels,
        "{" + PKG + "}Relationship",
        {"Id": rid, "Type": REL + "/" + typ, "Target": target},
    )
link_targets = {}
extracted_blocks = []


def text_run(parent, text, bold=False, code=False):
    r = add(parent, "r")
    if bold or code:
        rp = add(r, "rPr")
        if bold:
            add(rp, "b")
        if code:
            add(
                rp,
                "rFonts",
                {"ascii": "Consolas", "hAnsi": "Consolas", "eastAsia": "等线"},
            )
            add(rp, "sz", {"val": 18})
            add(rp, "shd", {"fill": "F1F5F9", "val": "clear"})
    for j, part in enumerate(text.split("\n")):
        if j:
            add(r, "br")
        t = add(r, "t")
        t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        t.text = part
    return r


inline_pattern = re.compile(r"(`[^`]+`|\*\*[^*]+\*\*|\[[^\]]+\]\([^)]+\))")


def inline(parent, text):
    for token in inline_pattern.split(text):
        if not token:
            continue
        if token.startswith("`") and token.endswith("`"):
            text_run(parent, token[1:-1], code=True)
        elif token.startswith("**") and token.endswith("**"):
            text_run(parent, token[2:-2], bold=True)
        elif token.startswith("[") and "](" in token:
            label, target = re.match(r"\[([^\]]+)\]\(([^)]+)\)", token).groups()
            if target not in link_targets:
                rid = "rIdLink" + str(len(link_targets) + 1)
                link_targets[target] = rid
                ET.SubElement(
                    rels,
                    "{" + PKG + "}Relationship",
                    {
                        "Id": rid,
                        "Type": REL + "/hyperlink",
                        "Target": target,
                        "TargetMode": "External",
                    },
                )
            h = add(parent, "hyperlink")
            h.set("{" + REL + "}id", link_targets[target])
            r = text_run(h, label)
            rp = we("rPr")
            r.insert(0, rp)
            add(rp, "color", {"val": "2563EB"})
            add(rp, "u", {"val": "single"})
        else:
            text_run(parent, token)


def paragraph(text="", style=None, bullet=False, parent=body):
    p = add(parent, "p")
    pp = add(p, "pPr")
    if style:
        add(pp, "pStyle", {"val": style})
    if bullet:
        np = add(pp, "numPr")
        add(np, "ilvl", {"val": 0})
        add(np, "numId", {"val": 1})
    inline(p, text)
    return p


def table(rows):
    tbl = add(body, "tbl")
    pr = add(tbl, "tblPr")
    add(pr, "tblStyle", {"val": "ReportTable"})
    add(pr, "tblW", {"w": 10000, "type": "dxa"})
    add(pr, "tblLayout", {"type": "fixed"})
    n = len(rows[0])
    widths = [10000 // n] * n
    if n == 3 and rows[0][0] == "编号":
        widths = [650, 4300, 5050]
    elif n == 3 and rows[0][0] == "记录":
        widths = [1800, 7200, 1000]
    elif n == 2:
        widths = [3000, 7000]
    elif n == 4:
        widths = [2100, 3500, 2200, 2200]
    grid = add(tbl, "tblGrid")
    for width in widths:
        add(grid, "gridCol", {"w": width})
    for i, row in enumerate(rows):
        tr = add(tbl, "tr")
        trpr = add(tr, "trPr")
        if i == 0:
            add(trpr, "tblHeader")
        add(trpr, "cantSplit")
        for j, cell in enumerate(row):
            tc = add(tr, "tc")
            tcp = add(tc, "tcPr")
            add(tcp, "tcW", {"w": widths[j], "type": "dxa"})
            add(tcp, "vAlign", {"val": "top"})
            if i == 0:
                add(tcp, "shd", {"val": "clear", "fill": "DCE8F5"})
            elif i % 2 == 0:
                add(tcp, "shd", {"val": "clear", "fill": "F7F9FC"})
            paragraph(cell, "TableHeader" if i == 0 else "TableText", parent=tc)
    paragraph("")


lines = md.splitlines()
i = 0
while i < len(lines):
    line = lines[i]
    if not line.strip():
        i += 1
        continue
    if line.startswith("```"):
        i += 1
        block = []
        while i < len(lines) and not lines[i].startswith("```"):
            block.append(lines[i])
            i += 1
        # Each line is a paragraph so long code/flow blocks paginate naturally.
        for value in block:
            paragraph(value or " ", "Code")
        i += 1
        continue
    if line.startswith("|"):
        rows = []
        while i < len(lines) and lines[i].startswith("|"):
            cells = [x.strip() for x in lines[i].strip().strip("|").split("|")]
            if not all(re.fullmatch(r":?-+:?", x.replace(" ", "")) for x in cells):
                rows.append(cells)
            i += 1
        assert all(len(row) == len(rows[0]) for row in rows)
        table(rows)
        continue
    m = re.match(r"^(#{1,4}) (.+)$", line)
    if m:
        level = len(m[1])
        paragraph(m[2], "Title" if level == 1 else f"Heading{level-1}")
    elif line.startswith("> "):
        paragraph(line[2:], "Quote")
    elif line.startswith("- "):
        paragraph(line[2:], bullet=True)
    else:
        paragraph(line)
    i += 1

sect = add(body, "sectPr")
for kind, rid in [("headerReference", "rIdHeader"), ("footerReference", "rIdFooter")]:
    e = add(sect, kind, {"type": "default"})
    e.set("{" + REL + "}id", rid)
add(sect, "pgSz", {"w": 11906, "h": 16838})
add(
    sect,
    "pgMar",
    {
        "top": 1000,
        "right": 900,
        "bottom": 1000,
        "left": 900,
        "header": 450,
        "footer": 450,
        "gutter": 0,
    },
)

styles = we("styles")
defaults = add(styles, "docDefaults")
rp = add(add(defaults, "rPrDefault"), "rPr")
add(rp, "rFonts", {"ascii": "Calibri", "hAnsi": "Calibri", "eastAsia": "等线"})
add(rp, "sz", {"val": 22})
add(rp, "lang", {"val": "zh-CN", "eastAsia": "zh-CN"})
pp = add(add(defaults, "pPrDefault"), "pPr")
add(pp, "spacing", {"after": 100, "line": 300, "lineRule": "auto"})
add(pp, "widowControl")
for name, label, size, color in [
    ("Normal", "正文", 22, "253043"),
    ("Title", "标题", 36, "17365D"),
    ("Heading1", "标题 1", 29, "17365D"),
    ("Heading2", "标题 2", 25, "245A81"),
    ("Heading3", "标题 3", 23, "245A81"),
    ("TableText", "表格正文", 18, "253043"),
    ("TableHeader", "表格表头", 18, "17365D"),
    ("Code", "代码与流程", 18, "334155"),
    ("Quote", "引用", 21, "475569"),
]:
    st = add(styles, "style", {"type": "paragraph", "styleId": name})
    add(st, "name", {"val": label})
    if name != "Normal":
        add(st, "basedOn", {"val": "Normal"})
    pp = add(st, "pPr")
    r = add(st, "rPr")
    add(r, "sz", {"val": size})
    add(r, "color", {"val": color})
    if name in ["Title", "Heading1", "Heading2", "Heading3", "TableHeader"]:
        add(r, "b")
    if name.startswith("Heading"):
        add(pp, "keepNext")
        add(pp, "outlineLvl", {"val": int(name[-1]) - 1})
        add(pp, "spacing", {"before": 220, "after": 120})
    if name == "Title":
        add(pp, "spacing", {"before": 120, "after": 260})
    if name.startswith("Table"):
        add(pp, "spacing", {"after": 45, "line": 250, "lineRule": "auto"})
    if name == "Code":
        add(r, "rFonts", {"ascii": "Consolas", "hAnsi": "Consolas", "eastAsia": "等线"})
        add(pp, "shd", {"fill": "F1F5F9", "val": "clear"})
        add(pp, "spacing", {"after": 0, "line": 240, "lineRule": "auto"})
    if name == "Quote":
        add(pp, "ind", {"left": 240})
        add(pp, "shd", {"fill": "F7F9FC", "val": "clear"})
st = add(styles, "style", {"type": "table", "styleId": "ReportTable"})
add(st, "name", {"val": "报告表格"})
tp = add(st, "tblPr")
borders = add(tp, "tblBorders")
for side in ["top", "left", "bottom", "right", "insideH", "insideV"]:
    add(borders, side, {"val": "single", "sz": 4, "color": "D5DDE8"})
margins = add(tp, "tblCellMar")
for side in ["top", "left", "bottom", "right"]:
    add(margins, side, {"w": 75, "type": "dxa"})

numbering = we("numbering")
abstract = add(numbering, "abstractNum", {"abstractNumId": 0})
lvl = add(abstract, "lvl", {"ilvl": 0})
add(lvl, "start", {"val": 1})
add(lvl, "numFmt", {"val": "bullet"})
add(lvl, "lvlText", {"val": "•"})
add(lvl, "lvlJc", {"val": "left"})
pp = add(lvl, "pPr")
add(pp, "ind", {"left": 320, "hanging": 220})
num = add(numbering, "num", {"numId": 1})
add(num, "abstractNumId", {"val": 0})
settings = we("settings")
add(settings, "updateFields", {"val": "true"})
add(settings, "defaultTabStop", {"val": 420})
header = we("hdr")
paragraph("SceneSmith｜室内生成流程与餐厅运行分析", "TableText", parent=header)
footer = we("ftr")
p = paragraph("2026-11-25  ·  第 ", "TableText", parent=footer)
fld = add(p, "fldSimple")
fld.set("{" + W + "}instr", "PAGE")
text_run(fld, "1")
text_run(p, " 页")

content = ET.Element("{" + CT + "}Types")
for ext, typ in [
    ("rels", "application/vnd.openxmlformats-package.relationships+xml"),
    ("xml", "application/xml"),
]:
    ET.SubElement(
        content, "{" + CT + "}Default", {"Extension": ext, "ContentType": typ}
    )
for part, typ in [
    ("document", "document.main"),
    ("styles", "styles"),
    ("numbering", "numbering"),
    ("settings", "settings"),
    ("header1", "header"),
    ("footer1", "footer"),
]:
    ET.SubElement(
        content,
        "{" + CT + "}Override",
        {
            "PartName": f"/word/{part}.xml",
            "ContentType": f"application/vnd.openxmlformats-officedocument.wordprocessingml.{typ}+xml",
        },
    )
ET.SubElement(
    content,
    "{" + CT + "}Override",
    {
        "PartName": "/docProps/core.xml",
        "ContentType": "application/vnd.openxmlformats-package.core-properties+xml",
    },
)
ET.SubElement(
    content,
    "{" + CT + "}Override",
    {
        "PartName": "/docProps/app.xml",
        "ContentType": "application/vnd.openxmlformats-officedocument.extended-properties+xml",
    },
)
rootrels = ET.Element("{" + PKG + "}Relationships")
for rid, target, typ in [
    ("rId1", "word/document.xml", REL + "/officeDocument"),
    ("rId2", "docProps/core.xml", PKG + "/metadata/core-properties"),
    ("rId3", "docProps/app.xml", REL + "/extended-properties"),
]:
    ET.SubElement(
        rootrels,
        "{" + PKG + "}Relationship",
        {"Id": rid, "Type": typ, "Target": target},
    )
core = ET.Element(
    "{http://schemas.openxmlformats.org/package/2006/metadata/core-properties}coreProperties"
)
ET.SubElement(core, "{http://purl.org/dc/elements/1.1/}title").text = (
    "SceneSmith 当前室内生成全流程说明"
)
ET.SubElement(core, "{http://purl.org/dc/elements/1.1/}creator").text = (
    "SceneSmith 项目工作区"
)
ET.SubElement(core, "{http://purl.org/dc/elements/1.1/}description").text = (
    "依据2026-11-24成功餐厅运行日志与2026-11-25工作区源码整理。"
)
app = ET.Element(
    "{http://schemas.openxmlformats.org/officeDocument/2006/extended-properties}Properties"
)
ET.SubElement(
    app,
    "{http://schemas.openxmlformats.org/officeDocument/2006/extended-properties}Application",
).text = "SceneSmith Workflow Report"
parts = {
    "[Content_Types].xml": content,
    "_rels/.rels": rootrels,
    "word/document.xml": doc,
    "word/styles.xml": styles,
    "word/numbering.xml": numbering,
    "word/settings.xml": settings,
    "word/header1.xml": header,
    "word/footer1.xml": footer,
    "word/_rels/document.xml.rels": rels,
    "docProps/core.xml": core,
    "docProps/app.xml": app,
}
path = OUT / "scene_generation_workflow_zh.docx"
with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
    for name, node in parts.items():
        archive.writestr(
            name, ET.tostring(node, encoding="utf-8", xml_declaration=True)
        )
print(
    "WORD",
    path.stat().st_size,
    "bytes",
    len(doc.findall(".//{" + W + "}tbl")),
    "tables",
)
