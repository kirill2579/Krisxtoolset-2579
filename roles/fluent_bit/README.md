# krisx.ops.fluent_bit

Ship selected text logs from Linux hosts directly to a **private** Amazon S3 or
S3-compatible bucket. Targets Debian/Ubuntu with systemd (Ubuntu 22.04/24.04
and Debian 12/13 are supported for automatic repository configuration).
Requires Fluent Bit 4.2+ from the official packaging layout.

Add the role to a play and set the following in host or group vars:

```yaml
fluent_bit_log_groups: [adm]  # only if these logs are readable through adm
fluent_bit_sources:
  - name: nginx_access
    paths: ['/var/log/nginx/*access*.log']
  - name: nginx_error
    paths: ['/var/log/nginx/*error*.log']
  - name: php_error
    paths: ['/var/log/php/php-error-*.log', '/var/log/php*-fpm.log']
    exclude_paths: ['/var/log/php/php-error-test*.log']
fluent_bit_s3_bucket: ops-private-logs
fluent_bit_s3_endpoint: https://s3.example.net  # omit for AWS S3
fluent_bit_s3_region: us-east-1              # signing region required by provider
fluent_bit_s3_prefix: logs
fluent_bit_s3_upload_timeout: 5m
fluent_bit_s3_total_file_size: 10M
fluent_bit_s3_buffer_limit: 512M
fluent_bit_s3_access_key_id: "{{ vault_log_writer_key_id }}"
fluent_bit_s3_secret_access_key: "{{ vault_log_writer_secret }}"
```

```yaml
- hosts: log_canary
  become: true
  roles:
    - krisx.ops.fluent_bit
```

- Give the key only object-upload access to the intended bucket/prefix, not a
  public bucket or the application's general-purpose S3 key. The role never
  creates a bucket, changes access policies or writes to AWS from Ansible.
  The service connects directly (inherited proxy settings are removed).
  An existing CA certificate on the managed host can be specified with
  `fluent_bit_s3_ca_file`. Certificate and hostname validation remain enabled.
- The native Tail plugin expands glob masks (`*`, `?`, bracket sets). Each
  source has its own tag and SQLite offset database. Use disjoint masks across
  sources; intersecting patterns are not detected. Select only active files
  unless you intend to ship archives. Use `read_from_head: true` on a source to
  backfill existing files; default is to start at the end on first discovery at
  startup. Keep the source name and state directory stable across deployments.
- Sends gzip-compressed JSON Lines in objects under
  `prefix/host/source/YYYY/MM/DD/HHMMSS-UUID.jsonl.gz`. Time and file size
  are flush triggers, not a fixed cron schedule or hard upper bounds on
  delivery time. The disk spool survives service restarts; at capacity the
  plugin can drop data. Monitor the spool and run an end-to-end bucket check.
  An oversized log line (over 256 KiB) is skipped to keep Tail running.
  Do not ingest paths known to contain secrets. There is no automatic redaction
  or retention policy; configure S3 lifecycle separately.
- This role takes over the package's `fluent-bit.service` with a drop-in and a
  dedicated user. Do not apply over an existing unrelated Fluent Bit agent.
  Verify read permissions on the files and parent directories. Existing log
  permissions are not changed. Credentials are root-only on disk and excluded
  from Ansible logs and diff. Changing the configuration or credentials restarts
  the service. For an existing signed mirror, disable
  `fluent_bit_manage_repository`. Optionally set an exact
  `fluent_bit_package_version`. Check mode validates the declared inputs but
  does not install packages or render the live service files.

Pilot: target a single test host, check `systemctl status fluent-bit` and
`journalctl -u fluent-bit`, then produce a synthetic line in an included test
log and confirm it appears under the expected object prefix. Check an
excluded file and rotation separately. When validating a production bucket,
do not print object contents that contain live credentials or personal data.

Sources: [Tail](https://docs.fluentbit.io/manual/data-pipeline/inputs/tail),
[S3](https://docs.fluentbit.io/manual/data-pipeline/outputs/s3).
