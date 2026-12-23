"""Thin TMDB v3 REST client over curl_cffi."""

from __future__ import annotations

from typing import Any

from curl_cffi import requests

from lbxd import config
from lbxd.output import AuthError, BlockedError, LbxdError, NotFoundError, UpstreamChangedError

API_URL = "https://api.themoviedb.org/3"


def _is_token(key: str) -> bool:
    """v4 read-access tokens are JWTs (contain dots); v3 keys are 32 hex chars."""
    return key.count(".") == 2


class TmdbClient:
    """TMDB client; `session` is injectable and the key defaults to TMDB_API_KEY
    (read once, here: a missing key fails at construction)."""

    def __init__(self, api_key: str | None = None, *, session: Any = None):
        self._api_key = api_key if api_key is not None else config.get_tmdb_key()
        self.session = session if session is not None else requests.Session()

    def _get(self, path: str, **params: Any) -> dict[str, Any]:
        key = self._api_key
        query = dict(params)
        headers = None
        if _is_token(key):  # v4 read token: header keeps it out of the URL
            headers = {"Authorization": f"Bearer {key}"}
        else:
            query["api_key"] = key
        res = self.session.get(f"{API_URL}{path}", params=query, headers=headers)
        code = res.status_code
        if code == 401:
            raise AuthError("TMDB rejected the API key; check TMDB_API_KEY", {"status_code": code})
        if code == 404:
            raise NotFoundError(f"TMDB returned 404 for {path}", {"status_code": code})
        if code in (403, 429):
            raise BlockedError(
                f"TMDB blocked or rate-limited the request (HTTP {code})", {"status_code": code}
            )
        if code >= 400:
            raise LbxdError(f"TMDB returned HTTP {code} for {path}", {"status_code": code})
        try:
            body = res.json()
        except Exception as exc:
            raise UpstreamChangedError(
                f"Expected JSON from TMDB {path}", {"status_code": code}
            ) from exc
        if not isinstance(body, dict):
            raise UpstreamChangedError(f"Unexpected JSON shape from TMDB {path}")
        return body

    def movie(self, tmdb_id: int) -> dict[str, Any]:
        """Movie details (title, overview, genres, vote_average, ...)."""
        body = self._get(f"/movie/{tmdb_id}")
        if "id" not in body:
            raise UpstreamChangedError("TMDB movie response has no id")
        return body

    def recommendations(self, tmdb_id: int, page: int = 1) -> list[dict[str, Any]]:
        return self._results(f"/movie/{tmdb_id}/recommendations", page)

    def similar(self, tmdb_id: int, page: int = 1) -> list[dict[str, Any]]:
        return self._results(f"/movie/{tmdb_id}/similar", page)

    def _results(self, path: str, page: int) -> list[dict[str, Any]]:
        body = self._get(path, page=page)
        results = body.get("results")
        if not isinstance(results, list):
            raise UpstreamChangedError(f"TMDB response for {path} has no results list")
        return results
