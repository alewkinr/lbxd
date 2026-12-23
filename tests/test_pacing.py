"""Pacer: token bucket, cooldown, login gate and shared state (fake clocks, no real sleeping)."""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import pytest

from lbxd import config, filelock
from lbxd.letterboxd import pacing
from lbxd.letterboxd.pacing import Budget, Pacer, parse_retry_after
from lbxd.output import BlockedError, UsageError

START = 1_766_000_000.0


class Clock:
    def __init__(self):
        self.now = START
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


def make_pacer(tmp_path, clock, *, rate=1.0, burst=4, jitter=0.0):
    return Pacer(
        tmp_path,
        rate=rate,
        burst=burst,
        wall=clock.time,
        sleep=clock.sleep,
        rng=lambda: jitter,
    )


def read(tmp_path, clock, kind="read", account=None, budget=None):
    make_pacer(tmp_path, clock).acquire(kind, budget=budget or Budget(60), account=account)


def state(tmp_path):
    return json.loads((tmp_path / "pacing.json").read_text())


# burst, refill, jitter


def test_burst_is_free_then_requests_are_paced(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    for _ in range(4):
        pacer.acquire("read", budget=Budget(60), account=None)
    assert clock.sleeps == []
    pacer.acquire("read", budget=Budget(60), account=None)
    assert clock.sleeps == [pytest.approx(1.0)]


def test_bucket_refills_with_elapsed_time_up_to_the_burst(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    for _ in range(4):
        pacer.acquire("read", budget=Budget(60), account=None)
    clock.advance(2)
    pacer.acquire("read", budget=Budget(60), account=None)
    pacer.acquire("read", budget=Budget(60), account=None)
    assert clock.sleeps == []
    clock.advance(1000)
    for _ in range(4):
        pacer.acquire("read", budget=Budget(60), account=None)
    assert clock.sleeps == []
    pacer.acquire("read", budget=Budget(60), account=None)
    assert len(clock.sleeps) == 1


@pytest.mark.parametrize("jitter", [0.0, 0.5, 0.999])
def test_jitter_adds_at_most_thirty_percent_of_an_interval(tmp_path, clock, jitter):
    pacer = make_pacer(tmp_path, clock, burst=1, jitter=jitter)
    pacer.acquire("read", budget=Budget(60), account=None)
    pacer.acquire("read", budget=Budget(60), account=None)
    (waited,) = clock.sleeps
    assert 1.0 <= waited <= 1.3
    assert waited == pytest.approx(1.0 + 0.3 * jitter)


def test_writes_are_spaced_by_two_seconds(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.acquire("write", budget=Budget(60), account=None)
    clock.advance(0.5)
    pacer.acquire("write", budget=Budget(60), account=None)
    assert clock.sleeps == [pytest.approx(1.5)]
    pacer.acquire("read", budget=Budget(60), account=None)  # reads are not spaced
    assert len(clock.sleeps) == 1


def test_pacing_waits_are_never_charged_to_the_budget(tmp_path, clock):
    budget = Budget(0)
    pacer = make_pacer(tmp_path, clock, burst=1)
    for _ in range(20):
        pacer.acquire("read", budget=budget, account=None)
    assert len(clock.sleeps) == 19
    assert budget.remaining() == 0 and budget.charged == 0


# cooldown


def test_strikes_double_the_cooldown_up_to_the_cap(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    delays = []
    for _ in range(7):
        pacer.report(True)
        delays.append(state(tmp_path)["cooldown_until"] - clock.now)
    assert delays == [30, 60, 120, 240, 480, 600, 600]


def test_cooldown_is_waited_out_and_charged_to_the_budget(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.report(True)
    budget = Budget(60)
    pacer.acquire("read", budget=budget, account=None)
    assert sum(clock.sleeps) >= 30
    assert budget.charged == pytest.approx(30)


def test_cooldown_longer_than_budget_refuses_without_sleeping(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.report(True)
    with pytest.raises(BlockedError) as exc:
        pacer.acquire("read", budget=Budget(10), account=None)
    assert exc.value.details["retry_after_seconds"] == 32  # cooldown + token at half rate
    assert clock.sleeps == []


def test_budget_zero_never_waits_out_a_cooldown_but_allows_free_requests(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.acquire("read", budget=Budget(0), account=None)
    pacer.report(True)
    with pytest.raises(BlockedError):
        pacer.acquire("read", budget=Budget(0), account=None)


def test_retry_after_header_wins_when_longer_and_is_capped(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.report(True, retry_after=120)
    assert state(tmp_path)["cooldown_until"] - clock.now == 120
    clock.advance(1000)  # cooldown over; strike forgiven by time (3 x 300 s)
    pacer.report(True, retry_after=5)  # shorter than the 30 s base: base wins
    assert state(tmp_path)["cooldown_until"] - clock.now == 30
    clock.advance(1000)
    pacer.report(True, retry_after=99_999)
    assert state(tmp_path)["cooldown_until"] - clock.now == 3600


def test_cooldown_is_never_shortened_by_a_later_report(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.report(True, retry_after=500)
    pacer.report(True)  # second strike: 60 s, but the 500 s one is still running
    assert state(tmp_path)["cooldown_until"] - clock.now == 500


def test_success_report_does_not_end_a_cooldown(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.report(True)
    pacer.report(False)
    assert state(tmp_path)["cooldown_until"] - clock.now == 30
    assert state(tmp_path)["strikes"] == 1


# forgiveness and halved rate


def test_one_strike_is_forgiven_per_five_quiet_minutes_before_report(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.report(True)
    pacer.report(True)
    pacer.report(True)
    clock.advance(600)
    pacer.report(False)
    assert state(tmp_path)["strikes"] == 1
    clock.advance(300)
    pacer.report(False)
    assert state(tmp_path)["strikes"] == 0


def test_forgiveness_applies_before_a_new_strike_counts(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.report(True)
    pacer.report(True)
    clock.advance(600)  # both forgiven first, so this is strike 1 again: 30 s
    pacer.report(True)
    assert state(tmp_path)["strikes"] == 1
    assert state(tmp_path)["cooldown_until"] - clock.now == 30


def test_forgiveness_applies_before_acquire_restores_the_full_rate(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock, burst=1)
    pacer.report(True)
    clock.advance(31)  # cooldown over, but still striking: half rate
    pacer.acquire("read", budget=Budget(60), account=None)
    pacer.acquire("read", budget=Budget(60), account=None)
    assert clock.sleeps[-1] == pytest.approx(2.0)
    clock.advance(300)  # forgiven
    pacer.acquire("read", budget=Budget(60), account=None)
    before = len(clock.sleeps)
    pacer.acquire("read", budget=Budget(60), account=None)
    assert clock.sleeps[before] == pytest.approx(1.0)


# retry_after


def test_retry_after_is_the_longest_active_constraint(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock, burst=1)
    assert pacer.retry_after("read") == 0
    pacer.acquire("write", budget=Budget(60), account="acct")
    assert pacer.retry_after("read") == pytest.approx(1.0)  # token refill
    assert pacer.retry_after("write") == pytest.approx(2.0)  # write spacing beats refill
    pacer.report(True)
    assert pacer.retry_after("write") == pytest.approx(32.0)  # cooldown, then a halved-rate token
    pacer.acquire("login", budget=Budget(60), account="acct")
    assert pacer.retry_after("login", "acct") == pytest.approx(300.0)  # login window
    assert pacer.retry_after("login", "other") < 300


# login gate


def test_second_login_inside_the_window_is_refused_with_the_remaining_time(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.acquire("login", budget=Budget(60), account="a-1")
    clock.advance(100)
    with pytest.raises(BlockedError) as exc:
        make_pacer(tmp_path, clock).acquire("login", budget=Budget(60), account="a-1")
    assert exc.value.details["retry_after_seconds"] == 200


def test_login_gate_is_per_account_and_reopens_after_the_window(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.acquire("login", budget=Budget(60), account="a-1")
    pacer.acquire("login", budget=Budget(60), account="b-2")
    clock.advance(301)
    pacer.acquire("login", budget=Budget(60), account="a-1")


def test_expired_session_may_relogin_once_per_process(tmp_path, clock):
    first = make_pacer(tmp_path, clock)
    first.acquire("login", budget=Budget(60), account="a-1")  # another process logged in
    clock.advance(40)
    second = make_pacer(tmp_path, clock)
    second.acquire("login", budget=Budget(60), account="a-1", relogin=True)  # allowed once
    with pytest.raises(BlockedError):
        second.acquire("login", budget=Budget(60), account="a-1", relogin=True)


def test_relogin_inside_the_floor_after_another_login_is_refused(tmp_path, clock):
    make_pacer(tmp_path, clock).acquire("login", budget=Budget(60), account="a-1")
    clock.advance(10)  # a fresh process looping over "logged out" must not log in each time
    with pytest.raises(BlockedError):
        make_pacer(tmp_path, clock).acquire("login", budget=Budget(60), account="a-1", relogin=True)


def test_relogin_right_after_a_fresh_login_in_the_same_process_is_refused(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.acquire("login", budget=Budget(60), account="a-1")
    with pytest.raises(BlockedError):
        pacer.acquire("login", budget=Budget(60), account="a-1", relogin=True)


def test_login_refused_by_the_gate_consumes_nothing(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.acquire("login", budget=Budget(60), account="a-1")
    tokens = state(tmp_path)["tokens"]
    with pytest.raises(BlockedError):
        pacer.acquire("login", budget=Budget(60), account="a-1")
    assert state(tmp_path)["tokens"] == tokens


def test_login_state_is_keyed_by_the_account_key_not_a_username(tmp_path, clock):
    make_pacer(tmp_path, clock).acquire("login", budget=Budget(60), account="alice-0123456789ab")
    assert list(state(tmp_path)["logins"]) == ["alice-0123456789ab"]


# state file


def test_missing_state_is_fresh_and_created_on_first_use(tmp_path, clock):
    directory = tmp_path / "nested"
    Pacer(directory, rate=1, burst=4, wall=clock.time, sleep=clock.sleep).acquire(
        "read", budget=Budget(60), account=None
    )
    assert json.loads((directory / "pacing.json").read_text())["version"] == 1


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        json.dumps({"version": 2, "tokens": 0}),
        json.dumps({"version": 1}),
        json.dumps(
            {
                "version": 1,
                "tokens": "x",
                "refilled_at": 0,
                "cooldown_until": 0,
                "strikes": 0,
                "last_signal_at": 0,
                "last_write_at": 0,
                "logins": {},
            }
        ),
        json.dumps(
            {
                "version": 1,
                "tokens": 0,
                "refilled_at": 0,
                "cooldown_until": 0,
                "strikes": 0,
                "last_signal_at": 0,
                "last_write_at": 0,
                "logins": [],
            }
        ),
        '{"version": 1, "tokens": NaN, "refilled_at": 0, "cooldown_until": 0, "strikes": 0,'
        ' "last_signal_at": 0, "last_write_at": 0, "logins": {}}',
    ],
)
def test_corrupt_or_wrong_version_state_is_treated_as_fresh(tmp_path, clock, content):
    (tmp_path / "pacing.json").write_text(content)
    pacer = make_pacer(tmp_path, clock)
    for _ in range(4):
        pacer.acquire("read", budget=Budget(60), account=None)
    assert clock.sleeps == []
    assert state(tmp_path)["version"] == 1


def test_unreadable_state_file_is_treated_as_fresh(tmp_path, clock):
    (tmp_path / "pacing.json").mkdir()  # reading a directory fails with OSError
    pacer = make_pacer(tmp_path, clock)
    with pytest.raises(OSError):  # the save then cannot replace it, but loading did not crash
        pacer.acquire("read", budget=Budget(60), account=None)


def test_far_future_cooldown_is_clamped(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.report(True)
    data = state(tmp_path)
    data["cooldown_until"] = clock.now + 10**9
    (tmp_path / "pacing.json").write_text(json.dumps(data))
    assert pacer.retry_after("read") <= 3600 + 10  # the clamped cooldown plus a token


def test_no_temp_files_are_left_behind(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.acquire("read", budget=Budget(60), account=None)
    pacer.report(True)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["pacing.json", "pacing.lock"]


def test_failed_save_removes_its_temp_file(tmp_path, clock, monkeypatch):
    pacer = make_pacer(tmp_path, clock)
    monkeypatch.setattr(filelock.os, "replace", lambda *_: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        pacer.report(True)
    assert [p.name for p in tmp_path.iterdir()] == ["pacing.lock"]


def test_clock_going_backwards_does_not_add_tokens(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock, burst=1)
    pacer.acquire("read", budget=Budget(60), account=None)
    clock.advance(-100)
    pacer.acquire("read", budget=Budget(60), account=None)
    assert clock.sleeps == [pytest.approx(1.0)]


# concurrency


def test_two_pacers_share_tokens_and_cooldown(tmp_path, clock):
    one, two = make_pacer(tmp_path, clock, burst=3), make_pacer(tmp_path, clock, burst=3)
    one.acquire("read", budget=Budget(60), account=None)
    two.acquire("read", budget=Budget(60), account=None)
    one.acquire("read", budget=Budget(60), account=None)
    assert clock.sleeps == []
    two.acquire("read", budget=Budget(60), account=None)  # the shared bucket is empty
    assert len(clock.sleeps) == 1
    one.report(True)
    with pytest.raises(BlockedError):
        two.acquire("read", budget=Budget(1), account=None)


def test_two_real_processes_never_exceed_the_burst(tmp_path):
    script = textwrap.dedent(
        """
        import sys
        from pathlib import Path
        from lbxd.letterboxd.pacing import Budget, Pacer

        class Stop(Exception):
            pass

        def stop(_seconds):
            raise Stop

        pacer = Pacer(Path(sys.argv[1]), rate=0.001, burst=5, sleep=stop)
        got = 0
        try:
            for _ in range(10):
                pacer.acquire("read", budget=Budget(60), account=None)
                got += 1
        except Stop:
            pass
        print(got)
        """
    )
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(tmp_path)], stdout=subprocess.PIPE, text=True
        )
        for _ in range(2)
    ]
    counts = [int(p.communicate(timeout=60)[0]) for p in procs]
    assert sum(counts) == 5


def _run_processes(script, args, count):
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, *map(str, args)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(count)
    ]
    results = [p.communicate(timeout=60) for p in procs]
    assert all(p.returncode == 0 for p in procs), results
    return [out.strip() for out, _ in results]


def test_a_cooldown_written_by_one_process_is_read_by_another(tmp_path):
    writer = textwrap.dedent(
        """
        import sys
        from pathlib import Path
        from lbxd.letterboxd.pacing import Pacer

        Pacer(Path(sys.argv[1]), rate=1.0, burst=4).report(True)
        """
    )
    reader = textwrap.dedent(
        """
        import sys
        from pathlib import Path
        from lbxd.letterboxd.pacing import Budget, Pacer
        from lbxd.output import BlockedError

        pacer = Pacer(Path(sys.argv[1]), rate=1.0, burst=4)
        try:
            pacer.acquire("read", budget=Budget(0), account=None)
            print("sent")
        except BlockedError as err:
            print(err.details["retry_after_seconds"])
        """
    )
    _run_processes(writer, [tmp_path], 1)
    (out,) = _run_processes(reader, [tmp_path], 1)
    assert 25 <= int(out) <= 32  # the writer's strike and cooldown, seen by a fresh process


def test_two_real_processes_log_in_once(tmp_path):
    script = textwrap.dedent(
        """
        import sys
        from pathlib import Path
        from lbxd.letterboxd.pacing import Budget, Pacer
        from lbxd.output import BlockedError

        pacer = Pacer(Path(sys.argv[1]), rate=1.0, burst=4)
        try:
            pacer.acquire("login", budget=Budget(60), account="a-1")
            print("login")
        except BlockedError:
            print("blocked")
        """
    )
    outs = _run_processes(script, [tmp_path], 2)
    assert sorted(outs) == ["blocked", "login"]


# parse_retry_after


@pytest.mark.parametrize(
    ("value", "expected"),
    [("120", 120.0), (" 7 ", 7.0), ("0", 0.0), ("1.5", 1.5), ("-5", 0.0)],
)
def test_parse_retry_after_delay_seconds(value, expected):
    assert parse_retry_after(value, START) == expected


def test_parse_retry_after_http_date():
    when = datetime.fromtimestamp(START + 90, UTC)
    assert parse_retry_after(format_datetime(when, usegmt=True), START) == pytest.approx(90)


def test_parse_retry_after_past_date_is_zero():
    when = datetime.fromtimestamp(START, UTC) - timedelta(hours=1)
    assert parse_retry_after(format_datetime(when, usegmt=True), START) == 0.0


def test_parse_retry_after_naive_date_is_read_as_utc():
    assert parse_retry_after("Mon, 01 Jan 2001 00:00:00 -0000", START) == 0.0


@pytest.mark.parametrize(
    "value", [None, "", "soon", "1e3", "nan", "inf", "12 seconds", "Mon, 99 Foo"]
)
def test_parse_retry_after_malformed_is_none(value):
    assert parse_retry_after(value, START) is None


# budget


def test_budget_tracks_what_is_left():
    budget = Budget(10)
    budget.charge(4)
    budget.charge(-3)  # ignored
    assert budget.remaining() == 6
    budget.charge(100)
    assert budget.remaining() == 0
    assert Budget(-5).remaining() == 0


# settings


@pytest.fixture
def no_settings(monkeypatch):
    for var in ("LBXD_RATE", "LBXD_BURST", "LBXD_MAX_WAIT"):
        monkeypatch.delenv(var, raising=False)


def test_settings_defaults(no_settings):
    assert (config.pacing_rate(), config.pacing_burst(), config.max_wait()) == (1.0, 4, 60.0)


def test_settings_from_environment(no_settings, monkeypatch):
    monkeypatch.setenv("LBXD_RATE", "2.5")
    monkeypatch.setenv("LBXD_BURST", "10")
    monkeypatch.setenv("LBXD_MAX_WAIT", "0")
    assert (config.pacing_rate(), config.pacing_burst(), config.max_wait()) == (2.5, 10, 0.0)


@pytest.mark.parametrize(
    ("var", "value", "reader"),
    [
        ("LBXD_RATE", "0.05", config.pacing_rate),
        ("LBXD_RATE", "6", config.pacing_rate),
        ("LBXD_RATE", "fast", config.pacing_rate),
        ("LBXD_RATE", "nan", config.pacing_rate),
        ("LBXD_BURST", "0", config.pacing_burst),
        ("LBXD_BURST", "21", config.pacing_burst),
        ("LBXD_BURST", "2.5", config.pacing_burst),
        ("LBXD_MAX_WAIT", "-1", config.max_wait),
        ("LBXD_MAX_WAIT", "3601", config.max_wait),
        ("LBXD_MAX_WAIT", "inf", config.max_wait),
    ],
)
def test_invalid_settings_are_usage_errors(no_settings, monkeypatch, var, value, reader):
    monkeypatch.setenv(var, value)
    with pytest.raises(UsageError) as exc:
        reader()
    assert var in exc.value.message


def test_validate_max_wait():
    assert config.validate_max_wait("15") == 15.0
    assert config.validate_max_wait(0) == 0.0
    with pytest.raises(UsageError):
        config.validate_max_wait("-1", "--max-wait")


# robustness of the state file and the model


@pytest.mark.parametrize("strikes", ["Infinity", "-Infinity", "NaN", "1e400"])
def test_a_corrupt_strike_count_resets_to_a_fresh_state_instead_of_crashing(
    tmp_path, clock, strikes
):
    make_pacer(tmp_path, clock).report(True)
    raw = (tmp_path / "pacing.json").read_text()
    data = json.loads(raw)
    data["strikes"] = 0
    text = json.dumps(data).replace('"strikes": 0', f'"strikes": {strikes}')
    (tmp_path / "pacing.json").write_text(text)
    make_pacer(tmp_path, clock).acquire("read", budget=Budget(60), account=None)  # no crash


def test_a_huge_strike_count_is_capped_and_the_cooldown_stays_bounded(tmp_path, clock):
    make_pacer(tmp_path, clock).report(True)
    data = state(tmp_path)
    data["strikes"] = 10**6
    data["last_signal_at"] = clock.now
    (tmp_path / "pacing.json").write_text(json.dumps(data))
    make_pacer(tmp_path, clock).report(True)
    assert state(tmp_path)["cooldown_until"] - clock.now <= pacing.COOLDOWN_MAX


def test_a_throttle_signal_empties_the_bucket(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock, burst=4)
    pacer.report(True)
    clock.advance(pacing.COOLDOWN_BASE)  # the cooldown ends: no burst of four may follow
    for _ in range(2):
        pacer.acquire("read", budget=Budget(60), account=None)
    assert len(clock.sleeps) >= 1


def test_a_plain_success_writes_nothing(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.acquire("read", budget=Budget(60), account=None)
    before = (tmp_path / "pacing.json").stat().st_mtime_ns
    raw = (tmp_path / "pacing.json").read_text()
    clock.advance(5)
    pacer.report(False)
    assert (tmp_path / "pacing.json").read_text() == raw
    assert (tmp_path / "pacing.json").stat().st_mtime_ns == before


# review fixes


def test_retry_hint_adds_the_token_refill_after_the_cooldown(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock, rate=0.1)
    pacer.report(True)
    assert pacer.retry_after("read") == pytest.approx(50.0)  # 30 s, then a token at 0.05/s
    with pytest.raises(BlockedError) as exc:
        pacer.acquire("read", budget=Budget(0), account=None)
    assert exc.value.details["retry_after_seconds"] == 50


def test_a_write_stamped_in_the_future_does_not_cause_a_long_sleep(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.acquire("write", budget=Budget(60), account=None)
    data = state(tmp_path)
    data["last_write_at"] = clock.now + 3600  # the clock stepped back an hour
    (tmp_path / "pacing.json").write_text(json.dumps(data))
    pacer.acquire("write", budget=Budget(60), account=None)
    assert max(clock.sleeps, default=0) <= pacing.WRITE_SPACING + 1


def test_a_non_finite_login_timestamp_resets_the_state(tmp_path, clock):
    pacer = make_pacer(tmp_path, clock)
    pacer.acquire("read", budget=Budget(60), account=None)
    data = state(tmp_path)
    data["logins"] = {"acct": float("inf")}
    (tmp_path / "pacing.json").write_text(json.dumps(data))
    assert pacer.retry_after("login", "acct") == 0


def test_relogin_refusal_hint_uses_the_relogin_floor(tmp_path, clock):
    make_pacer(tmp_path, clock).acquire("login", budget=Budget(60), account="a-1")
    clock.advance(10)
    pacer = make_pacer(tmp_path, clock)
    assert pacer.retry_after("login", "a-1") == pytest.approx(290.0)
    assert pacer.retry_after("login", "a-1", relogin=True) == pytest.approx(20.0)
    with pytest.raises(BlockedError) as exc:
        pacer.acquire("login", budget=Budget(60), account="a-1", relogin=True)
    assert exc.value.details["retry_after_seconds"] == 20
