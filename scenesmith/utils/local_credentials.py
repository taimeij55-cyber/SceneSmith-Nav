"""Local DeepSeek credentials, kept outside versioned and experiment configs."""

import json
import os
import tempfile

from pathlib import Path

CREDENTIAL_FILE = Path(__file__).resolve().parents[2] / ".secrets" / "deepseek.json"


def load_deepseek_credentials(path: Path | None = None) -> None:
    """Fill missing environment values; never print or return the secret."""
    path = path or CREDENTIAL_FILE
    if not path.is_file():
        return
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        raise ValueError(
            "Cannot read local DeepSeek credentials; run scripts/save_deepseek_key.py."
        ) from None
    if not isinstance(data, dict):
        raise ValueError(
            "Invalid local DeepSeek credentials; run scripts/save_deepseek_key.py."
        )
    model = data.get("model")
    if (
        not os.environ.get("DEEPSEEK_MODEL")
        and isinstance(model, str)
        and model.strip()
    ):
        os.environ["DEEPSEEK_MODEL"] = model.strip()
    key = data.get("api_key")
    base_url = data.get("base_url")
    if not os.environ.get("DEEPSEEK_API_KEY") and isinstance(key, str) and key.strip():
        os.environ["DEEPSEEK_API_KEY"] = key.strip()
    if (
        not os.environ.get("DEEPSEEK_BASE_URL")
        and isinstance(base_url, str)
        and base_url.strip()
    ):
        os.environ["DEEPSEEK_BASE_URL"] = base_url.strip()


def save_deepseek_credentials(
    key: str, base_url: str, path: Path | None = None, *, model: str | None = None
) -> Path:
    """Atomically save a private file. Credentials must not be passed via CLI args."""
    path = path or CREDENTIAL_FILE
    if not key.strip() or any(char.isspace() for char in key.strip()):
        raise ValueError("API key is empty or contains whitespace.")
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("Credential path must not be a symbolic link.")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.parent.chmod(0o700)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, delete=False
        ) as output:
            temporary_path = Path(output.name)
            os.fchmod(output.fileno(), 0o600)
            data = {"api_key": key.strip(), "base_url": base_url.strip()}
            if model:
                data["model"] = model.strip()
            json.dump(data, output, indent=2)
            output.write("\n")
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return path
