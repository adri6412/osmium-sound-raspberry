"""First boot on the Raspberry: the display and Wi-Fi chosen in Osmium Flasher.

The mount needs a real block device, so what runs here is everything after it,
against a directory standing in for the boot FAT.
"""
import contextlib
import importlib.util
import io
import json
import os
import stat
import tempfile
import unittest

ROOT = os.path.join(os.path.dirname(__file__), '..')
spec = importlib.util.spec_from_file_location('rpi_setup_import', os.path.join(
    ROOT, 'distro/config/includes.chroot/usr/local/sbin/hifi-rpi-setup-import.py'))
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

PSK = 'f42c6fc52df0ebef9ebb4b90b38a5f902e83fe1b135a70e23aed762e9710a12e'


class SetupImportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.fat = os.path.join(tmp.name, 'fat')
        os.mkdir(self.fat)
        self.conf = os.path.join(tmp.name, 'etc', 'display-panel.conf')
        self.nm = os.path.join(tmp.name, 'nm')
        self.profile = os.path.join(self.nm, 'osmium-setup.nmconnection')
        self.setup_file = os.path.join(self.fat, m.SETUP_NAME)
        m.PANELS_FILE = os.path.join(ROOT, 'distro/rpi-boot/display-panels.json')
        m.PANEL_CONF, m.NM_DIR = self.conf, self.nm

    def run_import(self, content):
        if content is not None:
            with open(self.setup_file, 'w', encoding='utf-8') as f:
                f.write(content if isinstance(content, str) else json.dumps(content))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            m.import_from(self.fat)
        self.assertFalse(os.path.exists(self.setup_file), 'setup file left on the card')
        return err.getvalue()

    def read(self, path):
        with open(path, encoding='utf-8') as f:
            return f.read()

    def test_both(self):
        log = self.run_import({'v': 1, 'display': 'waveshare-7-0-c',
                               'wifi': {'ssid': 'Casa;Mia', 'psk': PSK}})
        self.assertEqual(self.read(self.conf),
                         'id=waveshare-7-0-c\n'
                         'display=vc4-kms-dsi-waveshare-panel,7_0_inchC\ntouch=\n')
        profile = self.read(self.profile)
        self.assertIn('id=Casa;Mia\n', profile)
        self.assertIn('ssid=67;97;115;97;59;77;105;97;\n', profile)
        self.assertIn('psk=%s\n' % PSK, profile)
        # NetworkManager ignores a profile that others can read.
        self.assertEqual(stat.S_IMODE(os.stat(self.profile).st_mode), 0o600)
        self.assertNotIn('Casa', log)
        self.assertNotIn(PSK, log)

    def test_every_panel_in_the_catalogue(self):
        for panel in json.loads(self.read(m.PANELS_FILE))['panels']:
            self.run_import({'v': 1, 'display': panel['id']})
            self.assertIn('id=%s\n' % panel['id'], self.read(self.conf))

    def test_only_one_of_the_two(self):
        self.run_import({'v': 1, 'display': 'waveshare-7-0-c', 'wifi': None})
        self.assertFalse(os.path.exists(self.profile))
        os.unlink(self.conf)
        self.run_import({'v': 1, 'display': '', 'wifi': {'ssid': 'open', 'psk': ''}})
        self.assertFalse(os.path.exists(self.conf))
        self.assertNotIn('wifi-security', self.read(self.profile))

    def test_a_bad_choice_does_not_cost_the_other(self):
        self.run_import({'v': 1, 'display': '../x', 'wifi': {'ssid': 'net', 'psk': PSK}})
        self.assertFalse(os.path.exists(self.conf))
        self.assertTrue(os.path.exists(self.profile))

    def test_refused_values(self):
        for wifi in ({'ssid': 'a\n[x]', 'psk': PSK}, {'ssid': 'net\n', 'psk': PSK},
                     {'ssid': 'x' * 33, 'psk': PSK}, {'ssid': 'net', 'psk': 'secretpw'},
                     {'ssid': 'net', 'psk': PSK + '\n'}, {'ssid': 'net'}, 'net', ['net']):
            log = self.run_import({'v': 1, 'wifi': wifi})
            self.assertFalse(os.path.exists(self.profile), wifi)
            self.assertNotIn('secretpw', log)

    def test_invalid_files_are_removed(self):
        for content in ('', '{', '[]', '{"v":2,"display":"waveshare-7-0-c"}', 'x' * 9000):
            self.run_import(content)
            self.assertFalse(os.path.exists(self.conf))

    def test_absent(self):
        self.run_import(None)
        self.assertFalse(os.path.exists(self.conf))

    def test_keyfile_escape(self):
        self.assertEqual(m.keyfile_escape(r'  a\b '), r'\s\sa\\b\s')
        self.assertEqual(m.keyfile_escape('  '), r'\s\s')


if __name__ == '__main__':
    unittest.main()
