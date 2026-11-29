#!/usr/bin/env python3
"""Serve the static iPad browser compatibility fixture; no telemetry or uploads."""

from __future__ import annotations

import argparse
import ipaddress
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FIXTURE = Path(__file__).with_name("index.html")


class FixtureHandler(BaseHTTPRequestHandler):
    server_version = "LocalCompatFixture/1.0"
    sys_version = ""
    protocol_version = "HTTP/1.0"

    def _send_fixture(self, include_body: bool) -> None:
        if self.path not in ("/", "/index.html"):
            self.send_error(404)
            return
        body = FIXTURE.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
            "connect-src 'none'; img-src 'none'; base-uri 'none'; form-action 'none'; "
            "frame-ancestors 'none'",
        )
        self.end_headers()
        if include_body:
            self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._send_fixture(include_body=True)

    def do_HEAD(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self._send_fixture(include_body=False)

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API
        self.send_error(405, "Fixture is read-only")

    def log_message(self, format: str, *args: object) -> None:
        # Avoid retaining device IPs, paths, or other request metadata.
        return


def lan_ipv4_addresses() -> list[str]:
    found: set[str] = set()
    try:
        for address in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = address[4][0]
            if not ipaddress.ip_address(ip).is_loopback:
                found.add(ip)
    except OSError:
        pass
    return sorted(found)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765, help="HTTP port (default: 8765)")
    parser.add_argument(
        "--lan",
        action="store_true",
        help="also expose the read-only fixture on the local network for a connected iPad",
    )
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")

    host = "0.0.0.0" if args.lan else "127.0.0.1"
    try:
        server = ThreadingHTTPServer((host, args.port), FixtureHandler)
    except OSError as exc:
        print(f"无法启动本地测试页：{exc}")
        return 1

    print("只提供本目录内的静态测试页；无上传接口、无外部请求、无访问日志。")
    if args.lan:
        addresses = lan_ipv4_addresses()
        if addresses:
            for address in addresses:
                print(f"请在同一局域网的 iPad Chrome 打开：http://{address}:{args.port}/")
        else:
            print(f"请在 iPad Chrome 打开：http://<本机局域网IP>:{args.port}/")
        print("关闭服务请按 Ctrl-C。")
    else:
        print(f"本机预览：http://127.0.0.1:{args.port}/")
        print("iPad 真机测试请在确认网络环境后使用 --lan。")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n测试页服务已停止。")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
