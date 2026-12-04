"""Check defaults in child interpreters without changing the parent shell."""

import json
import os
import subprocess
import sys

from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "override, expected",
    [
        (None, "http://127.0.0.1:7897"),
        ("http://127.0.0.1:7890", "http://127.0.0.1:7890"),
        ("", None),
    ],
)
def test_project_proxy_defaults_and_override(override, expected):
    env = dict(os.environ)
    env.pop("SCENESMITH_PROXY_URL", None)
    env["HTTPS_PROXY"] = "http://old-laptop:9999"
    if override is not None:
        env["SCENESMITH_PROXY_URL"] = override
    original = dict(os.environ)
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import scenesmith, os, json; print(json.dumps(dict(os.environ)))",
        ],
        cwd=Path(__file__).resolve().parents[2],
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )
    values = json.loads(result.stdout)
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        assert values.get(key) == expected
    for key in ("NO_PROXY", "no_proxy"):
        assert {"localhost", "127.0.0.1", "::1"} <= set(values[key].split(","))
    assert dict(os.environ) == original
