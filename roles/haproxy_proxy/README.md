# haproxy_proxy

Dedicated HAProxy HTTP reverse proxy on Ubuntu 24.04 with systemd. It owns
`/etc/haproxy/haproxy.cfg`, backs up existing configuration, and runs
`haproxy -c` on the complete candidate before installing and reloading.
Use a disposable host or unused bind ports for the first rollout. Do not
run it over an existing managed HAProxy config. It does not stop, migrate,
or change Nginx, DNS, load balancers, firewalls, or certificates.

See [the example playbook](../../examples/haproxy_proxy.yml). Route lists use
exact ASCII hostnames (use Punycode for IDNs). HTTP defaults to loopback
port 8080. To add TLS, set `haproxy_proxy_frontend.tls`:

    tls:
      port: 443
      certificate: /etc/haproxy/certs/site.pem

Provide a readable combined PEM (private key + leaf + full intermediate
chain) before applying, keep it root-only, and issue/renew/reload it through
your own certificate workflow. For HTTP-01, optionally set
`haproxy_proxy_frontend.acme_backend` to a named upstream that serves the token
on `/.well-known/acme-challenge/`. On known hosts this path bypasses maintenance
and HTTP redirects on the HTTP listener. No certificates are issued by this
role. A vhost may set `redirect_http: true` for TLS on port 443.

## Health checks

`haproxy_proxy_frontend.health_path` checks only HAProxy. In each upstream,
`health_check` opts into active checks of every endpoint: GET the specified
`path` with the explicit `host`, and accept only `expected_statuses`
(default `[200]`). `interval` defaults to 5s; `fall` and `rise` default to 3
and 2, respectively. Use a readiness endpoint, not the public root's redirect
or an endpoint that always returns OK without checking the app.
No health_check means no periodic checks for that upstream.

## Maintenance, headers and logs

- Set `maintenance: {mode: html, retry_after: 30}` or `mode: json` per vhost.
  Both respond locally with 503, Retry-After and Cache-Control: no-store,
  on HTTP and HTTPS, in preference to redirects or upstream routing.
  Local `/health` and the optional HTTP ACME route remain available.
  Set `mode: 'off'` to restore upstream routing.
- `response_headers: {hide: [X-Powered-By, X-App-Node]}` removes the named
  upstream response headers for everyone. For conditional exceptions set
  `allow_by_acl: ops` in the same block, and configure a named list under
  `haproxy_proxy_header_acls`, e.g. `ops: ['192.0.2.100/32']`. ACLs use the
  direct socket peer. Do not whitelist a load balancer address shared by
  untrusted clients. HAProxy replaces forwarding headers; it does not
  accept a client-provided IP chain or PROXY protocol.
- `haproxy_proxy_timeouts` overrides HAProxy `connect`, `client`, `server`,
  `check`, `http-request` or `http-keep-alive` timeouts. The distro service
  sends HAProxy stdout to the journal by default. The default HTTP format
  logs the request line; choose a custom `haproxy_proxy_log_format` if paths
  or query strings may contain sensitive data (e.g.
  `status=%ST total_ms=%Ta backend=%b server=%s`).
