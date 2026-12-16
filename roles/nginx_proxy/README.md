# nginx_proxy

Dedicated HTTP reverse proxy for Ubuntu 24.04 with systemd. This role owns
the complete /etc/nginx/nginx.conf. Run it only on a dedicated proxy, never
alongside krisx.ops.nginx on the same host. Distribution site includes are
not loaded. The role backs up a prior file before replacing it, checks the
complete candidate with nginx -t and reloads only on configuration changes.

See examples/nginx_proxy.yml for the inventory group and variable shape.
Set nginx_proxy_vhost_file as the deployment label, nginx_proxy_upstreams
as named pools and nginx_proxy_conf as a list of named vhosts and
prefix locations. Use explicit ASCII DNS names, Punycode for IDNs, and
IPv4 addresses or DNS names for HTTP backends. All HTTP vhosts share
nginx_proxy_health.listen. Round-robin is used, without sticky sessions.

Optional TLS on a vhost (certificate and key must already exist):

    tls:
      listen: 443
      certificate: /etc/nginx/tls/example.test/fullchain.pem
      certificate_key: /etc/nginx/tls/example.test/privkey.pem
      redirect_http: true

HTTP redirects do not affect the exact health path (default /health).
The default HTTP vhost also returns 200 on that path and 404 elsewhere.
The health endpoint checks Nginx only. Test the application vhost separately
with the correct Host over HTTP or with SNI over HTTPS. If a load balancer fronts
Nginx and Nginx terminates TLS, use TCP passthrough on port 443. This
role does not issue certificates, change firewalls or configure PHP-FPM.

nginx_proxy_error_pages (default true) returns simple branded-neutral HTML
for proxy-generated 502, 503 and 504 and preserves the status.
Upstream responses are not intercepted, so application errors (including
JSON) are not rewritten. No incoming forwarding chain is trusted: the
upstream receives the address seen by Nginx; with a balancer this can be
the balancer address. Do not turn on real-IP or PROXY protocol implicitly.

Smoke tests: curl -i http://PROXY/health (200), then request the project
hostname and verify the actual upstream response. Use only a dedicated
sandbox for stop/restart and repeated-apply tests.

## Let's Encrypt HTTP-01

Set `nginx_proxy_acme_webroot: /var/lib/nginx-proxy-acme` and first apply
this role with TLS disabled for the new vhost. Public TCP/80 must reach
this Nginx. Use [nginx_proxy_acme](../nginx_proxy_acme/README.md) to issue
and renew a certificate, then configure the vhost TLS paths. Keep the
webroot enabled when enabling redirects: the exact challenge location
takes precedence over the ordinary HTTP redirect and is served locally.

## Optional proxy policies

- Define named access log formats with `nginx_proxy_log_formats`. Entries have a
  single-line `format` and optional `escape: json` (default `default`). Select one
  on a vhost with `access_log: {format: upstream_json}`. The file remains
  `/var/log/nginx/access.log`. Prefer logging method, status and timings rather
  than credential-bearing headers or query strings.
- Set `nginx_proxy_timeouts` and optionally override individual `connect`, `send`
  or `read` values under `timeouts` on a vhost or a proxied prefix location.
  Durations use positive integers with `ms`, `s`, `m`, or `h`. Connect is capped
  at 75s, others at 1h. Send and read limit pauses between I/O operations,
  not the total request duration. Existing defaults remain 5s/60s/60s.
- Use `nginx_proxy_response_headers` globally or `response_headers` on a vhost or
  proxied prefix location. The most specific whole block wins, with no merging.
  `hide: [X-Powered-By, X-App-Node]` strips both upstream response headers from
  every response. Adding `allow_by_acl: ops` reveals both only to that named
  group. An empty block removes the inherited role policy, not Nginx defaults.
  ACLs are named lists of IPv4/IPv6 addresses or canonical CIDRs under
  `nginx_proxy_header_acls`. They match the direct Nginx peer, never the
  request's `X-Forwarded-For`. Do not whitelist the load balancer address when
  it represents multiple users. Use only custom diagnostic X-* headers for ACL
  exceptions; do not use this feature to relay security, protocol or
  Nginx-owned headers. This is response header filtering, not access control
  for the request or control over internal Nginx processing of upstream headers.

## Optional Server response header

Set `nginx_proxy_server_header: 'Edge-Gateway'` to replace the Nginx-generated
`Server` header on both proxied and local HTTP responses, including errors.
Use one ASCII product token, optionally with a slash for its version. An
empty value (the default) keeps existing behavior and does not install the
Ubuntu headers-more module. This setting does not change the upstream
`response_headers.hide` or ACL policies.

## Maintenance (per vhost)

    maintenance:
      mode: html       # html, json, or 'off' (default)
      retry_after: 30  # seconds, 1–86400

Both modes return 503, Retry-After and Cache-Control: no-store without
contacting an upstream. HTML includes a retry button and refreshes on the
same interval. JSON has the fields `error`, `message` and `retry_after`.
Maintenance takes precedence over route proxying and the HTTP-to-HTTPS
redirect on the selected vhost, so HTTP and HTTPS both return the chosen
representation. The local health check remains 200 (including on HTTPS
while maintenance is enabled), and HTTP-01 ACME stays reachable. Preserve the
upstream definitions and routes so setting the mode to `'off'` restores normal
proxying at the next role run.
