"""Validate and normalize a dedicated HAProxy HTTP configuration."""
import ipaddress
import re
from collections.abc import Mapping

from ansible.errors import AnsibleFilterError

LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DOMAIN = re.compile(rf"(?:{LABEL}\.)+{LABEL}")
ENDPOINT = re.compile(rf"{LABEL}(?:\.{LABEL})*")
ID = re.compile(r"[a-z][a-z0-9_]{0,62}")
PATH = re.compile(r"/[A-Za-z0-9_./~-]*")
DURATION = re.compile(r"([1-9][0-9]{0,7})(ms|s|m)")
HEADER = re.compile(r"X-(?:[A-Za-z0-9]+-)*[A-Za-z0-9]+", re.I)
TIMEOUTS = {"connect": "5s", "client": "60s", "server": "60s", "check": "3s",
            "http-request": "10s", "http-keep-alive": "10s"}


def reject(where, message):
    raise AnsibleFilterError(f"haproxy_proxy: {where}: {message}")


def obj(value, where, keys=None):
    if not isinstance(value, Mapping) or (keys is not None and value.keys() - set(keys)):
        reject(where, "invalid mapping or unknown option")
    return value


def seq(value, where):
    if not isinstance(value, (list, tuple)) or not value:
        reject(where, "expected a nonempty list")
    return value


def token(value, pattern, where):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        reject(where, "invalid value")
    return value


def integer(value, low, high, where):
    if type(value) is not int or not low <= value <= high:
        reject(where, f"expected an integer between {low} and {high}")
    return value


def duration(value, where):
    match = DURATION.fullmatch(value) if isinstance(value, str) else None
    if not match or int(match[1]) * {"ms": 1, "s": 1000, "m": 60000}[match[2]] > 3600000:
        reject(where, "expected a positive duration of at most 1h (units: ms, s, m)")
    return value


def ip_or_dns(value, where, bind=False):
    if isinstance(value, str) and "%" not in value:
        try:
            parsed = ipaddress.ip_address(value)
            if bind or (not parsed.is_unspecified and not parsed.is_multicast):
                return f"[{parsed}]" if parsed.version == 6 else str(parsed)
            reject(where, "backend cannot use unspecified or multicast addresses")
        except ValueError:
            if not bind and not re.fullmatch(r"[0-9.]+", value):
                return token(value, ENDPOINT, where)
    reject(where, "invalid listener or upstream address")


def plan(frontend, upstreams, vhosts, timeout_vars, acls, access_format):
    conf = obj(frontend, "frontend", {"address", "port", "tls", "health_path", "acme_backend"})
    address = ip_or_dns(conf.get("address", "127.0.0.1"), "listen address", bind=True)
    port = integer(conf.get("port", 8080), 1, 65535, "listen port")
    health_path = token(conf.get("health_path", "/health"), PATH, "local health path")
    if health_path == "/" or health_path.startswith("/.well-known/acme-challenge/"):
        reject("local health path", "must not use root or the ACME challenge prefix")
    tls = None
    if "tls" in conf:
        tls_cfg = obj(conf["tls"], "tls", {"port", "certificate"})
        pem = token(tls_cfg.get("certificate"), re.compile(r"/(?:[A-Za-z0-9_-][A-Za-z0-9_.-]*/)+[A-Za-z0-9_-][A-Za-z0-9_.-]*\.pem"), "PEM path")
        tls_port = integer(tls_cfg.get("port", 443), 1, 65535, "TLS port")
        if port == tls_port:
            reject("TLS port", "must differ from HTTP port")
        tls = {"port": tls_port, "certificate": pem}

    pools = {}
    for backend, value in obj(upstreams, "upstreams").items():
        token(backend, ID, "upstream name")
        value = obj(value, backend, {"servers", "health_check"})
        entries = []
        used = set()
        for server in seq(value.get("servers"), backend):
            server = obj(server, backend, {"address", "port"})
            endpoint = "{}:{}".format(ip_or_dns(server.get("address"), backend),
                                      integer(server.get("port"), 1, 65535, backend))
            if endpoint in used:
                reject(backend, "duplicate backend endpoint")
            used.add(endpoint)
            entries.append(endpoint)
        check = None
        if "health_check" in value:
            raw = obj(value["health_check"], backend, {"path", "host", "expected_statuses", "interval", "fall", "rise"})
            statuses = seq(raw.get("expected_statuses", [200]), backend)
            for status in statuses:
                integer(status, 200, 599, backend)
            if len(set(statuses)) != len(statuses) or len(statuses) > 20:
                reject(backend, "duplicate or too many check status codes")
            check = {
                "path": token(raw.get("path"), PATH, backend),
                "host": token(raw.get("host"), DOMAIN, backend),
                "statuses": "^(" + "|".join(str(status) for status in statuses) + ")$",
                "interval": duration(raw.get("interval", "5s"), backend),
                "fall": integer(raw.get("fall", 3), 1, 100, backend),
                "rise": integer(raw.get("rise", 2), 1, 100, backend),
            }
        pools[backend] = {"servers": entries, "health_check": check}
    acme = conf.get("acme_backend")
    if acme is not None:
        token(acme, ID, "acme_backend")
        if acme not in pools:
            reject("acme_backend", "unknown upstream")

    networks = {}
    for acl, members in obj(acls, "header ACLs").items():
        token(acl, ID, "header ACL name")
        prefixes = set()
        for member in seq(members, acl):
            try:
                if not isinstance(member, str) or "%" in member:
                    raise ValueError
                network = ipaddress.ip_network(member, strict=True)
            except ValueError:
                reject(acl, "expected an IP address or canonical CIDR")
            if network.prefixlen == 0 or str(network) in prefixes:
                reject(acl, "default routes and duplicate networks are not allowed")
            prefixes.add(str(network))
        networks[acl] = sorted(prefixes)

    routes, seen = [], set()
    for value in seq(vhosts, "vhosts"):
        value = obj(value, "vhost", {"server_name", "upstream", "maintenance", "response_headers", "redirect_http"})
        hosts = [token(host, DOMAIN, "server_name") for host in seq(value.get("server_name"), "server_name")]
        for host in hosts:
            if host in seen:
                reject("server_name", "duplicate name")
            seen.add(host)
        raw_mode = obj(value.get("maintenance", {}), "maintenance", {"mode", "retry_after"})
        mode = raw_mode.get("mode", "off")
        if mode not in ("off", "html", "json"):
            reject("maintenance", "mode must be 'off', 'html', or 'json'")
        retry = integer(raw_mode.get("retry_after", 30), 1, 86400, "retry_after")
        upstream = value.get("upstream")
        if upstream is not None:
            token(upstream, ID, "vhost upstream")
            if upstream not in pools:
                reject("vhost upstream", "unknown upstream")
        if upstream is None and mode == "off":
            reject("vhost upstream", "required when maintenance is off")
        redirect = value.get("redirect_http", False)
        if type(redirect) is not bool or (redirect and (tls is None or tls["port"] != 443)):
            reject("redirect_http", "must be boolean; HTTPS redirect requires TLS on port 443")
        headers = obj(value.get("response_headers", {}), "response headers", {"hide", "allow_by_acl"})
        hide = headers.get("hide", [])
        if not isinstance(hide, (tuple, list)):
            reject("response headers", "hide must be a list of concrete X-* headers")
        hide = [token(header, HEADER, "response header") for header in hide]
        if len({header.lower() for header in hide}) != len(hide):
            reject("response headers", "duplicate header")
        acl = headers.get("allow_by_acl")
        if "allow_by_acl" in headers:
            token(acl, ID, "response header ACL")
            if acl not in networks or not hide:
                reject("response headers", "ACL requires a known ACL and nonempty hide list")
            if any(header.lower().startswith("x-accel-") or header.lower() in {
                "x-frame-options", "x-content-type-options", "x-xss-protection",
                "x-permitted-cross-domain-policies", "x-webkit-csp", "x-content-security-policy",
            } for header in hide):
                reject("response headers", "ACL exceptions are only for custom diagnostic X-* headers")
        routes.append({"hosts": hosts, "upstream": upstream, "mode": mode, "retry_after": retry,
                       "headers": hide, "acl": acl, "redirect": redirect})

    timeouts = dict(TIMEOUTS)
    for key, value in obj(timeout_vars, "timeouts", TIMEOUTS.keys()).items():
        timeouts[key] = duration(value, key)
    if access_format is not None:
        token(access_format, re.compile(r"[ -~]{1,2048}"), "log format")
        if not access_format.strip() or any(char in access_format for char in "'\\"):
            reject("log format", "single quotes and backslashes are not accepted")
    return {"address": address, "port": port, "tls": tls, "health_path": health_path,
            "acme": acme, "upstreams": pools, "vhosts": routes, "timeouts": timeouts,
            "acls": networks, "log_format": access_format}


class FilterModule:
    def filters(self):
        return {"haproxy_proxy_plan": plan}
