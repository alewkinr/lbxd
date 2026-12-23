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

import itertools  # noqa: E402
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


class FakeClock:
    """Wall clock and sleep that never really wait."""

    def __init__(self):
        self.now = 1_766_000_000.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


_PACER_DIRS = itertools.count()


def no_wait_pacer(directory: Path, **kwargs: Any):
    """A real Pacer over a throwaway state directory, with fake time (never sleeps).

    `directory` is only used to place the state next to it; each call gets its own."""
    from lbxd.letterboxd.pacing import Pacer

    clock = FakeClock()
    state_dir = directory.parent / f"{directory.name}-pacing-{next(_PACER_DIRS)}"
    options: dict[str, Any] = {"rate": 5.0, "burst": 20}
    options.update(kwargs)
    pacer = Pacer(state_dir, wall=clock.time, sleep=clock.sleep, rng=lambda: 0.0, **options)
    pacer.fake_clock = clock  # type: ignore[attr-defined]
    return pacer


@pytest.fixture(autouse=True)
def _offline_pacing(request, tmp_path, monkeypatch):
    """Unit tests never pace for real or touch the user's cache: clients built without an
    explicit pacer get a no-wait one. Live tests keep the real pacer."""
    if request.node.get_closest_marker("live"):
        return
    from lbxd.letterboxd import session

    monkeypatch.setattr(session, "default_pacer", lambda: no_wait_pacer(tmp_path))
    from lbxd import moviecache

    monkeypatch.setattr(moviecache, "movies_db_path", lambda: tmp_path / "shared-movies.sqlite")


@pytest.fixture
def fixture_text():
    return load_fixture


# --- live suite (tests/live, run with `pytest -m live`) ----------------------------


def pytest_collection_modifyitems(items):
    for item in items:
        if "tests/live/" in str(item.fspath).replace("\\", "/"):
            item.add_marker(pytest.mark.live)


@pytest.fixture(scope="session")
def live_pacing_dir(tmp_path_factory):
    """One throwaway pacing directory for the whole live run: the real pacer, but never the
    user's shared pacing state."""
    return tmp_path_factory.mktemp("live-pacing")


@pytest.fixture(scope="session")
def live_account_dir(tmp_path_factory):
    """One throwaway account directory: the live suite never touches the user's real caches."""
    return tmp_path_factory.mktemp("live-account")


@pytest.fixture(scope="session")
def public_client(live_pacing_dir):
    from lbxd.letterboxd import LetterboxdClient
    from lbxd.letterboxd.pacing import Pacer

    return LetterboxdClient(pacer=Pacer(live_pacing_dir))


@pytest.fixture(scope="session")
def authed_client(live_pacing_dir, live_account_dir):
    """One client (so one login) for the whole run, sharing the pacer and cookie cache."""
    from lbxd import config
    from lbxd.letterboxd import LetterboxdClient
    from lbxd.letterboxd.pacing import Pacer
    from lbxd.output import AuthError

    try:
        user, password = config.get_credentials()  # exactly what the CLI would send
    except AuthError:
        pytest.skip("LBXD_USERNAME / LBXD_PASSWORD not set")
    return LetterboxdClient(
        user, password, account_dir=live_account_dir, pacer=Pacer(live_pacing_dir)
    )
