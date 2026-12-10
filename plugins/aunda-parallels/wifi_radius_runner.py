"""Linux-only, bounded rogue RADIUS (hostapd-wpe) job for the Kali VM. Invoked over SSH by
wifi_radius.py, mirroring the wifi_lab_runner.py lifecycle: /run job dir, state.json, cancel
marker, PHY lock, and a detached child process.

The AP is WPA2-Enterprise (WPA-EAP): every association gets an EAP identity; PEAP/TTLS
phase-2 MSCHAPv2 challenge/response pairs are logged by hostapd-wpe-ng into the job-private
hostapd-wpe.log (wpe_logfile), and the hashcat-ready `username::::response:challenge`
lines are parsed host-side into hashcat -m 5500 form by wifi_radius.parse_log.
The eap_user file (operator-supplied, mode 600) is copied into the job dir unchanged;
no credentials are ever taken from chat, plan arguments or state.
"""
import base64
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path('/run/aunda-wifi-radius')
MAX_SECONDS = 600
# Same channel set as the lab runner: 2.4 GHz 1–14 and 5 GHz UNII-1/2/3 (DFS rejected).
CHANNELS = frozenset(range(1, 15)) | frozenset({36, 40, 44, 48, 52, 56, 60, 64,
                                                 100, 104, 108, 112, 116, 120, 124, 128,
                                                 132, 136, 140, 144, 149, 153, 157, 161, 165})
# wpe-ng forces ident='t' for tunneled phase-2 lookups (eap_user_get patch), so a wildcard '*'
# entry or a phase-2 entry whose identity starts with 't' ("t", "t-md5" ... [2]) must exist or
# the MSCHAPv2 phase-2 never matches. Identities may be quoted and space- or tab-separated.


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
        raise ValueError('Invalid dedicated radius interface')
    if not valid_mac(c.get('bssid')):
        raise ValueError('An exact reference BSSID is required')
    ssid = c.get('ssid', '')
    if not isinstance(ssid, str) or not 1 <= len(ssid.encode()) <= 32 or any(ord(x) < 32 or ord(x) == 127 for x in ssid):
        raise ValueError('SSID must be 1–32 UTF-8 bytes without control characters')
    channel = c.get('channel')
    if type(channel) is not int or channel not in CHANNELS:
        raise ValueError('channel must be 1–14 (2.4 GHz) or a 5 GHz channel 36–165 (DFS rejected)')
    if type(c.get('duration')) is not int or not 15 <= c['duration'] <= MAX_SECONDS:
        raise ValueError(f'duration must be 15–{MAX_SECONDS}')
    eap_user = c.get('eap_user_file', '')
    if not isinstance(eap_user, str) or not eap_user.startswith('/') or '\n' in eap_user or '\r' in eap_user:
        raise ValueError('Configure an absolute radius_eap_user_file in the VM; never send its contents in chat')
    if 'run_id' in c and not re.fullmatch('[0-9a-f]{12}', c['run_id']):
        raise ValueError('Invalid run_id')
    return c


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


def lock_phy(phy):
    import fcntl
    import pwd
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


def find_hostapd_wpe():
    """Locate the hostapd-wpe binary and its cert directory (hostapd-wpe-ng build)."""
    candidates = [shutil.which('hostapd-wpe'),
                  '/usr/sbin/hostapd-wpe',
                  '/usr/local/sbin/hostapd-wpe']
    binary = next((x for x in candidates if x and Path(x).is_file() and os.access(x, os.X_OK)), None)
    if not binary:
        return None, None
    cert = next((d for d in ('/etc/hostapd-wpe', '/usr/local/etc/hostapd-wpe',
                             str(Path(binary).parent.parent / 'etc' / 'hostapd-wpe'))
                 if Path(d).is_dir()), None)
    if cert is None or not any((Path(cert) / x).is_file()
                               for x in ('ca.pem', 'server.pem', 'server.key', 'dh')):
        return binary, None
    return binary, cert


def check_eap_user(path):
    """Validate the operator eap_user file structurally (no secrets are returned)."""
    p = Path(path)
    if p.is_symlink():
        raise ValueError('eap_user file must be a regular private file, not a symlink')
    info = p.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, operator_uid()) or info.st_mode & 0o077:
        raise ValueError('eap_user file must be owned by the operator/root and mode 600')
    rows = [line.strip() for line in p.read_text().splitlines() if line.strip() and not line.strip().startswith('#')]
    if not rows:
        raise ValueError('Configured eap_user file is empty')
    # wpe-ng forces the phase-2 lookup identity to 't', so MSCHAPv2 only matches a wildcard '*'
    # entry or a phase-2 entry whose identity is/starts with 't' ("t", "t-md5" ... [2]).
    # Identities are quoted ("user") or bare tokens and may be space- or tab-separated.
    def identity_of(row):
        quoted = re.match(r'^"([^"]*)"', row)
        return quoted.group(1) if quoted else (row.split()[0] if row.split() else '')
    if not any(identity_of(row) == '*' or identity_of(row).startswith('t') for row in rows):
        raise ValueError('eap_user file needs a wildcard "*" or a phase-2 entry (see the hostapd-wpe sample) '
                         'for tunneled MSCHAPv2')
    return rows


def radius_config(c, binary, cert, path):
    """hostapd-wpe config; ssid uses the hex ssid2= form (the lab-runner pattern) so an SSID
    cannot inject config lines. Paths live inside the 0700 job dir on tmpfs (/run)."""
    return '\n'.join([
        'interface=' + c['iface'],
        'driver=nl80211',
        'ssid2=' + c['ssid'].encode().hex(),
        'hw_mode=' + ('g' if c['channel'] <= 14 else 'a'),
        f'channel={c["channel"]}',
        'eap_server=1',
        'ieee8021x=1',
        f'eap_user_file={path / "eap_user"}',
        f'ca_cert={cert / "ca.pem"}',
        f'server_cert={cert / "server.pem"}',
        f'private_key={cert / "server.key"}',
        'private_key_passwd=whatever',
        f'dh_file={cert / "dh"}',
        f'wpe_logfile={path / "hostapd-wpe.log"}',
        # Keep the Heartbleed-style probes at their defaults (they are part of the wpe behaviour).
    ]) + '\n'


def status(run_id):
    state = read_state(run_id)
    if state['state'] in ('starting', 'running') and not alive(state.get('process')):
        state.update(state='interrupted', cleanup='required')
    # Snapshot and paths are internal; never expose credentials or service logs.
    return {k: v for k, v in state.items() if k not in ('snapshot', 'children', 'uid', 'original_power')}


class Radius:
    def __init__(self, c, path, state):
        self.c, self.path, self.state = c, path, state
        self.namespace = 'aunda-radius-' + c['run_id']
        self.children = []
        self.stopping = False
        self.deadline = None
        self.cleaning = False

    def host(self, *argv, **kwargs):
        if not self.cleaning and self.deadline is not None:
            if self.stopping or (self.path / 'cancel').exists():
                raise InterruptedError('Radius job canceled')
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('Radius time budget exhausted')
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
        binary, cert = find_hostapd_wpe()
        if not binary or not cert:
            raise RuntimeError('hostapd-wpe binary or certificate directory not found on the VM')
        if phy_for(c['iface']) != self.state['phy']:
            raise RuntimeError('Adapter changed after preflight; make a new plan')
        if self.host('iw', 'dev', c['iface'], 'link').stdout.startswith('Connected to'):
            raise RuntimeError('Adapter connected after preflight; refusing to disconnect it')
        current = json.loads(self.host('ip', '-j', 'address', 'show', 'dev', c['iface']).stdout)[0]
        if current.get('address') != self.state['snapshot']['address'] or any(x.get('scope') != 'link' for x in current.get('addr_info', [])):
            raise RuntimeError('Adapter configuration changed after preflight; make a new plan')
        shutil.copyfile(c['eap_user_file'], self.path / 'eap_user')
        os.chmod(self.path / 'eap_user', 0o600)
        (self.path / 'hostapd-wpe.conf').write_text(radius_config(c, binary, cert, self.path))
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
        self.spawn([binary, str(self.path / 'hostapd-wpe.conf')], 'hostapd-wpe')
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.check_children()
            if 'AP-ENABLED' in (self.path / 'hostapd-wpe.log').read_text():
                break
            time.sleep(0.2)
        else:
            raise RuntimeError('Rogue AP startup timed out; inspect the private hostapd-wpe log')
        self.save(state='running', ap_enabled=True)

    def check_children(self):
        if self.stopping or (self.path / 'cancel').exists():
            raise InterruptedError('Radius job canceled')
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TimeoutError('Radius time budget exhausted')
        if any(x.poll() is not None for x in self.children):
            raise RuntimeError('hostapd-wpe exited; stopping the job')

    def sample(self):
        """Count MSCHAPv2 challenge/response pairs seen so far (raw log is job-private)."""
        text = (self.path / 'hostapd-wpe.log').read_text() if (self.path / 'hostapd-wpe.log').exists() else ''
        self.save(chalresp_pairs=text.count('challenge:\t'), sampled_at=time.time())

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
            for address in snapshot.get('addr_info', []):
                command(['ip', 'address', 'replace', address['local'] + '/' + str(address['prefixlen']),
                         'dev', self.c['iface'], 'scope', address.get('scope', 'link')])
            if 'UP' in snapshot.get('flags', []):
                command(['ip', 'link', 'set', 'dev', self.c['iface'], 'up'])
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


def preflight(config):
    c = validate(config)
    binary, cert = find_hostapd_wpe()
    if not binary:
        return {'ready': False, 'missing_dependencies': ['hostapd-wpe']}
    if not cert:
        return {'ready': False, 'missing_dependencies': ['hostapd-wpe certs (ca.pem/server.pem/server.key/dh)']}
    for tool in ('ip', 'iw', 'sysctl'):
        if not shutil.which(tool):
            return {'ready': False, 'missing_dependencies': [tool]}
    check_eap_user(c['eap_user_file'])
    phy = phy_for(c['iface'])
    info = command(['iw', 'dev', c['iface'], 'info']).stdout
    if not re.search(r'\btype managed\b', info):
        raise ValueError('Radius adapter must start in managed mode')
    if command(['iw', 'dev', c['iface'], 'link']).stdout.startswith('Connected to'):
        raise ValueError('Radius adapter is connected; choose a dedicated disconnected adapter')
    members = list((Path('/sys/class/ieee80211') / phy / 'device/net').glob('*'))
    if len(members) != 1 or members[0].name != c['iface']:
        raise ValueError('PHY must have exactly one dedicated interface')
    addr = json.loads(command(['ip', '-j', 'address', 'show', 'dev', c['iface']]).stdout)[0]
    if any(x.get('scope') != 'link' for x in addr.get('addr_info', [])):
        raise ValueError('Radius adapter has configured addresses; use a dedicated unconfigured adapter')
    routes = json.loads(command(['ip', '-j', 'route', 'show', 'dev', c['iface']]).stdout)
    if routes:
        raise ValueError('Radius adapter has routes; refusing to disturb VM connectivity')
    caps = command(['iw', 'phy', phy, 'info']).stdout
    if not re.search(r'^\s+\* AP\s*$', caps, re.M):
        raise ValueError('Adapter/driver does not advertise AP mode')
    frequency = 2484 if c['channel'] == 14 else 2407 + c['channel'] * 5 if c['channel'] <= 14 else 5000 + c['channel'] * 5
    channel = re.search(rf'^.*\b{frequency} MHz.*$', caps, re.M)
    if not channel or any(x in channel[0].lower() for x in ('disabled', 'no ir', 'radar')):
        raise ValueError('Selected channel is unavailable for AP transmission')
    fd = lock_phy(phy)
    os.close(fd)
    return {'ready': True, 'phy': phy, 'snapshot': addr,
            'original_type': 'managed',
            'original_power': command(['iw', 'dev', c['iface'], 'get', 'power_save'], check=False).stdout.strip(),
            'hostapd_wpe': binary, 'cert_dir': cert}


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
                 'phy': result['phy'], 'snapshot': result['snapshot'], 'cleanup': 'pending',
                 'original_power': result['original_power'], 'radio_changed': False,
                 'started_at': time.time(), 'config': c}
        save_state(path, state)
        source = globals().get('_SOURCE') or Path(__file__).read_text()
        boot = ('import base64;_SOURCE=base64.b64decode(' + repr(base64.b64encode(source.encode()).decode()) + ').decode();'
                'exec(compile(_SOURCE,"wifi_radius_runner","exec"))')
        # The child re-execs this same runner source with _SOURCE defined, exactly like the lab runner.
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
        Radius(state['config'], job_path(payload), state).run()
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
                job = Radius(state['config'], path, state)
                job.save(state='interrupted')
                job.cleanup()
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