"""Validate and normalize the optional reverse proxy policies."""
import ipaddress
import re
from collections.abc import Mapping

from ansible.errors import AnsibleFilterError

IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
HEADER = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")
TIME = re.compile(r"[1-9][0-9]{0,7}(ms|s|m|h)")
DEFAULT_TIMEOUTS = {"connect": "5s", "send": "60s", "read": "60s"}
SCALE = {"ms": 1, "s": 1000, "m": 60000, "h": 3600000}


def fail(where, message):
    raise AnsibleFilterError(f"nginx_proxy: {where}: {message}")


def mapping(value, where, keys=None):
    if not isinstance(value, Mapping):
        fail(where, "expected a mapping")
    if keys is not None and value.keys() - keys:
        fail(where, "unexpected option")
    return value


def name(value, where):
    if not isinstance(value, str) or not IDENT.fullmatch(value):
        fail(where, "invalid identifier")
    return value


def timeouts(value, parent, where):
    result = dict(parent)
    for key, duration in mapping(value, where, DEFAULT_TIMEOUTS.keys()).items():
        match = TIME.fullmatch(duration) if isinstance(duration, str) else None
        limit = 75000 if key == "connect" else 3600000
        if not match or int(duration[:match.start(1)]) * SCALE[match[1]] > limit:
            fail(where, f"{key} must be a positive Nginx duration (max {limit}ms)")
        result[key] = duration
    return result


def policy(value, acls, where):
    value = mapping(value, where, {"hide", "allow_by_acl"})
    headers = value.get("hide", [])
    if not isinstance(headers, (tuple, list)):
        fail(where, "hide must be a list of literal response header names")
    acl = None
    if "allow_by_acl" in value:
        acl = name(value["allow_by_acl"], where)
        if acl not in acls or not headers:
            fail(where, "allow_by_acl requires an existing ACL and a nonempty hide list")
    seen = set()
    result = []
    for header in headers:
        if not isinstance(header, str) or len(header) > 128 or not HEADER.fullmatch(header):
            fail(where, "invalid response header name")
        lower = header.lower()
        if lower in seen:
            fail(where, "duplicate response header (case-insensitive)")
        if acl and (not lower.startswith("x-") or lower.startswith("x-accel-") or lower in {
            "x-content-type-options", "x-frame-options", "x-xss-protection",
            "x-permitted-cross-domain-policies", "x-webkit-csp", "x-content-security-policy",
        }):
            fail(where, "ACL exceptions are for custom X-* headers, not protocol or security headers")
        seen.add(lower)
        result.append(header)
    return {"headers": result, "acl": acl}


def log_format(value, formats, where):
    value = mapping(value, where, {"format"})
    if not value:
        return None
    fmt = name(value.get("format"), where)
    if fmt != "combined" and fmt not in formats:
        fail(where, "unknown log format")
    return fmt


def maintenance(value, where):
    value = mapping(value, where, {"mode", "retry_after"})
    mode = value.get("mode", "off")
    retry = value.get("retry_after", 30)
    if mode not in ("off", "html", "json"):
        fail(where, "mode must be 'off', 'html', or 'json' (quoted strings)")
    if type(retry) is not int or not 1 <= retry <= 86400:
        fail(where, "retry_after must be an integer from 1 to 86400")
    return {"mode": mode, "retry_after": retry}


def proxy_plan(servers, formats, global_timeouts, acls, global_headers):
    render_formats = {}
    format_names = {"combined"}
    for key, value in mapping(formats, "log formats").items():
        key = name(key, "log format")
        if key.lower() in format_names:
            fail("log format", "duplicate or reserved name")
        format_names.add(key.lower())
        value = mapping(value, "log format", {"format", "escape"})
        fmt, escape = value.get("format"), value.get("escape", "default")
        if (not isinstance(fmt, str) or not fmt.strip() or len(fmt) > 8192
                or any(ord(char) < 32 or ord(char) == 127 for char in fmt)
                or escape not in ("default", "json")):
            fail("log format", "expected a single-line format and escape: default or json")
        render_formats[key] = {
            "quoted": '"' + fmt.replace("\\", "\\\\").replace('"', '\\"') + '"',
            "escape": escape,
        }

    networks = {}
    acl_names = set()
    for acl, entries in mapping(acls, "header ACLs").items():
        acl = name(acl, "header ACL")
        if acl.lower() in acl_names:
            fail("header ACL", "duplicate name")
        acl_names.add(acl.lower())
        if not isinstance(entries, (list, tuple)) or not entries:
            fail("header ACL", "expected a nonempty list of IP addresses or CIDRs")
        canonical = set()
        for entry in entries:
            try:
                if not isinstance(entry, str) or "%" in entry:
                    raise ValueError
                network = ipaddress.ip_network(entry, strict=True)
            except ValueError as exc:
                raise AnsibleFilterError("nginx_proxy: header ACL: expected an IP or canonical CIDR") from exc
            if network.prefixlen == 0 or str(network) in canonical:
                fail("header ACL", "default routes and duplicate networks are not allowed")
            canonical.add(str(network))
        networks[acl] = sorted(canonical)

    root_t = timeouts(global_timeouts, DEFAULT_TIMEOUTS, "global timeouts")
    root_h = policy(global_headers, networks, "global headers")
    variables = {}
    rendered_servers = []
    for idx, server in enumerate(servers):
        where = f"vhost {idx + 1}"
        vhost_t = timeouts(server.get("timeouts", {}), root_t, where)
        vhost_h = policy(server["response_headers"], networks, where) if "response_headers" in server else root_h
        routes = []
        for pos, route in enumerate(server["locations"]):
            scope = f"{where} location {pos + 1}"
            route_t = timeouts(route.get("timeouts", {}), vhost_t, scope)
            route_h = policy(route["response_headers"], networks, scope) if "response_headers" in route else vhost_h
            headers = []
            for header in route_h["headers"]:
                var = None
                if route_h["acl"]:
                    key = (route_h["acl"], header.lower().replace("-", "_"))
                    if key not in variables:
                        variables[key] = f"nginx_proxy_header_{len(variables)}"
                    var = variables[key]
                headers.append({"name": header, "variable": var})
            routes.append(dict(route, timeouts={key: value for key, value in route_t.items()
                                                if value != root_t[key]}, response_headers=headers))
        rendered_servers.append(dict(server, locations=routes,
                                     access_log=log_format(server.get("access_log", {}), render_formats, where),
                                     maintenance=maintenance(server.get("maintenance", {}), where)))

    return {
        "servers": rendered_servers, "log_formats": render_formats, "timeouts": root_t,
        "acls": networks, "header_maps": [
            {"acl": acl, "header": header, "variable": var}
            for (acl, header), var in variables.items()
        ],
    }


class FilterModule:
    def filters(self):
        return {"nginx_proxy_plan": proxy_plan}
