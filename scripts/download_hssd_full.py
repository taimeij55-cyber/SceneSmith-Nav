#!/usr/bin/env python3
"""Download the pinned HSSD snapshot, preserving existing files across retries."""
import argparse
import os
import threading
import time

from pathlib import Path

os.environ["HF_HUB_DISABLE_XET"] = "1"
os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "0"
os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "120")
os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "30")

import requests

from huggingface_hub import snapshot_download

ROOT = Path(__file__).resolve().parents[1]
REVISION = "208ea6bc22d863bbc1cbaef1829b3e646600dfb6"


def report_progress(directory):
    models = list((directory / "objects").rglob("*.glb"))
    complete_bytes = sum(p.stat().st_size for p in models)
    partial_bytes = sum(
        p.stat().st_size
        for p in (directory / ".cache/huggingface/download").rglob("*.incomplete")
    )
    print(
        f"[本地进度] GLB文件={len(models)}，大小={complete_bytes / 2**30:.3f} GiB；"
        f"未完成缓存={partial_bytes / 2**20:.1f} MiB（文件数量不代表完整性校验）",
        flush=True,
    )


def download(directory, workers=4, attempts=20, retry_delay=60):
    for attempt in range(1, attempts + 1):
        print(
            f"[尝试 {attempt}/{attempts}] 连接 Hugging Face；不限速，{workers} 路并行",
            flush=True,
        )
        try:
            snapshot_download(
                repo_id="hssd/hssd-models",
                repo_type="dataset",
                revision=REVISION,
                local_dir=directory,
                max_workers=workers,
                force_download=False,
                token=True,
            )
            print("[完成] HSSD 快照下载完成", flush=True)
            return
        except requests.RequestException as error:
            response = getattr(error, "response", None)
            status = getattr(response, "status_code", None)
            if status in (400, 401, 403, 404):
                print(
                    f"[退出] HTTP {status}，请检查登录、数据集权限或地址。", flush=True
                )
                raise
            print(
                f"[网络异常] {type(error).__name__}；HTTP={status or '无响应'}",
                flush=True,
            )
            if attempt == attempts:
                raise
            print(f"{retry_delay} 秒后重试，保留已有文件与断点缓存。", flush=True)
            time.sleep(retry_delay)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--attempts", type=int, default=20)
    parser.add_argument("--retry-delay", type=int, default=60)
    args = parser.parse_args()
    if min(args.workers, args.attempts) < 1 or args.retry_delay < 0:
        parser.error(
            "workers/attempts must be positive; retry-delay must be nonnegative"
        )
    directory = ROOT / "data/hssd-models"
    print(f"保存目录：{directory}", flush=True)
    report_progress(directory)
    stopped = threading.Event()

    def heartbeat():
        while not stopped.wait(30):
            report_progress(directory)

    thread = threading.Thread(target=heartbeat, daemon=True)
    thread.start()
    try:
        download(directory, args.workers, args.attempts, args.retry_delay)
    finally:
        stopped.set()
        thread.join()
        report_progress(directory)


if __name__ == "__main__":
    main()
