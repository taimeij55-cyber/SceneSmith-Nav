#!/usr/bin/env python3
"""Download a pinned asset library into its existing HF local cache, slowly."""

import argparse
import os
import time

from pathlib import Path

os.environ["HF_HUB_DISABLE_XET"] = "1"
os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "0"
os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "120")

import requests

from huggingface_hub import constants, snapshot_download


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("library", choices=["sam3d", "hssd", "ambientcg-index"])
    parser.add_argument("--bytes-per-second", type=int, default=50_000)
    args = parser.parse_args()
    if args.bytes_per_second <= 0:
        parser.error("--bytes-per-second must be positive")

    # Pace response reads in small chunks; one download worker means this is
    # a per-process aggregate limit. Disable alternate transfer implementations.
    constants.DOWNLOAD_CHUNK_SIZE = 4096
    original = requests.Response.iter_content

    def limited_content(self, chunk_size=1, decode_unicode=False):
        previous = time.monotonic()
        for chunk in original(
            self, chunk_size=chunk_size, decode_unicode=decode_unicode
        ):
            wait = len(chunk) / args.bytes_per_second - (time.monotonic() - previous)
            if wait > 0:
                time.sleep(wait)
            previous = time.monotonic()
            yield chunk

    requests.Response.iter_content = limited_content
    root = Path(__file__).resolve().parents[1]
    repo, revision, directory = {
        "sam3d": (
            "nepfaff/scenesmith-sam3d-objects",
            "af2bc9230ef08d0b4f42f5606fa56aab941805ec",
            "data/scenesmith_sam3d/repository",
        ),
        "hssd": (
            "hssd/hssd-models",
            "208ea6bc22d863bbc1cbaef1829b3e646600dfb6",
            "data/hssd-models",
        ),
        "ambientcg-index": (
            "nepfaff/scenesmith-preprocessed-data",
            "main",
            "data/scenesmith-preprocessed-data",
        ),
    }[args.library]
    print(
        f"{repo}: {root / directory}; limit={args.bytes_per_second} bytes/s", flush=True
    )
    for attempt in range(1, 11):
        try:
            snapshot_download(
                repo_id=repo,
                repo_type="dataset",
                revision=revision,
                local_dir=root / directory,
                max_workers=1,
                force_download=False,
                token=True if args.library == "hssd" else None,
                allow_patterns=(
                    "ambientcg/embeddings/**"
                    if args.library == "ambientcg-index"
                    else None
                ),
            )
            print("全库下载完成", flush=True)
            return
        except requests.RequestException as error:
            print(f"Network failure ({attempt}/10): {type(error).__name__}", flush=True)
            if attempt == 10:
                raise
            time.sleep(30)


if __name__ == "__main__":
    main()
