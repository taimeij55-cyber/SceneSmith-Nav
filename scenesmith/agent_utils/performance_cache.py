"""Bounded, process-local reuse for unchanged collision scenes.

The complete serialized state and asset file metadata participate in the key.
No pose rounding or approximate collision results are used.
"""

import copy
import functools
import hashlib
import inspect
import json
import logging
import os
import threading
import xml.etree.ElementTree as ET

from pathlib import Path

logger = logging.getLogger(__name__)


def scene_fingerprint(scene):
    state = scene.to_state_dict()
    directories = set()
    for obj in [scene.room_geometry, *scene.objects.values()]:
        if obj is None:
            continue
        for attribute in ("sdf_path", "geometry_path"):
            path = getattr(obj, attribute, None)
            if path:
                directories.add(Path(path).resolve().parent)
    # Include dependent meshes, SDFs and textures, even when paths are unchanged.
    paths = set()
    for directory in sorted(directories):
        for path in sorted(directory.rglob("*")):
            if path.is_file():
                paths.add(path)
    # Collision meshes can also live outside the SDF's directory. Track those
    # dependencies too; do not reuse unknown package/model URI dependencies.
    pending = [p for p in paths if p.suffix.lower() == ".sdf"]
    visited = set()
    while pending:
        sdf = pending.pop()
        if sdf in visited:
            continue
        visited.add(sdf)
        try:
            xml = ET.parse(sdf)
        except ET.ParseError:
            return None
        for element in xml.findall(".//uri"):
            uri = (element.text or "").strip()
            if not uri:
                continue
            if uri.startswith("file://"):
                uri = uri[7:]
            if "://" in uri:
                return None
            dependency = (sdf.parent / uri).resolve()
            if not dependency.is_file():
                return None
            paths.add(dependency)
            if dependency.suffix.lower() == ".sdf":
                pending.append(dependency)
    files = []
    for path in sorted(paths):
        stat = path.stat()
        files.append((str(path), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    payload = (
        str(Path(scene.scene_dir).resolve()),
        getattr(scene, "room_id", None),
        state,
        files,
    )
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, allow_nan=False).encode()
    ).hexdigest()


def cache_collision_results(function):
    """Retain just the most recent successful result; failures are never cached."""
    signature = inspect.signature(function)
    lock = threading.RLock()
    saved = {}

    @functools.wraps(function)
    def wrapped(*args, **kwargs):
        if os.environ.get("SCENESMITH_CACHE_COLLISIONS") != "1":
            return function(*args, **kwargs)
        bound = signature.bind(*args, **kwargs)
        bound.apply_defaults()
        scene = bound.arguments["scene"]
        fingerprint = scene_fingerprint(scene)
        if fingerprint is None:
            return function(*args, **kwargs)
        key = (
            os.getpid(),
            fingerprint,
            tuple(
                (name, value)
                for name, value in bound.arguments.items()
                if name != "scene"
            ),
        )
        with lock:
            if saved.get("key") == key:
                logger.info("Reusing collision results for unchanged scene")
                return copy.deepcopy(saved["result"])
            result = function(*args, **kwargs)
            saved.update(key=key, result=copy.deepcopy(result))
            return result

    wrapped.clear_cache = saved.clear
    return wrapped


_graph_lock = threading.RLock()
_graph_cache = {}


def collision_query(scene, include_objects, build):
    """Reuse an identical Drake diagram when only query tolerances change."""
    if os.environ.get("SCENESMITH_REUSE_COLLISION_DRAKE") != "1":
        return build()
    fingerprint = scene_fingerprint(scene)
    if fingerprint is None:
        return build()
    key = (
        os.getpid(),
        fingerprint,
        None if include_objects is None else tuple(map(str, include_objects)),
    )
    with _graph_lock:
        if _graph_cache.get("key") != key:
            _graph_cache.clear()
            _graph_cache.update(key=key, value=build())
        else:
            logger.info("Reusing Drake collision diagram for unchanged scene")
        return _graph_cache["value"]
