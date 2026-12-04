"""Multi-scene service isolation and shutdown without CLIP or model calls."""

import json
import os
import subprocess
import sys
import threading

from pathlib import Path

import flask
import requests

from scenesmith.agent_utils.materials_retrieval_server import server_manager
from scenesmith.navigation import pipeline


class FakeMaterialsApp(flask.Flask):
    def __init__(self, **kwargs):
        super().__init__(__name__)
        self.processing = False
        self.add_url_rule("/health", view_func=lambda: {"status": "healthy"})

    def start_processing(self):
        self.processing = True

    def stop_processing(self):
        self.processing = False


def test_two_material_services_are_independent_and_stop(monkeypatch):
    monkeypatch.setattr(server_manager, "MaterialsRetrievalApp", FakeMaterialsApp)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    first = server_manager.MaterialsRetrievalServer(port=0)
    second = server_manager.MaterialsRetrievalServer(port=0)
    try:
        first.start()
        second.start()
        assert first.port != second.port
        assert first.port > 0 and second.port > 0
        threads = [first._server_thread, second._server_thread]
        apps = [first._app, second._app]
        first.stop()
        assert not threads[0].is_alive()
        assert not apps[0].processing
        # Stopping one scene must not stop the other scene's service.
        assert (
            requests.get(
                f"http://127.0.0.1:{second.port}/health", timeout=2
            ).status_code
            == 200
        )
        second.stop()
        assert not threads[1].is_alive()
        assert not apps[1].processing
    finally:
        first.stop()
        second.stop()


def test_material_service_child_exits_normally(tmp_path):
    # A genuine subprocess catches leaked non-daemon threads at interpreter exit.
    code = """
import flask
from scenesmith.agent_utils.materials_retrieval_server import server_manager as m
class App(flask.Flask):
    def __init__(self, **kwargs):
        super().__init__(__name__)
        self.add_url_rule('/health', view_func=lambda: {'status': 'healthy'})
    def start_processing(self): pass
    def stop_processing(self): pass
m.MaterialsRetrievalApp = App
with m.MaterialsRetrievalServer(port=0):
    pass
print('clean exit', flush=True)
"""
    env = dict(
        os.environ,
        NO_PROXY="127.0.0.1,localhost",
        OMP_NUM_THREADS="1",
        OPENBLAS_NUM_THREADS="1",
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=pipeline.PROJECT,
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stderr
    assert "clean exit" in result.stdout


def test_parallel_scene_batch_has_separate_logs_and_bounded_workers(
    tmp_path, monkeypatch
):
    source = tmp_path / "prompts.json"
    source.write_text(json.dumps([{"id": str(i), "prompt": "直走"} for i in range(4)]))
    lock = threading.Lock()
    barrier = threading.Barrier(2)
    active = peak = 0

    def run(command, **kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        barrier.wait(timeout=5)
        scene_dir = command[command.index("--out-dir") + 1]
        kwargs["stdout"].write(scene_dir)
        with lock:
            active -= 1
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(pipeline.subprocess, "run", run)
    out = tmp_path / "batch"
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "pipeline",
            "--prompts-file",
            str(source),
            "--out-dir",
            str(out),
            "--stop-after-stage",
            "4",
            "--jobs",
            "2",
        ],
    )
    pipeline.main()
    assert peak == 2
    summary = json.loads((out / "batch_summary.json").read_text())
    assert [r["id"] for r in summary] == ["0", "1", "2", "3"]
    for record in summary:
        assert (Path(record["out_dir"]) / "pipeline.log").read_text() == record[
            "out_dir"
        ]


def test_resolver_uses_selected_endpoint(tmp_path, monkeypatch):
    from scenesmith.floor_plan_agents.tools import materials_resolver as resolver

    seen = []

    class Client:
        def __init__(self, **kwargs):
            seen.append(kwargs)

        def retrieve_materials(self, requests):
            return iter([])

    monkeypatch.setattr(resolver, "MaterialsRetrievalClient", Client)
    config = resolver.MaterialsConfig(
        use_retrieval_server=True,
        output_dir=tmp_path,
        retrieval_host="127.0.0.1",
        retrieval_port=32123,
    )
    resolver.MaterialsResolver(config).get_material("oak floor")
    assert seen == [dict(host="127.0.0.1", port=32123)]
