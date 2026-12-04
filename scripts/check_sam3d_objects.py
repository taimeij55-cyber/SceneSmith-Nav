"""Metadata search / optional on-demand download, with no LLM or scene generation."""

import argparse

from scenesmith.agent_utils.sam3d_objects import REVISION, Sam3DObjects


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--query", default="long dining table")
    parser.add_argument(
        "--category",
        default="furniture",
        choices=["furniture", "manipuland", "wall_mounted", "ceiling_mounted"],
    )
    parser.add_argument(
        "--prepare-id",
        help="Download shard and cache this object_uid; may download several GB",
    )
    args = parser.parse_args()
    library = Sam3DObjects({"cache_dir": "data/scenesmith_sam3d", "revision": REVISION})
    if args.prepare_id:
        row = next(r for r in library.rows if r["object_uid"] == args.prepare_id)
        print(library.materialize(row))
    else:
        print(f"Metadata ready: {len(library.rows)} objects; no model files downloaded")
        for row in library.search(args.query, args.category, top_k=8):
            print(row["object_uid"], row["name"], row["shard"], row.get("description"))


if __name__ == "__main__":
    main()
