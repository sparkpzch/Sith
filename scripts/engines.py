"""Coding engines behind code_run.py — one harness, several models.

An engine is a coding agent CLI that edits files in a folder by itself. code_run.py gives every
engine the same guarantees (locked checks run by code, snapshots + undo, regression baseline,
cross-model review, round caps, live progress); this module only knows how to start each one and
how to read its event stream.

    claude:<haiku|sonnet|opus>   Claude Code CLI on the user's Claude Pro login (shared 5-h quota)
    hermes:<PRESET>              Hermes Agent as a single coding agent (profile flow-coder) on any
                                 models.env preset — local llama-server, LM Studio, OpenRouter…
    codex:<PRESET>               OpenAI Codex CLI on a preset whose server speaks the Responses API,
                                 or codex:CODEX = Codex's own ChatGPT login
    antigravity:<model>          Native Google Antigravity CLI model discovery; execution blocked

Spec shortcuts: `sonnet` = claude:sonnet · `LOCAL` = hermes:LOCAL · `local` / `api` = the engine
config/models.env names in CODE_LOCAL / CODE_API. Every engine's events are translated into the
Claude Code stream-json shape, so the live view and logs read the same whatever did the work.
"""
from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import flow_models

CLAUDE_MODELS = ("haiku", "sonnet", "opus")
CODER_PROFILE = os.environ.get("HFLOW_CODER_PROFILE", "flow-coder")
CODEX_LOGIN = "CODEX"            # codex:CODEX = Codex on its own ChatGPT login and default model
COST = {"claude": "Claude Pro quota", "local": "free (runs at home)", "api": "paid per token",
        "codex-login": "ChatGPT plan quota"}
POINTED = Path(os.environ.get("HFLOW_CLAUDE_STATE", flow_models.ROOT / "runs" / "claude")) / "coder-preset.json"
ANTIGRAVITY_UNSUPPORTED = "Antigravity execution is unsupported until sandbox and effective scope are verified"
AGY_DISCOVERY_TIMEOUT = 5
AGY_MODEL_ROW = re.compile(r"[ \t]*([A-Za-z0-9][A-Za-z0-9._-]*)(?: {2,}| *\t[ \t]*)([^\s].*)")
AGY_LOGIN_REQUIRED = re.compile(r"\b(?:not (?:signed|logged) in|(?:please|to continue,?) (?:sign|log) in|"
                                r"(?:sign|log) in by launch(?:ing)?|launch(?:ing)?\b[^\n]*\b(?:sign|log) in)\b", re.I)


@dataclass
class Engine:
    kind: str                      # claude | hermes | codex | antigravity
    model: str                     # native model name or the preset's model id
    preset: str = ""               # models.env preset (hermes / codex)
    info: dict = field(default_factory=dict)

    @property
    def spec(self) -> str:
        return f"{self.kind}:{self.preset or self.model}"

    @property
    def label(self) -> str:
        if self.kind == "claude":
            return f"Claude Code ({self.model})"
        if self.kind == "antigravity":
            return f"Google Antigravity ({self.model})"
        name = {"hermes": "Hermes coder", "codex": "Codex"}[self.kind]
        return f"{name} ({self.preset}: {self.model})" if self.preset != CODEX_LOGIN else f"{name} (ChatGPT login)"

    @property
    def cost(self) -> str:
        if self.kind == "claude":
            return COST["claude"]
        if self.kind == "antigravity":
            return "unknown"
        if self.preset == CODEX_LOGIN:
            return COST["codex-login"]
        url = self.info.get("base_url", "")
        return COST["local"] if self.info.get("provider") == "custom" and url and flow_models.is_local_url(url) \
            else COST["api"]


class SpecError(ValueError):
    pass


CODE_KEYS = ("CODE_LOCAL", "CODE_API", "CODE_REVIEWER", "CODE_FALLBACK")


def models_cfg() -> dict[str, str]:
    """models.env, with CODE_* overridable from the environment (evals and self-tests pin them)."""
    flow_models.load_secrets_into_environ()
    cfg = flow_models.read_env_file(flow_models.MODELS_ENV)
    cfg.update({k: os.environ[k] for k in CODE_KEYS if k in os.environ})
    return cfg


def parse(spec: str, cfg: dict[str, str] | None = None) -> Engine:
    """'sonnet' · 'claude:opus' · 'hermes:LOCAL' · 'codex:OPENROUTER' · 'LOCAL' · 'local' · 'api'."""
    prefix, sep, model = (spec or "").partition(":")
    if prefix.lower() == "antigravity":
        if not sep or not model.strip() or not model.isprintable():
            raise SpecError("use antigravity:<model> with a nonempty, printable model name")
        return Engine("antigravity", model)
    cfg = cfg if cfg is not None else models_cfg()
    raw = (spec or "").strip()
    alias = {"local": "CODE_LOCAL", "api": "CODE_API", "review": "CODE_REVIEWER"}.get(raw.lower())
    if alias:
        if not cfg.get(alias):
            if alias == "CODE_API":
                raise SpecError("NO_API: no API engine is set (CODE_API in config/models.env is empty) — ask the "
                                "user which one: claude:<haiku|sonnet|opus>, or hermes:<PRESET> after "
                                "`hflow --set-key <PRESET>` (OPENROUTER, ANTHROPIC)")
            raise SpecError(f"'{raw}' means {alias} in config/models.env, which is not set")
        raw = cfg[alias]
    if raw.lower() == "claude":
        raw = "claude:sonnet"
    kind, _, name = raw.partition(":") if ":" in raw else ("", "", raw)
    kind = kind.lower()
    if not kind:
        if name.lower() in CLAUDE_MODELS or name.lower().startswith("claude-"):
            kind = "claude"
        else:
            kind = "hermes"
    if kind == "claude":
        if not re.fullmatch(r"[\w.\-\[\]]+", name):
            raise SpecError(f"bad Claude model {name!r}")
        return Engine("claude", name.lower() if name.lower() in CLAUDE_MODELS else name)
    if kind not in ("hermes", "codex"):
        if kind == "antigravity":
            raise SpecError("select Antigravity explicitly with antigravity:<model>")
        raise SpecError(f"unknown engine {kind!r} (claude, hermes, codex, antigravity)")
    preset = name.upper()
    if kind == "codex" and preset == CODEX_LOGIN:
        return Engine("codex", "", CODEX_LOGIN)
    known = flow_models.presets(cfg)
    if preset not in known:
        raise SpecError(f"preset {name!r} is not in config/models.env (available: {', '.join(known)})")
    info = dict(flow_models.preset_info(cfg, preset))
    return Engine(kind, info["model"], preset, info)


# --------------------------------------------------------------------------- health (before spending anything)
def _post_json(url: str, body: dict, key: str, timeout: float) -> int:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "hermes-flow/1.0",
                                          **({"Authorization": f"Bearer {key}"} if key else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status
    except Exception as exc:
        return getattr(exc, "code", 0) or 0


@functools.lru_cache(maxsize=None)
def _reachable(url: str) -> bool:
    return flow_models.reachable(url, timeout=3.0)


def _key(info: dict) -> str:
    var = info.get("key_env") or ""
    if not var:
        return ""
    return os.environ.get(var) or flow_models.read_env_file(flow_models.HERMES_HOME / ".env").get(var, "")


def discover_antigravity() -> tuple[str, str, dict[str, str]]:
    """Return a discovery verdict, safe diagnostic, and the native slug-to-label catalog."""
    agy = shutil.which("agy")
    if not agy:
        return "ENGINE_MISSING", "agy was not found on PATH", {}
    # Native CLI owns its login. Keep other providers' credentials out of the child environment.
    env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "LANG", "LC_ALL") if k in os.environ}
    env.update(TERM="dumb", NO_COLOR="1")
    try:
        proc = subprocess.run([agy, "models"], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", errors="replace",
                              timeout=AGY_DISCOVERY_TIMEOUT, env=env)
    except subprocess.TimeoutExpired:
        return "DISCOVERY_UNKNOWN", f"agy models timed out after {AGY_DISCOVERY_TIMEOUT}s", {}
    except OSError:
        return "DISCOVERY_UNKNOWN", "could not launch agy models", {}
    if proc.returncode:
        if AGY_LOGIN_REQUIRED.search(proc.stderr + "\n" + proc.stdout):
            return "NOT_LOGGED_IN", "for model discovery, sign in by launching agy yourself in Terminal", {}
        return "DISCOVERY_UNKNOWN", f"agy models failed (exit {proc.returncode})", {}
    models = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        row = AGY_MODEL_ROW.fullmatch(line)
        if not row or not row[2].isprintable() or "\ufffd" in row[2] or row[1] in models:
            return "DISCOVERY_UNKNOWN", "agy models returned an unrecognized catalog", {}
        models[row[1]] = row[2].rstrip()
    if not models:
        return "DISCOVERY_UNKNOWN", "agy models returned an empty catalog", {}
    return "", "", models


def preflight(engine: Engine, quick: bool = False) -> tuple[str, str]:
    """('', '') when the engine can run now, else (verdict, why). Costs nothing."""
    if engine.kind == "antigravity":
        verdict, why, models = discover_antigravity()
        if verdict:
            return verdict, why
        if engine.model not in models and engine.model not in models.values():
            return "MODEL_UNKNOWN", "selected model was not listed by agy models; see --engines"
        return "ENGINE_UNSUPPORTED", ANTIGRAVITY_UNSUPPORTED
    if engine.kind == "claude":
        if not shutil.which("claude"):
            return "ENGINE_MISSING", "the claude CLI is not installed"
        try:
            out = subprocess.run(["claude", "auth", "status"], capture_output=True, text=True, timeout=20).stdout
            if json.loads(out).get("loggedIn") is False:
                return "NOT_LOGGED_IN", "the claude CLI is not logged in (`claude /login` once in Terminal)"
        except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
            pass
        return "", ""
    if engine.kind == "codex":
        if not shutil.which("codex"):
            return "ENGINE_MISSING", "the codex CLI is not installed (`brew install codex`)"
        if engine.preset == CODEX_LOGIN:
            proc = subprocess.run(["codex", "login", "status"], capture_output=True, text=True)
            out = proc.stdout + proc.stderr
            if "not logged in" in out.lower() or "logged in" not in out.lower():
                return "NOT_LOGGED_IN", "codex is not logged in (`codex login` once in Terminal)"
            return "", ""
    else:   # hermes
        if not shutil.which("hermes"):
            return "ENGINE_MISSING", "hermes is not in PATH"
        if not (flow_models.HERMES_HOME / "profiles" / CODER_PROFILE).is_dir():
            return "ENGINE_NOT_SET_UP", f"profile {CODER_PROFILE} is missing — run ./scripts/setup-profiles.sh"
    info = engine.info
    if engine.preset == flow_models.JEDI:
        if not flow_models.jedi_credentials_ok(info):
            return "NO_KEY", "Sith's own model has no usable credentials"
    elif not flow_models.key_ok(engine.preset, info) or (info.get("key_env") and info.get("provider") != "custom"
                                                         and not _key(info)):
        return "NO_KEY", f"no API key for {engine.preset} (`hflow --set-key {engine.preset}` in a terminal)"
    url = info.get("base_url", "")
    is_http = url.lower().startswith(("http://", "https://"))
    if engine.kind == "codex" and url and not is_http:
        return "ENGINE_UNSUPPORTED", (f"{engine.preset} ({url}) uses a non-HTTP Hermes provider; "
                                      f"use hermes:{engine.preset} instead")
    if is_http and not _reachable(url):
        where = "the local model server is off" if flow_models.is_local_url(url) else "the provider is not answering"
        return "PROVIDER_DOWN", f"{engine.preset} ({url}): {where}"
    if engine.kind == "codex" and is_http and not quick:
        status = _post_json(url.rstrip("/") + "/responses", {"model": engine.model, "input": "ping",
                                                             "max_output_tokens": 16}, _key(info), timeout=30)
        if status in (404, 405, 501):
            return "ENGINE_UNSUPPORTED", (f"{engine.preset} has no Responses API (/responses → {status}); Codex "
                                          f"needs it — use hermes:{engine.preset} instead")
        if status >= 500 or status == 0:
            return "PROVIDER_DOWN", f"{engine.preset}: /responses answered {status or 'nothing'}"
    return "", ""


def usable(cfg: dict[str, str] | None = None, quick: bool = True) -> list[dict]:
    """Every engine:model this machine could run right now — for `--engines` and fallback hints."""
    cfg = cfg if cfg is not None else models_cfg()
    rows, specs, claude = [], ["claude:haiku", "claude:sonnet", "claude:opus"], None
    specs += [f"hermes:{p}" for p in flow_models.presets(cfg)]
    if shutil.which("codex"):
        specs += [f"codex:{p}" for p in flow_models.presets(cfg) if p != flow_models.JEDI] + [f"codex:{CODEX_LOGIN}"]
    for spec in specs:
        try:
            eng = parse(spec, cfg)
        except (Exception, SystemExit) as exc:     # e.g. JEDI when Hermes has no config yet
            rows.append({"spec": spec, "ok": False, "why": str(exc) or type(exc).__name__, "cost": ""})
            continue
        if eng.kind == "claude":            # one login check covers every Claude model
            claude = claude or preflight(eng)
            verdict, why = claude
        else:
            verdict, why = preflight(eng, quick=quick)
        rows.append({"spec": eng.spec, "label": eng.label, "ok": not verdict, "why": why, "cost": eng.cost})
    return rows


# --------------------------------------------------------------------------- hermes: point the coder profile
def point_coder(engine: Engine, *, timeout: int = 900) -> str:
    """Point profile flow-coder at the engine's preset (skipped when it already is). Returns a note."""
    # Gateway sessions read their budget from the coder profile. The former
    # --run-budget CLI flag is rejected; keep the budget even on a cached route.
    flow_models.config_set(CODER_PROFILE, "agent.run_budget_seconds", str(max(60, timeout - 30)))
    want = {"preset": engine.preset, "model": engine.model, "base_url": engine.info.get("base_url", "")}
    provider = engine.info.get("provider", "")
    plugin_missing = bool(
        provider
        and (flow_models.HERMES_HOME / "plugins" / provider).is_dir()
        and not (flow_models.HERMES_HOME / "profiles" / CODER_PROFILE / "plugins" / provider).exists()
    )
    try:
        if not plugin_missing and json.loads(POINTED.read_text(encoding="utf-8")) == want:
            return ""
    except (OSError, ValueError):
        pass
    prof, info = CODER_PROFILE, engine.info
    if engine.preset == flow_models.JEDI:
        note = flow_models.apply_jedi_to(prof, info)
    else:
        flow_models.config_set(prof, "model.provider", info["provider"])
        flow_models.config_set(prof, "model.default", info["model"])
        if info["provider"] == "custom" and info.get("base_url"):
            flow_models.config_set(prof, "model.base_url", info["base_url"])
        else:
            flow_models.config_unset(prof, "model.base_url")
        var, val = info.get("key_env") or "", _key(info)
        if var and val:
            env_path = Path(flow_models.hermes(prof, "config", "env-path").stdout.strip())
            flow_models.write_env_var(env_path, var, val)
            if info["provider"] == "custom":
                flow_models.config_set(prof, "model.api_key", f"${{{var}}}")
        elif info["provider"] == "custom":
            flow_models.config_unset(prof, "model.api_key")
        note = f"{prof} → [{engine.preset}] {info['provider']}:{info['model']}"
    POINTED.parent.mkdir(parents=True, exist_ok=True)
    POINTED.write_text(json.dumps(want), encoding="utf-8")
    return note


# --------------------------------------------------------------------------- commands
CLAUDE_READ_ONLY = ["Read", "Glob", "Grep", "Bash(git status*)", "Bash(git diff*)", "Bash(git log*)"]


def build(engine: Engine, brief: str, workdir: Path, *, resume: str = "", tools: list[str] | None = None,
          max_turns: int = 20, timeout: int = 900, read_only: bool = False,
          extra_system: str = "") -> tuple[list[str], str | None]:
    """(argv, stdin text) for one run."""
    if engine.kind == "antigravity":
        raise SpecError(ANTIGRAVITY_UNSUPPORTED)
    if engine.kind == "claude":
        cmd = ["claude", "-p", brief, "--model", engine.model, "--output-format", "stream-json", "--verbose",
               "--max-turns", str(max_turns),
               "--permission-mode", "plan" if read_only else "acceptEdits",
               "--allowedTools", ",".join(CLAUDE_READ_ONLY if read_only else (tools or []))]
        if extra_system:
            cmd += ["--append-system-prompt", extra_system]
        if resume:
            cmd += ["--resume", resume]
        return cmd, None
    if engine.kind == "hermes":
        cmd = ["hermes", "-p", CODER_PROFILE, "chat", "--query-file", "-", "--format", "stream-json",
               "--in", str(workdir), "--max-turns", str(max_turns)]
        # Let the CLI negotiate its finite-run source with the gateway. Custom
        # source labels such as code_run are not in the gateway's vocabulary.
        if resume:
            # --in already supplies the cwd; gateway resumes preserve frozen cwd.
            cmd += ["--resume", resume]
        return cmd, brief
    # codex
    conf = ["-c", f'sandbox_mode="{"read-only" if read_only else "workspace-write"}"',
            "-c", 'approval_policy="never"']
    if engine.preset != CODEX_LOGIN:
        info, pid = engine.info, f"hx_{engine.preset.lower()}"
        provider = f'{{name="{engine.preset}", base_url="{info["base_url"]}", wire_api="responses"' + \
            (f', env_key="{info["key_env"]}"' if info.get("key_env") and _key(info) else "") + "}"
        conf += ["-c", f"model_provider={pid}", "-c", f"model_providers.{pid}={provider}", "-m", engine.model]
    if resume:
        return ["codex", "exec", "resume", resume, "-", "--json", "--skip-git-repo-check", *conf], brief
    return ["codex", "exec", "-", "--json", "--skip-git-repo-check", "-C", str(workdir), *conf], brief


def env_for(engine: Engine) -> dict[str, str]:
    env = dict(os.environ)
    if engine.kind == "codex" and engine.info.get("key_env") and (val := _key(engine.info)):
        env[engine.info["key_env"]] = val
    return env


# --------------------------------------------------------------------------- event adapters
class Adapter:
    """Raw engine JSON events → Claude Code stream-json events (what the live view and verdict read)."""

    def __init__(self, engine: Engine):
        self.engine, self.text, self.turns, self.session, self.last_text = engine, [], 0, "", ""
        self.n = 0

    def _id(self, raw) -> str:
        self.n += 1
        return str(raw or f"x{self.n}")

    def _flush(self) -> list[dict]:
        text = "".join(self.text).strip()
        self.text = []
        if not text:
            return []
        self.last_text = text
        self.turns += 1
        return [{"type": "assistant", "message": {"id": f"m{self.turns}", "content": [{"type": "text", "text": text}]}}]

    def feed(self, e: dict) -> list[dict]:
        if self.engine.kind == "claude":
            return [e]
        return self._hermes(e) if self.engine.kind == "hermes" else self._codex(e)

    def _use(self, tid: str, name: str, inp: dict) -> dict:
        self.turns += 1
        return {"type": "assistant", "message": {"id": f"t{self.turns}", "content": [
            {"type": "tool_use", "id": tid, "name": name, "input": inp}]}}

    @staticmethod
    def _result(tid: str, error: bool, body: str = "") -> dict:
        return {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": tid, "is_error": error, "content": body[-300:]}]}}

    def _hermes(self, e: dict) -> list[dict]:
        kind = e.get("type")
        if kind == "system":
            self.session = e.get("session_id") or self.session
            return [{"type": "system", "subtype": "init", "session_id": self.session, "model": e.get("model")
                     or self.engine.model}]
        if kind == "text":
            self.text.append(str(e.get("text", "")))
            return []
        if kind == "tool_use":
            inp = e.get("input") if isinstance(e.get("input"), dict) else {}
            inp = {"file_path": inp.get("path") or inp.get("file_path"), "command": inp.get("command"),
                   "pattern": inp.get("pattern") or inp.get("query"), **inp}
            return self._flush() + [self._use(self._id(e.get("tool_call_id") or e.get("name")),
                                              e.get("name", "?"), inp)]
        if kind == "tool_result":
            return [self._result(self._id(e.get("tool_call_id") or e.get("name")), bool(e.get("is_error")),
                                 str(e.get("output", "")))]
        if kind == "result":
            out = self._flush()
            self.session = e.get("session_id") or self.session
            error = e.get("error") or ""
            return out + [{"type": "result", "result": e.get("text") or self.last_text or error,
                           "session_id": self.session, "is_error": bool(e.get("exit_code")) or bool(error),
                           "num_turns": self.turns, "usage": e.get("tokens"), "error": error}]
        return []

    def _codex(self, e: dict) -> list[dict]:
        kind, item = e.get("type"), e.get("item") if isinstance(e.get("item"), dict) else {}
        if kind == "thread.started":
            self.session = e.get("thread_id", "")
            return [{"type": "system", "subtype": "init", "session_id": self.session, "model": self.engine.model}]
        itype, iid = item.get("type"), str(item.get("id", ""))
        if kind == "item.started" and itype == "command_execution":
            return [self._use(iid, "Bash", {"command": item.get("command", "")})]
        if kind == "item.started" and itype in ("mcp_tool_call", "web_search"):
            return [self._use(iid, item.get("tool") or itype, {"description": item.get("query") or ""})]
        if kind == "item.completed":
            if itype == "command_execution":
                return [self._result(iid, (item.get("exit_code") or 0) != 0, item.get("aggregated_output", ""))]
            if itype in ("mcp_tool_call", "web_search"):
                return [self._result(iid, item.get("status") == "failed")]
            if itype == "file_change":
                out = []
                for ch in item.get("changes") or []:
                    tid = self._id(None)
                    out += [self._use(tid, "Edit" if ch.get("kind") != "add" else "Write",
                                      {"file_path": ch.get("path", "")}),
                            self._result(tid, item.get("status") == "failed")]
                return out
            if itype == "agent_message":
                self.text.append(item.get("text", ""))
                return self._flush()
            if itype == "error":
                return [{"type": "wrapper", "kind": "line", "text": "⚠ " + str(item.get("message", ""))[:200]}]
            return []
        if kind == "turn.completed":
            return [{"type": "result", "result": self.last_text, "session_id": self.session, "is_error": False,
                     "num_turns": self.turns, "usage": e.get("usage")}]
        if kind in ("turn.failed", "error"):
            msg = (e.get("error") or {}).get("message") if isinstance(e.get("error"), dict) else e.get("message")
            if kind == "error" and "reconnecting" in str(msg).lower():
                return [{"type": "wrapper", "kind": "line", "text": "⚠ " + str(msg)[:200]}]
            return [{"type": "result", "result": str(msg or "codex failed"), "session_id": self.session,
                     "is_error": True, "num_turns": self.turns, "error": str(msg or "")}]
        return []


PROVIDER_ERROR = re.compile(r"\b(429|5\d\d|bad gateway|service unavailable|connection (refused|reset|error)|timed? ?out|"
                            r"concurrency_limit|quota|rate.?limit(?:ed|ing)?|too many requests|"
                            r"overloaded|no llm provider|unreachable)\b", re.I)


def provider_error(text: str) -> bool:
    return bool(PROVIDER_ERROR.search(text or ""))

