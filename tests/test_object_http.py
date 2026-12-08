from concurrent.futures import CancelledError, ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from dataclasses import replace
import io
from pathlib import Path
import socket
import select
import shutil
import ssl
import subprocess
import threading
import time

import pytest

from app.object_http import ObjectReadPool, ObjectTransportError, configured_origins, origin


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.accepted = 0
        self.seen = []
        self.guard = threading.Lock()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.redirect = None

    def get_request(self):
        value = super().get_request()
        with self.guard:
            self.accepted += 1
        return value

    def handle_error(self, request, client_address):
        # Expected client aborts are part of cancellation/limit tests.
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_GET(self):
        with self.server.guard:
            self.server.seen.append((self.path, self.client_address[1],
                                     self.headers.get("Cookie"), self.headers.get("Authorization"),
                                     self.headers.get("Referer")))
        path = self.path.split("?", 1)[0]
        if path == "/redirect":
            self.send_response(302)
            self.send_header("Location", self.server.redirect)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/header-wait":
            self.server.entered.set()
            self.server.release.wait(3)
        self.send_response(200)
        self.send_header("Set-Cookie", "ignored=synthetic")
        if path == "/huge":
            self.send_header("Content-Length", "999999999")
            self.end_headers()
            return
        if path == "/chunked":
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"3\r\nabc\r\n0\r\n\r\n")
            self.wfile.flush()
            return
        if path.startswith("/size/"):
            size = int(path.rsplit("/", 1)[1])
            self.send_header("Content-Length", str(size))
            self.end_headers()
            self.wfile.write(b"x" * size)
            self.wfile.flush()
            return
        if path == "/no-length":
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"x" * 300)
            self.close_connection = True
            return
        self.send_header("Content-Length", "6" if path != "/truncated" else "8")
        if path == "/close-body-wait":
            self.send_header("Connection", "close")
        self.end_headers()
        if path in {"/truncated", "/body-wait", "/close-body-wait"}:
            self.wfile.write(b"abc")
            self.wfile.flush()
            if path != "/truncated":
                self.server.entered.set()
                self.server.release.wait(3)
            self.close_connection = True
            return
        self.wfile.write(b"abcdef")
        self.wfile.flush()
        if path == "/stale":
            # Close without telling the client, as an idle proxy may do.
            self.close_connection = True


@pytest.fixture
def server(monkeypatch):
    for key in tuple(os.environ):
        if key.lower().endswith("_proxy"):
            monkeypatch.delenv(key, raising=False)
    value = Server()
    thread = threading.Thread(target=value.serve_forever, daemon=True)
    thread.start()
    try:
        yield value, "http://127.0.0.1:" + str(value.server_port)
    finally:
        value.release.set()
        value.shutdown()
        value.server_close()
        thread.join(timeout=2)


def read(pool, url, limit=256):
    with pool.open(url, timeout=2, max_bytes=limit) as stream:
        chunks = []
        while chunk := stream.read(17):
            chunks.append(chunk)
        return b"".join(chunks)


def test_two_workers_reuse_two_connections_and_preserve_signed_query(server):
    srv, url = server
    barrier = threading.Barrier(2)
    with ObjectReadPool(configured_origins(url)) as pool:
        def worker(number):
            with pool.open(url + "/data?ticket=same%2Fsigned&worker=" + str(number), timeout=2, max_bytes=256) as body:
                barrier.wait(timeout=2)
                assert body.read(17) == b"abcdef"
                assert body.read(17) == b""
            for _ in range(4):
                assert read(pool, url + "/data?ticket=same%2Fsigned&worker=" + str(number)) == b"abcdef"
        with ThreadPoolExecutor(max_workers=2) as workers:
            list(workers.map(worker, [1, 2]))
        assert len(pool.connections) == 2 and len(pool.idle) == 2
    assert srv.accepted == 2 and len(srv.seen) == 10
    assert all("ticket=same%2Fsigned" in row[0] for row in srv.seen)
    assert all(row[2:] == (None, None, None) for row in srv.seen)


def test_separate_jobs_never_keep_account_connections_or_cookies(server):
    srv, url = server
    for account in ("account-a", "account-b"):
        with ObjectReadPool(configured_origins(url)) as pool:
            assert read(pool, url + "/data?ticket=" + account) == b"abcdef"
        assert not pool.connections and not pool.idle
    assert srv.accepted == 2
    assert all(row[2:] == (None, None, None) for row in srv.seen)


@pytest.mark.parametrize("value", ["http://unknown.invalid/x", "http://u:p@127.0.0.1/x", "file:///private", "http://127.0.0.1/x#fragment", "http://127.0.0.1/x\r\nInjected: value"])
def test_wrong_origins_and_ambiguous_urls_are_denied_without_request(server, value):
    srv, url = server
    with ObjectReadPool(configured_origins(url)) as pool:
        with pytest.raises(ObjectTransportError):
            read(pool, value)
    assert srv.accepted == 0


def test_approved_redirects_are_bounded_and_unapproved_redirect_never_connects(server):
    srv, url = server
    srv.redirect = "/data?ticket=synthetic%2Fnew"
    with ObjectReadPool(configured_origins(url)) as pool:
        assert read(pool, url + "/redirect?ticket=original") == b"abcdef"
        assert srv.seen[-1][0] == "/data?ticket=synthetic%2Fnew"
        srv.redirect = "/redirect"
        before = len(srv.seen)
        with pytest.raises(ObjectTransportError):
            read(pool, url + "/redirect")
        assert len(srv.seen) - before == 4
        srv.redirect = "http://unapproved.invalid/private?ticket=never-send"
        with pytest.raises(ObjectTransportError):
            read(pool, url + "/redirect")
        assert not pool.busy


def test_truncation_is_not_retried_or_returned_as_a_complete_file(server):
    srv, url = server
    with ObjectReadPool(configured_origins(url)) as pool:
        with pytest.raises(ObjectTransportError, match="truncated"):
            read(pool, url + "/truncated")
        assert len(srv.seen) == 1 and not pool.connections
        assert read(pool, url + "/data") == b"abcdef"


@pytest.mark.parametrize("path", ["/huge", "/no-length"])
def test_header_and_stream_size_limits_discard_connection(server, path):
    srv, url = server
    with ObjectReadPool(configured_origins(url)) as pool:
        with pytest.raises(ObjectTransportError, match="file limit"):
            read(pool, url + path)
        assert not pool.connections


@pytest.mark.parametrize("size,accepted", [(0, True), (255, True), (256, True), (257, False)])
def test_exact_limit_boundary_and_empty_objects(server, size, accepted):
    srv, url = server
    with ObjectReadPool(configured_origins(url)) as pool:
        if accepted:
            assert read(pool, url + "/size/" + str(size)) == b"x" * size
        else:
            with pytest.raises(ObjectTransportError):
                read(pool, url + "/size/" + str(size))
            assert not pool.connections


def test_read_failure_poison_prevents_caught_errors_from_reusing_stream(server):
    srv, url = server
    with ObjectReadPool(configured_origins(url)) as pool:
        with pool.open(url + "/no-length", timeout=2, max_bytes=256) as stream:
            with pytest.raises(ObjectTransportError):
                stream.read(300)
            with pytest.raises(ObjectTransportError):
                stream.read(1)
        assert not pool.connections


def test_chunked_complete_eof_is_required_for_connection_reuse(server):
    srv, url = server
    with ObjectReadPool(configured_origins(url)) as pool:
        assert read(pool, url + "/chunked") == b"abc"
        assert read(pool, url + "/data") == b"abcdef"
    assert srv.accepted == 1


def test_stale_connection_get_retries_once_before_body(server):
    srv, url = server
    with ObjectReadPool(configured_origins(url)) as pool:
        assert read(pool, url + "/stale") == b"abcdef"
        assert read(pool, url + "/data") == b"abcdef"
    assert srv.accepted == 2
    assert [row[0] for row in srv.seen] == ["/stale", "/data"]


@pytest.mark.parametrize("path", ["/header-wait", "/body-wait", "/close-body-wait"])
def test_cancellation_interrupts_headers_and_body_and_releases_fds(server, path):
    srv, url = server
    cancel = threading.Event()
    with ObjectReadPool(configured_origins(url), cancelled=cancel.is_set) as pool:
        with ThreadPoolExecutor(max_workers=1) as worker:
            future = worker.submit(read, pool, url + path)
            assert srv.entered.wait(timeout=1)
            start = time.monotonic()
            cancel.set()
            with pytest.raises(CancelledError):
                future.result(timeout=1)
            assert time.monotonic() - start < 1
        assert not pool.connections
    assert not pool.thread.is_alive()


@pytest.mark.parametrize("path", ["/header-wait", "/body-wait", "/close-body-wait"])
def test_total_deadline_interrupts_headers_and_body_without_cancellation(server, path):
    srv, url = server
    with ObjectReadPool(configured_origins(url)) as pool:
        started = time.monotonic()
        with pytest.raises(ObjectTransportError):
            with pool.open(url + path, timeout=0.15, max_bytes=256) as stream:
                while stream.read(17):
                    pass
        assert time.monotonic() - started < 1
        assert not pool.connections


def test_cancel_exactly_after_headers_releases_the_borrowed_connection(server, monkeypatch):
    from app import object_http as module
    _, url = server
    cancelled = threading.Event()
    with ObjectReadPool(configured_origins(url), cancelled=cancelled.is_set) as pool:
        original = module._HTTPConnection.getresponse
        headers_received = threading.Event()
        def completed_headers(connection):
            response = original(connection)
            headers_received.set()
            cancelled.set()
            return response
        monkeypatch.setattr(module._HTTPConnection, "getresponse", completed_headers)
        with pytest.raises(CancelledError):
            read(pool, url + "/data")
        assert headers_received.is_set() and not pool.connections and not pool.busy


def test_partial_consumption_discards_connection_and_repeated_jobs_close_fds(server):
    srv, url = server
    baseline = len(list(Path("/proc/self/fd").iterdir()))
    for _ in range(12):
        with ObjectReadPool(configured_origins(url)) as pool:
            with pool.open(url + "/data", timeout=2, max_bytes=256) as stream:
                assert stream.read(1) == b"a"
            assert not pool.connections
            assert read(pool, url + "/data") == b"abcdef"
        assert not pool.connections
    # Server handler threads may briefly own their accepted side. Wait for
    # their EOF observation before asserting the process-wide descriptor set.
    deadline = time.monotonic() + 1
    while len(list(Path("/proc/self/fd").iterdir())) > baseline and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(list(Path("/proc/self/fd").iterdir())) == baseline


def test_tls_defaults_require_certificate_and_hostname_verification(server):
    import ssl
    _, url = server
    with ObjectReadPool(configured_origins(url)) as pool:
        assert pool.context.check_hostname
        assert pool.context.verify_mode == ssl.CERT_REQUIRED


def test_judge_flag_default_off_keeps_existing_transport(server, tmp_path, monkeypatch):
    from app import executor as module
    srv, url = server
    monkeypatch.delenv("JUDGE_OBJECT_HTTP_REUSE", raising=False)
    runner = module.JudgeExecutor(tmp_path / "work", sandbox_mode="local")
    def judged(self, job, *_):
        assert not hasattr(self, "_object_http_pool")
        return [self._read_object_bytes(job["url"], "", max_bytes=256) for _ in range(2)]
    monkeypatch.setattr(module.JudgeExecutor, "_judge", judged)
    assert runner.judge({"url": url + "/data"}) == [b"abcdef", b"abcdef"]
    assert srv.accepted == 2


def test_judge_pool_lifetime_is_separate_for_two_accounts(server, tmp_path, monkeypatch):
    from app import executor as module
    srv, url = server
    monkeypatch.setenv("JUDGE_OBJECT_HTTP_REUSE", "true")
    monkeypatch.setattr(module, "settings", replace(module.settings, internal_api_base_url=url + "/api"))
    pools = []
    def judged(self, job, *_):
        pools.append(self._object_http_pool)
        return [self._read_object_bytes(job["url"], "", max_bytes=256) for _ in range(3)]
    monkeypatch.setattr(module.JudgeExecutor, "_judge", judged)
    runner = module.JudgeExecutor(tmp_path / "work", sandbox_mode="local")
    for account in ("first", "second"):
        assert runner.judge({"url": url + "/data?ticket=" + account}) == [b"abcdef"] * 3
        assert not pools[-1].connections and pools[-1].closed
    assert pools[0] is not pools[1] and not hasattr(runner, "_object_http_pool")
    assert srv.accepted == 2


def test_judge_exception_closes_idle_connections_and_watcher(server, tmp_path, monkeypatch):
    from app import executor as module
    _, url = server
    monkeypatch.setenv("JUDGE_OBJECT_HTTP_REUSE", "true")
    monkeypatch.setattr(module, "settings", replace(module.settings, internal_api_base_url=url + "/api"))
    pools = []
    def judged(self, job, *_):
        pools.append(self._object_http_pool)
        assert self._read_object_bytes(job["url"], "", max_bytes=256) == b"abcdef"
        raise RuntimeError("synthetic judge failure")
    monkeypatch.setattr(module.JudgeExecutor, "_judge", judged)
    runner = module.JudgeExecutor(tmp_path / "work", sandbox_mode="local")
    with pytest.raises(RuntimeError, match="synthetic judge failure"):
        runner.judge({"url": url + "/data"}, cancelled=lambda: False)
    assert pools[0].closed and not pools[0].connections and not pools[0].thread.is_alive()


def test_truncated_native_spool_is_removed_before_any_actor_can_read_it(server, tmp_path, monkeypatch):
    from app import executor as module
    _, url = server
    monkeypatch.setattr(module, "settings", replace(module.settings, internal_api_base_url=url + "/api"))
    runner = module.JudgeExecutor(tmp_path / "work", sandbox_mode="local")
    case = dict(display_order=1, input_url=url + "/truncated?ticket=PRIVATE_SYNTHETIC", input_storage_key="input")
    with ObjectReadPool(configured_origins(url)) as pool:
        runner._object_http_pool = pool
        with pytest.raises(ObjectTransportError) as error:
            runner._spool_case_text(tmp_path / "job", case, "input")
        assert "PRIVATE_SYNTHETIC" not in str(error.value)
        assert not (tmp_path / "job/.case-inputs/001/input.raw").exists()
        assert "_native_input_path" not in case


def test_approved_proxy_installation_uses_existing_unpooled_reader(server, tmp_path, monkeypatch):
    from app import executor as module
    _, url = server
    runner = module.JudgeExecutor(tmp_path / "work", sandbox_mode="local")
    seen = []
    def legacy(target, timeout):
        seen.append((target, timeout))
        return io.BytesIO(b"proxy-reader")
    monkeypatch.setattr(module, "urlopen", legacy)
    with ObjectReadPool(configured_origins(url)) as pool:
        runner._object_http_pool = pool
        monkeypatch.setattr(pool, "has_proxy", lambda target: True)
        assert runner._read_object_bytes(url + "/data?ticket=exact%2Fquery", "", max_bytes=256) == b"proxy-reader"
        assert not pool.connections
    assert seen == [(url + "/data?ticket=exact%2Fquery", 20)]


def test_real_tls_rejects_untrusted_cert_and_preserves_configured_ca(tmp_path, monkeypatch):
    executable = shutil.which("openssl")
    if executable is None:
        pytest.skip("OpenSSL CLI is only needed for the ephemeral test certificate")
    for key in tuple(os.environ):
        if key.lower().endswith("_proxy"):
            monkeypatch.delenv(key, raising=False)
    certificate, private_key = tmp_path / "test-cert.pem", tmp_path / "test-key.pem"
    result = subprocess.run([executable, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-days", "1", "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost",
        "-keyout", str(private_key), "-out", str(certificate)], capture_output=True, timeout=10)
    assert result.returncode == 0
    private_key.chmod(0o600)
    certificate.chmod(0o600)
    value = Server()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, private_key)
    value.socket = context.wrap_socket(value.socket, server_side=True)
    thread = threading.Thread(target=value.serve_forever, daemon=True)
    thread.start()
    url = "https://127.0.0.1:" + str(value.server_port)
    try:
        with ObjectReadPool(configured_origins(url)) as pool:
            with pytest.raises(ObjectTransportError):
                read(pool, url + "/data?ticket=synthetic")
        assert not value.seen
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
        with ObjectReadPool(configured_origins(url)) as pool:
            assert read(pool, url + "/data") == b"abcdef"
            assert read(pool, url + "/data") == b"abcdef"
        assert value.accepted == 1
    finally:
        value.release.set()
        value.shutdown()
        value.server_close()
        thread.join(timeout=2)


def test_allowlist_can_include_five_origins_but_job_uses_at_most_four(server):
    first, first_url = server
    others = [Server() for _ in range(4)]
    threads = [threading.Thread(target=value.serve_forever, daemon=True) for value in others]
    for thread in threads:
        thread.start()
    urls = [first_url] + ["http://127.0.0.1:" + str(value.server_port) for value in others]
    try:
        with ObjectReadPool(configured_origins(first_url, ",".join(urls[1:]))) as pool:
            assert len(pool.allowed_origins) == 5
            for url in urls[:4]:
                assert read(pool, url + "/data") == b"abcdef"
                assert len(pool.connections) <= 2
            with pytest.raises(ObjectTransportError, match="origin count"):
                read(pool, urls[4] + "/data")
            assert len(pool.origins) == 4 and others[-1].accepted == 0
    finally:
        for value in others:
            value.release.set()
            value.shutdown()
            value.server_close()
        for thread in threads:
            thread.join(timeout=2)


@pytest.mark.parametrize("phase", ["tcp", "tls"])
def test_cancellation_interrupts_new_connection_before_http_headers(phase):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(0 if phase == "tcp" else 1)
    listener.settimeout(2)
    address = listener.getsockname()
    release, entered, cancelled = threading.Event(), threading.Event(), threading.Event()
    peers, thread = [], None
    if phase == "tcp":
        # Keep the Linux loopback accept queue full. The next TCP handshake
        # stays pending without contacting an external blackhole or firewall.
        peers.append(socket.create_connection(address, timeout=0.5))
        probe = socket.socket()
        probe.setblocking(False)
        probe.connect_ex(address)
        _, writable, _ = select.select([], [probe], [], 0.05)
        probe.close()
        if writable:
            for peer in peers:
                peer.close()
            listener.close()
            pytest.skip("This platform does not expose a bounded loopback backlog blackhole")
    else:
        def blackhole():
            try:
                peer, _ = listener.accept()
                peers.append(peer)
                peer.settimeout(1)
                # Seeing ClientHello proves wrap_socket has already detached
                # the old raw socket while TLS handshake is still incomplete.
                if peer.recv(4096):
                    entered.set()
                release.wait(2)
            except OSError:
                pass
        thread = threading.Thread(target=blackhole, daemon=True)
        thread.start()
    url = ("https" if phase == "tls" else "http") + "://127.0.0.1:" + str(address[1])
    workers = ThreadPoolExecutor(max_workers=1)
    pool = ObjectReadPool(configured_origins(url), cancelled=cancelled.is_set)
    future = workers.submit(read, pool, url + "/data")
    try:
        if phase == "tls":
            assert entered.wait(1)
        else:
            deadline = time.monotonic() + 1
            while not pool.busy and time.monotonic() < deadline:
                time.sleep(0.005)
            assert pool.busy and not future.done()
        started = time.monotonic()
        cancelled.set()
        with pytest.raises(CancelledError):
            future.result(timeout=0.75)
        assert time.monotonic() - started < 0.75
        assert not pool.connections
    finally:
        release.set()
        for peer in peers:
            try:
                peer.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            peer.close()
        listener.close()
        pool.close()
        workers.shutdown(wait=True)
        if thread is not None:
            thread.join(timeout=2)


def test_total_connect_deadline_is_shared_by_all_resolved_addresses(monkeypatch):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(0)
    address = listener.getsockname()
    filler = socket.create_connection(address, timeout=0.5)
    probe = socket.socket()
    probe.setblocking(False)
    probe.connect_ex(address)
    _, writable, _ = select.select([], [probe], [], 0.05)
    probe.close()
    if writable:
        filler.close()
        listener.close()
        pytest.skip("This platform does not expose a bounded loopback backlog blackhole")
    original = socket.getaddrinfo
    def addresses(host, port, *args, **kwargs):
        if host == "synthetic.invalid":
            return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)] * 4
        return original(host, port, *args, **kwargs)
    monkeypatch.setattr(socket, "getaddrinfo", addresses)
    url = "http://synthetic.invalid:" + str(address[1])
    try:
        with ObjectReadPool(configured_origins(url)) as pool:
            started = time.monotonic()
            with pytest.raises(ObjectTransportError):
                with pool.open(url + "/data", timeout=0.15, max_bytes=256) as stream:
                    stream.read(1)
            assert time.monotonic() - started < 0.45
            assert not pool.connections
    finally:
        filler.close()
        listener.close()


def test_cancel_between_raw_socket_detach_and_tls_handshake_closes_socket(server, monkeypatch):
    srv, http_url = server
    url = http_url.replace("http://", "https://")
    cancelled, detached = threading.Event(), threading.Event()
    original = ssl.SSLContext.wrap_socket
    def wrap(context, sock, *args, **kwargs):
        assert kwargs["do_handshake_on_connect"] is False
        wrapped = original(context, sock, *args, **kwargs)
        assert sock.fileno() == -1 and wrapped.fileno() >= 0
        detached.set()
        cancelled.set()
        return wrapped
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap)
    with ObjectReadPool(configured_origins(url), cancelled=cancelled.is_set) as pool:
        with pytest.raises(CancelledError):
            read(pool, url + "/data")
        assert detached.is_set() and not pool.connections and not pool.busy
    assert not srv.seen
