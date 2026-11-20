"""Model routing for Sith Flow: one-command switching between local and API backends.

config/models.env holds presets and ROLE_* -> preset; config/secrets.env (0600, never in
git or chat) holds API keys. Applying a change rewrites ROLE_* lines and re-runs the setup
scripts in model-only mode. Workers read their profile config at spawn, so no gateway
restart is needed; Sith picks up its new model in the next chat session.

Special preset JEDI: "use whatever Sith (the default profile) uses", i.e. the model picked
with `hermes model`. Its credentials are shared with the worker profiles:
  - OAuth providers (nous, openai-codex, ...): profiles already fall back to the root
    ~/.hermes/auth.json, nothing to copy.
  - API-key providers: the provider's key env vars are copied from ~/.hermes/.env into the
    worker profile's .env (0600).
JEDI roles are re-synced automatically before each pipeline run when Sith's model changed.
"""
from __future__ import annotations

import functools
import getpass
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent.parent
MODELS_ENV = Path(os.environ.get("HFLOW_MODELS_ENV", ROOT / "config" / "models.env"))
SECRETS_ENV = ROOT / "config" / "secrets.env"
HERMES_HOME = Path(os.environ.get("HERMES_HOME", Path.home() / ".hermes"))
ROLES = ("TRIAGE", "EXPANDER", "EXECUTOR", "VERIFIER", "SUMMARIZER", "JEDI")
PROFILE_OF = {"EXPANDER": "flow-expander", "EXECUTOR": "flow-executor",
              "VERIFIER": "flow-verifier", "SUMMARIZER": "flow-summarizer", "JEDI": "default"}
# Roles that benefit most from a stronger model: the agentic work and its judge.
HYBRID_API_ROLES = ("EXECUTOR", "VERIFIER")
JEDI = "JEDI"
# Providers whose key env var is not in Hermes' PROVIDER_REGISTRY.
EXTRA_KEY_VARS = {"openrouter": ["OPENROUTER_API_KEY"]}


# --------------------------------------------------------------------------- files
def read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                values[key.strip().removeprefix("export ").strip()] = value.strip().strip('"').strip("'")
    return values


def write_env_var(path: Path, name: str, value: str) -> None:
    """Set NAME=value in a .env file, keeping other lines; file mode 0600."""
    lines = [l for l in (path.read_text(encoding="utf-8").splitlines() if path.exists() else [])
             if not re.match(rf"^\s*(export\s+)?{re.escape(name)}=", l)]
    lines.append(f"{name}={value}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(mode=0o600, exist_ok=True)
    path.chmod(0o600)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def load_secrets_into_environ() -> None:
    """Make preset keys visible to triage and child setup scripts. Precedence: shell, then
    config/secrets.env, then ~/.hermes/.env (keys saved by `hermes model`, preset vars only)."""
    for key, value in read_env_file(SECRETS_ENV).items():
        os.environ.setdefault(key, value)
    wanted = {v for k, v in read_env_file(MODELS_ENV).items() if k.endswith("_KEY_ENV") and v}
    for key, value in read_env_file(HERMES_HOME / ".env").items():
        if key in wanted:
            os.environ.setdefault(key, value)


def is_local_url(url: str) -> bool:
    """True for localhost / private-LAN endpoints (traffic never leaves your network)."""
    host = urlparse(url).hostname or ""
    if host in ("localhost", AUTO) or host.endswith((".local", ".localhost", ".lan", ".ts.net")):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:  # a name (hosts file, router DNS, Tailscale MagicDNS): resolve it
        try:
            addr = ipaddress.ip_address(socket.gethostbyname(host))
        except (OSError, ValueError):
            return False
    tailscale = ipaddress.ip_network("100.64.0.0/10")  # Tailscale / CGNAT range
    return addr.is_private or addr.is_loopback or addr in tailscale


def custom_key_env_for(base_url: str) -> str:
    """Hermes' own env-var naming for a custom endpoint key (HERMES_CUSTOM_<HOST>_API_KEY)."""
    u = urlparse(base_url)
    ident = (u.hostname or "") if u.port in (None, 80, 443) else f"{u.hostname}:{u.port}"
    slug = re.sub(r"[^A-Z0-9]+", "_", ident.upper()).strip("_")
    return f"HERMES_CUSTOM_{slug}_API_KEY" if slug else "HERMES_CUSTOM_API_KEY"


# --------------------------------------------------------------------------- hermes helpers
def hermes(profile: str, *args: str) -> subprocess.CompletedProcess:
    cmd = ["hermes"] + ([] if profile == "default" else ["-p", profile]) + list(args)
    return subprocess.run(cmd, capture_output=True, text=True)


def config_get(profile: str, key: str) -> str:
    out = hermes(profile, "config", "get", key).stdout.strip()
    return "" if (not out or out == "null" or out.startswith("Config key not set")) else out


def config_set(profile: str, key: str, value: str) -> None:
    proc = hermes(profile, "config", "set", key, value)
    if proc.returncode != 0:
        sys.exit(f"hermes config set {key} failed for {profile}: {proc.stderr.strip()}")


def config_unset(profile: str, key: str) -> None:
    hermes(profile, "config", "unset", key)


@functools.lru_cache(maxsize=None)
def provider_key_vars(provider: str) -> tuple[str, ...]:
    """Env var names an API-key provider reads, from Hermes' own registry (empty for OAuth)."""
    if provider in EXTRA_KEY_VARS:
        return tuple(EXTRA_KEY_VARS[provider])
    try:
        runtime = json.loads(subprocess.run(["hermes", "--print-runtime-command"],
                                            capture_output=True, text=True).stdout)
        agent_dir = re.search(r"sys\.path\.insert\(0, '([^']+)'\)", runtime[-1]).group(1)
        code = (f"import sys, json; sys.path.insert(0, {agent_dir!r}); import hermes_bootstrap\n"
                "from hermes_cli.auth import PROVIDER_REGISTRY as R\n"
                f"c = R.get({provider!r}); print(json.dumps([c.auth_type, list(c.api_key_env_vars)] if c else None))")
        result = json.loads(subprocess.run([runtime[0], "-I", "-c", code], capture_output=True, text=True).stdout)
    except Exception:
        return ()
    if not result or result[0] != "api_key":
        return ()
    return tuple(result[1])


def raw_model_api_key(config_path: Path) -> str:
    """model.api_key exactly as written in config.yaml. `hermes config get` masks secrets,
    so it cannot be used to copy a key."""
    in_model = False
    for line in config_path.read_text(encoding="utf-8").splitlines():
        if re.match(r"^model:\s*$", line):
            in_model = True
            continue
        if in_model and re.match(r"^[^\s#]", line):  # next top-level key (column-0 comments stay inside)
            break
        m = re.match(r"^\s+api_key:\s*(.*?)\s*$", line) if in_model else None
        if m and m.group(1):
            return m.group(1).strip("'\"")
    return ""


def jedi_model() -> dict[str, str]:
    """What the default profile (Sith) currently uses — set by `hermes model`."""
    return {
        "provider": config_get("default", "model.provider"),
        "model": config_get("default", "model.default"),
        "base_url": config_get("default", "model.base_url"),
        "api_mode": config_get("default", "model.api_mode"),
        "api_key": raw_model_api_key(HERMES_HOME / "config.yaml"),
        "reasoning": config_get("default", "agent.reasoning_effort"),
        "key_env": "",
    }


def jedi_credentials_ok(info: dict[str, str]) -> bool:
    if info["provider"] == "custom":
        return True
    key_vars = provider_key_vars(info["provider"])
    if not key_vars:  # OAuth / SDK auth: shared via the root auth store
        return True
    root_env = read_env_file(HERMES_HOME / ".env")
    return any(root_env.get(v) or os.environ.get(v) for v in key_vars)


# --------------------------------------------------------------------------- presets
def presets(cfg: dict[str, str]) -> list[str]:
    return sorted({k[: -len("_PROVIDER")] for k in cfg if k.endswith("_PROVIDER")} | {JEDI})


def preset_info(cfg: dict[str, str], name: str) -> dict[str, str]:
    if name == JEDI:
        return jedi_model()
    info = {f: cfg.get(f"{name}_{f.upper()}", "") for f in ("provider", "model", "base_url", "key_env")}
    if not info["provider"] or not info["model"]:
        sys.exit(f"preset '{name}' is not defined in {MODELS_ENV} (available: {', '.join(presets(cfg))})")
    if is_auto(info["base_url"]):
        info["base_url"] = resolve_url(info["base_url"], cfg.get("AUTO_HOSTS", ""), info["model"])
    return info


# --------------------------------------------------------------------------- auto host discovery
# A preset may say  LOCAL_BASE_URL=http://auto:8080/v1  instead of a fixed IP: the model server is
# found on the LAN — any machine (the Windows PC, an Nvidia box, this Mac): last known address →
# AUTO_HOSTS names → a scan of this Mac's own /24 subnets (+ AUTO_SUBNETS) on that port, checked with
# GET <path>/models. Without a port (http://auto/v1) the usual ones are tried (AUTO_PORTS). With
# several servers on the LAN, the one serving the preset's model wins, so two presets (e.g. LOCAL and
# NVIDIA, each with its own model) each find their own machine. A new address is remembered
# (config/.hosts.json) and every profile still pointing at the old one is re-pointed.
#   flow_models.py discover      lists every model server on the LAN and what it serves
HOSTS_CACHE = ROOT / "config" / ".hosts.json"
AUTO = "auto"
RESCAN_AFTER_MISS = 30          # seconds: a server that is off is not re-scanned on every call
DEFAULT_PORTS = "8080,8000,1234,11434,5000,30000"   # llama.cpp, vLLM, LM Studio, Ollama, others


def is_auto(url: str) -> bool:
    return (urlparse(url or "").hostname or "") == AUTO


def _with_host(url: str, host: str, port: int | None = None) -> str:
    u = urlparse(url)
    port = port or u.port
    return u._replace(netloc=f"{host}:{port}" if port else host).geturl()


def _models(url: str, timeout: float = 1.5) -> list[str] | None:
    """Model ids an OpenAI-compatible server lists ([] = answers but lists none / needs a key), None = no
    such server there."""
    try:
        req = urllib.request.Request(url.rstrip("/") + "/models", headers={"User-Agent": "hermes-flow/1.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read(200_000) or b"{}")
    except Exception as exc:
        # a key-protected model server answers 401/403 with a JSON error; other apps (AirPlay on :5000…) don't
        if getattr(exc, "code", None) in (401, 403):
            try:
                body = json.loads(exc.read(20_000) or b"{}")
                return [] if isinstance(body, dict) and "error" in body else None
            except Exception:
                return None
        return None
    if not isinstance(data, dict) or not isinstance(data.get("data", data.get("models")), list):
        return None
    items = data.get("data") or data.get("models") or []
    return [str(m.get("id") or m.get("name") or "") for m in items if isinstance(m, dict)]


def _score(ids: list[str] | None, model: str) -> int:
    """2 = serves this model, 1 = a model server that does not say (or no model asked), 0 = no."""
    if ids is None:
        return 0
    if not model or not ids:
        return 1
    m = model.lower()
    return 2 if any(m == i.lower() or m in i.lower() or i.lower() in m for i in ids if i) else 0


def _subnets(extra: str = "") -> list[ipaddress.IPv4Network]:
    nets = []
    try:
        out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        out = ""
    for ip in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out):
        addr = ipaddress.ip_address(ip)
        if addr.is_private and not addr.is_loopback and not ip.startswith("169.254."):
            nets.append(ipaddress.ip_network(f"{ip}/24", strict=False))
    for cidr in (c.strip() for c in extra.split(",") if c.strip()):
        try:
            net = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        if net.prefixlen >= 20 and net.is_private:      # at most 4096 addresses, LAN only
            nets.append(net)
    return list(dict.fromkeys(nets))


def _port_open(host: str, port: int, timeout: float = 0.35) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _ports(template: str, cfg_ports: str = "") -> list[int]:
    port = urlparse(template).port
    return [port] if port else [int(p) for p in (cfg_ports or DEFAULT_PORTS).split(",") if p.strip().isdigit()]


def scan_lan(template: str, extra_subnets: str = "", cfg_ports: str = "") -> list[tuple[str, int, list[str]]]:
    """Every (host, port, model ids) on the LAN answering <path>/models on the template's port(s)."""
    targets = [(str(h), p) for net in _subnets(extra_subnets) for h in net.hosts() for p in _ports(template, cfg_ports)]
    with ThreadPoolExecutor(max_workers=192) as pool:
        open_ = [t for t, ok in zip(targets, pool.map(lambda t: _port_open(*t), targets)) if ok]
        found = list(pool.map(lambda t: (t[0], t[1], _models(_with_host(template, t[0], t[1]))), open_))
    return [(h, p, ids) for h, p, ids in found if ids is not None]


def _hosts_cache() -> dict:
    try:
        return json.loads(HOSTS_CACHE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _auto_cfg() -> dict[str, str]:
    try:
        return read_env_file(MODELS_ENV)
    except OSError:
        return {}


@functools.lru_cache(maxsize=None)
def resolve_url(template: str, hints: str = "", model: str = "") -> str:
    """http://auto:8080/v1 → http://<found host>:8080/v1 (the last known address, or the template, when
    nothing answers now)."""
    if not is_auto(template):
        return template
    cfg = _auto_cfg()
    key = f"{template}#{model}" if model else template
    cache = _hosts_cache()
    entry = cache.get(key, {})
    old, old_port = entry.get("host", ""), entry.get("port")
    tries = ([(old, old_port)] if old else []) + \
        [(h.strip(), p) for h in hints.split(",") if h.strip() for p in _ports(template, cfg.get("AUTO_PORTS", ""))]
    scored = [(host, port, _score(_models(_with_host(template, host, port)), model)) for host, port in dict.fromkeys(tries)]
    best = next(((h, p) for h, p, sc in scored if sc == 2 or (sc == 1 and not model)), None)
    maybe = next(((h, p) for h, p, sc in scored if sc == 1), None)      # answers, but does not list the model
    if best is None and maybe == ((old, old_port) if old else None):
        best = maybe                    # the known server, just without a model list: no need to scan
    if best is None and time.time() - entry.get("miss_at", 0) > RESCAN_AFTER_MISS:
        found = [(h, p, _score(ids, model)) for h, p, ids in
                 scan_lan(template, cfg.get("AUTO_SUBNETS", ""), cfg.get("AUTO_PORTS", ""))]
        found = sorted((f for f in found if f[2] > 0), key=lambda f: -f[2])
        best = (found[0][0], found[0][1]) if found else maybe
        if best is None:
            entry["miss_at"] = time.time()
    if best:
        entry.update(host=best[0], port=best[1], at=time.strftime("%Y-%m-%d %H:%M:%S"), miss_at=0)
    cache[key] = entry
    try:
        HOSTS_CACHE.write_text(json.dumps(cache, indent=1), encoding="utf-8")
    except OSError:
        pass
    host, port = best or (old, old_port)
    if best and old and best != (old, old_port):
        print(f"↻ {template} ({model or 'any model'}): server moved {old} → {best[0]}; re-pointing profiles",
              file=sys.stderr)
        repoint(template, best[0], best[1], old, old_port)
    return _with_host(template, host, port) if host else template


def discover() -> int:
    cfg = _auto_cfg()
    print("Model servers on this network (GET /v1/models):")
    rows = scan_lan("http://auto/v1", cfg.get("AUTO_SUBNETS", ""), cfg.get("AUTO_PORTS", ""))
    for host, port, ids in sorted(rows, key=lambda r: tuple(int(x) for x in r[0].split(".")) + (r[1],)):
        print(f"  http://{host}:{port}/v1   {', '.join(i for i in ids if i)[:100] or '(no model list / needs a key)'}")
    if not rows:
        print("  none found — is the server on, listening on 0.0.0.0 (not 127.0.0.1), and the firewall open?")
    print("\nA machine of its own = a preset of its own in config/models.env, e.g.\n"
          "  NVIDIA_PROVIDER=custom\n  NVIDIA_MODEL=<a model id above>\n  NVIDIA_BASE_URL=http://auto:<port>/v1\n"
          "then  hflow --set executor=NVIDIA  or  code_run.py --model hermes:NVIDIA")
    return 0


def repoint(template: str, host: str, port: int | None = None, old: str = "", old_port: int | None = None) -> list[str]:
    """Profiles whose model URL is still the old address of this server → the new one; then Sith's
    fallback chain and the coding profile marker. Returns the profiles changed."""
    new = urlparse(_with_host(template, host, port))
    olds = {(old, old_port or new.port), (AUTO, urlparse(template).port)}
    changed = []
    profiles = ["default"] + [p.name for p in (HERMES_HOME / "profiles").glob("*") if p.is_dir()]
    for prof in profiles:
        cur = config_get(prof, "model.base_url")
        u = urlparse(cur) if cur else None
        if u and (u.hostname, u.port) in olds and u.path.rstrip("/") == new.path.rstrip("/"):
            config_set(prof, "model.base_url", new.geturl())
            changed.append(prof)
    try:
        sync_jedi_fallback(quiet=True)
    except (SystemExit, Exception):
        pass
    (ROOT / "runs" / "claude" / "coder-preset.json").unlink(missing_ok=True)
    return changed


def key_ok(name: str, info: dict[str, str]) -> bool:
    """Custom endpoints may run without a key; API providers need theirs."""
    if name == JEDI:
        return jedi_credentials_ok(info)
    return info["provider"] == "custom" or not info["key_env"] or bool(os.environ.get(info["key_env"]))


def reachable(base_url: str, timeout: float = 3.0) -> bool:
    try:
        # Some API gateways (Cloudflare WAF) reject the default Python-urllib User-Agent.
        req = urllib.request.Request(base_url.rstrip("/") + "/models", headers={"User-Agent": "hermes-flow/1.0"})
        urllib.request.urlopen(req, timeout=timeout)
        return True
    except Exception as exc:  # 401 still means the server is up
        return getattr(exc, "code", None) in (401, 403)


def local_roles_down(cfg: dict[str, str], roles: tuple[str, ...]) -> dict[str, str]:
    """{ROLE: base_url} for roles on a local endpoint that is not answering right now."""
    urls = {}
    for role in roles:
        info = preset_info(cfg, cfg.get(f"ROLE_{role}", "LOCAL"))
        if info["provider"] == "custom" and info["base_url"] and is_local_url(info["base_url"]):
            urls[role] = info["base_url"]
    up = {url: reachable(url) for url in set(urls.values())}
    return {role: url for role, url in urls.items() if not up[url]}


def api_roles_rejected(cfg: dict[str, str], roles: tuple[str, ...]) -> dict[str, str]:
    """{ROLE: preset} for roles on a remote API whose key the provider refuses (HTTP 401/403),
    so a dead key stops the run before dispatch instead of crashing the first worker (exit 78)."""
    load_secrets_into_environ()
    presets_of = {role: cfg.get(f"ROLE_{role}", "LOCAL") for role in roles}
    verdict: dict[str, bool] = {}
    for preset in set(presets_of.values()):
        info = preset_info(cfg, preset)
        if not info["base_url"] or is_local_url(info["base_url"]) or not info.get("key_env"):
            continue
        key, base = os.environ.get(info["key_env"], ""), info["base_url"].rstrip("/")
        headers = {"User-Agent": "hermes-flow/1.0"}
        if info["provider"] == "anthropic":
            headers.update({"x-api-key": key, "anthropic-version": "2023-06-01"})
        else:
            headers["Authorization"] = f"Bearer {key}"
        # OpenRouter's /models is public; /key needs a valid key. Elsewhere /models is gated.
        req = urllib.request.Request(base + ("/key" if info["provider"] == "openrouter" else "/models"),
                                     headers=headers)
        try:
            urllib.request.urlopen(req, timeout=10).close()
            verdict[preset] = False
        except Exception as exc:  # down / timeout is reported by the worker itself
            verdict[preset] = getattr(exc, "code", None) in (401, 403)
            if hasattr(exc, "close"):
                exc.close()
    return {role: p for role, p in presets_of.items() if verdict.get(p)}


# --------------------------------------------------------------------------- show
def actual_models() -> dict[str, tuple[str, str]]:
    """{ROLE: (provider, model)} as configured in each profile right now."""
    def read(role: str) -> tuple[str, tuple[str, str]]:
        prof = PROFILE_OF[role]
        return role, (config_get(prof, "model.provider"), config_get(prof, "model.default"))
    with ThreadPoolExecutor(max_workers=8) as pool:
        return dict(pool.map(read, PROFILE_OF))


def show() -> int:
    load_secrets_into_environ()
    cfg = read_env_file(MODELS_ENV)
    actual = actual_models()
    drift = False
    print(f"{'role':<11} {'preset':<11} {'model in use':<48} status")
    for role in ROLES:
        name = cfg.get(f"ROLE_{role}", "LOCAL")
        info = preset_info(cfg, name)
        provider, model = actual.get(role, (info["provider"], info["model"]))
        notes = []
        if (provider, model) != (info["provider"], info["model"]):
            if role == "JEDI":
                name = "(own)"
                notes.append("set via `hermes model`")
            else:
                drift = True
                notes.append(f"✗ expected {info['provider']}:{info['model']}")
        local = provider == "custom" and is_local_url(info["base_url"] if name not in ("(own)",) else
                                                      config_get("default", "model.base_url"))
        if name == JEDI:
            notes.insert(0, "follows Sith")
        if not local and name not in ("(own)",) and not key_ok(name, info):
            notes.append("✗ no key → " + ("`hermes model`" if name == JEDI else f"hflow --set-key {name}"))
        notes.insert(0, "local" if local else "API")
        print(f"{role.lower():<11} {name:<11} {provider + ':' + model:<48} {', '.join(notes)}")
    print(f"\npresets: {', '.join(presets(cfg))}   default API preset: {cfg.get('DEFAULT_API') or '(none — Sith asks)'}")
    if drift:
        print("⚠ some profiles differ from models.env → run  hflow --sync")
    return 0


# --------------------------------------------------------------------------- change
def plan_mode(spec: str, cfg: dict[str, str], include_jedi: bool) -> dict[str, str]:
    """'local' | 'api[:PRESET]' | 'hybrid[:PRESET]' -> {ROLE: preset}."""
    mode, _, api = spec.partition(":")
    api = (api or cfg.get("DEFAULT_API", "")).upper()
    roles = [r for r in ROLES if include_jedi or r != "JEDI"]
    if mode == "local":
        return _cross_verifier({r: "LOCAL" for r in roles}, cfg)
    if mode not in ("api", "hybrid"):
        sys.exit(f"unknown mode {spec!r}: use local | api[:PRESET] | hybrid[:PRESET]")
    if not api:
        sys.exit(f"NO_API: DEFAULT_API is empty in config/models.env — ask the user which API, then "
                 f"`hflow --mode {mode}:<PRESET>` (presets: {', '.join(presets(cfg))}; key: hflow --set-key <PRESET>)")
    plan = {r: (api if mode == "api" or r in HYBRID_API_ROLES else "LOCAL") for r in roles}
    return _cross_verifier(_jedi_plan(plan, api), cfg)


def _cross_verifier(plan: dict[str, str], cfg: dict[str, str]) -> dict[str, str]:
    """Put the verifier on CROSS_VERIFIER unless that is the executor's model anyway."""
    cross = cfg.get("CROSS_VERIFIER", "").upper()
    if cross and "VERIFIER" in plan and "EXECUTOR" in plan:
        if preset_info(cfg, cross)["model"] != preset_info(cfg, plan["EXECUTOR"])["model"]:
            plan["VERIFIER"] = cross
    return plan


def _jedi_plan(plan: dict[str, str], api: str) -> dict[str, str]:
    """Drop roles that cannot or should not follow Sith when the API preset is JEDI."""
    if api == JEDI:
        plan.pop("JEDI", None)  # Sith keeps its own `hermes model` choice
        if plan.get("TRIAGE") == JEDI and jedi_model()["provider"] != "custom":
            plan.pop("TRIAGE")  # triage needs an OpenAI-compatible URL; keep its current preset
    return plan


def plan_set(items: list[str]) -> dict[str, str]:
    """['executor=OPENROUTER', 'all=LOCAL'] -> {ROLE: preset}."""
    changes: dict[str, str] = {}
    for item in items:
        role, _, name = item.partition("=")
        role, name = role.strip().upper(), name.strip().upper()
        if not name or (role != "ALL" and role not in ROLES):
            sys.exit(f"--set expects ROLE=PRESET with ROLE in {[r.lower() for r in ROLES]} or all, got {item!r}")
        for r in (ROLES if role == "ALL" else (role,)):
            if name == JEDI and r == "JEDI":
                print("ℹ jedi=JEDI is circular: Sith always uses its own `hermes model` choice unless set to a preset")
                continue
            if name == JEDI and r == "TRIAGE" and jedi_model()["provider"] != "custom":
                print("ℹ triage keeps its preset: it needs an OpenAI-compatible URL (use e.g. triage=OPENROUTER)")
                continue
            changes[r] = name
    return changes


def sync_provider_plugin(profile: str, provider: str) -> None:
    """Mirror a root-installed provider plugin (e.g. antigravity-oauth) into a worker profile."""
    if not provider or profile == "default":
        return
    src = HERMES_HOME / "plugins" / provider
    if not src.is_dir():
        return
    dst = HERMES_HOME / "profiles" / profile / "plugins" / provider
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink() and not dst.exists():
        dst.unlink()
    if not dst.exists():
        dst.symlink_to(src)
    hermes(profile, "plugins", "enable", provider)


def apply_jedi_to(profile: str, info: dict[str, str]) -> str:
    """Copy Sith's model + credentials into a worker profile."""
    env_path = Path(hermes(profile, "config", "env-path").stdout.strip())
    root_env = read_env_file(HERMES_HOME / ".env")
    sync_provider_plugin(profile, info["provider"])
    config_set(profile, "model.provider", info["provider"])
    config_set(profile, "model.default", info["model"])
    if info["base_url"]:
        config_set(profile, "model.base_url", info["base_url"])
    else:
        config_unset(profile, "model.base_url")
    if info.get("api_mode"):
        config_set(profile, "model.api_mode", info["api_mode"])
    else:
        config_unset(profile, "model.api_mode")

    copied: list[str] = []
    ref = re.fullmatch(r"\$\{(?:env:)?([A-Za-z_][A-Za-z0-9_]*)\}", info["api_key"] or "")
    if info["api_key"]:
        # Sith may hold a literal key (written by `hermes model`). Workers get a ${VAR}
        # reference instead, with the value in their private .env — never in config.yaml.
        var = ref.group(1) if ref else custom_key_env_for(info["base_url"])
        val = (root_env.get(var) or os.environ.get(var)) if ref else info["api_key"]
        if val:
            write_env_var(env_path, var, val)
            copied.append(var)
        config_set(profile, "model.api_key", f"${{{var}}}")
    else:
        config_unset(profile, "model.api_key")
    for var in provider_key_vars(info["provider"]):
        if val := root_env.get(var) or os.environ.get(var):
            write_env_var(env_path, var, val)
            copied.append(var)

    # The team keeps its own thinking level (TEAM_REASONING in models.env); Sith's is only a fallback.
    reasoning = read_env_file(MODELS_ENV).get("TEAM_REASONING") or info["reasoning"]
    if reasoning:
        config_set(profile, "agent.reasoning_effort", reasoning)
    auth = (f"key: {', '.join(copied)} copied" if copied
            else "OAuth/shared login" if info["provider"] != "custom" else "no key")
    return f"  ✓ {profile} → [JEDI] {info['provider']}:{info['model']} ({auth})"


def sync_jedi_roles(cfg: dict[str, str] | None = None, *, quiet: bool = False, force: bool = False) -> None:
    """Re-apply roles that follow Sith; skips profiles already matching unless force."""
    cfg = cfg if cfg is not None else read_env_file(MODELS_ENV)
    roles = [r for r in PROFILE_OF if r != "JEDI" and cfg.get(f"ROLE_{r}") == JEDI]
    if not roles:
        return
    info = jedi_model()
    for role in roles:
        profile = PROFILE_OF[role]
        if not force and (config_get(profile, "model.provider"), config_get(profile, "model.default")) == (
                info["provider"], info["model"]):
            continue
        line = apply_jedi_to(profile, info)
        if not quiet:
            print(line)
        else:
            print(f"↻ {profile} re-synced to Sith's model {info['provider']}:{info['model']}", file=sys.stderr)


def sync_jedi_fallback(cfg: dict[str, str] | None = None, quiet: bool = False) -> list[str]:
    """Sith's own fallback chain (Hermes `fallback_model`) from JEDI_FALLBACK presets: when Sith's model
    fails (provider down, 5xx, quota), Hermes switches to the next entry for that turn. Presets equal to
    Sith's current model or without credentials are left out. Returns the presets applied."""
    cfg = cfg if cfg is not None else read_env_file(MODELS_ENV)
    names = [n.strip().upper() for n in cfg.get("JEDI_FALLBACK", "").split(",") if n.strip()]
    load_secrets_into_environ()
    jedi = jedi_model()
    chain, used = [], []
    for name in names:
        if name == JEDI or name not in presets(cfg):
            continue
        info = preset_info(cfg, name)
        same = (info["provider"], info["model"], info["base_url"].rstrip("/")) == \
            (jedi["provider"], jedi["model"], (jedi["base_url"] or "").rstrip("/"))
        if same or not key_ok(name, info):
            continue
        entry = {"provider": info["provider"], "model": info["model"]}
        if info["provider"] == "custom" and info["base_url"]:
            entry["base_url"] = info["base_url"]
        if info["key_env"] and (os.environ.get(info["key_env"]) or read_env_file(HERMES_HOME / ".env").get(info["key_env"])):
            entry["key_env"] = info["key_env"]
            if not read_env_file(HERMES_HOME / ".env").get(info["key_env"]) and os.environ.get(info["key_env"]):
                write_env_var(HERMES_HOME / ".env", info["key_env"], os.environ[info["key_env"]])
        chain.append(entry)
        used.append(name)
    if chain:
        config_set("default", "fallback_model", json.dumps(chain))
        # Fail over after one retry instead of three (3 × up-to-60 s back-off before the fallback
        # is tried), so a provider outage costs seconds, not minutes.
        config_set("default", "agent.api_max_retries", "1")
    else:
        config_unset("default", "fallback_model")
        config_unset("default", "agent.api_max_retries")
    if not quiet:
        print("✓ Sith fallback: " + (" → ".join(used) if used else "(none)"))
    return used


def apply(changes: dict[str, str], quiet: bool = False) -> int:
    """quiet: no per-profile lines or table (the switch-around for one run); errors still show."""
    if not quiet:
        return _apply(changes)
    import contextlib
    import io
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            code = _apply(changes, quiet=True)
    except subprocess.CalledProcessError as exc:
        buf.write(f"{exc.stdout or ''}{exc.stderr or ''}✗ {Path(exc.cmd[0]).name} failed (exit {exc.returncode})\n")
        code = 1
    if code != 0:
        print(buf.getvalue(), end="")
    return code


def _apply(changes: dict[str, str], quiet: bool = False) -> int:
    if not changes:
        print("nothing to change")
        return 0
    load_secrets_into_environ()
    cfg = read_env_file(MODELS_ENV)
    infos = {name: preset_info(cfg, name) for name in set(changes.values())}
    missing = [name for name, info in infos.items() if not key_ok(name, info)]
    if missing:
        for name in sorted(missing):
            hint = "run `hermes model` and finish its key/login step" if name == JEDI \
                else f"run  hflow --set-key {name}  (in a terminal)"
            print(f"✗ preset {name} has no credentials: {hint}")
        return 1

    text = MODELS_ENV.read_text(encoding="utf-8")
    for role, name in changes.items():
        text, n = re.subn(rf"(?m)^ROLE_{role}=.*$", f"ROLE_{role}={name}", text)
        if n == 0:
            text += f"\nROLE_{role}={name}\n"
    MODELS_ENV.write_text(text, encoding="utf-8")
    cfg = read_env_file(MODELS_ENV)

    # Bash setup handles fixed presets (it skips JEDI roles); Python handles JEDI roles.
    env = dict(os.environ)
    out = {"capture_output": True, "text": True} if quiet else {}
    if any(r not in ("JEDI", "TRIAGE") for r in changes):
        subprocess.run([str(ROOT / "scripts" / "setup-profiles.sh"), "--models-only"], env=env, check=True, **out)
    if "JEDI" in changes:
        subprocess.run([str(ROOT / "scripts" / "setup-sith.sh"), "--model-only"], env=env, check=True, **out)
        sync_jedi_fallback(cfg, quiet=quiet)
    sync_jedi_roles(cfg, force=True)

    for name, info in infos.items():
        if info["provider"] == "custom" and info["base_url"] and not reachable(info["base_url"]):
            fix = ("start the local server (windows/start-llama-server.ps1) before running tasks"
                   if is_local_url(info["base_url"]) else "the provider is down or blocking right now")
            print(f"⚠ {name}: {info['base_url']} is not reachable right now — {fix}")
    print()
    show()
    if "JEDI" in changes:
        print("\nSith uses the new model from its next chat session.")
    return 0


# --------------------------------------------------------------------------- keys
def jedi_is_local() -> bool:
    return config_get("default", "model.provider") == "custom" and is_local_url(
        config_get("default", "model.base_url"))


def set_key(name: str, from_stdin: bool = False) -> int:
    name = name.upper()
    if name == JEDI:
        sys.exit("JEDI uses Sith's own credentials: run `hermes model` to change them")
    cfg = read_env_file(MODELS_ENV)
    info = preset_info(cfg, name)
    if not info["key_env"]:
        sys.exit(f"preset {name} has no KEY_ENV")
    if from_stdin:
        # Only while Sith runs on a LAN/localhost model: a key pasted into chat then never
        # leaves this network. With Sith on an external API the chat itself goes to that API.
        if not jedi_is_local():
            sys.exit("--key-stdin is allowed only while Sith runs on a local model; "
                     f"run  hflow --set-key {name}  in your terminal instead")
        value = sys.stdin.read().strip()
    elif not sys.stdin.isatty():
        sys.exit("--set-key needs an interactive terminal (or --key-stdin while Sith is on a local model)")
    else:
        value = getpass.getpass(f"{info['key_env']} for {name} (input hidden): ").strip()
    if not value:
        sys.exit("empty key, nothing saved")
    write_env_var(SECRETS_ENV, info["key_env"], value)
    print(f"✓ saved {info['key_env']} to {SECRETS_ENV} (0600)")

    # Push the key into every profile that currently uses this preset.
    users = {r for r in ROLES if cfg.get(f"ROLE_{r}") == name}
    # Leave Sith alone if it was moved to another model with `hermes model`.
    if "JEDI" in users and (config_get("default", "model.provider"), config_get("default", "model.default")) != (
            info["provider"], info["model"]):
        users.discard("JEDI")
    if users:
        os.environ[info["key_env"]] = value
        return apply({r: name for r in users})
    print(f"Switch to it with:  hflow --mode api:{name}   or   hflow --set executor={name}")
    return 0


if __name__ == "__main__":   # used by the bash setup scripts
    if len(sys.argv) >= 3 and sys.argv[1] == "resolve-url":
        _cfg = read_env_file(MODELS_ENV)
        print(resolve_url(sys.argv[2], _cfg.get("AUTO_HOSTS", ""), sys.argv[3] if len(sys.argv) > 3 else ""))
    elif len(sys.argv) == 2 and sys.argv[1] == "discover":
        sys.exit(discover())
    else:
        sys.exit("usage: flow_models.py resolve-url <url> [model] | discover")
