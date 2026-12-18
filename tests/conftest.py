import pytest
import typer


@pytest.fixture
def demo_app() -> typer.Typer:
    """A throwaway app with an argument and a typed option, for usage-error tests."""
    demo = typer.Typer(add_completion=False)

    @demo.callback()
    def root() -> None:
        """demo"""

    @demo.command()
    def greet(name: str, times: int = 1) -> None:
        typer.echo(name * times)

    return demo


# --- fake HTTP transport for the Letterboxd client -------------------------------

import json  # noqa: E402
from pathlib import Path  # noqa: E402
from typing import Any  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> str:
    return (FIXTURES / name).read_text()


class FakeResponse:
    def __init__(self, status_code=200, text="", json_data=None, headers=None, content=b""):
        self.status_code = status_code
        self.text = text if json_data is None else json.dumps(json_data)
        self._json = json_data
        self.headers = headers or {}
        self.content = content

    def json(self):
        if self._json is None:
            return json.loads(self.text)
        return self._json


class FakeCookies(dict):
    def set(self, name, value, **_kwargs):
        self[name] = value


class FakeSession:
    """Routes (METHOD, url) to a response or a list of responses consumed in order."""

    def __init__(self, routes: dict[tuple[str, str], Any] | None = None):
        self.cookies = FakeCookies()
        self.routes = routes or {}
        self.calls: list[tuple[str, str, dict]] = []

    def _handle(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if method == "GET" and url == "https://letterboxd.com" and (method, url) not in self.routes:
            self.cookies["com.xk72.webparts.csrf"] = f"csrf-{len(self.calls)}"
            return FakeResponse(200, "<html></html>")
        route = self.routes[(method, url)]
        if isinstance(route, list):
            route = route.pop(0) if len(route) > 1 else route[0]
        if callable(route):
            route = route(self)
        return route

    def get(self, url, **kwargs):
        return self._handle("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self._handle("POST", url, **kwargs)

    def count(self, method, url):
        return sum(1 for m, u, _ in self.calls if (m, u) == (method, url))


@pytest.fixture
def fixture_text():
    return load_fixture


# --- live suite (tests/live, run with `pytest -m live`) ----------------------------


def pytest_collection_modifyitems(items):
    for item in items:
        if "tests/live/" in str(item.fspath).replace("\\", "/"):
            item.add_marker(pytest.mark.live)


@pytest.fixture
def public_client():
    from lbx.letterboxd import LetterboxdClient

    return LetterboxdClient()


@pytest.fixture
def authed_client(tmp_path):
    from lbx import config
    from lbx.letterboxd import LetterboxdClient
    from lbx.output import AuthError

    try:
        user, password = config.get_credentials()  # exactly what the CLI would send
    except AuthError:
        pytest.skip("LBX_USERNAME / LBX_PASSWORD not set")
    # throwaway account dir: the live suite never touches the user's real caches
    return LetterboxdClient(user, password, account_dir=tmp_path)
