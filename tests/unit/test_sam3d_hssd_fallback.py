"""Prepared assets remain primary; only semantic misses use the local HSSD library."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from omegaconf import OmegaConf

from scenesmith.agent_utils.asset_manager import (
    AssetGenerationRequest,
    AssetGenerationResult,
    AssetManager,
    FailedAsset,
)
from scenesmith.agent_utils.room import ObjectType
from scenesmith.agent_utils.sam3d_objects import NoMatchingPreparedAsset, Sam3DObjects


def pick(outcome):
    if isinstance(outcome, Exception):
        raise outcome
    return outcome


def manager_for(tmp_path, outcomes, enabled=True):
    manager = AssetManager.__new__(AssetManager)
    manager.cfg = OmegaConf.create({"openai": {"model": "test"}})
    manager.vlm_service = MagicMock()
    manager.sam3d_objects = SimpleNamespace(
        settings={
            "parallel_workers": 4,
            "fallback_source": "hssd" if enabled else None,
        },
        search=MagicMock(),
        select=MagicMock(
            side_effect=lambda description, *args, **kwargs: pick(
                outcomes[int(description.split()[-1])]
            )
        ),
        copy_to=MagicMock(return_value=("sdf", "gltf", [0] * 3, [1] * 3, 1)),
    )
    manager._create_asset_paths = MagicMock(
        return_value=[
            SimpleNamespace(sdf_dir=tmp_path / str(i), image_path=None)
            for i in range(len(outcomes))
        ]
    )
    manager._create_scene_object = MagicMock(return_value="sam_object")
    manager._retrieve_hssd_assets = MagicMock(
        return_value=AssetGenerationResult(
            successful_assets=["hssd_object"], failed_assets=[]
        )
    )
    return manager


def request_for(count):
    return AssetGenerationRequest(
        object_descriptions=[f"object {i}" for i in range(count)],
        short_names=[f"short_{i}" for i in range(count)],
        desired_dimensions=[[1, 2, 3]] * count,
        object_type=ObjectType.FURNITURE,
        style_context="modern",
        scene_id="scene-test",
    )


def test_parallel_mixed_batch_preserves_order_and_request_context(tmp_path):
    manager = manager_for(
        tmp_path, [{"object_uid": "good"}, NoMatchingPreparedAsset("missing")]
    )
    result = manager._retrieve_sam3d_objects(request_for(2))
    assert result.successful_assets == ["sam_object", "hssd_object"]
    assert not result.failed_assets
    fallback = manager._retrieve_hssd_assets.call_args.args[0]
    assert fallback.object_descriptions == ["object 1"]
    assert fallback.short_names == ["short_1"]
    assert fallback.desired_dimensions == [[1, 2, 3]]
    assert fallback.style_context == "modern" and fallback.scene_id == "scene-test"
    manager.sam3d_objects.copy_to.assert_called_once()


@pytest.mark.parametrize(
    "error", [RuntimeError("API timeout"), ValueError("invalid JSON")]
)
def test_api_and_invalid_response_errors_do_not_change_source(tmp_path, error):
    manager = manager_for(tmp_path, [error])
    result = manager._retrieve_sam3d_objects(request_for(1))
    assert len(result.failed_assets) == 1
    manager._retrieve_hssd_assets.assert_not_called()


def test_both_libraries_miss_preserves_original_failure_index(tmp_path):
    manager = manager_for(
        tmp_path, [{"object_uid": "good"}, NoMatchingPreparedAsset("no match")]
    )
    manager._retrieve_hssd_assets.return_value = AssetGenerationResult(
        successful_assets=[], failed_assets=[FailedAsset(0, "object 1", "HSSD missing")]
    )
    result = manager._retrieve_sam3d_objects(request_for(2))
    assert result.failed_assets[0].index == 1
    assert "SAM3D:" in result.failed_assets[0].error_message
    assert "HSSD missing" in result.failed_assets[0].error_message


def test_fallback_can_be_disabled(tmp_path):
    manager = manager_for(
        tmp_path, [NoMatchingPreparedAsset("no match")], enabled=False
    )
    assert manager._retrieve_sam3d_objects(request_for(1)).failed_assets
    manager._retrieve_hssd_assets.assert_not_called()


def test_selector_null_is_a_semantic_miss_but_invalid_id_is_not(tmp_path):
    library = Sam3DObjects({"cache_dir": str(tmp_path)})
    library.search = MagicMock(
        return_value=[
            {
                "object_uid": "chair",
                "name": "chair",
                "bbox_min_xyz": [0] * 3,
                "bbox_max_xyz": [1] * 3,
            }
        ]
    )
    service = MagicMock()
    service.create_completion.return_value = '{"object_uid": null}'
    with pytest.raises(NoMatchingPreparedAsset):
        library.select("chair", "furniture", [1] * 3, service, "test")
    service.create_completion.return_value = '{"object_uid": "invented"}'
    with pytest.raises(ValueError) as error:
        library.select("chair", "furniture", [1] * 3, service, "test")
    assert not isinstance(error.value, NoMatchingPreparedAsset)


def test_hssd_server_starts_for_fallback_only(monkeypatch):
    import scenesmith.experiments.indoor_scene_generation as module

    experiment = module.IndoorSceneGenerationExperiment.__new__(
        module.IndoorSceneGenerationExperiment
    )
    agent = {
        "asset_manager": {
            "general_asset_source": "sam3d_objects",
            "sam3d_objects": {"fallback_source": "hssd"},
            "hssd": {
                "data_path": "models",
                "preprocessed_path": "full_index",
                "use_top_k": 5,
                "retrieval_backend": "metadata",
            },
        }
    }
    for name in (
        "geometry_server",
        "hssd_server",
        "articulated_server",
        "materials_server",
    ):
        setattr(experiment, name, None)
    experiment.cfg = OmegaConf.create(
        {
            **{
                name: agent
                for name in (
                    "furniture_agent",
                    "wall_agent",
                    "ceiling_agent",
                    "manipuland_agent",
                )
            },
            "experiment": {
                "hssd_retrieval_server": {"host": "127.0.0.1", "port": 7006}
            },
        }
    )
    server = MagicMock()
    monkeypatch.setattr(module, "HssdRetrievalServer", server)
    monkeypatch.setattr(module, "_get_retrieval_gpu_device", lambda: None)
    experiment._start_hssd_server()
    assert server.call_args.kwargs["hssd_preprocessed_path"] == "full_index"
    server.return_value.start.assert_called_once()
    server.return_value.wait_until_ready.assert_called_once()
