# 提示词生成小组合

在 SceneSmith 根目录执行。只需修改 `prompt.txt` 或 `prompts.json`，无需修改 Python。
旧 `build_small_combos.py --kind ...` 是两个固定原型；新工具不依赖旧场景、固定物体 ID 或房间类型映射。

## 单条描述

```bash
.venv/bin/python scripts/generate_asset_combos.py \
  --prompt-file examples/asset_combos/prompt.txt \
  --out-dir data/asset_combos/my_desk
```

也可以直接 `--prompt "一张木质边几，上面放一个杯子和一本书"`。
单条结果在输出目录的 `combo_001/`，日志在 `combo_001.log`。
输出目录可已存在，但同名任务子目录不能已存在，防止覆盖已制作的套件。

## 多条描述并行

编辑 `prompts.json`，每项是 `{ "id": "bookshelf_01", "prompt": "..." }`。
一条描述生成一个组合；例如放入六条不同的书架描述就制作六个版本。

```bash
.venv/bin/python scripts/generate_asset_combos.py \
  --prompts-file examples/asset_combos/prompts.json \
  --out-dir data/asset_combos/batch_01 \
  --jobs 2 --asset-workers 4
```

`--jobs` 是同时生成的组合数，`--asset-workers` 是每个组合同时选择资产的线程数。
组合由独立 Python/Blender 进程生成、使用不同端口段。先从两个并发开始，根据内存、CPU与API限流调整。
不同批次若同时运行，请用不同 `--port-base`（如22000、23000），不要重复使用同一输出目录。
四视角渲染每任务默认8个CPU线程，可通过 `--render-threads` 设置。

支持 JSON 数组（字符串或带 id/prompt 的对象）、JSONL，或每行一条描述的文本文件。
多行长描述请使用 JSON 或单条 `--prompt-file`，普通批量文本文件按行拆任务。
一个任务失败会记录为 failed，其余任务继续；只要有任务失败，整个命令退出码为1。

## 资产与模型

SceneSmith Python 进程默认使用服务器 HTTP 代理 `http://10.5.25.98:7897`，覆盖从终端继承的旧代理；仅影响当前 SceneSmith 进程及子进程，不修改 shell、系统或其他 Diffusion 项目。本机 Blender 等服务绕过代理。
需要临时换回其他代理时，在命令前设置 `SCENESMITH_PROXY_URL=http://其他地址:端口`；设置 `SCENESMITH_PROXY_URL=''` 则直连。DeepSeek 的 API base URL 保持不变，7897 是代理端口。

读取既有 DeepSeek 环境变量或 `.secrets/deepseek.json`；默认模型为 `deepseek-flash`，可用 `--model` / `DEEPSEEK_MODEL` 覆盖。
提示词、资产候选元数据和几何摘要会发往模型接口，有API费用；不上传现有房间文件或网格。
使用已有 SAM3D Objects 网格和原始材质，不从零生成新网格。
资产查询统一为英文：配方若输出中文等非 ASCII 查询，脚本在检索前以一次批量翻译调用仅转换查询文本，保留数量、尺寸、树结构和摆放备注；原本已是英文的配方无需额外调用。翻译结果不满足英文查询契约时直接报错。
布局模型使用固定整数 `instance_index` 引用物体，不再拼写实例 ID；Python 映射回完整 ID，最终 `placement_plan.json`、资产树和场景文件仍保存原来的字符串 ID。现有几何校验和一次布局修正机会保持不变。
默认仅使用本地缓存的资产文件；缺缓存直接报错，避免意外下载GB级分片。
需要允许下载时显式添加 `--allow-download`。该开关只影响资产文件，不代表不调用LLM。
没有合适资产、没有真实支撑面或无法无碰撞摆放时会明确失败，不会静默少放、换类型或标为合格。

## 只看规划/暂不渲染

```bash
# 只生成可人工检查的recipe，仍需要一次模型调用
.venv/bin/python scripts/generate_asset_combos.py \
  --prompt-file examples/asset_combos/prompt.txt \
  --out-dir data/asset_combos/recipe_review --plan-only

# 完成资产树与摆放，暂不导出blend/glb及渲染
.venv/bin/python scripts/generate_asset_combos.py \
  --prompt "一张木质边几，上面放一个杯子" \
  --out-dir data/asset_combos/table_data --no-render

# 随后单独导出/渲染该任务
.venv/bin/python scripts/build_small_combos.py --render-only \
  --out-dir data/asset_combos/table_data/combo_001
```

## 输出

每个任务保存：

- `prompt.txt`：原始描述。
- `recipe.json`：结构化组定义、查询、数量、父对象、关系和尺寸。
- `asset_templates.json`：真实检索结果和支撑面（调试记录，包含本机路径）。
- `placement_plan.json`：模型提出的布局意图。
- `scene_state.json`：确定性几何修正后的实际摆放，资产路径相对套件目录。
- `manifest.json`：根ID、所有实例ID、资产树与支撑关系。
- `validation.json`：数量和几何检查口径。
- `assets/`、`combo.dmd.yaml`、`package.xml`：原生模型与装配描述。
- `combo.blend`、`combo.glb`、`preview/{front,side,top,robot}.png`（默认生成）。
- `timings.json`：阶段耗时和模型调用次数。

批次根目录保存 `batch_summary.json` 和每任务 `.log`。

## 关系和限制

根对象唯一，其余对象通过 `parent` 指向组。`count` 是**每个父实例**的数量：
4把椅子，每椅1个坐垫，会展开为4个坐垫，而不是1个坐垫。
`floor` 表示放在地面但相对父对象定位（餐桌旁的椅子）；
`on_surface` 表示真正支撑在父对象的某个水平面上（桌上的杯子、书架层板上的书）。
支撑面由原生HSM提取，模型根据实际尺寸和支撑面选择位置；Python检查支撑面内包络、净空和非支撑对象包围盒碰撞，并在有限候选范围内调整。

该版本支持刚性对象在地面/水平支撑面上的组合。吊挂、软体铺展、复杂插入、开门铰链动作和密集任意堆叠不保证成功。
检查使用保守包围盒与支撑面的凸包，不是精确逐三角网格碰撞或完整动力学仿真。
视觉质量、材质搭配、刀叉实际造型和座椅朝向还需看预览，状态始终为 `needs_visual_review`。
当前没有自动回写你在Blender中进行的编辑。导航pipeline现支持 `--bundle-cache <根目录> --kit-seed <整数>`（`--kit-library` 同义），递归扫描现有套件并将类别数量摘要提供给原生Designer。Designer调用 `place_cached_bundle` 在指定局部位姿尝试最多5个候选，物理/可达性/导航校验失败即回滚并换更小候选，全部失败则回退原生单件工具；成功标记 `surface_populated`，Stage 5跳过已填充家具。默认根目录是 `data/asset_combos/full_library_360_v1`，可用 `--no-bundle-cache` 关闭。完整的36套制作和场景复用指令见 [nav_natural_demo_kits.md](nav_natural_demo_kits.md)。

## 扩充类别：每类20套

新增书桌办公、床头柜、电视柜、斗柜、餐边柜、厨房中岛；连同原有六类共12类：原有六类各40套，新增六类各20套，共360套。合并输入为 `library_20_each_prompts.json`，单类输入在 `library_20_each/`。描述不固定精确尺寸或特殊造型。生成命令见 [每类20套说明](library_20_each/README.md)。

当前工具试放和目录扫描接口详见 [bundle_cache.md](bundle_cache.md)。
