"""Render role with synthetic data; optionally validate with the native binary."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

import jinja2
import yaml

ROLE = Path(__file__).resolve().parents[1] / "roles/fluent_bit"


class FluentBitTest(unittest.TestCase):
    def test_role_yaml(self):
        for path in ROLE.rglob("*.yml"):
            self.assertIsNotNone(yaml.safe_load(path.read_text()), path)

    def test_config(self):
        with (ROLE / "defaults/main.yml").open() as stream:
            defaults = yaml.safe_load(stream)
        values = dict(
            defaults,
            inventory_hostname="example01",
            fluent_bit_s3_bucket="test-logs",
            fluent_bit_s3_endpoint="https://s3.example.test",
            fluent_bit_s3_access_key_id="synthetic-key",
            fluent_bit_s3_secret_access_key="synthetic-secret",
            fluent_bit_s3_upload_timeout="30s",
            fluent_bit_sources=[
                dict(name="nginx", paths=["/var/log/nginx/*.log", "/var/log/example[12].log"],
                     exclude_paths=["/var/log/nginx/debug*.log"]),
                dict(name="php", paths=["/var/log/php/*.log"], read_from_head=True),
            ],
        )
        env = jinja2.Environment(loader=jinja2.FileSystemLoader(ROLE / "templates"),
                                 trim_blocks=True, undefined=jinja2.StrictUndefined)
        result = env.get_template("fluent-bit.conf.j2").render(values)
        for value in ("Path           /var/log/nginx/*.log,/var/log/example[12].log",
                      "Exclude_Path   /var/log/nginx/debug*.log", "Read_From_Head Off",
                      "Read_From_Head On", "nginx.db", "php.db",
                      "Upload_Timeout 30s", "TLS.Verify_Hostname On", "$UUID.jsonl.gz"):
            self.assertIn(value, result)
        self.assertNotIn("synthetic-secret", result)
        binary = os.environ.get("FLUENT_BIT_BIN")
        if binary:
            with tempfile.TemporaryDirectory() as directory:
                config = Path(directory) / "fluent-bit.conf"
                config.write_text(result)
                subprocess.run([binary, "--dry-run", "-c", str(config)], check=True,
                               env=dict(os.environ, AWS_ACCESS_KEY_ID="synthetic-key",
                                        AWS_SECRET_ACCESS_KEY="synthetic-secret"), timeout=15)


if __name__ == "__main__":
    unittest.main()
