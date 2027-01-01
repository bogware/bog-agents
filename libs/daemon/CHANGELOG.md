# Changelog

## [0.10.3](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.10.2...bog-agents-daemon==0.10.3) (2027-01-01)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.10.2](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.10.1...bog-agents-daemon==0.10.2) (2027-01-01)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.10.1](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.10.0...bog-agents-daemon==0.10.1) (2026-12-31)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.10.0](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.15...bog-agents-daemon==0.10.0) (2026-12-31)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.9.15](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.14...bog-agents-daemon==0.9.15) (2026-12-31)


### Bug Fixes

* **cli:** honour BOG_AGENTS_HOME everywhere in the CLI, SDK and daemon ([981dfc2](https://github.com/bogware/bog-agents/commit/981dfc269b73175c7c59a36ce1abfc275dd7f30b))
* **daemon:** keep the token, pid file and job store under BOG_AGENTS_HOME ([7ff3fe5](https://github.com/bogware/bog-agents/commit/7ff3fe58277cba94a0455f97b872ffd6c45872db))
* **daemon:** price each request of a run with its cache split ([0d0a0a5](https://github.com/bogware/bog-agents/commit/0d0a0a526fb2b4edbd4720495fbe31cd50e44da0))
* **sdk:** price current models at their list rates, cache reads included ([726c919](https://github.com/bogware/bog-agents/commit/726c91998222daa6bc422f2bf01c45e5efb42586))

## [0.9.14](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.13...bog-agents-daemon==0.9.14) (2026-09-06)


### Features

* **cli:** session registry, cross-process queue, detach/attach and daemon drain (ROADMAP [#56](https://github.com/bogware/bog-agents/issues/56)) ([f0fdbf0](https://github.com/bogware/bog-agents/commit/f0fdbf08d0e9725278d31cbd0db442d9b28f0638))
* **daemon,sdk,cli:** thread-linked jobs, subscriptions and attempt caps (ROADMAP [#55](https://github.com/bogware/bog-agents/issues/55)) ([d629b8c](https://github.com/bogware/bog-agents/commit/d629b8c6823b45ad9db09bbd78537f2337a7977f))
* fork subagents (ROADMAP [#71](https://github.com/bogware/bog-agents/issues/71)) and the compliance artefact (ROADMAP [#74](https://github.com/bogware/bog-agents/issues/74)) ([677bb98](https://github.com/bogware/bog-agents/commit/677bb9850a3aee6db7ad4dd73defc335c511f024))
* **sdk,cli,daemon:** cost certainty — ROADMAP [#51](https://github.com/bogware/bog-agents/issues/51) ([732f76f](https://github.com/bogware/bog-agents/commit/732f76f6a81994bd70f8c98f4c1a1eac694649a0))
* **sdk:** findings ledger, scan jobs and the security-scan recipe (ROADMAP [#59](https://github.com/bogware/bog-agents/issues/59), [#70](https://github.com/bogware/bog-agents/issues/70)) ([3d83d6c](https://github.com/bogware/bog-agents/commit/3d83d6cdff5a09f5eef609ff0454ffe356f5f39b))


### Bug Fixes

* **cli,daemon,vscode:** Wave B — first-30-minutes polish ([5821cf5](https://github.com/bogware/bog-agents/commit/5821cf50469a48c3208078eac3cbc650051905b9))
* **daemon:** render trigger context into job prompts and output fields ([d3ef41b](https://github.com/bogware/bog-agents/commit/d3ef41bb62def95d3053a9936b9c085d0f1a9723))

## [0.9.13](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.12...bog-agents-daemon==0.9.13) (2026-08-22)


### Bug Fixes

* **daemon:** full-name branch matching, ***-placeholder round-trip, atomic run writes ([1bf8494](https://github.com/bogware/bog-agents/commit/1bf849450d357504f1f3392370ccfd2e7c4e0543))

## [0.9.12](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.11...bog-agents-daemon==0.9.12) (2026-08-02)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.9.11](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.10...bog-agents-daemon==0.9.11) (2026-07-27)


### Features

* **daemon:** /webhooks/github endpoint — Assign-to-bog end-to-end ([#30](https://github.com/bogware/bog-agents/issues/30)) ([a7ca1fa](https://github.com/bogware/bog-agents/commit/a7ca1fa33446b4cc47937d56d1cf38f444b9e370))
* **daemon:** GitHub event parser — Assign-to-bog front door ([#30](https://github.com/bogware/bog-agents/issues/30) core) ([afa109f](https://github.com/bogware/bog-agents/commit/afa109f5487530cf0a0550b9b2abd7b21c882fcb))
* **daemon:** wave 3 reliability — cron catch-up, watchdog triggers, retry, crash recovery ([75fb169](https://github.com/bogware/bog-agents/commit/75fb1691de294f2e7d7bde6612628349e14393a5))
* **sdk:** deepagents 0.7.0b2 co-installable parity ([66cca89](https://github.com/bogware/bog-agents/commit/66cca89622d389540716139ff7e7800c2abbb163))
* wire the declarative sandbox spec end-to-end ([#27](https://github.com/bogware/bog-agents/issues/27)) ([7eafe90](https://github.com/bogware/bog-agents/commit/7eafe9097796a531afb6328a570e090ee58eb533))


### Bug Fixes

* **build:** de-advertise the unpublished acp extra, refresh stale locks, add lock+satellite CI ([3d9e7e0](https://github.com/bogware/bog-agents/commit/3d9e7e06280f5f4c6de6f36bd2fde52e0bc9600c))
* **daemon:** give unattended triggers a non-shell backend, not just virtual_mode ([2fee5ba](https://github.com/bogware/bog-agents/commit/2fee5ba24ae1be01a919a7ba97b761d4bf05478d))
* **daemon:** make `run` a real command and correct the quickstart CLI surface ([b331da8](https://github.com/bogware/bog-agents/commit/b331da8a41fbda9a2af44a55b06f57ff9a23ea92))
* **daemon:** rotate token on the webhook path (DMN-2) and type-check the daemon (V3-10) ([9d85d8f](https://github.com/bogware/bog-agents/commit/9d85d8f3051c69ce868424e4e64fa72d0d7dfd50))
* **deps:** patch CVEs across shipped-lib lockfiles + widen dependabot (V3-9) ([6bf8cd8](https://github.com/bogware/bog-agents/commit/6bf8cd804c1a23b52918e54f1b91242dfce28e7f))

## [0.9.10](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.9...bog-agents-daemon==0.9.10) (2026-07-12)


### Features

* **cli:** managed ripgrep auto-install + ${VAR} MCP header interpolation ([6c4df82](https://github.com/bogware/bog-agents/commit/6c4df82d0010c2d4601b7b9035088c373101ce5f))
* **sdk:** deepagents 0.6.12 backend type foundation + dep floors ([3e0ef8b](https://github.com/bogware/bog-agents/commit/3e0ef8b2c3e6d112eef164cfd2e1468b2a27824f))


### Bug Fixes

* **daemon:** harden the unattended runner (triggers, token, scheduler, lint) ([0c9901b](https://github.com/bogware/bog-agents/commit/0c9901bf8d5592ca237249614818848d39617f72))
* **daemon:** scheduler dispatch for event triggers + safe-by-default unattended shell ([63c04b5](https://github.com/bogware/bog-agents/commit/63c04b5099c4657378c0e727be1786bd0ae3bbf8))

## [0.9.9](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.8...bog-agents-daemon==0.9.9) (2026-06-19)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.9.8](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.7...bog-agents-daemon==0.9.8) (2026-06-18)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.9.7](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.6...bog-agents-daemon==0.9.7) (2026-06-14)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.9.6](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.5...bog-agents-daemon==0.9.6) (2026-06-11)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.9.5](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.4...bog-agents-daemon==0.9.5) (2026-06-10)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.9.4](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.3...bog-agents-daemon==0.9.4) (2026-06-08)


### Features

* **sdk,cli:** deepagents parity, headless driving, provider resilience ([#91](https://github.com/bogware/bog-agents/issues/91)) ([165c5cb](https://github.com/bogware/bog-agents/commit/165c5cbc17a28fac8e15026914dfd7b0da3b02f2))

## [0.9.3](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.2...bog-agents-daemon==0.9.3) (2026-05-23)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.9.2](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.1...bog-agents-daemon==0.9.2) (2026-05-22)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.9.1](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.9.0...bog-agents-daemon==0.9.1) (2026-05-20)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.9.0](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.8.7...bog-agents-daemon==0.9.0) (2026-05-19)


* force 0.9.0 release after PR [#82](https://github.com/bogware/bog-agents/issues/82) squash-merge ([64e7726](https://github.com/bogware/bog-agents/commit/64e772666d46d86c9d9e873e09a0aba85837b6a3))


### Features

* **cli:** scriptable TUI, compliance, and security sweep ([df94b67](https://github.com/bogware/bog-agents/commit/df94b67cc0aa6cdcd9b21aa896364532f3d9463e))

## [0.8.7](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.8.6...bog-agents-daemon==0.8.7) (2026-05-16)


### Features

* dreamscape subsystem, nine killer slash commands, release-train enrichment, and reliability hardening ([#79](https://github.com/bogware/bog-agents/issues/79)) ([17a52ab](https://github.com/bogware/bog-agents/commit/17a52abcb8b20e8ebd3fdc5c2eb5f282b8e0026b))

## [0.8.6](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.8.5...bog-agents-daemon==0.8.6) (2026-05-12)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.8.5](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.8.4...bog-agents-daemon==0.8.5) (2026-05-10)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.8.4](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.8.3...bog-agents-daemon==0.8.4) (2026-05-08)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.8.3](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.8.2...bog-agents-daemon==0.8.3) (2026-05-05)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.8.2](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.8.1...bog-agents-daemon==0.8.2) (2026-05-04)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.8.1](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.8.0...bog-agents-daemon==0.8.1) (2026-05-04)


### Features

* 0.7.0 - daemon/mcp/plugins/hardening ([#40](https://github.com/bogware/bog-agents/issues/40)) ([2427dfb](https://github.com/bogware/bog-agents/commit/2427dfbda3bffc17ea34f6e38de8d2634a57f86f))
* 0.8.0 — patient as still water ([#63](https://github.com/bogware/bog-agents/issues/63)) ([8b93798](https://github.com/bogware/bog-agents/commit/8b9379850e8c0360bb10dced6fe1dc83ebe9e11c))
* verify/call subcommands, shell reliability, cross-platform hardening, 12 CVEs closed ([#51](https://github.com/bogware/bog-agents/issues/51)) ([5f13fb4](https://github.com/bogware/bog-agents/commit/5f13fb4de5aa7cb50731b634796f0732a8a25f65))

## [0.7.6](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.7.5...bog-agents-daemon==0.7.6) (2026-05-02)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.7.5](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.7.4...bog-agents-daemon==0.7.5) (2026-05-01)


* **bog-agents-daemon:** Synchronize bog-agents-monorepo versions

## [0.7.4](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.7.3...bog-agents-daemon==0.7.4) (2026-04-30)


### Bug Fixes

* version-sync release alongside bog-agents-cli and bog-agents 0.7.4. No daemon code changes; published to keep linked versions in lockstep with the CLI's Bedrock auth_mode + auto-fallback fixes for [#54](https://github.com/bogware/bog-agents/issues/54) and the probe-cache fix for [#53](https://github.com/bogware/bog-agents/issues/53). ([fef8228](https://github.com/bogware/bog-agents/commit/fef82283e9fc07f5d286a26eea093e68d28cdb42))

## [0.7.3](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.7.2...bog-agents-daemon==0.7.3) (2026-04-29)


### Features

* verify/call subcommands, shell reliability, cross-platform hardening, 12 CVEs closed ([#51](https://github.com/bogware/bog-agents/issues/51)) ([5f13fb4](https://github.com/bogware/bog-agents/commit/5f13fb4de5aa7cb50731b634796f0732a8a25f65))

## [0.7.1](https://github.com/bogware/bog-agents/compare/bog-agents-daemon==0.7.0...bog-agents-daemon==0.7.1) (2026-04-20)


### Features

* 0.7.0 - daemon/mcp/plugins/hardening ([#40](https://github.com/bogware/bog-agents/issues/40)) ([2427dfb](https://github.com/bogware/bog-agents/commit/2427dfbda3bffc17ea34f6e38de8d2634a57f86f))

## [0.7.0] - 2026-04-18

### Features

- Initial production release of the ambient agent daemon
- REST API (FastAPI) on `localhost:7391` with token-based auth
- Job store: persistent JSON storage with atomic writes and thread-safe locking
- Trigger types: cron, interval, file-change (with debounce), webhook (HMAC-SHA256 verified), git-push, manual
- Output targets: log, file, email (SMTP), Slack, GitHub comments, webhook, stdout
- Scheduler: asyncio-based with configurable concurrency semaphore (default 5 concurrent jobs)
- Service installer: systemd unit generator (`install_systemd`) and macOS launchd plist generator (`install_launchd`)
- Git hook installer: `install_git_hook` writes a post-receive hook to any repo
- Graceful shutdown: drains in-flight jobs (30 s timeout) on SIGTERM/SIGINT
- Agent timeout: configurable via `BOG_DAEMON_AGENT_TIMEOUT` env var (default 30 min)
- Run file pruning: keeps last N run files per job (`BOG_DAEMON_MAX_RUNS_PER_JOB`, default 100)
- `/ready` readiness probe endpoint (no auth — Kubernetes-compatible)

### Security

- Timing-safe auth token comparison via `hmac.compare_digest`
- Path traversal guard on file output targets
- Shell injection prevention via `shlex.quote()` in git hook generation
- HMAC-SHA256 webhook secret validation
