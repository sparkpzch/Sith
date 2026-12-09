#!/usr/bin/env python3
"""Verify code_run's Antigravity doctor, discovery and dispatch stop offline."""
import argparse
import json
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
MODEL = "Fixture Model (High)"
CATALOG = f"fixture-high  {MODEL}\nfixture-low   Fixture Model (Low)\n"
FIXTURE = """\
import json
import os
from pathlib import Path
import sys

exe = Path(__file__)
args = sys.argv[1:]
with (exe.parent / 'calls.jsonl').open('a', encoding='utf-8') as log:
    log.write(json.dumps([exe.name, args, 'SYNTHETIC_PROVIDER_KEY' in os.environ]) + '\\n')
if exe.name != 'agy' or args != ['models'] or sys.stdin.read():
    sys.exit('unexpected executable, arguments, or stdin in synthetic CLI')
reply = json.loads((exe.parent / 'reply.json').read_text(encoding='utf-8'))
sys.stdout.write(reply['stdout'])
sys.stderr.write(reply['stderr'])
sys.exit(reply['exit'])
"""


def require(condition, detail):
    if not condition:
        raise AssertionError(detail)


def verify(root):
    bin_dir, home, project, state = (root / name for name in ("bin", "home", "project", "state"))
    for folder in (bin_dir, home, project, state):
        folder.mkdir()
    calls = bin_dir / "calls.jsonl"
    calls.touch()
    models = root / "models.env"
    models.write_text("FIXTURE_KEY_ENV=SYNTHETIC_PROVIDER_KEY\n", encoding="utf-8")
    (home / ".env").write_text("SYNTHETIC_PROVIDER_KEY=fixture-only\n", encoding="utf-8")
    env = {"PATH": str(bin_dir), "HOME": str(home), "TMPDIR": str(root), "LANG": "C",
           "HERMES_HOME": str(home), "HFLOW_MODELS_ENV": str(models), "HFLOW_CLAUDE_STATE": str(state),
           "HFLOW_RUNS_DIR": str(root / "flow"), "HFLOW_NO_WATCH": "1", "PYTHONDONTWRITEBYTECODE": "1",
           "CODE_FALLBACK": "claude:sonnet", "CODE_REVIEWER": "claude:sonnet"}

    # Fixture commands leave a canary if the harness reaches either acceptance check.
    check = project / "check.py"
    check.write_text("from pathlib import Path\nimport sys\nPath(sys.argv[1]).touch()\nsys.exit(1)\n",
                     encoding="utf-8")
    command = f"{shlex.quote(sys.executable)} -B check.py"
    acceptance = ["--check", f"{command} check-ran", "--runtime-check", f"{command} runtime-ran"]
    history = state / "existing-session.json"
    history.write_text(json.dumps({"workdir": str(project), "engine": "claude:sonnet", "checks": [acceptance[1]],
                                   "runs": [{"verdict": "FAIL", "runtime_checks": [acceptance[3]]}]}),
                       encoding="utf-8")
    before = {p: p.read_bytes() for p in (check, history)}

    def run(*args, exit_code, env_overrides=None, agy_calls=0):
        calls.write_text("", encoding="utf-8")
        argv = [sys.executable, "-B", str(HERE / "code_run.py"), *args]
        result = subprocess.run(argv, cwd=project, env={**env, **(env_overrides or {})}, timeout=20,
                                input="Offline fixture brief.\n", capture_output=True, text=True)
        seen = [json.loads(line) for line in calls.read_text(encoding="utf-8").splitlines()]
        print(f"$ {shlex.join(argv)}\nexit={result.returncode} expected={exit_code}\n{result.stdout.strip()}", flush=True)
        if result.stderr:
            print(result.stderr.strip(), file=sys.stderr)
        require(result.returncode == exit_code, "unexpected CLI exit")
        require(seen == [["agy", ["models"], False]] * agy_calls, f"unexpected native calls: {seen!r}")
        return result.stdout

    def select(model, verdict, exit_code=9, *extra, agy_calls=1, env_overrides=None):
        spec = "antigravity:" + model
        out = json.loads(run("--model", spec, "--workdir", str(project), "--playbook", "feature", "--no-watch",
                             *acceptance, *extra, exit_code=exit_code, agy_calls=agy_calls,
                             env_overrides=env_overrides))
        require((out["verdict"], out["engine"], out["model"]) == (verdict, spec, model), out)
        require(out["message"].endswith("No coding run started."), out)
        require(set(out) == {"verdict", "engine", "model", "message"}, out)
        return out["message"]

    def reply(stdout="", stderr="", exit_code=0):
        (bin_dir / "reply.json").write_text(json.dumps({"stdout": stdout, "stderr": stderr, "exit": exit_code}),
                                           encoding="utf-8")

    def install_fixture(name):
        target = bin_dir / name
        target.write_text(f"#!{sys.executable}\n{FIXTURE}", encoding="utf-8")
        target.chmod(0o700)

    out = run("--engines", exit_code=0)
    require("ENGINE_MISSING: agy was not found on PATH" in out, out)
    select(MODEL, "ENGINE_MISSING", agy_calls=0)
    install_fixture("agy")

    reply(stderr="Sign in by launching the CLI without arguments.\n", exit_code=1)
    out = run("--engines", exit_code=0, agy_calls=1)
    require("NOT_LOGGED_IN" in out and "sign in by launching agy yourself in Terminal" in out, out)
    select(MODEL, "NOT_LOGGED_IN", 6)

    for stdout, stderr, code in (("future format\n", "", 0), ("", "synthetic detail", 7)):
        reply(stdout, stderr, code)
        out = run("--engines", exit_code=0, agy_calls=1)
        require("DISCOVERY_UNKNOWN" in out and "antigravity:" not in out and (not stderr or stderr not in out), out)
        select(MODEL, "DISCOVERY_UNKNOWN")

    reply(CATALOG)
    out = run("--engines", exit_code=0, agy_calls=1)
    found = [line.strip() for line in out.splitlines() if "antigravity:" in line]
    require(found == [f"✗ antigravity:fixture-{level}  Fixture Model ({level.title()})  "
                      "(pricing unknown; execution unsupported)" for level in ("high", "low")], found)

    # If the selected route can fall back, this PATH canary would record the attempted Claude subprocess.
    install_fixture("claude")
    doctor = ("--antigravity-probe", "doctor", "--model", "antigravity:" + MODEL)
    # The directory at the config path makes accidental reads fail. Doctor uses no provider config.
    doctor_env = {"HFLOW_MODELS_ENV": str(state)}
    out = json.loads(run(*doctor, exit_code=9, env_overrides=doctor_env))
    require((out["verdict"], out["probe"], out["reason"], out["engine"], out["model"]) ==
            ("BLOCKED", "doctor", "PROVIDER_BOUNDARY_UNVERIFIED", "antigravity:" + MODEL, MODEL), out)
    require(set(out["missing_evidence"]) == {"whole_process_isolation", "protected_native_auth",
                                             "synthetic_filesystem_scope", "provider_only_egress"}, out)
    for case in (("--antigravity-probe", "plan"), ("--antigravity-probe", "edit"),
                 ("--antigravity-probe", "doctor", "--model", "antigravity:"),
                 (*doctor, "--engines"), (*doctor, "--resume", "existing-session"), (*doctor, *acceptance)):
        run(*case, exit_code=2, env_overrides=doctor_env)
    require(set(project.iterdir()) == {check} and set(state.iterdir()) == {history}
            and all(p.read_bytes() == content for p, content in before.items()), "doctor changed project or history")

    select("Unknown Model: Exact Case", "MODEL_UNKNOWN")
    select("fixture-high", "ENGINE_UNSUPPORTED")
    message = select(MODEL, "ENGINE_UNSUPPORTED", 9, "--plan", "--resume", "existing-session",
                     env_overrides={"HFLOW_DRY_RUN": "1", "HFLOW_DRY_RUN_LOG": str(state / "dry-run.jsonl")})
    require("sandbox and effective scope" in message, message)
    (bin_dir / "claude").unlink()
    require(set(state.iterdir()) == {history}, "Antigravity created local run state")

    out = json.loads(run("--model", "claude:sonnet", "--workdir", str(project), "--no-watch", "--new", exit_code=9,
                         env_overrides={"CODE_FALLBACK": "antigravity:fixture-high"}))
    require(out["verdict"] == "ENGINE_MISSING" and out["engine"] == "claude:sonnet", out)
    require("fallback" not in out and all("antigravity:" not in spec for spec in out["alternatives_now"]), out)
    require(set(project.iterdir()) == {check} and all(p.read_bytes() == content for p, content in before.items()),
            "project or existing history changed")
    require(set(state.rglob("*")) == {history, state / "locks"}, "unexpected session, snapshot, or log state")
    require(not any((state / "locks").iterdir()), "folder lock left behind")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", required=True, help="use isolated synthetic executables")
    parser.parse_args()
    print("Antigravity offline verification uses synthetic CLI responses and the production dispatch gate.", flush=True)
    with tempfile.TemporaryDirectory(prefix="sith-antigravity-") as tmp:
        verify(Path(tmp).resolve())
    print("Offline doctor, discovery and dispatch-stop assertions passed. Live Antigravity execution remains unsupported.")


if __name__ == "__main__":
    main()
