"""Bounded, job-owned HTTP downloads without cookies or shared connections.

Only trusted, explicitly configured HTTP origins can enter this transport.
Signed paths and query strings remain opaque. No URL/headers/body are logged.
"""
from collections import deque
from concurrent.futures import CancelledError
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import http.client
import select
import socket
import ssl
import sys
from threading import Condition, Event, Thread
import time
from urllib.parse import urljoin, urlsplit
from urllib.request import getproxies, proxy_bypass


class ObjectTransportError(OSError):
    """A sanitized infrastructure failure, never participant output."""


class _HTTPConnection(http.client.HTTPConnection):
    def connect(self):
        if self._tunnel_host is not None:
            raise ObjectTransportError("Proxy downloads require the legacy transport")
        self.sock = self._owned_connect()


class _HTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        if self._tunnel_host is not None:
            raise ObjectTransportError("Proxy downloads require the legacy transport")
        raw = self._owned_connect()
        wrapped = None
        try:
            raw.setblocking(False)
            # Standard wrap_socket with its default handshake hides the new
            # SSL socket until connect returns. Own it before any TLS IO.
            wrapped = self._context.wrap_socket(raw, server_hostname=self.host,
                                                do_handshake_on_connect=False)
            self.sock = wrapped
            self._owned_handshake(wrapped)
        except BaseException:
            if wrapped is not None:
                wrapped.close()
            raw.close()
            self.sock = None
            self._owned_check()
            raise


def origin(value):
    try:
        parsed = urlsplit(value)
        if (not value.isascii() or parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or parsed.fragment or "\\" in value
                or any(ord(character) <= 32 or ord(character) == 127 for character in value)):
            raise ValueError
        port = parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 80)
        if not 1 <= port <= 65535:
            raise ValueError
        return parsed.scheme, parsed.hostname.lower(), port
    except (ValueError, TypeError, AttributeError):
        raise ObjectTransportError("Object URL origin is invalid") from None


def configured_origins(api_base, public_origins="", extra_origins=""):
    values = [api_base]
    for source in (public_origins, extra_origins):
        values.extend(value.strip() for value in source.split(",") if value.strip())
    result = frozenset(origin(value) for value in values)
    if not result or len(result) > 16:
        raise ObjectTransportError("Object origin configuration is invalid")
    return result


@dataclass(eq=False)
class _Connection:
    origin: tuple
    client: http.client.HTTPConnection
    used_at: float = 0
    transport_socket: socket.socket | None = None
    deadline: float = 0
    poisoned: bool = False


class _Response:
    def __init__(self, pool, connection, response, deadline, max_bytes):
        self.pool, self.connection, self.response = pool, connection, response
        self.deadline, self.max_bytes = deadline, max_bytes
        self.total, self.complete, self.failed = 0, False, False
        values = response.headers.get_all("Content-Length", [])
        encoding = response.headers.get_all("Transfer-Encoding", [])
        if len(values) > 1 or len(encoding) > 1 or (values and encoding):
            raise ObjectTransportError("Object response framing is invalid")
        self.expected = None
        if values:
            value = values[0]
            if not value.isascii() or not value.isdecimal():
                raise ObjectTransportError("Object response length is invalid")
            try:
                self.expected = int(value)
            except ValueError:
                raise ObjectTransportError("Object response length is invalid") from None
            if self.expected > max_bytes:
                raise ObjectTransportError("Object exceeds the file limit")
        if encoding and encoding[0].strip().lower() != "chunked":
            raise ObjectTransportError("Object response encoding is invalid")

    def read(self, size):
        if self.failed:
            raise ObjectTransportError("Object response cannot be reused after a failed read")
        try:
            return self._read(size)
        except BaseException:
            self.failed, self.complete = True, False
            raise

    def _read(self, size):
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ValueError("Object reads require a bounded size")
        self.pool.check(self.deadline)
        if size == 0:
            return b""
        try:
            self.connection.client.timeout = self.pool.remaining(self.deadline)
            sock = self.connection.client.sock or self.connection.transport_socket
            if sock is not None:
                sock.settimeout(self.connection.client.timeout)
            # An extra byte proves over-limit bodies even without a length.
            data = self.response.read(min(size, self.max_bytes + 1 - self.total))
        except (http.client.HTTPException, OSError, ValueError, AttributeError):
            self.pool.check(self.deadline)
            raise ObjectTransportError("Object body could not be read completely") from None
        self.pool.check(self.deadline)
        self.total += len(data)
        if self.total > self.max_bytes:
            raise ObjectTransportError("Object exceeds the file limit")
        if not data:
            if self.expected is not None and self.total != self.expected:
                raise ObjectTransportError("Object body was truncated")
            self.complete = True
        return data


class ObjectReadPool:
    """At most two connections and four used origins for exactly one job.

Only stale idle connections may retry, once, before any response body is
returned. Partial/truncated bodies always fail and discard their connection.
    """
    def __init__(self, allowed_origins, *, cancelled=None, max_connections=2,
                 max_origins=4, idle_seconds=15):
        if (not 1 <= max_connections <= 2 or not 1 <= max_origins <= 4
                or not 0 < idle_seconds <= 30):
            raise ValueError("Object connection pool limits are invalid")
        self.allowed_origins = frozenset(allowed_origins)
        if not self.allowed_origins or len(self.allowed_origins) > 16:
            raise ValueError("Object origin limits are invalid")
        self.cancelled = cancelled
        self.max_connections, self.max_origins = max_connections, max_origins
        self.idle_seconds = idle_seconds
        self.condition, self.stop, self.cancelled_latched = Condition(), Event(), Event()
        self.connections, self.busy, self.idle, self.origins = set(), set(), deque(), set()
        self.closed = False
        self.context = ssl.create_default_context()
        self.context.set_alpn_protocols(["http/1.1"])
        self.thread = Thread(target=self._watch_cancel, name="judge-object-lifetime", daemon=True)
        self.thread.start()

    def validate(self, url):
        value = origin(url)
        if value not in self.allowed_origins:
            raise ObjectTransportError("Object URL origin is not approved")
        return value

    def has_proxy(self, url):
        value = self.validate(url)
        # Preserve the previous urllib transport for explicitly approved
        # installations which rely on a proxy. It receives no pooled state.
        proxies = getproxies()
        return bool((proxies.get(value[0]) or proxies.get("all")) and not proxy_bypass(value[1]))

    def remaining(self, deadline):
        value = deadline - time.monotonic()
        if value <= 0:
            raise ObjectTransportError("Object read deadline expired")
        return value

    def check(self, deadline):
        if self.cancelled_latched.is_set() or (self.cancelled is not None and self.cancelled()):
            self.cancelled_latched.set()
            raise CancelledError()
        if self.closed:
            raise ObjectTransportError("Object connection pool is closed")
        return self.remaining(deadline)

    @staticmethod
    def _abort(connection):
        sock = connection.client.sock or connection.transport_socket
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        connection.client.close()

    def _watch_cancel(self):
        while not self.stop.wait(0.05):
            try:
                abort = self.cancelled is not None and self.cancelled()
            except BaseException:
                abort = True
            if abort:
                self.cancelled_latched.set()
            with self.condition:
                values = [value for value in self.busy if abort or value.deadline <= time.monotonic()]
                for value in values:
                    value.poisoned = True
                self.condition.notify_all()
            for value in values:
                try:
                    self._abort(value)
                except (OSError, ValueError):
                    pass

    def _wait_socket(self, item, sock, *, read=False, write=False):
        while True:
            remaining = self.check(item.deadline)
            readable, writable, exceptional = select.select(
                [sock] if read else [], [sock] if write else [], [sock], min(0.05, remaining))
            self.check(item.deadline)
            if readable or writable or exceptional:
                return

    def _connect_socket(self, item):
        self.check(item.deadline)
        _, host, port = item.origin
        # getaddrinfo uses the same OS resolver as the old stdlib transport.
        # All TCP addresses below share one deadline, never one per address.
        addresses = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        if not addresses or len(addresses) > 16:
            raise ObjectTransportError("Object address resolution is invalid")
        self.check(item.deadline)
        pending = {errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, errno.EINTR}
        for family, kind, protocol, _, address in addresses:
            self.check(item.deadline)
            sock = socket.socket(family, kind, protocol)
            item.client.sock = item.transport_socket = sock
            try:
                sock.setblocking(False)
                self.check(item.deadline)
                if item.client.source_address:
                    sock.bind(item.client.source_address)
                result = sock.connect_ex(address)
                if result in pending:
                    self._wait_socket(item, sock, read=True, write=True)
                    result = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                if result not in (0, errno.EISCONN):
                    raise OSError(result, "Object TCP connection failed")
                self.check(item.deadline)
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.settimeout(self.remaining(item.deadline))
                return sock
            except BaseException as error:
                sock.close()
                if item.client.sock is sock:
                    item.client.sock = None
                self.check(item.deadline)
                if not isinstance(error, OSError):
                    raise
        raise ObjectTransportError("Object TCP connection could not be established")

    def _handshake_socket(self, item, sock):
        item.client.sock = item.transport_socket = sock
        while True:
            self.check(item.deadline)
            try:
                sock.do_handshake()
                self.check(item.deadline)
                sock.settimeout(self.remaining(item.deadline))
                return
            except ssl.SSLWantReadError:
                self._wait_socket(item, sock, read=True)
            except ssl.SSLWantWriteError:
                self._wait_socket(item, sock, write=True)

    def _acquire(self, value, deadline):
        with self.condition:
            if value not in self.origins:
                if len(self.origins) >= self.max_origins:
                    raise ObjectTransportError("Object origin count exceeds the job limit")
                self.origins.add(value)
            while True:
                self.check(deadline)
                for item in list(self.idle):
                    if time.monotonic() - item.used_at >= self.idle_seconds:
                        self.idle.remove(item)
                        self.connections.remove(item)
                        item.client.close()
                same = next((item for item in self.idle if item.origin == value), None)
                if same is not None:
                    self.idle.remove(same)
                    self.busy.add(same)
                    same.deadline = deadline
                    return same, True
                if len(self.connections) >= self.max_connections and self.idle:
                    old = self.idle.popleft()
                    self.connections.remove(old)
                    old.client.close()
                if len(self.connections) < self.max_connections:
                    scheme, host, port = value
                    factory = _HTTPSConnection if scheme == "https" else _HTTPConnection
                    options = {"context": self.context} if scheme == "https" else {}
                    item = _Connection(value, factory(host, port, timeout=self.remaining(deadline), **options), deadline=deadline)
                    item.client._owned_connect = lambda: self._connect_socket(item)
                    item.client._owned_handshake = lambda sock: self._handshake_socket(item, sock)
                    item.client._owned_check = lambda: self.check(item.deadline)
                    self.connections.add(item)
                    self.busy.add(item)
                    return item, False
                self.condition.wait(min(0.05, self.remaining(deadline)))

    def _release(self, item, reusable=False):
        with self.condition:
            self.busy.discard(item)
            if item not in self.connections:
                reusable = False
            elif reusable and not self.closed and not item.poisoned:
                item.used_at = time.monotonic()
                self.idle.append(item)
            else:
                self.connections.remove(item)
                reusable = False
            self.condition.notify_all()
        if not reusable:
            item.client.close()

    @contextmanager
    def open(self, url, *, timeout, max_bytes):
        if not 0 < timeout <= 300 or not 0 <= max_bytes <= 128 * 1024**2:
            raise ValueError("Object read bounds are invalid")
        deadline = time.monotonic() + timeout
        current = url
        for hop in range(4):
            value = self.validate(current)
            self.check(deadline)
            parsed = urlsplit(current)
            target = parsed.path or "/"
            if parsed.query:
                target += "?" + parsed.query
            response = None
            for attempt in range(2):
                item, reused = self._acquire(value, deadline)
                try:
                    item.client.timeout = self.remaining(deadline)
                    if item.client.sock is not None:
                        item.client.sock.settimeout(item.client.timeout)
                    item.client.request("GET", target, headers={"Accept-Encoding": "identity",
                        "User-Agent": "Python-urllib/%d.%d" % sys.version_info[:2]})
                    item.transport_socket = item.client.sock
                    response = item.client.getresponse()
                    self.check(deadline)
                    break
                except (http.client.HTTPException, OSError):
                    if response is not None:
                        response.close()
                    self._release(item)
                    self.check(deadline)
                    if not reused or attempt:
                        raise ObjectTransportError("Object connection could not be established") from None
                except BaseException:
                    if response is not None:
                        response.close()
                    self._release(item)
                    raise
            if response.status in {301, 302, 303, 307, 308}:
                location = response.getheader("Location")
                response.close()
                self._release(item)
                if not location or hop >= 3:
                    raise ObjectTransportError("Object redirect limit was exceeded")
                following = urljoin(current, location)
                next_origin = self.validate(following)
                if value[0] == "https" and next_origin[0] != "https":
                    raise ObjectTransportError("Object redirect security downgrade was denied")
                # No Authorization/Cookie/Referer headers exist to propagate.
                current = following
                continue
            reader = None
            try:
                if response.status != 200:
                    raise ObjectTransportError("Object server did not accept the download")
                reader = _Response(self, item, response, deadline, max_bytes)
                yield reader
            finally:
                reusable = bool(reader is not None and reader.complete and not reader.failed and not response.will_close
                                and item.client.sock is not None)
                response.close()
                self._release(item, reusable)
            return

    def close(self):
        with self.condition:
            if self.closed:
                return
            self.closed = True
            self.stop.set()
            items = list(self.connections)
            self.connections.clear()
            self.busy.clear()
            self.idle.clear()
            self.condition.notify_all()
        for item in items:
            self._abort(item)
        if self.thread is not None:
            self.thread.join(timeout=1)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
