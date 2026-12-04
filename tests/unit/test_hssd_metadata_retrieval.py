"""Exercise real local retrieval without CLIP or a network connection."""

import json

from unittest.mock import patch

import numpy as np
import pytest
import trimesh
import yaml

from scenesmith.agent_utils.hssd_retrieval.config import HssdConfig
from scenesmith.agent_utils.hssd_retrieval.retrieval import HssdRetriever
from scenesmith.agent_utils.hssd_retrieval_server.server_app import HssdRetrievalApp


@pytest.fixture
def data(tmp_path):
    models = tmp_path / "models"
    index = tmp_path / "index"
    index.mkdir()
    metadata = {}
    ids = ["aaa", "bbb", "ccc"]
    for mesh_id, category, size in zip(ids, ["chair", "chair", "table"], [1, 2, 3]):
        path = models / "objects" / mesh_id[0] / f"{mesh_id}.glb"
        path.parent.mkdir(parents=True, exist_ok=True)
        trimesh.creation.box(extents=[size] * 3).export(path)
        metadata.setdefault(f"{category}.n.01", []).append(
            {"id": mesh_id, "name": category, "up": "", "front": ""}
        )
    (index / "hssd_wnsynsetkey_index.json").write_text(json.dumps(metadata))
    (index / "clip_hssd_embeddings_index.yaml").write_text(yaml.safe_dump(ids))
    (index / "object_categories.json").write_text(
        json.dumps({"large_objects": list(metadata), "wall_objects": []})
    )
    np.save(index / "clip_hssd_embeddings.npy", np.zeros((3, 1024)))
    return models, index


def test_metadata_matches_category_and_ranks_size_without_clip(data):
    models, index = data
    config = HssdConfig(models, index, retrieval_backend="metadata")
    with patch(
        "scenesmith.agent_utils.hssd_retrieval.retrieval.get_top_k_similar_meshes"
    ) as clip:
        retriever = HssdRetriever(config)
        results = retriever.retrieve_multiple(
            "two chairs", "FURNITURE", np.array([2.0, 2.0, 2.0])
        )
        assert [r.mesh_id for r in results] == ["bbb", "aaa"]
        assert retriever.retrieve_multiple("table", "FURNITURE")[0].mesh_id == "ccc"
        assert retriever.retrieve_multiple("unicorn", "FURNITURE") == []
        assert retriever.retrieve_multiple("table", "WALL_MOUNTED") == []
        clip.assert_not_called()


def test_original_clip_backend_remains_default(data):
    config = HssdConfig(*data)
    assert config.retrieval_backend == "clip"
    with patch(
        "scenesmith.agent_utils.hssd_retrieval.retrieval.get_top_k_similar_meshes",
        return_value=[],
    ) as clip:
        assert HssdRetriever(config).retrieve_multiple("chair", "FURNITURE") == []
        clip.assert_called_once()


def test_server_passes_metadata_backend_to_retriever(data):
    models, index = data
    app = HssdRetrievalApp(
        hssd_data_path=str(models),
        hssd_preprocessed_path=str(index),
        retrieval_backend="metadata",
    )
    assert app._get_retriever().config.retrieval_backend == "metadata"
    assert app._get_retriever().retrieve_multiple("chair", "FURNITURE")


def test_invalid_backend_fails_early(data):
    with pytest.raises(ValueError, match="Unknown HSSD retrieval backend"):
        HssdConfig(*data, retrieval_backend="typo")


def test_specific_category_wins_over_generic_words():
    from types import SimpleNamespace

    from scenesmith.agent_utils.hssd_retrieval.metadata_similarity import (
        get_metadata_candidates,
    )

    categories = {
        "table.n.02": "table",
        "coffee_table.n.01": "coffee",
        "floor_lamp.n.01": "lamp",
        "swivel_chair.n.01": "office",
    }
    data = SimpleNamespace(
        object_categories={"large_objects": list(categories)},
        metadata_by_wordnet={
            k: [SimpleNamespace(mesh_id=v, name=v)] for k, v in categories.items()
        },
    )
    for query, expected in [
        ("wooden coffee table", "coffee"),
        ("office chair", "office"),
        ("floor lamp", "lamp"),
    ]:
        found = get_metadata_candidates(query, data, "large_objects", 5)
        assert [item[0] for item in found] == [expected]


def test_server_stop_releases_thread_and_port(data, monkeypatch):
    import socket

    from scenesmith.agent_utils.hssd_retrieval_server.server_manager import (
        HssdRetrievalServer,
    )

    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    models, index = data
    server = HssdRetrievalServer(
        port=port,
        hssd_data_path=str(models),
        hssd_preprocessed_path=str(index),
        retrieval_backend="metadata",
    )
    server.start()
    worker = server._server_thread
    try:
        server.wait_until_ready(timeout_s=5)
        assert worker.is_alive()
    finally:
        server.stop()
    assert not worker.is_alive()
    assert server._http_server is None
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", port)) != 0


def test_missing_mesh_is_filtered_before_top_k(data):
    models, index = data
    # The first lexical candidate is missing; top-K must still find the second.
    (models / "objects/a/aaa.glb").unlink()
    retriever = HssdRetriever(
        HssdConfig(models, index, use_top_k=1, retrieval_backend="metadata")
    )
    results = retriever.retrieve_multiple("chair", "FURNITURE")
    assert [result.mesh_id for result in results] == ["bbb"]
    assert retriever.preprocessed_data.get_metadata("aaa") is None
