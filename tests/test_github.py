from __future__ import annotations

import asyncio
import gzip
import json
import re
import signal
import socket
import ssl
import struct
import sys
import threading
import time
from contextlib import contextmanager
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
import trustme

from ghci.github import BrokenDownloadError, GitHub, GitHubError, GitHubTransientError, api_url, gh_auth_token, proxy_for


# A local GitHub =====


class Server:
    """Answers from a table of path -> function(handler). Keeps the requests it got."""

    def __init__(self) -> None:
        self.routes: dict = {}
        self.requests: list[dict] = []
        self.release = threading.Event()  # lets a held answer end

    def json(self, path: str, body, *, status: int = 200, headers: dict | None = None) -> None:
        self.raw(path, json.dumps(body).encode(), status=status, headers=headers)

    def raw(self, path: str, body: bytes, *, status: int = 200, headers: dict | None = None,
            length: int | None = None) -> None:
        def answer(handler) -> None:
            handler.send_response(status)
            for k, v in (headers or {}).items():
                handler.send_header(k, v)
            handler.send_header("Content-Length", str(len(body) if length is None else length))
            handler.end_headers()
            handler.wfile.write(body)
        self.routes[path] = answer


@contextmanager
def _serving():
    server = Server()

    class Handler(BaseHTTPRequestHandler):
        def _answer(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            server.requests.append({"method": self.command, "path": self.path,
                                    "token": self.headers.get("Authorization"), "body": body,
                                    "encoding": self.headers.get("Accept-Encoding")})
            server.routes[self.path](self)

        do_GET = do_POST = _answer

        def log_message(self, *args) -> None:
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    httpd.daemon_threads = True
    server.url = f"http://127.0.0.1:{httpd.server_port}"
    threading.Thread(target=httpd.serve_forever, args=(0.005,), daemon=True).start()
    try:
        yield server
    finally:
        server.release.set()
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture(autouse=True)
def _no_proxy_of_this_machine(monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)


@pytest.fixture
def server():
    with _serving() as s:
        yield s


def _github(url: str, **kwargs) -> GitHub:
    return GitHub(token_for=lambda host, limit: "s3cret", api_url_for=lambda host: (url, url + "/graphql"), **kwargs)


@pytest.fixture
def github(server):
    return _github(server.url)


# Where the API is =====


@pytest.mark.parametrize("host, rest, graphql", [
    ("github.com", "https://api.github.com", "https://api.github.com/graphql"),
    ("acme.ghe.com", "https://api.acme.ghe.com", "https://api.acme.ghe.com/graphql"),
    ("git.example.com", "https://git.example.com/api/v3", "https://git.example.com/api/graphql"),
    ("git.example.com:8443", "https://git.example.com:8443/api/v3", "https://git.example.com:8443/api/graphql"),
    ("notgithub.com", "https://notgithub.com/api/v3", "https://notgithub.com/api/graphql"),
])
def test_api_url(host, rest, graphql):
    assert api_url(host) == (rest, graphql)


# get =====


def test_get_sends_the_token_and_returns_the_answer(server, github):
    server.json("/repos/o/r?x=1", {"name": "Тест 🚀"})
    assert github.get("/repos/o/r?x=1") == {"name": "Тест 🚀"}
    assert server.requests[0]["method"] == "GET"
    assert server.requests[0]["token"] == "Bearer s3cret"


def test_token_is_looked_up_for_the_host_and_only_once(server):
    server.json("/a", {})
    asked = []
    gh = GitHub(token_for=lambda host, limit: asked.append(host) or "t",
                api_url_for=lambda host: (server.url, server.url))
    gh.get("/a")
    gh.get("/a")
    gh.get("/a", host="git.example.com")
    assert asked == ["github.com", "git.example.com"]


def test_get_follows_pages_and_joins_them(server, github):
    server.json("/jobs?per_page=2", {"total_count": 3, "jobs": [1, 2]},
                headers={"Link": f'<{server.url}/jobs?per_page=2&page=2>; rel="next"'})
    server.json("/jobs?per_page=2&page=2", {"total_count": 3, "jobs": [3]})
    assert github.get("/jobs?per_page=2", paginate=True) == {"total_count": 3, "jobs": [1, 2, 3]}


def test_time_limit_is_for_all_pages_together(server, github):
    # Pages without end, or nearly: a limit for each page alone would let the call reach the last one.
    last = time.monotonic() + 5

    def answer(handler) -> None:
        body = b'{"jobs": []}'
        handler.send_response(200)
        if time.monotonic() < last:
            handler.send_header("Link", f'<{server.url}/jobs>; rel="next"')
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    server.routes["/jobs"] = answer
    with pytest.raises(GitHubTransientError):
        github.get("/jobs", paginate=True, time_limit=0.3)


def test_no_request_is_sent_when_no_time_is_left(server, github):
    with pytest.raises(GitHubTransientError, match="no time left"):
        github.get("/x", time_limit=0)
    assert server.requests == []


def test_next_page_on_another_server_is_refused(server, github):
    with _serving() as other:
        server.json("/jobs", {"jobs": []}, headers={"Link": f'<{other.url}/jobs>; rel="next"'})
        with pytest.raises(GitHubError, match="another server"):
            github.get("/jobs", paginate=True)
        assert other.requests == []


@pytest.mark.parametrize("pages", [[{"jobs": [1]}, [2]], [{"jobs": [1]}, None], [None]])
def test_pages_of_different_shapes_are_an_error(server, github, pages):
    for i, page in enumerate(pages):
        more = {"Link": f'<{server.url}/p{i + 1}>; rel="next"'} if i + 1 < len(pages) else None
        server.json(f"/p{i}", page, headers=more)
    with pytest.raises(GitHubError, match="inconsistent paginated response shape"):
        github.get("/p0", paginate=True)


@pytest.mark.parametrize("pages, joined", [
    ([[1], [2, 3]], [1, 2, 3]),
    ([{"n": 1, "jobs": None}, {"n": 1, "jobs": [1]}], {"n": 1, "jobs": [1]}),
    ([{"jobs": []}], {"jobs": []}),
])
def test_pages_are_joined(server, github, pages, joined):
    for i, page in enumerate(pages):
        more = {"Link": f'<{server.url}/p{i + 1}>; rel="next"'} if i + 1 < len(pages) else None
        server.json(f"/p{i}", page, headers=more)
    assert github.get("/p0", paginate=True) == joined


def test_answer_that_is_not_json_is_an_error(server, github):
    server.raw("/x", b"<html>caf\xe9")
    with pytest.raises(GitHubError, match="not JSON"):
        github.get("/x")


# graphql =====


@pytest.mark.parametrize("value", ["2048", "true", "null", "@file", 7, None])
def test_graphql_variables_arrive_unchanged(server, github, value):
    server.json("/graphql", {"data": {"ok": True}})
    assert github.graphql("query{ ok }", repo=value) == {"ok": True}
    assert json.loads(server.requests[0]["body"]) == {"query": "query{ ok }", "variables": {"repo": value}}


def test_graphql_errors_are_an_error(server, github):
    server.json("/graphql", {"data": None, "errors": [{"message": "Could not resolve to a PullRequest"}]})
    with pytest.raises(GitHubError, match="Could not resolve") as exc:
        github.graphql("query{ ok }")
    assert not isinstance(exc.value, GitHubTransientError)


def test_graphql_failure_on_githubs_side_is_transient(server, github):
    server.json("/graphql", {"errors": [{"message": "Something went wrong while executing your query. This may be…"}]})
    with pytest.raises(GitHubTransientError):
        github.graphql("query{ ok }")


@pytest.mark.parametrize("body", [None, [], {}, {"data": None}, {"message": "hello"}])
def test_graphql_answer_of_the_wrong_shape_is_an_error(server, github, body):
    server.json("/graphql", body)
    with pytest.raises(GitHubError, match="GraphQL"):
        github.graphql("query{ ok }")


# Failures =====


@pytest.mark.parametrize("status, transient", [
    (400, False), (401, False), (403, False), (404, False), (422, False), (429, False), (501, False),
    (408, True), (500, True), (502, True), (503, True), (504, True),
])
def test_http_errors(server, github, status, transient):
    server.json("/x", {"message": "Some reason"}, status=status)
    with pytest.raises(GitHubError) as exc:
        github.get("/x")
    assert isinstance(exc.value, GitHubTransientError) is transient
    assert exc.value.status == status
    assert str(exc.value) == f"Some reason (HTTP {status})"


def test_error_page_that_is_not_json_keeps_the_status(server, github):
    server.raw("/x", b"<html>caf\xe9", status=503)
    with pytest.raises(GitHubTransientError, match="HTTP 503"):
        github.get("/x")


def test_refused_connection_is_transient():
    with pytest.raises(GitHubTransientError):
        _github("http://127.0.0.1:1").get("/x")  # a port no system hands out by itself


def test_connection_lost_in_the_middle_of_an_answer_is_transient(server, github):
    server.raw("/x", b'{"jobs": [', length=1000)
    with pytest.raises(GitHubTransientError):
        github.get("/x")


def _drip(server, head: bytes):
    """An answer that begins with `head` and then goes on, a byte at a time, for ever."""
    def answer(handler) -> None:
        handler.wfile.write(head)
        while not server.release.wait(0.01):
            handler.wfile.write(b"a")
    return answer


@pytest.mark.parametrize("limits", [
    ({"request_limit": 0.3}, {}),  # also when the caller sets none
    ({}, {"time_limit": 0.3}),
])
@pytest.mark.parametrize("head", [
    None,
    b"HTTP/1.1 200 OK\r\nX-Endless: ",
    b"HTTP/1.1 200 OK\r\nContent-Length: 1000000\r\n\r\n",
    b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 1000000\r\n\r\n",
], ids=["silent", "headers", "body", "error body"])
def test_answer_that_never_ends_is_given_up(server, limits, head):
    server.routes["/x"] = _drip(server, head) if head else lambda handler: server.release.wait()
    of_client, of_call = limits
    gh = _github(server.url, **of_client)
    with pytest.raises(GitHubTransientError, match="too long"):
        gh.get("/x", **of_call)


def test_server_that_closes_after_each_answer(server, github):
    # Without saying so: a client that kept the connection would find it closed.
    def answer(handler) -> None:
        handler.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")
        handler.close_connection = True
    server.routes["/x"] = answer
    assert [github.get("/x") for _ in range(3)] == [{}, {}, {}]


@pytest.mark.skipif(sys.platform == "win32", reason="Windows cannot send Ctrl-C to one thread")
def test_ctrl_c_during_a_request(server, github, request):
    # A shell starts background jobs with Ctrl-C switched off.
    request.addfinalizer(partial(signal.signal, signal.SIGINT, signal.signal(signal.SIGINT, signal.default_int_handler)))

    def interrupt(handler) -> None:
        signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)
        server.release.wait()
    server.routes["/x"] = interrupt
    with pytest.raises(KeyboardInterrupt):
        github.get("/x")


@contextmanager
def _tls_server(serve, **settings):
    """Runs serve(plain socket, server's TLS context) for one connection; yields its port and a client's context."""
    ca = trustme.CA()
    of_server, of_client = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER), ssl.create_default_context()
    ca.issue_cert("127.0.0.1").configure_cert(of_server)
    ca.configure_trust(of_server)
    ca.configure_trust(of_client)
    for name, value in settings.items():
        setattr(of_server, name, value)
    listener = socket.create_server(("127.0.0.1", 0))

    def run() -> None:
        conn, _ = listener.accept()
        with conn:
            try:
                serve(conn, of_server)
            except OSError:
                pass  # the client hung up, as it may

    threading.Thread(target=run, daemon=True).start()
    yield listener.getsockname()[1], of_client
    listener.close()


_DAMAGED_RECORD = b"\x17\x03\x03\x00\x20" + bytes(32)


def test_damaged_tls_record_in_an_answer_is_transient():
    def serve(sock, context) -> None:
        with context.wrap_socket(sock, server_side=True) as conn:
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n{")
            socket.socket.sendall(conn, _DAMAGED_RECORD)  # past the encryption
            conn.recv(4096)

    with _tls_server(serve) as (port, certificates):
        with pytest.raises(GitHubTransientError):
            _github(f"https://127.0.0.1:{port}", certificates=certificates).get("/x")


def test_connection_reset_before_the_handshake_is_transient():
    def serve(sock, context) -> None:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # closing resets

    with _tls_server(serve) as (port, certificates):
        with pytest.raises(GitHubTransientError):
            _github(f"https://127.0.0.1:{port}", certificates=certificates).get("/x")


def test_damaged_tls_record_in_the_handshake_is_transient():
    def serve(sock, context) -> None:
        incoming, outgoing = ssl.MemoryBIO(), ssl.MemoryBIO()
        tls = context.wrap_bio(incoming, outgoing, server_side=True)
        incoming.write(sock.recv(65536))
        with pytest.raises(ssl.SSLWantReadError):
            tls.do_handshake()
        flight = bytearray(outgoing.read())
        flight[-1] ^= 1
        sock.sendall(flight)
        sock.recv(4096)

    with _tls_server(serve) as (port, certificates):
        with pytest.raises(GitHubTransientError):
            _github(f"https://127.0.0.1:{port}", certificates=certificates).get("/x")


def test_unknown_certificate_is_refused_by_default():
    def serve(sock, context) -> None:
        with context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False) as conn:
            conn.do_handshake()

    with _tls_server(serve) as (port, _):  # only GitHub() itself uses the system's certificates
        with pytest.raises(GitHubError) as exc:
            _github(f"https://127.0.0.1:{port}").get("/x")
    assert not isinstance(exc.value, GitHubTransientError)


@pytest.mark.parametrize("version", [ssl.TLSVersion.TLSv1_2, ssl.TLSVersion.TLSv1_3])
def test_server_that_wants_a_client_certificate_is_not_transient(version):
    def serve(sock, context) -> None:
        with context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False) as conn:
            with pytest.raises(ssl.SSLError):
                conn.do_handshake()
            while socket.socket.recv(conn, 4096):  # closing with text unread would discard the refusal
                pass

    with _tls_server(serve, verify_mode=ssl.CERT_REQUIRED, maximum_version=version) as (port, certificates):
        with pytest.raises(GitHubError) as exc:
            _github(f"https://127.0.0.1:{port}", certificates=certificates).get("/x")
    assert not isinstance(exc.value, GitHubTransientError)


@pytest.mark.parametrize("host", ["git.example.com:port", "127.0.0.1:99999"])
def test_impossible_address_is_an_error(host):
    gh = GitHub(token_for=lambda host, limit: "t")
    with pytest.raises(GitHubError, match=host) as exc:
        gh.get("/x", host=host)
    assert not isinstance(exc.value, GitHubTransientError)


def test_impossible_next_page_is_an_error(server, github):
    server.json("/jobs", {"jobs": []}, headers={"Link": '<http://a:port/x>; rel="next"'})
    with pytest.raises(GitHubError, match="a:port"):
        github.get("/jobs", paginate=True)


def test_server_without_tls_is_not_transient(server):
    gh = _github(server.url.replace("http:", "https:"))
    with pytest.raises(GitHubError) as exc:
        gh.get("/x")
    assert not isinstance(exc.value, GitHubTransientError)


@pytest.mark.parametrize("status, transient", [(403, False), (407, False), (502, True), (503, True)])
def test_proxy_that_refuses(monkeypatch, status, transient):
    class Proxy(BaseHTTPRequestHandler):
        def do_CONNECT(self) -> None:
            self.send_error(status)

        def log_message(self, *args) -> None:
            pass

    proxy = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
    threading.Thread(target=proxy.serve_forever, args=(0.005,), daemon=True).start()
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy.server_port}")
    try:
        gh = _github("https://api.github.example")
        with pytest.raises(GitHubError) as exc:
            gh.get("/x")
    finally:
        proxy.shutdown()
        proxy.server_close()
    assert isinstance(exc.value, GitHubTransientError) is transient


def test_endless_redirect_is_not_transient(server, github):
    server.raw("/x", b"", status=302, headers={"Location": "/x"})
    with pytest.raises(GitHubError) as exc:
        github.get("/x")
    assert not isinstance(exc.value, GitHubTransientError)


# Which proxy =====


@pytest.mark.parametrize("no_proxy, host, proxied", [
    ("", "git.corp.example", True),
    ("corp.example", "git.corp.example", False),
    (".corp.example", "git.corp.example", False),
    (".corp.example", "corp.example", True),
    ("*.corp.example", "git.corp.example", False),
    ("corp.example", "corp.example", False),
    ("*corp.example", "git.corp.example", True),
    ("corp.example", "notcorp.example", True),
    ("other.example, git.corp.example", "git.corp.example", False),
    ("*", "git.corp.example", False),
    ("xn--bcher-kva.example", "xn--bcher-kva.example", False),
    ("bücher.example", "xn--bcher-kva.example", False),
    ("10.0.0.0/8", "10.1.2.3", False),
    ("10.0.0.0/8", "11.1.2.3", True),
    ("fd00::/8,[::1],fe80::/10", "git.corp.example", True),
    ("fd00::/8", "[fd00::1]", False),
    ("git.corp.example:443", "git.corp.example", False),
    ("git.corp.example:8443", "git.corp.example", True),
    ("git.corp.example:8443", "git.corp.example:8443", False),
    ("", "localhost", False),
    ("", "127.0.0.1", False),
])
def test_proxy_for(no_proxy, host, proxied):
    env = {"HTTPS_PROXY": "http://proxy.corp:3128", "NO_PROXY": no_proxy}
    assert proxy_for(httpx.URL(f"https://{host}/x"), env) == (("HTTPS_PROXY", "http://proxy.corp:3128") if proxied else None)


@pytest.mark.parametrize("env, proxy", [
    ({}, None),
    ({"https_proxy": "http://p:1"}, ("https_proxy", "http://p:1")),
    ({"HTTPS_PROXY": "p:1"}, ("HTTPS_PROXY", "http://p:1")),
    ({"HTTP_PROXY": "http://p:1"}, None),
    ({"HTTPS_PROXY": "http://p:1", "no_proxy": "api.github.com"}, None),
])
def test_proxy_variables(env, proxy):
    assert proxy_for(httpx.URL("https://api.github.com/x"), env) == proxy


@pytest.mark.parametrize("proxy", [
    "ftp://user:pa55@p:1", "http://user:pa55@p:port", "http://user:pa55@127.0.0.1:99999", "http://user:pa55@127.0.0.1:0", "socks5://user:pa55@127.0.0.1:99999",
])
def test_unusable_proxy_is_an_error_that_hides_its_password(monkeypatch, proxy):
    monkeypatch.setenv("HTTPS_PROXY", proxy)
    gh = _github("https://api.github.example")
    with pytest.raises(GitHubError, match="HTTPS_PROXY") as exc:
        gh.get("/x")
    assert "pa55" not in str(exc.value)
    assert not isinstance(exc.value, GitHubTransientError)


@contextmanager
def _socks_proxy(*replies: bytes, silent: bool = False):
    """Answers the greeting, then the connection request, each with the next reply; then closes, or says no more."""
    done = threading.Event()
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        conn, _ = listener.accept()
        with conn:
            for reply in replies:
                conn.recv(1024)
                conn.sendall(reply)
            conn.recv(1024)
            if silent:
                done.wait()

    threading.Thread(target=serve, daemon=True).start()
    yield f"socks5://127.0.0.1:{listener.getsockname()[1]}"
    done.set()
    listener.close()


@pytest.mark.parametrize("code, transient", [
    (1, True), (2, False), (3, True), (4, True), (5, True), (6, True), (7, False), (8, False),
])
def test_socks_proxy_that_cannot_connect(monkeypatch, code, transient):
    refusal = bytes([5, code, 0, 1, 0, 0, 0, 0, 0, 0])
    with _socks_proxy(b"\x05\x00", refusal) as proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        gh = _github("https://api.github.example")
        with pytest.raises(GitHubError) as exc:
            gh.get("/x")
    assert isinstance(exc.value, GitHubTransientError) is transient


def test_socks_proxy_that_hangs_up_is_transient(monkeypatch):
    with _socks_proxy() as proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        gh = _github("https://api.github.example")
        with pytest.raises(GitHubTransientError, match="HTTPS_PROXY"):
            gh.get("/x")


@pytest.mark.parametrize("reply", [b"\x05\x00", b"\x05\xff"], ids=["wants none", "accepts none of the offered"])
def test_socks_proxy_that_does_not_take_a_login(monkeypatch, reply):
    with _socks_proxy(reply) as proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy.replace("//", "//user:pa55@"))
        with pytest.raises(GitHubError, match="HTTPS_PROXY.*remove the user name and password") as exc:
            _github("https://api.github.example").get("/x")
    assert "pa55" not in str(exc.value)
    assert not isinstance(exc.value, GitHubTransientError)


def test_socks_proxy_that_hangs_up_on_a_login(monkeypatch):
    with _socks_proxy() as proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy.replace("//", "//user:pa55@"))
        with pytest.raises(GitHubTransientError, match="HTTPS_PROXY.*remove the user name and password") as exc:
            _github("https://api.github.example").get("/x")
    assert "pa55" not in str(exc.value)


@pytest.mark.parametrize("replies", [[b"\x05\x02"], [b"\x05\x02", b"\x01\x01"]], ids=["hangs up", "refuses"])
def test_socks_proxy_that_hangs_up_on_the_login_looks_as_if_it_refused(monkeypatch, replies):
    with _socks_proxy(*replies) as proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy.replace("//", "//user:pa55@"))
        with pytest.raises(GitHubTransientError, match="HTTPS_PROXY refused .* or hung up") as exc:
            _github("https://api.github.example").get("/x")
    assert "pa55" not in str(exc.value)


def test_socks_proxy_that_wants_a_login_and_gets_none(monkeypatch):
    with _socks_proxy(b"\x05\xff") as proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        with pytest.raises(GitHubError, match="NO ACCEPTABLE METHODS") as exc:
            _github("https://api.github.example").get("/x")
    assert "remove" not in str(exc.value)


def test_silent_socks_proxy_is_given_up(monkeypatch):
    with _socks_proxy(silent=True) as proxy:
        monkeypatch.setenv("HTTPS_PROXY", proxy)
        gh = _github("https://api.github.example", request_limit=0.3)
        with pytest.raises(GitHubTransientError):
            gh.get("/x")


@pytest.mark.parametrize("name", ["ex..ample", "a" * 70 + ".example"])
def test_proxy_name_that_cannot_exist_is_an_error(monkeypatch, name):
    monkeypatch.setenv("HTTPS_PROXY", f"http://{name}:1")
    gh = _github("https://api.github.example")
    with pytest.raises(GitHubError):
        gh.get("/x")


@pytest.mark.parametrize("scheme", ["https", "HTTPS"])
def test_proxys_own_certificate_is_checked_like_githubs(monkeypatch, scheme):
    def serve(sock, context) -> None:
        with context.wrap_socket(sock, server_side=True) as conn:
            conn.recv(1024)
            conn.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")

    with _tls_server(serve) as (port, certificates):
        monkeypatch.setenv("HTTPS_PROXY", f"{scheme}://127.0.0.1:{port}")
        with pytest.raises(GitHubError, match="403"):  # the proxy's answer: its certificate was accepted
            _github("https://api.github.example", certificates=certificates).get("/x")


def test_socks_login_too_long_for_the_protocol_is_an_error_that_hides_it(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", f"socks5://user:{'pa55' * 75}@127.0.0.1:1")
    with pytest.raises(GitHubError, match="HTTPS_PROXY") as exc:
        _github("https://api.github.example").get("/x")
    assert "pa55" not in str(exc.value)
    assert not isinstance(exc.value, GitHubTransientError)


# A login replaced while gh-ci runs =====


def _accepting(server, token: str) -> None:
    def answer(handler) -> None:
        good = handler.headers["Authorization"] == f"Bearer {token}"
        body = b"{}" if good else b'{"message": "Bad credentials"}'
        handler.send_response(200 if good else 401)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
    server.routes["/x"] = answer


def test_new_login_is_picked_up(server):
    tokens = ["old", "new"]
    _accepting(server, "old")
    gh = GitHub(token_for=lambda host, limit: tokens.pop(0), api_url_for=lambda host: (server.url, ""))
    gh.get("/x")
    _accepting(server, "new")
    assert gh.get("/x") == {}
    assert gh.get("/x") == {}
    assert tokens == []


def test_refused_login_is_tried_once(server):
    _accepting(server, "another")
    gh = _github(server.url)
    with pytest.raises(GitHubError, match="Bad credentials") as exc:
        gh.get("/x")
    assert exc.value.status == 401
    assert len(server.requests) == 1


# download =====


def test_download_writes_the_bytes_as_they_are(server, github, tmp_path: Path):
    body = b"\x1b[31mred\r\n\xff" * 50_000
    server.raw("/log", body)
    assert github.download("/log", tmp_path / "a.log") == len(body)
    assert (tmp_path / "a.log").read_bytes() == body
    assert [p.name for p in tmp_path.iterdir()] == ["a.log"]


def test_download_does_not_send_the_token_to_the_storage_server(server, github, tmp_path: Path):
    with _serving() as storage:
        storage.raw("/blob", b"log")
        server.raw("/log", b"", status=302, headers={"Location": f"{storage.url}/blob"})
        github.download("/log", tmp_path / "a.log")
        assert server.requests[0]["token"] == "Bearer s3cret"
        assert storage.requests[0]["token"] is None


def test_download_http_error_leaves_no_file(server, github, tmp_path: Path):
    server.json("/log", {"message": "Not Found"}, status=404)
    with pytest.raises(GitHubError) as exc:
        github.download("/log", tmp_path / "a.log")
    assert exc.value.status == 404
    assert not isinstance(exc.value, BrokenDownloadError)
    assert list(tmp_path.iterdir()) == []


def test_broken_off_download_keeps_what_arrived(server, github, tmp_path: Path):
    server.raw("/log", b"x" * 100, length=1000)
    with pytest.raises(BrokenDownloadError) as exc:
        github.download("/log", tmp_path / "a.log")
    assert exc.value.tmp_path == tmp_path / "a.log.tmp"
    assert exc.value.bytes_written == 100
    assert exc.value.tmp_path.read_bytes() == b"x" * 100


def test_download_that_stalls_is_ended(server, tmp_path: Path):
    def stall(handler) -> None:
        handler.send_response(200)
        handler.send_header("Content-Length", "1000")
        handler.end_headers()
        handler.wfile.write(b"x" * 100)
        server.release.wait()
    server.routes["/log"] = stall
    gh = _github(server.url, silence_limit=0.2)
    with pytest.raises(BrokenDownloadError) as exc:
        gh.download("/log", tmp_path / "a.log")
    assert exc.value.bytes_written == 100


# The token =====


def _command(tmp_path: Path, script: str) -> list[str]:
    path = tmp_path / "stand_in.py"
    path.write_text(script)
    return [sys.executable, str(path)]


def test_token_comes_from_gh(tmp_path: Path):
    command = _command(tmp_path, "import sys; print('tok-' + '-'.join(sys.argv[1:]))")
    assert gh_auth_token("git.example.com", 60, gh=command) == "tok-auth-token---hostname-git.example.com"


def test_no_login_says_what_gh_says(tmp_path: Path):
    command = _command(tmp_path, "import sys; sys.exit('no oauth token found for git.example.com')")
    with pytest.raises(GitHubError, match="no oauth token found for git.example.com"):
        gh_auth_token("git.example.com", 60, gh=command)


def test_gh_that_does_not_answer_is_given_up(tmp_path: Path):
    command = _command(tmp_path, "import time; time.sleep(600)")
    with pytest.raises(GitHubTransientError, match="gh auth token"):
        gh_auth_token("github.com", 0.3, gh=command)


def test_gh_that_cannot_run_says_so(tmp_path: Path):
    with pytest.raises(GitHubError, match="gh could not be run"):
        gh_auth_token("github.com", 60, gh=[str(tmp_path)])  # a directory


def test_missing_gh_says_so(tmp_path: Path):
    with pytest.raises(GitHubError, match="gh is not installed"):
        gh_auth_token("github.com", 60, gh=[str(tmp_path / "gh")])


@pytest.mark.parametrize("output", ["", "two\\nlines", "caf\\xe9"])
def test_unusable_token_is_refused_without_showing_it(tmp_path: Path, output):
    command = _command(tmp_path, f"import sys; sys.stdout.buffer.write('{output}'.encode())")
    with pytest.raises(GitHubError, match="no usable token") as exc:
        gh_auth_token("github.com", 60, gh=command)
    assert not output or not re.search("two|caf", str(exc.value))


def test_download_that_breaks_off_before_the_first_byte_leaves_no_file(server, github, tmp_path: Path):
    server.raw("/log", b"", length=1000)
    with pytest.raises(GitHubTransientError) as exc:
        github.download("/log", tmp_path / "a.log")
    assert not isinstance(exc.value, BrokenDownloadError)
    assert list(tmp_path.iterdir()) == []


def test_empty_log_is_an_empty_file(server, github, tmp_path: Path):
    server.raw("/log", b"")
    assert github.download("/log", tmp_path / "a.log") == 0
    assert (tmp_path / "a.log").read_bytes() == b""


@pytest.mark.parametrize("head", [None, b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 1000000\r\n\r\n"])
def test_download_that_never_starts_is_given_up(server, tmp_path: Path, head):
    server.routes["/log"] = _drip(server, head) if head else lambda handler: server.release.wait()
    gh = _github(server.url, request_limit=0.3)
    with pytest.raises(GitHubTransientError):
        gh.download("/log", tmp_path / "a.log")
    assert list(tmp_path.iterdir()) == []


def _path_that_runs(in_loop, path: Path) -> Path:
    """`path`, but opening it (after a log's first text) has the client's event loop run in_loop(loop) next."""
    class Hooked(type(path)):
        def open(self, *args, **kwargs):
            loop = asyncio.get_running_loop()
            loop.call_soon(in_loop, loop)
            return super().open(*args, **kwargs)
    return Hooked(path)


def _pass_time(loop, seconds: float) -> None:
    now = loop.time
    loop.time = lambda: now() + seconds


def test_long_download_may_outlast_the_limit_of_a_request(server, tmp_path: Path):
    limit_passed = threading.Event()

    def outlast(loop) -> None:
        _pass_time(loop, 100)
        limit_passed.set()

    def answer(handler) -> None:
        handler.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 40\r\n\r\n" + b"x" * 20)
        limit_passed.wait()
        handler.wfile.write(b"x" * 20)

    server.routes["/log"] = answer
    gh = _github(server.url, request_limit=60, silence_limit=1000)
    assert gh.download("/log", _path_that_runs(outlast, tmp_path / "a.log")) == 40


def test_long_download_may_outlast_the_limit_of_silence(server, tmp_path: Path):
    # Three pieces, 20 seconds apart by the client's clock.
    received = threading.Semaphore(0)

    def after_piece(loop) -> None:
        _pass_time(loop, 20)
        received.release()

    class Hooked(type(tmp_path)):
        def open(self, *args, **kwargs):
            file = super().open(*args, **kwargs)
            write = file.write

            class File:
                def __enter__(self): return self
                def __exit__(self, *exc): file.close()

                def write(self, data):
                    loop = asyncio.get_running_loop()
                    loop.call_soon(after_piece, loop)
                    return write(data)
            return File()

    def answer(handler) -> None:
        handler.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 30\r\n\r\n")
        for _ in range(3):
            handler.wfile.write(b"x" * 10)
            received.acquire()

    server.routes["/log"] = answer
    assert _github(server.url, silence_limit=30).download("/log", Hooked(tmp_path / "a.log")) == 30


def test_log_is_asked_for_uncompressed_and_refused_otherwise(server, github, tmp_path: Path):
    # A decompressor can stop early without an error, and the log would be cut short unnoticed.
    server.raw("/log", gzip.compress(b"one") + gzip.compress(b"two"), headers={"Content-Encoding": "gzip"})
    with pytest.raises(GitHubError, match="gzip"):
        github.download("/log", tmp_path / "a.log")
    assert server.requests[0]["encoding"] == "identity"
    assert list(tmp_path.iterdir()) == []


def test_text_that_arrives_as_the_limit_passes_does_not_complete_a_log(server, tmp_path: Path):
    # As after Ctrl-Z and fg: the client wakes to find both that its limit has passed and more text.
    asleep, more_sent = threading.Event(), threading.Event()

    def sleep_past_the_limit(loop) -> None:
        asleep.set()
        more_sent.wait()
        _pass_time(loop, 1000)

    def answer(handler) -> None:
        handler.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 1000\r\n\r\n" + b"x" * 100)
        asleep.wait()
        handler.wfile.write(b"x" * 100)
        more_sent.set()
        server.release.wait()

    server.routes["/log"] = answer
    with pytest.raises(BrokenDownloadError):
        _github(server.url).download("/log", _path_that_runs(sleep_past_the_limit, tmp_path / "a.log"))
    assert not (tmp_path / "a.log").exists()


def _without_a_length(body: bytes):
    def answer(handler) -> None:
        handler.wfile.write(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + body)
        handler.close_connection = True
    return answer


def test_log_of_undeclared_length_counts_as_broken_off(server, github, tmp_path: Path):
    # Its end looks the same as a lost connection.
    server.routes["/log"] = _without_a_length(b"half a log")
    with pytest.raises(GitHubTransientError, match="may be incomplete") as exc:
        github.download("/log", tmp_path / "a.log")
    assert exc.value.tmp_path.read_bytes() == b"half a log"
    assert not (tmp_path / "a.log").exists()


def test_empty_log_of_undeclared_length_leaves_no_file(server, github, tmp_path: Path):
    server.routes["/log"] = _without_a_length(b"")
    with pytest.raises(GitHubTransientError) as exc:
        github.download("/log", tmp_path / "a.log")
    assert not isinstance(exc.value, BrokenDownloadError)
    assert list(tmp_path.iterdir()) == []


def test_json_of_undeclared_length(server, github):
    server.routes["/x"] = _without_a_length(b'{"jobs": []}')
    assert github.get("/x") == {"jobs": []}
    server.routes["/x"] = _without_a_length(b'{"jobs": [')
    with pytest.raises(GitHubTransientError):
        github.get("/x")
