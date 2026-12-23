import json

import pytest
from conftest import FakeResponse, load_fixture

from lbxd.output import AuthError, BlockedError, NotFoundError, UpstreamChangedError
from lbxd.tmdb import TmdbClient


class TmdbSession:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def get(self, url, params=None, headers=None):
        self.calls.append((url, params, headers))
        return self.response


def fx(name):
    return FakeResponse(200, json_data=json.loads(load_fixture(name)))


def test_movie():
    session = TmdbSession(fx("tmdb_movie_346.json"))
    movie = TmdbClient("k" * 32, session=session).movie(346)
    assert movie["title"] == "Seven Samurai"
    url, params, headers = session.calls[0]
    assert url.endswith("/movie/346")
    assert params["api_key"] == "k" * 32 and headers is None


def test_v4_token_goes_in_header():
    session = TmdbSession(fx("tmdb_movie_346.json"))
    TmdbClient("a.b.c", session=session).movie(346)
    _, params, headers = session.calls[0]
    assert "api_key" not in params
    assert headers == {"Authorization": "Bearer a.b.c"}


def test_recommendations_and_similar():
    session = TmdbSession(fx("tmdb_recommendations_346.json"))
    client = TmdbClient("k", session=session)
    assert [m["id"] for m in client.recommendations(346, page=2)] == [11878, 843]
    assert [m["id"] for m in client.similar(346)] == [11878, 843]
    assert session.calls[0][1]["page"] == 2
    assert session.calls[0][0].endswith("/movie/346/recommendations")
    assert session.calls[1][0].endswith("/movie/346/similar")


def test_missing_key_raises_auth_error(monkeypatch):
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    with pytest.raises(AuthError) as exc:
        TmdbClient(session=TmdbSession(fx("tmdb_movie_346.json")))
    assert exc.value.exit_code == 3 and "TMDB_API_KEY" in exc.value.message


def test_key_from_environment(monkeypatch):
    monkeypatch.setenv("TMDB_API_KEY", "envkey")
    session = TmdbSession(fx("tmdb_movie_346.json"))
    TmdbClient(session=session).movie(346)
    assert session.calls[0][1]["api_key"] == "envkey"


@pytest.mark.parametrize(
    ("status", "error", "code"),
    [(401, AuthError, 3), (403, BlockedError, 6), (429, BlockedError, 6), (404, NotFoundError, 4)],
)
def test_http_errors(status, error, code):
    with pytest.raises(error) as exc:
        TmdbClient("secretkey", session=TmdbSession(FakeResponse(status, json_data={}))).movie(1)
    assert exc.value.exit_code == code
    assert "secretkey" not in exc.value.message


def test_unexpected_shape():
    with pytest.raises(UpstreamChangedError):
        TmdbClient("k", session=TmdbSession(FakeResponse(200, json_data={}))).recommendations(1)
    with pytest.raises(UpstreamChangedError):
        TmdbClient("k", session=TmdbSession(FakeResponse(200, text="<html>"))).movie(1)
