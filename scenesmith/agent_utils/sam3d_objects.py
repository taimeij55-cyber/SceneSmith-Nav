"""Retrieve prepared SceneSmith SAM3D Objects; reuse SDF, textures and physics."""

import fcntl
import json
import logging
import math
import re
import shutil
import tarfile
import tempfile

from collections import Counter
from pathlib import Path

import numpy as np

from huggingface_hub import hf_hub_download

LOG = logging.getLogger(__name__)
REPO = "nepfaff/scenesmith-sam3d-objects"
REVISION = "af2bc9230ef08d0b4f42f5606fa56aab941805ec"
STOP = set(
    "a an the with and or of in on for to from at by as is this that object model asset modern small large warm neutral simple realistic matching wooden wood metal white black light".split()
)


def tokens(text):
    result = set(re.findall(r"[a-z0-9]+", text.lower())) - STOP
    result |= {word[:-1] for word in result if word.endswith("s") and len(word) > 3}
    for word, canonical in {
        "couch": "sofa",
        "bookshelf": "bookcase",
        "sideboard": "cabinet",
        "cupboard": "cabinet",
        "sconce": "lamp",
        "chandelier": "pendant",
        "tumbler": "glass",
        "artwork": "painting",
        "picture": "painting",
        "cutlery": "utensil",
        "flatware": "utensil",
    }.items():
        if word in result:
            result.add(canonical)
    return result


def inside(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()) or path == root.resolve():
        raise ValueError(f"Unsafe prepared-asset path: {relative}")
    return path


class NoMatchingPreparedAsset(ValueError):
    """The prepared library has no suitable object for this request."""


class Sam3DObjects:
    def __init__(self, settings):
        self.settings = settings
        self.root = Path(settings["cache_dir"]).resolve()
        self.revision = settings.get("revision", REVISION)
        self.root.mkdir(parents=True, exist_ok=True)
        self._rows = None
        self._documents = None
        self._idf = None
        self._selections = {}

    def download(self, filename):
        # HF handles interrupted downloads and per-file locking. No snapshot_download.
        return Path(
            hf_hub_download(
                repo_id=REPO,
                repo_type="dataset",
                revision=self.revision,
                filename=filename,
                local_dir=self.root / "repository",
            )
        )

    @property
    def rows(self):
        if self._rows is None:
            import pyarrow.parquet as pq

            # Read an already downloaded metadata file from the earlier metadata-only probe.
            legacy = self.root / "metadata/metadata.parquet"
            marker = (
                self.root
                / "metadata/.cache/huggingface/download/metadata.parquet.metadata"
            )
            if (
                legacy.is_file()
                and marker.is_file()
                and marker.read_text().splitlines()[0] == self.revision
            ):
                path = legacy
            else:
                path = self.download("metadata.parquet")
            self._rows = pq.read_table(path).to_pylist()
        return self._rows

    def search(
        self, description, category, dimensions=None, top_k=None, exclude_uids=None
    ):
        """Weighted name/description retrieval + size ranking; LLM picks a candidate."""
        excluded = set(exclude_uids or ())
        if self._documents is None:
            self._documents = [
                (
                    tokens(r["name"].replace("_", " ")),
                    tokens(r.get("description") or ""),
                )
                for r in self.rows
            ]
            counts = Counter(
                token for name, desc in self._documents for token in name | desc
            )
            self._idf = {
                key: math.log(1 + len(self.rows) / value)
                for key, value in counts.items()
            }
        query = tokens(description)
        scored = []
        for row, (name, desc) in zip(self.rows, self._documents):
            if row["category"] != category or row["object_uid"] in excluded:
                continue
            overlap = query & (name | desc)
            if not overlap:
                continue
            score = sum(
                self._idf[word] * (3 if word in name else 1) for word in overlap
            )
            extent = np.asarray(row["bbox_max_xyz"]) - np.asarray(row["bbox_min_xyz"])
            if np.min(extent) <= 1e-6:
                continue
            if dimensions and min(dimensions) > 0:
                # Rank actual scale and aspect ratio; do not distort individual axes.
                score -= float(np.abs(np.log(extent / np.asarray(dimensions))).mean())
            scored.append((score, row))
        scored.sort(key=lambda pair: (-pair[0], pair[1]["object_uid"]))
        return [row for _, row in scored[: top_k or self.settings.get("top_k", 16)]]

    def select(
        self,
        description,
        category,
        dimensions,
        vlm_service=None,
        model=None,
        exclude_uids=None,
    ):
        excluded = tuple(sorted(set(exclude_uids or ())))
        key = (description, category, tuple(dimensions or ()), excluded)
        if key in self._selections:
            return self._selections[key]
        candidates = self.search(
            description, category, dimensions, exclude_uids=excluded
        )
        if not candidates:
            raise NoMatchingPreparedAsset(
                f"No SAM3D Objects candidates for {category}: {description}"
            )
        if not self.settings.get("llm_rerank", True):
            self._selections[key] = candidates[0]
            return candidates[0]
        choices = [
            {
                "id": row["object_uid"],
                "name": row["name"],
                "description": row.get("description"),
                "size_m": (
                    np.asarray(row["bbox_max_xyz"]) - np.asarray(row["bbox_min_xyz"])
                )
                .round(3)
                .tolist(),
            }
            for row in candidates
        ]
        text = vlm_service.create_completion(
            model=model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        'Select an existing 3D object matching the request. Return JSON {"object_uid": "id"} '
                        'or {"object_uid": null} if none has the correct functional type. '
                        "Prioritize object type, geometry, size and aspect ratio over color or style. "
                        "Dining chairs, armchairs and office chairs are different; plates, bowls and trays are different. "
                        "A hanging wall light is not a ceiling pendant. Never invent an ID."
                    ),
                },
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "request": description,
                            "category": category,
                            "desired_size_m": dimensions,
                            "candidates": choices,
                        },
                        ensure_ascii=False,
                    ),
                },
            ],
            reasoning_effort="low",
            verbosity="low",
            response_format={"type": "json_object"},
        )
        uid = json.loads(text)["object_uid"]
        for row in candidates:
            if row["object_uid"] == uid:
                self._selections[key] = row
                return row
        if uid is None:
            raise NoMatchingPreparedAsset(
                f"No suitable prepared object selected for: {description}"
            )
        raise ValueError(f"SAM3D selector returned an unknown object UID: {uid}")

    def materialize(self, row):
        """Download one required TAR shard, extract only the selected directory."""
        folder = self.root / "objects" / row["object_uid"]
        marker = folder / ".ready.json"
        lock_dir = self.root / "locks"
        lock_dir.mkdir(exist_ok=True)
        with (lock_dir / (row["object_uid"] + ".lock")).open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if (
                marker.is_file()
                and json.loads(marker.read_text()).get("revision") == self.revision
            ):
                LOG.info("SAM3D Objects cache hit: %s", row["object_uid"])
                return folder
            LOG.info(
                "SAM3D Objects needs %s in %s (downloads the shard once)",
                row["object_uid"],
                row["shard"],
            )
            archive = self.download(row["shard"])
            folder.parent.mkdir(exist_ok=True)
            prefix = row["object_dir"].rstrip("/") + "/"
            with tempfile.TemporaryDirectory(dir=folder.parent) as temporary:
                staging = Path(temporary)
                with tarfile.open(archive, "r:") as tar:
                    for member in tar:
                        member_name = member.name.removeprefix("./")
                        if not member_name.startswith(prefix):
                            continue
                        relative = member_name[len(prefix) :]
                        if not relative:
                            continue
                        target = inside(staging, relative)
                        if member.isdir():
                            target.mkdir(parents=True, exist_ok=True)
                        elif member.isfile():
                            target.parent.mkdir(parents=True, exist_ok=True)
                            with (
                                tar.extractfile(member) as source,
                                target.open("wb") as output,
                            ):
                                shutil.copyfileobj(source, output)
                        else:
                            raise ValueError(
                                "Prepared assets must contain regular files/directories"
                            )
                sdf = inside(
                    staging, str(Path(row["sdf_path"]).relative_to(row["object_dir"]))
                )
                visual = inside(
                    staging,
                    str(Path(row["visual_mesh_path"]).relative_to(row["object_dir"])),
                )
                if not sdf.is_file() or not visual.is_file():
                    raise ValueError(f"Incomplete prepared object: {row['object_uid']}")
                (staging / ".ready.json").write_text(
                    json.dumps(
                        {"revision": self.revision, "object_uid": row["object_uid"]}
                    )
                )
                if folder.exists():
                    shutil.rmtree(folder)
                staging.rename(folder)
                staging.mkdir()
            return folder

    def copy_to(self, row, destination, dimensions=None):
        """Copy complete dependencies; resize SDF only in the run, never in cache."""
        from scenesmith.agent_utils.sdf_generator import rescale_sdf

        folder = self.materialize(row)
        destination = Path(destination)
        shutil.copytree(folder, destination, dirs_exist_ok=True)
        sdf = inside(
            destination, str(Path(row["sdf_path"]).relative_to(row["object_dir"]))
        )
        visual = inside(
            destination,
            str(Path(row["visual_mesh_path"]).relative_to(row["object_dir"])),
        )
        lower = np.asarray(row["bbox_min_xyz"], dtype=float)
        upper = np.asarray(row["bbox_max_xyz"], dtype=float)
        scale = 1.0
        if dimensions and min(dimensions) > 0 and self.settings.get("resize", True):
            scale = float(np.median(np.asarray(dimensions) / (upper - lower)))
            if abs(scale - 1) > 0.01:
                rescale_sdf(sdf_path=sdf, scale_factor=scale)
            else:
                scale = 1.0
        (destination / "retrieval.json").write_text(
            json.dumps(
                {
                    "repo": REPO,
                    "revision": self.revision,
                    "object_uid": row["object_uid"],
                    "description": row.get("description"),
                    "scale": scale,
                },
                indent=2,
            )
        )
        return sdf, visual, lower * scale, upper * scale, scale
