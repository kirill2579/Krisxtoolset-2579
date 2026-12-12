"""Unit and opt-in native tests for the dedicated reverse-proxy role."""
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
from ansible.errors import AnsibleFilterError
from jinja2 import Environment

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("proxy_filter", ROOT / "plugins/filter/nginx_proxy.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def vhost(host="app.example.test", **overrides):
    return {"server_name": [host], "listen": 8080, "locations": [
        {"location": "/", "upstream": "app"},
        {"location": "/reports/", "upstream": "app"},
    ], **overrides}


def plan(servers=None, **kwargs):
    return module.proxy_plan(servers or [vhost()], kwargs.get("formats", {}),
                             kwargs.get("timeouts", {}), kwargs.get("acls", {}), kwargs.get("headers", {}))


def render(servers, config, backend=8090, webroot=""):
    environment = Environment(trim_blocks=True)
    environment.filters["dictsort"] = lambda values: sorted(values.items())
    template = environment.from_string((ROOT / "roles/nginx_proxy/templates/nginx.conf.j2").read_text())
    return template.render(ansible_managed="test", nginx_proxy_vhost_file="example",
                           nginx_proxy_error_pages=True, nginx_proxy_conf=servers,
                           nginx_proxy_health={"listen": servers[0]["listen"], "path": "/health"},
                           nginx_proxy_upstreams={"app": {"servers": [
                               {"address": "127.0.0.1", "port": backend}]}},
                           nginx_proxy_acme_webroot=webroot, _nginx_proxy_plan=config)


def test_old_vars_keep_behavior():
    servers = [vhost()]
    data = plan(servers)
    assert data["timeouts"] == {"connect": "5s", "send": "60s", "read": "60s"}
    conf = render(servers, data)
    assert conf.count("proxy_pass http://app;") == 2
    assert "proxy_hide_header" not in conf and "geo " not in conf and "log_format " not in conf
    assert "proxy_intercept_errors off;" in conf


def test_policy_is_atomic_and_timeouts_merge():
    acls = {"ops": ["192.0.2.11", "2001:db8::/32"]}
    server = vhost(timeouts={"connect": "2s"}, locations=[
        {"location": "/", "upstream": "app"},
        {"location": "/reports/", "upstream": "app", "timeouts": {"read": "120s"},
         "response_headers": {"hide": ["X-App-Node", "X-Powered-By"]}},
    ])
    data = plan([server], acls=acls, timeouts={"send": "30s"},
                headers={"hide": ["X-App-Node"], "allow_by_acl": "ops"})
    root, reports = data["servers"][0]["locations"]
    assert root["timeouts"] == {"connect": "2s"}
    assert reports["timeouts"] == {"connect": "2s", "read": "120s"}
    assert root["response_headers"][0]["variable"]
    assert all(h["variable"] is None for h in reports["response_headers"])
    assert data["acls"]["ops"] == ["192.0.2.11/32", "2001:db8::/32"]
    assert len(data["header_maps"]) == 1


@pytest.mark.parametrize("options", [
    {"timeouts": {"read": "30s;"}},
    {"timeouts": {"connect": "76s"}},
    {"acls": {"ops": ["0.0.0.0/0"]}},
    {"acls": {"ops": ["192.0.2.10/24"]}},
    {"acls": {"ops": ["::1%eth0"]}},
    {"acls": {"ops": ["::1"], "OPS": ["192.0.2.10"]}},
    {"headers": {"hide": ["X-App", "x-app"]}},
    {"headers": {"hide": ["X-App;"]}},
    {"headers": {"hide": ["X-App"], "allow_by_acl": "missing"}},
    {"headers": {"hide": ["Set-Cookie"], "allow_by_acl": "ops"}, "acls": {"ops": ["127.0.0.1"]}},
    {"headers": {"hide": ["X-Accel-Redirect"], "allow_by_acl": "ops"}, "acls": {"ops": ["127.0.0.1"]}},
    {"formats": {"combined": {"format": "$status"}}},
    {"formats": {"bad": {"format": "hello\nworld"}}},
])
def test_invalid_settings(options):
    with pytest.raises(AnsibleFilterError):
        plan(**options)


@pytest.mark.parametrize("kwargs", [
    {"access_log": {"format": "missing"}}, {"maintenance": {"mode": True}},
    {"maintenance": {"mode": "auto"}}, {"maintenance": {"mode": "json", "retry_after": True}},
])
def test_invalid_server_settings(kwargs):
    with pytest.raises(AnsibleFilterError):
        plan([vhost(**kwargs)])


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class Upstream(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("X-App-Node", "backend-1")
        self.send_header("X-Powered-By", "backend")
        self.end_headers()
        self.wfile.write(b"upstream")

    def log_message(self, *args):
        pass


def test_native_upstream_policy_and_maintenance(tmp_path):
    nginx = os.environ.get("TEST_NGINX") or shutil.which("nginx")
    if not nginx:
        pytest.skip("Nginx binary not available")
    openssl = shutil.which("openssl")
    if not openssl:
        pytest.skip("OpenSSL binary not available")
    port = free_port()
    tls_port = free_port()
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-days", "1", "-subj", "/CN=html.example.test",
                    "-keyout", str(key), "-out", str(cert)],
                   check=True, capture_output=True)
    backend = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    thread = threading.Thread(target=backend.serve_forever, daemon=True)
    thread.start()
    format_policy = {"format": '{"host":"$host","status":$status,"node":"$upstream_http_x_app_node"}',
                     "escape": "json"}
    servers = [vhost(listen=port, access_log={"format": "test_json"}, locations=[
        {"location": "/", "upstream": "app"},
        {"location": "/reports/", "upstream": "app", "response_headers": {"hide": ["X-Powered-By"]}},
    ]), vhost("html.example.test", listen=port, maintenance={"mode": "html"},
              tls={"listen": tls_port, "certificate": str(cert),
                   "certificate_key": str(key), "redirect_http": True}),
        vhost("api.example.test", listen=port, maintenance={"mode": "json", "retry_after": 15})]
    conf = render(servers, plan(servers, acls={"ops": ["127.0.0.1"]},
                  formats={"test_json": format_policy},
                  headers={"hide": ["X-App-Node"], "allow_by_acl": "ops"}),
                  backend.server_port, str(tmp_path))
    token = tmp_path / ".well-known/acme-challenge/test"
    token.parent.mkdir(parents=True)
    token.write_text("token")
    config = tmp_path / "nginx.conf"
    config.write_text(conf.replace("user www-data;", "")
                          .replace("worker_processes auto;", "worker_processes 1;")
                          .replace("pid /run/nginx.pid;", "pid nginx.pid;")
                          .replace("/var/log/nginx/", f"{tmp_path}/")
                          .replace("http {", "http {\n  client_body_temp_path client;\n"
                                   "  proxy_temp_path proxy;\n  fastcgi_temp_path fastcgi;\n"
                                   "  uwsgi_temp_path uwsgi;\n  scgi_temp_path scgi;"))
    flags = [nginx, "-p", str(tmp_path) + "/", "-c", str(config)]
    process = None
    try:
        subprocess.run(flags + ["-t"], check=True, capture_output=True, text=True)
        process = subprocess.Popen(flags + ["-g", "daemon off;"], stderr=subprocess.PIPE)
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=.1):
                    break
            except OSError:
                time.sleep(.02)
        def request(host, path="/", source="127.0.0.1"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2, source_address=(source, 0))
            try:
                conn.request("GET", path, headers={"Host": host, "X-Forwarded-For": "127.0.0.1"})
                resp = conn.getresponse()
                return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
            finally:
                conn.close()
        assert request("app.example.test")[1]["x-app-node"] == "backend-1"
        assert "x-app-node" not in request("app.example.test", source="127.0.0.2")[1]
        assert "x-powered-by" not in request("app.example.test", "/reports/")[1]
        status, headers, body = request("html.example.test")
        assert status == 503 and headers["content-type"].startswith("text/html")
        assert headers["retry-after"] == "30" and b"Maintenance in Progress" in body
        status, headers, body = request("api.example.test", "/reports/")
        assert status == 503 and headers["content-type"] == "application/json"
        assert headers["retry-after"] == "15" and headers["cache-control"] == "no-store"
        assert json.loads(body)["error"] == "maintenance"
        assert request("api.example.test", "/health")[0] == 200
        assert request("html.example.test", "/.well-known/acme-challenge/test")[2] == b"token"
        tls_context = ssl.create_default_context(cafile=str(cert))
        with socket.create_connection(("127.0.0.1", tls_port), timeout=2) as sock:
            with tls_context.wrap_socket(sock, server_hostname="html.example.test") as channel:
                channel.sendall(b"GET /reports/ HTTP/1.1\r\nHost: html.example.test\r\nConnection: close\r\n\r\n")
                with http.client.HTTPResponse(channel) as response:
                    response.begin()
                    assert response.status == 503
                    assert b"Maintenance in Progress" in response.read()
        assert any(line.startswith("{") and json.loads(line)["host"] == "app.example.test"
                   for line in (tmp_path / "access.log").read_text().splitlines())
    finally:
        if process:
            process.terminate()
            process.communicate(timeout=5)
        backend.shutdown()
        backend.server_close()
