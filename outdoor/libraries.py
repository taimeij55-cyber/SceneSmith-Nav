"""Outdoor-only multi-source search and cache. No indoor retrieval dependencies."""

import fcntl
import fnmatch
import hashlib
import json
import re
import shutil
import tempfile
import zipfile

from pathlib import Path

import requests

from outdoor.assets import PolyHaven, safe_path, write_json

PROJECT = Path(__file__).resolve().parents[1]
PACKS = {
    "roads": {
        "page": "https://kenney.nl/assets/city-kit-roads",
        "url": "https://kenney.nl/media/pages/assets/city-kit-roads/74288c9459-1791628607/kenney_city-kit-roads.zip",
        "models": {
            "road-straight": ["road-straight"],
            "road-crossroad": ["road-crossroad", "road-intersection"],
            "traffic-light": ["traffic-light*", "trafficlight*"],
            "sign-stop": ["sign-stop*"],
            "barrier": ["barrier*"],
            "cone": ["cone*", "construction-cone*"],
            "dumpster": ["dumpster*"],
        },
    },
    "suburban": {
        "page": "https://kenney.nl/assets/city-kit-suburban",
        "url": "https://kenney.nl/media/pages/assets/city-kit-suburban/2c871b7af2-1745479373/kenney_city-kit-suburban_20.zip",
        "models": {"house": ["building*", "house*"]},
    },
    "commercial": {
        "page": "https://kenney.nl/assets/city-kit-commercial",
        "url": "https://kenney.nl/media/pages/assets/city-kit-commercial/a742d900eb-1753115042/kenney_city-kit-commercial_2.1.zip",
        "models": {"building": ["building*", "skyscraper*"]},
    },
    "cars": {
        "page": "https://kenney.nl/assets/car-kit",
        "url": "https://kenney.nl/media/pages/assets/car-kit/1a312ec241-1775131960/kenney_car-kit.zip",
        "models": {
            "sedan": ["sedan"],
            "hatchback": ["hatchback*"],
            "suv": ["suv*"],
            "truck": ["truck*"],
            "van": ["van*"],
        },
    },
}
QUATERNIUS_PAGES = {
    "buildings": "https://quaternius.com/packs/ultimatetexturedbuildings.html",
    "streets": "https://quaternius.com/packs/modularstreets.html",
}


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


class LibraryAssets:
    def __init__(self, root, settings):
        self.root = Path(root)
        self.settings = settings
        self.enabled = settings.get("sources", ["polyhaven", "kenney", "quaternius"])
        unknown = set(self.enabled) - {"polyhaven", "kenney", "quaternius"}
        if unknown:
            raise ValueError(f"Unknown outdoor asset sources: {sorted(unknown)}")
        self.polyhaven = PolyHaven(self.root / "polyhaven", settings)
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "SceneSmithOutdoor/0.2"
        self.entries = self.static_catalog()
        self.downloaded_bytes = 0

    def static_catalog(self):
        entries = {}
        if "kenney" in self.enabled:
            for pack, spec in PACKS.items():
                for model, patterns in spec["models"].items():
                    entries[f"kenney:{pack}:{model}"] = {
                        "name": f"Kenney {pack}: {model} (low-poly, pack selector)",
                        "source": "kenney",
                        "pack": pack,
                        "patterns": patterns,
                    }
                index = self.root / "kenney" / pack / "index.json"
                if index.is_file():
                    for relative in json.loads(index.read_text())["models"]:
                        entries[f"kenney:{pack}:file:{relative}"] = {
                            "name": f"Kenney {pack}: {Path(relative).stem}",
                            "source": "kenney",
                            "pack": pack,
                            "relative": relative,
                        }
        if "quaternius" in self.enabled:
            registry = json.loads(
                (PROJECT / "configurations/outdoor/quaternius_catalog.json").read_text()
            )
            for pack, models in registry.items():
                for model in models:
                    entries[
                        f"quaternius:{pack}:{slug(Path(model['filename']).stem)}"
                    ] = {
                        **model,
                        "name": f"Quaternius {pack}: {Path(model['filename']).stem}",
                        "source": "quaternius",
                        "pack": pack,
                    }
        return entries

    def catalog(self):
        entries = dict(self.entries)
        if "polyhaven" in self.enabled:
            entries.update(self.polyhaven.catalog())
        return entries

    def fetch(self, url, target):
        """One bounded streaming request, atomic cache write; no retry loop."""
        if target.is_file():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(target.suffix + ".part")
        limit = self.settings.get("max_pack_mb", 200) * 1024**2
        count = 0
        try:
            with self.session.get(url, stream=True, timeout=(15, 90)) as response:
                response.raise_for_status()
                if "text/html" in response.headers.get("Content-Type", ""):
                    raise ValueError(
                        "Download returned a web page instead of a model/archive"
                    )
                with temp.open("wb") as output:
                    for chunk in response.iter_content(1024**2):
                        count += len(chunk)
                        if (
                            count > limit
                            or self.downloaded_bytes + count
                            > self.settings["max_total_mb"] * 1024**2
                        ):
                            raise ValueError("Outdoor download budget exceeded")
                        output.write(chunk)
                expected = response.headers.get("Content-Length")
                if not count or (expected and count != int(expected)):
                    raise ValueError("Incomplete asset download")
            temp.replace(target)
            self.downloaded_bytes += count
        finally:
            temp.unlink(missing_ok=True)

    def pack_folder(self, pack):
        if pack not in PACKS:
            raise ValueError(f"Unknown Kenney pack: {pack}")
        return self.root / "kenney" / pack

    def install_pack(self, pack, archive):
        """Import an official ZIP without touching indoor files or external paths."""
        folder = self.pack_folder(pack)
        folder.mkdir(parents=True, exist_ok=True)
        if (
            Path(archive).stat().st_size
            > self.settings.get("max_pack_mb", 200) * 1024**2
        ):
            raise ValueError("ZIP exceeds max_pack_mb")
        with (folder / ".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self._extract_pack(pack, archive)
        self.entries = self.static_catalog()

    def _extract_pack(self, pack, archive):
        folder = self.pack_folder(pack)
        # Retain dependency layout, including textures; use one preferred interchange format.
        with zipfile.ZipFile(archive) as zipped:
            members = zipped.infolist()
            if (
                sum(item.file_size for item in members)
                > self.settings.get("max_unpacked_mb", 1000) * 1024**2
            ):
                raise ValueError("Pack uncompressed size exceeds configured budget")
            with tempfile.TemporaryDirectory(dir=folder) as temp:
                staging = Path(temp)
                for member in members:
                    relative = member.filename.replace("\\", "/")
                    destination = safe_path(staging, relative)
                    if (member.external_attr >> 16) & 0o170000 == 0o120000:
                        raise ValueError("Symlinks are not supported in asset packs")
                    if member.is_dir():
                        destination.mkdir(parents=True, exist_ok=True)
                    else:
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        with (
                            zipped.open(member) as source,
                            destination.open("wb") as output,
                        ):
                            shutil.copyfileobj(source, output)
                models = []
                for extension in (".glb", ".gltf", ".fbx", ".obj", ".blend"):
                    models = sorted(
                        p for p in staging.rglob("*") if p.suffix.lower() == extension
                    )
                    if models:
                        break
                if not models:
                    raise ValueError("No supported models found in the ZIP")
                relative_models = [str(p.relative_to(staging)) for p in models]
                # Commit only once extraction has succeeded. Models are all under outdoor cache.
                content = folder / "content"
                if content.exists():
                    shutil.rmtree(content)
                staging.rename(content)
                staging.mkdir()  # TemporaryDirectory owns and cleans this empty path.
                write_json(
                    folder / "index.json",
                    {
                        "models": relative_models,
                        "source_url": PACKS[pack]["page"],
                        "archive_sha256": hashlib.sha256(
                            Path(archive).read_bytes()
                        ).hexdigest(),
                    },
                )
        print(f"[kenney] {pack}: indexed {len(relative_models)} models", flush=True)

    def ensure_pack(self, pack):
        folder = self.pack_folder(pack)
        folder.mkdir(parents=True, exist_ok=True)
        with (folder / ".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not (folder / "index.json").is_file():
                archive = folder / "pack.zip"
                try:
                    self.fetch(PACKS[pack]["url"], archive)
                except (requests.RequestException, ValueError) as error:
                    raise RuntimeError(
                        f"Kenney {pack} download unavailable ({error}). Download the official ZIP from "
                        f"{PACKS[pack]['page']}, then import it once: "
                        f".venv/bin/python -m outdoor.library import kenney {pack} /path/to/pack.zip"
                    ) from None
                self._extract_pack(pack, archive)
            return folder

    def kenney_record(self, asset_id, entry):
        folder = self.ensure_pack(entry["pack"])
        models = json.loads((folder / "index.json").read_text())["models"]
        if "relative" in entry:
            selected = entry["relative"]
            if selected not in models:
                raise ValueError(f"Model no longer in pack: {asset_id}")
        else:
            selected = None
            for pattern in entry["patterns"]:
                matches = [
                    p for p in models if fnmatch.fnmatch(Path(p).stem.lower(), pattern)
                ]
                if matches:
                    selected = sorted(matches)[0]
                    break
            if not selected:
                raise ValueError(
                    f"{asset_id}: no matching file. List actual pack models with python -m outdoor.library list --source kenney"
                )
        path = safe_path(folder / "content", selected)
        if not path.is_file():
            raise FileNotFoundError(path)
        print(f"[asset] {asset_id}: {selected} (cached pack)", flush=True)
        return {
            "path": str(path.resolve()),
            "source": "Kenney",
            "license": "CC0",
            "url": PACKS[entry["pack"]]["page"],
            "selected_file": selected,
        }

    def quaternius_record(self, asset_id, entry):
        folder = self.root / "quaternius" / entry["pack"]
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / entry["filename"]
        with (folder / ".lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            cached = path.is_file()
            self.fetch(
                "https://drive.google.com/uc?export=download&id=" + entry["file_id"],
                path,
            )
        print(
            f"[asset] {asset_id}: {'cache hit' if cached else 'downloaded'}", flush=True
        )
        return {
            "path": str(path.resolve()),
            "source": "Quaternius",
            "license": "CC0",
            "url": QUATERNIUS_PAGES[entry["pack"]],
            "file_id": entry["file_id"],
        }

    def prepare(self, ids):
        ids = sorted(set(ids))
        if len(ids) > self.settings["max_unique_models"]:
            raise ValueError("Too many unique outdoor models")
        # Re-read local indices on resume; exact file IDs stay stable within cached packs.
        self.entries = self.static_catalog()
        records, poly_ids = {}, []
        for asset_id in ids:
            if asset_id.startswith(("kenney:", "quaternius:")):
                if asset_id not in self.entries:
                    raise ValueError(f"Unknown outdoor library ID: {asset_id}")
                source = self.entries[asset_id]["source"]
                method = (
                    self.kenney_record if source == "kenney" else self.quaternius_record
                )
                records[asset_id] = method(asset_id, self.entries[asset_id])
            else:
                if "polyhaven" not in self.enabled:
                    raise ValueError(f"Poly Haven is disabled: {asset_id}")
                poly_ids.append(asset_id)
        remaining = dict(self.settings)
        remaining["max_total_mb"] -= self.downloaded_bytes / 1024**2
        self.polyhaven.settings = remaining
        records.update(self.polyhaven.prepare(poly_ids))
        return records
