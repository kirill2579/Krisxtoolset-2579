"""Regression tests for the standalone Redis listener safety contract."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import unittest

MODULE = Path(__file__).resolve().parents[1] / 'plugins/modules/redis_config.py'
spec = spec_from_file_location('redis_config', MODULE)
redis = module_from_spec(spec)
spec.loader.exec_module(redis)
HASH = '#' + 'a' * 64
ACL = ['default off', f'app on {HASH} ~app:* -@all +get +set']


def settings(bind=None, config=None, allow=True):
    return {'bind': bind if bind is not None else ['127.0.0.1', '10.20.30.10'],
            'port': 6379, 'allow_plaintext_private_bind': allow,
            'config': config if config is not None else {'user': ACL}}


class PrivateBindTests(unittest.TestCase):
    def test_loopback_default_has_no_new_requirements(self):
        self.assertIn('bind 127.0.0.1 ::1\n', redis.render(
            {'bind': ['127.0.0.1', '::1'], 'port': 6379, 'config': {}}))

    def test_private_bind_is_explicit_authenticated_and_protected(self):
        for host in ('10.20.30.10', '172.31.9.4', '192.168.10.2'):
            with self.subTest(host=host):
                output = redis.render(settings(bind=['127.0.0.1', host]))
                self.assertIn(f'bind 127.0.0.1 {host}\n', output)
                self.assertIn('protected-mode yes\n', output)
                self.assertIn('user "default" "off"\n', output)
                self.assertIn(f'"{HASH}"', output)
        with self.assertRaises(ValueError):
            redis.render(settings(allow=False))

    def test_rejects_public_wildcard_and_unexpected_addresses(self):
        for addr in ('0.0.0.0', '*', '8.8.8.8', '100.64.0.1',
                     '169.254.0.1', '172.32.1.5', '::', 'fd00::1', '-10.0.0.1'):
            with self.subTest(addr=addr), self.assertRaises(ValueError):
                redis.render(settings(bind=[addr]))

    def test_rejects_missing_or_unauthenticated_acl_and_override(self):
        bad = [
            {},
            {'user': 'default off'},
            {'user': ['default on nopass', ACL[1]]},
            {'user': ['default off', 'app on ~app:* +get']},
            {'user': ['default off', ACL[1] + ' nopass']},
            {'user': ['default off', ACL[1] + ' resetpass']},
            {'user': ['default off', ACL[1], 'app on nopass']},
            {'user': ACL, 'aclfile': '/etc/redis/users.acl'},
            {'user': ACL, 'requirepass': 'ignored-password'},
            {'user': ACL, 'protected-mode': 'no'},
            {'user': ACL, 'protected-mode': 'yes', 'Protected-Mode': 'no'},
        ]
        for index, config in enumerate(bad):
            with self.subTest(index=index), self.assertRaises(ValueError):
                redis.render(settings(config=config))
