"""Credential persistence and precedence, with fake keys and temporary paths."""

import json
import stat

import pytest

from scenesmith.utils.local_credentials import (
    load_deepseek_credentials,
    save_deepseek_credentials,
)


def test_private_file_can_be_loaded_without_exporting_a_key(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / ".secrets" / "deepseek.json"
    save_deepseek_credentials("fake-file-key", "https://api.deepseek.com", path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_BASE_URL", raising=False)
    load_deepseek_credentials(path)
    import os

    assert os.environ["DEEPSEEK_API_KEY"] == "fake-file-key"
    assert os.environ["DEEPSEEK_BASE_URL"] == "https://api.deepseek.com"
    assert "fake-file-key" not in capsys.readouterr().out


def test_environment_credentials_take_precedence(tmp_path, monkeypatch):
    path = tmp_path / "private" / "deepseek.json"
    save_deepseek_credentials("fake-file-key", "https://api.deepseek.com", path)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-env-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://example.com")
    load_deepseek_credentials(path)
    import os

    assert os.environ["DEEPSEEK_API_KEY"] == "fake-env-key"
    assert os.environ["DEEPSEEK_BASE_URL"] == "https://example.com"


def test_invalid_file_does_not_echo_its_contents(tmp_path):
    path = tmp_path / "deepseek.json"
    path.write_text("fake-secret-that-is-invalid-json")
    with pytest.raises(ValueError) as error:
        load_deepseek_credentials(path)
    assert "fake-secret" not in str(error.value)


def test_save_replaces_existing_key_atomically(tmp_path):
    path = tmp_path / "private" / "deepseek.json"
    save_deepseek_credentials("fake-old-key", "https://api.deepseek.com", path)
    save_deepseek_credentials("fake-new-key", "https://api.deepseek.com", path)
    assert json.loads(path.read_text())["api_key"] == "fake-new-key"
    assert list(path.parent.iterdir()) == [path]


def test_save_refuses_symlink(tmp_path):
    target = tmp_path / "target"
    target.write_text("existing")
    link = tmp_path / "deepseek.json"
    link.symlink_to(target)
    with pytest.raises(ValueError, match="symbolic link"):
        save_deepseek_credentials("fake-key", "https://api.deepseek.com", link)
    assert target.read_text() == "existing"


def test_first_start_prompts_once_and_fresh_start_reuses_file(
    tmp_path, monkeypatch, capsys
):
    from scripts.save_deepseek_key import main

    path = tmp_path / ".secrets" / "deepseek.json"
    monkeypatch.setattr("scenesmith.utils.local_credentials.CREDENTIAL_FILE", path)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_BASE_URL", raising=False)
    calls = []

    def hidden_input(prompt):
        calls.append(prompt)
        return "fake-first-start-key"

    monkeypatch.setattr("getpass.getpass", hidden_input)
    main(["--ensure"])
    assert len(calls) == 1
    assert path.is_file()
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    main(["--ensure"])
    assert len(calls) == 1
    import os

    assert os.environ["DEEPSEEK_API_KEY"] == "fake-first-start-key"
    assert "fake-first-start-key" not in capsys.readouterr().out


def test_first_start_saves_exported_key_without_prompt(tmp_path, monkeypatch):
    from scripts.save_deepseek_key import main

    path = tmp_path / ".secrets" / "deepseek.json"
    monkeypatch.setattr("scenesmith.utils.local_credentials.CREDENTIAL_FILE", path)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-exported-key")

    def unexpected_prompt(prompt):
        pytest.fail("An exported key must not require interactive input")

    monkeypatch.setattr("getpass.getpass", unexpected_prompt)
    main(["--ensure"])
    assert json.loads(path.read_text())["api_key"] == "fake-exported-key"
