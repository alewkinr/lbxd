import json
from pathlib import Path

import pytest
from conftest import FIXTURES, FakeResponse, FakeSession, load_fixture

from lbx import cli, export
from lbx.cli import main
from lbx.export import DiaryRecord, ExportData, ExportMovie, RatedMovie
from lbx.letterboxd import LetterboxdClient
from lbx.models import Movie
from lbx.output import AuthError, BlockedError, NotFoundError
from lbx.paging import PageRequest
from lbx.profile import build_profile, recommend_candidates, select_seeds


class FakeMovies:
    """Offline stand-in for MovieCache."""

    def __init__(self, by_slug=(), by_tmdb=()):
        self._slug = {m.slug: m for m in by_slug}
        self._tmdb = {m.tmdb_id: m for m in by_tmdb}
        self.tmdb_lookups: list[int] = []

    def by_slug(self, slug):
        return self._slug.get(slug)

    def by_tmdb_id(self, tmdb_id):
        self.tmdb_lookups.append(tmdb_id)
        return self._tmdb.get(tmdb_id)

    def cached_tmdb_ids(self, slugs):
        return {m.tmdb_id for slug in slugs if (m := self._slug.get(slug)) and m.tmdb_id}


class FakeTmdb:
    def __init__(self, recs=None, similar=None, details=None):
        self.recs, self.sim, self.details = recs or {}, similar or {}, details or {}

    def recommendations(self, tmdb_id, page=1):
        return self.recs.get(tmdb_id, [])

    def similar(self, tmdb_id, page=1):
        return self.sim.get(tmdb_id, [])

    def movie(self, tmdb_id):
        if tmdb_id not in self.details:
            raise NotFoundError("no")
        return self.details[tmdb_id]


def mv(slug, tmdb_id=None, directors=(), title=None, category="movie"):
    return Movie(
        slug=slug,
        title=title or slug.title(),
        year=2000,
        directors=list(directors),
        tmdb_id=tmdb_id,
        tmdb_category=category if tmdb_id else None,
    )


def rated(slug, rating, date):
    return RatedMovie(
        date=date,
        name=slug.title(),
        year=2000,
        uri=f"https://boxd.it/{slug}",
        rating=rating,
        slug=slug,
    )


def watched(slug):
    return ExportMovie(
        date="2024-01-01", name=slug.title(), year=2000, uri=f"https://boxd.it/{slug}", slug=slug
    )


def diary(slug, logged, watched_on, rating=None, rewatch=False):
    return DiaryRecord(
        date=logged,
        name=slug.title(),
        year=2000,
        uri=f"https://boxd.it/{slug}",
        rating=rating,
        rewatch=rewatch,
        tags=[],
        watched_date=watched_on,
        slug=slug,
    )


# --- build_profile -----------------------------------------------------------------


@pytest.fixture
def history():
    return ExportData(
        watched=[watched("a"), watched("b"), watched("c"), watched("d")],
        ratings=[
            rated("a", 5.0, "2024-01-01"),
            rated("b", 4.5, "2024-02-01"),
            rated("c", 4.5, "2024-03-01"),
            rated("d", 2.0, "2024-04-01"),
        ],
        diary=[
            diary("a", "2024-06-01", "2023-12-31", 5.0),
            diary("b", "2024-05-01", "2024-04-20", 4.5),
            # logged long after watching: ordering must use Watched Date
            diary("c", "2024-07-01", "2024-01-15", 4.5),
            diary("a", "2024-03-01", "2024-03-01", 5.0, rewatch=True),
        ],
        watchlist=[
            ExportMovie(date="2024-01-01", name="E", year=2000, uri="https://boxd.it/e", slug="e")
        ],
    )


@pytest.fixture
def directory():
    return FakeMovies(
        [
            mv("a", directors=["Kurosawa"]),
            mv("b", directors=["Kurosawa", "Honda"]),
            mv("c", directors=["Tarkovsky"]),
            mv("d", directors=["Kurosawa"]),
        ]
    )


def test_profile_counts_and_histogram(history, directory):
    profile = build_profile(history, directory)
    assert profile["counts"] == {
        "watched": 4,
        "rated": 4,
        "diary_entries": 4,
        "rewatches": 1,
        "watchlist": 1,
    }
    assert profile["rating_distribution"] == {"2": 1, "4.5": 2, "5": 1}
    assert profile["average_rating"] == 4.0


def test_profile_top_rated_order(history, directory):
    top = build_profile(history, directory)["top_rated"]
    assert [t["slug"] for t in top] == ["a", "c", "b", "d"]  # ties: most recently rated first


def test_profile_recent_watches_use_watched_date(history, directory):
    recent = build_profile(history, directory)["recent_watches"]
    assert [r["watched_on"] for r in recent] == [
        "2024-04-20",
        "2024-03-01",
        "2024-01-15",
        "2023-12-31",
    ]
    assert recent[1]["rewatch"] is True


def test_profile_repeat_viewings_are_separate_watches_of_one_movie(history, directory):
    profile = build_profile(history, directory)
    assert profile["counts"]["diary_entries"] == 4
    assert profile["counts"]["watched"] == 4  # movie "a" watched twice still counts once
    assert [r["slug"] for r in profile["recent_watches"]].count("a") == 2


def test_profile_directors_aggregate_distinct_movies(history, directory):
    history.watched.append(watched("a"))  # duplicate row must not double count
    directors = build_profile(history, directory)["top_directors"]
    assert directors[0] == {"director": "Kurosawa", "movies": 3}
    assert {"director": "Tarkovsky", "movies": 1} in directors


def test_profile_empty_history():
    profile = build_profile(ExportData(), FakeMovies())
    assert profile["counts"]["watched"] == 0
    assert profile["average_rating"] is None
    assert profile["top_rated"] == profile["recent_watches"] == profile["top_directors"] == []


def test_profile_skips_unknown_movies(history):
    profile = build_profile(history, FakeMovies([mv("a", directors=["Kurosawa"])]))
    assert profile["top_directors"] == [{"director": "Kurosawa", "movies": 1}]


# --- recommend_candidates ----------------------------------------------------------


def tm(id_, title="T", vote=7.0, date="2001-05-05"):
    return {"id": id_, "title": title, "vote_average": vote, "release_date": date, "overview": "o"}


def test_seed_selection_rating_recency_and_cap():
    ratings = [rated(f"m{i}", 4.0, f"2024-01-{i + 1:02d}") for i in range(25)]
    ratings += [rated("low", 3.5, "2025-01-01"), rated("tv", 5.0, "2024-12-01")]
    cache = FakeMovies(
        [mv(r.slug, 100 + i) for i, r in enumerate(ratings) if r.slug != "tv"]
        + [mv("tv", 9, category="tv")]
    )
    seeds = select_seeds(ExportData(ratings=ratings), cache)
    assert len(seeds) == 20
    assert seeds[0][0] == "m24" and seeds[-1][0] == "m5"  # most recent first
    assert "low" not in [s for s, _ in seeds] and "tv" not in [s for s, _ in seeds]


@pytest.fixture
def scenario():
    export_data = ExportData(
        watched=[watched("seed1"), watched("seed2"), watched("seen")],
        ratings=[rated("seed1", 5.0, "2024-02-01"), rated("seed2", 4.0, "2024-01-01")],
        diary=[diary("seen", "2024-03-01", "2024-03-01")],
        watchlist=[
            ExportMovie(date="2024-01-01", name="W", year=2000, uri="https://boxd.it/w", slug="wl")
        ],
    )
    cache = FakeMovies(
        by_slug=[mv("seed1", 1), mv("seed2", 2)],
        by_tmdb=[mv("seen", 10), mv("both", 11), mv("wl", 12), mv("once", 13)],
    )
    tmdb = FakeTmdb(
        recs={1: [tm(10), tm(11, vote=6.0), tm(12, vote=9.0)], 2: [tm(11, vote=6.0)]},
        similar={1: [tm(13, vote=8.0), tm(14, "Obscure", vote=5.0, date="1999-01-01")], 2: [tm(1)]},
        details={11: {"id": 11, "overview": "full", "genres": [{"id": 1, "name": "Drama"}]}},
    )
    return export_data, tmdb, cache


def recommend(export_data, tmdb, cache, limit=20):
    return recommend_candidates(export_data, tmdb, cache, PageRequest.parse(limit, "", "x"))[0]


def test_recommend_excludes_ranks_and_annotates(scenario):
    export_data, tmdb, cache = scenario
    out = recommend(export_data, tmdb, cache, limit=10)
    assert [c["tmdb_id"] for c in out] == [11, 12, 13, 14]  # seen (10) and seed (1) dropped
    both = out[0]
    assert both["movie"]["slug"] == "both"
    assert sorted(both["because_of"]) == ["seed1", "seed2"]
    assert both["overview"] == "full" and both["genres"] == ["Drama"]
    assert both["letterboxd_match"] is True and both["on_watchlist"] is False
    # same seed count: higher TMDB vote average first
    assert out[1]["on_watchlist"] is True and out[1]["movie"]["slug"] == "wl"
    assert out[1]["because_of"] == ["seed1"]


def test_recommend_unmatched_tmdb_id(scenario):
    export_data, tmdb, cache = scenario
    unmatched = recommend(export_data, tmdb, cache, limit=10)[-1]
    assert unmatched["tmdb_id"] == 14
    assert unmatched["letterboxd_match"] is False and unmatched["on_watchlist"] is False
    assert unmatched["movie"]["slug"] is None
    assert unmatched["movie"]["title"] == "Obscure" and unmatched["movie"]["year"] == 1999


def test_recommend_limit_stops_lookups(scenario):
    export_data, tmdb, cache = scenario
    out = recommend(export_data, tmdb, cache, limit=2)  # looks one further for the token
    assert [c["tmdb_id"] for c in out] == [11, 12]
    assert 14 not in cache.tmdb_lookups


def test_recommend_empty_history():
    assert recommend(ExportData(), FakeTmdb(), FakeMovies()) == []
    only_low = ExportData(ratings=[rated("x", 3.0, "2024-01-01")])
    assert recommend(only_low, FakeTmdb(), FakeMovies([mv("x", 5)])) == []


class RaisingTmdb(FakeTmdb):
    def __init__(self, error, on="recommendations", **kw):
        super().__init__(**kw)
        self.error, self.on = error, on

    def recommendations(self, tmdb_id, page=1):
        if self.on == "recommendations":
            raise self.error
        return super().recommendations(tmdb_id, page)

    def similar(self, tmdb_id, page=1):
        if self.on == "similar":
            raise self.error
        return super().similar(tmdb_id, page)

    def movie(self, tmdb_id):
        if self.on == "movie":
            raise self.error
        return super().movie(tmdb_id)


@pytest.mark.parametrize("on", ["recommendations", "similar", "movie"])
@pytest.mark.parametrize("error", [BlockedError("429"), AuthError("key")])
def test_recommend_propagates_blocked_and_auth(scenario, on, error):
    export_data, _tmdb, cache = scenario
    tmdb = RaisingTmdb(error, on, recs={1: [tm(11)], 2: [tm(11)]}, similar={1: [tm(13)]})
    with pytest.raises(type(error)):
        recommend(export_data, tmdb, cache)


def test_recommend_skips_seed_unknown_to_tmdb(scenario):
    export_data, _tmdb, cache = scenario

    class PartlyMissing(FakeTmdb):
        def recommendations(self, tmdb_id, page=1):
            if tmdb_id == 1:
                raise NotFoundError("gone")
            return super().recommendations(tmdb_id, page)

    tmdb = PartlyMissing(recs={2: [tm(11)]})
    out = recommend(export_data, tmdb, cache)
    assert [c["tmdb_id"] for c in out] == [11] and out[0]["because_of"] == ["seed2"]


def test_recommend_ignores_non_int_ids_and_dedupes_across_lists(scenario):
    export_data, _tmdb, cache = scenario
    tmdb = FakeTmdb(
        recs={1: [tm("11"), tm(None), {"title": "no id"}, tm(13, vote=7.0)]},
        similar={1: [tm(13, vote=7.0)]},
    )
    out = recommend(export_data, tmdb, cache)
    assert [c["tmdb_id"] for c in out] == [13]
    assert out[0]["because_of"] == ["seed1"]  # one seed once, though in both lists


def test_recommend_drops_watched_movie_without_letterboxd_match():
    # tmdb 50 is a cached watched movie: dropped from the cache without any lookup
    export_data = ExportData(
        watched=[watched("done")],
        ratings=[rated("seed", 5.0, "2024-01-01")],
    )
    cache = FakeMovies(by_slug=[mv("seed", 1), mv("done", 50)])
    tmdb = FakeTmdb(recs={1: [tm(50), tm(51)]})
    out = recommend(export_data, tmdb, cache)
    assert [c["tmdb_id"] for c in out] == [51]
    assert 50 not in cache.tmdb_lookups


# --- build_profile edge cases ------------------------------------------------------


def test_profile_ratings_without_slug_and_limits():
    ratings = [
        RatedMovie(
            date="2024-01-01", name=f"M{i}", year=2000, uri=f"https://boxd.it/{i}", rating=3.0
        )
        for i in range(25)
    ]
    diary_rows = [diary(f"d{i}", "2024-01-01", f"2024-01-{i + 1:02d}") for i in range(25)]
    profile = build_profile(ExportData(ratings=ratings, diary=diary_rows), FakeMovies())
    assert len(profile["top_rated"]) == 20 and profile["top_rated"][0]["slug"] is None
    assert len(profile["recent_watches"]) == 20
    assert profile["recent_watches"][0]["watched_on"] == "2024-01-25"


def test_profile_average_rounds_to_two_decimals():
    ratings = [rated("a", 5.0, "2024-01-01"), rated("b", 4.5, "2024-01-02"), rated("c", 4.5, "x")]
    assert build_profile(ExportData(ratings=ratings), FakeMovies())["average_rating"] == 4.67


def test_profile_director_ties_break_by_name():
    movies = FakeMovies([mv("a", directors=["Zed"]), mv("b", directors=["Abe"])])
    data = ExportData(watched=[watched("a"), watched("b")])
    names = [d["director"] for d in build_profile(data, movies)["top_directors"]]
    assert names == ["Abe", "Zed"]


# --- CLI ---------------------------------------------------------------------------

ZIP_BYTES = (FIXTURES / "export_sample.zip").read_bytes()
EXPORT_URL = "https://letterboxd.com/data/export"
SAMPLE_SLUGS = {
    "2axi": mv("seven-samurai", 346, ["Akira Kurosawa"]),
    "2b0k": mv("ran", 11645, ["Akira Kurosawa"]),
    "2bdk": mv("stalker", 1398, ["Andrei Tarkovsky"]),
    "2bfy": mv("yojimbo", 11878, ["Akira Kurosawa"]),
}


# The exact output fields (docs/output-contract.md).
PROFILE_FIELDS = {
    "status",
    "counts",
    "rating_distribution",
    "average_rating",
    "top_rated",
    "recent_watches",
    "top_directors",
}
CANDIDATE_FIELDS = {
    "movie",
    "tmdb_id",
    "overview",
    "genres",
    "vote_average",
    "because_of",
    "letterboxd_match",
    "on_watchlist",
}


class CliCache(FakeMovies):
    def __init__(self):
        super().__init__(SAMPLE_SLUGS.values(), [mv("sanjuro", 12345), SAMPLE_SLUGS["2bdk"]])
        self.closed = False

    def slug_for_uri(self, uri):
        movie = SAMPLE_SLUGS.get(uri.rsplit("/", 1)[-1])
        return movie.slug if movie else None

    def close(self):
        self.closed = True


@pytest.fixture
def wired(monkeypatch, tmp_path):
    login = FakeResponse(200, load_fixture("login_success.json"))
    session = FakeSession(
        {
            ("POST", "https://letterboxd.com/user/login.do"): login,
            ("GET", EXPORT_URL): FakeResponse(
                200, headers={"Content-Type": "application/zip"}, content=ZIP_BYTES
            ),
        }
    )
    client = LetterboxdClient("alice", "pw", session=session, account_dir=tmp_path)
    cache = CliCache()
    monkeypatch.setattr(cli, "make_client", lambda **_kw: client)
    monkeypatch.setattr(cli, "make_movie_cache", lambda _client: cache)
    return session, cache, tmp_path


def test_cli_profile_downloads_export_when_missing(wired, capsys):
    session, cache, tmp_path = wired
    main(["profile"])
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert set(out) == PROFILE_FIELDS
    assert set(out["counts"]) == {"watched", "rated", "diary_entries", "rewatches", "watchlist"}
    assert set(out["top_rated"][0]) == {"slug", "title", "year", "rating"}
    assert set(out["recent_watches"][0]) == {
        "slug",
        "title",
        "year",
        "watched_on",
        "rating",
        "rewatch",
    }
    assert out["counts"]["watched"] == 3
    assert out["top_directors"][0] == {"director": "Akira Kurosawa", "movies": 2}
    assert session.count("GET", EXPORT_URL) == 1 and cache.closed


def test_cli_profile_redownloads_stale_export(wired, capsys):
    session, _cache, tmp_path = wired
    main(["profile"])
    main(["profile"])
    assert session.count("GET", EXPORT_URL) == 1  # fresh: reused
    export.mark_stale(Path(tmp_path))
    main(["profile"])
    assert session.count("GET", EXPORT_URL) == 2
    outputs = capsys.readouterr().out.strip().splitlines()
    assert len(outputs) == 3 and all(json.loads(o)["status"] == "ok" for o in outputs)


def test_cli_recommend_candidates(wired, monkeypatch, capsys):
    _ = wired
    tmdb = FakeTmdb(recs={346: [tm(12345, "Sanjuro")], 11645: [tm(1398)]})
    monkeypatch.setattr(cli, "make_tmdb", lambda: tmdb)
    main(["recommend-candidates", "--page-size", "5"])
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "ok"
    assert set(out) == {"status", "candidates", "next_page_token"}
    assert set(out["candidates"][0]) == CANDIDATE_FIELDS
    assert [c["tmdb_id"] for c in out["candidates"]] == [12345]
    assert out["candidates"][0]["movie"]["slug"] == "sanjuro"
    assert out["candidates"][0]["because_of"] == ["seven-samurai"]


def test_cli_recommend_pages_and_empty_is_ok(wired, monkeypatch, capsys):
    _ = wired
    tmdb = FakeTmdb(recs={346: [tm(12345, "Sanjuro"), tm(777, "Other")]})
    monkeypatch.setattr(cli, "make_tmdb", lambda: tmdb)
    main(["recommend-candidates", "--page-size", "1"])
    out = json.loads(capsys.readouterr().out)
    assert [c["tmdb_id"] for c in out["candidates"]] == [777] and out["next_page_token"]
    main(["recommend-candidates", "--page-size", "1", "--page-token", out["next_page_token"]])
    out = json.loads(capsys.readouterr().out)
    assert [c["tmdb_id"] for c in out["candidates"]] == [12345] and out["next_page_token"] == ""
    monkeypatch.setattr(cli, "make_tmdb", lambda: FakeTmdb())
    main(["recommend-candidates"])
    assert json.loads(capsys.readouterr().out) == {
        "status": "ok",
        "candidates": [],
        "next_page_token": "",
    }


def test_cli_recommend_blocked_tmdb_exit_6_and_cache_closed(wired, monkeypatch, capsys):
    _session, cache, _tmp = wired
    monkeypatch.setattr(cli, "make_tmdb", lambda: RaisingTmdb(BlockedError("429")))
    with pytest.raises(SystemExit) as exc:
        main(["recommend-candidates"])
    captured = capsys.readouterr()
    assert exc.value.code == 6 and captured.out == ""
    assert json.loads(captured.err)["error"]["code"] == "blocked"
    assert cache.closed


def _writes_during_download(session, tmp_path, times):
    """Make the first `times` export downloads race with an account write."""
    zip_response = session.routes[("GET", EXPORT_URL)]
    calls = {"n": 0}

    def route(_session):
        calls["n"] += 1
        if calls["n"] <= times:
            export.mark_stale(Path(tmp_path))
        return zip_response

    session.routes[("GET", EXPORT_URL)] = route
    return calls


def test_cli_profile_refetches_an_export_marked_stale_during_download(wired, capsys):
    session, _cache, tmp_path = wired
    calls = _writes_during_download(session, tmp_path, times=1)
    main(["profile"])
    assert calls["n"] == 2  # the stale download was replaced, not consumed
    assert json.loads(capsys.readouterr().out)["status"] == "ok"
    assert export.is_fresh(export.read_meta(Path(tmp_path)))


def test_cli_profile_gives_up_when_the_export_stays_stale(wired, capsys):
    session, cache, tmp_path = wired
    calls = _writes_during_download(session, tmp_path, times=5)
    with pytest.raises(SystemExit) as exc:
        main(["profile"])
    captured = capsys.readouterr()
    assert exc.value.code == 6 and captured.out == ""
    assert calls["n"] == 2 and cache.closed
    assert json.loads(captured.err)["error"]["code"] == "blocked"


def test_cli_recommend_does_not_consume_a_stale_export(wired, monkeypatch, capsys):
    session, _cache, tmp_path = wired
    _writes_during_download(session, tmp_path, times=5)
    monkeypatch.setattr(cli, "make_tmdb", lambda: FakeTmdb())
    with pytest.raises(SystemExit) as exc:
        main(["recommend-candidates"])
    assert exc.value.code == 6 and capsys.readouterr().out == ""
