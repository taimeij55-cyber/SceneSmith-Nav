"""Offline CLI coverage for reusable Stage 4 scenes and isolated Stage 5 trials."""

import json
import sys

from pathlib import Path
from types import SimpleNamespace

import pytest

from scenesmith.navigation import pipeline


def test_stage4_batch_isolates_prompts_and_disables_bundles(tmp_path, monkeypatch):
    prompts = [{"id": f"scene_{i:02}", "prompt": f"导航指令 {i}"} for i in range(1, 6)]
    source = tmp_path / "prompts.json"
    source.write_text(json.dumps(prompts, ensure_ascii=False))
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        assert kwargs["cwd"] == pipeline.PROJECT
        assert kwargs["stderr"] is pipeline.subprocess.STDOUT
        kwargs["stdout"].write("fake scene generation\n")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pipeline.subprocess, "run", run)
    out = tmp_path / "batch"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pipeline",
            "--prompts-file",
            str(source),
            "--out-dir",
            str(out),
            "--stop-after-stage",
            "4",
            "--robot-height",
            "0.6",
            "--safe-distance",
            "0.5",
        ],
    )
    pipeline.main()
    assert len(commands) == 5
    for command, record in zip(commands, prompts):
        assert command[command.index("--prompt") + 1] == record["prompt"]
        assert command[command.index("--out-dir") + 1] == str(out / record["id"])
        assert command[command.index("--stop-after-stage") + 1] == "4"
        assert command[command.index("--robot-height") + 1] == "0.6"
        assert command[command.index("--safe-distance") + 1] == "0.5"
        assert "--no-bundle-cache" in command and "--bundle-cache" not in command
        assert (out / record["id"] / "pipeline.log").is_file()
    summary = json.loads((out / "batch_summary.json").read_text())
    assert [r["id"] for r in summary] == [r["id"] for r in prompts]
    assert all(r["returncode"] == 0 for r in summary)


def test_batch_records_failure_and_continues_other_prompts(tmp_path, monkeypatch):
    source = tmp_path / "prompts.json"
    source.write_text(
        json.dumps([{"id": "a", "prompt": "直走"}, {"id": "b", "prompt": "右转"}])
    )
    codes = iter([1, 0])
    monkeypatch.setattr(
        pipeline.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=next(codes)),
    )
    out = tmp_path / "batch"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pipeline",
            "--prompts-file",
            str(source),
            "--out-dir",
            str(out),
            "--stop-after-stage",
            "4",
        ],
    )
    with pytest.raises(SystemExit, match="1"):
        pipeline.main()
    assert [
        r["returncode"] for r in json.loads((out / "batch_summary.json").read_text())
    ] == [1, 0]


@pytest.mark.parametrize("resume_stage4", [False, True])
def test_cli_routes_stage4_generation_and_stage5_resume(
    tmp_path, monkeypatch, resume_stage4
):
    from scenesmith.navigation import planner, stage1_runner, stage2_runner
    from scenesmith.utils import local_credentials

    monkeypatch.setattr(local_credentials, "load_deepseek_credentials", lambda: None)
    calls = []
    monkeypatch.setattr(
        planner.NavigationPlanner,
        "plan",
        lambda self, prompt: calls.append("plan") or object(),
    )
    monkeypatch.setattr(stage1_runner, "run", lambda *a, **k: calls.append("stage1"))

    def stage2(stage1, out, **kwargs):
        calls.append("stage2")
        assert kwargs["kit_library"] is None

    monkeypatch.setattr(stage2_runner, "run", stage2)
    continued = []
    monkeypatch.setattr(
        pipeline, "continue_stage35", lambda *a, **k: continued.append((a, k))
    )
    out = tmp_path / "out"
    source = tmp_path / "baseline" / "stage4"
    args = (
        [
            "--stage4-dir",
            str(source),
            "--skip-video",
            "--stage5-engine",
            "combo",
            "--furniture-prompts",
            str(tmp_path / "furniture.json"),
            "--stage5-jobs",
            "3",
            "--stage5-asset-workers",
            "2",
        ]
        if resume_stage4
        else ["--prompt", "直走到盆栽前停下", "--stop-after-stage", "4"]
    )
    monkeypatch.setattr(sys, "argv", ["pipeline", *args, "--out-dir", str(out)])
    pipeline.main()
    assert calls == ([] if resume_stage4 else ["plan", "stage1", "stage2"])
    (src, dst), options = continued[0]
    assert src == (source if resume_stage4 else out / "stage2")
    assert dst == out / ("final" if resume_stage4 else "stage4")
    assert options["start_stage"] == (5 if resume_stage4 else 3)
    assert options["stop_after_stage"] == (5 if resume_stage4 else 4)
    assert options["skip_video"] is resume_stage4
    if resume_stage4:
        assert options["stage5_engine"] == "combo"
        assert options["furniture_prompts"] == tmp_path / "furniture.json"
        assert options["stage5_jobs"] == 3 and options["stage5_asset_workers"] == 2


def test_stage4_resume_rejects_stage4_stop(tmp_path, monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pipeline",
            "--stage4-dir",
            str(tmp_path),
            "--out-dir",
            str(tmp_path / "out"),
            "--stop-after-stage",
            "4",
        ],
    )
    with pytest.raises(SystemExit, match="2"):
        pipeline.main()


@pytest.mark.parametrize("start,stop", [(3, 4), (3, 5), (5, 5)])
def test_parallel_room_commands_route_results_back_to_parent(
    tmp_path, monkeypatch, start, stop
):
    """Feed parent-generated commands through the real CLI argument handling."""
    from scenesmith.utils import local_credentials

    monkeypatch.setattr(local_credentials, "load_deepseek_credentials", lambda: None)
    source = tmp_path / "source" / ("stage4" if start == 5 else "stage2")
    stage_out = tmp_path / "run" / ("stage4" if stop == 4 else "final")
    stage_out.mkdir(parents=True)
    seed_path = stage_out / f"stage{4 if start == 5 else 2}_scene_state.json"
    seed_path.write_text('{"shared_seed": true}')
    commands = []

    def capture_worker(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pipeline.subprocess, "run", capture_worker)
    pipeline._run_stage35_parallel_rooms(
        source,
        stage_out,
        ["living_room", "dining_room"],
        start_stage=start,
        stop_after_stage=stop,
        stage5_engine="native",
        furniture_prompts=None,
        stage5_jobs=2,
        stage5_asset_workers=4,
        parallel_rooms=2,
    )

    def finish_room(src, dst, **options):
        assert src == source
        assert dst == stage_out
        assert options["start_stage"] == start
        assert options["stop_after_stage"] == stop
        assert options["num_workers"] == 2
        assert (dst / seed_path.name).read_text() == '{"shared_seed": true}'
        room_dir = dst / f"room_{options['room_id']}"
        room_dir.mkdir(parents=True, exist_ok=True)
        (room_dir / "stage35_room_result.json").write_text(
            json.dumps({"room_id": options["room_id"]})
        )

    monkeypatch.setattr(pipeline, "continue_stage35", finish_room)
    assert len(commands) == 2
    for command in commands:
        # Skip the interpreter's '-u -m scenesmith.navigation.pipeline' prefix.
        monkeypatch.setattr(sys, "argv", ["pipeline", *command[4:]])
        pipeline.main()
    for rid in ("living_room", "dining_room"):
        result = stage_out / f"room_{rid}" / "stage35_room_result.json"
        assert json.loads(result.read_text())["room_id"] == rid
    assert not (stage_out / stage_out.name).exists()


@pytest.mark.parametrize("stage5_engine", ["native", "combo"])
def test_stage4_stop_uses_same_navigation_frontend_as_full_pipeline(
    tmp_path, monkeypatch, stage5_engine
):
    """Pausing only changes the stop boundary, not planning or furniture placement."""
    from scenesmith.navigation import planner, stage1_runner, stage2_runner
    from scenesmith.utils import local_credentials

    monkeypatch.setattr(local_credentials, "load_deepseek_credentials", lambda: None)
    blueprint = object()
    calls = []
    continuations = []

    def plan(self, prompt):
        calls.append(("stage0", prompt))
        return blueprint

    def layout(bp, out):
        assert bp is blueprint
        calls.append(("stage1", out))

    def furniture(source, out, **kwargs):
        calls.append(("stage2", source, out, kwargs))

    monkeypatch.setattr(planner.NavigationPlanner, "plan", plan)
    monkeypatch.setattr(stage1_runner, "run", layout)
    monkeypatch.setattr(stage2_runner, "run", furniture)
    monkeypatch.setattr(
        pipeline,
        "continue_stage35",
        lambda *args, **kwargs: continuations.append((args, kwargs)),
    )
    out = tmp_path / "scene"
    common = [
        "pipeline",
        "--prompt",
        "从卧室穿过门进入书房，在书桌前停下",
        "--out-dir",
        str(out),
        "--no-bundle-cache",
        "--kit-seed",
        "7",
        "--stage5-engine",
        stage5_engine,
    ]
    if stage5_engine == "combo":
        common += ["--furniture-prompts", str(tmp_path / "prompts.json")]
    for stop in (4, 5):
        monkeypatch.setattr(sys, "argv", common + ["--stop-after-stage", str(stop)])
        pipeline.main()
    assert calls[:3] == calls[3:]
    assert calls[2][-1] == dict(kit_library=None, kit_seed=7)
    for (source, target), options in continuations:
        assert source == out / "stage2"
        assert options["start_stage"] == 3
    assert continuations[0][0][1] == out / "stage4"
    assert continuations[1][0][1] == out / "final"
    assert [entry[1]["stop_after_stage"] for entry in continuations] == [4, 5]


def test_obstacle_level_forwarded_in_single_and_batch_stage4(tmp_path, monkeypatch):
    from scenesmith.navigation import planner, stage1_runner, stage2_runner
    from scenesmith.utils import local_credentials

    monkeypatch.setattr(local_credentials, "load_deepseek_credentials", lambda: None)
    seen_levels = []
    real_init = planner.NavigationPlanner.__init__

    def spy_init(self, *args, **kwargs):
        seen_levels.append(kwargs.get("obstacle_level"))
        real_init(self, *args, **kwargs)

    monkeypatch.setattr(planner.NavigationPlanner, "__init__", spy_init)
    monkeypatch.setattr(
        planner.NavigationPlanner, "plan", lambda self, prompt: object()
    )
    monkeypatch.setattr(stage1_runner, "run", lambda *a, **k: None)
    monkeypatch.setattr(stage2_runner, "run", lambda *a, **k: None)
    monkeypatch.setattr(pipeline, "continue_stage35", lambda *a, **k: None)

    out = tmp_path / "single"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pipeline",
            "--prompt",
            "直走停下",
            "--obstacle-level",
            "high",
            "--stop-after-stage",
            "4",
            "--out-dir",
            str(out),
        ],
    )
    pipeline.main()
    assert seen_levels == ["high"]

    prompts = [
        {"id": "s1", "prompt": "指令1", "obstacle_level": "none"},
        {"id": "s2", "prompt": "指令2", "obstacle_level": "low"},
        {"id": "s3", "prompt": "指令3"},
    ]
    source = tmp_path / "prompts.json"
    source.write_text(json.dumps(prompts, ensure_ascii=False))
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pipeline.subprocess, "run", fake_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pipeline",
            "--prompts-file",
            str(source),
            "--obstacle-level",
            "high",
            "--stop-after-stage",
            "4",
            "--out-dir",
            str(tmp_path / "batch"),
        ],
    )
    pipeline.main()
    assert [c[c.index("--obstacle-level") + 1] for c in commands] == [
        "none",
        "low",
        "high",
    ]


@pytest.mark.parametrize(
    "level_args",
    [["none", "low", "high"], ["none,low,high"]],
)
def test_single_prompt_multi_obstacle_levels_spawns_batch(
    tmp_path, monkeypatch, level_args
):
    commands = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(pipeline.subprocess, "run", fake_run)
    out = tmp_path / "multi"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pipeline",
            "--prompt",
            "从客厅直走，穿过门进入餐厅，右转直走，在盆栽前面停下",
            "--obstacle-level",
            *level_args,
            "--stop-after-stage",
            "4",
            "--jobs",
            "3",
            "--out-dir",
            str(out),
        ],
    )
    pipeline.main()
    assert len(commands) == 3
    by_level = {c[c.index("--obstacle-level") + 1]: c for c in commands}
    assert set(by_level) == {"none", "low", "high"}
    for level in ("none", "low", "high"):
        cmd = by_level[level]
        assert cmd[cmd.index("--out-dir") + 1] == str(out / level)
    summary = json.loads((out / "batch_summary.json").read_text())
    assert [r["id"] for r in summary] == ["none", "low", "high"]


def test_parallel_rooms_forwarded_in_single_and_batch(tmp_path, monkeypatch):
    from scenesmith.navigation import planner, stage1_runner, stage2_runner
    from scenesmith.utils import local_credentials

    monkeypatch.setattr(local_credentials, "load_deepseek_credentials", lambda: None)
    monkeypatch.setattr(
        planner.NavigationPlanner, "plan", lambda self, prompt: object()
    )
    monkeypatch.setattr(stage1_runner, "run", lambda *a, **k: None)
    stage2_calls = []
    stage35_calls = []
    monkeypatch.setattr(stage2_runner, "run", lambda *a, **k: stage2_calls.append(k))
    monkeypatch.setattr(
        pipeline, "continue_stage35", lambda *a, **k: stage35_calls.append(k)
    )

    out = tmp_path / "single"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pipeline",
            "--prompt",
            "进客厅到餐厅",
            "--parallel-rooms",
            "2",
            "--stop-after-stage",
            "4",
            "--out-dir",
            str(out),
        ],
    )
    pipeline.main()
    assert stage2_calls == [dict(kit_library=None, kit_seed=0, parallel_rooms=2)]
    assert stage35_calls[0]["parallel_rooms"] == 2

    commands = []
    monkeypatch.setattr(
        pipeline.subprocess,
        "run",
        lambda cmd, **k: commands.append(cmd) or SimpleNamespace(returncode=0),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pipeline",
            "--prompt",
            "进客厅到餐厅",
            "--obstacle-level",
            "low",
            "high",
            "--parallel-rooms",
            "2",
            "--stop-after-stage",
            "4",
            "--out-dir",
            str(tmp_path / "multi"),
        ],
    )
    pipeline.main()
    assert all(cmd[cmd.index("--parallel-rooms") + 1] == "2" for cmd in commands)


def test_stage2_runner_parallel_rooms_merges_room_outputs(tmp_path, monkeypatch):
    from scenesmith.navigation import stage2_runner
    from scenesmith.navigation.corridor_anchor import AnchoredNavPlan
    from scenesmith.navigation.stage2_constraints import (
        PlacedDetourObstacleRecord,
        Stage2NavManifest,
    )

    stage1_dir = tmp_path / "stage1"
    attempt_dir = stage1_dir / "layout_attempt_1"
    attempt_dir.mkdir(parents=True)
    plan = AnchoredNavPlan.model_validate_json(
        (
            Path(__file__).resolve().parents[1]
            / "outputs/nav_stage1/sample_02/anchored_plan.json"
        ).read_text()
    )
    (stage1_dir / "anchored_plan.json").write_text(plan.model_dump_json())
    layout_data = {
        "rooms": [
            {
                "id": "hallway",
                "type": "hallway",
                "prompt": "entry",
                "width": 4.0,
                "depth": 4.0,
            },
            {
                "id": "living_room",
                "type": "living_room",
                "prompt": "living",
                "width": 5.0,
                "depth": 5.0,
            },
        ],
        "placed_rooms": [
            {
                "room_id": "hallway",
                "position": [-4.0, -2.0],
                "width": 4.0,
                "depth": 4.0,
                "walls": [],
            },
            {
                "room_id": "living_room",
                "position": [0.0, -2.5],
                "width": 5.0,
                "depth": 5.0,
                "walls": [],
            },
        ],
        "room_geometries": {
            "hallway": {"wall_thickness": 0.1, "walls": []},
            "living_room": {"wall_thickness": 0.1, "walls": []},
        },
    }
    (attempt_dir / "house_layout.json").write_text(json.dumps(layout_data))

    class FakeHouseLayout:
        @classmethod
        def from_dict(cls, data, house_dir=None):
            return cls(data)

        def __init__(self, data):
            self.data = data

        def to_dict(self, scene_dir=None):
            return self.data

    import scenesmith.agent_utils.house as house_mod

    monkeypatch.setattr(house_mod, "HouseLayout", FakeHouseLayout)

    launched = []

    def fake_subprocess(command, **kwargs):
        rid = command[command.index("--room-id") + 1]
        out_dir = Path(command[command.index("--out-dir") + 1])
        rdir = out_dir / f"room_{rid}"
        rdir.mkdir(parents=True, exist_ok=True)
        launched.append((rid, command[command.index("--num-workers") + 1]))
        manifest = Stage2NavManifest(
            placed_detour_obstacles=[
                PlacedDetourObstacleRecord(
                    id=f"det_{rid}",
                    seg_id=0,
                    room_id=rid,
                    pattern="jog",
                    object_id=f"{rid}_ottoman_0",
                    position_xy=(0.5, 0.5),
                    yaw_deg=90.0,
                )
            ],
            locked_object_ids=[f"{rid}_ottoman_0"],
        )
        (rdir / "stage2_manifest.json").write_text(manifest.model_dump_json())
        (rdir / "scene_state.json").write_text(
            json.dumps({"room_id": rid, "objects": {}})
        )
        (rdir / "placed_objects.json").write_text(
            json.dumps(
                [
                    {
                        "name": f"{rid}_ottoman",
                        "bbox": [[-0.2, -0.2, 0.0], [0.2, 0.2, 0.4]],
                        "pose": [
                            [1, 0, 0, 0.5],
                            [0, 1, 0, 0.5],
                            [0, 0, 1, 0.0],
                            [0, 0, 0, 1],
                        ],
                        "kind": "detour_obstacle",
                    }
                ]
            )
        )
        (rdir / "room_summary.json").write_text(
            json.dumps(
                {
                    "room_id": rid,
                    "seconds": 1.5,
                    "furniture_count": 1,
                    "locked_count": 1,
                }
            )
        )
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(stage2_runner.subprocess, "run", fake_subprocess)
    out = tmp_path / "stage2"
    manifest = stage2_runner.run(stage1_dir, out, kit_library=None, parallel_rooms=2)
    assert dict(launched) == {"hallway": "2", "living_room": "2"}
    assert len(manifest.placed_detour_obstacles) == 2
    assert manifest.locked_object_ids == ["hallway_ottoman_0", "living_room_ottoman_0"]
    assert (out / "stage2_preview.png").is_file()
    merged_state = json.loads((out / "scene_state.json").read_text())
    assert set(merged_state["rooms"]) == {"hallway", "living_room"}
