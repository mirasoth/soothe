# RFC-CORE-012: os_sandbox Network Access Tiers — Loopback, Local Network, Public

**RFC**: 908
**Title**: os_sandbox Network Access Tiers — Loopback, Local Network, Public
**Status**: Archived
**Archived Date**: 2026-12-02
**Superseded By**: [RFC-CORE-013](../../specs/coreagent/RFC-CORE-013-unified-sandbox-network-policy.md) (2026-12-02 — backend-neutral `sandbox.network` intent, capability negotiation, two-column posture; hard cut, legacy `network` keys are migration errors)
**Kind**: Architecture Design
**Created**: 2026-12-01
**Updated**: 2026-12-02 (archived; superseded by RFC-CORE-013)
**Authors**: Xiaming Chen
**Depends on**: RFC-CORE-011
**Input**: operator decision session of 2026-12-01 (tiered network control for os_sandbox: local machine / local network / public internet)
**Related**: [RFC-CORE-011](../../specs/coreagent/RFC-CORE-011-os-local-sandbox-backend.md) (§5.5 egress seam, §8 open questions), [RFC-CORE-008](../../specs/coreagent/RFC-CORE-008-operation-security-protocol.md)

---

## 1. Abstract

This RFC specifies the network-access control surface for the `os_sandbox` backend (RFC-CORE-011). It introduces three **orthogonal boolean allow switches** — `loopback` (the local machine), `local_network` (private/link-local ranges), and `public` (everything else, currently all-or-nothing) — plus a one-line `network: false` shortcut for the offline case, implemented purely with OS primitives and **without any relay dependency**. **The default posture is public-only**: public internet allowed, loopback and local network denied — the credential-bearing local surface and the lateral-movement surface are opt-in, while public egress (package installs, API calls) is the common case. **Platform reality, probed on macOS 26 (§5.2), shapes what each tier enforces**: Seatbelt network filters are host-granular (`(remote …)` hosts are only `*` or `localhost`, port mandatory), so macOS profiles enforce the loopback and public tiers — including the public-only default, with loopback denied via the `localhost` host filter — but **cannot express `local_network`** (no subnet selection): a written `local_network` switch on Seatbelt is a loud config error, and with `public` enabled the private ranges and cloud metadata endpoints remain reachable (a documented limitation surfaced in the posture, §5.8). The Linux bwrap tier remains structurally loopback-only (`--unshare-net`) and refuses every non-loopback request loudly; the Landlock tier cannot enforce any network policy and rejects explicitly-written network configuration. Unix-domain sockets are denied by default with an explicit path allowlist. Network configuration is validated **in concert with the sandbox configuration** — dead keys (sandbox disabled, wrong backend) are refused, and the jurisdiction statement (§5.10) delimits exactly which processes the policy governs, so a configured network tier can never silently govern nothing. The `sandbox_posture` surface gains a network dimension so consumers can observe exactly which tiers are enforced, by which mechanism, or that the tier is uncontrolled. The placeholder `egress` config key is replaced by the `network` key; domain-level allowlisting (`domains`) is a reserved field for the deferred relay RFC.

---

## 2. Scope and Non-Goals

### 2.1 Scope

* A `sandbox.backend.os_sandbox.network` config surface: `loopback`, `loopback_ports`, `local_network`, `public`, `domains` (reserved), `unix_sockets`, plus a boolean shortcut (`network: false` = offline, `network: true` = public-only) that unfolds to the explicit fields.
* Address-class semantics for the three tiers, with the platform-expressible subset per tier recorded (Seatbelt's host-granularity limits, §5.2) and IPv4-mapped IPv6 handling where testable.
* Seatbelt profile generation for the expressible tier combinations (loopback / public / ports / UDS); loud refusal for the inexpressible `local_network` switch (macOS support bounded by the probed filter grammar).
* Loud refusal (config-time or construction-time errors) for every explicitly-configured tier/platform combination that cannot be enforced — no silent degradation, extending RFC-CORE-011's no-fallback principle to the network plane. (An omitted `network` key is the tier's structural default, honestly reported — §5.1.)
* **Cross-surface validation with the sandbox configuration**: network keys are dead (and refused) when the sandbox is disabled or the backend type is not `os_sandbox`; the jurisdiction statement bounds what the policy governs (§5.10).
* A `network` dimension in `sandbox_posture` reporting, including the honest `uncontrolled` verdict for the Landlock tier.
* Migration from the RFC-CORE-011 placeholder `egress` key to the `network` key.
* Repository placement: implementation lands in the **soothe-nano repository** (`sandbox/os_local.py`, `config/models.py`, docs); the soothe host repo consumes via floor bump and config examples. No host-side runtime code.

### 2.2 Non-Goals

* **The egress relay.** Domain allowlists, resolve-after-approval, DNS-exfiltration countermeasures, approval suspension, `HTTP(S)_PROXY`/`SOCKS` injection, and per-request credential brokering. These are a separate follow-up RFC (see §8). The `domains` field is **reserved**: a non-null value is a loud error that names the follow-up spec (the relay RFC will give it meaning as `public: true, domains: […]`).
* **bwrap-tier local/public egress.** Unprivileged netns has no egress path (veth + host nftables needs `CAP_NET_ADMIN`; user-mode networking has no in-kernel target filter). Requests are refused loudly; the design lands together with the relay RFC.
* ArcBox network semantics (ArcBox has its own network model; unchanged).
* Inbound network policy. `(deny default)` already denies inbound on Seatbelt; netns lacks external interfaces structurally. This RFC only governs **outbound**.
* Multicast/group addresses (`224.0.0.0/4`, `ff00::/8`) — deliberately excluded from `local_network` (service-discovery lateral probing surface; add later if a real agent need emerges).
* Per-port refinement for `local_network` or `public` (only `loopback_ports` exists — the loopback tier is the credential-bearing surface that justifies it).

---

## 3. Background

RFC-CORE-011 shipped the os_sandbox backend with three network extremes:

* **bwrap full tier**: `--unshare-net` → loopback-only netns. A de-facto `loopback` tier with no configurability.
* **Seatbelt tier**: `(deny default)` swallows `network*` → even `127.0.0.1` is unreachable.
* **Landlock tier**: no network restriction at all — the process shares the full host network stack, and nothing in the posture surface says so.

The operator requirement is three-level control: access to the local machine (e.g. a local LLM daemon), the local network (e.g. LAN/cluster services), and the public internet. The decision session (2026-12-01) settled:

1. **Orthogonal switches, not a ladder.** "Public allowed, private denied" is a legitimate and security-relevant combination — internal lateral movement and cloud metadata are more sensitive than public APIs. A `none < loopback < local < public` enum cannot express it.
2. **No relay dependencies this phase.** IP/subnet-level semantics are fully covered by OS primitives; domain-level control is deferred.
3. **bwrap stays loopback-only** — preserving the unprivileged-usable property is the tier's selling point; local/public wait for the relay design.
4. **UDS denied by default** with an explicit path allowlist — `docker.sock` and `ssh-agent` are local-service entry points that loopback-tier access must not silently unlock.
5. **Default is public-only.** The unconfigured default opens the public internet and denies the local machine and private network. Rationale: public egress is the overwhelmingly common legitimate need (package managers, API clients), while loopback is the agent→host-daemon credential surface and the private network is the lateral-movement/metadata surface — both are conscious opt-ins, not defaults. Where a tier cannot satisfy public-only (bwrap, Landlock), the omitted key means that tier's structural default, honestly reported; an *explicitly written* request is always enforce-or-refuse.
6. **Fields follow the operator's mental model, and configuration is validated in concert with the sandbox surface.** Three boolean switches (`loopback` / `local_network` / `public`), a one-line offline shortcut (`network: false`), one reserved `domains` field for the relay — no string enums, no nested allow-block. Dead keys (sandbox disabled, wrong backend) are refused rather than ignored, and the jurisdiction statement (§5.10) bounds what the policy governs so a configured tier can never silently govern nothing.

---

## 4. Design Principles

1. **Enforce or refuse, per tier per platform.** Every (tier, platform) pair either has a real enforcement mechanism or a loud error naming it. There is no path from a configured network restriction to an unenforced one.
2. **Reserved address ranges are explicit; metadata is denied where the platform can deny it.** The tier boundaries are enumerated, not inferred. On Seatbelt the probed filter grammar (§5.2) can address only the loopback host and the wildcard — private-range and per-IP metadata denies are **not expressible** with `public` enabled; the intent is kept in the address-class table and the residual reachability is surfaced as a posture limitation instead of being silently assumed safe. On bwrap/Landlock the structural boundaries (netns / uncontrolled) already decide metadata reachability.
3. **DNS follows the tier.** Loopback tier = IP literals only (no resolver access — a feature: no hostname-encoded exfiltration channel). Local/public tiers get resolver access because the tier already permits the corresponding network.
4. **The default is public-only where enforceable.** An omitted `network` key means `loopback: false, local_network: false, public: true` on Seatbelt — a deliberate, declared change from RFC-CORE-011's deny-all (the network surface has never shipped: the `egress` placeholder key permanently errored, so there are no installed configurations to migrate). The Seatbelt default profile enforces the loopback denial (`localhost:*` deny); the private-range half of the intent is beyond the platform's filter grammar and is reported as a posture limitation (§5.8), never as enforced. On bwrap and Landlock an omitted key means the tier's structural default (loopback-only netns / uncontrolled), because those tiers cannot satisfy public-only — the posture reports the actual state, never the unenforced intent. **Explicitly written** values are always enforce-or-refuse: writing `public: true` on bwrap is a loud error, omitting the key is the structural default.
5. **The posture is the honest ledger.** The network dimension reports what is enforced, by which mechanism (`seatbelt` / `netns`), or `uncontrolled` — the Landlock tier's "no network boundary" is now stated, not implied, and Seatbelt's host-granularity residuals appear as `limitations` entries rather than as silent assumptions.

---

## 5. Specification

### 5.1 Configuration surface

```yaml
sandbox:
  backend:
    type: os_sandbox
    os_sandbox:
      network:            # four accepted forms, one semantics after unfolding:
                           #   omitted  → tier default (see below)
                           #   false    → offline shortcut: every switch off
                           #   true     → public-only shortcut (the RFC default, explicit)
                           #   {…}     → explicit contract, fields over the defaults
        loopback: false      # default false (public-only posture)
        loopback_ports: null # null = all ports once loopback is enabled; [11434, 6379]
                              # narrows the credential surface. Seatbelt only.
        local_network: false # default false
        public: true         # default true; a boolean, consistent with the other
                              # switches. Domain-level control arrives with the
                              # relay RFC as `public: true, domains: [...]`.
        domains: null        # reserved → non-null is a loud error naming the relay RFC
        unix_sockets: []     # explicit UDS path allowlist; default deny. Seatbelt only.
```

Field defaults are the RFC defaults (public-only). The four forms unfold to the same field set and are validated identically — `false` → all switches off, `true` → the RFC defaults, an object → written fields over the defaults; the posture reports unfolded values, so a shortcut is syntax, never a second semantics. Two configuration layers then carry different meanings:

* **Key omitted — tier default.** Seatbelt applies the RFC defaults verbatim: a public-only profile. bwrap applies the structural loopback-only state (the netns cannot provide public egress; the posture reports `loopback: true, public: false`, never "public allowed"). Landlock keeps no boundary (uncontrolled).
* **Key present — enforce-or-refuse.** Explicit values state expectations the tier must meet or refuse loudly. On bwrap an explicit `loopback: false` is a configuration error — seccomp cannot filter `connect` targets (BPF cannot dereference the sockaddr pointer) and unprivileged netns cannot install nftables rules — and an explicit `public: true` (or the `network: true` shortcut) is likewise an error whose remediation text points at omitting the key for the structural default. Writing the defaults verbatim on bwrap or Landlock errors the same way: those tiers cannot provide public-only, and pretending otherwise in posture would be the silent-fallback failure mode RFC-CORE-011 §3.2 exists to prevent.

The omission/explicit split is deliberate: omission delegates to what the tier can honestly provide; explicit configuration is a contract.

### 5.2 Address-class semantics

**Platform filter grammar (probed against sandbox-exec on macOS 26 — the boundary this RFC designs within):** a Seatbelt `(remote …)` network address must be `host:port` (port mandatory, `*` allowed); the host part accepts only `*` or `localhost` — CIDR notation and address ranges are rejected at profile-compile time. The literal `localhost` matches both the IPv4 (127.0.0.0/8) and IPv6 (::1) loopback. Rule resolution is **most-specific-wins, order-independent**: a broad `(allow network-outbound)` plus a host-specific deny denies, and a port-specific allow beats a broader deny. Consequences: the loopback class is fully addressable (`localhost:*` / `localhost:PORT`); the local-network and metadata classes cannot be selected at all — `local_network: true` is refused loudly on Seatbelt (§5.3), and with `public` enabled the private ranges and metadata endpoints remain reachable (posture limitation, §5.8). Subnet-selective enforcement is relay-RFC territory.

| Class | Ranges | Switch | Seatbelt expressible |
|---|---|---|---|
| Loopback | `127.0.0.0/8`, `::1` | `loopback` | yes — `localhost:*` / `localhost:PORT` |
| Local network | `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `fc00::/7`, `fe80::/10` | `local_network` | **no** — config error (host granularity) |
| Public | every other destination (IPv4 public, IPv6 global unicast) | `public` | yes — `(allow network-outbound)` |
| Metadata | `169.254.169.254`, `fd00:ec2::254` | **denied in every tier** *where expressible* | no — reachable under `public` (limitation, §5.8) |
| Multicast | `224.0.0.0/4`, `ff00::/8` | not covered by any tier (always denied) | no — same limitation surface as metadata |

* **IPv4-mapped IPv6** (`::ffff:a.b.c.d`) is classified by the embedded IPv4 address where the platform classifies it; the probe status is an open question (§8). 
* **Unix-domain sockets** are orthogonal to the three switches: default deny; only `unix_sockets` allowlisted paths connect. On macOS, the resolver socket (`/var/run/mDNSResponder`) is added to the effective UDS allow set automatically when `public` is enabled (DNS follows the tier, §5.4).

### 5.3 Platform enforcement matrix

| Configuration | Seatbelt | bwrap | Landlock |
|---|---|---|---|
| default (no `network` key) | **public-only** (new default): loopback denied, public allowed; private ranges remain reachable — posture `limitations`, §5.8 | loopback-only (structural; posture reports it — not public) | no boundary — posture `uncontrolled` |
| `loopback: true` | **enforced** (`localhost:*` allow) | **enforced** (structural, `--unshare-net`) | any explicitly-written `network` key → **config error** |
| `loopback: false` | enforced (default; `localhost:*` deny) | **config error** — unenforceable | — |
| `loopback_ports` non-null | enforced (`localhost:PORT` allows; under `public`, deny `localhost:*` + re-allow via most-specific-wins) | **config error** — port-unfilterable | — |
| `local_network: true` | **config error** — inexpressible (host granularity: hosts are `*` or `localhost` only); remediation names the relay follow-up | **config error** — no unprivileged egress path | — |
| `public: false` | enforced | **config error** (even though stricter than the structural default — explicit is a contract) | — |
| `public: true` | enforced (default; loopback per its switch — private ranges reachable, limitation) | **config error** | — |
| `network: false` (offline shortcut) | enforced — unfolds to all switches off | **config error** — unfolds to `loopback: false` (unenforceable); remediation names the omitted-key form | **config error** |
| `network: true` (public-only shortcut) | enforced — unfolds to the defaults | **config error** — same as `public: true` | **config error** |
| `unix_sockets` non-empty | **enforced** (`remote unix-socket` clauses) | **config error** — `/run` is not bound into the namespace; a configured UDS path indicates an expectation the tier cannot meet | — |

Every error carries remediation text: which tier would satisfy the request, and — for values equal to the structural default — that omitting the `network` key selects it (bwrap users are never pointed at silent host networking).

### 5.4 DNS semantics

* **Loopback tier**: no resolver access. On macOS the mDNSResponder UDS is not in the allow set; on Linux the netns has no resolver. `localhost` still resolves (file-based, `/etc/hosts` — not a network operation). Consequence: hostnames beyond file-based entries are unresolvable — documented as a feature (no DNS exfiltration channel).
* **Default posture**: DNS resolves — the default is public-only on Seatbelt (§5.1), and DNS follows the tier.
* **Public tier** (Seatbelt, this phase): mDNSResponder UDS auto-allowed. Known residual risk, documented: the system resolver forwards hostname queries out of the machine, a narrow hostname-encoded exfiltration channel. The countermeasure (resolve-after-approval inside the relay) is precisely the deferred relay RFC's job; this RFC does not pretend to close it.
* Resolution results follow the enforced boundary — a hostname resolving into a denied class is unreachable to the extent the platform can express the class. On Seatbelt with `public` enabled, a hostname resolving into `10.0.0.0/8` **is** reachable (the limitation again); on bwrap the netns boundary is structural and hostname-based bypass is impossible.

### 5.5 Seatbelt profile generation

The profile keeps `(deny default)` as the root; network clauses are appended by a **single generation algorithm**, not hand-composed per combination. The grammar is the probed one (§5.2): addresses are `host:port` with host `*` or `localhost`, and rules resolve most-specific-wins (order-independent).

1. `public` on → one broad `(allow network-outbound)`; if loopback is not broadly enabled, add `(deny network-outbound (remote ip "localhost:*"))` — the loopback half of the public-only intent, enforced. (The private-range half is inexpressible: no clause is emitted and the posture records the limitation. There is no CIDR-complement fallback — the grammar cannot express it.)
2. `public` off, `loopback` on (broad) → one `(allow network-outbound (remote ip "localhost:*"))`; the root deny carries everything else.
3. `loopback_ports` non-null (implies `loopback`, ports form) → per-port `(allow network-outbound (remote ip "localhost:PORT"))` clauses; the broad loopback clause is not emitted. Under `public`, the `localhost:*` deny from step 1 stays and the port-specific allows win by most-specific-wins — probed on macOS 26 and pinned by integration tests (§5.12).
4. All switches off → no IP clauses (byte-identical to the pre-RFC profile; the root deny carries the boundary).
5. `unix_sockets` → one `(allow network-outbound (remote unix-socket (literal "/path")))` clause per allowlisted path — tier-independent, so an offline policy with a UDS allowlist still emits its clauses — plus the auto-added resolver socket under `public` (§5.2).
6. No metadata or multicast deny clauses: per-IP selection is outside the grammar. Defense in depth against metadata endpoints is the netns tier's structural property and the relay RFC's job, honestly recorded here.

The clause syntax above states design intent; profile text is pinned by unit tests and verified by the macOS integration suite (§5.12). Inbound stays denied by the root rule.

### 5.6 bwrap tier

The argv is unchanged (`--unshare-net`; the netns provides exactly the loopback tier). `OsLocalSandbox` validates the resolved network configuration at construction and raises `OsSandboxConfigError` for any request outside the matrix in §5.3, with the remediation text. There is no new mechanism on this tier in this RFC.

### 5.7 Landlock tier

Landlock cannot restrict network access. Any **explicitly written** `network` configuration is a construction-time error — the tier would silently *not* provide what was configured, and this includes writing the RFC defaults verbatim: public-only is just as unenforceable here as anything else. With the key omitted the tier runs as today, but the posture must report the truth: the process has the **full host network** — loopback, local, and public alike — and the public-only default is *not* enforced. See §5.8.

### 5.8 Posture surface extension

`sandbox_posture` gains a `network` object:

```json
{
  "sandbox_posture": "subprocess_only",
  "sandbox_backend": "os_sandbox",
  "engine": "seatbelt",
  "network": {
    "loopback": false,
    "local_network": true,
    "public": true,
    "loopback_ports": null,
    "unix_sockets": 1,
    "dns": "resolver",
    "enforced_by": "seatbelt",
    "limitations": [
      "private ranges and metadata endpoints remain reachable (seatbelt remote filters address hosts only as * or localhost)"
    ]
  }
}
```

(The default posture: `unix_sockets: 1` is the auto-allowed resolver socket, `dns: "resolver"` follows the public tier. `local_network: true` here is the **actual enforced state**, not the config intent — with `public` enabled the private ranges are reachable because the filter grammar cannot address them; the `limitations` tuple says so in words.)

* `enforced_by`: `"seatbelt"` (clauses) | `"netns"` (bwrap structural loopback) | `"uncontrolled"` (Landlock — the network object then reports the *actual* state, not the config: `loopback/local/public` reflect "everything reachable", `dns: "resolver"`).
* `dns`: `"none"` (loopback tier / bwrap) | `"resolver"` (public on Seatbelt, or Landlock).
* `unix_sockets`: count of the **effective** UDS allow set — operator allowlisted paths plus the auto-added resolver socket when DNS follows the tier (0 = denied).
* `loopback_ports`: the narrowed port list when set (else `null`).
* `limitations`: non-empty exactly when the enforced state is broader than the configured tier — today only the Seatbelt-under-`public` private-range/metadata residual. Empty on bwrap and Landlock (their reported state is exact).
* bwrap reports `loopback: true, public: false, enforced_by: "netns"` — the structural statement, even though the user never configured it.

### 5.9 Configuration validation (complete loud matrix)

At config load (nano `config/models.py`):

* `domains` non-null → error: reserved for the relay follow-up RFC (named); the relay RFC will define `public: true, domains: […]`.
* `sandbox.enabled: false` (or any configuration where the sandbox backend is not constructed) with a `network` key present in any form → error: "network policy requires an engaged sandbox backend" — dead keys are refused, never ignored. The same holds structurally for other backend types: the `os_sandbox` sub-block — and with it `network` — only exists under `type: "os_sandbox"`; RFC-CORE-011's dispatch validation already rejects unknown sub-configs.
* Boolean shortcuts unfold at load (`false` → all switches off, `true` → the defaults) and are validated identically to the object form.
* `loopback_ports` non-null with `loopback` resolved false → error (contradiction).
* Tier-specific errors from §5.3, resolved after tier selection at construction time (config-load errors for the platform-independent ones above; construction errors for the tier-dependent ones, mirroring RFC-CORE-011's split).
* **Migration**: the placeholder `OsLocalEgressConfig` (`egress` key, `enabled: true` was already a loud error) is **deleted**. A config carrying an `egress` key fails validation with a message naming the `network` key as the replacement. No compat alias, per repository policy.

### 5.10 Jurisdiction, bypass surface, and the L2 credential seam

**What the network policy governs**: exactly the processes the sandbox executes — the shell-tool plane (the five rebound shell tools) and their descendants, including `run_background` children, all spawned through the session-scoped instance and its profile template (RFC-CORE-011 §5.3). There is no per-call network surface: every sandboxed subprocess in a session carries the same clauses.

**What it does not govern** — the honest boundary, stated so nobody mistakes a configured tier for a host-wide firewall:

* The framework's own networking (LLM provider calls, workspace sync, daemon RPC) — host-process traffic managed by host configuration and the policy layer, never routed through the sandbox.
* MCP server processes (RFC-CORE-011 deliberately does not wrap them; Codex precedent). If MCP tools become an exfiltration surface in practice, that is the documented reopening condition (RFC-CORE-011 §8).
* The loop/daemon plane (L4, out of scope per RFC-CORE-011 §5.4).
* Host-placement FS-primitive tools — they perform no network I/O.

**Layering**: L3 (`OperationSecurityProtocol`, RFC-CORE-008) stays authoritative above the network boundary — a network-allowed destination does not authorize an operation; approval and denial apply unchanged.

**L2 credential seam**: unchanged from RFC-CORE-011 §5.5 — env allowlist, no credentials in the child env. This RFC injects **no** proxy variables — `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` are relay-RFC territory and their absence now is a stated property, not a gap.

Together with §5.9's dead-key refusals, this is the anti-illusion machinery: a configured network tier either governs a named process set or fails loudly at config time — it never silently governs nothing.

### 5.11 Placement and dependency direction

* Implementation: soothe-nano (`sandbox/os_local.py` profile generation + validation; `config/models.py` schema; `docs/os-sandbox-backend.md`). No new dependencies — Seatbelt clause construction is string generation; bwrap adds no flags.
* Host repo (soothe): `rfc-index`/`rfc-history` (this document), config examples in `config/production/nano.yml` and the daemon setup templates, floor bump on release.
* No placement-table or `BaseSandbox` contract changes.

### 5.12 Acceptance criteria

* **Unit (nano)**:
  * Config validation matrix — every error row in §5.3/§5.9 has a test, including defaults-written-verbatim on bwrap/Landlock, boolean-shortcut unfolding (`network: false` / `network: true`), the `domains` reserved-field error, and the sandbox-disabled dead-key error.
  * Profile generation snapshot tests — the clause set for every expressible switch combination (loopback × public × ports × UDS variants) is pinned in the probed `host:port` grammar; the default (omitted key) produces the public-only profile (broad allow + `localhost:*` deny).
  * Policy resolution tests — the tier × form matrix, including the Seatbelt `local_network` refusal (any combination, even with `public: true`).
  * Posture derivation per tier, including Landlock's `uncontrolled` truth-telling, bwrap's structural report, and Seatbelt's honest `local_network`/`limitations` entries under `public`.
  * `egress` key → migration error message.
* **Integration — macOS (local, not CI-blockable)**:
  * Default (public-only): `127.0.0.1` denied (the `localhost:*` deny); loopback tier (explicit `loopback: true`): connect to a locally-started server on `127.0.0.1` succeeds. **The most-specific-wins test is release-gating** — under `public` with `loopback_ports`, the listed port connects while an unlisted loopback port stays denied (the deny/re-allow pair the generator relies on).
  * Private ranges and `169.254.169.254` under the default: **reachable — asserted as the documented limitation** (the grammar cannot address them; recorded for the relay RFC, not treated as a defect of this one).
  * Local tier (explicit `local_network: true`): **construction error with remediation** (inexpressible, §5.3) — config-time matrix test.
  * UDS: default deny; allowlisted path connects; resolver socket reachable exactly under `public`.
  * IPv4-mapped probe: `::ffff:127.0.0.1` under `loopback: true` (probe status recorded; a negative answer is a known limitation feeding the relay RFC).
* **Integration — Linux CI (bwrap)**: default (omitted key) loopback connect succeeds, any external address fails (regression of today's behavior); construction errors for `local_network: true`, `public: true`, `public: false`, explicit `loopback: false`, `loopback_ports`, `unix_sockets`, `network: false` — including values written verbatim equal to the structural default.
* **Landlock**: construction error for any explicitly-written `network` config (defaults verbatim included); key omitted → posture reports `uncontrolled`.
* **Default-change (declared breaking, macOS only)**: the Seatbelt default changes from deny-all to public-only (loopback denied, public open, private ranges reachable per the limitation) — the network surface has never shipped (the RFC-CORE-011 `egress` key permanently errored), so there are no installed configurations to migrate; release-noted. The bwrap argv and the Landlock ruleset are byte-identical to RFC-CORE-011 under the omitted key; their default postures now report the structural network state (§5.8). RFC-CORE-011's macOS integration assertion "network connect blocked" is superseded: loopback connections are blocked by default, public connections succeed.

---

## 6. Examples

### 6.1 Default — public only (Seatbelt; nothing to write)

```yaml
# network key omitted: public internet reachable, 127.0.0.1 / LAN / metadata denied,
# DNS resolves. This is the default posture on macOS.
```

### 6.2 Fully offline — one line

```yaml
network: false                 # offline shortcut; equivalent to every switch off
```

### 6.3 Local LLM on a MacBook (opt-in loopback)

```yaml
network:
  loopback: true
  loopback_ports: [11434]      # ollama; nothing else on the machine is reachable
  # unlisted fields take RFC defaults: local_network false, public true
```

### 6.4 LAN cluster access

```yaml
# NOT available on the Seatbelt tier: local_network cannot be expressed
# (host-granular filters — §5.2). Writing it is a loud config error naming
# the relay follow-up. On the bwrap tier it is equally a config error (no
# unprivileged egress path). LAN-selective access is relay-RFC territory.
```

Until the relay RFC, the honest options for LAN access are: `public: true` (which includes the LAN — a documented limitation, §5.8) or a loopback-only forwarding proxy (an agent-controlled local listener is reachable via `loopback`).

### 6.5 Linux dev box (bwrap tier)

```yaml
network: {}                    # or omitted — structural loopback, posture reports it.
                               # (Writing public: false explicitly is a loud error — §5.3.)
```

---

## 7. Relationship to Other RFCs

* **RFC-CORE-011**: direct extension — the §5.5 egress-seam contract's IP half is implemented where the platform grammar allows (loopback + public on Seatbelt; the netns boundary on bwrap); the **subnet half is deferred** — Seatbelt's host-granular filters cannot select ranges (probed, §5.2), so `local_network` is refused and range-selective policy joins domain allowlisting in the relay follow-up. The `egress` placeholder key is superseded by `network`; §8's first open question (egress proxy ownership) remains open and gains this RFC as the Phase-1 counterpart.
* **RFC-CORE-008**: L3 policy untouched; network tiers are L1/L2 mechanisms beneath it.
* **RFC-CORE-010 / CORE-004 / CORE-007**: orthogonal — workspace binding, thread scoping, and host path mapping compose unchanged.
* **Relay RFC (future)**: will define the `domains` field's semantics (`public: true, domains: [...]`), resolve-after-approval, DNS-exfiltration countermeasures, per-request credential injection, bwrap-tier local/public egress, and will supersede the reserved field defined here.

---

## 8. Open Questions

* **Seatbelt rule precedence — answered by probes (macOS 26)**: rules resolve most-specific-wins, order-independent — a broad `(allow network-outbound)` plus `(deny network-outbound (remote ip "localhost:*"))` denies loopback, and a `(remote ip "localhost:PORT")` allow beats the broader deny. The default profile and the `loopback_ports`-under-`public` form both rely on it and are pinned by integration tests (§5.12). The originally-designed CIDR-complement fallback is **void**: the grammar rejects CIDR addresses entirely (`port missing in network address` at profile compile), so there is no alternate profile form — the limitation is recorded instead of worked around.
* **Seatbelt filter granularity — answered by probes (macOS 26)**: `(remote …)` hosts accept only `*` or `localhost`; CIDR/address-range filters do not exist. `local_network` enforcement and per-IP metadata/multicast denies are therefore inexpressible on this platform — refused loudly (§5.3) or reported as posture limitations (§5.8). Range-selective enforcement joins the relay RFC.
* **IPv4-mapped classification**: does `localhost` matching cover `::ffff:127.0.0.1`? Pinned by the mapped probe test; a negative answer is a documented limitation escalated to the relay RFC (where the proxy resolves and connects itself).
* **bwrap local/public egress final form**: relay-only, or a root-privileged veth+nftables mode? Decided with the relay RFC.
* **UDP reachability under `(remote ip "localhost:PORT")`**: the probes pin TCP; whether the ip-form clause covers UDP loopback (local DNS forwarders) is an implementation-time observation recorded when a UDP consumer appears.
* **Multicast**: excluded by the tier model; on Seatbelt it is unreachable-by-inability (grammar), on bwrap unreachable-by-structure. Revisit only with a demonstrated agent need.
* **Relay RFC namespace**: CORE or PROT (RFC-CORE-011 §8 first open question, unchanged).

---

## 9. Conclusion

The three-level network control the operator asked for — local machine, local network, public internet — decomposes into orthogonal switches, and the platform probes then decide honestly what each tier can enforce: Seatbelt covers the loopback and public tiers directly, including the public-only default with loopback denied; the `local_network` tier is **inexpressible** on Seatbelt (host-granular filters) and is refused loudly rather than approximated, with the private-range/metadata residual under `public` surfaced as a posture limitation; the bwrap netns is the structural loopback tier on Linux (reported as such, never as "public allowed"); Landlock tells the truth about controlling nothing. What cannot be enforced is refused loudly — including defaults written verbatim on tiers that cannot meet them — what is enforced is reported in the posture, and what needs a relay (domain-level control, subnet selection, bwrap egress) is named as the next spec instead of being half-built here. The default change is declared and release-noted; bwrap and Landlock behavior under the omitted key is byte-identical to RFC-CORE-011, so the RFC widens the enforceable surface without touching the tiers that cannot participate.

> A network tier is either enforced by a named mechanism or refused by a loud error — the posture says which (and says, in `limitations`, what the platform grammar leaves reachable), the default opens only the public internet, and Landlock says "uncontrolled".
