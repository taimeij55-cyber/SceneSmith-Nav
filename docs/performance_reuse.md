# Scene generation performance reuse

Enabled in `configurations/config_sam3d_objects_158.yaml`:

```yaml
experiment:
  performance:
    cache_collisions: true
    reuse_collision_drake: true
    reuse_blender_exports: true
```

The `sam3d_objects` settings shared by the four placement stages contain
`parallel_workers: 4`. Unique candidate selection requests in a batch run in
parallel. Extraction, scene object creation and registration retain request order.
Identical requests within that batch share their candidate selection result.
API failures remain individual failed assets, with their original request indices.

Collision results are reused only for identical serialized scene state, asset
file metadata and collision query settings. Changes to positions, joint metadata,
object membership, resource files or tolerances invalidate the relevant cache.
Cached results are copied before returning. The cache retains only the latest
successful result. An identical Drake collision diagram can also be reused for
queries with different tolerances. Moving objects still rebuilds the diagram;
this implementation does not attempt incremental pose updates.

Blender `.blend` exports reuse a process for sequential exports with the same
server settings. Each export still resets the Blender scene and imports its
current glTF. Failed exports discard the server. Room/scene completion and process
exit clean up the retained server. Observation render quality is unchanged.

No object counts, critique budgets, render resolutions, samples, simulation
durations or collision tolerances were reduced. Total speedup depends on how much
work repeats in a run; these changes do not make dependent LLM decisions parallel.

## Disable without reverting code

Set all three `experiment.performance` settings to `false`, and set
`parallel_workers: 1` in the shared `sam3d_objects: &prepared_objects` settings.
Other configurations default to reuse disabled.

## Restore the files from before this optimization

The backup includes the working files as they existed before this change,
including earlier uncommitted project modifications. From the project directory:

```bash
.venv/bin/python outputs/performance_backup_20261123_154730/restore.py
```

This restores the seven files listed in that backup's `manifest.json`. It does
not delete assets or outputs. If you later modify those same files, preserve
your newer edits before restoring. New helper/test/documentation files can stay
on disk after restoration; the original pipeline no longer imports them.
