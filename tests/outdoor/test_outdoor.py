import json

import pytest

from outdoor.assets import PolyHaven, safe_path
from outdoor.planning import Plan, validate_plan


SETTINGS = {
    "assets": {
        "max_unique_models": 3,
        "resolution": "1k",
        "max_asset_mb": 1,
        "max_total_mb": 2,
        "catalog_ttl_days": 7,
    },
    "limits": {"max_objects": 10, "max_extent_m": 30},
}


def plan():
    return Plan.model_validate(
        {
            "title": "test",
            "size": [20, 20],
            "paths": [{"name": "main", "points": [[0, -10], [0, 10]], "width": 2}],
            "objects": [
                {
                    "name": "bench",
                    "asset_id": "bench",
                    "position": [4, 0],
                    "height": 1,
                    "yaw_degrees": 0,
                }
            ],
            "notes": [],
        }
    )


def test_plan_rejects_unknown_assets_and_disconnected_routes():
    with pytest.raises(ValueError, match="Unknown asset"):
        validate_plan(plan(), {}, SETTINGS)
    p = plan()
    p.paths.append(type(p.paths[0])(name="isolated", points=[(5, 2), (5, 6)], width=1))
    with pytest.raises(ValueError, match="connected"):
        validate_plan(p, {"bench": {}}, SETTINGS)
    validate_plan(plan(), {"bench": {}}, SETTINGS)


def test_prepared_cache_needs_no_download_and_rejects_escape(tmp_path, monkeypatch):
    provider = PolyHaven(tmp_path / "outdoor", SETTINGS["assets"])
    folder = provider.root / "models/bench/1k"
    folder.mkdir(parents=True)
    main = json.dumps({"buffers": [{"uri": "bench.bin"}]}).encode()
    (folder / "bench.gltf").write_bytes(main)
    (folder / "bench.bin").write_bytes(b"abc")
    spec = {
        "size": len(main),
        "url": "https://dl.polyhaven.org/bench.gltf",
        "include": {
            "bench.bin": {"size": 3, "url": "https://dl.polyhaven.org/bench.bin"}
        },
    }
    monkeypatch.setattr(
        provider, "metadata", lambda *a, **kw: {"gltf": {"1k": {"gltf": spec}}}
    )

    def no_network(*a, **kw):
        raise AssertionError("A complete cache must not download files")

    monkeypatch.setattr(provider.session, "get", no_network)
    records = provider.prepare(["bench", "bench"])
    assert len(records) == 1
    assert records["bench"]["path"] == str(folder / "bench.gltf")
    with pytest.raises(ValueError, match="Unsafe"):
        safe_path(folder, "../../../../indoor/asset.bin")


def test_budget_rejected_before_download(tmp_path, monkeypatch):
    provider = PolyHaven(tmp_path, SETTINGS["assets"])
    monkeypatch.setattr(
        provider,
        "metadata",
        lambda *a, **kw: {
            "gltf": {
                "1k": {
                    "gltf": {
                        "size": 2 * 1024**2,
                        "url": "https://dl.polyhaven.org/large",
                    }
                }
            }
        },
    )
    with pytest.raises(ValueError, match="budget"):
        provider.prepare(["large"])
