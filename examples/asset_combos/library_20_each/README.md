# 宽松提示词库：原有六类40套、新增六类20套

本目录包含12类：原有六类各40条（01–40），新增六类各20条（01–20），共360条描述。文件夹和合并文件沿用 `library_20_each` 名称。原来的 `nav_natural_demo_prompts.json` 保持不变；新增库独立制作，生成时请使用新的输出目录。

原有六类：玄关台 `entry_console`、书架 `oak_bookshelf`、茶几 `oak_coffee_table`、餐桌椅 `oak_dining`、边几 `oak_side_table`、沙发 `linen_sofa`。
新增六类：书桌办公 `study_desk`、床头柜 `bedside_table`、电视柜 `media_console`、斗柜 `dresser`、餐边柜 `sideboard`、厨房中岛 `kitchen_island`。

每组20条描述由4组宽松色调/材质倾向与5种内容组合构成；原有六类新增的21–40号也采用新的色调和内容组合。描述不固定米制尺寸、腿型、精确色号或品牌，颜色和款式以现有资产合适为准。不同主题改变书刊、杯碗、相框、摆件等搭配；餐桌有双人/四人版本，沙发有双人/三人及不同座面物品。仍保留真实支撑、不穿插和稀疏摆放要求。

本地索引中已查到六个新增主家具类别的记录，但这不是逐任务的检索/摆放验收。360条提示词不等于360个不同主家具模型，实际可能复用同一网格；颜色、材质和组合效果以预览为准。台式电视、座面抱枕、刀叉等也仍需实际几何适配。没有自动下载新资产或开始调用模型生成。

## 先做一个新增类别（20套）

```bash
cd /home/lifan/diffusion-mnist-main/scenesmith
.venv/bin/python scripts/generate_asset_combos.py \
  --prompts-file examples/asset_combos/library_20_each/study_desk.json \
  --out-dir data/asset_combos/study_desk_library_v1 \
  --jobs 6 --asset-workers 2 --render-threads 4 --port-base 24000
```

替换文件名可生成其他类别，例如 `bedside_table.json`、`media_console.json`、`dresser.json`、`sideboard.json`、`kitchen_island.json`。每个批次使用独立输出目录；如果同时运行多个批次，请指定不同且不重叠的端口范围，每任务占4个端口。

## 一次排队生成全部12类（360套）

```bash
mkdir -p data/asset_combos
/usr/bin/time -f 'kit_library_wall_seconds=%e' \
  -o data/asset_combos/library_20_each_v1.time.txt \
  .venv/bin/python scripts/generate_asset_combos.py \
  --prompts-file examples/asset_combos/library_20_each_prompts.json \
  --out-dir data/asset_combos/library_20_each_v1 \
  --jobs 6 --asset-workers 2 --render-threads 4 --port-base 24000
```

共360任务，最多6个并发，模型调用量和总体耗时会明显高于此前36套。默认仅使用本地缓存；已有SceneSmith代理默认保持为 `http://10.5.25.98:7897`。逐任务查看日志、`validation.json`、`timings.json` 和 `preview/`，批次状态见 `batch_summary.json`。

全部完成并进行视觉验收后，可通过 `--kit-library data/asset_combos/library_20_each_v1` 接入导航pipeline。新加载器支持递归扫描多个批次的共同根目录；默认扫描 `data/asset_combos/full_library_360_v1`。Designer按类别调用工具，在指定局部位姿直接试放候选，最多5次，失败回滚后换更小版本；不再提前逐类抽取一个候选。详情见 [工具试放说明](../bundle_cache.md)。


## 只制作本次原有六类追加的120套

`../original_six_additional_20_prompts.json` 仅含玄关台、书架、茶几、餐桌椅、边几、沙发各21–40号，共120条，未重复01–20号。

```bash
.venv/bin/python scripts/generate_asset_combos.py \
  --prompts-file examples/asset_combos/original_six_additional_20_prompts.json \
  --out-dir data/asset_combos/original_six_additional_v1 \
  --jobs 6 --asset-workers 2 --render-threads 4 --port-base 26000
```

这个命令生成单独的追加批次；生成场景时可以传共同父目录，让加载器递归发现多个批次。不同批次同时运行时应使用互不重叠的端口范围。
