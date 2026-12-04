import importlib.util

from pathlib import Path
from unittest.mock import MagicMock

import pytest
import requests


def load_script():
    path = Path(__file__).parents[2] / "scripts/download_hssd_full.py"
    spec = importlib.util.spec_from_file_location("download_hssd_full", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_tls_failure_retries_same_directory_without_removing_files(
    tmp_path, monkeypatch
):
    module = load_script()
    existing = tmp_path / "existing.glb"
    existing.write_bytes(b"existing-data")
    snapshot = MagicMock(
        side_effect=[requests.exceptions.SSLError("EOF"), str(tmp_path)]
    )
    monkeypatch.setattr(module, "snapshot_download", snapshot)
    sleep = MagicMock()
    monkeypatch.setattr(module.time, "sleep", sleep)
    module.download(tmp_path, attempts=2, retry_delay=60)
    assert snapshot.call_count == 2
    assert snapshot.call_args_list[0] == snapshot.call_args_list[1]
    assert snapshot.call_args.kwargs["force_download"] is False
    assert existing.read_bytes() == b"existing-data"
    sleep.assert_called_once_with(60)


def test_permission_failure_does_not_retry(tmp_path, monkeypatch):
    module = load_script()
    response = requests.Response()
    response.status_code = 403
    snapshot = MagicMock(side_effect=requests.HTTPError(response=response))
    monkeypatch.setattr(module, "snapshot_download", snapshot)
    with pytest.raises(requests.HTTPError):
        module.download(tmp_path, attempts=2, retry_delay=0)
    snapshot.assert_called_once()
