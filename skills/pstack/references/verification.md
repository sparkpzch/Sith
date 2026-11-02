# Real-system verification contract

Inspect existing scripts, tests and docs before adding infrastructure. A reusable guide
belongs in the target project, normally `.hermes/skills/verify-app/SKILL.md`, with actual
commands/selectors, expected observations and no unresolved placeholders:

- **Launch:** build/start from usable test data; record instance identity and readiness.
- **Doctor:** verify the expected build, owned port/process, auth and required dependencies.
- **Drive:** use the real UI/CLI/API/library entry point and test the requested journey.
  Do not substitute internal setters, a screenshot alone or a mocked success response.
- **Evidence:** preserve command, exit code, observed/expected output, relevant screenshots
  and resulting files/rows/state. Record revision and working-tree state. Recheck after
  any later code change; an old screenshot cannot prove the current revision.
- **Cleanup:** stop only processes this check started, isolate ports/data, preserve evidence.

Run the guide end to end at least once before calling it proven. The coding engine may
create the guide/helper through code_run; the supervising Sith does not edit the project
directly. Use available tools rather than assuming Cursor-only control skills exist.

Checks must exit and assert behavior. `--runtime-check` uses the existing check sandbox:
bounded time, localhost only, project/tmp writes, no installs, GUI or interactive prompts.
Use headless browser/PTY/HTTP scripts where available. Browser binaries or permissions
missing: report the gap; do not claim unit tests are equivalent. A manual-only journey
remains unverified. Shell commands and evidence must not contain credentials.

Do not weaken the sandbox to drive an unsupported surface. Preserve approvals for external
writes, deployment, customer messages, destructive actions and live security testing.
