"""Bounded HTTP(S) reads of untrusted public websites, never internal services.

DNS answers are checked together, then sockets connect to those exact IPs. HTTP Host and
HTTPS certificate/SNI checks still use the original hostname. Environment proxies, cookies,
and application API credentials are not used for website requests.
"""

import gzip
from concurrent.futures import Future, TimeoutError
import http.client
import io
import ipaddress
from itertools import zip_longest
import socket
import threading
import time
import zlib
from urllib.parse import quote, urljoin, urlsplit, urlunsplit

import idna
import requests

MAX_WEB_BYTES = 5 * 1024 * 1024
MAX_REDIRECTS = 5
USER_AGENT = "ElevenlabsBot/1.0"
# OS DNS lookups cannot be cancelled. Bound their number even when they outlive a fetch.
DNS_SLOTS = threading.BoundedSemaphore(4)
# Transition mechanisms can embed IPv4 destinations inside apparently public IPv6 IPs.
NON_PUBLIC_NETWORKS = tuple(map(ipaddress.ip_network, (
    "192.0.0.0/24", "192.88.99.0/24", "64:ff9b::/96", "64:ff9b:1::/48",
    "2001::/32", "2002::/16",
)))


class WebsiteError(requests.RequestException):
    """A website is unsafe, unavailable, or exceeds the fetch limits."""


def _require_public_ip(ip):
    if (not ip.is_global or ip.is_multicast or ip.is_reserved
            or any(ip in network for network in NON_PUBLIC_NETWORKS if ip.version == network.version)):
        raise WebsiteError("Only public websites are supported; private or special-use addresses are not allowed.")


def normalize_url(url):
    """Parse without DNS: reject unsafe schemes, authorities and literal private IPs."""
    if not url or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url) or "\\" in url:
        raise WebsiteError("Enter a public HTTP or HTTPS website address.")
    if url.startswith("//"):
        url = "https:" + url
    elif "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
        if (parts.scheme not in ("http", "https") or not host or "%" in host
                or parts.username is not None or parts.password is not None or port == 0):
            raise ValueError("invalid authority")
        if not host.isascii():
            # Match Requests' modern IDNA handling; IDNA 2003 silently changes faß.de
            # into the different domain fass.de instead of xn--fa-hia.de.
            host = idna.encode(host, uts46=True).decode("ascii")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            try:
                # inet_aton only parses: reject legacy forms such as 127.1 and 2130706433
                # without DNS, too. Public names are checked when the worker fetches them.
                ip = ipaddress.ip_address(socket.inet_ntoa(socket.inet_aton(host)))
            except OSError:
                ip = None
        if ip is not None:
            _require_public_ip(ip)
            host = str(ip)
        if host.rstrip(".") == "localhost" or host.rstrip(".").endswith(".localhost"):
            raise WebsiteError("Only public websites are supported; localhost is not allowed.")
        authority = f"[{host}]" if ":" in host else host
        if port is not None:
            authority += f":{port}"
        return urlunsplit((parts.scheme, authority, quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~"),
                           quote(parts.query, safe="/%?:@!$&'()*+,;=-._~"), ""))
    except (ValueError, UnicodeError) as e:
        raise WebsiteError("Enter a public HTTP or HTTPS website address without login credentials.") from e


def public_addresses(host, port, timeout=10):
    if not DNS_SLOTS.acquire(blocking=False):
        raise WebsiteError("Website DNS lookups are busy. Please try again shortly.")
    result = Future()

    def resolve():
        try:
            result.set_result(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
        except Exception as e:
            result.set_exception(e)
        finally:
            DNS_SLOTS.release()

    # Daemon threads cannot hold up worker shutdown. They only resolve names; a late
    # result never opens a socket or resumes a fetch whose caller already timed out.
    thread = threading.Thread(target=resolve, daemon=True)
    try:
        thread.start()
    except Exception:
        DNS_SLOTS.release()
        raise
    try:
        addresses = result.result(timeout=timeout)
    except TimeoutError as e:
        raise WebsiteError("The website DNS lookup timed out.") from e
    if not addresses:
        raise WebsiteError("The website address has no public IP addresses.")
    for _, _, _, _, address in addresses:
        _require_public_ip(ipaddress.ip_address(address[0]))
    return addresses


def validate_public_url(url):
    url = normalize_url(url)
    parts = urlsplit(url)
    try:
        public_addresses(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except OSError as e:
        raise WebsiteError(f"We couldn't find a website at {parts.hostname}. Check the address for typos.") from e
    return url


def _connect_public(address, timeout, source_address=None):
    # HTTPConnection and HTTPSConnection use this socket factory. Do not pass the hostname
    # to socket.create_connection: that would do a second, unchecked DNS lookup (rebinding).
    deadline = time.monotonic() + timeout
    addresses = public_addresses(*address, timeout=timeout)
    families = [[a for a in addresses if a[0] == family] for family in (socket.AF_INET6, socket.AF_INET)]
    if addresses[0][0] == socket.AF_INET:
        families.reverse()
    candidates = [a for pair in zip_longest(*families) for a in pair if a is not None][:8]
    error = None
    for family, kind, protocol, _, target in candidates:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WebsiteError("The website connection timed out.")
        sock = socket.socket(family, kind, protocol)
        try:
            # Give alternate IPv4/IPv6 addresses a chance within the shared budget.
            sock.settimeout(min(3, remaining))
            sock.connect(target)
            sock.settimeout(max(0.001, deadline - time.monotonic()))
            return sock
        except OSError as e:
            sock.close()
            error = e
    raise WebsiteError("Could not connect to the public website.") from error


class _DeadlineReader(io.RawIOBase):
    """Apply the shared deadline to every read, including header/chunk parsing loops."""

    def __init__(self, sock, deadline):
        self.sock, self.deadline = sock, deadline
        # Keep a socket-file reference: HTTPConnection closes its own reference as soon
        # as a Connection: close response's headers arrive, before its body is read.
        self.stream = sock.makefile("rb", buffering=0)

    def readable(self):
        return True

    def readinto(self, buffer):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise WebsiteError("The website request timed out.")
        self.sock.settimeout(remaining)
        return self.stream.readinto(buffer)

    def close(self):
        try:
            self.stream.close()
        finally:
            super().close()


class _DeadlineResponse(http.client.HTTPResponse):
    def __init__(self, sock, *, deadline, **kwargs):
        super().__init__(sock, **kwargs)
        stream = _DeadlineReader(sock, deadline)
        self.fp.close()
        self.fp = io.BufferedReader(stream)


def decompress_gzip(content, max_bytes=MAX_WEB_BYTES):
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(content)) as stream:
            result = stream.read(max_bytes + 1)
    except (OSError, EOFError, zlib.error) as e:
        raise WebsiteError("The website returned invalid compressed content.") from e
    if len(result) > max_bytes:
        raise WebsiteError("The website response is too large.")
    return result


def fetch_public(url, *, follow_redirects=True, max_bytes=MAX_WEB_BYTES, timeout=30):
    """Return a requests.Response with a capped, decoded body. Each hop is checked afresh.

    DNS, connections, headers, bodies and redirects share an elapsed budget. A timed-out
    OS DNS lookup may finish in a bounded daemon thread, but cannot start an HTTP request.
    """
    current = normalize_url(url)
    deadline = time.monotonic() + timeout
    try:
        for hop in range(MAX_REDIRECTS + 1):
            parts = urlsplit(current)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise WebsiteError("The website request timed out.")
            connection_type = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
            connection = connection_type(parts.hostname, parts.port, timeout=min(10, remaining))
            # Keep the original host on HTTPSConnection for certificate validation and SNI.
            connection._create_connection = _connect_public
            connection.response_class = lambda sock, **kwargs: _DeadlineResponse(sock, deadline=deadline, **kwargs)
            try:
                path = urlunsplit(("", "", parts.path, parts.query, ""))
                connection.connect()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WebsiteError("The website request timed out.")
                connection.sock.settimeout(remaining)
                connection.request("GET", path, headers={"Host": parts.netloc, "User-Agent": USER_AGENT,
                                                         "Accept-Encoding": "gzip", "Connection": "close"})
                with connection.getresponse() as response:
                    result = requests.Response()
                    result.status_code, result.reason, result.url = response.status, response.reason, current
                    result.headers = requests.structures.CaseInsensitiveDict(response.getheaders())
                    result.encoding = requests.utils.get_encoding_from_headers(result.headers)
                    redirect = response.status in (301, 302, 303, 307, 308) and result.headers.get("Location")
                    if redirect:
                        result._content = b""
                        if not follow_redirects:
                            return result
                        if hop == MAX_REDIRECTS:
                            raise WebsiteError("The website redirected too many times.")
                        current = normalize_url(urljoin(current, result.headers["Location"]))
                        continue
                    body = bytearray()
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise WebsiteError("The website request timed out.")
                        chunk = response.read1(min(65536, max_bytes + 1 - len(body)))
                        body.extend(chunk)
                        if len(body) > max_bytes:
                            raise WebsiteError("The website response is too large.")
                        if not chunk or response.isclosed():
                            break
                    if response.length not in (None, 0):
                        raise WebsiteError("The website response ended before it was complete.")
                    encoding = result.headers.get("Content-Encoding", "identity").lower()
                    if encoding not in ("identity", "gzip"):
                        raise WebsiteError("The website returned an unsupported content encoding.")
                    result._content = decompress_gzip(body, max_bytes) if encoding == "gzip" else bytes(body)
                    return result
            finally:
                connection.close()
    except WebsiteError:
        raise
    except (OSError, ValueError, http.client.HTTPException) as e:
        raise WebsiteError("Could not read the public website.") from e

