"""List/search outdoor catalogs or import an official Kenney ZIP into the cache."""

import argparse

from pathlib import Path

from omegaconf import OmegaConf

from outdoor.libraries import PROJECT, LibraryAssets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config", type=Path, default=PROJECT / "configurations/outdoor/courtyard.yaml"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    listing = sub.add_parser("list")
    listing.add_argument("--source", choices=["kenney", "quaternius", "polyhaven"])
    listing.add_argument("--query", default="")
    importing = sub.add_parser("import")
    importing.add_argument("source", choices=["kenney"])
    importing.add_argument("pack", choices=["roads", "cars", "suburban", "commercial"])
    importing.add_argument("zip", type=Path)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("asset_ids", nargs="+")
    args = parser.parse_args()
    cfg = OmegaConf.to_container(OmegaConf.load(args.config), resolve=True)
    settings = dict(cfg["assets"])
    if args.command == "list" and args.source:
        settings["sources"] = [args.source]
    library = LibraryAssets(PROJECT / "data/outdoor", settings)
    if args.command == "import":
        library.install_pack(args.pack, args.zip.resolve())
    elif args.command == "prepare":
        for key, record in library.prepare(args.asset_ids).items():
            print(key, record["path"])
    else:
        for key, entry in sorted(library.catalog().items()):
            if args.query.lower() in (key + " " + entry["name"]).lower():
                print(key + "\t" + entry["name"])


if __name__ == "__main__":
    main()
