# 原生 Stage 2 工具试放与 Stage 5 桌面复用

当前接入 `scenesmith/navigation/bundle_cache.py`，替代此前提前选套件和0.25m网格放置的流程。

## 真实文件与加载

默认根目录 `data/asset_combos/full_library_360_v1`。`load_bundles(root)` 递归扫描 `manifest.json`，读取同目录 `scene_state.json`，沿用原有根ID、成员ID、relations、局部transform、包围盒、支撑面和 `assets/` 路径。无需额外生成索引或修改成功套件格式，后续新增套件在下次启动时被发现。不依赖批次全部成功的 `batch_summary.json`；尚未产出manifest的任务不进入目录。

category优先读取manifest同名字段，旧套件按目录末尾 `_NN` 前缀归类，如 `oak_dining`。room_types优先读取manifest字段；旧套件缺该字段时记为 `["*"]`，由原生房间规划判断适用性，不凭空添加房间映射表。占地优先使用manifest中的footprint_area，否则计算relations中floor成员的真实局部包围盒投影并集面积。启动后只保留轻量描述与元数据，具体试放时再读取完整成员和支撑网格。

## 工具行为

Designer获得可用category、数量、示例名称、占地范围摘要；不用阅读所有变体。已有类别应优先调用：

```
place_cached_bundle(category, x, y, yaw_deg, style_hint=None, max_attempts=5)
```

XY为原生工具使用的房间局部米坐标，yaw为度。按类别/房型过滤；style_hint关键词匹配优先，选择风格匹配候选中的适中尺寸段开始。同尺寸段由seed打乱，后续尺寸段递减，最多尝试max_attempts条。全部候选都使用Designer给出的同一位姿，没有独立位置搜索，也不会自动缩放成员。

每个候选复制自己的资产并临时实例化整棵树，同时变换各成员及支撑面的位姿和ID。调用现有 `check_physics_violations`（完整树，含小物体）、`compute_reachability` 与 `violates_corridor_keepout`，并检查房间边界。不会调用VLM或渲染。失败即恢复原有scene.objects并删除本候选复制目录；格式/加载异常也先清理后原样抛出，不能误当作“换一套就好”的摆放失败。

通过后，对非根成员执行既有 `violates_landmark_proximity(..., exclusion_radius_m=1.5)`，只剔除命中黑名单且靠近同房间导航地标的子物体；若其本身支撑其他成员，连同依赖它的后代剔除，避免悬空。根物体冲突则整套试放失败。成功保留其余成员，将支撑父物体标记 `surface_populated=true` 并锁定套件。

返回成功：`{fit:true,bundle_id,placed_object_ids,skipped_items}`。全失败或无匹配类别：`{fit:false,reason:"no_valid_placement"}`，由Designer回退原生单件工具。没有宽泛异常捕获、多层重试或替换资产类型。

Stage 5的候选家具过滤显式跳过 `surface_populated=true` 的家具，即使该家具不是immutable，也不会重复填充它的桌面。其他家具继续原生流程。

## 从头生成

```bash
cd /home/lifan/diffusion-mnist-main/scenesmith
.venv/bin/python -m scenesmith.navigation.pipeline \
  --prompt "从玄关直走穿过门进入客厅，左转直走，在落地灯前面停下" \
  --bundle-cache data/asset_combos/full_library_360_v1 \
  --kit-seed 1 --out-dir outputs/nav_bundle_native_v1
```

`--kit-library` 是 `--bundle-cache` 的同义参数；不传路径时使用上述默认库。使用 `--no-bundle-cache` 可关闭；程序化调用Stage 2且kit_library=None时仍是原生流程。

跨多个批次复用时，可将 `--bundle-cache` 指向它们的共同父目录，目录相对路径构成bundle_id，避免不同批次同名套件混淆。注意共同目录必须包含本格式的套件；损坏或不兼容的manifest直接暴露错误，不静默跳过。

本次仅进行离线测试与本地目录/资产接口检查，没有启动新的场景生成API任务。
