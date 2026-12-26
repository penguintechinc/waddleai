# AI Sandbox: central management in WaddleAI, local execution in penguind

Status: approved 2026-12-24 with the on-demand module change, now included. Items marked **(call)** are the author's proposals, not user decisions.

## Intent

Bring the `experiments/gvisor-sandbox` prototype (`gshell`) into the product. WaddleAI manages sandboxes and
policies; a new penguind module, `penguin-ai-sandbox`, does the local work.

The reason for a separate module: **harness management** (hooks, plugins, skills) and **sandboxing** must be
deployable independently. An organisation can run either one, or both.

## User decisions

- Management lives in WaddleAI: API, MCP, web UI and CLI.
- Local agent work moves to a penguind module named `penguin-ai-sandbox`.
- That module is separate from the core WaddleAI module, `penguin-module-waddleai`.
- Either can be deployed without the other.
- penguind is expected to run a blend of system-space and user-space components.
- penguind ships with only its core framework modules. It pulls its config, then installs or removes modules to match.
- gVisor was chosen over OpenShell and microVMs for flexibility, low overhead and few moving parts.
- The default is host-proxied mode: the computer's own tools, mounted read-only, with no image to build.

## Goals

- Define sandbox policy once in WaddleAI and apply it on enrolled machines.
- See enrolled machines, their applied policy version, running sandboxes and denied-egress audit events.
- Keep `gshell run` and the `gclaude`/`gcodex`/`gagy`/`gopencode` wrappers working.

## Non-goals

- Managing hooks, plugins or skills. That stays with `penguin-module-waddleai`, which today covers hooks only.
- Sandboxing in-cluster model or MCP pods (AM28, Kata).
- Forcing users to run agents in a sandbox. Running `claude` directly remains possible.
- Remote interactive terminals, or starting sandboxes from WaddleAI.
- Windows. macOS follows Linux as a later stage **(call)**.

## Anti-goals

- Weakening the penguind system service hardening to make sandboxes run.
- Either module importing, requiring or silently enabling the other.

## Independence rules

| Deployed | Behaviour |
|---|---|
| Harness only | No sandbox code active, no gVisor files installed, no sandbox enrollment |
| Sandbox only | Works without `penguin-module-waddleai`, its virtual key or any hooks |
| Both | Each keeps its own config, credential, health and lifecycle; stopping one does not affect the other |

- penguind: no crate dependency between the two modules. Truly common code goes in a neutral crate.
- Delivery: neither module is compiled into penguind. A machine's penguind config lists the modules it should have;
  penguind fetches, verifies, installs and removes them. A harness-only machine never downloads sandbox code.
- `penguin-ai-sandbox` is a signed **native** plugin **(call)**. It launches processes, which penguind's WebAssembly
  modules cannot do. Its bundle holds the system part, user part, `gshell` CLI and gVisor binaries, pinned by hash.
- Removing the module stops its sandboxes, removes its binaries and deletes its machine credential.
- penguind's config decides **whether** the module is installed. WaddleAI decides **what policy** it follows.
- WaddleAI: separate feature flag, permission scopes, tables, API paths, MCP tools and web page. Sandbox policy is
  not stored in or resolved through hook rules.
- CI runs three configurations: harness only, sandbox only, both.

## Approaches

- **A. Split system and user components (selected).** The system service holds enrollment and policy; penguind's
  user-space component runs sandboxes. Costs a second process; keeps policy tamper-resistant. Matches the
  expected system/user blend in penguind.
- **B. Per-user penguind.** One process, closest to `gshelld`, but the user can edit the policy it obeys.
- **C. Everything in the system service.** Rejected: the unit sets `ProtectHome=true` and `RestrictNamespaces=true`
  and runs as `penguind`, so hardening would have to be loosened for every module.

## Architecture

```
WaddleAI services/management  <- web UI, CLI, MCP admin tools
   ^  HTTPS, agent-initiated: enroll, sync, status, audit
penguind (system user): penguin-ai-sandbox module
   ^  local socket, kernel-checked peer UID
penguind user component (user account), penguin-ai-sandbox user part: sandboxes, egress proxies, MCP, git-sign
   ^  local socket
gshell CLI and wrappers: terminal handling
```

### penguin-ai-sandbox (penguind, `crates/penguin-ai-sandbox`)

- Enrolls with a one-time token and keeps a machine credential in penguind's secret store.
- Polls for policy, checks it, caches the last good copy, and serves it read-only to the user component.
- Keeps the machine's sandbox inventory and a bounded on-disk audit queue; uploads both.
- Commands: `status`, `enroll`, `policy show`, `list`, `stop`.

### penguind user component

- One general per-user penguind process, not a sandbox-specific one. A module may have a system part, a user part or
  both, and each module's parts are enabled together and independently of other modules.
- `penguin-ai-sandbox` is the first module to use it. The harness module could later use it for home-directory work
  such as hooks, plugins and skills; moving it is not part of this project.
- Runs as a systemd user unit on Linux. It holds no machine credential and makes no WaddleAI calls for the sandbox.
- The sandbox user part is the movable part of `gshelld`: registration, listeners, reaper, audit, policy compile and hot reload.
- In managed mode it takes policy from the module, never from a client-supplied path.

### WaddleAI

- Policies: versioned documents scoped global -> organisation -> team. Lower scopes can only tighten.
- Machines: enrollment tokens, list, revoke. Status: applied policy version, last seen, sandboxes. Audit: search.
- "Stop sandbox" is a queued request, applied at the next check-in and shown as pending until confirmed.
- API under `/api/v1/ai-sandbox/*` in `services/management`, modelled on the security-policies API.
- MCP: admin tools on `/mcp/admin`. CLI: `waddleai ai-sandbox ...`. Web: an AI Sandbox page.
- Flag `waddleai.ai_sandbox`, default off. Scopes for policy admin, machine admin and read-only.
  Machine credentials may only sync, report status and upload audit events for their own machine.

## Policy rules

The prototype's overlays can replace or delete organisation rules, so managed mode needs a new merge step:

- Allow lists intersect. Deny lists add up. Resource limits take the lower value.
- `replace: true`, null deletion and the `remove_*` keys are rejected in local files.
- Unknown keys are rejected, not copied through.
- Credentials and MCP servers may only be chosen from those the managed policy allows. Policies hold references to
  secrets, never values.
- The local kill-switch cache (`~/.cache/gshell/flags.json`) is ignored in managed mode.
- The enforced ceiling is applied by the module and checked again by the user component.

**Unmanaged mode:** a machine that has never enrolled uses local files, as `gshell` does today.
**Offline:** keep the last good policy. After a configurable limit (default 7 days **(call)**), refuse new sandboxes;
running ones continue. An enrolled machine never falls back to unmanaged mode.
**Revoked:** refuse new sandboxes until an administrator re-enrolls or unenrolls the machine.

## Settled after builder review (all calls)

- **hub-api branch:** stage 2 needs its config-driven module fetching, so that branch must merge first. The module's
  enrollment with WaddleAI is separate from penguind's enrollment with its hub.
- **Kata and gVisor coexist:** Kata for in-cluster pods, gVisor for sandboxes on endpoints.
- **Secret values** stay on the machine, in the user's keychain or environment as today. WaddleAI never receives them.
- **Machine credential:** a new token type issued by `services/management`, rejected by every other route.
- **Sandbox without WaddleAI** is supported as unmanaged mode and is tested as a variant of "sandbox only".
- **Revoke:** running sandboxes are stopped at the next check-in. Unenrolling needs local administrator rights.
- **Audit queue full:** drop the oldest events, count the drops, and report the gap to WaddleAI.
- **Existing overlays:** a check command lists overlay entries that managed mode would reject, before enrolling.

## Limits to state honestly in the docs

- The user component runs as the user. A determined user can replace it or run an agent unsandboxed. The policy copy is
  protected; use of the sandbox is not enforced. Detection of unsandboxed runs is out of scope.
- Status and audit from a machine are self-reported.

## Known constraints

- The prototype uses Rust 2021, MPL-2.0, roughly 140 `unsafe` lines and its own cryptography. penguind uses edition
  2024 and denies `unsafe` by default. `unsafe` goes in small, reviewed files; hand-written cryptography is replaced
  by maintained crates on the host side. A security review is required before release.
- The prototype is MPL-2.0; penguind uses PenguinTech's own licence. Before stage 3, the owner decides whether to
  relicense the ported code or keep it in separate MPL-licensed files.
- penguind's `Dispatch` cannot carry an interactive terminal, so terminal traffic never goes through penguind.
- penguind's config-driven fetching (`feature/hub-api`) handles only WebAssembly modules. Its separate native plugin
  loader verifies signatures but only loads plugins already on disk. Stage 2 must join the two: fetch, verify,
  install, upgrade and remove native bundles, including their user part.
- penguind `feature/hub-api` (unmerged) has enrollment, token rotation, polling and tighten-only clamping. Reuse its
  design and extract the shared client code. Stage 1 does not depend on it.
- Merged AM28 docs place coding-agent sandboxes on Kata; they need the change drafted in
  `docs/am28-kata-sandbox-v05`.

## Host tools and version managers

- Image mode is optional. A new daemon, manifest section or image step needs a reason that host-proxied mode cannot meet.
- Egress rules match the real executable path. rustup, nvm and pyenv run tools from versioned folders, so a rule for the
  launcher (`~/.cargo/bin/cargo`) does not match the program that connects.
- At launch, the module finds installed versions under the read-only mount and adds their paths to rules that already
  allow that program. Nobody lists versions by hand, and no host or new program is added, so this does not widen a
  managed policy.
- The tool's home variable (`RUSTUP_HOME`) points at the mount, unless policy, a pass-through or the user sets it.
- A path the sandbox can write to is never trusted. The prototype does not check later read-write mounts or a workdir
  that covers a trusted folder; stage 3 must refuse them or drop the affected paths.
- New versions are installed on the computer, not in the sandbox. Two computers can therefore differ; image mode is the
  answer where they must match.
- rustup support is prototyped in `experiments`, branch `feature/rustup-host-mode`. nvm and pyenv are stage 3 work.

## Stages

1. **WaddleAI:** data model, API, OpenAPI, enrollment, web page, CLI and MCP tools. Base `release/v0.5.X`.
2. **penguind:** native module install/remove, the minimal user component, then `penguin-ai-sandbox` with enrollment, sync, cache, status and audit. Base branch to be confirmed.
3. **Execution:** port `gshelld` to the user component, point `gshell` at it, add packaging, retire the prototype.

Each stage has its own plan and PR. The prototype keeps working until stage 3 is verified.

## Acceptance

- Each of the three deployment configurations passes its end-to-end test.
- A fresh penguind has neither module; adding or removing either in config leaves the other untouched.
- A local overlay that tries to widen a managed policy is rejected with a clear message.
- A policy change in WaddleAI reaches an enrolled machine and its live sandboxes within one poll interval.
- Audit events survive a restart of penguind and of the user component.
- With only the default policy, `cargo` started through rustup reaches crates.io, and a copy placed under `/root` does not.
- A trusted tool folder that is also mounted read-write is not trusted.
- A machine credential cannot read another machine's data or call any other WaddleAI API.

## Left to the builder

Table layout, exact field names, poll interval and jitter, queue size, user component process name, and internal crate split.
