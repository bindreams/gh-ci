from __future__ import annotations

import asyncio
import ipaddress
import os
import re
import ssl
import subprocess
import time
from math import inf
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Protocol, Sequence

import anyio
import httpx
import socksio.exceptions
import truststore


class GitHubError(Exception):
    """`status` is the HTTP status, if there was an answer."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class GitHubTransientError(GitHubError):
    """The network or GitHub's servers failed; the same request may succeed later."""


class BrokenDownloadError(GitHubTransientError):
    """A download broke off; `tmp_path` holds the `bytes_written` bytes that arrived."""

    def __init__(self, message: str, *, tmp_path: Path, bytes_written: int) -> None:
        super().__init__(message)
        self.tmp_path = tmp_path
        self.bytes_written = bytes_written


# Login =====


def gh_auth_token(host: str, time_limit: float, *, gh: Sequence[str] = ("gh",)) -> str:
    try:
        proc = subprocess.Popen([*gh, "auth", "token", "--hostname", host],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError as e:
        raise GitHubError("gh is not installed; gh-ci takes your GitHub login from it") from e
    except OSError as e:
        raise GitHubError(f"gh could not be run: {e}") from e
    try:
        out, err = proc.communicate(timeout=time_limit)
    except subprocess.TimeoutExpired as e:
        # Not subprocess.run: on Windows it would then wait for programs that gh started, too.
        proc.kill()
        proc.wait()
        raise GitHubTransientError(f"gh auth token did not answer within {time_limit:.0f}s") from e
    if proc.returncode != 0:
        raise GitHubError(f"gh auth token: {err.decode(errors='replace').strip()}")
    token = out.strip()
    # Anything else cannot be a header value, and the library's error would quote it.
    if not re.fullmatch(rb"[\x21-\x7e]+", token):
        raise GitHubError(f"gh auth token: no usable token for {host}")
    return token.decode()


# Proxies =====


def proxy_for(url: httpx.URL, env: Mapping[str, str]) -> tuple[str, str] | None:
    """The proxy gh would use, as (variable that names it, its address): from HTTPS_PROXY (HTTP_PROXY for http) unless NO_PROXY names the host. The system's own
    proxy settings do not count, for gh neither."""
    def var(name: str) -> tuple[str, str]:
        return next(((n, env[n]) for n in (name, name.lower()) if env.get(n)), (name, ""))

    variable, address = var(f"{url.scheme.upper()}_PROXY")
    if not address or _goes_direct(url, var("NO_PROXY")[1]):
        return None
    return variable, address if "://" in address else f"http://{address}"


def _goes_direct(url: httpx.URL, no_proxy: str) -> bool:
    try:
        ip = ipaddress.ip_address(url.host)
    except ValueError:
        ip = None
    if url.host == "localhost" or (ip is not None and ip.is_loopback):
        return True
    for entry in no_proxy.lower().split(","):
        entry = entry.strip()
        if entry == "*":
            return True
        if entry.count(":") == 1 or "]:" in entry:
            entry, _, port = entry.rpartition(":")
            if port != str(url.port or {"https": 443, "http": 80}[url.scheme]):
                continue
        if ip is not None:
            try:
                if ip in ipaddress.ip_network(entry.strip("[]"), strict=False):
                    return True
            except ValueError:
                pass  # a host name
        else:
            name = entry[1:] if entry.startswith("*.") else entry  # a leading dot leaves out the domain itself
            # An international name: in its own script and as sent.
            for host in (url.host, url.raw_host.decode()):
                if name and (host == name or host.endswith(f".{name.removeprefix('.')}")):
                    return True
    return False


def _has_possible_port(url: httpx.URL) -> bool:
    return url.port is None or 0 < url.port < 65536


def _parse_proxy(address: str, variable: str) -> httpx.Proxy:
    try:
        proxy = httpx.Proxy(address)
    except (ValueError, httpx.InvalidURL):
        proxy = None
    # A SOCKS login has one byte for the length of each part.
    if proxy is None or not _has_possible_port(proxy.url) or (
            proxy.url.scheme.startswith("socks") and any(len(part) > 255 for part in proxy.raw_auth or ())):
        # Without the library's message, which quotes the address and any password in it.
        raise GitHubError(f"{variable} is not an address gh-ci can use")
    return proxy


_REMOVE_LOGIN = "remove the user name and password from its address"


class _Transport(httpx.AsyncBaseTransport):
    """Sends each request, redirected ones too, on a new connection, directly or through the proxy for its host."""

    def __init__(self, certificates: ssl.SSLContext) -> None:
        self._certificates = certificates
        self._used: list[httpx.AsyncHTTPTransport] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        variable, address = proxy_for(request.url, os.environ) or (None, None)
        if not _has_possible_port(request.url):
            raise GitHubError(f"{request.url.netloc.decode()} is not an address gh-ci can use")
        proxy = _parse_proxy(address, variable) if address is not None else None
        if proxy is not None and proxy.url.scheme == "https":
            proxy.ssl_context = self._certificates
        transport = httpx.AsyncHTTPTransport(verify=self._certificates, proxy=proxy)
        self._used.append(transport)
        try:
            return await transport.handle_async_request(request)
        except socksio.exceptions.ProtocolError as e:
            # It hung up, or it speaks another protocol; the library does not tell which.
            hint = f"; if it needs no login, {_REMOVE_LOGIN}" if proxy.auth else ""
            raise GitHubTransientError(f"the proxy in {variable} did not answer as a SOCKS proxy{hint}") from e
        except httpx.ProxyError as e:
            if str(e) == "Invalid username/password":
                # The library says this when the proxy hangs up, too.
                raise GitHubTransientError(
                    f"the proxy in {variable} refused its user name and password, or hung up") from e
            # httpx offers a SOCKS proxy either a login or no authentication, not both, so a proxy that takes no login
            # refuses ours.
            if proxy.auth and ("got NO AUTHENTICATION REQUIRED" in str(e) or "got NO ACCEPTABLE METHODS" in str(e)):
                raise GitHubError(f"the proxy in {variable} does not take a user name and password: "
                                  f"{_REMOVE_LOGIN}") from e
            raise

    async def aclose(self) -> None:
        for transport in self._used:
            await transport.aclose()


# Requests =====


def api_url(host: str) -> tuple[str, str]:
    """(REST base, GraphQL endpoint) of a GitHub host."""
    if host == "github.com":
        return "https://api.github.com", "https://api.github.com/graphql"
    if host.endswith(".ghe.com"):
        return f"https://api.{host}", f"https://api.{host}/graphql"
    return f"https://{host}/api/v3", f"https://{host}/api/graphql"


# Seconds for one request, from connecting to the end of the answer; for a log, to the start of its text.
REQUEST_LIMIT = 60.0
# Seconds without any new text in a log before its download counts as broken off. Logs can be too large for a total.
SILENCE_LIMIT = 30.0


def field(answer: Any, *path: str) -> Any:
    """The value at `path`, which GitHub always gives."""
    for depth, name in enumerate(path, start=1):
        answer = answer.get(name) if isinstance(answer, dict) else None
        if answer is None:
            raise GitHubError(f"GitHub's answer has no {'.'.join(path[:depth])}")
    return answer


class Client(Protocol):
    """What gh-ci asks of GitHub."""

    def get(self, path: str, *, host: str, paginate: bool = False, time_limit: float = inf) -> Any: ...

    def graphql(self, query: str, *, host: str, time_limit: float = inf, **variables: Any) -> dict: ...

    def download(self, path: str, dest: Path, *, host: str) -> int: ...


class GitHub:
    """Sends requests to GitHub hosts with the login gh has for them."""

    def __init__(
        self,
        *,
        token_for: Callable[[str, float], str] = gh_auth_token,
        api_url_for: Callable[[str], tuple[str, str]] = api_url,
        certificates: ssl.SSLContext | None = None,
        request_limit: float = REQUEST_LIMIT,
        silence_limit: float = SILENCE_LIMIT,
    ) -> None:
        self._token_for = token_for
        self._api_url_for = api_url_for
        # The system's store by default: company certificates are installed there.
        self._certificates = certificates or truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        self._request_limit = request_limit
        self._silence_limit = silence_limit
        self._tokens: dict[str, str] = {}

    def get(self, path: str, *, host: str = "github.com", paginate: bool = False, time_limit: float = inf) -> Any:
        """The JSON at `path`; with `paginate`, all its pages joined.

        `time_limit` is in seconds, for the whole call. A name server that does not answer can prolong it: the
        operating system's lookup cannot be interrupted.
        """
        ends = time.monotonic() + time_limit
        url = _url(self._api_url_for(host)[0] + path)
        pages = []
        while True:
            response = self._request("GET", url, host=host, ends=ends)
            pages.append(_json(response))
            following = response.links.get("next", {}).get("url")
            if not paginate or following is None:
                break
            next_url = url.join(_url(following))
            if (next_url.scheme, next_url.host, next_url.port) != (url.scheme, url.host, url.port):
                raise GitHubError(f"{url.host} sent the next page to another server: {next_url.host}")
            url = next_url
        return _join_pages(pages) if paginate else pages[0]

    def graphql(self, query: str, *, host: str = "github.com", time_limit: float = inf, **variables: Any) -> dict:
        """`time_limit` is as in `get`."""
        response = self._request("POST", _url(self._api_url_for(host)[1]), host=host,
                                 ends=time.monotonic() + time_limit, body={"query": query, "variables": variables})
        payload = _json(response)
        if not isinstance(payload, dict):
            raise GitHubError(f"GraphQL answer is not an object: {payload!r}")
        if payload.get("errors"):
            messages = [str(e.get("message", e)) for e in payload["errors"]]
            # A query that failed on GitHub's side comes with HTTP 200.
            transient = any(m.startswith("Something went wrong while executing your query") for m in messages)
            raise (GitHubTransientError if transient else GitHubError)(f"GraphQL errors: {'; '.join(messages)}")
        if not isinstance(payload.get("data"), dict):
            raise GitHubError(f"GraphQL answer has no data: {payload!r}")
        return payload["data"]

    def download(self, path: str, dest: Path, *, host: str = "github.com") -> int:
        """Write the body at `path` to `dest` and return its size. A download that breaks off leaves `<dest>.tmp`."""
        tmp_path = dest.with_suffix(dest.suffix + ".tmp")
        bytes_written = 0

        async def save(response: httpx.Response, limit: anyio.CancelScope) -> None:
            nonlocal bytes_written
            encoding = response.headers.get("Content-Encoding", "identity")
            if encoding != "identity":
                # Decompressing can end early without an error.
                raise GitHubError(f"{response.url.host} sent the log compressed ({encoding}), which was not asked for")
            chunks = response.aiter_raw()
            chunk = await anext(chunks, b"")  # before the file is made: a body that never starts leaves none
            if not chunk and not _declares_length(response):
                raise _no_length(response)
            with tmp_path.open("wb") as fh:
                while chunk:
                    fh.write(chunk)
                    bytes_written += len(chunk)
                    limit.deadline = anyio.current_time() + self._silence_limit
                    chunk = await anext(chunks, b"")
            if not _declares_length(response):
                raise _no_length(response)

        try:
            self._request("GET", _url(self._api_url_for(host)[0] + path), host=host, ends=inf,
                          headers={"Accept-Encoding": "identity"}, read=save)
        except GitHubError as e:
            if bytes_written:
                raise BrokenDownloadError(str(e), tmp_path=tmp_path, bytes_written=bytes_written) from e
            raise
        os.replace(tmp_path, dest)
        return bytes_written

    def _request(self, method: str, url: httpx.URL, *, host: str, ends: float, **kwargs: Any) -> httpx.Response:
        """The successful response. All failures but the disk's are GitHubErrors."""
        if host not in self._tokens:
            self._tokens[host] = self._token_for(host, self._limit(ends))
        try:
            return self._send(method, url, token=self._tokens[host], ends=ends, **kwargs)
        except GitHubError as e:
            if e.status != 401:
                raise
            # The person may have logged in anew since gh was asked.
            old, self._tokens[host] = self._tokens[host], self._token_for(host, self._limit(ends))
            if self._tokens[host] == old:
                raise
        return self._send(method, url, token=self._tokens[host], ends=ends, **kwargs)

    def _limit(self, ends: float) -> float:
        limit = min(self._request_limit, ends - time.monotonic())
        if limit <= 0:
            raise GitHubTransientError("no time left to ask GitHub")
        return limit

    def _send(self, method: str, url: httpx.URL, *, token: str, ends: float, body: Any = None,
              headers: Mapping[str, str] | None = None,
              read: Callable[[httpx.Response, anyio.CancelScope], Awaitable[None]] | None = None) -> httpx.Response:
        limit = self._limit(ends)

        async def exchange() -> httpx.Response:
            async with httpx.AsyncClient(
                transport=_Transport(self._certificates),
                trust_env=False,
                follow_redirects=True,  # drops the token when it leaves GitHub's origin
                timeout=None,  # httpx's timeouts miss some phases, e.g. the SOCKS handshake
                headers={"Accept": "application/vnd.github+json", "User-Agent": "gh-ci"},
            ) as client:
                with anyio.move_on_after(limit) as scope:
                    async with client.stream(method, url, json=body,
                                             headers={"Authorization": f"Bearer {token}", **(headers or {})}) as response:
                        if not response.is_success:
                            await response.aread()
                            raise _http_error(response)
                        await (read(response, scope) if read else response.aread())
                        return response
            # Not fail_after: it stays silent if `read` moved the deadline just after it had passed.
            raise TimeoutError

        try:
            return asyncio.run(exchange())  # anyio.run loses Ctrl-C on Python 3.10
        except TimeoutError as e:
            raise GitHubTransientError(f"{url.host} took too long to answer") from e
        except (httpx.HTTPError, httpx.InvalidURL, ssl.SSLError) as e:
            error = GitHubTransientError if _is_transient(e) else GitHubError
            raise error(f"{url.host}: {str(e) or type(e).__name__}") from e


def _url(text: str) -> httpx.URL:
    try:
        return httpx.URL(text)
    except httpx.InvalidURL as e:
        raise GitHubError(f"{text}: {e}") from e


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as e:
        error = GitHubError if _declares_length(response) else GitHubTransientError
        raise error(f"{response.url.host}: the answer is not JSON") from e


def _no_length(response: httpx.Response) -> GitHubTransientError:
    return GitHubTransientError(f"{response.url.host} sent the log without its length; it may be incomplete")


def _declares_length(response: httpx.Response) -> bool:
    """Whether the answer says where it ends; if not, a broken-off one looks whole."""
    return "Content-Length" in response.headers or "Transfer-Encoding" in response.headers


_TRANSIENT_STATUSES = frozenset({408, 500, 502, 503, 504})
# OpenSSL's message for a record damaged in transit: from 3.2, then earlier. The peer's alert also says "bad record mac".
_TLS_DAMAGE = ("record layer failure", "bad record mac")
_TRANSIENT_SOCKS_REPLIES = (
    "General SOCKS server failure", "Network unreachable", "Host unreachable", "Connection refused", "TTL expired",
)


def _http_error(response: httpx.Response) -> GitHubError:
    try:
        reason = response.json()["message"]
    except (ValueError, KeyError, TypeError):
        reason = response.reason_phrase
    error = GitHubTransientError if response.status_code in _TRANSIENT_STATUSES else GitHubError
    return error(f"{reason} (HTTP {response.status_code})", status=response.status_code)


def _is_transient(e: BaseException | None) -> bool:
    if isinstance(e, httpx.ProxyError):
        # The library has only text: "<status> <reason>" from an HTTP proxy, a sentence about a SOCKS one.
        status = str(e).partition(" ")[0]
        if status.isdigit():
            return int(status) in _TRANSIENT_STATUSES
        return any(reply in str(e) for reply in _TRANSIENT_SOCKS_REPLIES)
    transient = False
    while e is not None:
        # The "want" errors only say that TLS was waiting for the connection.
        if isinstance(e, ssl.SSLError) and not isinstance(e, (ssl.SSLWantReadError, ssl.SSLWantWriteError)):
            return _is_tls_damage(e)
        if isinstance(e, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
            transient = True
        e = e.__cause__ or e.__context__
    return transient


def _is_tls_damage(e: ssl.SSLError) -> bool:
    """Whether the connection broke, as opposed to TLS being refused (untrusted certificate, no TLS at all)."""
    return (isinstance(e, (ssl.SSLEOFError, ssl.SSLZeroReturnError, ssl.SSLSyscallError))
            or any(words in str(e) for words in _TLS_DAMAGE))


# Pages =====


def _shape_error(detail: str) -> GitHubError:
    return GitHubError(f"inconsistent paginated response shape: {detail}")


def _join_pages(pages: list[Any]) -> Any:
    """Lists are joined. In objects, list fields are joined and the rest comes from the first page: GitHub repeats
    collection-wide values such as `total_count` on every page. A list field may be null on some pages."""
    kind = type(pages[0])
    if kind not in (list, dict):
        raise _shape_error(f"page 0 is {kind.__name__}")
    for i, page in enumerate(pages):
        if type(page) is not kind:
            raise _shape_error(f"page {i} is {type(page).__name__}, page 0 is {kind.__name__}")
    if kind is list:
        return [item for page in pages for item in page]
    joined = dict(pages[0])
    for key in dict.fromkeys(k for page in pages for k, v in page.items() if isinstance(v, list)):
        joined[key] = []
        for i, page in enumerate(pages):
            values = page.get(key)
            if not isinstance(values, (list, type(None))):
                raise _shape_error(f"{key!r} on page {i} is {type(values).__name__}")
            joined[key] += values or []
    return joined
