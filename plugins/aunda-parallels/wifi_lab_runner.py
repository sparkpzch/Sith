"""Linux-only, bounded Wi-Fi lab AP/relay. Invoked over SSH by wifi_mitm.py.

Each job owns one network namespace. Only a dedicated disconnected PHY is moved;
the VM's main routes, firewall and SSH interface are never changed. Internet relay
uses slirp4netns; captures contain station/counter metadata, not application data.
"""
import base64
import fcntl
import json
import os
import pwd
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path('/run/aunda-wifi-lab')
MAX_SECONDS = 600

# 2.4 GHz: hostapd hw_mode=g channels. 5 GHz: UNII-1/2/2e/3; DFS channels are
# additionally rejected at preflight when the driver reports radar detection.
CHANNELS_2G = frozenset(range(1, 15))
CHANNELS_5G = frozenset({36, 40, 44, 48, 52, 56, 60, 64,
                         100, 104, 108, 112, 116, 120, 124, 128,
                         132, 136, 140, 144, 149, 153, 157, 161, 165})
# hostapd sae_password line: password[|mac=<MAC>][|id=<identifier>]. '|' and '#'
# end/alter hostapd config values, so the lab file forbids them in password/id.
_SAE_ROW = re.compile(r'([^|#\x00-\x1f\x7f]{1,64})'
                      r'(?:\|mac=([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}))?'
                      r'(?:\|id=([^|#\x00-\x1f\x7f]{1,64}))?\Z')


def operator_uid():
    return int(os.environ.get('SUDO_UID', os.getuid()))


def valid_mac(value):
    if not isinstance(value, str) or not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', value):
        return False
    return not (int(value[:2], 16) & 1) and value.lower() != '00:00:00:00:00:00'


def validate(config):
    """Validate on both sides of SSH; no config values are interpreted as commands."""
    c = dict(config)
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,14}', c.get('iface', '')):
        raise ValueError('Invalid dedicated lab interface')
    if not valid_mac(c.get('bssid')):
        raise ValueError('An exact reference BSSID is required')
    if c.get('mode') not in ('lab_ap', 'evil_twin'):
        raise ValueError('mode must be lab_ap | evil_twin')
    ssid = c.get('ssid', '')
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32 or any(ord(x) < 32 or ord(x) == 127 for x in ssid):
        raise ValueError('SSID must be 1–32 UTF-8 bytes without control characters')
    clients = c.get('clients')
    if not isinstance(clients, list) or not 1 <= len(clients) <= 16 or not all(valid_mac(x) for x in clients):
        raise ValueError('Give 1–16 authorized test-client MAC addresses')
    c['clients'] = sorted(set(x.lower() for x in clients))
    channel = c.get('channel')
    if type(channel) is not int or channel not in CHANNELS_2G | CHANNELS_5G:
        raise ValueError('channel must be 1–14 (2.4 GHz) or a 5 GHz channel 36–165')
    c['band'] = '2.4 GHz' if channel in CHANNELS_2G else '5 GHz'
    if type(c.get('duration')) is not int or not 15 <= c['duration'] <= MAX_SECONDS:
        raise ValueError(f'duration must be 15–{MAX_SECONDS}')
    if type(c.get('internet_access')) is not bool:
        raise ValueError('internet_access must be boolean')
    downgrade = c.get('downgrade_test', False)
    if type(downgrade) is not bool:
        raise ValueError('downgrade_test must be boolean')
    c['downgrade_test'] = downgrade
    if downgrade and (c['mode'] != 'evil_twin' or c.get('security') not in ('wpa2', 'open')):
        raise ValueError('downgrade_test requires evil_twin mode with wpa2/open target security; a WPA3 twin is not a downgrade')
    if c.get('security') not in ('open', 'wpa2', 'sae'):
        raise ValueError('security must be open | wpa2 | sae')
    if c['security'] in ('wpa2', 'sae'):
        keyfile = c.get('psk_file', '')
        if not isinstance(keyfile, str) or not keyfile.startswith('/') or '\n' in keyfile or '\r' in keyfile:
            raise ValueError('Configure an absolute mitm_psk_file in the VM; never send its contents in chat')
    if 'run_id' in c and not re.fullmatch('[0-9a-f]{12}', c['run_id']):
        raise ValueError('Invalid run_id')
    return c


def channel_frequency(channel, band):
    """Center MHz of a validated lab channel, for matching against iw phy caps."""
    if band == '2.4 GHz' and channel in CHANNELS_2G:
        return 2484 if channel == 14 else 2407 + channel * 5
    if band == '5 GHz' and channel in CHANNELS_5G:
        return 5000 + channel * 5
    return None


def command(argv, *, check=True, input=None, timeout=12):
    proc = subprocess.run(argv, text=True, capture_output=True, input=input, timeout=timeout)
    if check and proc.returncode:
        # Tool logs stay in the private job directory. Do not return arbitrary logs/secrets.
        raise RuntimeError(f'{Path(argv[0]).name} failed (exit {proc.returncode})')
    return proc


def identity(pid):
    try:
        # starttime is field 22; comm in parentheses may contain spaces.
        fields = Path(f'/proc/{int(pid)}/stat').read_text().rsplit(')', 1)[1].split()
        return None if fields[0] == 'Z' else fields[19]
    except (OSError, ValueError, IndexError):
        return None


def alive(process):
    return bool(process and process.get('start') and identity(process['pid']) == process['start'])


def job_path(run_id):
    if not re.fullmatch('[0-9a-f]{12}', run_id or ''):
        raise ValueError('Invalid run_id')
    return ROOT / run_id


def read_state(run_id):
    path = job_path(run_id)
    state = json.loads((path / 'state.json').read_text())
    if state['uid'] != operator_uid():
        raise PermissionError('Job belongs to another operator')
    return state


def save_state(path, state):
    tmp = path / 'state.tmp'
    tmp.write_text(json.dumps(state))
    tmp.replace(path / 'state.json')


def phy_for(iface):
    phy = (Path('/sys/class/net') / iface / 'phy80211').resolve().name
    if not re.fullmatch(r'phy[0-9]+', phy):
        raise ValueError('Wireless PHY unavailable')
    return phy


def ipv6_setting(iface, value=None):
    path = Path('/proc/sys/net/ipv6/conf') / iface / 'disable_ipv6'
    if value is None:
        return path.read_text().strip()
    path.write_text(value)


def lock_phy(phy):
    uid = operator_uid()
    parent = Path(pwd.getpwuid(uid).pw_dir) / '.aunda' / 'radio-locks'
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # These directories are shared with the unprivileged legacy capture wrappers.
    if os.geteuid() == 0:
        for p in (parent.parent, parent):
            if p.stat().st_uid == 0:
                os.chown(p, uid, -1)
    fd = os.open(parent / f'{phy}.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid not in (0, uid):
        os.close(fd)
        raise RuntimeError('Invalid radio lock')
    if os.geteuid() == 0:
        os.fchown(fd, uid, -1)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise RuntimeError('radio_busy: another scan/capture/lab job owns this PHY')
    return fd


def _sae_rows(path, clients):
    """Parse a SAE password file: one <password>[|mac=<MAC>][|id=<identifier>] per
    line (hostapd sae_password encoding). A line without a MAC — or with the
    wildcard ff:ff:ff:ff:ff:ff — is the default password for any client."""
    rows = []
    for line in Path(path).read_text().splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        match = _SAE_ROW.fullmatch(line)
        if not match:
            raise ValueError('Invalid SAE password line: use password[|mac=<MAC>][|id=<identifier>]')
        password, mac, identifier = match.group(1), match.group(2), match.group(3)
        if mac:
            mac = mac.lower()
            if mac != 'ff:ff:ff:ff:ff:ff' and mac not in clients:
                raise ValueError('SAE password file may only reference the selected test clients')
        rows.append((password, mac, identifier))
    if not rows:
        raise ValueError('Configured SAE password file is empty')
    if not any(mac in (None, 'ff:ff:ff:ff:ff:ff') for _pw, mac, _id in rows):
        covered = {mac for _pw, mac, _id in rows if mac}
        if not set(clients) <= covered:
            raise ValueError('SAE password file does not cover every selected test client')
    return rows


def check_psk(config):
    security = config['security']
    if security == 'open':
        return
    path = Path(config['psk_file'])
    if path.is_symlink():
        raise ValueError('PSK file must be a regular private file, not a symlink')
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, operator_uid()) or info.st_mode & 0o077:
        raise ValueError('PSK file must be owned by the operator/root and mode 600')
    if security == 'sae':
        # Validate structure without returning the secret.
        _sae_rows(path, config['clients'])
        return
    # Validate without returning the secret. hostapd PSK file: MAC + passphrase/64 hex.
    rows = [x for x in path.read_text().splitlines() if x and not x.startswith('#')]
    allowed = set(config['clients']) | {'00:00:00:00:00:00'}
    covered = set()
    for row in rows:
        parts = row.split(None, 1)
        if len(parts) != 2 or parts[0].lower() not in allowed:
            raise ValueError('PSK file must contain only test-client MACs or the group key')
        key = parts[1]
        if any(ord(x) < 32 or ord(x) == 127 for x in key) or not (8 <= len(key.encode()) <= 63 or re.fullmatch('[0-9a-fA-F]{64}', key)):
            raise ValueError('Invalid key format in configured PSK file')
        covered.add(parts[0].lower())
    if not rows:
        raise ValueError('Configured PSK file is empty')
    if '00:00:00:00:00:00' not in covered and not set(config['clients']) <= covered:
        raise ValueError('PSK file does not cover every selected test client')


def preflight(config):
    c = validate(config)
    required = ['ip', 'iw', 'hostapd', 'dnsmasq', 'nft', 'sysctl']
    if c['internet_access']:
        required.append('slirp4netns')
    missing = [x for x in required if not shutil.which(x)]
    if missing:
        return {'ready': False, 'missing_dependencies': missing}
    if c['security'] == 'sae':
        version = command(['hostapd', '-v'], check=False).stdout
        found = re.search(r'v?(\d+)\.(\d+)', version)
        if not found or (int(found.group(1)), int(found.group(2))) < (2, 7):
            raise ValueError('WPA3-SAE lab needs hostapd >= 2.7; found: ' + version.strip()[:40])
    phy = phy_for(c['iface'])
    info = command(['iw', 'dev', c['iface'], 'info']).stdout
    if not re.search(r'\btype managed\b', info):
        raise ValueError('Lab adapter must start in managed mode')
    if command(['iw', 'dev', c['iface'], 'link']).stdout.startswith('Connected to'):
        raise ValueError('Lab adapter is connected; choose a dedicated disconnected adapter')
    members = list((Path('/sys/class/ieee80211') / phy / 'device/net').glob('*'))
    if len(members) != 1 or members[0].name != c['iface']:
        raise ValueError('PHY must have exactly one dedicated interface')
    addr = json.loads(command(['ip', '-j', 'address', 'show', 'dev', c['iface']]).stdout)[0]
    if any(x.get('scope') != 'link' for x in addr.get('addr_info', [])):
        raise ValueError('Lab adapter has configured addresses; use a dedicated unconfigured adapter')
    routes = json.loads(command(['ip', '-j', 'route', 'show', 'dev', c['iface']]).stdout)
    if routes:
        raise ValueError('Lab adapter has routes; refusing to disturb VM connectivity')
    caps = command(['iw', 'phy', phy, 'info']).stdout
    if not re.search(r'^\s+\* AP\s*$', caps, re.M):
        raise ValueError('Adapter/driver does not advertise AP mode')
    frequency = channel_frequency(c['channel'], c['band'])
    channel = re.search(rf'^.*\b{frequency} MHz.*$', caps, re.M)
    if not channel or any(x in channel[0].lower() for x in ('disabled', 'no ir', 'radar')):
        raise ValueError('Selected channel is unavailable for AP transmission')
    check_psk(c)
    if c['internet_access']:
        helptext = command(['slirp4netns', '--help']).stdout
        if not all(x in helptext for x in ('--netns-type', '--disable-host-loopback', '--configure')):
            raise ValueError('slirp4netns lacks required namespace/isolation options')
    fd = lock_phy(phy)
    os.close(fd)
    return {'ready': True, 'phy': phy, 'snapshot': addr,
            'original_type': 'managed', 'original_power': command(['iw', 'dev', c['iface'], 'get', 'power_save'], check=False).stdout.strip(),
            'original_ipv6_disabled': ipv6_setting(c['iface']),
            'hostapd_version': command(['hostapd', '-v'], check=False).stdout.strip()[:100],
            'internet_access': c['internet_access']}


def hostapd_config(c, path):
    band = c.get('band') or ('2.4 GHz' if c['channel'] <= 14 else '5 GHz')
    lines = [f"interface={c['iface']}", 'driver=nl80211',
             'ssid2=' + c['ssid'].encode().hex(),
             'hw_mode=' + ('g' if band == '2.4 GHz' else 'a'), f"channel={c['channel']}",
             'auth_algs=1', 'macaddr_acl=1', f'accept_mac_file={path}/clients',
             'ap_isolate=1', f"max_num_sta={len(c['clients'])}", 'ctrl_interface=' + str(path / 'ctrl')]
    if c['security'] == 'sae':
        # WPA3-Personal: SAE key management + mandatory PMF. hostapd 2.7–2.11 has
        # no sae_password_file directive, so entries are inlined below; hostapd.conf
        # stays mode 0600 in the 0700 job directory on tmpfs (/run) and is never
        # returned by status/cancel/recover. Passwords come only from the
        # operator's mode-600 mitm_psk_file, never from chat or plan arguments.
        lines += ['wpa=2', 'wpa_key_mgmt=SAE', 'rsn_pairwise=CCMP', 'ieee80211w=2',
                  'sae_pwe=0', 'sae_groups=19', 'sae_require_mfp=0', 'sae_confirm_immediate=0',
                  'sae_sync=5', 'sae_anti_clogging_threshold=5']
        for password, mac, identifier in _sae_rows(c['psk_file'], c['clients']):
            entry = 'sae_password=' + password
            if mac:
                entry += '|mac=' + mac
            if identifier:
                entry += '|id=' + identifier
            lines.append(entry)
    elif c['security'] == 'wpa2':
        lines += ['wpa=2', 'wpa_key_mgmt=WPA-PSK', 'rsn_pairwise=CCMP',
                  f"wpa_psk_file={c['psk_file']}", 'ieee80211w=1']
    else:
        lines += ['wpa=0']
    return '\n'.join(lines) + '\n'


def dnsmasq_config(c, path):
    lines = [f"interface={c['iface']}", 'bind-interfaces', 'no-hosts', 'no-resolv',
             # Keep leases/logs inside the root-private job directory.
             # This daemon is confined to the job's network namespace.
             'user=root', 'group=root',
             'dhcp-authoritative', 'dhcp-range=10.77.0.20,10.77.0.50,255.255.255.0,5m',
             'dhcp-option=3,10.77.0.1', 'dhcp-ignore=tag:!allowed',
             f'dhcp-leasefile={path}/leases', f'pid-file={path}/dnsmasq.pid',
             f'log-facility={path}/dnsmasq.log']
    lines += [f'dhcp-host={mac},set:allowed,10.77.0.{20+i}' for i, mac in enumerate(c['clients'])]
    if c['internet_access']:
        lines += ['server=10.0.2.3', 'dhcp-option=6,10.77.0.1']
    else:
        lines += ['port=0', 'dhcp-option=6']
    return '\n'.join(lines) + '\n'


def firewall_config(c):
    """Namespace-only rules. No global flushes, certificate changes or DNS impersonation."""
    iface = c['iface']
    forward = ''
    nat = ''
    if c['internet_access']:
        forward = f'''
      ct state established,related counter accept
      ip daddr {{ 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/4, 240.0.0.0/4 }} drop
      iifname "{iface}" oifname "tap0" ip saddr 10.77.0.0/24 counter accept
'''
        nat = 'table ip lab_nat { chain post { type nat hook postrouting priority srcnat; oifname "tap0" ip saddr 10.77.0.0/24 masquerade; } }'
    return f'''table inet lab {{
    chain input {{ type filter hook input priority filter; policy drop;
      iifname "lo" accept
      ct state established,related accept
      iifname "{iface}" udp dport {{ 53, 67 }} accept
      iifname "{iface}" tcp dport 53 accept
    }}
    chain forward {{ type filter hook forward priority filter; policy drop;
      {forward}
    }}
}}
{nat}
'''


class Lab:
    def __init__(self, c, path, state):
        self.c, self.path, self.state = c, path, state
        self.namespace = 'aunda-' + c['run_id']
        self.children = []
        self.stopping = False
        self.deadline = None
        self.cleaning = False

    def host(self, *argv, **kwargs):
        if not self.cleaning and self.deadline is not None:
            if self.stopping or (self.path / 'cancel').exists():
                raise InterruptedError('Lab canceled')
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Lab time budget exhausted')
            kwargs['timeout'] = min(kwargs.get('timeout', 12), max(0.1, remaining))
        return command(list(argv), **kwargs)

    def ns(self, *argv, **kwargs):
        return self.host('ip', 'netns', 'exec', self.namespace, *argv, **kwargs)

    def save(self, **values):
        self.state.update(values)
        save_state(self.path, self.state)

    def spawn(self, argv, label, namespaced=True):
        if namespaced:
            argv = ['ip', 'netns', 'exec', self.namespace, *argv]
        with (self.path / (label + '.log')).open('a') as log:
            child = subprocess.Popen(argv, stdout=log, stderr=log, start_new_session=True)
        self.children.append(child)
        proc = {'pid': child.pid, 'start': identity(child.pid), 'label': label}
        self.state.setdefault('children', []).append(proc)
        self.save()
        return child

    def stop_signal(self, *_):
        self.stopping = True

    def setup(self):
        c = self.c
        if phy_for(c['iface']) != self.state['phy']:
            raise RuntimeError('Adapter changed after preflight; make a new plan')
        if self.host('iw', 'dev', c['iface'], 'link').stdout.startswith('Connected to'):
            raise RuntimeError('Adapter connected after preflight; refusing to disconnect it')
        current = json.loads(self.host('ip', '-j', 'address', 'show', 'dev', c['iface']).stdout)[0]
        if current.get('address') != self.state['snapshot']['address'] or any(x.get('scope') != 'link' for x in current.get('addr_info', [])):
            raise RuntimeError('Adapter configuration changed after preflight; make a new plan')
        (self.path / 'clients').write_text('\n'.join(c['clients']) + '\n')
        (self.path / 'hostapd.conf').write_text(hostapd_config(c, self.path))
        (self.path / 'dnsmasq.conf').write_text(dnsmasq_config(c, self.path))
        (self.path / 'firewall.nft').write_text(firewall_config(c))
        # Journal intent first: recovery can find the namespace even after abrupt death.
        if Path('/run/netns', self.namespace).exists():
            raise RuntimeError('Job namespace already exists; refusing to reuse it')
        self.save(namespace=self.namespace, cleanup='required')
        self.host('ip', 'netns', 'add', self.namespace)
        self.save(radio_changed=True)
        self.host('ip', 'link', 'set', 'dev', c['iface'], 'down')
        self.host('iw', 'phy', self.state['phy'], 'set', 'netns', 'name', self.namespace)
        self.ns('ip', 'link', 'set', 'lo', 'up')
        self.ns('sysctl', '-qw', 'net.ipv6.conf.all.disable_ipv6=1')
        self.ns('ip', 'address', 'add', '10.77.0.1/24', 'dev', c['iface'])
        self.ns('nft', '-f', str(self.path / 'firewall.nft'))
        self.ns('dnsmasq', '--test', '--conf-file=' + str(self.path / 'dnsmasq.conf'))
        if c['internet_access']:
            child = self.spawn(['slirp4netns', '--netns-type=path', '--configure',
                                '--disable-host-loopback', '--mtu=1500',
                                '/run/netns/' + self.namespace, 'tap0'], 'uplink', False)
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                self.check_children()
                if child.poll() is not None:
                    raise RuntimeError('Internet relay failed to start; inspect private uplink log')
                if self.ns('ip', 'link', 'show', 'tap0', check=False).returncode == 0:
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError('Internet relay readiness timed out')
            self.ns('sysctl', '-qw', 'net.ipv4.ip_forward=1')
        self.spawn(['hostapd', str(self.path / 'hostapd.conf')], 'hostapd')
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.check_children()
            if 'AP-ENABLED' in (self.path / 'hostapd.log').read_text():
                break
            time.sleep(0.2)
        else:
            raise RuntimeError('AP startup timed out; inspect private hostapd log')
        self.spawn(['dnsmasq', '--keep-in-foreground', '--conf-file=' + str(self.path / 'dnsmasq.conf')], 'dnsmasq')
        self.save(state='running', ap_enabled=True)

    def check_children(self):
        if self.stopping or (self.path / 'cancel').exists():
            raise InterruptedError('Lab canceled')
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TimeoutError('Lab time budget exhausted')
        if any(x.poll() is not None for x in self.children):
            raise RuntimeError('A required lab service exited; stopping the job')

    def sample(self):
        dump = self.ns('iw', 'dev', self.c['iface'], 'station', 'dump', check=False).stdout
        stations = [x.lower() for x in re.findall(r'^Station ([0-9a-fA-F:]{17})\b', dump, re.M)]
        counters = self.ns('nft', '-j', 'list', 'chain', 'inet', 'lab', 'forward', check=False)
        packets = byte_count = 0
        try:
            for item in json.loads(counters.stdout).get('nftables', []):
                for expr in item.get('rule', {}).get('expr', []):
                    if 'counter' in expr:
                        packets += expr['counter'].get('packets', 0)
                        byte_count += expr['counter'].get('bytes', 0)
        except (ValueError, TypeError):
            pass
        self.save(associated_clients=sorted(set(stations) & set(self.c['clients'])),
                  forwarded_packets=packets, forwarded_bytes=byte_count,
                  tls_verification='not_measured', sampled_at=time.time())

    def cleanup(self):
        self.cleaning = True
        errors = []
        # Stop processes before moving the physical radio back. PID starttime prevents reuse.
        for child in self.state.get('children', []):
            if alive(child):
                try:
                    os.killpg(child['pid'], signal.SIGTERM)
                except ProcessLookupError:
                    pass
        for child in self.children:
            try:
                child.wait(timeout=3)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait(timeout=3)
        for proc in self.state.get('children', []):
            if alive(proc):
                try:
                    os.killpg(proc['pid'], signal.SIGKILL)
                except ProcessLookupError:
                    pass
        namespace_exists = bool(self.state.get('namespace')) and Path('/run/netns', self.namespace).exists()
        if namespace_exists:
            try:
                # Namespace deletion alone does not terminate occupants.
                pids = command(['ip', 'netns', 'pids', self.namespace]).stdout.split()
                for pid in pids:
                    if pid.isdigit() and int(pid) > 1 and int(pid) != os.getpid():
                        try:
                            os.kill(int(pid), signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                self.ns('ip', 'link', 'set', 'dev', self.c['iface'], 'down', check=False)
                self.ns('ip', 'address', 'flush', 'dev', self.c['iface'], check=False)
                moved = self.ns('iw', 'phy', self.state['phy'], 'set', 'netns', str(os.getpid()), check=False)
                # The move may not have happened if setup failed before it.
                if moved.returncode and not (Path('/sys/class/net') / self.c['iface']).exists():
                    errors.append('phy_restore_failed')
                command(['ip', 'netns', 'delete', self.namespace])
            except Exception:
                errors.append('namespace_cleanup_failed')
        if not self.state.get('radio_changed'):
            self.save(cleanup='failed' if errors else 'ok', cleanup_errors=errors, finished_at=time.time())
            return not errors
        try:
            if phy_for(self.c['iface']) != self.state['phy']:
                raise RuntimeError('Original adapter is unavailable; refusing to reset a replacement adapter')
            command(['ip', 'link', 'set', 'dev', self.c['iface'], 'down'])
            command(['iw', 'dev', self.c['iface'], 'set', 'type', 'managed'])
            snapshot = self.state['snapshot']
            command(['ip', 'link', 'set', 'dev', self.c['iface'], 'address', snapshot['address']])
            command(['ip', 'link', 'set', 'dev', self.c['iface'], 'mtu', str(snapshot['mtu'])])
            ipv6_setting(self.c['iface'], self.state.get('original_ipv6_disabled', '0'))
            for address in snapshot.get('addr_info', []):
                command(['ip', 'address', 'replace', address['local'] + '/' + str(address['prefixlen']),
                         'dev', self.c['iface'], 'scope', address.get('scope', 'link')])
            if 'UP' in snapshot.get('flags', []):
                command(['ip', 'link', 'set', 'dev', self.c['iface'], 'up'])
            power = self.state.get('original_power', '')
            if power.endswith(('on', 'off')):
                command(['iw', 'dev', self.c['iface'], 'set', 'power_save', power.split()[-1]])
            current = json.loads(command(['ip', '-j', 'address', 'show', 'dev', self.c['iface']]).stdout)[0]
            if ('UP' in current.get('flags', [])) != ('UP' in snapshot.get('flags', [])) or current.get('address') != snapshot['address']:
                errors.append('interface_restore_verification_failed')
            expected = {(x['local'], x['prefixlen']) for x in snapshot.get('addr_info', [])}
            actual = {(x['local'], x['prefixlen']) for x in current.get('addr_info', [])}
            if actual != expected or current.get('mtu') != snapshot['mtu']:
                errors.append('address_restore_verification_failed')
            if phy_for(self.c['iface']) != self.state['phy'] or 'type managed' not in command(['iw', 'dev', self.c['iface'], 'info']).stdout:
                errors.append('phy_restore_verification_failed')
        except Exception:
            errors.append('interface_restore_failed')
        self.save(cleanup='failed' if errors else 'ok', cleanup_errors=errors,
                  ap_enabled=None if errors else False,
                  finished_at=time.time())
        return not errors

    def run(self):
        self.save(process={'pid': os.getpid(), 'start': identity(os.getpid())})
        try:
            fd = lock_phy(self.state['phy'])
        except Exception as exc:
            self.save(state='failed', error=str(exc), cleanup='not_needed', finished_at=time.time())
            return
        try:
            for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                signal.signal(sig, self.stop_signal)
            # Budget starts before setup, and still applies when the SSH connection disappears.
            self.deadline = time.monotonic() + self.c['duration']
            self.setup()
            while not self.stopping and time.monotonic() < self.deadline and not (self.path / 'cancel').exists():
                self.check_children()
                self.sample()
                time.sleep(0.5)
            self.save(state='canceled' if self.stopping or (self.path / 'cancel').exists() else 'finished')
        except InterruptedError:
            self.save(state='canceled')
        except TimeoutError:
            self.save(state='finished', reason='time_budget_exhausted')
        except Exception as exc:
            self.save(state='failed', error=str(exc))
        finally:
            self.cleanup()
            os.close(fd)


def status(run_id):
    state = read_state(run_id)
    if state['state'] in ('starting', 'running') and not alive(state.get('process')):
        state.update(state='interrupted', cleanup='required')
    # Snapshot and paths are internal; never expose PSK material or service logs.
    return {k: v for k, v in state.items() if k not in ('snapshot', 'children', 'uid', 'original_power')}


def main(action, payload):
    if os.geteuid() != 0:
        raise PermissionError('VM needs noninteractive sudo for python3; no sudoers changes are made')
    os.umask(0o077)
    if action == 'preflight':
        return preflight(payload)
    if action == 'launch':
        c = validate(payload)
        result = preflight(c)
        if not result['ready']:
            return result
        path = job_path(c['run_id'])
        ROOT.mkdir(exist_ok=True, mode=0o700)
        path.mkdir(mode=0o700)  # Existing run IDs are never overwritten/replayed.
        state = {'state': 'starting', 'uid': operator_uid(), 'run_id': c['run_id'],
                 'phy': result['phy'], 'snapshot': result['snapshot'],
                 'original_power': result['original_power'], 'cleanup': 'pending',
                 'original_ipv6_disabled': result['original_ipv6_disabled'], 'radio_changed': False,
                 'started_at': time.time(), 'config': c, 'tls_verification': 'not_measured'}
        save_state(path, state)
        source = globals().get('_SOURCE') or Path(__file__).read_text()
        boot = 'import base64;_SOURCE=base64.b64decode(' + repr(base64.b64encode(source.encode()).decode()) + ').decode();exec(compile(_SOURCE,"wifi_lab_runner","exec"))'
        with (path / 'runner.log').open('w') as log:
            child = subprocess.Popen([sys.executable, '-c', boot, 'run', c['run_id']],
                                     stdout=log, stderr=log, start_new_session=True)
        state['process'] = {'pid': child.pid, 'start': identity(child.pid)}
        # Child exclusively writes state after launch; do not overwrite its updates.
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            current = read_state(c['run_id'])
            if current.get('process'):
                return status(c['run_id'])
            if child.poll() is not None:
                break
            time.sleep(0.05)
        return {'run_id': c['run_id'], 'state': 'launch_unknown', 'cleanup': 'unknown',
                'message': 'Poll status/cancel; do not start another job automatically'}
    if action == 'run':
        state = read_state(payload)
        Lab(state['config'], job_path(payload), state).run()
        return status(payload)
    if action == 'status':
        return status(payload)
    if action in ('cancel', 'recover'):
        state = read_state(payload)
        path = job_path(payload)
        if alive(state.get('process')):
            (path / 'cancel').touch()
            return dict(status(payload), cancel_requested=True)
        if state.get('cleanup') != 'ok':
            fd = lock_phy(state['phy'])
            try:
                lab = Lab(state['config'], path, state)
                lab.save(state='interrupted')
                lab.cleanup()
            finally:
                os.close(fd)
        return status(payload)
    raise ValueError('Unknown action')


if __name__ == '__main__':
    try:
        action = sys.argv[1]
        payload = json.loads(base64.b64decode(sys.argv[2])) if action in ('preflight', 'launch') else sys.argv[2]
        print(json.dumps(main(action, payload)))
    except Exception as exc:
        print(json.dumps({'error': str(exc), 'state': 'failed'}))
        sys.exit(1)
