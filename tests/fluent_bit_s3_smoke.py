"""Synthetic local HTTPS upload test; run directly with FLUENT_BIT_BIN set."""
import gzip
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
from pathlib import Path
import queue
import ssl
import subprocess
import tempfile
import threading

import jinja2
import yaml

class Sink(BaseHTTPRequestHandler):
    def do_PUT(self):
        self.server.data.put((self.path, self.headers.get('Authorization'),
                              self.rfile.read(int(self.headers['Content-Length']))))
        self.send_response(200)
        self.send_header('ETag', '"demo"')
        self.send_header('Content-Length', '0')
        self.end_headers()
    def log_message(self, *_):
        pass

with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    cert = root / 'tls.pem'
    key = root / 'tls.key'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes',
                    '-keyout', str(key), '-out', str(cert), '-days', '1',
                    '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost'],
                   check=True, capture_output=True)
    server = HTTPServer(('127.0.0.1', 0), Sink)
    server.data = queue.Queue()
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    (root / 'good.log').write_text('synthetic allowed line\n')
    (root / 'excluded.log').write_text('synthetic excluded line\n')
    (root / 'tail').mkdir()
    role = Path('roles/fluent_bit')
    defaults = yaml.safe_load((role / 'defaults/main.yml').read_text())
    values = dict(defaults, inventory_hostname='example01',
                  fluent_bit_s3_bucket='private-log-test',
                  fluent_bit_s3_endpoint=f'https://localhost:{server.server_port}',
                  fluent_bit_s3_ca_file=str(cert), fluent_bit_s3_upload_timeout='2s',
                  fluent_bit_sources=[dict(name='probe', paths=[f'{root}/*.log'],
                                          exclude_paths=[f'{root}/excluded.*'], read_from_head=True)])
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(role / 'templates'),
                             trim_blocks=True, undefined=jinja2.StrictUndefined)
    config = root / 'fluent-bit.conf'
    config.write_text(env.get_template('fluent-bit.conf.j2').render(values)
                      .replace('/var/lib/krisx-fluent-bit', str(root)))
    test_env = dict(os.environ, AWS_ACCESS_KEY_ID='mockkey',
                    AWS_SECRET_ACCESS_KEY='mocksecret')
    for var in ('HTTP_PROXY', 'HTTPS_PROXY', 'http_proxy', 'https_proxy',
                'ALL_PROXY', 'all_proxy', 'AWS_SESSION_TOKEN'):
        test_env.pop(var, None)
    proc = subprocess.Popen([os.environ['FLUENT_BIT_BIN'], '-c', str(config)],
                            env=test_env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        path, auth, body = server.data.get(timeout=18)
        assert path.startswith('/private-log-test/logs/example01/probe/'), path
        assert path.endswith('.jsonl.gz'), path
        assert auth.startswith('AWS4-HMAC-SHA256 '), auth
        lines = gzip.decompress(body)
        assert b'synthetic allowed line' in lines, lines
        assert b'synthetic excluded line' not in lines, lines
        assert (root / 'tail/probe.db').exists()
        print('TLS PutObject smoke passed: signing, interval, key prefix, gzip, exclude and SQLite')
    except Exception:
        proc.terminate()
        print(proc.communicate(timeout=10)[0].decode(errors='replace'))
        raise
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.communicate(timeout=12)
        server.shutdown()
