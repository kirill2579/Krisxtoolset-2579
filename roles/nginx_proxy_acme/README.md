# nginx_proxy_acme

Obtain Let's Encrypt certificates for a dedicated Ubuntu 24.04 Nginx proxy with
distribution Certbot. HTTP-01 only: no DNS credentials, wildcards, or temporary
port handoffs. The role enables the distribution Certbot renewal timer, which
may also handle other Certbot lineages already on the host. A fixed, lineage-
scoped deploy hook validates Nginx and reloads it after successful renewal.
It does not install Nginx, configure TLS listeners, manage firewalls, modify
DNS, force renewal, or remove certificates.

1. Set the following shared variable in the proxy's inventory. Apply
   krisx.ops.nginx_proxy with HTTP working and TLS omitted for the new
   vhost. Do not point an SSL listener at files that do not yet exist.

       nginx_proxy_acme_webroot: /var/lib/nginx-proxy-acme

2. Check public DNS for every requested name, including any AAAA records.
   Public TCP/80 must reach this proxy's local challenge location. Behind
   Timeweb keep TCP/80 forwarding and, for TLS termination on this proxy,
   configure TCP passthrough on 443. The load-balancer health check is separate.

3. Apply krisx.ops.nginx_proxy_acme with facts and become. For example:

       nginx_proxy_acme_cert_name: example
       nginx_proxy_acme_domains: [www.example.test, api.example.test]
       nginx_proxy_acme_email: admin@example.test
       nginx_proxy_acme_agree_tos: true

   Replace the reserved example names and email. Set the agreement only after
   reviewing the Let's Encrypt subscriber agreement. Check mode validates inputs
   but doesn't contact an ACME server. A normal first run contacts production
   Let's Encrypt. Subsequent runs reuse the same certificate; changed SANs or
   renewal parameters are rejected rather than implicitly replaced.

4. Configure TLS on the relevant nginx_proxy vhosts and reapply that role:

       tls:
         listen: 443
         certificate: /etc/letsencrypt/live/example/fullchain.pem
         certificate_key: /etc/letsencrypt/live/example/privkey.pem
         redirect_http: true

   Keep the webroot enabled and public TCP/80 reachable for renewals.
   Do not copy the private key into inventory or change its permissions.
   Inspect the timer with systemctl status certbot.timer. A real
   certbot renew --dry-run uses the staging ACME service, not an offline test.
