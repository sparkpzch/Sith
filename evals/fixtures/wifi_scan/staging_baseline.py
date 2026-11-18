"""Frozen historical staging function; dependencies injected by offline verifier.

Source: plugins/aunda-parallels/__init__.py
Revision: 95f07fb8d869afc0b2eb4bcadd8fd4ffb4f6d4b7
SHA-256 covers the exact function source, from def through its final newline.
"""
SOURCE_REVISION = "95f07fb8d869afc0b2eb4bcadd8fd4ffb4f6d4b7"
FUNCTION_SHA256 = "c08bf0a1123b97cffee59439d36755ef3a62f6598e9b5346e31d40bcb646546f"

def _verified_crack_input(ctx, backend, capture, is_local):
    """Stage existing hash evidence before offering a plan; no capture or cracking."""
    if not capture.endswith('.22000'):
        raise ValueError('use verified capture_22000 from wifi_capture, not raw .cap/.pcapng; verify evidence before proposing a plan')
    if backend == 'mac' and not is_local:
        directory = Path.home() / '.aunda' / 'evidence'
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        staged = str(directory / (uuid.uuid4().hex + '.22000'))
        ok, reason = _scp_from_vm(ctx, capture, staged)
        if not ok:
            raise ValueError('hash could not be staged from the VM: ' + str(reason))
        capture = staged
        os.chmod(capture, 0o600)
    return capture, _crack_input_digest(ctx, backend, capture)
