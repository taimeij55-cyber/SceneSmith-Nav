"""Download a deterministic table/chair subset and its matching retrieval index.

Run with .venv/bin/python scripts/prepare_hssd_navigation.py. Requires HSSD
license acceptance and HF login. Resume by rerunning the same command.
The original full index and any already-downloaded meshes are preserved.
"""

import argparse
import json
import os
import random
import time

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import yaml

# Use standard HTTP downloads; Xet TLS is unreliable on this machine.
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")

from huggingface_hub import HfApi, hf_hub_download

REVISION = "208ea6bc22d863bbc1cbaef1829b3e646600dfb6"

PROFILES = {
    "navigation": ("chair.n.01", "dining_table.n.01", "table.n.02"),
    "indoor": (
        "chair.n.01",
        "dining_table.n.01",
        "table.n.02",
        "sofa.n.01",
        "armchair.n.01",
        "coffee_table.n.01",
        "end_table.n.01",
        "bookcase.n.01",
        "cabinet.n.01",
        "desk.n.01",
        "swivel_chair.n.01",
        "potted_plant.n.01",
        "floor_lamp.n.01",
        "tv_stand.n.01",
        "double_bed.n.01",
        "nightstand.n.01",
        "chest_of_drawers.n.01",
        "television_receiver.n.01",
    ),
}


def with_retries(operation):
    for attempt in range(5):
        try:
            return operation()
        except Exception as error:
            print(
                f"Download attempt {attempt + 1} failed: {type(error).__name__}",
                flush=True,
            )
            if attempt == 4:
                raise
            time.sleep(2 * (attempt + 1))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=PROFILES, default="navigation")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    source = root / "data/preprocessed"
    destination = root / f"data/preprocessed_{args.profile}"
    metadata = json.loads((source / "hssd_wnsynsetkey_index.json").read_text())
    embedding_ids = yaml.safe_load(
        (source / "clip_hssd_embeddings_index.yaml").read_text()
    )
    embeddings = np.load(source / "clip_hssd_embeddings.npy")
    available = set(embedding_ids)
    info = with_retries(
        lambda: HfApi().dataset_info(
            "hssd/hssd-models", revision=REVISION, token=True, files_metadata=True
        )
    )
    sizes = {f.rfilename: f.size or 0 for f in info.siblings}
    selected = set()
    rng = random.Random(2026)
    category_counts = {}
    for category in PROFILES[args.profile]:
        entries = [m for m in metadata[category] if m["id"] in available]
        # Exclude exceptionally large meshes for the initial workflow check.
        entries = [
            m
            for m in entries
            if 0 < sizes.get(f'objects/{m["id"][0]}/{m["id"]}.glb', 0) < 20 * 1024**2
        ]
        if args.profile == "indoor":
            entries = [
                m
                for m in entries
                if not any(
                    word in m.get("name", "").lower()
                    for word in ("outdoor", "garden", "patio", "poolside")
                )
            ]
        rng.shuffle(entries)
        chosen = entries[:8]
        if len(chosen) < 5:
            raise RuntimeError(f"Too few candidates for {category}")
        selected.update(m["id"] for m in chosen)
        category_counts[category] = len(chosen)
        print(category, len(chosen), flush=True)

    ids = [i for i in embedding_ids if i in selected]
    filenames = [f"objects/{i[0]}/{i}.glb" for i in ids]
    print(
        f"Downloading {len(ids)} meshes, {sum(sizes[f] for f in filenames) / 1024**2:.1f} MiB",
        flush=True,
    )

    def download(filename):
        with_retries(
            lambda: hf_hub_download(
                "hssd/hssd-models",
                filename,
                repo_type="dataset",
                revision=REVISION,
                token=True,
                local_dir=root / "data/hssd-models",
            )
        )
        print("Ready:", filename, flush=True)

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(download, filenames))
    for filename in ("LICENSE", "README.md"):
        if filename in sizes:
            download(filename)

    destination.mkdir(exist_ok=True)
    indices = [j for j, i in enumerate(embedding_ids) if i in selected]
    np.save(destination / "clip_hssd_embeddings.npy", embeddings[indices])
    (destination / "clip_hssd_embeddings_index.yaml").write_text(yaml.safe_dump(ids))
    reduced = {
        k: [m for m in entries if m["id"] in selected]
        for k, entries in metadata.items()
    }
    reduced = {k: entries for k, entries in reduced.items() if entries}
    (destination / "hssd_wnsynsetkey_index.json").write_text(
        json.dumps(reduced, indent=2)
    )
    (destination / "object_categories.json").write_text(
        (source / "object_categories.json").read_text()
    )
    manifest = {
        "repo": "hssd/hssd-models",
        "revision": REVISION,
        "seed": 2026,
        "mesh_ids": ids,
        "purpose": f"{args.profile} scene generation",
        "categories": category_counts,
        "download_bytes": sum(sizes[f] for f in filenames),
    }
    (destination / "manifest.json").write_text(json.dumps(manifest, indent=2))
    print("NAVIGATION SUBSET READY:", destination, flush=True)


if __name__ == "__main__":
    main()
