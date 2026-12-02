# IG-CORE-015: Unified Sandbox Network Policy — Implementation Architecture

> Implementation guide for the RFC-CORE-013 unified sandbox network policy in soothe-nano.
>
> **Crate/Module**: `soothe_nano` (`sandbox/network.py` new, `sandbox/os_local.py`, `sandbox/arcbox.py`, `sandbox/factory.py`, `sandbox/placement.py` config reads, `config/models.py`, `config/settings.py`, `agent/builder.py`, docs)
> **Source**: Derived from [RFC-CORE-013](../../specs/coreagent/RFC-CORE-013-unified-sandbox-network-policy.md)
> **Related RFCs**: [RFC-CORE-011](../../specs/coreagent/RFC-CORE-011-os-local-sandbox-backend.md) (backend contract, config location superseded), [RFC-CORE-008](../../specs/coreagent/RFC-CORE-008-operation-security-protocol.md) (L3 stays above), superseded [RFC-CORE-012](../../archive/specs/RFC-CORE-012-os-sandbox-network-tiers.md)
> **Language**: Python 3.11+ (pydantic v2)
> **Status**: Completed (implementation landed 2026-12-02 — §12; uncommitted)

---

## 1. Overview

### 1.1 Purpose

Implement RFC-CORE-013: a backend-neutral `security.sandbox.network` intent object, capability-based negotiation, the two-column posture, the `relay` / `external` mechanisms as capability providers, and the hard cut (legacy keys + top-level `sandbox:` block + `OsNetworkConfig` / `ArcBoxBackendConfig.network` removal, `local_network` → `lan` rename, whole `SandboxConfig` block relocated under `security`).

### 1.2 Scope

**In Scope** (soothe-nano repository):

* New pure module `sandbox/network.py`: class registry, runtime policy/plan/posture types, `NetworkCapabilities`, `negotiate()` with feasibility-before-ranking and injected probes, error types.
* `config/models.py`: `NetworkPolicyConfig` (+ `NetworkEnforcement`, `RelayWiring`, `ExternalEnforcement`), `SandboxConfig.network`, removal of `OsNetworkConfig` / `OsLocalSandboxConfig.network` / `ArcBoxBackendConfig.network` / `_unfold_network_shortcut`, legacy-key validators, generalized dead-key validation.
* `config/settings.py`: `sandbox` field moves from `SootheConfig` into `SecurityConfig.sandbox`; root before-validator rejects a top-level `sandbox:` key with a migration error naming `security.sandbox`.
* `sandbox/os_local.py`: per-tier capability publication, negotiation wiring (replacing `_resolve_network_policy`), plan-driven `_NetworkPolicy`, new-shape `network_posture`, bwrap relay wiring (binds + env), Seatbelt clause generator **unchanged**.
* `sandbox/arcbox.py`: capability declaration, guest-NIC derivation from the plan, posture.
* `sandbox/factory.py`: registry-driven `create()` (no hard-coded per-type branches).
* `agent/builder.py`: protocol-attribute posture access, schema-less posture logging, `NetworkPolicyUnenforceable` surfaced at build time; `self._config.sandbox` → `self._config.security.sandbox` (4 sites: `:136`, `:578`, `:678`, `:748`).
* Tests: new negotiation/config suites; rewrite the intentionally inverted RFC-CORE-012 expectations (none deleted).
* Docs: `docs/os-sandbox-backend.md` §6.1 rewrite, `docs/arcbox-backend.md`.

**In Scope** (soothe host repository):

* `config/develop/nano.yml`, `config/production/nano.yml`, daemon `nano.yml` template: rewrite per the RFC §5.9 mapping (block under `security:`, network key dropped or `classes` form).
* `CHANGELOG.md` root: Changed/Removed entries.
* The specs tree is already updated (RFC-CORE-013 landed with this train).

**Out of Scope / Follow-up** (separate repos, land with the floor-bump train):

* flowjet `src/flowjet/core/sandbox/settings.py`: `network` accessor reads `security.sandbox.network.classes` (not `bool(self._backend_config.get("network"))`); flowjet stays policy-blind. Task 8 records the contract.
* The relay sidecar itself (flowjet egress-relay design — mechanism implementation note).
* Kata / gVisor / Docker backends (registry consumers, future).
* CNI runtime probe upgrading `external` `verification: static → probed` (RFC §8 open question).
* macOS IPv4-mapped / UDP probes (carried from RFC-CORE-012 §8, unchanged).

### 1.3 Spec Compliance

This guide concretizes RFC-CORE-013 but MUST NOT contradict it. Every RFC §5 clause maps to a task (Appendix A).

---

## 2. Design Notes (decisions and deviations)

1. **`strict: auto` resolution is trivial at parse time.** `parse` only ever sees a *written* `network` block; the omitted-key case never constructs a `NetworkPolicy`. Therefore `strict: auto` inside a written block resolves to `True`, and the lenient `False` exists only as the tier-default posture's reported value. The config model accepts `auto | true | false`; the runtime `NetworkPolicy.strict` is a plain `bool`.
2. **Naming split: config vs runtime.** The pydantic config model is `NetworkPolicyConfig` (`config/models.py`); the runtime resolved form is `NetworkPolicy` (`sandbox/network.py`, strict resolved, unspecified classes materialized as `unmanaged`). Avoids a name clash and keeps `network.py` free of pydantic config imports.
3. **Backend config shape retained.** `SandboxBackendConfig` keeps the `{type, arcbox, os_sandbox}` shape; the pydantic discriminated union stays deferred (RFC §8). `factory.create()` becomes registry-driven instead: `sub_cfg = getattr(config, config.type, None)` + a `(name → attr)` mapping published by registration.
4. **`_NetworkPolicy` NamedTuple survives as the session-level input.** The Seatbelt clause generator and `_SeatbeltSession` are untouched; a small adapter derives the tuple from the negotiated plan so the default profile stays **byte-identical** (golden snapshots prove it).
5. **ArcBox guest-NIC derivation.** `nic_on = any(intent[c] == "allow" for c in ("lan", "public", "metadata", "multicast"))`; `loopback` is guest-local regardless of the NIC; an omitted key (no policy) → NIC off (isolated guest, the legacy default). Written `lan: deny` with the NIC on is a gap (uncontrolled), fatal under inferred strict.
6. **Purity of `network.py`.** It imports no backend module (`os_local`, `arcbox`, `factory`) and performs no I/O; `ProbeBundle` is a `Protocol` of callables supplied by the backend/tests. An import-boundary test pins this.
7. **Legacy keys must be rejected explicitly.** The config models default to ignoring extra keys; pydantic alone would silently drop `backend.os_sandbox.network`. `OsLocalSandboxConfig` and `ArcBoxBackendConfig` each gain a before-validator rejecting `network` and `egress` (extending the existing `_reject_legacy_egress_key`), and `SootheConfig` gains a root before-validator rejecting the top-level `sandbox` key. A boolean `security.sandbox.network` gets a dedicated before-validator error naming the classes to write (a raw pydantic union error would be cryptic).
8. **Relay env keys are wiring, not policy.** `FLOWJET_EGRESS_RELAY_*` and `LD_PRELOAD` are injected by the sandbox session alongside (not through) `env_allowlist`; the allowlist itself is unchanged.
9. **`sandbox_posture` (process posture) is untouched** — only `network_posture` changes shape. The builder's `sandbox_network` property keeps its name and returns the new dict.
10. **Parallel WIP warning.** The soothe-nano worktree currently carries a parallel session's changes (`tests/unit/test_tools_twin.py` modified; HEAD `374a17c` unpushed). Do not touch that file; commit only paths from this guide's task list (`git commit -- <paths>`).
11. **Ranking order (implementation feedback).** `score` is `(gap count, mechanism preference, verification)`, with preference `native > hypervisor > netns > relay > external > uncontrolled`. Verification-first (the original RFC §5.6 wording) would let a declared healthy relay displace the structural netns tier for a loopback-only policy; the RFC was revised in step. Feature requirements (`loopback_ports`, `domains`, `dns: relay`) join the feasibility filter (Step 1b), and an unsatisfiable feature set is a capability error naming the mechanisms that could provide it.
12. **ArcBox guest-local loopback.** The hypervisor reports **all** classes as `uncontrolled`; a written `loopback: deny` is enforced-but-inert (nothing listens in the guest; host daemons are unreachable regardless — `loopback_reach: guest_only` carries the honesty). Without this the RFC's cross-platform ArcBox row would have shown a spurious loopback gap. `RFC-CORE-013` was revised in step.
13. **Config relocation blast radius includes `sandbox/placement.py`.** `resolve_placement` and the shuttle byte cap read `config.sandbox.*` through `getattr`; both were switched to `config.security.sandbox.*` and their test fixtures updated. `docs/arcbox-backend.md` needed no change (it has no network-config surface).

---

## 3. Architectural Position

### 3.1 System Context

```
operator YAML                        soothe-nano
───────────────                      ─────────────────────────────────────────────
security.sandbox.network  ──parse──▶ NetworkPolicyConfig (config/models.py)
security.sandbox.backend              │ parse_policy (network.py, load time)
                                      ▼
                              NetworkPolicy ──┐
security.sandbox.enabled              │       │ negotiate(policy|None, caps, probes)
                                      │       ▼
backend tier probe ──▶ NetworkCapabilities + NetworkPlan   (network.py, pure)
                                      │       │
                                      ▼       ▼
                        OsLocalSandbox / ArcBoxBackend  (session wiring)
                                      │
                                      ▼
                        NetworkPosture ──▶ AgentBuilder.sandbox_network (log)
```

### 3.2 Module Responsibilities

| Module | Responsibility | New/Changed |
|---|---|---|
| `sandbox/network.py` | Class registry, runtime types, errors, `parse_policy()`, `negotiate()`, projection per mechanism, `ProbeBundle` protocol | **new** |
| `config/models.py` | `NetworkPolicyConfig` + enforcement wiring models; `SandboxConfig.network`; legacy/dead-key validators; removals | changed |
| `config/settings.py` | `SecurityConfig.sandbox`; root migration validator | changed |
| `sandbox/os_local.py` | Tier capabilities, negotiation wiring, plan→session adapter, new posture, bwrap relay argv/env | changed |
| `sandbox/arcbox.py` | Hypervisor capabilities, NIC derivation, posture | changed |
| `sandbox/factory.py` | Registry-driven `create()` | changed |
| `agent/builder.py` | Protocol posture access, path relocation, log line | changed |

### 3.3 Dependency Constraints

* `sandbox/network.py` MUST NOT import `os_local`, `arcbox`, `factory`, or any pydantic config model; stdlib + `dataclasses`/`typing` only.
* `config/models.py` MUST NOT import `sandbox/network.py` (config parses to its own types; `parse_policy` lives in network.py and is called by backends/builder at construction).
* Backends import `network.py` (allowed direction only).
* `placement.py` may read `config.security.sandbox.*` (placement overrides, shuttle byte cap) — it was updated during the relocation; the `BaseSandbox` contract is untouched.

---

## 4. Core Types

### 4.1 `sandbox/network.py` (runtime, pure)

```python
NetworkClass = Literal["loopback", "lan", "public", "metadata", "multicast"]
NetworkClassRule = Literal["allow", "deny", "unmanaged"]
Mechanism = Literal["native", "netns", "relay", "hypervisor", "external", "uncontrolled"]
Scope = Literal["host_process", "netns", "guest_vm", "pod"]
Verification = Literal["static", "probed", "runtime"]
DnsMode = Literal["resolver", "relay", "none"]

NETWORK_CLASSES: tuple[NetworkClass, ...] = (...)   # closed registry; single source

@dataclass(frozen=True)
class NetworkPolicy:
    """Resolved intent (RFC-CORE-013 §5.1/§5.4). Unspecified classes are 'unmanaged'."""
    classes: dict[NetworkClass, NetworkClassRule]
    loopback_ports: tuple[int, ...] | None
    domains: tuple[str, ...] | None
    unix_sockets: tuple[str, ...]
    dns: Literal["auto", "resolver", "relay", "none"]   # 'auto' resolved later, per mechanism
    strict: bool                                        # 'auto' already resolved at parse
    enforcement_mode: Literal["auto", "native", "relay", "external"]
    relay_socket: str | None
    relay_shim: str | None
    relay_transport: Literal["uds", "http_proxy", "socks5"]
    external_attestation: str | None

@dataclass(frozen=True)
class NetworkCapabilities:
    """What one mechanism can actually do (RFC-CORE-013 §5.5). Declared after probing."""
    mechanism: Mechanism
    enforced_by: str                      # "seatbelt" | "netns" | "landlock" | "relay" | "arcbox" | "external"
    provides: frozenset[NetworkClass]
    selectable: frozenset[NetworkClass]
    name_filtering: bool
    dns_modes: frozenset[DnsMode]
    scope: Scope
    loopback_reach: Literal["host", "netns_local", "guest_only", "pod_local"]
    bypass_surface: str
    verification: Verification
    fail_closed: bool

@dataclass(frozen=True)
class NetworkPlan:
    mechanism: Mechanism
    enforced_by: str
    nic_enabled: bool                     # hypervisor wiring decision
    relay_wiring: tuple[str, ...]         # bwrap bind argv fragments (relay only)
    dns: DnsMode                          # resolved from policy.dns + mechanism

@dataclass(frozen=True)
class NetworkPosture:
    """Two-column ledger (RFC-CORE-013 §5.7). No 'schema' field."""
    source: Literal["operator_intent", "tier_default"]
    strict: bool
    intent: dict[NetworkClass, NetworkClassRule]
    enforced: dict[NetworkClass, Literal["allow", "deny"]]
    uncontrolled: tuple[NetworkClass, ...]
    gaps: tuple[NetworkClass, ...]
    mechanism: Mechanism
    enforced_by: str
    scope: Scope
    loopback_reach: str
    dns: DnsMode
    domains: tuple[str, ...] | None
    verification: Verification
    fail_closed: bool
    residual_risk: tuple[str, ...]
    limitations: tuple[str, ...]
    def to_dict(self) -> dict[str, object]: ...
```

### 4.2 Errors (`sandbox/network.py`)

```python
class NetworkPolicyError(Exception):
    """Base; backends re-raise as their own type with payload attached (RFC §5.8)."""

class NetworkPolicyConfigError(NetworkPolicyError):
    """Load-time: dead keys, unknown classes, boolean policy, contradictions, legacy keys."""

class NetworkPolicyCapabilityError(NetworkPolicyError):       # name: NetworkCapabilityError
    """Construction: sandbox-exec missing, tier probe failed, relay UDS unhealthy;
    capability-form config errors (domains/loopback_ports/dns:relay without the mechanism)."""

class NetworkPolicyUnenforceable(NetworkPolicyError):
    """Negotiation: allow deficit, or strict with any gap."""
    policy: NetworkPolicy
    caps: NetworkCapabilities
    gaps: tuple[NetworkClass, ...]
    candidate_mechanisms: tuple[str, ...]
```

Exception-name note: the RFC taxonomy calls it `NetworkCapabilityError`; implement under that exact name.

### 4.3 Probes

```python
@runtime_checkable
class ProbeBundle(Protocol):
    def relay_health(self, socket_path: str) -> bool: ...
    # external probe: reserved (verification upgrade, out of scope)
```

Backends construct the real bundle (`relay_health` = UDS connect + `health` frame); tests supply fakes. `negotiate()` calls it only when a relay is declared.

### 4.4 `config/models.py` (config surface)

```python
class NetworkPolicyConfig(BaseModel):
    """security.sandbox.network — object only (RFC-CORE-013 §5.4)."""
    classes: dict[NetworkClass, NetworkClassRule] = Field(default_factory=dict)
    loopback_ports: list[int] | None = None
    domains: list[str] | None = None
    unix_sockets: list[str] = Field(default_factory=list)
    dns: Literal["auto", "resolver", "relay", "none"] = "auto"
    strict: Literal["auto", True, False] = "auto"
    enforcement: NetworkEnforcement = Field(default_factory=NetworkEnforcement)
    # validators: unknown class key → error listing NETWORK_CLASSES;
    #             loopback_ports requires classes["loopback"] == "allow";
    #             dns == "resolver" and classes.get("public") == "deny" → contradiction;
    #             before-validator: a non-mapping (bool) value → error naming the classes.

class RelayWiring(BaseModel):
    transport: Literal["uds", "http_proxy", "socks5"] = "uds"
    socket: str
    shim: str
    fail_closed: bool = True

class ExternalEnforcement(BaseModel):
    provider: Literal["network_policy", "cni", "kata_vm"]
    attestation_ref: str                      # required — no default
    verification: Literal["static", "probed", "runtime"] = "static"
    deny_cidrs: list[str] = Field(default_factory=list)

class NetworkEnforcement(BaseModel):
    mode: Literal["auto", "native", "relay", "external"] = "auto"
    relay: RelayWiring | None = None
    external: ExternalEnforcement | None = None
    # validators: relay present ∧ mode != relay → dead key; external likewise;
    #             mode == external ∧ external is None → error; mode == relay ∧ relay is None → error.

class SandboxConfig(BaseModel):
    # unchanged fields: enabled, backend, on_deny, placement_overrides,
    #                   max_shuttle_bytes, max_sandboxes, acknowledge_no_isolation
    network: NetworkPolicyConfig | None = None
    # validator: not enabled ∧ network is not None → dead-key error (generalized
    #            from the os_sandbox-only check at models.py:889-897).
```

Removals: `OsNetworkConfig`, `OsLocalSandboxConfig.network`, `ArcBoxBackendConfig.network`, `_unfold_network_shortcut`, `OsLocalSandboxConfig._reject_legacy_egress_key` (superseded by a broader before-validator rejecting both `egress` and `network` under any backend sub-config, message naming `security.sandbox.network`).

`config/settings.py`: `SecurityConfig` gains `sandbox: SandboxConfig = Field(default_factory=SandboxConfig)`; `SootheConfig` loses its `sandbox` field and gains:

```python
@model_validator(mode="before")
@classmethod
def _reject_legacy_sandbox_key(cls, data: Any) -> Any:
    """Top-level sandbox: block moved under security: (RFC-CORE-013 §5.9)."""
```

---

## 5. Key Interfaces

### 5.1 `parse_policy` (network.py, load-time semantics)

```python
def parse_policy(cfg: NetworkPolicyConfig | None) -> NetworkPolicy | None:
    """None → None (tier default). Materializes unspecified classes as 'unmanaged',
    resolves strict ('auto' → True inside any written block), copies wiring fields."""
```

### 5.2 `negotiate` (single decision point)

```python
def negotiate(
    policy: NetworkPolicy | None,
    caps: NetworkCapabilities,
    *,
    probes: ProbeBundle,
) -> tuple[NetworkPlan, NetworkPosture]:
    """RFC-CORE-013 §5.6.

    None policy → tier-default plan/posture (source="tier_default", strict=False,
    intent all-unmanaged, enforced = structural projection of caps).
    Raises NetworkPolicyUnenforceable on allow deficit / strict-with-gap,
    NetworkPolicyCapabilityError on capability-form errors (domains without
    name_filtering, dns:relay without relay, loopback_ports without port
    selection, declared relay with failed healthcheck).
    """
```

Internal steps (spec-literal):

1. `avail` = mechanisms declared and healthy: the caps' own mechanism always; `relay` only when `policy.enforcement_mode in ("auto","relay")` and a `RelayWiring` block exists and `probes.relay_health(socket)` passes; `external` only when mode `external` with `attestation_ref` (missing ref already failed at load).
2. Feasibility filter: `deficits(m) = {c : classes[c]=="allow" and c not in m.provides}`; keep only zero-deficit mechanisms.
3. Rank feasible by (fewer projected gaps, verification runtime>probed>static, native>relay>external>uncontrolled).
4. Project `enforced` per mechanism (see 5.3), compute `uncontrolled = NETWORK_CLASSES - selectable - {structurally-decided}`, `gaps = {c : intent[c]=="deny" and enforced[c]=="allow"}`.
5. Raise or emit.

### 5.3 Projection rules (per mechanism)

| Mechanism | `enforced` projection | wiring |
|---|---|---|
| `native` (Seatbelt) | `loopback` = intent (selectable); `public` = intent; `lan`/`metadata`/`multicast` = `public`'s value (reachable under broad allow; unreachable when public denied — root deny) | existing clause generator via `_NetworkPolicy` adapter |
| `netns` (bwrap, no relay) | `loopback: allow` (netns-local), everything else `deny` | `--unshare-net` unchanged |
| `relay` | intent for `loopback`; `lan`/`public`/`metadata`/`multicast` = intent (relay classifies + pins) | binds + env (§6.2) |
| `hypervisor` (ArcBox) | `loopback: allow` (guest-local, always); others = `allow` iff `nic_enabled` else `deny` | `nic_enabled` per Design Note 5 |
| `external` | intent (attested claim) | none in-process |
| `uncontrolled` (Landlock) | all `allow` | none |

DNS resolution for `dns: "auto"`: relay mechanism → `relay`; native with public allow → `resolver`; otherwise `none`. Explicit `dns: relay` + non-relay plan → capability error.

### 5.4 Backend surface

```python
class OsLocalSandbox:
    @property
    def network_capabilities(self) -> NetworkCapabilities: ...   # per selected tier
    @property
    def network_posture(self) -> dict[str, object]: ...          # NetworkPosture.to_dict()

class ArcBoxBackend:
    @property
    def network_capabilities(self) -> NetworkCapabilities: ...   # hypervisor, guest_vm
    @property
    def network_posture(self) -> dict[str, object]: ...
```

`AgentBuilder._resolve_sandbox_posture`: replace `getattr(sandbox_backend, "network_posture", None)` with a `hasattr`-guarded protocol attribute read (the property now exists on both backends; keep the guard for third-party backends registered via the factory), log the new posture dict, and let `NetworkPolicyError` propagate (it is raised during backend construction, before posture resolution — verify ordering and wrap with a build-time message naming the config path).

### 5.5 Factory

```python
_SANDBOX_BACKEND_ATTRS: dict[str, str] = {}   # "arcbox" -> "arcbox", registered alongside factory

@classmethod
def register(cls, backend_type: str, factory: Callable[[Any], BackendProtocol],
             *, config_attr: str) -> None: ...

@classmethod
def create(cls, config: SandboxBackendConfig) -> BackendProtocol:
    sub = getattr(config, config.type, None)   # via _SANDBOX_BACKEND_ATTRS
    ...  # single loud error path for unknown type / missing sub-config
```

---

## 6. Implementation Details

### 6.1 Plan → `_NetworkPolicy` adapter (Seatbelt byte-parity)

`loopback = plan-enforced loopback == "allow"`, `public = enforced public == "allow"`, `loopback_ports` / `unix_sockets` passed through, `dns` from the plan, `enforced_by = "seatbelt"`. The clause generator (`_network_clauses`, `os_local.py:626-668`) is **not edited**; the golden profile snapshots must pass unchanged.

### 6.2 bwrap relay wiring

When the plan mechanism is `relay`, `_BwrapSession.build_argv` appends, before `--die-with-parent`: `--ro-bind <shim_dir> <shim_dir>` (shim path from wiring), `--bind <socket_dir> <socket_dir>` (parent dir of the socket, writable for the UDS). `--unshare-net` stays. The session env gains `FLOWJET_EGRESS_RELAY_SOCKET`, `FLOWJET_EGRESS_RELAY_MODE=enforce`, `LD_PRELOAD=<shim>` — merged after the `env_allowlist` filter, never listed in it. Construction-time healthcheck: connect to the UDS and send `{"op": "health"}`; failure → `NetworkCapabilityError`, session not created (no fallback). `fail_closed: false` in wiring downgrades the healthcheck to a warning **only** — never to direct egress.

### 6.3 Address classification helper (relay contract, unit-tested in nano)

`classify_address(text) -> NetworkClass` with IPv4-mapped IPv6 normalization — used by posture docs/tests now and by the relay process later; lives in `network.py` (pure).

---

## 7. Error Handling

| Category | Type | Raised where | Re-raise |
|---|---|---|---|
| Load-time config (§5.8 load rows) | `NetworkPolicyConfigError` | pydantic validators (wrapped as `ValueError`) or `parse_policy` | config load |
| Capability-form (§5.8 construction rows) | `NetworkCapabilityError` | `negotiate()` | backend construction, as `OsSandboxConfigError` with `__cause__` preserved and payload attached |
| Probe failures | `NetworkCapabilityError` | backend construction | as above |
| Allow deficit / strict gap | `NetworkPolicyUnenforceable` | `negotiate()` | as above; message names candidate mechanisms |

Backends catch `NetworkPolicyError` and re-raise their own `OsSandboxConfigError` (os_local) so existing `pytest.raises(OsSandboxConfigError)` callers keep matching; attach `error.policy/caps/gaps/candidate_mechanisms`.

---

## 8. Configuration

The single entry point is `security.sandbox.network` (RFC §5.4 example, verbatim). Defaults: `classes: {}` (all unmanaged), `dns: auto`, `strict: auto`, `enforcement.mode: auto`. No boolean shortcuts anywhere.

---

## 9. Testing Strategy

### 9.1 Unit tests (new `tests/unit/sandbox/test_network_policy.py`)

* Purity: import-boundary test — `soothe_nano.sandbox.network` must not import backend modules (assert via `sys.modules` after fresh import).
* `parse_policy`: unspecified → unmanaged; `strict: auto` → True; wiring copy.
* `negotiate` table: every mechanism × class-rule combination × `strict` × `mode` (fake `ProbeBundle`): expected plan/posture or error — including the six cross-platform rows of RFC §5.7 and the bwrap-no-relay refusal.
* Feasibility-before-ranking: relay available ⇒ `relay` chosen, never `netns`+raise; relay unhealthy ⇒ raise naming `external`.
* `classify_address`: mapped IPv6, `100.64/10`, `169.254.169.254`, textual variants.

### 9.2 Config tests (`tests/unit/sandbox/test_network_config.py` + rewrites)

* New surface: object-only (boolean rejected with the class-naming message), unknown class, ports contradiction, `dns: resolver` + `public: deny`, enforcement dead keys, `external` without `attestation_ref`, `enabled: false` + network dead key.
* Legacy rejection: top-level `sandbox:` block, `backend.os_sandbox.network` (false/true/object), `backend.arcbox.network`, `backend.os_sandbox.egress` — with and without `security.sandbox` present.
* Relocation: `security.sandbox.enabled/backend/...` parse; `SoopheConfig` consumers (`agent/builder.py` paths) updated and covered.

### 9.3 Backend tests (rewrites in `test_os_local_backend.py`, `test_arcbox_backend.py`)

* Intentionally inverted expectations per RFC §5.13 (Seatbelt `local_network` refusal → `lan: allow` accepted; single-boolean posture → two-column dict; bwrap/Landlock refusals → `NetworkPolicyUnenforceable` naming relay/external). None deleted.
* Seatbelt profile snapshots: **unchanged** for default/loopback/ports/UDS forms (byte-parity gate).
* bwrap argv snapshot: `--unshare-net` unchanged; relay-mode argv gains the two binds; env injection contains exactly the three relay keys.
* ArcBox: NIC derivation cases (omitted / `{public: allow}` / `{loopback: allow}`); posture `scope: guest_vm`, `loopback_reach: guest_only`.
* Factory: registry-driven `create()` dispatch for both types + unknown-type error.
* `test_os_local_integration.py` (macOS live): existing probes stay green (default loopback-denied, tier allowed, ports deny/re-allow, DNS via resolver UDS).

### 9.4 Linux-gated integration (new, `tests/integration/test_os_sandbox_relay.py`)

Skips unless `bwrap` present: fake UDS relay server (health + connect); public HTTPS succeeds through the shim-less harness where feasible — at minimum the healthcheck gate, argv/env construction, and fail-closed behavior when the socket is absent. The full shim data-path test runs in the flowjet relay implementation, not here.

### 9.5 Verification gates

nano: full pytest suite, `ruff check`, `ruff format --check`, `mypy` on touched modules. Host: config examples are YAML-comment-level; no host runtime code (no `verify_finally.sh` requirement, but run it once at the end if the daemon template changed — it did: template is in the soothe repo, covered by the config task).

---

## 10. Coding Plan

**Total Tasks**: 8 (+1 follow-up) · **Estimated Files**: 2 new / 10 modified (nano) + 3 modified (host)

Execution order is dependency-ordered; each task ends green (tests + ruff + mypy for touched modules).

### Task 1: `sandbox/network.py` — core module
**Action**: Create · **Files**: `src/soothe_nano/sandbox/network.py`, `tests/unit/sandbox/test_network_policy.py`
**Sections**: 4.1–4.3, 5.1–5.3, 6.3
Types, registry, errors, `ProbeBundle`, `parse_policy`, `negotiate`, projection, `classify_address`. Pure — no backend/pydantic imports.
**Tests**: §9.1 (purity, parse, negotiation table, feasibility, classification).
**Dependencies**: none.

### Task 2: config surface + relocation
**Action**: Modify · **Files**: `src/soothe_nano/config/models.py`, `src/soothe_nano/config/settings.py`, `src/soothe_nano/config/__init__.py` (exports), `tests/unit/sandbox/test_network_config.py` (new), affected config tests
**Sections**: 4.4, 5.5
`NetworkPolicyConfig`/`NetworkEnforcement`/`RelayWiring`/`ExternalEnforcement`; `SandboxConfig.network`; removals (`OsNetworkConfig`, backend `network` fields, `_unfold_network_shortcut`); legacy validators; `SecurityConfig.sandbox`; root `sandbox:` rejection.
**Tests**: §9.2 (new surface + legacy rejection + relocation).
**Dependencies**: Task 1 (types referenced by validators' messages only — can land in the same commit).

### Task 3: `os_local` integration
**Action**: Modify · **Files**: `src/soothe_nano/sandbox/os_local.py`, `tests/unit/sandbox/test_os_local_backend.py`
**Sections**: 5.4, 6.1, 6.2, 7
Delete `_resolve_network_policy`; publish `network_capabilities` per tier; wire `parse_policy` + `negotiate` in `OsLocalSandbox.__init__` (real `ProbeBundle`); plan→`_NetworkPolicy` adapter; new `network_posture`; bwrap relay binds/env/healthcheck; `NetworkPolicyError` → `OsSandboxConfigError` re-raise with payload.
**Tests**: §9.3 rewrites (inverted expectations, argv/env snapshots); profile snapshots untouched and green.
**Dependencies**: Tasks 1–2.

### Task 4: ArcBox
**Action**: Modify · **Files**: `src/soothe_nano/sandbox/arcbox.py`, `tests/unit/sandbox/test_arcbox_backend.py`
**Sections**: 4.1, 5.3–5.4
Hypervisor capabilities (`guest_vm`, `guest_only`, provides=all, selectable=none), NIC derivation from the plan (SDK `network=` argument now derived; remove the config field's use), posture.
**Tests**: NIC cases + posture shape.
**Dependencies**: Tasks 1–2.

### Task 5: factory + builder
**Action**: Modify · **Files**: `src/soothe_nano/sandbox/factory.py`, `src/soothe_nano/agent/builder.py`, related tests
**Sections**: 5.5, 5.4 (builder part)
Registry-driven `create()` with `config_attr`; builder: `self._config.security.sandbox` (4 sites), protocol posture read, new posture log line, unenforceable surfaced at build time.
**Tests**: factory dispatch; builder posture propagation (existing builder tests updated for the relocated path).
**Dependencies**: Tasks 2–4.

### Task 6: docs (nano + host)
**Action**: Modify · **Files**: nano `docs/os-sandbox-backend.md`, `docs/arcbox-backend.md`; host `config/develop/nano.yml`, `config/production/nano.yml`, daemon `nano.yml` template, host `CHANGELOG.md` root
**Sections**: RFC §5.4/§5.9
Docs §6.1 rewritten to the intent/negotiation/posture model; host configs rewritten per the RFC §5.9 mapping (develop: block under `security:`, network dropped or `classes: {loopback: allow, public: allow}`; production: omitted-key rationale updated to name `security.sandbox`); CHANGELOG Changed/Removed entries (config relocation, legacy keys, `lan` rename, posture shape).
**Dependencies**: Tasks 1–5 (docs reflect final shapes).

### Task 7: verification sweep
**Action**: Verify · **Files**: —
nano: full unit suite + ruff + format + mypy (touched modules; pre-existing `builder.py:350` variance error stays out of scope). Host: `scripts/verify_finally.sh` once (daemon template changed). Confirm no file outside this guide's list was touched (`git status` vs Task list; `test_tools_twin.py` must remain the only foreign modification).
**Dependencies**: Tasks 1–6.

### Task 8 (follow-up, flowjet repo — separate train): settings accessor
**Files**: `flowjet/src/flowjet/core/sandbox/settings.py`
`network` property reads `security.sandbox.network.classes` from the loaded nano config (log-friendly summary, e.g. `"public=allow lan=deny …"` or `None`); `bool(self._backend_config.get("network"))` deleted; `arbox.py` keeps passing `backend` verbatim. Lands with the soothe-nano floor bump. **Not executed in this IG.**

### 10.3 Verification Checklist

- [ ] Tasks 1–7 complete; Task 8 recorded as follow-up
- [ ] nano builds; full suite green; ruff/format/mypy clean on touched modules
- [ ] Seatbelt default profile byte-identical (snapshot proof)
- [ ] All RFC-CORE-013 §5.8 rows have a test (Appendix A mapping)
- [ ] Host configs parse against the new schema; `verify_finally.sh` green
- [ ] `tests/unit/test_tools_twin.py` untouched (parallel WIP)

---

## 11. Migration / Compatibility

Hard cut, single release (RFC §5.9): no aliases, no dual-read. Breaking changes: top-level `sandbox:` block (moves to `security.sandbox`), `OsNetworkConfig` and both backend `network` fields removed, boolean `network` shortcuts removed, posture dict re-shaped, `local_network` → `lan`. Migration path = the RFC §5.9 mapping table, quoted in CHANGELOG and docs. Rollback = version rollback.

---

## 12. Implementation Record (2026-12-02)

All in-scope tasks landed; **Task 8 (flowjet) remains a documented follow-up** and no code was changed in that repository. Tasks 2–5 were executed as one atomic change set (the config removal breaks `os_local` / `builder` imports immediately), with the suite green at handoff.

| Task | Status | Evidence |
|---|---|---|
| 1 — `sandbox/network.py` + tests | **DONE** | `tests/unit/sandbox/test_network_policy.py` — 62 passed; mypy clean; import-boundary test pins purity |
| 2 — config surface + relocation | **DONE** | `NetworkPolicyConfig` / `NetworkEnforcement` / `RelayWiring` / `ExternalEnforcement`; `SandboxConfig.network`; `SecurityConfig.sandbox`; root `sandbox:` migration validator; new `test_network_config.py` (35 cases) |
| 3 — `os_local` integration | **DONE** | caps per tier, negotiation in `__init__`, plan→`_NetworkPolicy` adapter (Seatbelt clause generator untouched), bwrap relay binds/env/healthcheck, new `network_posture`; profile snapshots byte-identical |
| 4 — ArcBox | **DONE** | `_ARCBOX_CAPABILITIES`, NIC derived from the plan, `network_posture`; `from_config` keeps the legacy boolean for direct callers |
| 5 — factory + builder | **DONE** | registry-driven `create(config, *, network=...)`; `config.security.sandbox` (4 builder sites + `placement.py` 2 reads); protocol posture read |
| 6 — docs + host configs | **DONE** | nano `docs/os-sandbox-backend.md` §6.1/§10 and CHANGELOG; host `config/develop/nano.yml`, `config/production/nano.yml`, daemon `nano.yml` template (`config/templates/nano.yml` is a symlink to it), host CHANGELOG + wiki pointer sync |
| 7 — verification | **DONE** | below |
| 8 — flowjet accessor | **FOLLOW-UP** | contract recorded; lands with the floor-bump train |

**Verification results**:

* soothe-nano: `pytest tests/unit/ -q` → **2398 passed, 46 skipped**; `ruff check` + `ruff format --check` on all 17 touched Python files → clean; `mypy` on the 9 touched source modules → **10 pre-existing errors** (settings.py YAML stubs/Any returns, arcbox.py Any returns, placement.py `None` not callable, builder.py:350 middleware variance — all present on HEAD, none introduced; `sandbox/network.py` is clean).
* Host YAML validation: all four `nano.yml` files parse with `SootheConfig.from_yaml_file` against the new schema (`security.sandbox.enabled` / `network=None`).
* Host: `scripts/verify_finally.sh` → **All checks passed** (uv sync, boundaries, format, lint, vulture, all three test suites incl. 1506 daemon tests).
* `docs/wiki/changelog.md` pointer synced via `scripts/sync_wiki_changelog.sh`.
* The parallel session's `tests/unit/test_tools_twin.py` was left untouched; a parallel session staged the working tree mid-run (use `git diff HEAD` / pathspec commits, never `git stash`).

**Spec/implementation reconciliation**: RFC-CORE-013 §5.6 ranking order, §5.7 cross-platform intent (`metadata: deny`) and ArcBox `uncontrolled` set were revised in step; the RFC header carries an implementation-feedback line.

---

## Appendix A: RFC Requirement Mapping

| RFC requirement | Guide section | Task |
|---|---|---|
| §5.1 terminology / §5.2 class registry + normalization | 4.1, 6.3 | 1 |
| §5.3 probed platform facts (carried) | 5.3 projection, 6.1 | 1, 3 |
| §5.4 config surface + field contract | 4.4, 8 | 2 |
| §5.5 capability model + matrix | 4.1, 5.3–5.4 | 1, 3, 4 |
| §5.6 negotiation (purity, feasibility-before-ranking, gaps) | 5.2 | 1 |
| §5.7 posture (two-column, no schema field) | 4.1, 5.4 | 1, 3, 4, 5 |
| §5.8 validation matrix + error timing | 4.2, 7, 9.2 | 1, 2, 3 |
| §5.9 hard cut (legacy keys, top-level sandbox:, single release) | 4.4, 11 | 2, 6 |
| §5.10 jurisdiction / DNS | 5.3 (dns resolution), 6.2 | 1, 3 |
| §5.11 relay + external + ArcBox derivation | 6.2, 5.3 | 3, 4 |
| §5.12 registry factory + builder protocol | 5.5 | 5 |
| §5.13 acceptance criteria | 9 | 1–5, 7 |
| RFC §11 flowjet settings accessor | Task 8 | 8 (follow-up) |
