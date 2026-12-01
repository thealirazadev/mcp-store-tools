"""HTTP mode refuses to serve an address other machines can reach without a bearer token."""

import argparse
from typing import Any

import pytest

import mcp_store_tools.server as srv
from mcp_store_tools.storefront import Config

CONFIG = Config(shop="demo.myshopify.com", token="public-token")


def serve_http(
    monkeypatch: pytest.MonkeyPatch, host: str, token: str = "", allow: str = ""
) -> list[tuple[Any, ...]]:
    served: list[tuple[Any, ...]] = []
    monkeypatch.setattr(srv, "serve", lambda *args: served.append(args[1:]))
    monkeypatch.setenv("MCP_AUTH_TOKEN", token)
    monkeypatch.setenv("MCP_ALLOW_UNAUTHENTICATED", allow)
    srv.run(object(), CONFIG, argparse.Namespace(transport="http", host=host, port=8000))  # type: ignore[arg-type]
    return served


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "", "192.168.1.20", "shop.example.com"])
def test_an_open_address_without_a_token_is_refused_before_serving(
    monkeypatch: pytest.MonkeyPatch, host: str
) -> None:
    with pytest.raises(SystemExit, match="refusing to serve") as refused:
        serve_http(monkeypatch, host)
    assert "MCP_AUTH_TOKEN" in str(refused.value)
    assert "MCP_ALLOW_UNAUTHENTICATED=1" in str(refused.value)


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2", "localhost", "LOCALHOST", "::1"])
def test_loopback_needs_no_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], host: str
) -> None:
    assert serve_http(monkeypatch, host) == [(host, 8000, None, 120)]
    assert "WARNING" not in capsys.readouterr().err


def test_a_token_allows_any_address(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert serve_http(monkeypatch, "0.0.0.0", token="s3cret") == [("0.0.0.0", 8000, "s3cret", 120)]
    assert "WARNING" not in capsys.readouterr().err


@pytest.mark.parametrize("allow", ["1", "true", "YES"])
def test_the_opt_out_serves_but_warns_on_every_start(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], allow: str
) -> None:
    assert serve_http(monkeypatch, "0.0.0.0", allow=allow) == [("0.0.0.0", 8000, None, 120)]
    err = capsys.readouterr().err
    assert "WARNING" in err and "NO authentication" in err


@pytest.mark.parametrize("allow", ["0", "false", "no"])
def test_an_explicit_no_keeps_the_refusal(monkeypatch: pytest.MonkeyPatch, allow: str) -> None:
    with pytest.raises(SystemExit, match="refusing to serve"):
        serve_http(monkeypatch, "0.0.0.0", allow=allow)


def test_an_unclear_opt_out_stops_with_a_message(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit, match="must be 1 or 0"):
        serve_http(monkeypatch, "0.0.0.0", allow="maybe")


def test_stdio_ignores_the_check(monkeypatch: pytest.MonkeyPatch) -> None:
    ran: list[str] = []

    class FakeServer:
        def run(self, transport: str) -> None:
            ran.append(transport)

    monkeypatch.delenv("MCP_AUTH_TOKEN", raising=False)
    stdio = argparse.Namespace(transport="stdio", host="0.0.0.0", port=8000)
    srv.run(FakeServer(), CONFIG, stdio)  # type: ignore[arg-type]
    assert ran == ["stdio"]


def test_the_docker_image_opts_out_because_it_must_bind_every_interface() -> None:
    from pathlib import Path

    dockerfile = (Path(__file__).parent.parent / "Dockerfile").read_text()
    assert '"--host", "0.0.0.0"' in dockerfile
    assert "MCP_ALLOW_UNAUTHENTICATED=1" in dockerfile
