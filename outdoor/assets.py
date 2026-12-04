"""Poly Haven-only retrieval, bounded downloads, atomic reusable disk cache."""

import fcntl
import hashlib
import json
import re
import time

from pathlib import Path
from urllib.parse import urlparse

import requests

from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def safe_path(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or path == root.resolve():
        raise ValueError(f"Unsafe asset dependency path: {relative}")
    return path


class PolyHaven:
    def __init__(self, root, settings):
        self.root = Path(root)
        self.settings = settings
        self.root.mkdir(parents=True, exist_ok=True)
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "SceneSmithOutdoor/0.1 (Poly Haven assets)"
        self.session.mount(
            "https://",
            HTTPAdapter(
                max_retries=Retry(
                    total=1,
                    backoff_factor=1,
                    status_forcelist=[429, 500, 502, 503, 504],
                )
            ),
        )

    def metadata(self, endpoint, ttl_days=7):
        path = self.root / "metadata" / (endpoint.replace("/", "_") + ".json")
        if path.exists() and time.time() - path.stat().st_mtime < ttl_days * 86400:
            return json.loads(path.read_text())
        try:
            response = self.session.get(
                "https://api.polyhaven.com/" + endpoint, timeout=(15, 60)
            )
            response.raise_for_status()
            result = response.json()
        except requests.RequestException:
            if path.exists():
                print(
                    f"[catalog] Network unavailable; using cached {endpoint}",
                    flush=True,
                )
                return json.loads(path.read_text())
            raise
        write_json(path, result)
        return result

    def catalog(self):
        # Metadata only; no model files are downloaded during search.
        all_assets = self.metadata("assets", self.settings["catalog_ttl_days"])
        return {
            key: value for key, value in all_assets.items() if value.get("type") == 2
        }

    def download(self, target, spec):
        expected = int(spec["size"])
        if target.is_file() and target.stat().st_size == expected:
            return False
        url = spec["url"]
        host = urlparse(url).hostname or ""
        if urlparse(url).scheme != "https" or not (
            host == "polyhaven.com"
            or host.endswith(".polyhaven.com")
            or host == "polyhaven.org"
            or host.endswith(".polyhaven.org")
        ):
            raise ValueError("Download URL is not a Poly Haven HTTPS endpoint")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(target.suffix + ".part")
        try:
            digest = hashlib.md5()
            count = 0
            with self.session.get(url, stream=True, timeout=(15, 90)) as response:
                response.raise_for_status()
                with tmp.open("wb") as output:
                    for chunk in response.iter_content(1024 * 1024):
                        count += len(chunk)
                        if count > expected:
                            raise ValueError(
                                f"Download exceeds declared size: {target.name}"
                            )
                        output.write(chunk)
                        digest.update(chunk)
            if count != expected or (
                spec.get("md5") and digest.hexdigest() != spec["md5"]
            ):
                raise ValueError(f"Incomplete/corrupt asset download: {target.name}")
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
        return True

    def prepare(self, ids):
        ids = sorted(set(ids))
        if len(ids) > self.settings["max_unique_models"]:
            raise ValueError("Too many unique asset models in plan")
        manifests = {}
        total = 0
        resolution = self.settings["resolution"]
        for asset_id in ids:
            if not re.fullmatch(r"[a-zA-Z0-9_-]+", asset_id):
                raise ValueError("Invalid asset id")
            manifest = self.metadata("files/" + asset_id, ttl_days=365)
            try:
                spec = manifest["gltf"][resolution]["gltf"]
            except KeyError:
                raise ValueError(
                    f"{asset_id}: no {resolution} glTF; choose another asset in plan.json"
                ) from None
            size = spec["size"] + sum(
                v["size"] for v in spec.get("include", {}).values()
            )
            if size > self.settings["max_asset_mb"] * 1024**2:
                raise ValueError(
                    f"{asset_id}: {size/1024**2:.1f} MiB exceeds per-model budget"
                )
            total += size
            manifests[asset_id] = spec
        if total > self.settings["max_total_mb"] * 1024**2:
            raise ValueError(
                f"Selected assets total {total/1024**2:.1f} MiB exceeds budget"
            )
        records = {}
        for asset_id, spec in manifests.items():
            folder = self.root / "models" / asset_id / resolution
            folder.mkdir(parents=True, exist_ok=True)
            with (folder / ".lock").open("w") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                main = folder / f"{asset_id}.gltf"
                downloaded = self.download(main, spec)
                for relative, dependency in spec.get("include", {}).items():
                    downloaded |= self.download(safe_path(folder, relative), dependency)
                # Ensure every glTF URI is local and present before importing it.
                document = json.loads(main.read_text())
                for node in document.get("buffers", []) + document.get("images", []):
                    uri = node.get("uri", "")
                    if uri.startswith("data:") or not uri:
                        continue
                    if urlparse(uri).scheme or not safe_path(folder, uri).is_file():
                        raise ValueError(f"Missing/nonlocal glTF dependency: {uri}")
                records[asset_id] = {
                    "path": str(main.resolve()),
                    "source": "Poly Haven",
                    "license": "CC0",
                    "url": f"https://polyhaven.com/a/{asset_id}",
                    "resolution": resolution,
                }
                print(
                    f"[asset] {asset_id}: {'downloaded' if downloaded else 'cache hit'}",
                    flush=True,
                )
        return records
