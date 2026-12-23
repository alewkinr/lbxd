import json

import pytest

from lbxd import output
from lbxd.cli import main
from lbxd.output import (
    AuthError,
    BlockedError,
    LbxdError,
    NotFoundError,
    RejectedError,
    UpstreamChangedError,
    UsageError,
)


def test_emit_reports_ok(capsys):
    output.emit({"movies": []})
    out = capsys.readouterr()
    body = json.loads(out.out)
    assert body == {"status": "ok", "movies": []}
    assert out.err == ""


@pytest.mark.parametrize(
    ("exc", "code", "exit_code"),
    [
        (LbxdError, "unexpected", 1),
        (UsageError, "usage", 2),
        (AuthError, "auth", 3),
        (NotFoundError, "not_found", 4),
        (UpstreamChangedError, "upstream_changed", 5),
        (BlockedError, "blocked", 6),
        (RejectedError, "rejected", 7),
    ],
)
def test_error_maps_to_exit_code_and_stderr_json(exc, code, exit_code, capsys):
    with pytest.raises(SystemExit) as info:
        output.fail(exc("boom", {"k": "v"}))
    assert info.value.code == exit_code
    cap = capsys.readouterr()
    assert cap.out == ""
    body = json.loads(cap.err)
    assert body == {
        "status": "error",
        "error": {"code": code, "message": "boom", "details": {"k": "v"}},
    }


def test_version(capsys):
    main(["--version"])
    assert capsys.readouterr().out.strip() != ""


def _assert_usage_error(capsys, info):
    assert info.value.code == 2
    cap = capsys.readouterr()
    assert cap.out == ""
    body = json.loads(cap.err)
    assert body["status"] == "error"
    assert body["error"]["code"] == "usage"


def test_unknown_command(capsys, demo_app):
    with pytest.raises(SystemExit) as info:
        main(["nope"], cli=demo_app)
    _assert_usage_error(capsys, info)


def test_missing_argument(capsys, demo_app):
    with pytest.raises(SystemExit) as info:
        main(["greet"], cli=demo_app)
    _assert_usage_error(capsys, info)


def test_invalid_option_type(capsys, demo_app):
    with pytest.raises(SystemExit) as info:
        main(["greet", "x", "--times", "abc"], cli=demo_app)
    _assert_usage_error(capsys, info)


def test_unknown_option(capsys, demo_app):
    with pytest.raises(SystemExit) as info:
        main(["greet", "x", "--bogus"], cli=demo_app)
    _assert_usage_error(capsys, info)


def test_lbxd_error_in_command_is_mapped(capsys):
    import typer

    demo = typer.Typer(add_completion=False)

    @demo.callback()
    def root() -> None:
        """demo"""

    @demo.command()
    def boom() -> None:
        raise AuthError("no creds")

    with pytest.raises(SystemExit) as info:
        main(["boom"], cli=demo)
    assert info.value.code == 3


def test_emit_falls_back_to_ascii_when_stream_cannot_encode(monkeypatch):
    import io

    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="ascii")
    monkeypatch.setattr("sys.stdout", stream)
    output.emit({"title": "Amélie"})
    stream.flush()
    assert json.loads(raw.getvalue().decode("ascii"))["title"] == "Amélie"
