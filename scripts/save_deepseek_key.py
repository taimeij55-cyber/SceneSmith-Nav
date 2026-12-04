"""Save the exported DeepSeek key, or ask for it using hidden terminal input."""

import argparse
import getpass
import os

from scenesmith.utils.local_credentials import (
    load_deepseek_credentials,
    save_deepseek_credentials,
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--ensure",
        action="store_true",
        help="Reuse the saved key; prompt only on first startup.",
    )
    args = parser.parse_args(argv)
    if args.ensure:
        exported_key = bool(os.environ.get("DEEPSEEK_API_KEY"))
        load_deepseek_credentials()
        if not exported_key and os.environ.get("DEEPSEEK_API_KEY"):
            print("Using the saved DeepSeek credentials.")
            return

    key = os.environ.get("DEEPSEEK_API_KEY") or getpass.getpass(
        "DeepSeek API Key (hidden): "
    )
    load_deepseek_credentials()
    base_url = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    path = save_deepseek_credentials(
        key, base_url, model=os.environ.get("DEEPSEEK_MODEL")
    )
    print(f"Saved credentials to {path} (owner-only permissions).")
    print("Future DeepSeek runs load this file automatically. The key is not printed.")


if __name__ == "__main__":
    main()
