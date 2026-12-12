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
