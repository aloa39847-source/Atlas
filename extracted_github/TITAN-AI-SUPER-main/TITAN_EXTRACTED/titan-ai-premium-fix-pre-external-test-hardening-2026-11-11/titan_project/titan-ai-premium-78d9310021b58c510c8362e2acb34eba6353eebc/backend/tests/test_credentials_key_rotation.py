import base64
import json

import pytest

from app.services import credentials


def _legacy_encrypt(value: str) -> str:
    return base64.urlsafe_b64encode(
        credentials._xor(value.encode("utf-8"), credentials._key_bytes())
    ).decode("ascii")


def _credential_file(path, api_key_token, api_secret_token, *, market="spot", environment="testnet"):
    data = {
        "environment": environment,
        "market": market,
        "api_key_enc": api_key_token,
        "api_secret_enc": api_secret_token,
        "has_key": True,
        "has_secret": True,
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return data


def test_rotation_migrates_legacy_xor_credentials_to_fernet_without_exposing_values(tmp_path, monkeypatch):
    old_secret = credentials.settings.secret_key
    monkeypatch.setattr(credentials.settings, "secret_key", "")
    path = tmp_path / "binance_testnet_creds.json"
    _credential_file(path, _legacy_encrypt("test-key"), _legacy_encrypt("test-secret"))
    monkeypatch.setattr(
        credentials, "_storage_path",
        lambda environment, market: path if environment == "testnet" and market == "spot"
        else tmp_path / f"{environment}_{market}.json",
    )

    new_secret = "atlas-rotation-" + ("x" * 48)
    result = credentials.rotate_binance_credential_encryption_key(new_secret)

    assert result == {"ok": True, "files_migrated": 1}
    assert credentials.settings.secret_key == new_secret
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert stored["api_key_enc"].startswith("v2:")
    assert stored["api_secret_enc"].startswith("v2:")
    loaded = credentials.load_binance_credentials("testnet", "spot")
    assert loaded["configured"] is True
    assert loaded["api_key"] == "test-key"
    assert loaded["api_secret"] == "test-secret"
    monkeypatch.setattr(credentials.settings, "secret_key", old_secret)


def test_rotation_refuses_unreadable_v2_credentials_without_modifying_file(tmp_path, monkeypatch):
    old_secret = credentials.settings.secret_key
    monkeypatch.setattr(credentials.settings, "secret_key", "original-strong-key-" + ("a" * 40))
    path = tmp_path / "binance_testnet_creds.json"
    _credential_file(path, credentials.encrypt_secret("test-key"), credentials.encrypt_secret("test-secret"))
    original = path.read_text(encoding="utf-8")
    monkeypatch.setattr(
        credentials, "_storage_path",
        lambda environment, market: path if environment == "testnet" and market == "spot"
        else tmp_path / f"{environment}_{market}.json",
    )
    monkeypatch.setattr(credentials.settings, "secret_key", "")

    with pytest.raises(RuntimeError, match="credential_key_rotation_preflight_failed"):
        credentials.rotate_binance_credential_encryption_key("new-strong-key-" + ("b" * 40))

    assert path.read_text(encoding="utf-8") == original
    assert credentials.settings.secret_key == ""
    monkeypatch.setattr(credentials.settings, "secret_key", old_secret)


def test_rotation_preflights_all_files_before_writing_any(tmp_path, monkeypatch):
    old_secret = credentials.settings.secret_key
    monkeypatch.setattr(credentials.settings, "secret_key", "")
    legacy_path = tmp_path / "legacy.json"
    v2_path = tmp_path / "v2.json"
    _credential_file(legacy_path, _legacy_encrypt("legacy-key"), _legacy_encrypt("legacy-secret"))
    monkeypatch.setattr(credentials.settings, "secret_key", "another-strong-key-" + ("c" * 40))
    _credential_file(v2_path, credentials.encrypt_secret("v2-key"), credentials.encrypt_secret("v2-secret"), market="futures")
    legacy_original = legacy_path.read_text(encoding="utf-8")
    v2_original = v2_path.read_text(encoding="utf-8")
    monkeypatch.setattr(credentials.settings, "secret_key", "")
    monkeypatch.setattr(
        credentials, "_storage_path",
        lambda environment, market: (
            legacy_path if environment == "testnet" and market == "spot"
            else v2_path if environment == "testnet" and market == "futures"
            else tmp_path / f"{environment}_{market}.json"
        ),
    )

    with pytest.raises(RuntimeError, match="credential_key_rotation_preflight_failed"):
        credentials.rotate_binance_credential_encryption_key("new-strong-key-" + ("d" * 40))

    assert legacy_path.read_text(encoding="utf-8") == legacy_original
    assert v2_path.read_text(encoding="utf-8") == v2_original
    assert credentials.settings.secret_key == ""
    monkeypatch.setattr(credentials.settings, "secret_key", old_secret)


def test_rotation_rejects_weak_new_secret_without_touching_files(tmp_path, monkeypatch):
    old_secret = credentials.settings.secret_key
    monkeypatch.setattr(credentials.settings, "secret_key", "")
    path = tmp_path / "binance_testnet_creds.json"
    _credential_file(path, _legacy_encrypt("test-key"), _legacy_encrypt("test-secret"))
    original = path.read_text(encoding="utf-8")
    monkeypatch.setattr(
        credentials, "_storage_path",
        lambda environment, market: path if environment == "testnet" and market == "spot"
        else tmp_path / f"{environment}_{market}.json",
    )

    with pytest.raises(RuntimeError, match="strong_titan_secret_key_required_for_credential_rotation"):
        credentials.rotate_binance_credential_encryption_key("short")

    assert path.read_text(encoding="utf-8") == original
    assert credentials.settings.secret_key == ""
    monkeypatch.setattr(credentials.settings, "secret_key", old_secret)
