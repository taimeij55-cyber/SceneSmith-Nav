# 室外原型（独立于室内 SceneSmith agents）

支持：平坦庭院、公园步道、静态室外物体。此入口复用已安装的 bpy 和保存的
DeepSeek 凭据，但不运行室内 floor-plan/furniture agents，也不查询 HSSD。
不是完整 SceneSmith 室外复现，不生成机器人动力学、导航网格或 VLN 轨迹。

## 日常使用

在 `configurations/outdoor/courtyard.yaml` 中修改 `prompt: |` 下面的文字即可。
中文和英文均可。保留 YAML 缩进，然后在项目目录运行：

```bash
cd /home/lifan/diffusion-mnist-main/scenesmith
bash scripts/outdoor/run.sh
```

自动读取 `.secrets/deepseek.json` 或环境中的 `DEEPSEEK_API_KEY`。API 请求按服务商计费。
不需要每次输入 key。一次运行默认只生成一份新布局，一次规划调用；无视觉 critic 循环。
服务端临时错误最多重试一次，JSON/schema 错误直接保留响应并退出，不无限重试。

支持修改场地大小、道路方向、支路、休息区、模型数量等。第一版上限为
40米场地、32个实例、6种下载模型（可改配置），不是任意地形/完整城市生成器。
目录没有适合资产时，仅支持显式的程序树、灌木、绿篱、花盆、方块替代；规划备注中说明。
不支持的需求应显示在备注中；请查看生成结果，不保证自然语言约束全部满足。

## 文件隔离

| 内容 | 室外专用位置 |
|---|---|
| 配置/需求提示词 | `configurations/outdoor/courtyard.yaml` |
| 启动入口 | `scripts/outdoor/run.sh` |
| 实现与说明 | `outdoor/` |
| Poly Haven 目录元数据 | `data/outdoor/polyhaven/metadata/` |
| 模型与纹理缓存 | `data/outdoor/polyhaven/models/<asset_id>/<resolution>/` |
| Kenney ZIP、模型索引和依赖 | `data/outdoor/kenney/<主题包>/` |
| Quaternius 单模型缓存 | `data/outdoor/quaternius/<主题>/` |
| 每次运行结果 | `outputs/outdoor/<时间>/` |

室内配置、启动脚本、HSSD 检索与下载缓存均不修改。室内和室外只共享软件环境和凭据。
缓存是可重新下载的数据，不提交到 Git。

## 按需下载与缓存

1. 合并 Poly Haven 元数据（默认缓存7天）、Kenney 主题模型目录和 Quaternius 单模型目录。
2. DeepSeek 依据需求从目录选模型 ID 并给出二维坐标、朝向、目标高度。
3. 只下载选中的资产。Poly Haven 单模型含依赖；Kenney 首次下载相应小主题 ZIP；Quaternius 逐个下载原生 Blender 模型。
4. Poly Haven 使用1K glTF，新下载校验大小及 MD5。Kenney 原子解压到独立缓存并保留纹理依赖，建立真实文件索引。
5. 后续运行复用缓存。Poly Haven 复用时检查大小；Kenney/Quaternius 使用完整缓存文件，不反复下载或全量校验。
6. 相同模型的多个实例共用 Blender 网格数据，不重复下载和导入。

第一版地面/道路/日光使用程序材质和太阳灯，不额外下载 HDRI/地面纹理。
程序植被属于简化模型；真实感主要来自下载物体，后续可以扩展材质源。
模型/高度/预算不适配时停止并给出错误，不自动下载全库、不偷偷替换物体。
下载中断时会保留完整文件，下次重新下载未完成的单个文件；暂不支持单文件 HTTP Range 续传。

资产来源：[Poly Haven](https://polyhaven.com/)，模型为 CC0。
API 集成标注：**Powered by Poly Haven**。

## Kenney 与 Quaternius 接口

已启用 `assets.sources: [polyhaven, kenney, quaternius]`。以后仍然只需修改场景提示词；
规划器可以选择任一已启用库的目录 ID。若需要统一简化风格，可描述“优先使用 Kenney 或 Quaternius”。

- Kenney：City Kit Roads、Suburban、Commercial 和 Car Kit，使用官方 ZIP。
  冷缓存先提供道路、建筑、车辆等目录别名；首次选中时下载对应包并匹配模型名。
  缓存建立后，后续规划还能看到该包每个模型的精确文件 ID。
- Quaternius：Ultimate Buildings、Modular Streets，已收录官方共享目录中49个独立
  `.blend` 模型（不含整套集合文件）。建筑选用无需外部贴图的材质版，模型由官方 Drive 单独下载。
  名单快照在 `configurations/outdoor/quaternius_catalog.json`，不是下载全库。
- 支持导入 GLB/glTF、FBX、OBJ、原生 BLEND；BLEND 仅追加模型数据，不执行资产脚本或载入资产场景设置。

无需调用 LLM，也不下载模型就能查看 Kenney/Quaternius 目录：

```bash
.venv/bin/python -m outdoor.library list --source kenney
.venv/bin/python -m outdoor.library list --source quaternius --query building
```

仅按指定 ID 准备资产（不启动场景生成）：

```bash
.venv/bin/python -m outdoor.library prepare quaternius:streets:sign-stop kenney:cars:sedan
```

本次验证时服务器访问 Kenney 主站返回 HTTP 403；接口会提供明确的官方页面及导入命令。
若你的网络也遇到此问题，在本地下载官方 ZIP，传到服务器后导入一次即可：

```bash
.venv/bin/python -m outdoor.library import kenney cars /实际路径/kenney_car-kit.zip
```

其他包名为 `roads`、`suburban`、`commercial`。导入会保留模型、贴图和许可证，后续使用同一缓存。
ZIP/单文件下载上限由 `max_pack_mb` 控制（默认200 MiB）；单次网络下载总量沿用
`max_total_mb`（默认400 MiB），复用本地包不消耗网络预算。Poly Haven 另受原单模型/选中集合预算限制。

资产接入不等于小镇路网生成：当前40米、32实例等布局上限维持配置值，
车道标线、路口拼接、人行横道和150米轨迹尚需独立扩展。道路模块目前属于可检索模型，
不能直接保证按道路规则组装；扁平道路模块也不宜通过目标高度缩放来代替路宽控制。

## 查看与恢复

运行后终端打印输出目录，包含：

- `overview.png`：庭院斜视预览；`top.png`：俯视图。
- `scene.blend`：Blender 4.5.4 保存，纹理打包，可复制到本地查看。
- `plan.json`：LLM 原始规划；`layout.json`：实际放置结果和遗漏项。
- `asset_manifest.json`：来源、许可证和本地缓存路径。
- `prompt.txt` / `config.json`：该次需求和设置快照。
- `status.json`：`complete`、`complete_with_omissions` 或失败阶段。
- `planner_response.txt` / `render.log`：定位问题。

下载或渲染中断后，复用原规划（不再次调用 DeepSeek）：

```bash
bash scripts/outdoor/run.sh --resume outputs/outdoor/对应的时间目录
```

只生成规划，不下载模型或渲染：

```bash
bash scripts/outdoor/run.sh --plan-only
```

`--resume` 使用运行目录中的配置/布局快照；修改 YAML 后要开始新运行才会生效。
需要替换模型时，可以修改该次 `plan.json` 的 asset_id 为有效目录 ID 再恢复。

## 验证边界与耗时

CPU Cycles、960×720、24采样、2张预览；不执行 Drake 全场景动力学与多轮视觉检查。
使用模型 XY 包围盒检测越界、物体重叠和道路占用，最多在原位置附近3米内进行有限搜索。
树冠也计入包围盒，因此可能比实际树干碰撞更保守。无法放置的模型记录到遗漏列表，
状态为 `complete_with_omissions`。这不等于小车可通行性/运动学验证。
首次耗时主要取决于网络、模型大小和一次 LLM 请求；缓存复用后省去下载。

一次针对性测试：

```bash
.venv/bin/python -m pytest tests/outdoor -q
```
