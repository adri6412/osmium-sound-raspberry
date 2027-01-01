#!/usr/bin/python3
"""Osmium Sound — take over the choices made in Osmium Flasher (Raspberry Pi).

Someone with a DSI panel and neither HDMI nor Ethernet cannot get through the
setup on the device: the panel stays dark until its overlay is chosen, and it is
chosen on that screen. So the flasher asks for the panel and the Wi-Fi while it
writes the card, and leaves on the slot-A boot FAT:

  * config.txt with the panel's overlay already in its managed block, which the
    firmware reads on the very first boot (nothing to do for it here);
  * osmium-setup.json:
      {"v":1,"display":"<panel id>","wifi":{"ssid":"...","psk":"<64 hex>"}}

This runs once, before NetworkManager, while the first-boot setup is pending:

  * the panel is saved to /etc/hifi-player/display-panel.conf, exactly as
    api_server.set_display_panel would. Without it the first OTA, which
    regenerates config.txt, would turn the panel off again;
  * the Wi-Fi becomes a NetworkManager profile. Written as a file and not passed
    to nmcli, whose arguments every process can read. It is kept even if the
    network does not answer: the wizard can replace it;
  * osmium-setup.json is overwritten and deleted, valid or not: the FAT is
    readable by whoever holds the card.

Only an id from the on-board catalogue is accepted, never a raw overlay. The
journal gets outcomes only, never the network name or its key.

hifi-rpi-bootfat.sh leaves osmium-setup.supported on the FAT; the flasher offers
these choices only for images that have it.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid

BOOT_DEV = '/dev/disk/by-partlabel/hifi-boot-a'
SETUP_NAME = 'osmium-setup.json'
PANELS_FILE = '/usr/local/share/hifi-ab/rpi-boot/display-panels.json'
PANEL_CONF = '/etc/hifi-player/display-panel.conf'
NM_DIR = '/etc/NetworkManager/system-connections'
MAX_BYTES = 4096

# Same rule as webui_server._SSID_RE, with \Z because $ also matches before a
# trailing newline.
SSID_RE = re.compile(r'[\x20-\x7e]{1,32}\Z')
PSK_RE = re.compile(r'[0-9a-f]{64}\Z')
OVERLAY_RE = re.compile(r'[A-Za-z0-9,._=-]*\Z')


def log(msg):
    print('[hifi-rpi-setup-import] ' + msg, file=sys.stderr, flush=True)


def write_atomic(path, text, mode):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.setup-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            os.fchmod(f.fileno(), mode)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def import_display(panel_id):
    with open(PANELS_FILE, encoding='utf-8') as f:
        panels = json.load(f)['panels']
    panel = next((p for p in panels if p.get('id') == panel_id), None)
    if panel is None:
        raise ValueError('unknown panel id')
    display = panel.get('overlay') or ''
    if display and panel.get('overlay_params'):
        display += ',' + panel['overlay_params']
    touch = panel.get('overlay_touch') or ''
    if not OVERLAY_RE.match(display) or not OVERLAY_RE.match(touch):
        raise ValueError('invalid overlay in the catalogue')
    write_atomic(PANEL_CONF, 'id=%s\ndisplay=%s\ntouch=%s\n' % (panel_id, display, touch), 0o644)


def keyfile_escape(value):
    """GKeyFile string: backslashes doubled, outer spaces spelled out."""
    out = value.replace('\\', '\\\\')
    body = out.lstrip(' ')
    lead = len(out) - len(body)
    core = body.rstrip(' ')
    return '\\s' * lead + core + '\\s' * (len(body) - len(core))


def wifi_profile(ssid, psk):
    # The id is the SSID, as webui_server names its profiles, so a later join
    # from the wizard replaces this one. The ssid itself goes in as bytes: in
    # text form a ';' in it would need escapes of its own.
    # hidden: nobody can tell us whether the network broadcasts its name, and
    # without this one that does not would never be joined. Harmless otherwise.
    lines = [
        '[connection]',
        'id=' + keyfile_escape(ssid),
        'uuid=' + str(uuid.uuid4()),
        'type=wifi',
        '',
        '[wifi]',
        'mode=infrastructure',
        'hidden=true',
        'ssid=' + ''.join('%d;' % b for b in ssid.encode('ascii')),
    ]
    if psk:
        lines += ['', '[wifi-security]', 'key-mgmt=wpa-psk', 'psk=' + psk]
    lines += ['', '[ipv4]', 'method=auto', '', '[ipv6]', 'method=auto', '']
    return '\n'.join(lines)


def import_wifi(wifi):
    ssid, psk = wifi.get('ssid'), wifi.get('psk')
    if not isinstance(ssid, str) or not SSID_RE.match(ssid):
        raise ValueError('invalid network name')
    if not isinstance(psk, str) or (psk and not PSK_RE.match(psk)):
        raise ValueError('invalid network key')
    # A fixed file name: an SSID may hold a '/', and may not show up in logs.
    write_atomic(os.path.join(NM_DIR, 'osmium-setup.nmconnection'),
                 wifi_profile(ssid, psk), 0o600)


def wipe(path):
    """Overwrites before deleting: unlinking on FAT leaves the key in place."""
    try:
        with open(path, 'r+b') as f:
            f.write(b'\0' * os.fstat(f.fileno()).st_size)
            f.flush()
            os.fsync(f.fileno())
    finally:
        os.unlink(path)


def import_from(fat):
    """Applies and removes the setup file of a mounted boot FAT. Each choice
    stands on its own: a bad one must not cost the user the other."""
    path = os.path.join(fat, SETUP_NAME)
    if not os.path.isfile(path):
        log('no choices from the flasher')
        return
    setup = None
    try:
        with open(path, 'rb') as f:
            setup = json.loads(f.read(MAX_BYTES + 1)[:MAX_BYTES].decode('utf-8'))
        if not isinstance(setup, dict) or setup.get('v') != 1:
            raise ValueError
    except (OSError, ValueError):
        setup = None
        log('the setup file is not valid, ignoring it')
    try:
        for name, apply in (('display', import_display), ('wifi', import_wifi)):
            value = (setup or {}).get(name)
            if not value:
                continue
            try:
                apply(value)
                log(name + ' imported')
            except Exception as e:      # the message could quote the content
                log('%s not imported (%s)' % (name, type(e).__name__))
    finally:
        wipe(path)


def wait_for(dev, seconds=10):
    deadline = time.monotonic() + seconds
    while not os.path.exists(dev):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.2)
    return True


def main():
    if not wait_for(BOOT_DEV):
        log('no boot partition, nothing to import')
        return 0
    with tempfile.TemporaryDirectory(prefix='hifi-setup-', dir='/run') as mnt:
        # sync: the setup file must be gone even if the power is cut right after.
        subprocess.run(['mount', '-t', 'vfat', '-o', 'rw,sync,umask=077', BOOT_DEV, mnt],
                       check=True)
        try:
            import_from(mnt)
        finally:
            subprocess.run(['umount', mnt], check=False)
    return 0


if __name__ == '__main__':
    sys.exit(main())
