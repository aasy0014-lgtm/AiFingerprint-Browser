"""离线回归：python scripts/proxy_diagnostics_test.py -v"""

import json
import os
import socket
import ssl
import sys
import tempfile
import unittest
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import proxy_test

_ASYNC_CLIENT = httpx.AsyncClient
_IP = "192.0.2.42"
_PROXY = {"scheme": "http", "host": "192.0.2.10", "port": 8080}
_PRIVATE_TEXT = "fixture-secret-not-for-output"
_REFRESH_HOST = "refresh.example.test"
_REFRESH_URL = f"https://{_REFRESH_HOST}/update?token={_PRIVATE_TEXT}"


class _TimedOutBody(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"{"
        raise httpx.ReadTimeout(_PRIVATE_TEXT)


def _mock_client(handler):
    def create(**kwargs):
        kwargs.pop("proxy", None)
        kwargs["trust_env"] = False
        return _ASYNC_CLIENT(transport=httpx.MockTransport(handler), **kwargs)

    return patch.object(httpx, "AsyncClient", side_effect=create)


def _geo_reply(request, first_https, second_https):
    if request.url.scheme == "http":
        return httpx.Response(200, json={"status": "success", "query": _IP})
    case = first_https if request.url.host == "ipwho.is" else second_https
    if case == "no_response":
        raise httpx.ConnectError(_PRIVATE_TEXT)
    if case == "invalid":
        return httpx.Response(200, text=_PRIVATE_TEXT)
    if case == "body_timeout":
        return httpx.Response(200, stream=_TimedOutBody())
    return httpx.Response(case, text=_PRIVATE_TEXT)


@contextmanager
def _loopback_server(*, connect_status=407, forward_status=200, tls=None, tunnel_tls=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _reply(self, status, body=b""):
            self.send_response(status, _PRIVATE_TEXT)
            self.send_header("Content-Length", str(len(body)))
            if status == 407:
                self.send_header("Proxy-Authenticate", 'Basic realm="fixture"')
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/update?"):
                self._reply(204)
            else:
                body = json.dumps({"status": "success", "query": _IP}).encode()
                self._reply(forward_status, body)

        def do_CONNECT(self):
            if tunnel_tls is not None:
                self.send_response(200)
                self.end_headers()
                try:
                    with tunnel_tls.wrap_socket(self.connection, server_side=True):
                        pass
                except ssl.SSLError:
                    pass  # The probe is expected to reject the fixture certificate.
                return
            self._reply(connect_status)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        if tls is not None:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        serving = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        serving.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            serving.join()


def _untrusted_tls_server(directory):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "fixture.invalid")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .sign(key, hashes.SHA256()))
    cert_path = directory / "cert.pem"
    key_path = directory / "key.pem"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ))
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(cert_path, key_path)
    return tls


def _local_endpoints(port):
    return [
        (f"http://127.0.0.1:{port}/geo", lambda data: {"exit_ip": data["query"]}),
        (f"https://127.0.0.1:{port}/geo", lambda data: {"exit_ip": data["query"]}),
    ]


class ProxyDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_responses_and_geo_errors_are_independent(self):
        cases = [
            (429, 429, True, True, None, "HTTP 429"),
            ("invalid", "body_timeout", True, True, None, "ReadTimeout"),
            (429, "no_response", True, True, "https_provider_partial_failure", "ConnectError"),
            ("no_response", "no_response", False, False, "https_connect_failed", "ConnectError"),
        ]
        for first, second, https_ok, ok, warning, error_type in cases:
            with self.subTest(first=first, second=second):
                with _mock_client(lambda req: _geo_reply(req, first, second)):
                    result = await proxy_test.test_proxy(None)
                self.assertIs(result["https_ok"], https_ok)
                self.assertIs(result["ok"], ok)
                self.assertEqual(result["transport_warning"], warning)
                self.assertEqual(len(result["transport_errors"]), (first, second).count("no_response"))
                self.assertEqual(result["exit_ip"], _IP)
                self.assertIn(error_type, str(result["geo_errors"]))
                self.assertNotIn(_PRIVATE_TEXT, str(result))

    async def test_https_response_without_valid_exit_data(self):
        with _mock_client(lambda req: httpx.Response(
            200, json={"status": "success", "query": "not-an-ip"},
        )):
            result = await proxy_test.test_proxy(None)
        self.assertTrue(result["https_ok"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["geo_sources"], 0)
        self.assertIn("未取得可用的出口数据", result["error"])

    async def test_https_not_tested(self):
        http_only = proxy_test._PROVIDERS[:1]
        with patch.object(proxy_test, "_PROVIDERS", http_only), _mock_client(
            lambda req: _geo_reply(req, 429, 429),
        ):
            result = await proxy_test.test_proxy(None)
        self.assertIsNone(result["https_ok"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["exit_ip"], _IP)
        self.assertEqual(result["transport_warning"], "https_not_tested")

    async def test_proxy_setup_error_is_not_a_connection_failure(self):
        with patch.object(httpx, "AsyncClient", side_effect=httpx.InvalidURL(_PRIVATE_TEXT)):
            result = await proxy_test.test_proxy(proxy_test.ProxyConfig(**_PROXY))
        self.assertFalse(result["ok"])
        self.assertIsNone(result["https_ok"])
        self.assertEqual(result["transport_warning"], "https_not_tested")
        self.assertEqual(result["transport_errors"], [])
        self.assertNotIn(_PRIVATE_TEXT, str(result))

    async def test_readiness_distinguishes_transport_from_the_exit_comparison(self):
        from app.readiness import _check_independent_proxy

        cases = [
            ((429, 429), "pass", "HTTP 429"),
            ((429, "no_response"), "warn", "部分"),
            (("no_response", "no_response"), "fail", "均未返回响应"),
        ]
        for (first, second), status, detail in cases:
            with self.subTest(first=first, second=second):
                with _mock_client(lambda req: _geo_reply(req, first, second)):
                    transport, path = await _check_independent_proxy(_PROXY, _IP)
                self.assertEqual(transport["status"], status)
                self.assertIn(detail, transport["detail"] + path["detail"])
                self.assertEqual(path["status"], "pass")
        with patch.object(proxy_test, "_PROVIDERS", []):
            transport, path = await _check_independent_proxy(_PROXY, "")
        self.assertEqual(transport["status"], "warn")
        self.assertIn("未运行 HTTPS 探测", transport["detail"])
        self.assertEqual(path["status"], "warn")

    async def _refresh(self, handler=None, configured_proxy=_PROXY, *, refresh_url=_REFRESH_URL):
        from app import main

        audit = Mock()
        async with _ASYNC_CLIENT(
            transport=httpx.ASGITransport(app=main.app),
            base_url="http://testserver",
        ) as client:
            with (
                _mock_client(handler) if handler is not None else nullcontext(),
                patch.object(main, "audit", audit),
                patch.object(main, "PROXY_REFRESH_ALLOWED_HOSTS", {urlsplit(refresh_url).hostname}),
                patch.object(main.security, "load_settings", return_value={}),
                patch.object(main.security, "get_proxy_refresh_url", return_value=refresh_url),
                patch.object(main.security, "get_global_proxy", return_value=configured_proxy),
            ):
                response = await client.post("/api/v1/proxy/refresh")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["code"], 0)
        self.assertNotIn(_PRIVATE_TEXT, response.text)
        self.assertNotIn(_PRIVATE_TEXT, repr(audit.call_args))
        return response.json()["data"]

    async def test_refresh_success_with_failed_probe_preserves_diagnostics(self):
        def handler(request):
            if request.url.host == _REFRESH_HOST:
                return httpx.Response(200, text=_PRIVATE_TEXT)
            return _geo_reply(request, "no_response", "no_response")

        result = await self._refresh(handler)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status_code"], 200)
        self.assertEqual(result["response_bytes"], len(_PRIVATE_TEXT))
        self.assertFalse(result["probe_ok"])
        self.assertFalse(result["https_ok"])
        self.assertEqual(result["exit_ip"], _IP)
        self.assertEqual(len(result["transport_errors"]), 2)
        self.assertEqual(len(result["geo_errors"]), 2)
        self.assertIn("均未返回响应", result["probe_error"])

    async def test_refresh_with_rate_limited_geo_endpoints(self):
        def handler(request):
            if request.url.host == _REFRESH_HOST:
                return httpx.Response(204)
            return _geo_reply(request, 429, 429)

        result = await self._refresh(handler)
        self.assertTrue(result["ok"])
        self.assertEqual(result["status_code"], 204)
        self.assertTrue(result["probe_ok"])
        self.assertTrue(result["https_ok"])
        self.assertEqual(result["exit_ip"], _IP)
        self.assertEqual(result["transport_errors"], [])
        self.assertEqual(len(result["geo_errors"]), 2)
        self.assertTrue(all("HTTP 429" in error for error in result["geo_errors"]))

    async def test_refresh_without_global_proxy_does_not_probe(self):
        handler = Mock(return_value=httpx.Response(204))
        result = await self._refresh(handler, configured_proxy=None)
        self.assertTrue(result["ok"])
        self.assertIsNone(result["probe_ok"])
        self.assertIsNone(result["https_ok"])
        self.assertIn("未探测", result["transport_detail"])
        handler.assert_called_once()

    async def test_refresh_provider_errors_do_not_start_probe(self):
        cases = [
            (httpx.Response(429, text=_PRIVATE_TEXT), 429, "HTTP 429"),
            (httpx.Response(200, stream=_TimedOutBody()), 200, "ReadTimeout"),
            (httpx.ConnectError(_PRIVATE_TEXT), None, "ConnectError"),
        ]
        for reply, status, error_type in cases:
            with self.subTest(status=status):
                handler = (Mock(side_effect=reply) if isinstance(reply, Exception)
                           else Mock(return_value=reply))
                result = await self._refresh(handler)
                self.assertFalse(result["ok"])
                self.assertEqual(result["status_code"], status)
                self.assertIsNone(result["probe_ok"])
                self.assertIsNone(result["https_ok"])
                self.assertIn(error_type, result["error"])
                handler.assert_called_once()

    async def test_closed_tcp_port_reports_connection_refused(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]

        with patch.object(proxy_test, "_PROVIDERS", _local_endpoints(port)):
            probe = await proxy_test.test_proxy(None, timeout=2)
        self.assertIs(probe["https_ok"], False)
        self.assertIn("TCP 连接被拒绝", probe["error"])
        result = await self._refresh(
            refresh_url=f"http://127.0.0.1:{port}/update?token={_PRIVATE_TEXT}",
        )
        self.assertFalse(result["ok"])
        self.assertIsNone(result["probe_ok"])
        self.assertIn("TCP 连接被拒绝", result["error"])

    async def test_connect_status_surfaces_in_proxy_test_refresh_and_readiness(self):
        from app import main
        from app.readiness import _check_independent_proxy

        for status, detail in (
            (407, "代理要求认证（CONNECT HTTP 407）"),
            (503, "代理隧道建立失败（CONNECT HTTP 503）"),
        ):
            with self.subTest(status=status), _loopback_server(connect_status=status) as port:
                configured = {**_PROXY, "host": "127.0.0.1", "port": port}
                refresh_url = f"http://127.0.0.1:{port}/update?token={_PRIVATE_TEXT}"
                with patch.object(proxy_test, "_PROVIDERS", _local_endpoints(port)):
                    async with _ASYNC_CLIENT(
                        transport=httpx.ASGITransport(app=main.app),
                        base_url="http://testserver",
                    ) as client:
                        with patch.object(main.security, "load_settings", return_value={}):
                            response = await client.post(
                                "/api/v1/proxy/test", json={"proxy": configured, "timeout": 2},
                            )
                    self.assertEqual(response.status_code, 200)
                    self.assertNotIn(_PRIVATE_TEXT, response.text)
                    probe = response.json()["data"]
                    self.assertIs(probe["https_ok"], False)
                    self.assertEqual(probe["exit_ip"], _IP)
                    self.assertIn(detail, probe["error"])
                    self.assertEqual(probe["transport_errors"], [f"127.0.0.1: {detail}"])

                    refreshed = await self._refresh(
                        configured_proxy=configured, refresh_url=refresh_url,
                    )
                    self.assertTrue(refreshed["ok"])
                    self.assertEqual(refreshed["status_code"], 204)
                    self.assertIs(refreshed["probe_ok"], False)
                    self.assertEqual(refreshed["exit_ip"], _IP)
                    self.assertIn(detail, refreshed["probe_error"])

                    transport, path = await _check_independent_proxy(configured, _IP)
                    self.assertEqual(transport["status"], "fail")
                    self.assertIn(detail, transport["detail"])
                    self.assertEqual(path["status"], "pass")
                    self.assertNotIn(_PRIVATE_TEXT, repr([transport, path]))

    async def test_http_forward_and_connect_authentication_are_separate(self):
        with _loopback_server(forward_status=407) as port:
            configured = proxy_test.ProxyConfig(**{**_PROXY, "host": "127.0.0.1", "port": port})
            with patch.object(proxy_test, "_PROVIDERS", _local_endpoints(port)):
                probe = await proxy_test.test_proxy(configured, timeout=2)
        self.assertIs(probe["https_ok"], False)
        self.assertEqual(probe["geo_sources"], 0)
        self.assertEqual(probe["geo_errors"], [
            "127.0.0.1: 代理要求认证（HTTP 407）",
            "127.0.0.1: 代理要求认证（CONNECT HTTP 407）",
        ])
        self.assertNotIn(_PRIVATE_TEXT, str(probe))

    async def test_untrusted_tls_certificate_reports_verification_failure(self):
        with tempfile.TemporaryDirectory(prefix="fpwb-tls-fixture-") as directory:
            tls = _untrusted_tls_server(Path(directory))
            with _loopback_server(tls=tls) as port:
                https_only = _local_endpoints(port)[1:]
                with patch.object(proxy_test, "_PROVIDERS", https_only):
                    probe = await proxy_test.test_proxy(None, timeout=2)
                result = await self._refresh(
                    refresh_url=f"https://127.0.0.1:{port}/update?token={_PRIVATE_TEXT}",
                )
        self.assertIs(probe["https_ok"], False)
        self.assertIn("TLS 证书校验失败", probe["error"])
        self.assertFalse(result["ok"])
        self.assertIsNone(result["status_code"])
        self.assertIsNone(result["probe_ok"])
        self.assertIn("TLS 证书校验失败", result["error"])

    async def test_untrusted_tls_after_successful_connect_is_not_a_tunnel_failure(self):
        with tempfile.TemporaryDirectory(prefix="fpwb-tls-fixture-") as directory:
            with _loopback_server(tunnel_tls=_untrusted_tls_server(Path(directory))) as port:
                configured = proxy_test.ProxyConfig(**{**_PROXY, "host": "127.0.0.1", "port": port})
                with patch.object(proxy_test, "_PROVIDERS", _local_endpoints(port)):
                    probe = await proxy_test.test_proxy(configured, timeout=2)
        self.assertIs(probe["https_ok"], False)
        self.assertEqual(probe["exit_ip"], _IP)
        self.assertIn("TLS 证书校验失败", probe["error"])
        self.assertNotIn("代理隧道建立失败", probe["error"])

    async def test_proxy_error_without_connect_status_stays_generic(self):
        def fail(request):
            raise httpx.ProxyError(f"407 {_PRIVATE_TEXT}")

        with _mock_client(fail):
            probe = await proxy_test.test_proxy(proxy_test.ProxyConfig(**_PROXY))
        self.assertIn("ProxyError", probe["error"])
        self.assertNotIn("407", probe["error"])
        self.assertNotIn(_PRIVATE_TEXT, str(probe))


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="fpwb-proxy-test-") as home:
        with patch.dict(os.environ, {"FPWB_HOME": home}):
            unittest.main()
