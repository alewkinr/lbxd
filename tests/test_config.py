import pytest

from lbxd import config
from lbxd.output import AuthError


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for var in (config.USERNAME_VAR, config.PASSWORD_VAR, config.TMDB_KEY_VAR):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(config, "user_cache_dir", lambda _name: str(tmp_path))


def test_credentials_from_env(monkeypatch):
    monkeypatch.setenv("LBXD_USERNAME", "alice")
    monkeypatch.setenv("LBXD_PASSWORD", "s3cret")
    assert config.get_credentials() == ("alice", "s3cret")


def test_tmdb_key_from_env(monkeypatch):
    monkeypatch.setenv("TMDB_API_KEY", "key123")
    assert config.get_tmdb_key() == "key123"


@pytest.mark.parametrize("missing", ["LBXD_USERNAME", "LBXD_PASSWORD"])
def test_missing_credential_names_variable_without_secret(monkeypatch, missing):
    values = {"LBXD_USERNAME": "alice", "LBXD_PASSWORD": "s3cret-value"}
    for name, value in values.items():
        if name != missing:
            monkeypatch.setenv(name, value)
    with pytest.raises(AuthError) as exc:
        config.get_credentials()
    assert exc.value.exit_code == 3
    assert missing in exc.value.message
    assert "s3cret-value" not in exc.value.message
    assert "alice" not in exc.value.message


def test_missing_tmdb_key():
    with pytest.raises(AuthError) as exc:
        config.get_tmdb_key()
    assert exc.value.exit_code == 3
    assert "TMDB_API_KEY" in exc.value.message


def test_blank_value_counts_as_missing(monkeypatch):
    monkeypatch.setenv("TMDB_API_KEY", "   ")
    with pytest.raises(AuthError):
        config.get_tmdb_key()


def test_account_dirs_are_separate(tmp_path):
    a = config.account_dir("alice")
    b = config.account_dir("bob")
    assert a != b
    assert a.parent == b.parent == tmp_path / "accounts"


def test_account_dir_sanitizes_path_traversal():
    d = config.account_dir("../evil")
    assert d.parent == config.cache_dir() / "accounts"


def test_account_dir_does_not_collide_for_similar_usernames():
    names = ["alice", ".alice", "_alice", "al/ice", "al_ice", "al.ice"]
    assert len({config.account_dir(n) for n in names}) == len(names)
    assert config.account_dir(" Alice ") == config.account_dir("alice")  # normalized


def test_password_is_not_stripped(monkeypatch):
    monkeypatch.setenv("LBXD_USERNAME", "alice")
    monkeypatch.setenv("LBXD_PASSWORD", " pa ss ")
    assert config.get_credentials() == ("alice", " pa ss ")
