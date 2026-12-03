# 六类套件库与导航场景复用

对应导航指令：从玄关直走穿过门进入客厅，左转直走，在落地灯前面停下。

`nav_natural_demo_prompts.json` 现在包含 **6 类 × 6 套 = 36 条**独立提示词。仍使用通用组合脚本，不依赖旧场景的物体 ID。

| ID 前缀 | 六套的主要差别 |
| --- | --- |
| entry_console | 浅橡木、胡桃木、奶油白拱形、竹木、黑金属木、复古红棕木；台面物品也不同 |
| oak_bookshelf | 木种、色彩、金属/木框、宽窄、层数、书籍数量和书脊颜色、摆件不同 |
| oak_coffee_table | 浅木双层长方形、胡桃木圆形、白石材椭圆、金属木方形、竹木低茶桌、陶土底座圆桌 |
| oak_dining | 四人长方形、圆形、椭圆、方形、复古软包椅、奶油白柱脚；盘杯与刀叉配色不同 |
| oak_side_table | 三腿圆形、胡桃木方形、金属圆形、石材柱、竹木双层、陶土底座；书杯摆件不同 |
| linen_sofa | 亚麻、皮革、圈绒弧形、绿布、橙绒、木框；抱枕/折叠毯/遥控器不同 |

ID 前缀保留是为了与此前命令衔接，不代表所有版本都必须使用橡木或亚麻。每个 ID 的最后一个 `_NN` 是变体号；运行时按此前缀分组，不硬编码物体名称或房间映射。

## 第一步：并行制作36套

```bash
cd /home/lifan/diffusion-mnist-main/scenesmith
mkdir -p data/asset_combos
/usr/bin/time -f 'kit_library_wall_seconds=%e' \
  -o data/asset_combos/nav_natural_library_v1.time.txt \
  .venv/bin/python scripts/generate_asset_combos.py \
  --prompts-file examples/asset_combos/nav_natural_demo_prompts.json \
  --out-dir data/asset_combos/nav_natural_library_v1 \
  --jobs 6 --asset-workers 2 --render-threads 4
```

36个任务排队，最多同时运行6个，不是36个一起启动。每任务输出 `combo.blend`、`combo.glb`、四视角 `preview/`、`scene_state.json`、`manifest.json`、`validation.json` 和 `timings.json`。批次状态在 `batch_summary.json`，批次总墙钟时间在 `.time.txt`。这不是场景在线生成时间。

默认使用服务器代理 `http://10.5.25.98:7897`，模型需要联网；资产仅使用本地缓存，不添加 `--allow-download` 时不会从 Hugging Face 下载资产。提示词明显不同不保证本地库一定有完全匹配的网格，必须查看预览和配方。

同名任务目录不允许覆盖。失败会原样报错，不自动改物体、缩放整个套件或偷偷少放。已生成 manifest 和 scene_state 的套件会被新加载器递归发现，不再要求整批全成功。损坏的JSON和资产加载异常仍直接报错。生成后仍需人工看预览确认质量；`completed` 表示程序执行成功，不代表画质已人工验收。

## 第二步：从头生成场景并复用套件

```bash
.venv/bin/python -m scenesmith.navigation.pipeline \
  --prompt "从玄关直走穿过门进入客厅，左转直走，在落地灯前面停下" \
  --kit-library data/asset_combos/nav_natural_library_v1 \
  --kit-seed 1 \
  --out-dir outputs/nav_natural_cached_v1 \
  --robot-height 0.6 --safe-distance 0.5 --min-door-width 1.2
```

Stage 2 不再提前随机抽取每类一个候选，也不再执行独立网格搜索。启动时递归加载目录里现有的套件，向Designer提供本房间可用类别和数量。Designer按原生流程规划位姿，再调用 `place_cached_bundle(category, x, y, yaw_deg, style_hint=None, max_attempts=5)`；坐标与原生工具一样是room-local米，yaw为度。

工具在同一位姿先尝试适中尺寸和风格匹配的候选，同尺寸段用seed打乱，失败后逐步试更小套件。直接调用原生物理、可达性和精确导航走廊校验，无VLM重渲染。每次失败删除整组临时物体和复制资产，全部失败返回 `fit=false`，由Designer继续原生单件生成；格式和资产加载错误不吞掉。

通过后仅剔除地标1.5m内命中黑名单的子物体（连带依赖该支撑的后代，避免悬空），其余成员保留。支撑家具标记 `surface_populated=true`，套件成员保持独立、不可变并受导航锁保护；Stage 5跳过已填充家具。工具返回 `bundle_id`、`placed_object_ids`、`skipped_items`，场景状态中保留实际成员与组合关系。

Stage 3、4、5、终态栅格验收、完整3D导出与配套导航视频继续运行。默认库目录为 `data/asset_combos/full_library_360_v1`，使用 `--no-bundle-cache` 可关闭复用并走原有流程。Stage 1 户型本次仍从头生成，尚未接入户型缓存。

也可单独接续 Stage 1 测试家具阶段：

```bash
.venv/bin/python -m scenesmith.navigation.stage2_runner \
  --stage1-dir outputs/nav_natural_demo/stage1 \
  --kit-library data/asset_combos/nav_natural_library_v1 --kit-seed 1 \
  --out-dir outputs/nav_stage2_cached_v1
```

## 计时口径

`final/generation_timing.json` 中的 `scene_generation_seconds` 记录本次场景生成到完整3D保存的耗时，**不包含后面的导航视频**。从 `--prompt` 运行时包含Stage 0–5、验收与3D导出；从 `--stage2-dir` 续跑时仅包含续跑部分。`pipeline_timings.json` 仍记录后半段各阶段与视频耗时，Stage 2每房间耗时见 `stage2/run_summary.json`。

离线套件库生成耗时单列。比较15–20分钟目标时同时检查物体数量、套件预览、最终画面、地标和路径验收，不能把少放家具当作性能提升。本次没有预先启动36套的API任务，也没有宣称已达到该目标。
