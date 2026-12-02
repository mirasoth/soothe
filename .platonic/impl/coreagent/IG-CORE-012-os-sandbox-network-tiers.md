# IG-CORE-012: os_sandbox Network Access Tiers — Implementation Plan

**IG**: CORE-012
**Spec**: [RFC-CORE-012 (archived)](../../archive/specs/RFC-CORE-012-os-sandbox-network-tiers.md)
**Created**: 2026-12-01
**Status**: Completed (probe-revised — see §2)

---

## 1. Scope

Implement the RFC-CORE-012 network plane in the **soothe-nano repository**; the soothe host repo gets config-example updates (the `config/production/nano.yml` `egress` key is replaced by `network`). No host runtime code; the nano floor bump happens at the next nano release train.

Deliverables:

1. `config/models.py`: `OsLocalEgressConfig` deleted → `OsNetworkConfig` (boolean switches + reserved `domains`), `OsLocalSandboxConfig.network: bool | OsNetworkConfig | None`, boolean unfolding, cross-surface dead-key validation on `SandboxConfig`.
2. `sandbox/os_local.py`: `_resolve_network_policy` (tier × omitted/explicit matrix, loud errors on bwrap/Landlock), Seatbelt profile network clauses (single generation algorithm incl. deny-override default path), `network_posture` property, `OsLocalSandbox` tier validation.
3. `agent/builder.py`: minimal pass-through (`sandbox_network` property alongside `sandbox_posture`).
4. Tests: config validation matrix, policy resolution matrix, Seatbelt profile snapshots, bwrap/Landlock refusal (unit-level via the resolver).
5. `docs/os-sandbox-backend.md`: network section.

Out of scope (deferred): IPv4-mapped probe (`::ffff:127.0.0.1` classification — recorded as an RFC §8 open question; the probe harness exists and the test slot is identified), session-start event emission of the network posture (daemon-side consumer), relay RFC surface. The macOS live integration tests for the tier semantics (default deny, loopback allow, ports deny/re-allow) **are** in scope here (`tests/unit/sandbox/test_os_local_integration.py`).

## 2. Design notes (deviations from the RFC)

- The resolver is a module-level pure function (`_resolve_network_policy(tier, network)`) so the bwrap/Landlock refusal matrix is unit-testable on any platform without faking `_select_tier`.
- `public` is a boolean in config and in the resolved policy; the reserved `domains` field errors at config load.
- Landlock's omitted-key policy reports the *actual* state (`loopback/local/public` all true, `dns: "resolver"`, `enforced_by: "uncontrolled"`) — not the unenforced default intent.

**Platform deviation (probed on macOS 26, RFC revised in step)**: Seatbelt `(remote …)` network addresses must be `host:port` with the host restricted to `*` or `localhost` — CIDR/range filters do not exist (profile-compile rejects them: `port missing in network address`). The design's "all three tiers on Seatbelt" was therefore reshaped to the honest subset:

- `local_network: true` is a **loud config error** on the Seatbelt tier (any combination, including with `public: true` — the switch can never change behavior there: either implied-by-public or inexpressible).
- The public-only default enforces the loopback half (`(deny network-outbound (remote ip "localhost:*"))` under a broad allow); the private-range/metadata half is **inexpressible** — no clause is emitted, and the posture reports the residual as a `limitations` entry with `local_network: true` (actual state, not intent). The RFC's CIDR-complement fallback is void (the grammar cannot express it at all).
- Rule precedence is most-specific-wins, order-independent (probed: broad allow + host-specific deny → deny; port-specific allow + broader deny → allow) — `loopback_ports` under `public` uses the deny `localhost:*` + re-allow `localhost:PORT` pair.
- `localhost` matches both the IPv4 and IPv6 loopback (probed).
- Metadata/multicast per-IP denies are dropped from the clause set; the residual is documented (RFC §5.5 step 6, docs §6.1, posture `limitations`).

## 3. Tasks

### Task 1: config surface — **DONE**

`OsNetworkConfig` (loopback/loopback_ports/local_network/public/domains/unix_sockets) with the `domains` reserved-field error and the `loopback_ports`-contradiction error; `OsLocalSandboxConfig.network` union with boolean unfolding at load; `SandboxConfig` dead-key validation (`enabled: false` + `network` present → error); `OsLocalEgressConfig` deleted everywhere (`config/__init__.py` exports included).

### Task 2: policy resolution + tier validation — **DONE**

`_NetworkPolicy` result type, `_resolve_network_policy` with the full tier × form matrix (bwrap/Landlock loud errors naming the omitted-key remediation; **Seatbelt `local_network` refusal** per the probed grammar), `OsLocalSandbox.__init__` integration. The probed filter facts are recorded in a comment block where the clause generator consumes them.

### Task 3: Seatbelt profile network clauses — **DONE**

`_SeatbeltSession` takes the resolved policy; `_build_profile` appends the clause set from the RFC §5.5 algorithm **in the probed grammar** (offline → IP-less profile but UDS clauses still apply; public → broad allow + `localhost:*` deny unless loopback broad; loopback broad → `localhost:*` allow; ports → per-port `localhost:PORT` allows re-allowed under the public deny via most-specific-wins; UDS allowlist tier-independent + auto resolver under public). No metadata/multicast clauses (inexpressible — see §2).

### Task 4: posture surface — **DONE**

`OsLocalSandbox.network_posture` dict property; `builder.sandbox_network` pass-through; posture log line gains the network dimension.

### Task 5: tests — **DONE**

`tests/unit/sandbox/test_os_local_backend.py`: `TestNetworkConfigValidation` (domains reserved, ports contradiction, boolean unfolding, dead-key), `TestNetworkPolicyResolution` (tier × form matrix incl. bwrap/Landlock refusals **and the Seatbelt `local_network` refusal**), `TestNetworkProfile` (default public-only, offline, loopback-only, all-on, ports, UDS snapshots — all in the probed `host:port` grammar, plus the honest-posture assertions). `tests/unit/sandbox/test_os_local_integration.py`: live sandbox-exec round-trips — default loopback-denied, loopback tier `127.0.0.1` connect succeeds, ports deny/re-allow pair under `public` (the most-specific-wins release-gating probes).

### Task 6: docs + host examples — **DONE**

`docs/os-sandbox-backend.md` §6.1 network section (probe facts + limitation), §2/§3/§10/§12 sync; RFC-CORE-012 revised in step with the probe results (§1/§2/§3/§4/§5.2–§5.5/§5.8/§5.12/§6/§7/§8/§9) and rfc-history updated; host `config/production/nano.yml` `egress` block replaced by the omitted-`network`-key rationale (bwrap/Landlock explicit configs error); daemon template comment block gains the `network` keys.

### Task 7: verification — **DONE**

nano: full unit suite 2306 passed / 46 skipped; `ruff check` + `ruff format --check` clean; `mypy` clean on the touched modules (`sandbox/os_local.py`, `config/models.py`; the one `agent/builder.py:350` middleware-variance error is pre-existing on HEAD, verified against a clean worktree). The live macOS probes (sandbox-exec, tier semantics) ran green inside `tests/unit/sandbox/test_os_local_integration.py` (143 passed / 8 skipped across the sandbox suite). Host: `verify_finally.sh` not required (no host runtime code); config examples are YAML-comment-level.
