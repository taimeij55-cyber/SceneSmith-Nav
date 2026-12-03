# SceneSmith 导航场景生成全流程详解与逐物体实测记录

更新日期：2026-11-27（Asia/Shanghai）。主样本：`outputs/nav_natural_demo`。本报告基于保留的原始日志、配置快照、最终场景状态和当前源码重建；不是仅根据 Prompt 解释理想流程。

阅读顺序：先看第 1–4 节理解运行边界与数据契约，再看第 5–12 节的实现；第 13–17 节给出逐家具、逐资产、逐场景物体、支撑与复合关系；最后是产物、CLI、性能与证据索引。Markdown 表格最适合检索对象 ID，配套 CSV 适合排序统计，Word 文档适合离线阅读。

## 1. 事实口径：当前源码、历史实测、未记录信息必须分开

本次实测场景生成于 2026-11-26；机器人视频于之后独立渲染。当前源码已接入自动视频，因此未来新运行在生成 3D 场景和导航验收之后还要等待视频完成。历史 `pipeline_timings.json` 只包含六个 Stage 3–5 条目，没有记录视频，不应将它解释为从 Prompt 到视频的完整总时间。

“生成一个物体”至少有五种含义：① LLM 决定需要它；② 查询候选并选择已有资产；③ 复制/缩放资产并登记模板；④ 把实例放入场景；⑤ 检查、移动、重建、物理处理后保留在最终场景。它们发生时间不同。当前主配置使用 SAM3D Objects 预生成资产检索，不能把它说成每件家具都重新运行 SAM3D 扩散生成网络。

本报告中的时间按日志字面时间记录，未对历史主机时钟做未经证实的时区转换；更新日期采用客户端 Asia/Shanghai。单调时钟 `seconds` 用于阶段耗时，日志时间用于事件顺序。没有调用起止配对的 Stage 0、整屋导出、最终验收与早先视频，不编造精确秒数。

逐资产“局部加载耗时”从该资产 UID 的 needs/cache hit 日志到 loaded 日志，主要包括缓存提取、文件复制、缩放和登记，不能代表完整检索、LLM 重排与决策时间。批次请求到完成是共享等待窗口，不可对每个资产分别求和。HTTP 200 日志通常是响应头到达时间，流式响应还可能在继续，既不是完整推理结束时刻也不是独立模型耗时。

最终 JSON 中的对象数量不等于资产模板数量、不等于物理刚体数量，也不等于 Blender 网格数。一个模板可多次实例化；stack/filled_container 可把多个成员合为一个场景对象；建筑门窗与地板也可能在 layout/模型结构中而不在 rooms.objects 计数里。

## 2. 主样本结果与机器人参数

导航指令：`从玄关直走穿过门进入客厅，左转直走，在落地灯前面停下`。

| 参数 | 值 |
| --- | --- |
| agent_radius | 0.25 |
| safe_distance | 0.5 |
| min_door_width | 1.2 |
| robot_height | 0.6 |
| z_min | 0.03 |

| 验收指标 | 实测值 |
| --- | --- |
| passed | True |
| min_clearance_m | 0.5374483699535499 |
| hard_clearance_ok | True |
| safe_clearance_ok | True |
| landmarks_complete | True |
| blacklist_clean | True |
| issues | [] |

| 房间 | wall | furniture | wall_mounted | ceiling_mounted | manipuland | 合计 |
| --- | --- | --- | --- | --- | --- | --- |
| hallway | 4 | 3 | 6 | 5 | 3 | 21 |
| living_room | 4 | 15 | 6 | 5 | 62 | 92 |

机器人 agent_radius=0.25m 是硬碰撞半径；safe_distance=0.50m 是希望维持的路径净空半径；robot_height=0.60m 与 z_min=0.03m 定义障碍高度切片。相机高度 0.50m 是成像参数，不是碰撞体高度。门洞至少 1.20m。验收 min_clearance 是路径采样点到占据栅格单元的欧氏距离，不是家具中心距，也不是三维网格最近距离。

## 3. 总体执行顺序：先建筑、再家具、再逐房间补全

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

同一 Stage 5 房间也不是全部小物体都摆完才交给模型看：先 VLM 选要布置的家具，之后每件家具分别观察、设计、摆放、批评和修改，期间可以反复渲染观察。一个 generate_assets 请求可能批量选十几种资产，实例却分几轮放置。并行候选选择与串行实例摆放并不矛盾。

## 4. 有记录的阶段耗时

| 阶段 | 作用域 | 秒 | 分秒 | 占已记录阶段合计 |
| --- | --- | --- | --- | --- |
| Stage 1 布局 | 全局 | 639.023 | 639.023s（10分39.02秒） | 9.25% |
| Stage 1 放线及预览 | 全局 | 0.255 | 0.255s（0分00.26秒） | 0.00% |
| Stage 2 | hallway | 603.047 | 603.047s（10分03.05秒） | 8.73% |
| Stage 2 | living_room | 652.897 | 652.897s（10分52.90秒） | 9.45% |
| stage3_wall | hallway | 275.751 | 275.751s（4分35.75秒） | 3.99% |
| stage4_ceiling | hallway | 251.452 | 251.452s（4分11.45秒） | 3.64% |
| stage5_manipulands | hallway | 235.261 | 235.261s（3分55.26秒） | 3.41% |
| stage3_wall | living_room | 351.623 | 351.623s（5分51.62秒） | 5.09% |
| stage4_ceiling | living_room | 244.269 | 244.269s（4分04.27秒） | 3.54% |
| stage5_manipulands | living_room | 3653.335 | 3653.335s（60分53.34秒） | 52.89% |

以上串行阶段计时合计 **6906.914s（115分06.91秒）**。不含未记录的 Stage 0、阶段间初始化、最终整屋导出/验收与后补视频，不能称为完整端到端精确总耗时。

## 5. Stage 0：从自然语言到 NavBlueprint

入口 `NavigationPlanner.plan(instruction)`；`pipeline.main()` 从 --prompt 启动时先实例化 RobotProfile，再调用规划器。--blueprint 则从 JSON 读入并校验，跳过这次 LLM 调用。

输入是自然语言指令、机器人尺寸与安全距离、规划 system prompt；输出是 Pydantic v2 NavBlueprint。LLM 决定语义拆分、房间与连接、运动段、地标 query、相对关系和布局文字，Python 负责契约校验。JSON 解析、语义约束失败会按规划器既有重试逻辑反馈给模型；不会直接开始摆家具。

rooms 的 ID 是抽象导航房间 ID；transitions 描述跨房间连接；segments 按 seg_id 表示 straight、cross_doorway、turn_left/right/around 等顺序动作；landmarks 的 anchor_seg_id 与 relation 把目标或沿路参照物绑定到路径；layout_prompt_en 仅面向建筑布局；distractor_blacklist 保存地标相似词。

layout_prompt_en 约束只描述房间类型、风格、空间形态、连接顺序与宽敞无门扇门洞，不提前虚构绝对东南西北和具体家具坐标。Stage 0 中的 ahead_of_end 是相对终点前方，还不是世界 XY。

schema.py 进行房间引用、过门连通、动作长度/转角、地标绑定等校验；过门前一段 end_blocking 必须 none；wall_or_furniture_ahead 前向探测范围为 [0.45,1.00]m，与其他平移段距离阈值 0.25m，避免把折返中途的来路当成可放障碍的尽头；正常转弯不应被旧 [0.15,0.85]m 探针误杀。landmark_ahead 必须存在相同 anchor_seg_id 的 ahead_of_end 地标，侧面 target 不能冒充前方目标；地标原始 asset_query 自动小写去重并入黑名单。

本次 Stage 0 没有独立持久化的调用起止计时，故不填过去文档中的 15–25 秒猜测。蓝图保存在 stage1/blueprint.json，可审查模型实际输出。

## 5.1 本次实际运动段

| seg_id | 真实房间 | action | start_xy | end_xy | yaw_deg | 实际长度m |
| --- | --- | --- | --- | --- | --- | --- |
| 0 | hallway | straight | [-3.61, 4.87920427910458] | [-2.0599999999999996, 4.87920427910458] | 0.0 | 1.55 |
| 1 | living_room | cross_doorway | [-2.0599999999999996, 4.87920427910458] | [-0.6599999999999997, 4.87920427910458] | 0.0 | 1.4 |
| 2 | living_room | straight | [-0.6599999999999997, 4.87920427910458] | [0.5400000000000003, 4.87920427910458] | 0.0 | 1.2 |
| 3 | living_room | turn_left | [0.5400000000000003, 4.87920427910458] | [0.5400000000000003, 4.87920427910458] | 90.0 | 0.0 |
| 4 | living_room | straight | [0.5400000000000003, 4.87920427910458] | [0.5400000000000004, 7.07920427910458] | 90.0 | 2.2 |

## 6. Stage 1：原生户型、材质、门洞与确定性放线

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

输出 anchored_plan.json 的所有走廊与地标位置都是世界坐标；corridor_preview.png 只验几何计划，不表示真实家具已经生成。

## 6.4 本次房间和门洞的真实几何

| room_id | position（布局角点） | width | depth |
| --- | --- | --- | --- |
| kitchen | [0.0, 0.0] | 3.6 | 3.6 |
| bedroom | [-3.8, 0.40000000000000036] | 3.8 | 2.8 |
| living_room | [-1.3599999999999999, 3.6] | 5.0 | 6.0 |
| hallway | [-4.16, 3.2] | 2.8 | 2.8 |
| bathroom | [-4.16, 6.0] | 2.8 | 2.4 |

| door_id | room_a | room_b | width | height |
| --- | --- | --- | --- | --- |
| door_1 | hallway | None | 1.2 | 2.1 |
| door_2 | living_room | hallway | 1.5 | 2.1 |
| door_3 | hallway | bathroom | 1.2 | 2.1 |
| door_4 | bedroom | hallway | 1.2 | 2.1 |
| door_5 | kitchen | living_room | 1.9 | 2.1 |

## 7. Stage 2：关键物先落位、家具 Agent 再填充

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

输出：每房间 scene_state、资产 registry 与网格/SDF、stage2_manifest.json、全屋 checkpoint scene_state.json、stage2_preview.png 和 run_summary。预览中的蓝色为锁定地标或支撑家具，橙色阻挡物，灰色背景家具，黄色走廊。

## 7.4 本次关键物清单

```json
{
  "placed_landmarks": [
    {
      "landmark_id": "lm_floor_lamp",
      "role": "target",
      "room_id": "living_room",
      "placement_level": "floor",
      "object_id": "living_room_floor_lamp_0",
      "support_object_id": null,
      "position_xy": [
        0.5400000000000004,
        7.9792042791045805
      ],
      "yaw_deg": 270.0
    }
  ],
  "placed_blockers": [
    {
      "seg_id": 2,
      "room_id": "living_room",
      "object_id": "living_room_small_side_table_0",
      "position_xy": [
        1.3400000000000003,
        4.87920427910458
      ],
      "yaw_deg": 90.0
    }
  ],
  "locked_object_ids": [
    "living_room_floor_lamp_0",
    "living_room_small_side_table_0"
  ]
}
```

## 8. Stage 3：墙面物体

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

当前没有因先前讨论自动关闭 per_furniture_postprocessing；快速模式曾被建议，但应以当前合成配置/实际日志为准，不能把建议写成已实现优化。若以后关闭后处理，还要单独处理 stack/fill/pile 工具内部仿真。最终导航净空、地标锁定与邻域干扰验收不应为了省装饰仿真而关闭。

## 11. 资产获取、模型调用与并行边界

AssetManager.generate_assets → _retrieve_sam3d_objects → Sam3DObjects.search/select/copy_to → _create_scene_object → AssetRegistry。search 基于元数据和词项匹配排序，类别/尺寸限制参与候选；select 可用 LLM 重排 top-k。当前通常 top_k=16、parallel_workers=4，精确配置见 furniture_config 与对应阶段配置。

并行线程提交 select，全部完成后按原请求顺序消费结果并复制/登记模板，使 ID 与落盘顺序稳定。因此日志中 Registered asset A→B→C 是消费顺序，不能推断三个 LLM 选择完全串行。SAM3D Objects needs 某 tar 只表示进入需要该 shard 的路径，即使本地 tar 已完整也可能产生此日志，不能据此把全部秒数叫下载时间。

预生成资产已包含 glTF、纹理、SDF/物理参数，当前路径跳过在线网格生成、canonicalization 和重新凸分解；启动了原生 ConvexDecompositionServer 不等于每件准备资产都做凸分解。资产复制到运行目录后可独立缩放，不修改共享库或其他实例。metadata.asset_source/object_uid 可追溯原始资产。

模型分工：DeepSeek 经 OpenAI 风格接口负责 Planner、Designer、Critic、候选重排、VLM 观察相关推理与可能的会话压缩；CLIP 服务用于 AmbientCG 材质检索；HSM 用于支撑面几何提取；Blender 渲染用于提供观察图；Drake/优化求解器进行几何与物理检查；Shapely/numpy/scipy 进行确定性放线和栅格验收。资产来自预生成库，不意味着所有阶段无模型调用。

下表仅统计每份独立阶段日志中的 DeepSeek responses HTTP 200 行与 Tool called 行，未重复计入复制到 final 的 Stage 1/2 日志。单个 HTTP 请求不能仅凭 endpoint 判定是哪位 Agent，故不伪造逐 Agent 精确 API 时长。

| 房间 | 阶段 | 日志首时刻 | 日志末时刻 | HTTP200行 | Tool调用行 |
| --- | --- | --- | --- | --- | --- |
| all | stage1 | 2026-11-26 17:46:43,088 | 2026-11-26 17:57:16,709 | 57 | 120 |
| hallway | stage2 | 2026-11-26 17:57:17,906 | 2026-11-26 18:07:22,381 | 130 | 107 |
| living_room | stage2 | 2026-11-26 18:07:22,383 | 2026-11-26 18:18:16,812 | 83 | 124 |
| hallway | stage3_wall | 2026-11-26 18:18:17,648 | 2026-11-26 18:22:53,399 | 36 | 55 |
| hallway | stage4_ceiling | 2026-11-26 18:22:53,415 | 2026-11-26 18:27:04,866 | 50 | 56 |
| hallway | stage5_manipulands | 2026-11-26 18:27:04,882 | 2026-11-26 18:31:00,143 | 36 | 30 |
| living_room | stage3_wall | 2026-11-26 18:31:00,166 | 2026-11-26 18:36:51,787 | 39 | 49 |
| living_room | stage4_ceiling | 2026-11-26 18:36:51,810 | 2026-11-26 18:40:56,078 | 30 | 48 |
| living_room | stage5_manipulands | 2026-11-26 18:40:56,099 | 2026-11-26 19:41:49,434 | 271 | 311 |

## 12. 整屋导出、终态验收和自动导航视频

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

历史这个视频是之后单独渲染，只有播放时长与文件验证，没有可信的 pipeline 渲染耗时字段；当前未来运行会在 pipeline_timings 加 room_id=__house__、stage=navigation_video 条目。视频渲染会增加总耗时，评测须分别报告场景生成耗时与视频交付耗时。

## 13. Stage 5 逐承重家具处理顺序和时间窗口

时间从 Populating furniture 开始，到下一件家具开始（末件到日志结尾）。包含当前家具工作流、后处理及可能清理；不是单个 LLM 推理时间。

| 房间 | 处理家具 | 开始 | 窗口结束 | 窗口秒数 | 证据 |
| --- | --- | --- | --- | --- | --- |
| hallway | narrow_oak_console_0 | 2026-11-26 18:27:46,695 | 2026-11-26 18:31:00,143 | 193.448 | [outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log:31](../outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log#L31) |
| living_room | oak_bookshelf_0 | 2026-11-26 18:42:00,204 | 2026-11-26 19:04:32,706 | 1352.502 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:34](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L34) |
| living_room | oak_coffee_table_0 | 2026-11-26 19:04:32,706 | 2026-11-26 19:12:57,455 | 504.749 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:827](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L827) |
| living_room | oak_dining_table_0 | 2026-11-26 19:12:57,455 | 2026-11-26 19:27:14,959 | 857.504 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1332](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1332) |
| living_room | oak_side_table_0 | 2026-11-26 19:27:14,959 | 2026-11-26 19:33:12,257 | 357.298 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2232](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2232) |
| living_room | linen_sofa_0 | 2026-11-26 19:33:12,257 | 2026-11-26 19:41:49,434 | 517.177 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2740](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2740) |

## 14. 逐资产模板获取记录

以下覆盖日志中成功 loaded 的模板，包括最后未保留或只作为复合成员的模板。批次请求时间是共享调用起点，局部加载起点在候选选择之后；局部耗时未含整个模型决策。按记录时间全局排序，不能解释为所有选择请求串行。

| 房间/阶段 | 模板ID | 原库UID | 批次请求 | 局部起点 | loaded | 局部秒 | 证据 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| hallway/stage2 | oak_console_0 | console_table-1d8f9844dfdd | 2026-11-26 17:58:05,438 | 2026-11-26 17:58:14,078 | 2026-11-26 17:58:17,475 | 3.397 | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:54](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L54) |
| hallway/stage2 | entry_bench_0 | entry_bench-7bc839c41e0e | 2026-11-26 17:58:05,438 | 2026-11-26 17:58:17,475 | 2026-11-26 17:58:20,602 | 3.127 | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:58](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L58) |
| hallway/stage2 | plant_pot_0 | potted_plant-b34a9db19672 | 2026-11-26 17:58:05,438 | 2026-11-26 17:58:20,602 | 2026-11-26 17:58:20,617 | 0.015 | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:64](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L64) |
| hallway/stage2 | narrow_oak_console_0 | console_table-1d8f9844dfdd | 2026-11-26 18:00:03,225 | 2026-11-26 18:00:06,380 | 2026-11-26 18:00:06,406 | 0.026 | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:218](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L218) |
| hallway/stage2 | slim_floor_lamp_0 | floor_lamp-946587bda762 | 2026-11-26 18:02:05,782 | 2026-11-26 18:02:10,461 | 2026-11-26 18:02:14,905 | 4.444 | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:432](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L432) |
| hallway/stage2 | umbrella_stand_0 | umbrella_stand-c6c5840e3f14 | 2026-11-26 18:02:05,782 | 2026-11-26 18:02:14,906 | 2026-11-26 18:02:14,930 | 0.024 | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:438](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L438) |
| hallway/stage2 | narrow_entry_bench_0 | entry_bench-97c8aa37c900 | 2026-11-26 18:03:10,720 | 2026-11-26 18:03:12,728 | 2026-11-26 18:03:16,548 | 3.82 | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:474](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L474) |
| hallway/stage2 | tall_plant_0 | potted_ficus_tree-828500256b89 | 2026-11-26 18:04:05,906 | 2026-11-26 18:04:08,445 | 2026-11-26 18:04:08,472 | 0.027 | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:532](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L532) |
| hallway/stage2 | tall_snake_plant_0 | floor_planter-8abc601929b2 | 2026-11-26 18:04:38,859 | 2026-11-26 18:04:40,814 | 2026-11-26 18:04:44,765 | 3.951 | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:552](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L552) |
| hallway/stage2 | light_umbrella_stand_0 | umbrella_stand-c6c5840e3f14 | 2026-11-26 18:05:33,231 | 2026-11-26 18:05:34,763 | 2026-11-26 18:05:34,788 | 0.025 | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:620](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L620) |
| living_room/stage2 | floor_lamp_0 | floor_lamp-a7834c6eaab2 | 2026-11-26 18:07:43,506 | 2026-11-26 18:07:46,338 | 2026-11-26 18:07:46,356 | 0.018 | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:19](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L19) |
| living_room/stage2 | small_side_table_0 | side_table-57bce69ffb1b | 2026-11-26 18:07:46,362 | 2026-11-26 18:07:49,193 | 2026-11-26 18:07:52,484 | 3.291 | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:28](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L28) |
| living_room/stage2 | linen_sofa_0 | sofa-a5810be52249 | 2026-11-26 18:09:52,778 | 2026-11-26 18:10:00,195 | 2026-11-26 18:10:03,925 | 3.73 | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:212](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L212) |
| living_room/stage2 | terracotta_armchair_0 | lounge_armchair-cbcf2a603d83 | 2026-11-26 18:09:52,778 | 2026-11-26 18:10:03,925 | 2026-11-26 18:10:06,975 | 3.05 | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:216](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L216) |
| living_room/stage2 | boucle_armchair_0 | accent_armchair-f994b27fb2fc | 2026-11-26 18:09:52,778 | 2026-11-26 18:10:06,976 | 2026-11-26 18:10:08,739 | 1.763 | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:220](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L220) |
| living_room/stage2 | oak_coffee_table_0 | coffee_table-cbcb001f79e8 | 2026-11-26 18:09:52,778 | 2026-11-26 18:10:08,739 | 2026-11-26 18:10:08,753 | 0.014 | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:226](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L226) |
| living_room/stage2 | oak_bookshelf_0 | bookshelf-de3c4a61a305 | 2026-11-26 18:09:52,778 | 2026-11-26 18:10:08,754 | 2026-11-26 18:10:11,912 | 3.158 | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:232](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L232) |
| living_room/stage2 | potted_plant_0 | potted_ficus_tree-828500256b89 | 2026-11-26 18:09:52,778 | 2026-11-26 18:10:11,913 | 2026-11-26 18:10:11,949 | 0.036 | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:238](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L238) |
| living_room/stage2 | oak_dining_table_0 | dining_table-fc431fc1d0dd | 2026-11-26 18:09:52,778 | 2026-11-26 18:10:11,949 | 2026-11-26 18:10:14,063 | 2.114 | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:244](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L244) |
| living_room/stage2 | oak_dining_chair_0 | dining_chair-95c328bc516e | 2026-11-26 18:09:52,778 | 2026-11-26 18:10:14,063 | 2026-11-26 18:10:17,208 | 3.145 | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:250](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L250) |
| living_room/stage2 | oak_side_table_0 | side_table-b7352db18382 | 2026-11-26 18:13:57,105 | 2026-11-26 18:13:58,825 | 2026-11-26 18:14:02,106 | 3.281 | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:548](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L548) |
| living_room/stage2 | linen_bench_0 | bedroom_bench-d39e0122c24d | 2026-11-26 18:15:48,006 | 2026-11-26 18:15:51,637 | 2026-11-26 18:15:54,779 | 3.142 | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:729](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L729) |
| living_room/stage2 | compact_bench_0 | window_bench-a3eb0f75f21e | 2026-11-26 18:16:08,095 | 2026-11-26 18:16:10,202 | 2026-11-26 18:16:13,977 | 3.775 | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:745](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L745) |
| hallway/stage3_wall | mirror_oak_rect_0 | mirror-ac0e6f4dcfc5 | 2026-11-26 18:19:06,683 | 2026-11-26 18:19:19,797 | 2026-11-26 18:19:19,811 | 0.014 | [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:69](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L69) |
| hallway/stage3_wall | print_fern_small_0 | botanical_print-7edd4f270a90 | 2026-11-26 18:19:06,683 | 2026-11-26 18:19:19,812 | 2026-11-26 18:19:21,560 | 1.748 | [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:75](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L75) |
| hallway/stage3_wall | print_eucalyptus_small_0 | botanical_print-d2ffbe232cb7 | 2026-11-26 18:19:06,683 | 2026-11-26 18:19:21,560 | 2026-11-26 18:19:25,062 | 3.502 | [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:81](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L81) |
| hallway/stage3_wall | clock_round_black_0 | wall_clock-75b566bab9e8 | 2026-11-26 18:19:06,683 | 2026-11-26 18:19:25,062 | 2026-11-26 18:19:28,248 | 3.186 | [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:87](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L87) |
| hallway/stage3_wall | art_abstract_neutral_0 | canvas_print-55f8b49fef04 | 2026-11-26 18:19:06,683 | 2026-11-26 18:19:28,248 | 2026-11-26 18:19:31,601 | 3.353 | [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:91](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L91) |
| hallway/stage3_wall | woven_panel_small_0 | wall_hanging-8501e877e3a2 | 2026-11-26 18:21:40,140 | 2026-11-26 18:21:57,201 | 2026-11-26 18:22:00,353 | 3.152 | [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:410](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L410) |
| hallway/stage4_ceiling | brass_linen_drum_0 | semi_flush_drum_ceiling_light-0c49b0da1c71 | 2026-11-26 18:23:27,907 | 2026-11-26 18:23:52,373 | 2026-11-26 18:23:55,412 | 3.039 | [outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log:52](../outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log#L52) |
| hallway/stage4_ceiling | mini_downlight_0 | ceiling_downlight-bf77bc5fdd89 | 2026-11-26 18:23:27,907 | 2026-11-26 18:23:55,412 | 2026-11-26 18:23:59,064 | 3.652 | [outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log:58](../outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log#L58) |
| hallway/stage5_manipulands | oak_catchall_tray_0 | catchall_tray-ddfa8434807e | 2026-11-26 18:28:11,968 | 2026-11-26 18:28:19,271 | 2026-11-26 18:28:22,988 | 3.717 | [outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log:78](../outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log#L78) |
| hallway/stage5_manipulands | brass_keys_0 | keys-99fa18c5faa4 | 2026-11-26 18:28:11,968 | 2026-11-26 18:28:22,989 | 2026-11-26 18:28:26,531 | 3.542 | [outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log:84](../outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log#L84) |
| hallway/stage5_manipulands | white_envelope_0 | white_paper_envelope-7447cc119140 | 2026-11-26 18:28:11,968 | 2026-11-26 18:28:26,531 | 2026-11-26 18:28:30,077 | 3.546 | [outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log:88](../outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log#L88) |
| hallway/stage5_manipulands | ceramic_small_bowl_0 | small_shallow_ceramic_bowl-234c806ba7c2 | 2026-11-26 18:28:11,968 | 2026-11-26 18:28:30,077 | 2026-11-26 18:28:33,957 | 3.88 | [outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log:94](../outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log#L94) |
| living_room/stage3_wall | art_slim_vertical_0 | print-60eea165793d | 2026-11-26 18:32:11,507 | 2026-11-26 18:32:26,566 | 2026-11-26 18:32:29,627 | 3.061 | [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:73](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L73) |
| living_room/stage3_wall | art_canvas_large_0 | canvas_artwork-0de847ee3a1c | 2026-11-26 18:32:11,507 | 2026-11-26 18:32:29,627 | 2026-11-26 18:32:33,184 | 3.557 | [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:79](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L79) |
| living_room/stage3_wall | mirror_round_oak_0 | mirror-7dc4987faa56 | 2026-11-26 18:32:11,507 | 2026-11-26 18:32:33,184 | 2026-11-26 18:32:36,483 | 3.299 | [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:83](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L83) |
| living_room/stage3_wall | clock_oak_minimal_0 | clock-06d1608f5774 | 2026-11-26 18:32:11,507 | 2026-11-26 18:32:36,483 | 2026-11-26 18:32:36,489 | 0.006 | [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:87](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L87) |
| living_room/stage3_wall | print_botanical_small_0 | botanical_print-97fd509db40d | 2026-11-26 18:32:11,507 | 2026-11-26 18:32:36,489 | 2026-11-26 18:32:36,498 | 0.009 | [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:93](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L93) |
| living_room/stage3_wall | art_tall_panel_0 | canvas_panel-d10dc5c13ae7 | 2026-11-26 18:34:40,069 | 2026-11-26 18:34:50,996 | 2026-11-26 18:34:51,016 | 0.02 | [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:250](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L250) |
| living_room/stage3_wall | art_portrait_panel_0 | canvas_print-f3b8d75d5844 | 2026-11-26 18:34:56,964 | 2026-11-26 18:35:13,107 | 2026-11-26 18:35:19,069 | 5.962 | [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:261](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L261) |
| living_room/stage4_ceiling | drum_chandelier_0 | chandelier-4ff7783e9f37 | 2026-11-26 18:37:45,439 | 2026-11-26 18:37:56,683 | 2026-11-26 18:38:00,646 | 3.963 | [outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log:54](../outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log#L54) |
| living_room/stage4_ceiling | oak_dome_pendant_0 | pendant_light-1f694cf9652e | 2026-11-26 18:37:45,439 | 2026-11-26 18:38:00,646 | 2026-11-26 18:38:03,954 | 3.308 | [outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log:60](../outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log#L60) |
| living_room/stage4_ceiling | opal_flush_mount_0 | flush_mount-49e5954036a5 | 2026-11-26 18:37:45,439 | 2026-11-26 18:38:03,954 | 2026-11-26 18:38:06,965 | 3.011 | [outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log:66](../outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log#L66) |
| living_room/stage5_manipulands | book_navy_0 | hardcover_book-af951550b0cd | 2026-11-26 18:42:47,955 | 2026-11-26 18:43:07,461 | 2026-11-26 18:43:09,216 | 1.755 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:88](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L88) |
| living_room/stage5_manipulands | book_ochre_0 | paperback_book-39f218007bbb | 2026-11-26 18:42:47,955 | 2026-11-26 18:43:09,216 | 2026-11-26 18:43:12,363 | 3.147 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:94](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L94) |
| living_room/stage5_manipulands | book_olive_0 | hardcover_book-14b2aaf8efa4 | 2026-11-26 18:42:47,955 | 2026-11-26 18:43:12,363 | 2026-11-26 18:43:12,373 | 0.01 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:100](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L100) |
| living_room/stage5_manipulands | book_terra_0 | paperback_book-8e8bbf1595ab | 2026-11-26 18:42:47,955 | 2026-11-26 18:43:12,373 | 2026-11-26 18:43:15,514 | 3.141 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:106](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L106) |
| living_room/stage5_manipulands | book_charcoal_0 | hardcover_book-6ba7e37dea37 | 2026-11-26 18:42:47,955 | 2026-11-26 18:43:15,515 | 2026-11-26 18:43:17,653 | 2.138 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:112](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L112) |
| living_room/stage5_manipulands | book_teal_0 | clothbound_book-184044b80666 | 2026-11-26 18:42:47,955 | 2026-11-26 18:43:17,654 | 2026-11-26 18:43:21,047 | 3.393 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:118](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L118) |
| living_room/stage5_manipulands | bud_vase_0 | bud_vase-bc541024bc6a | 2026-11-26 18:42:47,955 | 2026-11-26 18:43:21,047 | 2026-11-26 18:43:24,409 | 3.362 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:124](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L124) |
| living_room/stage5_manipulands | sculpture_0 | abstract_ceramic_sculpture-52230dbd14fe | 2026-11-26 18:42:47,955 | 2026-11-26 18:43:24,409 | 2026-11-26 18:43:26,582 | 2.173 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:130](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L130) |
| living_room/stage5_manipulands | photo_frame_0 | picture_frame-e56acb726364 | 2026-11-26 18:42:47,955 | 2026-11-26 18:43:26,582 | 2026-11-26 18:43:29,919 | 3.337 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:136](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L136) |
| living_room/stage5_manipulands | succulent_0 | potted_succulent-85c6810ce7a1 | 2026-11-26 18:42:47,955 | 2026-11-26 18:43:29,919 | 2026-11-26 18:43:33,084 | 3.165 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:142](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L142) |
| living_room/stage5_manipulands | bookend_0 | brass_bookend-1960cd695597 | 2026-11-26 18:42:47,955 | 2026-11-26 18:43:33,084 | 2026-11-26 18:43:36,605 | 3.521 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:148](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L148) |
| living_room/stage5_manipulands | ceramic_bowl_0 | fruit_bowl-a3eb1713ca9a | 2026-11-26 18:42:47,955 | 2026-11-26 18:43:36,605 | 2026-11-26 18:43:40,102 | 3.497 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:152](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L152) |
| living_room/stage5_manipulands | magazine_stack_0 | magazine_cover_sheet-5ca4eeecd393 | 2026-11-26 19:05:47,163 | 2026-11-26 19:05:56,026 | 2026-11-26 19:05:59,452 | 3.426 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:874](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L874) |
| living_room/stage5_manipulands | coaster_0 | cork_coaster-53e00431160a | 2026-11-26 19:05:47,163 | 2026-11-26 19:05:59,452 | 2026-11-26 19:06:05,874 | 6.422 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:878](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L878) |
| living_room/stage5_manipulands | wood_tray_0 | serving_tray-d47dbe948c1f | 2026-11-26 19:05:47,163 | 2026-11-26 19:06:05,874 | 2026-11-26 19:06:09,172 | 3.298 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:882](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L882) |
| living_room/stage5_manipulands | candle_0 | glass_candle-f3f923ad76b5 | 2026-11-26 19:05:47,163 | 2026-11-26 19:06:09,172 | 2026-11-26 19:06:12,287 | 3.115 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:888](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L888) |
| living_room/stage5_manipulands | tv_remote_0 | tv_remote_control-c9650be4d795 | 2026-11-26 19:05:47,163 | 2026-11-26 19:06:12,287 | 2026-11-26 19:06:15,358 | 3.071 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:894](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L894) |
| living_room/stage5_manipulands | magazine_single_0 | contemporary_design_magazine-a9c09f2f51e5 | 2026-11-26 19:09:34,148 | 2026-11-26 19:09:42,313 | 2026-11-26 19:09:51,142 | 8.829 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1083](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1083) |
| living_room/stage5_manipulands | book_flat_rust_0 | hardcover_book-996f1de5618d | 2026-11-26 19:09:34,148 | 2026-11-26 19:09:51,142 | 2026-11-26 19:09:54,219 | 3.077 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1089](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1089) |
| living_room/stage5_manipulands | apple_red_0 | red_apple_1-a5e8402bd84d | 2026-11-26 19:13:33,570 | 2026-11-26 19:13:41,664 | 2026-11-26 19:13:44,875 | 3.211 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1378](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1378) |
| living_room/stage5_manipulands | orange_fruit_0 | orange_citrus_fruit-3689b26ce1cd | 2026-11-26 19:13:33,570 | 2026-11-26 19:13:44,875 | 2026-11-26 19:13:50,272 | 5.397 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1384](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1384) |
| living_room/stage5_manipulands | eucalyptus_sprig_0 | eucalyptus_sprig-5995294753d2 | 2026-11-26 19:13:33,570 | 2026-11-26 19:13:50,272 | 2026-11-26 19:13:53,598 | 3.326 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1390](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1390) |
| living_room/stage5_manipulands | eucalyptus_short_0 | eucalyptus_sprig-5995294753d2 | 2026-11-26 19:19:14,359 | 2026-11-26 19:19:16,745 | 2026-11-26 19:19:16,764 | 0.019 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1631](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1631) |
| living_room/stage5_manipulands | linen_runner_0 | table_runner-f731ed3eb84f | 2026-11-26 19:22:09,366 | 2026-11-26 19:22:13,904 | 2026-11-26 19:22:13,926 | 0.022 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1820](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1820) |
| living_room/stage5_manipulands | table_runner_cloth_0 | table_runner-f731ed3eb84f | 2026-11-26 19:23:16,097 | 2026-11-26 19:23:18,535 | 2026-11-26 19:23:18,602 | 0.067 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1929](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1929) |
| living_room/stage5_manipulands | cream_mug_0 | coffee_mug-9991a3e7bb0b | 2026-11-26 19:27:42,345 | 2026-11-26 19:27:46,009 | 2026-11-26 19:27:49,309 | 3.3 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2276](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2276) |
| living_room/stage5_manipulands | small_cream_mug_0 | coffee_mug-930d2aa50acf | 2026-11-26 19:29:48,287 | 2026-11-26 19:29:53,943 | 2026-11-26 19:30:00,888 | 6.945 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2448](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2448) |
| living_room/stage5_manipulands | folded_throw_blanket_0 | throw_blanket-aad22e1023cc | 2026-11-26 19:33:58,803 | 2026-11-26 19:34:14,790 | 2026-11-26 19:34:18,118 | 3.328 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2785](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2785) |
| living_room/stage5_manipulands | sage_accent_pillow_0 | accent_pillow-04f7f62e73d7 | 2026-11-26 19:33:58,803 | 2026-11-26 19:34:18,118 | 2026-11-26 19:34:18,134 | 0.016 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2789](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2789) |
| living_room/stage5_manipulands | flat_accent_cushion_0 | throw_pillow_cushion-5f6a27851a5f | 2026-11-26 19:35:00,187 | 2026-11-26 19:35:02,487 | 2026-11-26 19:35:05,597 | 3.11 | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2829](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2829) |

## 15. 最终逐物体清单、最早落位时间与支撑关系

下面每一行来自最终 scene_state.json，因而包括 113 个最终对象，而非只列“好看的例子”。局部加载秒数匹配同房间/阶段 registry 的几何路径；共享一个模板的多个实例会重复显示同一加载耗时，统计时必须按模板去重。

首次落位来自原生工具 Successfully placed/created 的直接日志。没有匹配时写“未记录/非直接放置”，包括建筑墙、导航预放置和部分复合创建；不能用文件修改时间代替。当前对象 ID 可能在工作流中被删除后重用，所以“首次”是该 ID 在该房间日志里的最早放置事件，不保证是最终幸存生命周期的精确起点。最终坐标来自 JSON，不是首次落位坐标。最后移动/物理更新另见事件 CSV。

墙面安装关系优先看日志的 on wall 与原生放置数据，不伪造 surface 支撑；普通家具和墙体没有 parent_surface_id 是正常情况。

### 15.1 hallway

| 对象ID | 类别/阶段 | 资产模板 | loaded | 局部加载秒 | 最早直接落位 | 支撑对象/面 | nav锁定 | 最终世界XYZ |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| north_wall | wall/stage1 | 非独立模板/未匹配 | 未记录 |  | 未记录/非直接放置 | —/— | False/ | [-2.76, 5.975, 1.35] |
| south_wall | wall/stage1 | 非独立模板/未匹配 | 未记录 |  | 未记录/非直接放置 | —/— | False/ | [-2.76, 3.225, 1.35] |
| east_wall | wall/stage1 | 非独立模板/未匹配 | 未记录 |  | 未记录/非直接放置 | —/— | False/ | [-1.385, 4.6, 1.35] |
| west_wall | wall/stage1 | 非独立模板/未匹配 | 未记录 |  | 未记录/非直接放置 | —/— | False/ | [-4.135, 4.6, 1.35] |
| entry_bench_0 | furniture/stage2 | entry_bench_0 | 2026-11-26 17:58:20,602 | 3.127 | 2026-11-26 17:58:51,723 | —/— | False/ | [-3.6396, 5.7291, 0.0] |
| plant_pot_0 | furniture/stage2 | plant_pot_0 | 2026-11-26 17:58:20,617 | 0.015 | 2026-11-26 17:58:53,490 | —/— | False/ | [-1.7336, 3.5243, 0.0] |
| narrow_oak_console_0 | furniture/stage2 | narrow_oak_console_0 | 2026-11-26 18:00:06,406 | 0.026 | 2026-11-26 18:00:33,771 | —/— | False/ | [-3.6639, 3.4664, 0.0] |
| mirror_oak_rect_0 | wall_mounted/stage3_wall | mirror_oak_rect_0 | 2026-11-26 18:19:19,811 | 0.014 | 2026-11-26 18:19:35,540 | —/hallway_north | False/ | [-3.74, 5.95, 1.4] |
| print_fern_small_0 | wall_mounted/stage3_wall | print_fern_small_0 | 2026-11-26 18:19:21,560 | 1.748 | 2026-11-26 18:19:35,550 | —/hallway_south | False/ | [-3.45, 3.25, 1.45] |
| print_eucalyptus_small_0 | wall_mounted/stage3_wall | print_eucalyptus_small_0 | 2026-11-26 18:19:25,062 | 3.502 | 2026-11-26 18:19:35,553 | —/hallway_south | False/ | [-3.87, 3.25, 1.45] |
| clock_round_black_0 | wall_mounted/stage3_wall | clock_round_black_0 | 2026-11-26 18:19:28,248 | 3.186 | 2026-11-26 18:19:35,569 | —/hallway_east | False/ | [-1.41, 3.7, 1.65] |
| art_abstract_neutral_0 | wall_mounted/stage3_wall | art_abstract_neutral_0 | 2026-11-26 18:19:31,601 | 3.353 | 2026-11-26 18:19:35,574 | —/hallway_west | False/ | [-4.11, 5.5801, 1.4137] |
| woven_panel_small_0 | wall_mounted/stage3_wall | woven_panel_small_0 | 2026-11-26 18:22:00,353 | 3.152 | 2026-11-26 18:22:04,248 | —/hallway_east | False/ | [-1.41, 3.6794, 2.1153] |
| brass_linen_drum_0 | ceiling_mounted/stage4_ceiling | brass_linen_drum_0 | 2026-11-26 18:23:55,412 | 3.039 | 2026-11-26 18:24:04,737 | —/— | False/ | [-2.7, 4.6042, 2.7] |
| mini_downlight_0 | ceiling_mounted/stage4_ceiling | mini_downlight_0 | 2026-11-26 18:23:59,064 | 3.652 | 2026-11-26 18:24:04,759 | —/— | False/ | [-3.51, 3.85, 2.7] |
| mini_downlight_1 | ceiling_mounted/stage4_ceiling | mini_downlight_0 | 2026-11-26 18:23:59,064 | 3.652 | 2026-11-26 18:24:04,766 | —/— | False/ | [-2.01, 5.35, 2.7] |
| mini_downlight_2 | ceiling_mounted/stage4_ceiling | mini_downlight_0 | 2026-11-26 18:23:59,064 | 3.652 | 2026-11-26 18:25:05,420 | —/— | False/ | [-3.51, 5.35, 2.7] |
| mini_downlight_3 | ceiling_mounted/stage4_ceiling | mini_downlight_0 | 2026-11-26 18:23:59,064 | 3.652 | 2026-11-26 18:26:11,052 | —/— | False/ | [-2.01, 3.85, 2.7] |
| filled_container_0 | manipuland/composite_or_priority | 非独立模板/未匹配 | 未记录 |  | 2026-11-26 18:28:43,803 | narrow_oak_console_0/S_0 | False/ | [-3.8645, 3.4635, 0.5579] |
| white_envelope_0 | manipuland/stage5_manipulands | white_envelope_0 | 2026-11-26 18:28:30,077 | 3.546 | 2026-11-26 18:28:45,181 | narrow_oak_console_0/S_0 | False/ | [-3.5764, 3.4597, 0.5577] |
| ceramic_small_bowl_0 | manipuland/stage5_manipulands | ceramic_small_bowl_0 | 2026-11-26 18:28:33,957 | 3.88 | 2026-11-26 18:28:45,238 | narrow_oak_console_0/S_0 | False/ | [-3.4124, 3.4687, 0.5578] |

### 15.2 living_room

| 对象ID | 类别/阶段 | 资产模板 | loaded | 局部加载秒 | 最早直接落位 | 支撑对象/面 | nav锁定 | 最终世界XYZ |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| north_wall | wall/stage1 | 非独立模板/未匹配 | 未记录 |  | 未记录/非直接放置 | —/— | False/ | [1.14, 9.575, 1.35] |
| south_wall | wall/stage1 | 非独立模板/未匹配 | 未记录 |  | 未记录/非直接放置 | —/— | False/ | [1.14, 3.625, 1.35] |
| east_wall | wall/stage1 | 非独立模板/未匹配 | 未记录 |  | 未记录/非直接放置 | —/— | False/ | [3.615, 6.6, 1.35] |
| west_wall | wall/stage1 | 非独立模板/未匹配 | 未记录 |  | 未记录/非直接放置 | —/— | False/ | [-1.335, 6.6, 1.35] |
| living_room_floor_lamp_0 | furniture/stage2 | floor_lamp_0 | 2026-11-26 18:07:46,356 | 0.018 | 未记录/非直接放置 | —/— | True/landmark | [0.54, 7.9792, -0.0] |
| living_room_small_side_table_0 | furniture/stage2 | small_side_table_0 | 2026-11-26 18:07:52,484 | 3.291 | 未记录/非直接放置 | —/— | True/blocker | [1.34, 4.8792, -0.0] |
| linen_sofa_0 | furniture/stage2 | linen_sofa_0 | 2026-11-26 18:10:03,925 | 3.73 | 2026-11-26 18:10:29,919 | —/— | False/ | [1.166, 9.1577, 0.0] |
| oak_coffee_table_0 | furniture/stage2 | oak_coffee_table_0 | 2026-11-26 18:10:08,753 | 0.014 | 2026-11-26 18:10:29,924 | —/— | False/ | [1.5253, 8.158, 0.0] |
| terracotta_armchair_0 | furniture/stage2 | terracotta_armchair_0 | 2026-11-26 18:10:06,975 | 3.05 | 2026-11-26 18:10:29,927 | —/— | False/ | [2.874, 8.0367, 0.0] |
| boucle_armchair_0 | furniture/stage2 | boucle_armchair_0 | 2026-11-26 18:10:08,739 | 1.763 | 2026-11-26 18:10:29,929 | —/— | False/ | [-0.4247, 8.7755, 0.0] |
| oak_dining_table_0 | furniture/stage2 | oak_dining_table_0 | 2026-11-26 18:10:14,063 | 2.114 | 2026-11-26 18:10:29,934 | —/— | False/ | [2.6272, 5.4222, 0.0] |
| oak_bookshelf_0 | furniture/stage2 | oak_bookshelf_0 | 2026-11-26 18:10:11,912 | 3.158 | 2026-11-26 18:10:34,810 | —/— | False/ | [-1.1015, 7.4859, 0.0] |
| potted_plant_0 | furniture/stage2 | potted_plant_0 | 2026-11-26 18:10:11,949 | 0.036 | 2026-11-26 18:10:34,817 | —/— | False/ | [-0.9118, 6.1358, 0.0] |
| oak_dining_chair_0 | furniture/stage2 | oak_dining_chair_0 | 2026-11-26 18:10:17,208 | 3.145 | 2026-11-26 18:10:37,775 | —/— | False/ | [2.215, 6.1552, 0.0] |
| oak_dining_chair_1 | furniture/stage2 | oak_dining_chair_0 | 2026-11-26 18:10:17,208 | 3.145 | 2026-11-26 18:10:37,778 | —/— | False/ | [2.9981, 6.2478, 0.0] |
| oak_dining_chair_2 | furniture/stage2 | oak_dining_chair_0 | 2026-11-26 18:10:17,208 | 3.145 | 2026-11-26 18:10:37,781 | —/— | False/ | [2.2889, 4.7364, 0.0] |
| oak_dining_chair_3 | furniture/stage2 | oak_dining_chair_0 | 2026-11-26 18:10:17,208 | 3.145 | 2026-11-26 18:10:42,708 | —/— | False/ | [3.0541, 4.688, 0.0] |
| oak_side_table_0 | furniture/stage2 | oak_side_table_0 | 2026-11-26 18:14:02,106 | 3.281 | 2026-11-26 18:14:04,287 | —/— | False/ | [2.643, 8.8694, 0.0] |
| linen_bench_0 | furniture/stage2 | linen_bench_0 | 2026-11-26 18:15:54,779 | 3.142 | 2026-11-26 18:16:27,802 | —/— | False/ | [2.1047, 7.308, 0.0] |
| art_canvas_large_0 | wall_mounted/stage3_wall | art_canvas_large_0 | 2026-11-26 18:32:33,184 | 3.557 | 2026-11-26 18:32:41,369 | —/living_room_east | False/ | [3.59, 4.8296, 1.558] |
| mirror_round_oak_0 | wall_mounted/stage3_wall | mirror_round_oak_0 | 2026-11-26 18:32:36,483 | 3.299 | 2026-11-26 18:32:41,372 | —/living_room_east | False/ | [3.59, 8.6605, 1.5924] |
| clock_oak_minimal_0 | wall_mounted/stage3_wall | clock_oak_minimal_0 | 2026-11-26 18:32:36,489 | 0.006 | 2026-11-26 18:32:41,375 | —/living_room_west | False/ | [-1.31, 6.16, 1.6] |
| print_botanical_small_0 | wall_mounted/stage3_wall | print_botanical_small_0 | 2026-11-26 18:32:36,498 | 0.009 | 2026-11-26 18:32:41,377 | —/living_room_south | False/ | [3.26, 3.65, 1.5] |
| art_portrait_panel_0 | wall_mounted/stage3_wall | art_portrait_panel_0 | 2026-11-26 18:35:19,069 | 5.962 | 2026-11-26 18:35:27,388 | —/living_room_north | False/ | [1.4393, 9.55, 1.5878] |
| print_botanical_small_1 | wall_mounted/stage3_wall | print_botanical_small_0 | 2026-11-26 18:32:36,498 | 0.009 | 2026-11-26 18:35:31,611 | —/living_room_south | False/ | [2.68, 3.65, 1.5] |
| drum_chandelier_0 | ceiling_mounted/stage4_ceiling | drum_chandelier_0 | 2026-11-26 18:38:00,646 | 3.963 | 2026-11-26 18:38:10,894 | —/— | False/ | [1.24, 7.65, 2.7] |
| oak_dome_pendant_0 | ceiling_mounted/stage4_ceiling | oak_dome_pendant_0 | 2026-11-26 18:38:03,954 | 3.308 | 2026-11-26 18:38:10,897 | —/— | False/ | [2.09, 4.75, 2.7] |
| oak_dome_pendant_1 | ceiling_mounted/stage4_ceiling | oak_dome_pendant_0 | 2026-11-26 18:38:03,954 | 3.308 | 2026-11-26 18:38:10,900 | —/— | False/ | [2.69, 4.75, 2.7] |
| opal_flush_mount_0 | ceiling_mounted/stage4_ceiling | opal_flush_mount_0 | 2026-11-26 18:38:06,965 | 3.011 | 2026-11-26 18:38:10,903 | —/— | False/ | [0.04, 6.25, 2.7] |
| opal_flush_mount_1 | ceiling_mounted/stage4_ceiling | opal_flush_mount_0 | 2026-11-26 18:38:06,965 | 3.011 | 2026-11-26 18:38:10,905 | —/— | False/ | [-0.55, 6.92, 2.7] |
| ceramic_bowl_0 | manipuland/stage5_manipulands | ceramic_bowl_0 | 2026-11-26 18:43:40,102 | 3.497 | 2026-11-26 18:44:24,413 | oak_bookshelf_0/S_0 | False/ | [-1.1216, 7.8188, 0.436] |
| book_olive_0 | manipuland/stage5_manipulands | book_olive_0 | 2026-11-26 18:43:12,373 | 0.01 | 2026-11-26 18:44:24,486 | oak_bookshelf_0/S_0 | False/ | [-1.1556, 7.4984, 0.4336] |
| book_navy_0 | manipuland/stage5_manipulands | book_navy_0 | 2026-11-26 18:43:09,216 | 1.755 | 2026-11-26 18:44:24,539 | oak_bookshelf_0/S_0 | False/ | [-1.1339, 7.4381, 0.4336] |
| book_ochre_0 | manipuland/stage5_manipulands | book_ochre_0 | 2026-11-26 18:43:12,363 | 3.147 | 2026-11-26 18:44:24,586 | oak_bookshelf_0/S_0 | False/ | [-1.1189, 7.3743, 0.4336] |
| book_terra_0 | manipuland/stage5_manipulands | book_terra_0 | 2026-11-26 18:43:15,514 | 3.141 | 2026-11-26 18:44:24,641 | oak_bookshelf_0/S_0 | False/ | [-1.139, 7.3357, 0.4334] |
| book_olive_1 | manipuland/stage5_manipulands | book_olive_0 | 2026-11-26 18:43:12,373 | 0.01 | 2026-11-26 18:44:24,708 | oak_bookshelf_0/S_0 | False/ | [-1.1175, 7.2903, 0.4333] |
| book_ochre_1 | manipuland/stage5_manipulands | book_ochre_0 | 2026-11-26 18:43:12,363 | 3.147 | 2026-11-26 18:44:24,753 | oak_bookshelf_0/S_0 | False/ | [-1.133, 7.2108, 0.4332] |
| book_navy_1 | manipuland/stage5_manipulands | book_navy_0 | 2026-11-26 18:43:09,216 | 1.755 | 2026-11-26 18:44:24,802 | oak_bookshelf_0/S_0 | False/ | [-1.1383, 7.162, 0.433] |
| book_navy_2 | manipuland/stage5_manipulands | book_navy_0 | 2026-11-26 18:43:09,216 | 1.755 | 2026-11-26 18:45:15,571 | oak_bookshelf_0/S_1 | False/ | [-1.1299, 7.8201, 0.7879] |
| book_ochre_2 | manipuland/stage5_manipulands | book_ochre_0 | 2026-11-26 18:43:12,363 | 3.147 | 2026-11-26 18:45:15,614 | oak_bookshelf_0/S_1 | False/ | [-1.136, 7.7777, 0.7879] |
| book_terra_1 | manipuland/stage5_manipulands | book_terra_0 | 2026-11-26 18:43:15,514 | 3.141 | 2026-11-26 18:45:15,667 | oak_bookshelf_0/S_1 | False/ | [-1.1107, 7.7111, 0.7876] |
| book_olive_2 | manipuland/stage5_manipulands | book_olive_0 | 2026-11-26 18:43:12,373 | 0.01 | 2026-11-26 18:45:15,734 | oak_bookshelf_0/S_1 | False/ | [-1.1333, 7.672, 0.7874] |
| book_ochre_3 | manipuland/stage5_manipulands | book_ochre_0 | 2026-11-26 18:43:12,363 | 3.147 | 2026-11-26 18:45:15,777 | oak_bookshelf_0/S_1 | False/ | [-1.131, 7.6261, 0.7875] |
| book_navy_3 | manipuland/stage5_manipulands | book_navy_0 | 2026-11-26 18:43:09,216 | 1.755 | 2026-11-26 18:45:15,824 | oak_bookshelf_0/S_1 | False/ | [-1.1219, 7.5652, 0.7874] |
| sculpture_0 | manipuland/stage5_manipulands | sculpture_0 | 2026-11-26 18:43:26,582 | 2.173 | 2026-11-26 18:45:15,949 | oak_bookshelf_0/S_1 | False/ | [-1.1141, 7.4209, 0.787] |
| book_olive_3 | manipuland/stage5_manipulands | book_olive_0 | 2026-11-26 18:43:12,373 | 0.01 | 2026-11-26 18:46:28,492 | oak_bookshelf_0/S_1 | False/ | [-1.1517, 7.877, 0.7925] |
| stack_0 | manipuland/composite_or_priority | 非独立模板/未匹配 | 未记录 |  | 2026-11-26 18:46:48,408 | oak_bookshelf_0/S_1 | False/ | [-1.1219, 7.2452, 0.7863] |
| bookend_0 | manipuland/stage5_manipulands | bookend_0 | 2026-11-26 18:43:36,605 | 3.521 | 2026-11-26 18:46:48,519 | oak_bookshelf_0/S_2 | False/ | [-1.1217, 7.7187, 1.1775] |
| book_olive_4 | manipuland/stage5_manipulands | book_olive_0 | 2026-11-26 18:43:12,373 | 0.01 | 2026-11-26 18:46:48,585 | oak_bookshelf_0/S_2 | False/ | [-1.1399, 7.6175, 1.1766] |
| book_navy_4 | manipuland/stage5_manipulands | book_navy_0 | 2026-11-26 18:43:09,216 | 1.755 | 2026-11-26 18:46:48,629 | oak_bookshelf_0/S_2 | False/ | [-1.1496, 7.5831, 1.1766] |
| book_ochre_4 | manipuland/stage5_manipulands | book_ochre_0 | 2026-11-26 18:43:12,363 | 3.147 | 2026-11-26 18:46:48,669 | oak_bookshelf_0/S_2 | False/ | [-1.1338, 7.4988, 1.1766] |
| book_terra_2 | manipuland/stage5_manipulands | book_terra_0 | 2026-11-26 18:43:15,514 | 3.141 | 2026-11-26 18:46:48,716 | oak_bookshelf_0/S_2 | False/ | [-1.1223, 7.4482, 1.1763] |
| book_olive_5 | manipuland/stage5_manipulands | book_olive_0 | 2026-11-26 18:43:12,373 | 0.01 | 2026-11-26 18:46:48,778 | oak_bookshelf_0/S_2 | False/ | [-1.1307, 7.3891, 1.1763] |
| book_navy_5 | manipuland/stage5_manipulands | book_navy_0 | 2026-11-26 18:43:09,216 | 1.755 | 2026-11-26 18:46:48,822 | oak_bookshelf_0/S_2 | False/ | [-1.135, 7.3179, 1.1762] |
| succulent_0 | manipuland/stage5_manipulands | succulent_0 | 2026-11-26 18:43:33,084 | 3.165 | 2026-11-26 18:46:48,883 | oak_bookshelf_0/S_2 | False/ | [-1.107, 7.1795, 1.1761] |
| photo_frame_0 | manipuland/stage5_manipulands | photo_frame_0 | 2026-11-26 18:43:29,919 | 3.337 | 2026-11-26 18:47:09,648 | oak_bookshelf_0/S_2 | False/ | [-1.2154, 7.8323, 1.1775] |
| book_olive_6 | manipuland/stage5_manipulands | book_olive_0 | 2026-11-26 18:43:12,373 | 0.01 | 2026-11-26 18:47:09,709 | oak_bookshelf_0/S_3 | False/ | [-1.1203, 7.8746, 1.5328] |
| book_ochre_5 | manipuland/stage5_manipulands | book_ochre_0 | 2026-11-26 18:43:12,363 | 3.147 | 2026-11-26 18:47:09,749 | oak_bookshelf_0/S_3 | False/ | [-1.1316, 7.7987, 1.5328] |
| book_navy_6 | manipuland/stage5_manipulands | book_navy_0 | 2026-11-26 18:43:09,216 | 1.755 | 2026-11-26 18:47:09,793 | oak_bookshelf_0/S_3 | False/ | [-1.1156, 7.7245, 1.5327] |
| book_terra_3 | manipuland/stage5_manipulands | book_terra_0 | 2026-11-26 18:43:15,514 | 3.141 | 2026-11-26 18:47:09,840 | oak_bookshelf_0/S_3 | False/ | [-1.1332, 7.6683, 1.5326] |
| book_olive_7 | manipuland/stage5_manipulands | book_olive_0 | 2026-11-26 18:43:12,373 | 0.01 | 2026-11-26 18:47:09,916 | oak_bookshelf_0/S_3 | False/ | [-1.1228, 7.6118, 1.5327] |
| book_navy_7 | manipuland/stage5_manipulands | book_navy_0 | 2026-11-26 18:43:09,216 | 1.755 | 2026-11-26 18:47:09,960 | oak_bookshelf_0/S_3 | False/ | [-1.1161, 7.5593, 1.5326] |
| book_ochre_6 | manipuland/stage5_manipulands | book_ochre_0 | 2026-11-26 18:43:12,363 | 3.147 | 2026-11-26 18:47:10,001 | oak_bookshelf_0/S_3 | False/ | [-1.1229, 7.4839, 1.5325] |
| stack_1 | manipuland/composite_or_priority | 非独立模板/未匹配 | 未记录 |  | 2026-11-26 18:47:25,270 | oak_bookshelf_0/S_3 | False/ | [-1.1219, 7.286, 1.5322] |
| bud_vase_0 | manipuland/stage5_manipulands | bud_vase_0 | 2026-11-26 18:43:24,409 | 3.362 | 2026-11-26 18:47:25,344 | oak_bookshelf_0/S_3 | False/ | [-1.0911, 7.1101, 1.5324] |
| stack_2 | manipuland/composite_or_priority | 非独立模板/未匹配 | 未记录 |  | 2026-11-26 18:47:44,919 | oak_bookshelf_0/S_5 | False/ | [-1.1222, 7.8044, 0.113] |
| stack_3 | manipuland/composite_or_priority | 非独立模板/未匹配 | 未记录 |  | 2026-11-26 18:47:51,976 | oak_bookshelf_0/S_5 | False/ | [-1.0821, 7.5843, 0.1133] |
| book_ochre_7 | manipuland/stage5_manipulands | book_ochre_0 | 2026-11-26 18:43:12,363 | 3.147 | 2026-11-26 18:47:52,021 | oak_bookshelf_0/S_5 | False/ | [-1.1149, 7.4384, 0.1132] |
| book_navy_8 | manipuland/stage5_manipulands | book_navy_0 | 2026-11-26 18:43:09,216 | 1.755 | 2026-11-26 18:47:52,068 | oak_bookshelf_0/S_5 | False/ | [-1.1374, 7.3455, 0.1132] |
| book_terra_4 | manipuland/stage5_manipulands | book_terra_0 | 2026-11-26 18:43:15,514 | 3.141 | 2026-11-26 18:47:52,119 | oak_bookshelf_0/S_5 | False/ | [-1.1423, 7.3021, 0.1132] |
| book_olive_8 | manipuland/stage5_manipulands | book_olive_0 | 2026-11-26 18:43:12,373 | 0.01 | 2026-11-26 18:47:52,181 | oak_bookshelf_0/S_5 | False/ | [-1.1612, 7.2469, 0.1132] |
| book_ochre_8 | manipuland/stage5_manipulands | book_ochre_0 | 2026-11-26 18:43:12,363 | 3.147 | 2026-11-26 18:47:52,222 | oak_bookshelf_0/S_5 | False/ | [-1.1306, 7.1457, 0.1133] |
| bud_vase_1 | manipuland/stage5_manipulands | bud_vase_0 | 2026-11-26 18:43:24,409 | 3.362 | 2026-11-26 18:47:52,296 | oak_bookshelf_0/S_4 | False/ | [-1.1126, 7.8043, 1.8971] |
| sculpture_1 | manipuland/stage5_manipulands | sculpture_0 | 2026-11-26 18:43:26,582 | 2.173 | 2026-11-26 18:47:52,416 | oak_bookshelf_0/S_4 | False/ | [-1.0741, 7.6338, 1.8972] |
| stack_4 | manipuland/composite_or_priority | 非独立模板/未匹配 | 未记录 |  | 2026-11-26 18:48:07,537 | oak_bookshelf_0/S_4 | False/ | [-1.1023, 7.4372, 1.8966] |
| photo_frame_1 | manipuland/stage5_manipulands | photo_frame_0 | 2026-11-26 18:43:29,919 | 3.337 | 2026-11-26 18:48:07,599 | oak_bookshelf_0/S_4 | False/ | [-1.1758, 7.1672, 1.896] |
| magazine_stack_0 | manipuland/stage5_manipulands | magazine_stack_0 | 2026-11-26 19:05:59,452 | 3.426 | 2026-11-26 19:06:26,232 | oak_coffee_table_0/S_6 | False/ | [1.2212, 8.1841, 0.3552] |
| stack_5 | manipuland/composite_or_priority | 非独立模板/未匹配 | 未记录 |  | 2026-11-26 19:06:35,484 | oak_coffee_table_0/S_6 | False/ | [1.4739, 8.1222, 0.3547] |
| stack_6 | manipuland/composite_or_priority | 非独立模板/未匹配 | 未记录 |  | 2026-11-26 19:06:43,606 | oak_coffee_table_0/S_6 | False/ | [1.6539, 8.0588, 0.3557] |
| tv_remote_0 | manipuland/stage5_manipulands | tv_remote_0 | 2026-11-26 19:06:15,358 | 3.071 | 2026-11-26 19:06:43,697 | oak_coffee_table_0/S_6 | False/ | [1.6695, 8.2354, 0.3555] |
| magazine_single_0 | manipuland/stage5_manipulands | magazine_single_0 | 2026-11-26 19:09:51,142 | 8.829 | 2026-11-26 19:10:14,656 | oak_coffee_table_0/S_7 | False/ | [1.3359, 8.1673, 0.1712] |
| book_flat_rust_0 | manipuland/stage5_manipulands | book_flat_rust_0 | 2026-11-26 19:09:54,219 | 3.077 | 2026-11-26 19:10:14,741 | oak_coffee_table_0/S_7 | False/ | [1.6779, 8.1461, 0.1714] |
| stack_7 | manipuland/composite_or_priority | 非独立模板/未匹配 | 未记录 |  | 2026-11-26 19:07:01,020 | oak_coffee_table_0/S_6 | False/ | [1.8457, 8.1681, 0.3543] |
| candle_0 | manipuland/stage5_manipulands | candle_0 | 2026-11-26 19:06:12,287 | 3.115 | 2026-11-26 19:09:59,173 | oak_dining_table_0/S_8 | False/ | [2.8735, 5.3668, 0.7163] |
| candle_1 | manipuland/stage5_manipulands | candle_0 | 2026-11-26 19:06:12,287 | 3.115 | 2026-11-26 19:14:47,438 | oak_dining_table_0/S_8 | False/ | [2.9191, 5.474, 0.7162] |
| filled_container_0 | manipuland/composite_or_priority | 非独立模板/未匹配 | 未记录 |  | 2026-11-26 19:06:50,001 | oak_dining_table_0/S_8 | False/ | [2.6278, 5.4526, 0.7158] |
| filled_container_1 | manipuland/composite_or_priority | 非独立模板/未匹配 | 未记录 |  | 未记录/非直接放置 | oak_dining_table_0/S_8 | False/ | [2.3466, 5.4681, 0.7164] |
| book_charcoal_0 | manipuland/stage5_manipulands | book_charcoal_0 | 2026-11-26 18:43:17,653 | 2.138 | 2026-11-26 19:28:04,340 | oak_side_table_0/S_9 | False/ | [2.5903, 8.8347, 0.4247] |
| stack_8 | manipuland/composite_or_priority | 非独立模板/未匹配 | 未记录 |  | 2026-11-26 19:28:02,695 | oak_side_table_0/S_9 | False/ | [2.6883, 8.873, 0.4259] |
| folded_throw_blanket_0 | manipuland/stage5_manipulands | folded_throw_blanket_0 | 2026-11-26 19:34:18,118 | 3.328 | 2026-11-26 19:34:28,248 | linen_sofa_0/S_c | False/ | [0.652, 9.0348, 0.4378] |
| flat_accent_cushion_0 | manipuland/stage5_manipulands | flat_accent_cushion_0 | 2026-11-26 19:35:05,597 | 3.11 | 2026-11-26 19:35:16,178 | linen_sofa_0/S_a | False/ | [1.6951, 8.9897, 0.4307] |
| tv_remote_1 | manipuland/stage5_manipulands | tv_remote_0 | 2026-11-26 19:06:15,358 | 3.071 | 2026-11-26 19:35:16,289 | linen_sofa_0/S_b | False/ | [1.319, 9.1607, 0.4399] |

## 16. 支撑关系树：承重家具 → 表面 → 小物体

只列已在最终状态反查到的明确 surface 关系。空间邻近关系不等于承重或父子关系。

| 房间 | 承重家具 | 支撑面 | 最终子对象 |
| --- | --- | --- | --- |
| hallway | narrow_oak_console_0 | S_0 | filled_container_0, white_envelope_0, ceramic_small_bowl_0 |
| living_room | oak_bookshelf_0 | S_0 | ceramic_bowl_0, book_olive_0, book_navy_0, book_ochre_0, book_terra_0, book_olive_1, book_ochre_1, book_navy_1 |
| living_room | oak_bookshelf_0 | S_1 | book_navy_2, book_ochre_2, book_terra_1, book_olive_2, book_ochre_3, book_navy_3, sculpture_0, book_olive_3, stack_0 |
| living_room | oak_bookshelf_0 | S_2 | bookend_0, book_olive_4, book_navy_4, book_ochre_4, book_terra_2, book_olive_5, book_navy_5, succulent_0, photo_frame_0 |
| living_room | oak_bookshelf_0 | S_3 | book_olive_6, book_ochre_5, book_navy_6, book_terra_3, book_olive_7, book_navy_7, book_ochre_6, stack_1, bud_vase_0 |
| living_room | oak_bookshelf_0 | S_5 | stack_2, stack_3, book_ochre_7, book_navy_8, book_terra_4, book_olive_8, book_ochre_8 |
| living_room | oak_bookshelf_0 | S_4 | bud_vase_1, sculpture_1, stack_4, photo_frame_1 |
| living_room | oak_coffee_table_0 | S_6 | magazine_stack_0, stack_5, stack_6, tv_remote_0, stack_7 |
| living_room | oak_coffee_table_0 | S_7 | magazine_single_0, book_flat_rust_0 |
| living_room | oak_dining_table_0 | S_8 | candle_0, candle_1, filled_container_0, filled_container_1 |
| living_room | oak_side_table_0 | S_9 | book_charcoal_0, stack_8 |
| living_room | linen_sofa_0 | S_c | folded_throw_blanket_0 |
| living_room | linen_sofa_0 | S_a | flat_accent_cushion_0 |
| living_room | linen_sofa_0 | S_b | tv_remote_1 |

## 17. 复合对象内部成员展开

这些成员不是新增 rooms.objects 记录，不应与对象总数相加后宣称场景 JSON 有更多对象。成员 metadata.transform 沿用原生存储坐标语义，不在本报告中擅自再加一次父变换；其 world 解释应结合复合 SDF 模型结构。

| 房间 | 复合对象 | 成员组/序号 | 模板ID | 成员名 | 原生记录 translation |
| --- | --- | --- | --- | --- | --- |
| hallway | filled_container_0 | fill_assets/0 | brass_keys_0 | brass_keys | [-1.0602696489464376, -1.1265624196750303, 0.5607051964642297] |
| hallway | filled_container_0 | container_asset/0 | oak_catchall_tray_0 | oak_catchall_tray | [-1.1044548720604408, -1.1365214166482736, 0.5579091095912875] |
| living_room | stack_0 | member_assets/0 | book_charcoal_0 | book_charcoal | [-2.2619212448283164, 0.6451772165356882, 0.7863144491397502] |
| living_room | stack_0 | member_assets/1 | book_charcoal_0 | book_charcoal | [-2.26046676330757, 0.6456266806756689, 0.8088193196805898] |
| living_room | stack_0 | member_assets/2 | book_teal_0 | book_teal | [-2.2602778028850463, 0.6497508276184256, 0.8314314370640234] |
| living_room | stack_1 | member_assets/0 | book_teal_0 | book_teal | [-2.2618792548574835, 0.6860027973043172, 1.5321770813957707] |
| living_room | stack_1 | member_assets/1 | book_charcoal_0 | book_charcoal | [-2.2634530411611897, 0.6862150523599724, 1.550678567799242] |
| living_room | stack_1 | member_assets/2 | book_charcoal_0 | book_charcoal | [-2.2612363362718195, 0.6854857424702506, 1.5731298807131975] |
| living_room | stack_2 | member_assets/0 | book_charcoal_0 | book_charcoal | [-2.2622156523110672, 1.2043995284796574, 0.11303411848001876] |
| living_room | stack_2 | member_assets/1 | book_charcoal_0 | book_charcoal | [-2.260446513004636, 1.2046495905397983, 0.1355254239918347] |
| living_room | stack_2 | member_assets/2 | book_teal_0 | book_teal | [-2.2597643389284707, 1.2079846107992798, 0.15811978589373568] |
| living_room | stack_3 | member_assets/0 | book_teal_0 | book_teal | [-2.222116149779954, 0.9842892955869941, 0.11334186087202677] |
| living_room | stack_3 | member_assets/1 | book_charcoal_0 | book_charcoal | [-2.223636885683396, 0.9844866665143682, 0.1318459724097604] |
| living_room | stack_4 | member_assets/0 | book_teal_0 | book_teal | [-2.2422544455248192, 0.8371699928288932, 1.8965651855758505] |
| living_room | stack_4 | member_assets/1 | book_charcoal_0 | book_charcoal | [-2.243879148533203, 0.8368471031286021, 1.9150565035396225] |
| living_room | stack_4 | member_assets/2 | book_charcoal_0 | book_charcoal | [-2.2417698140532183, 0.8371059814670152, 1.9375419921479202] |
| living_room | stack_5 | member_assets/0 | book_charcoal_0 | book_charcoal | [0.33390046694521214, 1.5222476595878875, 0.354718068324401] |
| living_room | stack_5 | member_assets/1 | book_teal_0 | book_teal | [0.33453440108578186, 1.522553801236451, 0.376895770034535] |
| living_room | stack_6 | member_assets/0 | coaster_0 | coaster | [0.5139028684953022, 1.4588066565432583, 0.3557309448952149] |
| living_room | stack_6 | member_assets/1 | coaster_0 | coaster | [0.5139131535207005, 1.4588937773173287, 0.36654164393527255] |
| living_room | stack_7 | member_assets/0 | wood_tray_0 | wood_tray | [0.7056603331656289, 1.5681372056035139, 0.3542528113205551] |
| living_room | stack_7 | member_assets/1 | candle_0 | candle | [0.7056713942000149, 1.568313435601473, 0.3578157747575287] |
| living_room | filled_container_0 | fill_assets/0 | apple_red_0 | apple_red | [1.469018907262677, -1.2129126110732167, 0.7401094700984815] |
| living_room | filled_container_0 | fill_assets/1 | orange_fruit_0 | orange_fruit | [1.4722560935059672, -1.1154170404644237, 0.7439562706050206] |
| living_room | filled_container_0 | fill_assets/2 | orange_fruit_0 | orange_fruit | [1.5536773699253235, -1.1745167716198246, 0.8382822982526592] |
| living_room | filled_container_0 | fill_assets/3 | apple_red_0 | apple_red | [1.5231129350683161, -1.069005760861515, 0.7684683248490379] |
| living_room | filled_container_0 | fill_assets/4 | apple_red_0 | apple_red | [1.4031549633119167, -1.1939275043181274, 0.8098863370086413] |
| living_room | filled_container_0 | container_asset/0 | ceramic_bowl_0 | ceramic_bowl | [1.4878205160171911, -1.1474278924543218, 0.7158397456597385] |
| living_room | filled_container_1 | fill_assets/0 | eucalyptus_short_0 | eucalyptus_short | [1.1788148222597001, -1.1171244142369998, 0.7222034424838208] |
| living_room | filled_container_1 | fill_assets/1 | eucalyptus_short_0 | eucalyptus_short | [1.2353965438582155, -1.1339646695673198, 0.7205757059035404] |
| living_room | filled_container_1 | container_asset/0 | bud_vase_0 | bud_vase | [1.2065980536615697, -1.1318550796385598, 0.7163519282660523] |
| living_room | stack_8 | member_assets/0 | coaster_0 | coaster | [1.5482798560819726, 2.273017534950807, 0.42586267757548457] |
| living_room | stack_8 | member_assets/1 | small_cream_mug_0 | small_cream_mug | [1.5475824179917086, 2.273814139561546, 0.4334190495464481] |

## 18. 成功放置的详细时间顺序（含后来被删除的尝试）

下表是工具实际成功执行顺序，不是最终对象列表；同一 ID 重建可出现多次。放置操作秒数为最近一次 Tool called 到成功行的间隔，复合对象优先使用日志显式报告的 in Ns；仅度量这次放置工具，非资产检索或整个物体生命周期，多个工具交错时不能视为严格独立性能基准。完整 Tool、异常、postprocessing 等事件见 navigation_events.csv。

| 时刻 | 房间/阶段 | 对象ID | 当时承重家具上下文 | 放置操作秒数 | 执行结果与证据 |
| --- | --- | --- | --- | --- | --- |
| 2026-11-26 17:58:38,753 | hallway/stage2 | oak_console_0 |  | 0.004 | Successfully placed asset 'oak_console' as object 'oak_console_0' at position (0.856, -0.961, 0.000) and rotation (0.0°, 0.0°, 0.5°) [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:79](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L79) |
| 2026-11-26 17:58:51,723 | hallway/stage2 | entry_bench_0 |  | 0.003 | Successfully placed asset 'entry_bench' as object 'entry_bench_0' at position (-0.880, 1.124, 0.000) and rotation (0.0°, 0.0°, 179.8°) [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:87](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L87) |
| 2026-11-26 17:58:53,490 | hallway/stage2 | plant_pot_0 |  | 0.004 | Successfully placed asset 'plant_pot' as object 'plant_pot_0' at position (-1.010, -1.051, 0.000) and rotation (0.0°, 0.0°, 1.3°) [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:91](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L91) |
| 2026-11-26 17:59:52,053 | hallway/stage2 | plant_pot_0 |  | 0.004 | Successfully placed asset 'plant_pot' as object 'plant_pot_0' at position (1.026, -1.076, 0.000) and rotation (0.0°, 0.0°, -1.9°) [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:197](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L197) |
| 2026-11-26 18:00:33,771 | hallway/stage2 | narrow_oak_console_0 |  | 0.004 | Successfully placed asset 'narrow_oak_console' as object 'narrow_oak_console_0' at position (-0.886, -1.135, 0.000) and rotation (0.0°, 0.0°, 0.4°) [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:234](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L234) |
| 2026-11-26 18:02:20,727 | hallway/stage2 | slim_floor_lamp_0 |  | 0.003 | Successfully placed asset 'slim_floor_lamp' as object 'slim_floor_lamp_0' at position (0.924, 1.013, 0.000) and rotation (0.0°, 0.0°, 1.5°) [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:447](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L447) |
| 2026-11-26 18:02:22,039 | hallway/stage2 | umbrella_stand_0 |  | 0.004 | Successfully placed asset 'umbrella_stand' as object 'umbrella_stand_0' at position (-1.134, -0.643, 0.000) and rotation (0.0°, 0.0°, -0.4°) [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:451](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L451) |
| 2026-11-26 18:03:20,861 | hallway/stage2 | narrow_entry_bench_0 |  | 0.005 | Successfully placed asset 'narrow_entry_bench' as object 'narrow_entry_bench_0' at position (-0.925, 1.096, 0.000) and rotation (0.0°, 0.0°, 179.4°) [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:486](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L486) |
| 2026-11-26 18:03:24,851 | hallway/stage2 | umbrella_stand_1 |  | 0.003 | Successfully placed asset 'umbrella_stand' as object 'umbrella_stand_1' at position (-0.406, 1.160, 0.000) and rotation (0.0°, 0.0°, -0.9°) [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:505](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L505) |
| 2026-11-26 18:04:54,285 | hallway/stage2 | tall_snake_plant_0 |  | 0.004 | Successfully placed asset 'tall_snake_plant' as object 'tall_snake_plant_0' at position (1.039, -1.055, 0.000) and rotation (0.0°, 0.0°, 0.4°) [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:564](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L564) |
| 2026-11-26 18:10:29,919 | living_room/stage2 | linen_sofa_0 |  | 0.005 | Successfully placed asset 'linen_sofa' as object 'linen_sofa_0' at position (0.026, 2.490, 0.000) and rotation (0.0°, 0.0°, 179.8°) [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:266](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L266) |
| 2026-11-26 18:10:29,924 | living_room/stage2 | oak_coffee_table_0 |  | 0.002 | Successfully placed asset 'oak_coffee_table' as object 'oak_coffee_table_0' at position (0.385, 1.558, 0.000) and rotation (0.0°, 0.0°, 0.1°) [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:272](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L272) |
| 2026-11-26 18:10:29,927 | living_room/stage2 | terracotta_armchair_0 |  | 0.003 | Successfully placed asset 'terracotta_armchair' as object 'terracotta_armchair_0' at position (1.734, 1.437, 0.000) and rotation (0.0°, 0.0°, 91.0°) [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:275](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L275) |
| 2026-11-26 18:10:29,929 | living_room/stage2 | boucle_armchair_0 |  | 0.002 | Successfully placed asset 'boucle_armchair' as object 'boucle_armchair_0' at position (-1.591, 2.258, 0.000) and rotation (0.0°, 0.0°, -91.5°) [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:278](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L278) |
| 2026-11-26 18:10:29,934 | living_room/stage2 | oak_dining_table_0 |  | 0.002 | Successfully placed asset 'oak_dining_table' as object 'oak_dining_table_0' at position (1.485, -1.846, 0.000) and rotation (0.0°, 0.0°, -0.9°) [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:284](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L284) |
| 2026-11-26 18:10:34,810 | living_room/stage2 | oak_bookshelf_0 |  | 0.005 | Successfully placed asset 'oak_bookshelf' as object 'oak_bookshelf_0' at position (-1.876, 0.886, 0.000) and rotation (0.0°, 0.0°, -88.3°) [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:288](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L288) |
| 2026-11-26 18:10:34,817 | living_room/stage2 | potted_plant_0 |  | 0.002 | Successfully placed asset 'potted_plant' as object 'potted_plant_0' at position (2.137, 2.461, 0.000) and rotation (0.0°, 0.0°, 0.8°) [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:291](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L291) |
| 2026-11-26 18:10:37,775 | living_room/stage2 | oak_dining_chair_0 |  | 0.002 | Successfully placed asset 'oak_dining_chair' as object 'oak_dining_chair_0' at position (1.112, -1.000, 0.000) and rotation (0.0°, 0.0°, 179.9°) [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:321](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L321) |
| 2026-11-26 18:10:37,778 | living_room/stage2 | oak_dining_chair_1 |  | 0.002 | Successfully placed asset 'oak_dining_chair' as object 'oak_dining_chair_1' at position (1.947, -1.050, 0.000) and rotation (0.0°, 0.0°, 179.9°) [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:324](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L324) |
| 2026-11-26 18:10:37,781 | living_room/stage2 | oak_dining_chair_2 |  | 0.002 | Successfully placed asset 'oak_dining_chair' as object 'oak_dining_chair_2' at position (1.042, -2.645, 0.000) and rotation (0.0°, 0.0°, -1.3°) [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:327](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L327) |
| 2026-11-26 18:10:42,708 | living_room/stage2 | oak_dining_chair_3 |  | 0.004 | Successfully placed asset 'oak_dining_chair' as object 'oak_dining_chair_3' at position (1.955, -2.644, 0.000) and rotation (0.0°, 0.0°, -1.0°) [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:338](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L338) |
| 2026-11-26 18:14:04,287 | living_room/stage2 | oak_side_table_0 |  | 0.006 | Successfully placed asset 'oak_side_table' as object 'oak_side_table_0' at position (1.503, 2.269, 0.000) and rotation (0.0°, 0.0°, 0.0°) [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:553](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L553) |
| 2026-11-26 18:16:27,802 | living_room/stage2 | linen_bench_0 |  | 0.004 | Successfully placed asset 'linen_bench' as object 'linen_bench_0' at position (0.266, 0.576, 0.000) and rotation (0.0°, 0.0°, 88.9°) [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:754](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L754) |
| 2026-11-26 18:19:35,540 | hallway/stage3_wall | mirror_oak_rect_0 |  | 0.001 | Successfully placed wall object 'mirror_oak_rect' as mirror_oak_rect_0 on wall hallway_north [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:208](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L208) |
| 2026-11-26 18:19:35,550 | hallway/stage3_wall | print_fern_small_0 |  | 0.001 | Successfully placed wall object 'print_fern_small' as print_fern_small_0 on wall hallway_south [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:212](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L212) |
| 2026-11-26 18:19:35,553 | hallway/stage3_wall | print_eucalyptus_small_0 |  | 0.001 | Successfully placed wall object 'print_eucalyptus_small' as print_eucalyptus_small_0 on wall hallway_south [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:216](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L216) |
| 2026-11-26 18:19:35,569 | hallway/stage3_wall | clock_round_black_0 |  | 0.002 | Successfully placed wall object 'clock_round_black' as clock_round_black_0 on wall hallway_east [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:220](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L220) |
| 2026-11-26 18:19:35,574 | hallway/stage3_wall | art_abstract_neutral_0 |  | 0.002 | Successfully placed wall object 'art_abstract_neutral' as art_abstract_neutral_0 on wall hallway_west [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:224](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L224) |
| 2026-11-26 18:22:04,248 | hallway/stage3_wall | woven_panel_small_0 |  | 0.002 | Successfully placed wall object 'woven_panel_small' as woven_panel_small_0 on wall hallway_east [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:424](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L424) |
| 2026-11-26 18:24:04,737 | hallway/stage4_ceiling | brass_linen_drum_0 |  | 0.001 | Successfully placed ceiling object 'brass_linen_drum' as brass_linen_drum_0 [outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log:63](../outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log#L63) |
| 2026-11-26 18:24:04,759 | hallway/stage4_ceiling | mini_downlight_0 |  | 0.002 | Successfully placed ceiling object 'mini_downlight' as mini_downlight_0 [outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log:67](../outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log#L67) |
| 2026-11-26 18:24:04,766 | hallway/stage4_ceiling | mini_downlight_1 |  | 0.001 | Successfully placed ceiling object 'mini_downlight' as mini_downlight_1 [outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log:71](../outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log#L71) |
| 2026-11-26 18:25:05,420 | hallway/stage4_ceiling | mini_downlight_2 |  | 0.002 | Successfully placed ceiling object 'mini_downlight' as mini_downlight_2 [outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log:197](../outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log#L197) |
| 2026-11-26 18:26:11,052 | hallway/stage4_ceiling | mini_downlight_3 |  | 0.002 | Successfully placed ceiling object 'mini_downlight' as mini_downlight_3 [outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log:316](../outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log#L316) |
| 2026-11-26 18:28:43,803 | hallway/stage5_manipulands | filled_container_0 | narrow_oak_console_0 | 3.5 | Created arrangement filled_container_0 with 1 items on S_0 in 3.50s [outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log:100](../outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log#L100) |
| 2026-11-26 18:28:45,181 | hallway/stage5_manipulands | white_envelope_0 | narrow_oak_console_0 | 0.057 | Successfully placed manipuland 'white_envelope' as white_envelope_0 on surface S_0 [outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log:106](../outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log#L106) |
| 2026-11-26 18:28:45,238 | hallway/stage5_manipulands | ceramic_small_bowl_0 | narrow_oak_console_0 | 0.054 | Successfully placed manipuland 'ceramic_small_bowl' as ceramic_small_bowl_0 on surface S_0 [outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log:111](../outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log#L111) |
| 2026-11-26 18:32:41,366 | living_room/stage3_wall | art_slim_vertical_0 |  | 0.001 | Successfully placed wall object 'art_slim_vertical' as art_slim_vertical_0 on wall living_room_north [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:98](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L98) |
| 2026-11-26 18:32:41,369 | living_room/stage3_wall | art_canvas_large_0 |  | 0.001 | Successfully placed wall object 'art_canvas_large' as art_canvas_large_0 on wall living_room_east [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:102](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L102) |
| 2026-11-26 18:32:41,372 | living_room/stage3_wall | mirror_round_oak_0 |  | 0.001 | Successfully placed wall object 'mirror_round_oak' as mirror_round_oak_0 on wall living_room_east [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:106](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L106) |
| 2026-11-26 18:32:41,375 | living_room/stage3_wall | clock_oak_minimal_0 |  | 0.001 | Successfully placed wall object 'clock_oak_minimal' as clock_oak_minimal_0 on wall living_room_west [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:110](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L110) |
| 2026-11-26 18:32:41,377 | living_room/stage3_wall | print_botanical_small_0 |  | 0.0 | Successfully placed wall object 'print_botanical_small' as print_botanical_small_0 on wall living_room_south [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:114](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L114) |
| 2026-11-26 18:35:27,388 | living_room/stage3_wall | art_portrait_panel_0 |  | 0.001 | Successfully placed wall object 'art_portrait_panel' as art_portrait_panel_0 on wall living_room_north [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:272](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L272) |
| 2026-11-26 18:35:31,611 | living_room/stage3_wall | print_botanical_small_1 |  | 0.001 | Successfully placed wall object 'print_botanical_small' as print_botanical_small_1 on wall living_room_south [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log:286](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log#L286) |
| 2026-11-26 18:38:10,894 | living_room/stage4_ceiling | drum_chandelier_0 |  | 0.001 | Successfully placed ceiling object 'drum_chandelier' as drum_chandelier_0 [outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log:71](../outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log#L71) |
| 2026-11-26 18:38:10,897 | living_room/stage4_ceiling | oak_dome_pendant_0 |  | 0.001 | Successfully placed ceiling object 'oak_dome_pendant' as oak_dome_pendant_0 [outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log:75](../outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log#L75) |
| 2026-11-26 18:38:10,900 | living_room/stage4_ceiling | oak_dome_pendant_1 |  | 0.001 | Successfully placed ceiling object 'oak_dome_pendant' as oak_dome_pendant_1 [outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log:79](../outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log#L79) |
| 2026-11-26 18:38:10,903 | living_room/stage4_ceiling | opal_flush_mount_0 |  | 0.001 | Successfully placed ceiling object 'opal_flush_mount' as opal_flush_mount_0 [outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log:83](../outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log#L83) |
| 2026-11-26 18:38:10,905 | living_room/stage4_ceiling | opal_flush_mount_1 |  | 0.001 | Successfully placed ceiling object 'opal_flush_mount' as opal_flush_mount_1 [outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log:87](../outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log#L87) |
| 2026-11-26 18:44:24,413 | living_room/stage5_manipulands | ceramic_bowl_0 | oak_bookshelf_0 | 0.077 | Successfully placed manipuland 'ceramic_bowl' as ceramic_bowl_0 on surface S_0 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:159](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L159) |
| 2026-11-26 18:44:24,486 | living_room/stage5_manipulands | book_olive_0 | oak_bookshelf_0 | 0.072 | Successfully placed manipuland 'book_olive' as book_olive_0 on surface S_0 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:164](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L164) |
| 2026-11-26 18:44:24,539 | living_room/stage5_manipulands | book_navy_0 | oak_bookshelf_0 | 0.051 | Successfully placed manipuland 'book_navy' as book_navy_0 on surface S_0 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:169](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L169) |
| 2026-11-26 18:44:24,586 | living_room/stage5_manipulands | book_ochre_0 | oak_bookshelf_0 | 0.046 | Successfully placed manipuland 'book_ochre' as book_ochre_0 on surface S_0 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:174](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L174) |
| 2026-11-26 18:44:24,641 | living_room/stage5_manipulands | book_terra_0 | oak_bookshelf_0 | 0.053 | Successfully placed manipuland 'book_terra' as book_terra_0 on surface S_0 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:179](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L179) |
| 2026-11-26 18:44:24,708 | living_room/stage5_manipulands | book_olive_1 | oak_bookshelf_0 | 0.066 | Successfully placed manipuland 'book_olive' as book_olive_1 on surface S_0 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:184](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L184) |
| 2026-11-26 18:44:24,753 | living_room/stage5_manipulands | book_ochre_1 | oak_bookshelf_0 | 0.043 | Successfully placed manipuland 'book_ochre' as book_ochre_1 on surface S_0 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:189](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L189) |
| 2026-11-26 18:44:24,802 | living_room/stage5_manipulands | book_navy_1 | oak_bookshelf_0 | 0.048 | Successfully placed manipuland 'book_navy' as book_navy_1 on surface S_0 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:194](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L194) |
| 2026-11-26 18:45:15,571 | living_room/stage5_manipulands | book_navy_2 | oak_bookshelf_0 | 0.046 | Successfully placed manipuland 'book_navy' as book_navy_2 on surface S_1 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:217](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L217) |
| 2026-11-26 18:45:15,614 | living_room/stage5_manipulands | book_ochre_2 | oak_bookshelf_0 | 0.041 | Successfully placed manipuland 'book_ochre' as book_ochre_2 on surface S_1 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:222](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L222) |
| 2026-11-26 18:45:15,667 | living_room/stage5_manipulands | book_terra_1 | oak_bookshelf_0 | 0.051 | Successfully placed manipuland 'book_terra' as book_terra_1 on surface S_1 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:227](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L227) |
| 2026-11-26 18:45:15,734 | living_room/stage5_manipulands | book_olive_2 | oak_bookshelf_0 | 0.065 | Successfully placed manipuland 'book_olive' as book_olive_2 on surface S_1 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:232](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L232) |
| 2026-11-26 18:45:15,777 | living_room/stage5_manipulands | book_ochre_3 | oak_bookshelf_0 | 0.041 | Successfully placed manipuland 'book_ochre' as book_ochre_3 on surface S_1 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:237](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L237) |
| 2026-11-26 18:45:15,824 | living_room/stage5_manipulands | book_navy_3 | oak_bookshelf_0 | 0.045 | Successfully placed manipuland 'book_navy' as book_navy_3 on surface S_1 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:242](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L242) |
| 2026-11-26 18:45:15,949 | living_room/stage5_manipulands | sculpture_0 | oak_bookshelf_0 | 0.123 | Successfully placed manipuland 'sculpture' as sculpture_0 on surface S_1 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:247](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L247) |
| 2026-11-26 18:46:28,492 | living_room/stage5_manipulands | book_olive_3 | oak_bookshelf_0 | 0.063 | Successfully placed manipuland 'book_olive' as book_olive_3 on surface S_1 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:334](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L334) |
| 2026-11-26 18:46:48,408 | living_room/stage5_manipulands | stack_0 | oak_bookshelf_0 | 15.39 | Successfully created stack stack_0 with 3 items, height 0.056m on surface S_1 in 15.39s [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:338](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L338) |
| 2026-11-26 18:46:48,519 | living_room/stage5_manipulands | bookend_0 | oak_bookshelf_0 | 0.052 | Successfully placed manipuland 'bookend' as bookend_0 on surface S_2 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:344](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L344) |
| 2026-11-26 18:46:48,585 | living_room/stage5_manipulands | book_olive_4 | oak_bookshelf_0 | 0.064 | Successfully placed manipuland 'book_olive' as book_olive_4 on surface S_2 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:349](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L349) |
| 2026-11-26 18:46:48,629 | living_room/stage5_manipulands | book_navy_4 | oak_bookshelf_0 | 0.042 | Successfully placed manipuland 'book_navy' as book_navy_4 on surface S_2 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:354](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L354) |
| 2026-11-26 18:46:48,669 | living_room/stage5_manipulands | book_ochre_4 | oak_bookshelf_0 | 0.038 | Successfully placed manipuland 'book_ochre' as book_ochre_4 on surface S_2 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:359](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L359) |
| 2026-11-26 18:46:48,716 | living_room/stage5_manipulands | book_terra_2 | oak_bookshelf_0 | 0.045 | Successfully placed manipuland 'book_terra' as book_terra_2 on surface S_2 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:364](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L364) |
| 2026-11-26 18:46:48,778 | living_room/stage5_manipulands | book_olive_5 | oak_bookshelf_0 | 0.059 | Successfully placed manipuland 'book_olive' as book_olive_5 on surface S_2 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:369](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L369) |
| 2026-11-26 18:46:48,822 | living_room/stage5_manipulands | book_navy_5 | oak_bookshelf_0 | 0.042 | Successfully placed manipuland 'book_navy' as book_navy_5 on surface S_2 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:374](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L374) |
| 2026-11-26 18:46:48,883 | living_room/stage5_manipulands | succulent_0 | oak_bookshelf_0 | 0.059 | Successfully placed manipuland 'succulent' as succulent_0 on surface S_2 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:379](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L379) |
| 2026-11-26 18:47:09,648 | living_room/stage5_manipulands | photo_frame_0 | oak_bookshelf_0 | 0.063 | Successfully placed manipuland 'photo_frame' as photo_frame_0 on surface S_2 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:385](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L385) |
| 2026-11-26 18:47:09,709 | living_room/stage5_manipulands | book_olive_6 | oak_bookshelf_0 | 0.059 | Successfully placed manipuland 'book_olive' as book_olive_6 on surface S_3 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:390](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L390) |
| 2026-11-26 18:47:09,749 | living_room/stage5_manipulands | book_ochre_5 | oak_bookshelf_0 | 0.038 | Successfully placed manipuland 'book_ochre' as book_ochre_5 on surface S_3 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:395](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L395) |
| 2026-11-26 18:47:09,793 | living_room/stage5_manipulands | book_navy_6 | oak_bookshelf_0 | 0.042 | Successfully placed manipuland 'book_navy' as book_navy_6 on surface S_3 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:400](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L400) |
| 2026-11-26 18:47:09,840 | living_room/stage5_manipulands | book_terra_3 | oak_bookshelf_0 | 0.044 | Successfully placed manipuland 'book_terra' as book_terra_3 on surface S_3 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:405](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L405) |
| 2026-11-26 18:47:09,916 | living_room/stage5_manipulands | book_olive_7 | oak_bookshelf_0 | 0.063 | Successfully placed manipuland 'book_olive' as book_olive_7 on surface S_3 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:410](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L410) |
| 2026-11-26 18:47:09,960 | living_room/stage5_manipulands | book_navy_7 | oak_bookshelf_0 | 0.042 | Successfully placed manipuland 'book_navy' as book_navy_7 on surface S_3 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:415](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L415) |
| 2026-11-26 18:47:10,001 | living_room/stage5_manipulands | book_ochre_6 | oak_bookshelf_0 | 0.038 | Successfully placed manipuland 'book_ochre' as book_ochre_6 on surface S_3 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:420](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L420) |
| 2026-11-26 18:47:25,270 | living_room/stage5_manipulands | stack_1 | oak_bookshelf_0 | 15.27 | Successfully created stack stack_1 with 3 items, height 0.059m on surface S_3 in 15.27s [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:423](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L423) |
| 2026-11-26 18:47:25,344 | living_room/stage5_manipulands | bud_vase_0 | oak_bookshelf_0 | 0.071 | Successfully placed manipuland 'bud_vase' as bud_vase_0 on surface S_3 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:428](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L428) |
| 2026-11-26 18:47:44,919 | living_room/stage5_manipulands | stack_2 | oak_bookshelf_0 | 15.23 | Successfully created stack stack_2 with 3 items, height 0.056m on surface S_5 in 15.23s [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:432](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L432) |
| 2026-11-26 18:47:51,976 | living_room/stage5_manipulands | stack_3 | oak_bookshelf_0 | 7.05 | Successfully created stack stack_3 with 2 items, height 0.037m on surface S_5 in 7.05s [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:435](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L435) |
| 2026-11-26 18:47:52,021 | living_room/stage5_manipulands | book_ochre_7 | oak_bookshelf_0 | 0.043 | Successfully placed manipuland 'book_ochre' as book_ochre_7 on surface S_5 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:440](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L440) |
| 2026-11-26 18:47:52,068 | living_room/stage5_manipulands | book_navy_8 | oak_bookshelf_0 | 0.045 | Successfully placed manipuland 'book_navy' as book_navy_8 on surface S_5 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:445](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L445) |
| 2026-11-26 18:47:52,119 | living_room/stage5_manipulands | book_terra_4 | oak_bookshelf_0 | 0.048 | Successfully placed manipuland 'book_terra' as book_terra_4 on surface S_5 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:450](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L450) |
| 2026-11-26 18:47:52,181 | living_room/stage5_manipulands | book_olive_8 | oak_bookshelf_0 | 0.059 | Successfully placed manipuland 'book_olive' as book_olive_8 on surface S_5 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:455](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L455) |
| 2026-11-26 18:47:52,222 | living_room/stage5_manipulands | book_ochre_8 | oak_bookshelf_0 | 0.038 | Successfully placed manipuland 'book_ochre' as book_ochre_8 on surface S_5 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:460](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L460) |
| 2026-11-26 18:47:52,296 | living_room/stage5_manipulands | bud_vase_1 | oak_bookshelf_0 | 0.072 | Successfully placed manipuland 'bud_vase' as bud_vase_1 on surface S_4 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:465](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L465) |
| 2026-11-26 18:47:52,416 | living_room/stage5_manipulands | sculpture_1 | oak_bookshelf_0 | 0.117 | Successfully placed manipuland 'sculpture' as sculpture_1 on surface S_4 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:470](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L470) |
| 2026-11-26 18:48:07,537 | living_room/stage5_manipulands | stack_4 | oak_bookshelf_0 | 15.12 | Successfully created stack stack_4 with 3 items, height 0.059m on surface S_4 in 15.12s [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:473](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L473) |
| 2026-11-26 18:48:07,599 | living_room/stage5_manipulands | photo_frame_1 | oak_bookshelf_0 | 0.059 | Successfully placed manipuland 'photo_frame' as photo_frame_1 on surface S_4 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:478](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L478) |
| 2026-11-26 19:06:26,232 | living_room/stage5_manipulands | magazine_stack_0 | oak_coffee_table_0 | 0.07 | Successfully placed manipuland 'magazine_stack' as magazine_stack_0 on surface S_6 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:901](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L901) |
| 2026-11-26 19:06:35,484 | living_room/stage5_manipulands | stack_5 | oak_coffee_table_0 | 9.25 | Successfully created stack stack_5 with 2 items, height 0.033m on surface S_6 in 9.25s [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:904](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L904) |
| 2026-11-26 19:06:43,606 | living_room/stage5_manipulands | stack_6 | oak_coffee_table_0 | 8.12 | Successfully created stack stack_6 with 2 items, height 0.022m on surface S_6 in 8.12s [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:907](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L907) |
| 2026-11-26 19:06:43,697 | living_room/stage5_manipulands | tv_remote_0 | oak_coffee_table_0 | 0.087 | Successfully placed manipuland 'tv_remote' as tv_remote_0 on surface S_6 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:912](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L912) |
| 2026-11-26 19:06:50,001 | living_room/stage5_manipulands | filled_container_0 | oak_coffee_table_0 | 3.84 | Created arrangement filled_container_0 with 1 items on S_6 in 3.84s [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:917](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L917) |
| 2026-11-26 19:07:01,020 | living_room/stage5_manipulands | stack_7 | oak_coffee_table_0 | 9.08 | Successfully created stack stack_7 with 2 items, height 0.037m on surface S_7 in 9.08s [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:921](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L921) |
| 2026-11-26 19:07:01,119 | living_room/stage5_manipulands | ceramic_bowl_1 | oak_coffee_table_0 | 0.096 | Successfully placed manipuland 'ceramic_bowl' as ceramic_bowl_1 on surface S_7 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:926](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L926) |
| 2026-11-26 19:09:56,574 | living_room/stage5_manipulands | wood_tray_0 | oak_coffee_table_0 | 0.086 | Successfully placed manipuland 'wood_tray' as wood_tray_0 on surface S_6 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1096](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1096) |
| 2026-11-26 19:09:59,173 | living_room/stage5_manipulands | candle_0 | oak_coffee_table_0 | 0.097 | Successfully placed manipuland 'candle' as candle_0 on surface S_6 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1109](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1109) |
| 2026-11-26 19:10:14,656 | living_room/stage5_manipulands | magazine_single_0 | oak_coffee_table_0 | 0.078 | Successfully placed manipuland 'magazine_single' as magazine_single_0 on surface S_7 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1137](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1137) |
| 2026-11-26 19:10:14,741 | living_room/stage5_manipulands | book_flat_rust_0 | oak_coffee_table_0 | 0.08 | Successfully placed manipuland 'book_flat_rust' as book_flat_rust_0 on surface S_7 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1142](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1142) |
| 2026-11-26 19:10:20,910 | living_room/stage5_manipulands | stack_7 | oak_coffee_table_0 | 4.43 | Successfully created stack stack_7 with 2 items, height 0.033m on surface S_6 in 4.43s [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1151](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1151) |
| 2026-11-26 19:14:47,358 | living_room/stage5_manipulands | candle_0 | oak_dining_table_0 | 0.087 | Successfully placed manipuland 'candle' as candle_0 on surface S_8 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1437](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1437) |
| 2026-11-26 19:14:47,438 | living_room/stage5_manipulands | candle_1 | oak_dining_table_0 | 0.076 | Successfully placed manipuland 'candle' as candle_1 on surface S_8 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1442](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1442) |
| 2026-11-26 19:15:30,830 | living_room/stage5_manipulands | ceramic_bowl_1 | oak_dining_table_0 | 0.104 | Successfully placed manipuland 'ceramic_bowl' as ceramic_bowl_1 on surface S_8 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1474](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1474) |
| 2026-11-26 19:17:32,535 | living_room/stage5_manipulands | apple_red_0 | oak_dining_table_0 | 0.116 | Successfully placed manipuland 'apple_red' as apple_red_0 on surface S_8 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1549](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1549) |
| 2026-11-26 19:17:32,673 | living_room/stage5_manipulands | orange_fruit_0 | oak_dining_table_0 | 0.133 | Successfully placed manipuland 'orange_fruit' as orange_fruit_0 on surface S_8 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1554](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1554) |
| 2026-11-26 19:28:02,695 | living_room/stage5_manipulands | stack_8 | oak_side_table_0 | 8.95 | Successfully created stack stack_8 with 2 items, height 0.097m on surface S_9 in 8.95s [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2281](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2281) |
| 2026-11-26 19:28:04,340 | living_room/stage5_manipulands | book_charcoal_0 | oak_side_table_0 | 0.095 | Successfully placed manipuland 'book_charcoal' as book_charcoal_0 on surface S_9 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2287](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2287) |
| 2026-11-26 19:30:12,184 | living_room/stage5_manipulands | stack_8 | oak_side_table_0 | 5.74 | Successfully created stack stack_8 with 2 items, height 0.080m on surface S_9 in 5.74s [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2453](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2453) |
| 2026-11-26 19:31:45,499 | living_room/stage5_manipulands | small_cream_mug_0 | oak_side_table_0 | 0.102 | Successfully placed manipuland 'small_cream_mug' as small_cream_mug_0 on surface S_9 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2565](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2565) |
| 2026-11-26 19:31:48,189 | living_room/stage5_manipulands | coaster_0 | oak_side_table_0 | 0.085 | Successfully placed manipuland 'coaster' as coaster_0 on surface S_9 [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2578](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2578) |
| 2026-11-26 19:32:04,190 | living_room/stage5_manipulands | stack_8 | oak_side_table_0 | 4.75 | Successfully created stack stack_8 with 2 items, height 0.042m on surface S_9 in 4.75s [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2594](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2594) |
| 2026-11-26 19:34:28,248 | living_room/stage5_manipulands | folded_throw_blanket_0 | linen_sofa_0 | 0.085 | Successfully placed manipuland 'folded_throw_blanket' as folded_throw_blanket_0 on surface S_c [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2799](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2799) |
| 2026-11-26 19:35:16,178 | living_room/stage5_manipulands | flat_accent_cushion_0 | linen_sofa_0 | 0.075 | Successfully placed manipuland 'flat_accent_cushion' as flat_accent_cushion_0 on surface S_b [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2836](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2836) |
| 2026-11-26 19:35:16,289 | living_room/stage5_manipulands | tv_remote_1 | linen_sofa_0 | 0.057 | Successfully placed manipuland 'tv_remote' as tv_remote_1 on surface S_a [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2841](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2841) |

## 19. 本次物理仿真与错误证据

下表是日志显式报告的仿真耗时事件，可能是子操作且可能包含同一工作流内部步骤，不能与整个 Stage 5 时长再相加；它们用于定位慢操作。警告/失败不代表最终失败，要结合之后修复和最终 verification。

| 时间 | 房间/阶段 | 事件 | 证据 |
| --- | --- | --- | --- |
| 2026-11-26 18:30:58,877 | hallway/stage5_manipulands | Simulation completed in 13.18s | [outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log:422](../outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log#L422) |
| 2026-11-26 18:46:48,405 | living_room/stage5_manipulands | Stack simulation completed in 15.22s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:337](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L337) |
| 2026-11-26 18:47:25,266 | living_room/stage5_manipulands | Stack simulation completed in 15.10s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:422](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L422) |
| 2026-11-26 18:47:44,915 | living_room/stage5_manipulands | Stack simulation completed in 15.06s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:431](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L431) |
| 2026-11-26 18:47:51,972 | living_room/stage5_manipulands | Stack simulation completed in 6.94s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:434](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L434) |
| 2026-11-26 18:48:07,534 | living_room/stage5_manipulands | Stack simulation completed in 14.95s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:472](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L472) |
| 2026-11-26 19:04:32,041 | living_room/stage5_manipulands | Simulation completed in 335.44s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:825](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L825) |
| 2026-11-26 19:06:35,479 | living_room/stage5_manipulands | Stack simulation completed in 9.13s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:903](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L903) |
| 2026-11-26 19:06:43,602 | living_room/stage5_manipulands | Stack simulation completed in 7.61s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:906](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L906) |
| 2026-11-26 19:07:01,015 | living_room/stage5_manipulands | Stack simulation completed in 8.94s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:920](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L920) |
| 2026-11-26 19:10:20,906 | living_room/stage5_manipulands | Stack simulation completed in 4.31s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1150](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1150) |
| 2026-11-26 19:12:57,395 | living_room/stage5_manipulands | Simulation completed in 29.60s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:1330](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L1330) |
| 2026-11-26 19:27:14,877 | living_room/stage5_manipulands | Simulation completed in 32.66s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2230](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2230) |
| 2026-11-26 19:28:02,690 | living_room/stage5_manipulands | Stack simulation completed in 5.83s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2280](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2280) |
| 2026-11-26 19:30:12,179 | living_room/stage5_manipulands | Stack simulation completed in 5.61s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2452](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2452) |
| 2026-11-26 19:32:04,188 | living_room/stage5_manipulands | Stack simulation completed in 4.63s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2593](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2593) |
| 2026-11-26 19:33:12,223 | living_room/stage5_manipulands | Simulation completed in 11.54s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:2738](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L2738) |
| 2026-11-26 19:41:47,944 | living_room/stage5_manipulands | Simulation completed in 20.91s | [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log:3256](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log#L3256) |

### 19.1 实际错误行（不包含通用 No active trace 提示）

| 时间 | 阶段 | 错误摘要 | 证据 |
| --- | --- | --- | --- |
| 2026-11-26 17:58:40,263 | stage2 | Error placing asset 'entry_bench_0': Navigation corridor rejects furniture: entry_bench | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:83](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L83) |
| 2026-11-26 17:58:57,538 | stage2 | Error moving furniture 'oak_console_0': Furniture bounding box extends outside the room: oak_console | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:109](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L109) |
| 2026-11-26 17:59:43,973 | stage2 | Error moving furniture 'oak_console_0': Furniture bounding boxes overlap: plant_pot | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:182](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L182) |
| 2026-11-26 17:59:45,355 | stage2 | Error moving furniture 'plant_pot_0': Furniture bounding boxes overlap: oak_console | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:186](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L186) |
| 2026-11-26 18:00:39,841 | stage2 | Error moving furniture 'narrow_oak_console_0': Furniture bounding box extends outside the room: narrow_oak_console | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:253](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L253) |
| 2026-11-26 18:02:17,833 | stage2 | Error placing asset 'slim_floor_lamp_0': Furniture bounding box extends outside the room: slim_floor_lamp | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:443](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L443) |
| 2026-11-26 18:04:51,155 | stage2 | Error placing asset 'tall_snake_plant_0': Furniture bounding boxes overlap: plant_pot | [outputs/nav_natural_demo/stage2/room_hallway/stage2.log:557](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log#L557) |
| 2026-11-26 18:07:52,583 | stage2 | Task exception was never retrieved | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:29](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L29) |
| 2026-11-26 18:07:52,588 | stage2 | Task exception was never retrieved | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:57](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L57) |
| 2026-11-26 18:07:52,592 | stage2 | Task exception was never retrieved | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:85](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L85) |
| 2026-11-26 18:07:52,596 | stage2 | Task exception was never retrieved | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:113](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L113) |
| 2026-11-26 18:07:52,601 | stage2 | Task exception was never retrieved | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:141](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L141) |
| 2026-11-26 18:10:29,921 | stage2 | Error placing asset 'oak_bookshelf_0': Furniture bounding box extends outside the room: oak_bookshelf | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:269](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L269) |
| 2026-11-26 18:10:29,931 | stage2 | Error placing asset 'potted_plant_0': Furniture bounding box extends outside the room: potted_plant | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:281](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L281) |
| 2026-11-26 18:10:37,782 | stage2 | Error placing asset 'oak_dining_chair_0': Furniture bounding box extends outside the room: oak_dining_chair | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:330](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L330) |
| 2026-11-26 18:10:40,538 | stage2 | Error placing asset 'oak_dining_chair_0': Furniture bounding boxes overlap: oak_dining_table | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:334](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L334) |
| 2026-11-26 18:12:01,568 | stage2 | Error moving furniture 'potted_plant_0': Furniture bounding box extends outside the room: potted_plant | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:425](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L425) |
| 2026-11-26 18:12:01,571 | stage2 | Error moving furniture 'oak_dining_table_0': Furniture bounding boxes overlap: oak_dining_chair | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:428](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L428) |
| 2026-11-26 18:12:01,581 | stage2 | Error moving furniture 'oak_dining_chair_2': Furniture bounding boxes overlap: oak_dining_table | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:437](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L437) |
| 2026-11-26 18:12:01,584 | stage2 | Error moving furniture 'oak_dining_chair_3': Furniture bounding boxes overlap: oak_dining_table | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:440](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L440) |
| 2026-11-26 18:12:06,632 | stage2 | Error moving furniture 'oak_dining_chair_2': Furniture bounding boxes overlap: oak_dining_table | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:451](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L451) |
| 2026-11-26 18:12:06,636 | stage2 | Error moving furniture 'oak_dining_chair_3': Furniture bounding boxes overlap: oak_dining_table | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:454](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L454) |
| 2026-11-26 18:15:56,078 | stage2 | Error placing asset 'linen_bench_0': Furniture bounding boxes overlap: oak_dining_chair | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:734](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L734) |
| 2026-11-26 18:16:24,386 | stage2 | Error placing asset 'linen_bench_0': Furniture bounding boxes overlap: terracotta_armchair | [outputs/nav_natural_demo/stage2/room_living_room/stage2.log:750](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log#L750) |
| 2026-11-26 18:19:31,612 | stage3_wall | Task exception was never retrieved | [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:92](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L92) |
| 2026-11-26 18:19:31,618 | stage3_wall | Task exception was never retrieved | [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:120](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L120) |
| 2026-11-26 18:19:31,635 | stage3_wall | Task exception was never retrieved | [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:148](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L148) |
| 2026-11-26 18:19:31,642 | stage3_wall | Task exception was never retrieved | [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log:176](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log#L176) |

## 20. 文件契约与恢复边界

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

清理旧 outputs 后仍保留当前 nav_natural_demo 与测试依赖的 nav_blueprints、nav_stage1/sample_02、nav_stage2/sample_02。本报告不依赖已删除的旧餐厅原始输出；原有旧报告可作为历史记录，但不再用无法重查的数据推导当前实测结论。

## 21. 可直接使用的运行命令

```bash
cd /home/lifan/diffusion-mnist-main/scenesmith

# 单房间或跨房间都由语义蓝图决定；新运行包含自动视频
.venv/bin/python -m scenesmith.navigation.pipeline \
  --prompt "从玄关直走穿过门进入客厅，左转直走，在落地灯前面停下" \
  --out-dir outputs/nav_pipeline/new_scene \
  --robot-height 0.6 --safe-distance 0.5 --min-door-width 1.2

# 跳过 Stage 0；不要引用已经清理的旧 outputs 路径
.venv/bin/python -m scenesmith.navigation.pipeline \
  --blueprint outputs/nav_natural_demo/stage1/blueprint.json \
  --out-dir outputs/nav_pipeline/from_blueprint

# 只从家具完成后续跑；仍会执行 Stage 3–5、导出、验收和视频
.venv/bin/python -m scenesmith.navigation.pipeline \
  --stage2-dir outputs/nav_natural_demo/stage2 \
  --out-dir outputs/nav_pipeline/resumed

# 已有完整场景，只重新拍视频（不重新生成家具）
.venv/bin/python scripts/render_nav_video.py \
  --final-dir outputs/nav_natural_demo/final \
  --camera-height 0.50 --speed 0.40 --turn-speed 45 \
  --fps 20 --width 960 --height 540

# 先渲染三个检查画面
.venv/bin/python scripts/render_nav_video.py \
  --final-dir outputs/nav_natural_demo/final --preview-only

# 重新生成本说明文档及机器可读证据，不调用模型 API
.venv/bin/python scripts/build_navigation_pipeline_documentation.py
```

机器人参数覆盖不是重新规划全部场景的同义词。--stage2-dir 修改 safe_distance 会重建 keepout 多边形，但已生成家具不自动重新执行 Stage 2；后续硬检查可因新净空更严而拒绝。min_door_width 需检查已有门洞。相机高度未作为 pipeline CLI 的单独选项暴露，默认由自动渲染调用固定为本次参数；独立视频脚本可覆盖。

多场景可用独立进程和不同 out-dir，但当前没有统一批处理调度、GPU隔离与所有共享端口/缓存并发验收；不能仅凭资产检索有4线程就称支持稳定多场景并行。

## 22. 性能评估建议与本次可以确认的瓶颈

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

这些附件位于 docs/，只包含证据记录，不复制网格、纹理、权重、凭据或整个输出库。记录的原始日志行号可直接定位。Word 版以可检索文本呈现同一内容；Markdown 中的相对源码/日志链接适合仓库内阅读。

| 原始日志 | SHA256 | 日志行数 |
| --- | --- | --- |
| [outputs/nav_natural_demo/stage1/layout_attempt_1/stage1.log](../outputs/nav_natural_demo/stage1/layout_attempt_1/stage1.log) | e37970a7ab27609adbba56381fc6d79c357c1e354a52827b763aca480c18605a | 2166 |
| [outputs/nav_natural_demo/stage2/room_hallway/stage2.log](../outputs/nav_natural_demo/stage2/room_hallway/stage2.log) | 10baec010b175ab2f4a3cf21b3ade085870386a8fea685953f1394b4e798dcf1 | 898 |
| [outputs/nav_natural_demo/stage2/room_living_room/stage2.log](../outputs/nav_natural_demo/stage2/room_living_room/stage2.log) | d8928e435cf2e8f2a05e950ba7be7fc9083fa116d391a9670797c22b28597851 | 964 |
| [outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log](../outputs/nav_natural_demo/final/room_hallway/stage3_wall/stage.log) | 1125a0dcc8c8d45084d384240f24005096a0c94958832498b8841b848816add4 | 570 |
| [outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log](../outputs/nav_natural_demo/final/room_hallway/stage4_ceiling/stage.log) | 050cba5a686396d9d9b1fd73cbfd87917e90072d568544057275f35798e5d97c | 477 |
| [outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log](../outputs/nav_natural_demo/final/room_hallway/stage5_manipulands/stage.log) | 212d9bff086a82d115a989615bd36bfa17546539238f99b7e55d00b7af16f5a2 | 429 |
| [outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log](../outputs/nav_natural_demo/final/room_living_room/stage3_wall/stage.log) | 1ac5b19070f5ec7feb4b7e64741fd94f9970169ad382536bd5099e2d2d33d25e | 444 |
| [outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log](../outputs/nav_natural_demo/final/room_living_room/stage4_ceiling/stage.log) | 414ca89c7c6c485c605e912def889b02fd501611d4bc03a4181979a5fa852357 | 350 |
| [outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log](../outputs/nav_natural_demo/final/room_living_room/stage5_manipulands/stage.log) | 6183e0fd6ba2ef08d3227a0c109199322ee7996dcdcd2eb6b3efe54219fda998 | 3263 |

## 24. 当前源码函数索引（自动读取 AST，避免过期手写行号）

| 模块 | 函数/方法 | 当前源码位置 |
| --- | --- | --- |
| navigation/pipeline.py | continue_stage35 | [scenesmith/navigation/pipeline.py:24](../scenesmith/navigation/pipeline.py#L24) |
| navigation/pipeline.py | _extract_stage_log_events | [scenesmith/navigation/pipeline.py:264](../scenesmith/navigation/pipeline.py#L264) |
| navigation/pipeline.py | write_pipeline_summary_log | [scenesmith/navigation/pipeline.py:275](../scenesmith/navigation/pipeline.py#L275) |
| navigation/pipeline.py | apply_robot_overrides | [scenesmith/navigation/pipeline.py:387](../scenesmith/navigation/pipeline.py#L387) |
| navigation/pipeline.py | main | [scenesmith/navigation/pipeline.py:412](../scenesmith/navigation/pipeline.py#L412) |
| navigation/planner.py | _extract_json | [scenesmith/navigation/planner.py:30](../scenesmith/navigation/planner.py#L30) |
| navigation/planner.py | NavigationPlanner.plan | [scenesmith/navigation/planner.py:132](../scenesmith/navigation/planner.py#L132) |
| navigation/planner.py | NavigationPlanner.plan_and_save | [scenesmith/navigation/planner.py:215](../scenesmith/navigation/planner.py#L215) |
| navigation/planner.py | main | [scenesmith/navigation/planner.py:223](../scenesmith/navigation/planner.py#L223) |
| navigation/schema.py | RobotProfile.validate_geometry | [scenesmith/navigation/schema.py:27](../scenesmith/navigation/schema.py#L27) |
| navigation/schema.py | PathSegment.validate_action | [scenesmith/navigation/schema.py:63](../scenesmith/navigation/schema.py#L63) |
| navigation/schema.py | LandmarkSpec.validate_support | [scenesmith/navigation/schema.py:110](../scenesmith/navigation/schema.py#L110) |
| navigation/schema.py | _cross | [scenesmith/navigation/schema.py:118](../scenesmith/navigation/schema.py#L118) |
| navigation/schema.py | _noncollinear_intersection | [scenesmith/navigation/schema.py:122](../scenesmith/navigation/schema.py#L122) |
| navigation/schema.py | _validate_path_intersections | [scenesmith/navigation/schema.py:142](../scenesmith/navigation/schema.py#L142) |
| navigation/schema.py | _point_segment_distance | [scenesmith/navigation/schema.py:193](../scenesmith/navigation/schema.py#L193) |
| navigation/schema.py | _segment_distance | [scenesmith/navigation/schema.py:204](../scenesmith/navigation/schema.py#L204) |
| navigation/schema.py | _blocker_conflict_ids | [scenesmith/navigation/schema.py:216](../scenesmith/navigation/schema.py#L216) |
| navigation/schema.py | PlannerPlan.validate_topology | [scenesmith/navigation/schema.py:243](../scenesmith/navigation/schema.py#L243) |
| navigation/schema.py | NavBlueprint.validate_door_clearance | [scenesmith/navigation/schema.py:363](../scenesmith/navigation/schema.py#L363) |
| navigation/stage1_runner.py | generate_layout | [scenesmith/navigation/stage1_runner.py:27](../scenesmith/navigation/stage1_runner.py#L27) |
| navigation/stage1_runner.py | run | [scenesmith/navigation/stage1_runner.py:96](../scenesmith/navigation/stage1_runner.py#L96) |
| navigation/stage1_runner.py | main | [scenesmith/navigation/stage1_runner.py:166](../scenesmith/navigation/stage1_runner.py#L166) |
| navigation/corridor_anchor.py | extract_layout_2d | [scenesmith/navigation/corridor_anchor.py:43](../scenesmith/navigation/corridor_anchor.py#L43) |
| navigation/corridor_anchor.py | _direction | [scenesmith/navigation/corridor_anchor.py:181](../scenesmith/navigation/corridor_anchor.py#L181) |
| navigation/corridor_anchor.py | _door_line | [scenesmith/navigation/corridor_anchor.py:186](../scenesmith/navigation/corridor_anchor.py#L186) |
| navigation/corridor_anchor.py | _room_maps | [scenesmith/navigation/corridor_anchor.py:193](../scenesmith/navigation/corridor_anchor.py#L193) |
| navigation/corridor_anchor.py | _integrate | [scenesmith/navigation/corridor_anchor.py:242](../scenesmith/navigation/corridor_anchor.py#L242) |
| navigation/corridor_anchor.py | _at_first_door | [scenesmith/navigation/corridor_anchor.py:263](../scenesmith/navigation/corridor_anchor.py#L263) |
| navigation/corridor_anchor.py | _check_corridors | [scenesmith/navigation/corridor_anchor.py:282](../scenesmith/navigation/corridor_anchor.py#L282) |
| navigation/corridor_anchor.py | _finish | [scenesmith/navigation/corridor_anchor.py:316](../scenesmith/navigation/corridor_anchor.py#L316) |
| navigation/corridor_anchor.py | anchor_blueprint_to_layout | [scenesmith/navigation/corridor_anchor.py:430](../scenesmith/navigation/corridor_anchor.py#L430) |
| navigation/corridor_anchor.py | render_corridor_preview | [scenesmith/navigation/corridor_anchor.py:513](../scenesmith/navigation/corridor_anchor.py#L513) |
| navigation/stage2_runner.py | run | [scenesmith/navigation/stage2_runner.py:18](../scenesmith/navigation/stage2_runner.py#L18) |
| navigation/stage2_runner.py | main | [scenesmith/navigation/stage2_runner.py:137](../scenesmith/navigation/stage2_runner.py#L137) |
| navigation/stage2_constraints.py | _words | [scenesmith/navigation/stage2_constraints.py:50](../scenesmith/navigation/stage2_constraints.py#L50) |
| navigation/stage2_constraints.py | is_blacklisted_asset | [scenesmith/navigation/stage2_constraints.py:54](../scenesmith/navigation/stage2_constraints.py#L54) |
| navigation/stage2_constraints.py | intrinsic_asset_metadata | [scenesmith/navigation/stage2_constraints.py:79](../scenesmith/navigation/stage2_constraints.py#L79) |
| navigation/stage2_constraints.py | _matrix | [scenesmith/navigation/stage2_constraints.py:94](../scenesmith/navigation/stage2_constraints.py#L94) |
| navigation/stage2_constraints.py | bbox_projection | [scenesmith/navigation/stage2_constraints.py:98](../scenesmith/navigation/stage2_constraints.py#L98) |
| navigation/stage2_constraints.py | violates_corridor_keepout | [scenesmith/navigation/stage2_constraints.py:127](../scenesmith/navigation/stage2_constraints.py#L127) |
| navigation/stage2_constraints.py | violates_landmark_proximity | [scenesmith/navigation/stage2_constraints.py:137](../scenesmith/navigation/stage2_constraints.py#L137) |
| navigation/stage2_constraints.py | push_bbox_outward | [scenesmith/navigation/stage2_constraints.py:164](../scenesmith/navigation/stage2_constraints.py#L164) |
| navigation/stage2_constraints.py | build_stage2_nav_prompt_block | [scenesmith/navigation/stage2_constraints.py:217](../scenesmith/navigation/stage2_constraints.py#L217) |
| navigation/stage2_constraints.py | Stage2Constraints.world_pose | [scenesmith/navigation/stage2_constraints.py:303](../scenesmith/navigation/stage2_constraints.py#L303) |
| navigation/stage2_constraints.py | Stage2Constraints.check_object | [scenesmith/navigation/stage2_constraints.py:308](../scenesmith/navigation/stage2_constraints.py#L308) |
| navigation/stage2_constraints.py | Stage2Constraints.check_mutable | [scenesmith/navigation/stage2_constraints.py:348](../scenesmith/navigation/stage2_constraints.py#L348) |
| navigation/stage2_constraints.py | Stage2Constraints.check_restore | [scenesmith/navigation/stage2_constraints.py:352](../scenesmith/navigation/stage2_constraints.py#L352) |
| navigation/stage2_constraints.py | Stage2Constraints.check_rescale | [scenesmith/navigation/stage2_constraints.py:359](../scenesmith/navigation/stage2_constraints.py#L359) |
| navigation/stage2_constraints.py | Stage2Constraints._place | [scenesmith/navigation/stage2_constraints.py:368](../scenesmith/navigation/stage2_constraints.py#L368) |
| navigation/stage2_constraints.py | Stage2Constraints.preplace | [scenesmith/navigation/stage2_constraints.py:433](../scenesmith/navigation/stage2_constraints.py#L433) |
| navigation/stage2_constraints.py | render_stage2_preview | [scenesmith/navigation/stage2_constraints.py:597](../scenesmith/navigation/stage2_constraints.py#L597) |
| navigation/stage35_constraints.py | FinalNavigationConstraints.check_object | [scenesmith/navigation/stage35_constraints.py:26](../scenesmith/navigation/stage35_constraints.py#L26) |
| navigation/stage35_constraints.py | FinalNavigationConstraints.check_restore | [scenesmith/navigation/stage35_constraints.py:49](../scenesmith/navigation/stage35_constraints.py#L49) |
| navigation/stage35_constraints.py | prepare_navigation | [scenesmith/navigation/stage35_constraints.py:70](../scenesmith/navigation/stage35_constraints.py#L70) |
| navigation/stage35_constraints.py | preplace_surface_landmarks | [scenesmith/navigation/stage35_constraints.py:90](../scenesmith/navigation/stage35_constraints.py#L90) |
| navigation/verifier.py | room_origin | [scenesmith/navigation/verifier.py:64](../scenesmith/navigation/verifier.py#L64) |
| navigation/verifier.py | object_world_pose | [scenesmith/navigation/verifier.py:69](../scenesmith/navigation/verifier.py#L69) |
| navigation/verifier.py | sample_waypoints | [scenesmith/navigation/verifier.py:79](../scenesmith/navigation/verifier.py#L79) |
| navigation/verifier.py | wall_obstacles | [scenesmith/navigation/verifier.py:91](../scenesmith/navigation/verifier.py#L91) |
| navigation/verifier.py | build_occupancy_grid | [scenesmith/navigation/verifier.py:129](../scenesmith/navigation/verifier.py#L129) |
| navigation/verifier.py | minimum_clearance | [scenesmith/navigation/verifier.py:173](../scenesmith/navigation/verifier.py#L173) |
| navigation/verifier.py | verify_scene | [scenesmith/navigation/verifier.py:190](../scenesmith/navigation/verifier.py#L190) |
| navigation/verifier.py | render_final_verification | [scenesmith/navigation/verifier.py:300](../scenesmith/navigation/verifier.py#L300) |
| agent_utils/asset_manager.py | AssetGenerationResult.has_failures | [scenesmith/agent_utils/asset_manager.py:164](../scenesmith/agent_utils/asset_manager.py#L164) |
| agent_utils/asset_manager.py | AssetGenerationResult.all_succeeded | [scenesmith/agent_utils/asset_manager.py:169](../scenesmith/agent_utils/asset_manager.py#L169) |
| agent_utils/asset_manager.py | AssetManager._retrieve_hssd_assets | [scenesmith/agent_utils/asset_manager.py:512](../scenesmith/agent_utils/asset_manager.py#L512) |
| agent_utils/asset_manager.py | AssetManager._retrieve_objaverse_assets | [scenesmith/agent_utils/asset_manager.py:721](../scenesmith/agent_utils/asset_manager.py#L721) |
| agent_utils/asset_manager.py | AssetManager.generate_assets | [scenesmith/agent_utils/asset_manager.py:1035](../scenesmith/agent_utils/asset_manager.py#L1035) |
| agent_utils/asset_manager.py | AssetManager._retrieve_sam3d_objects | [scenesmith/agent_utils/asset_manager.py:1082](../scenesmith/agent_utils/asset_manager.py#L1082) |
| agent_utils/asset_manager.py | AssetManager._create_asset_paths | [scenesmith/agent_utils/asset_manager.py:1723](../scenesmith/agent_utils/asset_manager.py#L1723) |
| agent_utils/asset_manager.py | AssetManager._create_scene_object | [scenesmith/agent_utils/asset_manager.py:2225](../scenesmith/agent_utils/asset_manager.py#L2225) |
| agent_utils/asset_manager.py | AssetManager.get_asset_by_id | [scenesmith/agent_utils/asset_manager.py:2280](../scenesmith/agent_utils/asset_manager.py#L2280) |
| agent_utils/asset_manager.py | AssetManager.list_available_assets | [scenesmith/agent_utils/asset_manager.py:2291](../scenesmith/agent_utils/asset_manager.py#L2291) |
| agent_utils/asset_manager.py | AssetManager.clear_asset_registry | [scenesmith/agent_utils/asset_manager.py:2347](../scenesmith/agent_utils/asset_manager.py#L2347) |
| agent_utils/sam3d_objects.py | tokens | [scenesmith/agent_utils/sam3d_objects.py:25](../scenesmith/agent_utils/sam3d_objects.py#L25) |
| agent_utils/sam3d_objects.py | inside | [scenesmith/agent_utils/sam3d_objects.py:46](../scenesmith/agent_utils/sam3d_objects.py#L46) |
| agent_utils/sam3d_objects.py | Sam3DObjects.download | [scenesmith/agent_utils/sam3d_objects.py:68](../scenesmith/agent_utils/sam3d_objects.py#L68) |
| agent_utils/sam3d_objects.py | Sam3DObjects.rows | [scenesmith/agent_utils/sam3d_objects.py:81](../scenesmith/agent_utils/sam3d_objects.py#L81) |
| agent_utils/sam3d_objects.py | Sam3DObjects.search | [scenesmith/agent_utils/sam3d_objects.py:102](../scenesmith/agent_utils/sam3d_objects.py#L102) |
| agent_utils/sam3d_objects.py | Sam3DObjects.select | [scenesmith/agent_utils/sam3d_objects.py:140](../scenesmith/agent_utils/sam3d_objects.py#L140) |
| agent_utils/sam3d_objects.py | Sam3DObjects.materialize | [scenesmith/agent_utils/sam3d_objects.py:206](../scenesmith/agent_utils/sam3d_objects.py#L206) |
| agent_utils/sam3d_objects.py | Sam3DObjects.copy_to | [scenesmith/agent_utils/sam3d_objects.py:272](../scenesmith/agent_utils/sam3d_objects.py#L272) |
| floor_plan_agents/stateful_floor_plan_agent.py | StatefulFloorPlanAgent.agent_type | [scenesmith/floor_plan_agents/stateful_floor_plan_agent.py:100](../scenesmith/floor_plan_agents/stateful_floor_plan_agent.py#L100) |
| floor_plan_agents/stateful_floor_plan_agent.py | StatefulFloorPlanAgent.cleanup | [scenesmith/floor_plan_agents/stateful_floor_plan_agent.py:161](../scenesmith/floor_plan_agents/stateful_floor_plan_agent.py#L161) |
| floor_plan_agents/stateful_floor_plan_agent.py | StatefulFloorPlanAgent._create_designer_tools | [scenesmith/floor_plan_agents/stateful_floor_plan_agent.py:171](../scenesmith/floor_plan_agents/stateful_floor_plan_agent.py#L171) |
| floor_plan_agents/stateful_floor_plan_agent.py | StatefulFloorPlanAgent._create_critic_tools | [scenesmith/floor_plan_agents/stateful_floor_plan_agent.py:208](../scenesmith/floor_plan_agents/stateful_floor_plan_agent.py#L208) |
| floor_plan_agents/stateful_floor_plan_agent.py | StatefulFloorPlanAgent._create_designer_agent | [scenesmith/floor_plan_agents/stateful_floor_plan_agent.py:238](../scenesmith/floor_plan_agents/stateful_floor_plan_agent.py#L238) |
| floor_plan_agents/stateful_floor_plan_agent.py | StatefulFloorPlanAgent._create_critic_agent | [scenesmith/floor_plan_agents/stateful_floor_plan_agent.py:254](../scenesmith/floor_plan_agents/stateful_floor_plan_agent.py#L254) |
| floor_plan_agents/stateful_floor_plan_agent.py | StatefulFloorPlanAgent._create_planner_agent | [scenesmith/floor_plan_agents/stateful_floor_plan_agent.py:271](../scenesmith/floor_plan_agents/stateful_floor_plan_agent.py#L271) |
| floor_plan_agents/stateful_floor_plan_agent.py | StatefulFloorPlanAgent._set_placement_noise_profile | [scenesmith/floor_plan_agents/stateful_floor_plan_agent.py:331](../scenesmith/floor_plan_agents/stateful_floor_plan_agent.py#L331) |
| floor_plan_agents/stateful_floor_plan_agent.py | StatefulFloorPlanAgent._recreate_tools_with_layout | [scenesmith/floor_plan_agents/stateful_floor_plan_agent.py:457](../scenesmith/floor_plan_agents/stateful_floor_plan_agent.py#L457) |
| floor_plan_agents/stateful_floor_plan_agent.py | StatefulFloorPlanAgent._finalize_scene_and_scores | [scenesmith/floor_plan_agents/stateful_floor_plan_agent.py:467](../scenesmith/floor_plan_agents/stateful_floor_plan_agent.py#L467) |
| floor_plan_agents/stateful_floor_plan_agent.py | StatefulFloorPlanAgent.generate_house_layout | [scenesmith/floor_plan_agents/stateful_floor_plan_agent.py:630](../scenesmith/floor_plan_agents/stateful_floor_plan_agent.py#L630) |
| floor_plan_agents/stateful_floor_plan_agent.py | StatefulFloorPlanAgent._export_floor_plan | [scenesmith/floor_plan_agents/stateful_floor_plan_agent.py:751](../scenesmith/floor_plan_agents/stateful_floor_plan_agent.py#L751) |
| floor_plan_agents/stateful_floor_plan_agent.py | StatefulFloorPlanAgent._create_wall_objects | [scenesmith/floor_plan_agents/stateful_floor_plan_agent.py:1499](../scenesmith/floor_plan_agents/stateful_floor_plan_agent.py#L1499) |
| furniture_agents/stateful_furniture_agent.py | StatefulFurnitureAgent.agent_type | [scenesmith/furniture_agents/stateful_furniture_agent.py:45](../scenesmith/furniture_agents/stateful_furniture_agent.py#L45) |
| furniture_agents/stateful_furniture_agent.py | StatefulFurnitureAgent._create_designer_agent | [scenesmith/furniture_agents/stateful_furniture_agent.py:97](../scenesmith/furniture_agents/stateful_furniture_agent.py#L97) |
| furniture_agents/stateful_furniture_agent.py | StatefulFurnitureAgent._create_critic_tools | [scenesmith/furniture_agents/stateful_furniture_agent.py:114](../scenesmith/furniture_agents/stateful_furniture_agent.py#L114) |
| furniture_agents/stateful_furniture_agent.py | StatefulFurnitureAgent._create_critic_agent | [scenesmith/furniture_agents/stateful_furniture_agent.py:137](../scenesmith/furniture_agents/stateful_furniture_agent.py#L137) |
| furniture_agents/stateful_furniture_agent.py | StatefulFurnitureAgent._create_planner_agent | [scenesmith/furniture_agents/stateful_furniture_agent.py:158](../scenesmith/furniture_agents/stateful_furniture_agent.py#L158) |
| furniture_agents/stateful_furniture_agent.py | StatefulFurnitureAgent._create_designer_tools | [scenesmith/furniture_agents/stateful_furniture_agent.py:182](../scenesmith/furniture_agents/stateful_furniture_agent.py#L182) |
| furniture_agents/stateful_furniture_agent.py | StatefulFurnitureAgent.add_furniture | [scenesmith/furniture_agents/stateful_furniture_agent.py:261](../scenesmith/furniture_agents/stateful_furniture_agent.py#L261) |
| furniture_agents/stateful_furniture_agent.py | StatefulFurnitureAgent.review_saved_scene | [scenesmith/furniture_agents/stateful_furniture_agent.py:341](../scenesmith/furniture_agents/stateful_furniture_agent.py#L341) |
| furniture_agents/stateful_furniture_agent.py | StatefulFurnitureAgent._set_placement_noise_profile | [scenesmith/furniture_agents/stateful_furniture_agent.py:402](../scenesmith/furniture_agents/stateful_furniture_agent.py#L402) |
| wall_agents/stateful_wall_agent.py | StatefulWallAgent.agent_type | [scenesmith/wall_agents/stateful_wall_agent.py:55](../scenesmith/wall_agents/stateful_wall_agent.py#L55) |
| wall_agents/stateful_wall_agent.py | StatefulWallAgent._create_designer_tools | [scenesmith/wall_agents/stateful_wall_agent.py:134](../scenesmith/wall_agents/stateful_wall_agent.py#L134) |
| wall_agents/stateful_wall_agent.py | StatefulWallAgent._create_designer_agent | [scenesmith/wall_agents/stateful_wall_agent.py:166](../scenesmith/wall_agents/stateful_wall_agent.py#L166) |
| wall_agents/stateful_wall_agent.py | StatefulWallAgent._create_critic_tools | [scenesmith/wall_agents/stateful_wall_agent.py:188](../scenesmith/wall_agents/stateful_wall_agent.py#L188) |
| wall_agents/stateful_wall_agent.py | StatefulWallAgent._create_critic_agent | [scenesmith/wall_agents/stateful_wall_agent.py:210](../scenesmith/wall_agents/stateful_wall_agent.py#L210) |
| wall_agents/stateful_wall_agent.py | StatefulWallAgent._create_planner_agent | [scenesmith/wall_agents/stateful_wall_agent.py:233](../scenesmith/wall_agents/stateful_wall_agent.py#L233) |
| wall_agents/stateful_wall_agent.py | StatefulWallAgent._set_placement_noise_profile | [scenesmith/wall_agents/stateful_wall_agent.py:307](../scenesmith/wall_agents/stateful_wall_agent.py#L307) |
| wall_agents/stateful_wall_agent.py | StatefulWallAgent._setup_wall_agents | [scenesmith/wall_agents/stateful_wall_agent.py:324](../scenesmith/wall_agents/stateful_wall_agent.py#L324) |
| wall_agents/stateful_wall_agent.py | StatefulWallAgent._run_wall_workflow | [scenesmith/wall_agents/stateful_wall_agent.py:359](../scenesmith/wall_agents/stateful_wall_agent.py#L359) |
| wall_agents/stateful_wall_agent.py | StatefulWallAgent.add_wall_objects | [scenesmith/wall_agents/stateful_wall_agent.py:402](../scenesmith/wall_agents/stateful_wall_agent.py#L402) |
| ceiling_agents/stateful_ceiling_agent.py | StatefulCeilingAgent.agent_type | [scenesmith/ceiling_agents/stateful_ceiling_agent.py:53](../scenesmith/ceiling_agents/stateful_ceiling_agent.py#L53) |
| ceiling_agents/stateful_ceiling_agent.py | StatefulCeilingAgent._create_designer_tools | [scenesmith/ceiling_agents/stateful_ceiling_agent.py:126](../scenesmith/ceiling_agents/stateful_ceiling_agent.py#L126) |
| ceiling_agents/stateful_ceiling_agent.py | StatefulCeilingAgent._create_designer_agent | [scenesmith/ceiling_agents/stateful_ceiling_agent.py:155](../scenesmith/ceiling_agents/stateful_ceiling_agent.py#L155) |
| ceiling_agents/stateful_ceiling_agent.py | StatefulCeilingAgent._create_critic_tools | [scenesmith/ceiling_agents/stateful_ceiling_agent.py:183](../scenesmith/ceiling_agents/stateful_ceiling_agent.py#L183) |
| ceiling_agents/stateful_ceiling_agent.py | StatefulCeilingAgent._create_critic_agent | [scenesmith/ceiling_agents/stateful_ceiling_agent.py:206](../scenesmith/ceiling_agents/stateful_ceiling_agent.py#L206) |
| ceiling_agents/stateful_ceiling_agent.py | StatefulCeilingAgent._create_planner_agent | [scenesmith/ceiling_agents/stateful_ceiling_agent.py:235](../scenesmith/ceiling_agents/stateful_ceiling_agent.py#L235) |
| ceiling_agents/stateful_ceiling_agent.py | StatefulCeilingAgent._set_placement_noise_profile | [scenesmith/ceiling_agents/stateful_ceiling_agent.py:309](../scenesmith/ceiling_agents/stateful_ceiling_agent.py#L309) |
| ceiling_agents/stateful_ceiling_agent.py | StatefulCeilingAgent._setup_ceiling_agents | [scenesmith/ceiling_agents/stateful_ceiling_agent.py:326](../scenesmith/ceiling_agents/stateful_ceiling_agent.py#L326) |
| ceiling_agents/stateful_ceiling_agent.py | StatefulCeilingAgent._run_ceiling_workflow | [scenesmith/ceiling_agents/stateful_ceiling_agent.py:359](../scenesmith/ceiling_agents/stateful_ceiling_agent.py#L359) |
| ceiling_agents/stateful_ceiling_agent.py | StatefulCeilingAgent.add_ceiling_objects | [scenesmith/ceiling_agents/stateful_ceiling_agent.py:402](../scenesmith/ceiling_agents/stateful_ceiling_agent.py#L402) |
| manipuland_agents/stateful_manipuland_agent.py | StatefulManipulandAgent.agent_type | [scenesmith/manipuland_agents/stateful_manipuland_agent.py:63](../scenesmith/manipuland_agents/stateful_manipuland_agent.py#L63) |
| manipuland_agents/stateful_manipuland_agent.py | StatefulManipulandAgent._create_designer_tools | [scenesmith/manipuland_agents/stateful_manipuland_agent.py:281](../scenesmith/manipuland_agents/stateful_manipuland_agent.py#L281) |
| manipuland_agents/stateful_manipuland_agent.py | StatefulManipulandAgent._create_designer_agent | [scenesmith/manipuland_agents/stateful_manipuland_agent.py:323](../scenesmith/manipuland_agents/stateful_manipuland_agent.py#L323) |
| manipuland_agents/stateful_manipuland_agent.py | StatefulManipulandAgent._create_critic_agent | [scenesmith/manipuland_agents/stateful_manipuland_agent.py:353](../scenesmith/manipuland_agents/stateful_manipuland_agent.py#L353) |
| manipuland_agents/stateful_manipuland_agent.py | StatefulManipulandAgent._create_planner_agent | [scenesmith/manipuland_agents/stateful_manipuland_agent.py:383](../scenesmith/manipuland_agents/stateful_manipuland_agent.py#L383) |
| manipuland_agents/stateful_manipuland_agent.py | StatefulManipulandAgent._create_tools_for_furniture | [scenesmith/manipuland_agents/stateful_manipuland_agent.py:418](../scenesmith/manipuland_agents/stateful_manipuland_agent.py#L418) |
| manipuland_agents/stateful_manipuland_agent.py | StatefulManipulandAgent._set_placement_noise_profile | [scenesmith/manipuland_agents/stateful_manipuland_agent.py:488](../scenesmith/manipuland_agents/stateful_manipuland_agent.py#L488) |
| manipuland_agents/stateful_manipuland_agent.py | StatefulManipulandAgent._create_critic_tools | [scenesmith/manipuland_agents/stateful_manipuland_agent.py:496](../scenesmith/manipuland_agents/stateful_manipuland_agent.py#L496) |
| manipuland_agents/stateful_manipuland_agent.py | StatefulManipulandAgent._setup_furniture_context | [scenesmith/manipuland_agents/stateful_manipuland_agent.py:528](../scenesmith/manipuland_agents/stateful_manipuland_agent.py#L528) |
| manipuland_agents/stateful_manipuland_agent.py | StatefulManipulandAgent._setup_furniture_agents | [scenesmith/manipuland_agents/stateful_manipuland_agent.py:577](../scenesmith/manipuland_agents/stateful_manipuland_agent.py#L577) |
| manipuland_agents/stateful_manipuland_agent.py | StatefulManipulandAgent._run_furniture_workflow | [scenesmith/manipuland_agents/stateful_manipuland_agent.py:617](../scenesmith/manipuland_agents/stateful_manipuland_agent.py#L617) |
| manipuland_agents/stateful_manipuland_agent.py | StatefulManipulandAgent.add_manipulands | [scenesmith/manipuland_agents/stateful_manipuland_agent.py:681](../scenesmith/manipuland_agents/stateful_manipuland_agent.py#L681) |
| manipuland_agents/stateful_manipuland_agent.py | StatefulManipulandAgent._analyze_furniture_for_placement | [scenesmith/manipuland_agents/stateful_manipuland_agent.py:866](../scenesmith/manipuland_agents/stateful_manipuland_agent.py#L866) |
| agent_utils/physical_feasibility.py | _find_surface_owner | [scenesmith/agent_utils/physical_feasibility.py:63](../scenesmith/agent_utils/physical_feasibility.py#L63) |
| agent_utils/physical_feasibility.py | compute_tilt_angle_degrees | [scenesmith/agent_utils/physical_feasibility.py:86](../scenesmith/agent_utils/physical_feasibility.py#L86) |
| agent_utils/physical_feasibility.py | _create_drake_plant_for_ik | [scenesmith/agent_utils/physical_feasibility.py:108](../scenesmith/agent_utils/physical_feasibility.py#L108) |
| agent_utils/physical_feasibility.py | _update_scene_from_plant | [scenesmith/agent_utils/physical_feasibility.py:295](../scenesmith/agent_utils/physical_feasibility.py#L295) |
| agent_utils/physical_feasibility.py | _apply_self_collision_filtering | [scenesmith/agent_utils/physical_feasibility.py:463](../scenesmith/agent_utils/physical_feasibility.py#L463) |
| agent_utils/physical_feasibility.py | solve_non_penetration_ik | [scenesmith/agent_utils/physical_feasibility.py:516](../scenesmith/agent_utils/physical_feasibility.py#L516) |
| agent_utils/physical_feasibility.py | cyclopean_get_model_instance_for_body | [scenesmith/agent_utils/physical_feasibility.py:705](../scenesmith/agent_utils/physical_feasibility.py#L705) |
| agent_utils/physical_feasibility.py | _get_colliding_object_ids | [scenesmith/agent_utils/physical_feasibility.py:713](../scenesmith/agent_utils/physical_feasibility.py#L713) |
| agent_utils/physical_feasibility.py | apply_non_penetration_projection | [scenesmith/agent_utils/physical_feasibility.py:761](../scenesmith/agent_utils/physical_feasibility.py#L761) |
| agent_utils/physical_feasibility.py | _apply_floor_penetration_fallback | [scenesmith/agent_utils/physical_feasibility.py:882](../scenesmith/agent_utils/physical_feasibility.py#L882) |
| agent_utils/physical_feasibility.py | get_object_xy_footprint | [scenesmith/agent_utils/physical_feasibility.py:981](../scenesmith/agent_utils/physical_feasibility.py#L981) |
| agent_utils/physical_feasibility.py | apply_surface_projection | [scenesmith/agent_utils/physical_feasibility.py:1030](../scenesmith/agent_utils/physical_feasibility.py#L1030) |
| agent_utils/physical_feasibility.py | apply_forward_simulation | [scenesmith/agent_utils/physical_feasibility.py:1327](../scenesmith/agent_utils/physical_feasibility.py#L1327) |
| agent_utils/physical_feasibility.py | apply_physical_feasibility_postprocessing | [scenesmith/agent_utils/physical_feasibility.py:1548](../scenesmith/agent_utils/physical_feasibility.py#L1548) |
| agent_utils/physical_feasibility.py | apply_per_furniture_postprocessing | [scenesmith/agent_utils/physical_feasibility.py:1668](../scenesmith/agent_utils/physical_feasibility.py#L1668) |
| agent_utils/house.py | compute_wall_normals | [scenesmith/agent_utils/house.py:33](../scenesmith/agent_utils/house.py#L33) |
| agent_utils/house.py | WallDirection.get_inward_normal | [scenesmith/agent_utils/house.py:80](../scenesmith/agent_utils/house.py#L80) |
| agent_utils/house.py | Opening.to_dict | [scenesmith/agent_utils/house.py:129](../scenesmith/agent_utils/house.py#L129) |
| agent_utils/house.py | Opening.from_dict | [scenesmith/agent_utils/house.py:141](../scenesmith/agent_utils/house.py#L141) |
| agent_utils/house.py | ClearanceOpeningData.to_dict | [scenesmith/agent_utils/house.py:199](../scenesmith/agent_utils/house.py#L199) |
| agent_utils/house.py | ClearanceOpeningData.from_dict | [scenesmith/agent_utils/house.py:217](../scenesmith/agent_utils/house.py#L217) |
| agent_utils/house.py | Door.to_dict | [scenesmith/agent_utils/house.py:269](../scenesmith/agent_utils/house.py#L269) |
| agent_utils/house.py | Door.from_dict | [scenesmith/agent_utils/house.py:284](../scenesmith/agent_utils/house.py#L284) |
| agent_utils/house.py | Window.to_dict | [scenesmith/agent_utils/house.py:327](../scenesmith/agent_utils/house.py#L327) |
| agent_utils/house.py | Window.from_dict | [scenesmith/agent_utils/house.py:343](../scenesmith/agent_utils/house.py#L343) |
| agent_utils/house.py | RoomMaterials.to_dict | [scenesmith/agent_utils/house.py:368](../scenesmith/agent_utils/house.py#L368) |
| agent_utils/house.py | RoomMaterials.from_dict | [scenesmith/agent_utils/house.py:380](../scenesmith/agent_utils/house.py#L380) |
| agent_utils/house.py | Wall.cache_key | [scenesmith/agent_utils/house.py:432](../scenesmith/agent_utils/house.py#L432) |
| agent_utils/house.py | Wall.to_dict | [scenesmith/agent_utils/house.py:459](../scenesmith/agent_utils/house.py#L459) |
| agent_utils/house.py | Wall.from_dict | [scenesmith/agent_utils/house.py:474](../scenesmith/agent_utils/house.py#L474) |
| agent_utils/house.py | PlacedRoom.to_dict | [scenesmith/agent_utils/house.py:511](../scenesmith/agent_utils/house.py#L511) |
| agent_utils/house.py | PlacedRoom.from_dict | [scenesmith/agent_utils/house.py:522](../scenesmith/agent_utils/house.py#L522) |
| agent_utils/house.py | RoomSpec.to_dict | [scenesmith/agent_utils/house.py:582](../scenesmith/agent_utils/house.py#L582) |
| agent_utils/house.py | RoomSpec.from_dict | [scenesmith/agent_utils/house.py:596](../scenesmith/agent_utils/house.py#L596) |
| agent_utils/house.py | RoomGeometry.content_hash | [scenesmith/agent_utils/house.py:661](../scenesmith/agent_utils/house.py#L661) |
| agent_utils/house.py | RoomGeometry.to_dict | [scenesmith/agent_utils/house.py:697](../scenesmith/agent_utils/house.py#L697) |
| agent_utils/house.py | RoomGeometry.from_dict | [scenesmith/agent_utils/house.py:739](../scenesmith/agent_utils/house.py#L739) |
| agent_utils/house.py | HouseLayout.get_room_spec | [scenesmith/agent_utils/house.py:885](../scenesmith/agent_utils/house.py#L885) |
| agent_utils/house.py | HouseLayout.get_placed_room | [scenesmith/agent_utils/house.py:899](../scenesmith/agent_utils/house.py#L899) |
| agent_utils/house.py | HouseLayout.get_room_geometry | [scenesmith/agent_utils/house.py:913](../scenesmith/agent_utils/house.py#L913) |
| agent_utils/house.py | HouseLayout.set_room_geometry | [scenesmith/agent_utils/house.py:924](../scenesmith/agent_utils/house.py#L924) |
| agent_utils/house.py | HouseLayout.invalidate_room_geometry | [scenesmith/agent_utils/house.py:938](../scenesmith/agent_utils/house.py#L938) |
| agent_utils/house.py | HouseLayout.invalidate_all_room_geometries | [scenesmith/agent_utils/house.py:955](../scenesmith/agent_utils/house.py#L955) |
| agent_utils/house.py | HouseLayout.room_ids | [scenesmith/agent_utils/house.py:969](../scenesmith/agent_utils/house.py#L969) |
| agent_utils/house.py | HouseLayout.to_dict | [scenesmith/agent_utils/house.py:973](../scenesmith/agent_utils/house.py#L973) |
| agent_utils/house.py | HouseLayout.to_drake_directive | [scenesmith/agent_utils/house.py:1013](../scenesmith/agent_utils/house.py#L1013) |
| agent_utils/house.py | HouseLayout.from_dict | [scenesmith/agent_utils/house.py:1097](../scenesmith/agent_utils/house.py#L1097) |
| agent_utils/house.py | HouseLayout.content_hash | [scenesmith/agent_utils/house.py:1159](../scenesmith/agent_utils/house.py#L1159) |
| agent_utils/house.py | HouseScene.house_dir | [scenesmith/agent_utils/house.py:1236](../scenesmith/agent_utils/house.py#L1236) |
| agent_utils/house.py | HouseScene.add_room | [scenesmith/agent_utils/house.py:1263](../scenesmith/agent_utils/house.py#L1263) |
| agent_utils/house.py | HouseScene.get_room | [scenesmith/agent_utils/house.py:1276](../scenesmith/agent_utils/house.py#L1276) |
| agent_utils/house.py | HouseScene.to_state_dict | [scenesmith/agent_utils/house.py:1287](../scenesmith/agent_utils/house.py#L1287) |
| agent_utils/house.py | HouseScene.from_state_dict | [scenesmith/agent_utils/house.py:1303](../scenesmith/agent_utils/house.py#L1303) |
| agent_utils/house.py | HouseScene.assemble | [scenesmith/agent_utils/house.py:1337](../scenesmith/agent_utils/house.py#L1337) |
| agent_utils/house.py | HouseScene._export_blend | [scenesmith/agent_utils/house.py:1498](../scenesmith/agent_utils/house.py#L1498) |

## 25. 逐阶段输入、输出与触发模型的精确契约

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

## 26. 本次 Stage 0 完整蓝图与实际布局 Prompt

以下是持久化真实输入，便于把指令、语义段和最终世界路径逐项对照。

```json
{
  "rooms": [
    {
      "id": "entryway",
      "room_type": "entryway",
      "style": "warm lived-in home"
    },
    {
      "id": "living_room",
      "room_type": "living room",
      "style": "warm lived-in home"
    }
  ],
  "transitions": [
    {
      "id": "t_entry_living",
      "from_room": "entryway",
      "to_room": "living_room",
      "width_m": 1.4
    }
  ],
  "segments": [
    {
      "seg_id": 0,
      "room_id": "entryway",
      "action": "straight",
      "length_m": 1.6,
      "turn_angle_deg": 0.0,
      "transition_id": null,
      "end_blocking": "none"
    },
    {
      "seg_id": 1,
      "room_id": "living_room",
      "action": "cross_doorway",
      "length_m": 1.4,
      "turn_angle_deg": 0.0,
      "transition_id": "t_entry_living",
      "end_blocking": "none"
    },
    {
      "seg_id": 2,
      "room_id": "living_room",
      "action": "straight",
      "length_m": 1.2,
      "turn_angle_deg": 0.0,
      "transition_id": null,
      "end_blocking": "wall_or_furniture_ahead"
    },
    {
      "seg_id": 3,
      "room_id": "living_room",
      "action": "turn_left",
      "length_m": 0.0,
      "turn_angle_deg": 90.0,
      "transition_id": null,
      "end_blocking": "none"
    },
    {
      "seg_id": 4,
      "room_id": "living_room",
      "action": "straight",
      "length_m": 2.2,
      "turn_angle_deg": 0.0,
      "transition_id": null,
      "end_blocking": "landmark_ahead"
    }
  ],
  "landmarks": [
    {
      "id": "lm_floor_lamp",
      "room_id": "living_room",
      "role": "target",
      "name_zh": "落地灯",
      "asset_query": "floor lamp",
      "placement_level": "floor",
      "support_asset_query": null,
      "anchor_seg_id": 4,
      "relation": "ahead_of_end",
      "dist_m": 0.9
    }
  ],
  "distractor_blacklist": [
    "standing lamp",
    "tall lamp",
    "arc lamp",
    "floor lamp"
  ],
  "layout_prompt_en": "A compact, natural lived-in residential home in a warm contemporary style. The entryway is a short, comfortable rectangular hall with a wide open doorway (at least 1.4m wide, no door leaf) leading directly into a generously sized living room. The living room is an inviting, slightly L-shaped main space with clear walking area and normal residential proportions, connected in a straight sequence from the entryway. Ceilings are ordinary domestic height and the overall layout feels like a real, casually furnished home.",
  "instruction": "从玄关直走穿过门进入客厅，左转直走，在落地灯前面停下",
  "robot_profile": {
    "agent_radius": 0.25,
    "safe_distance": 0.5,
    "min_door_width": 1.2,
    "robot_height": 0.6,
    "z_min": 0.03
  }
}
```

实际传给 Layout 的 Prompt：

```text
A compact, natural lived-in residential home in a warm contemporary style. The entryway is a short, comfortable rectangular hall with a wide open doorway (at least 1.4m wide, no door leaf) leading directly into a generously sized living room. The living room is an inviting, slightly L-shaped main space with clear walking area and normal residential proportions, connected in a straight sequence from the entryway. Ceilings are ordinary domestic height and the overall layout feels like a real, casually furnished home.
```

## 27. 本次建筑材质实值与保存后的房间提示词

| room_id | 墙面材质ID | 地面材质ID |
| --- | --- | --- |
| hallway | Plaster001_1K-JPG | Wood094_1K-JPG |
| living_room | Plaster001_1K-JPG | Wood094_1K-JPG |
| kitchen | Plaster001_1K-JPG | Wood094_1K-JPG |
| bedroom | Plaster001_1K-JPG | Wood094_1K-JPG |
| bathroom | Plaster001_1K-JPG | Wood094_1K-JPG |

### hallway 最终 text_description

此字段是保存后的房间提示文本，不等于全部会话消息；各Agent还会动态加入工具说明、图像、任务和当前状态。

```text
A warm contemporary entry hall: a short, comfortable rectangular entrance space with natural materials. Light oak wood floor, warm white plaster walls, a slim oak console table with a small tray, a woven jute runner rug, and a warm wall light. Calm, lived-in, natural feel. Wide cased opening (at least 1.4m, no door leaf) leading straight ahead into the living room.
Navigation constraints: room-local XY meters (same coordinates as placement tools).
Keep corridors clear for objects intersecting z=[0.03, 0.60]m.
Corridors are capsules around these segments:
- seg 0 (straight, yaw=0.00°): (-0.85, 0.28) -> (0.70, 0.28), clearance_radius=0.50m
- seg 1 (cross_doorway, yaw=0.00°): (0.70, 0.28) -> (2.10, 0.28), clearance_radius=0.50m
Locked key objects: none
Background distractors matching [standing lamp, tall lamp, arc lamp, floor lamp] are allowed naturally away from locked landmarks; only avoid placing them within 1.50m of same-room locked landmarks.
Preserve locked intentional dead-end blockers; furnish outside corridors at normal residential density while keeping corridors clear.
Locked navigation landmarks (never move/delete/rescale/duplicate): ; avoid placing [standing lamp, tall lamp, arc lamp, floor lamp] within 1.50m of same-room locked landmarks
```

### living_room 最终 text_description

此字段是保存后的房间提示文本，不等于全部会话消息；各Agent还会动态加入工具说明、图像、任务和当前状态。

```text
A generously sized, inviting warm contemporary living room, slightly L-shaped in plan with a clear walking area and normal residential proportions. Casually furnished and lived-in: a natural linen sofa, two mismatched upholstered armchairs, a low light-oak coffee table, a woven wool rug, an open oak bookshelf with books and objects, and a potted plant. Warm white plaster walls, light oak wood floor, generous windows bringing in natural daylight, ordinary domestic ceiling height. A dining end on the south side with a simple oak dining table and chairs, served directly from the kitchen through a wide opening in the south wall.
Navigation constraints: room-local XY meters (same coordinates as placement tools).
Keep corridors clear for objects intersecting z=[0.03, 0.60]m.
Corridors are capsules around these segments:
- seg 1 (cross_doorway, yaw=0.00°): (-3.20, -1.72) -> (-1.80, -1.72), clearance_radius=0.50m
- seg 2 (straight, yaw=0.00°): (-1.80, -1.72) -> (-0.60, -1.72), clearance_radius=0.50m
- seg 4 (straight, yaw=90.00°): (-0.60, -1.72) -> (-0.60, 0.48), clearance_radius=0.50m
Locked key objects: do not move, delete, rescale, or duplicate.
- living_room_floor_lamp_0: kind=landmark, local (-0.60, 1.38), yaw_deg=270.00
- living_room_small_side_table_0: kind=blocker, local (0.20, -1.72), yaw_deg=90.00
Background distractors matching [standing lamp, tall lamp, arc lamp, floor lamp] are allowed naturally away from locked landmarks; only avoid placing them within 1.50m of same-room locked landmarks.
Preserve locked intentional dead-end blockers; furnish outside corridors at normal residential density while keeping corridors clear.
Locked navigation landmarks (never move/delete/rescale/duplicate): living_room_floor_lamp_0, living_room_small_side_table_0; avoid placing [standing lamp, tall lamp, arc lamp, floor lamp] within 1.50m of same-room locked landmarks
```
