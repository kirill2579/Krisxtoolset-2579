"""Validate policy input and exercise actual HAProxy routing when available."""
import http.client
import importlib.util
import json
import os
import shutil
import socket
import ssl
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml
from ansible.errors import AnsibleFilterError
from jinja2 import Environment

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("haproxy_filter", ROOT / "plugins/filter/haproxy_proxy.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def example_plan():
    cfg = yaml.safe_load((ROOT / "examples/haproxy_proxy.yml").read_text())[0]["vars"]
    return (cfg["haproxy_proxy_frontend"], cfg["haproxy_proxy_upstreams"],
            cfg["haproxy_proxy_conf"], {}, {}, None)


def render(plan):
    template = Environment(trim_blocks=True).from_string(
        (ROOT / "roles/haproxy_proxy/templates/haproxy.cfg.j2").read_text())
    return template.render(ansible_managed="test", _haproxy_proxy_plan=plan)


def test_example():
    plan = module.plan(*example_plan())
    config = render(plan)
    assert "http-check send meth GET uri /ready ver HTTP/1.1 hdr Host app.example.test" in config
    assert "http-check expect rstatus ^(200|204)$" in config
    assert "default-server inter 3s fall 3 rise 2" in config
    assert "server node2 192.0.2.12:80 check" in config
    assert "bind 127.0.0.1:8080" in config


@pytest.mark.parametrize("field, value", [
    ("host", "app.test\nbackend x"), ("path", "/x #a"),
    ("expected_statuses", [200, "204"]), ("expected_statuses", []),
    ("expected_statuses", [200, 200]), ("rise", False), ("interval", "0s"),
])
def test_check_validation(field, value):
    args = example_plan()
    args[1]["app"]["health_check"][field] = value
    with pytest.raises(AnsibleFilterError):
        module.plan(*args)


def test_reject_missing_upstream_and_bad_acl():
    args = example_plan()
    args[2][0]["upstream"] = "missing"
    with pytest.raises(AnsibleFilterError):
        module.plan(*args)
    args = example_plan()
    args[2][0]["response_headers"]["allow_by_acl"] = "missing"
    with pytest.raises(AnsibleFilterError):
        module.plan(*args)


class Backend(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/ready":
            self.send_response(self.server.readiness if self.headers["Host"] == "app.example.test" else 400)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("X-App-Node", self.server.marker)
        self.end_headers()
        self.wfile.write(self.server.marker.encode())

    def log_message(self, *args):
        pass


def test_native_switches_backends_and_keeps_maintenance(tmp_path):
    haproxy = os.environ.get("TEST_HAPROXY") or shutil.which("haproxy")
    if not haproxy:
        pytest.skip("HAProxy binary not available")
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("OpenSSL binary not available")
    certificate, key = tmp_path / "tls.crt", tmp_path / "key.pem"
    subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-days", "1", "-subj", "/CN=html.example.test",
                    "-keyout", str(key), "-out", str(certificate)],
                   check=True, capture_output=True)
    pem = tmp_path / "site.pem"
    pem.write_bytes(certificate.read_bytes() + key.read_bytes())
    with socket.socket() as tls_socket:
        tls_socket.bind(("127.0.0.1", 0))
        tls_port = tls_socket.getsockname()[1]
    backends = [ThreadingHTTPServer(("127.0.0.1", 0), Backend) for _ in range(2)]
    process = None
    for server, marker, readiness in zip(backends, ("one", "two"), (204, 302)):
        server.marker, server.readiness = marker, readiness
        threading.Thread(target=server.serve_forever, daemon=True).start()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    def request(host="app.example.test", path="/", source="127.0.0.1"):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1, source_address=(source, 0))
        try:
            conn.request("GET", path, headers={"Host": host, "X-Forwarded-For": "127.0.0.1"})
            response = conn.getresponse()
            return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
        finally:
            conn.close()

    def wait_for(test):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                if test():
                    return
            except OSError:
                pass
            time.sleep(.04)
        pytest.fail("HAProxy did not reach the expected state")

    try:
        endpoints = [{"address": "127.0.0.1", "port": server.server_port} for server in backends]
        plan = module.plan({"port": port, "acme_backend": "acme",
                            "tls": {"port": tls_port, "certificate": str(pem)}}, {
            "app": {"servers": endpoints, "health_check": {
                "host": "app.example.test", "path": "/ready", "expected_statuses": [200, 204],
                "interval": "100ms", "fall": 2, "rise": 2}},
            "acme": {"servers": endpoints[:1]},
        }, [
            {"server_name": ["app.example.test"], "upstream": "app",
             "response_headers": {"hide": ["X-App-Node"], "allow_by_acl": "ops"}},
            {"server_name": ["html.example.test"], "maintenance": {"mode": "html"}},
            {"server_name": ["api.example.test"], "maintenance": {"mode": "json", "retry_after": 20}},
        ], {}, {"ops": ["127.0.0.1"]}, "status=%ST total_ms=%Ta backend=%b server=%s")
        cfg = tmp_path / "haproxy.cfg"
        cfg.write_text(render(plan).replace("    user haproxy\n    group haproxy\n", ""))
        flags = [haproxy, "-f", str(cfg)]
        validation = subprocess.run(flags + ["-c"], capture_output=True, text=True)
        assert validation.returncode == 0, validation.stderr
        assert "[WARNING]" not in validation.stderr, validation.stderr
        process = subprocess.Popen(flags + ["-db"], stdout=subprocess.DEVNULL)
        wait_for(lambda: all(request()[2] == b"one" for _ in range(4)))
        assert request()[1]["x-app-node"] == "one"
        assert "x-app-node" not in request(source="127.0.0.2")[1]
        backends[0].readiness, backends[1].readiness = 503, 200
        wait_for(lambda: all(request()[2] == b"two" for _ in range(4)))
        backends[0].readiness, backends[1].readiness = 200, 503
        wait_for(lambda: all(request()[2] == b"one" for _ in range(4)))
        backends[0].readiness = 503
        wait_for(lambda: request()[0] == 503)
        assert request("html.example.test")[0] == 503
        assert b"Maintenance in Progress" in request("html.example.test")[2]
        status, headers, body = request("api.example.test")
        assert status == 503 and headers["retry-after"] == "20"
        assert headers["content-type"] == "application/json" and headers["cache-control"] == "no-store"
        assert json.loads(body)["error"] == "maintenance"
        assert request("api.example.test", "/health")[0] == 200
        assert request("html.example.test", "/.well-known/acme-challenge/test")[2] == b"one"
        assert request("unknown.example.test")[0] == 404
        ctx = ssl.create_default_context(cafile=str(certificate))
        with socket.create_connection(("127.0.0.1", tls_port), timeout=1) as sock:
            with ctx.wrap_socket(sock, server_hostname="html.example.test") as channel:
                channel.sendall(b"GET / HTTP/1.1\r\nHost: html.example.test\r\nConnection: close\r\n\r\n")
                with http.client.HTTPResponse(channel) as response:
                    response.begin()
                    assert response.status == 503
                    assert b"Maintenance in Progress" in response.read()
    finally:
        if process is not None:
            process.terminate()
            process.wait(timeout=5)
        for server in backends:
            server.shutdown()
            server.server_close()
