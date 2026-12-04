"""Offline prerequisite check for the small table/chair SceneSmith preset."""

import argparse
import sys

from pathlib import Path

from hydra import compose, initialize_config_dir

from scenesmith.agent_utils.hssd_retrieval.config import HssdConfig
from scenesmith.agent_utils.hssd_retrieval.data_loader import construct_hssd_mesh_path
from scenesmith.agent_utils.hssd_retrieval.retrieval import HssdRetriever
from scenesmith.floor_plan_agents.tools.materials_resolver import MaterialsResolver


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="config_hssd_navigation")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    with initialize_config_dir(
        config_dir=str(root / "configurations"), version_base=None
    ):
        cfg = compose(config_name=args.config)
    hssd = cfg.furniture_agent.asset_manager.hssd
    config = HssdConfig(
        data_path=root / hssd.data_path,
        preprocessed_path=root / hssd.preprocessed_path,
        retrieval_backend=hssd.retrieval_backend,
    )
    retriever = HssdRetriever(config)
    for mesh_id in retriever.preprocessed_data.embedding_index:
        construct_hssd_mesh_path(config.data_path, mesh_id)
    print(
        f"[OK] {len(retriever.preprocessed_data.embedding_index)} indexed meshes exist"
    )
    queries = ["dining table", "wooden chair"]
    if args.config == "config_hssd_indoor":
        queries += [
            "sofa",
            "armchair",
            "coffee table",
            "bookcase",
            "desk",
            "swivel chair",
            "cabinet",
            "potted plant",
            "floor lamp",
            "tv stand",
        ]
    for query in queries:
        results = retriever.retrieve_multiple(query, "FURNITURE", max_candidates=1)
        if not results:
            raise RuntimeError(f"No local asset found for {query}")
        print(f"[OK] {query}: {results[0].metadata.name} ({results[0].mesh_id})")
    resolver = MaterialsResolver()
    for material in (
        resolver.get_default_wall_material(),
        resolver.get_default_floor_material(),
    ):
        if material is None:
            raise RuntimeError("Bundled floor/wall material missing")
        material.get_all_textures()
    print("[OK] Bundled wall/floor materials")
    print(
        "Local assets ready. Full scene generation needs DEEPSEEK_API_KEY and working rendering."
    )


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"[FAILED] {type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1)
