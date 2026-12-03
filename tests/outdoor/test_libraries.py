import json
import zipfile

import pytest

from outdoor.libraries import LibraryAssets


SETTINGS = {
    "sources": ["kenney", "quaternius"],
    "resolution": "1k",
    "max_unique_models": 6,
    "max_asset_mb": 150,
    "max_pack_mb": 200,
    "max_total_mb": 400,
    "catalog_ttl_days": 7,
}


def test_offline_catalog_contains_all_sources_without_downloading(
    tmp_path, monkeypatch
):
    library = LibraryAssets(tmp_path / "outdoor", SETTINGS)
    monkeypatch.setattr(library.session, "get", lambda *a, **kw: pytest.fail("network"))
    catalog = library.catalog()
    assert "kenney:cars:sedan" in catalog
    assert "quaternius:streets:sign-stop" in catalog
    assert not (tmp_path / "outdoor/kenney").exists()


def test_pack_import_indexes_models_preserves_textures_and_reuses_cache(
    tmp_path, monkeypatch
):
    archive = tmp_path / "cars.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("Models/GLB/sedan.glb", b"glTF")
        zipped.writestr("Models/GLB/hatchback-sports.glb", b"glTF")
        zipped.writestr("Models/OBJ/sedan.obj", "v 0 0 0")
        zipped.writestr("Textures/colormap.png", b"test texture")
    library = LibraryAssets(tmp_path / "outdoor", SETTINGS)
    library.install_pack("cars", archive)
    monkeypatch.setattr(library.session, "get", lambda *a, **kw: pytest.fail("network"))
    result = library.prepare(["kenney:cars:sedan", "kenney:cars:sedan"])
    assert len(result) == 1
    assert result["kenney:cars:sedan"]["selected_file"] == "Models/GLB/sedan.glb"
    assert (library.root / "kenney/cars/content/Textures/colormap.png").is_file()
    assert "kenney:cars:file:Models/GLB/sedan.glb" in library.catalog()
    assert (
        len(json.loads((library.root / "kenney/cars/index.json").read_text())["models"])
        == 2
    )


def test_pack_auto_download_only_selected_pack(tmp_path, monkeypatch):
    library = LibraryAssets(tmp_path / "outdoor", SETTINGS)
    downloads = []

    def fetch(url, target):
        downloads.append(url)
        with zipfile.ZipFile(target, "w") as zipped:
            zipped.writestr("sedan.glb", b"glTF")

    monkeypatch.setattr(library, "fetch", fetch)
    library.prepare(["kenney:cars:sedan"])
    library.prepare(["kenney:cars:sedan"])
    assert len(downloads) == 1
    assert not (library.root / "kenney/roads").exists()


def test_quaternius_cached_model_needs_no_network(tmp_path, monkeypatch):
    library = LibraryAssets(tmp_path / "outdoor", SETTINGS)
    folder = library.root / "quaternius/streets"
    folder.mkdir(parents=True)
    (folder / "Sign_Stop.blend").write_bytes(b"BLENDER")
    monkeypatch.setattr(library.session, "get", lambda *a, **kw: pytest.fail("network"))
    record = library.prepare(["quaternius:streets:sign-stop"])
    assert record["quaternius:streets:sign-stop"]["source"] == "Quaternius"


def test_pack_cannot_write_outside_outdoor_cache(tmp_path):
    archive = tmp_path / "escape.zip"
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("../../indoor/model.glb", b"glTF")
    library = LibraryAssets(tmp_path / "outdoor", SETTINGS)
    with pytest.raises(ValueError, match="Unsafe"):
        library.install_pack("cars", archive)
    assert not (tmp_path / "indoor").exists()
