# RFC-CORE-013: Unified Sandbox Network Policy — Backend-Neutral Intent, Capability Negotiation, Honest Posture

**RFC**: 909
**Title**: Unified Sandbox Network Policy — Backend-Neutral Intent, Capability Negotiation, Honest Posture
**Status**: Draft
**Kind**: Architecture Design
**Created**: 2026-12-02
**Last Updated**: 2026-12-02
**Authors**: Xiaming Chen
**Depends on**: RFC-CORE-011
**Supersedes**: RFC-CORE-012
**Input**: design draft of 2026-12-02 (unified sandbox network policy: three review rounds — enforced-column vocabulary, feasibility-before-ranking negotiation, hard cut without compatibility window, `lan` class rename)
**Related**: [RFC-CORE-011](RFC-CORE-011-os-local-sandbox-backend.md) (§5.5 egress seam, §8 open questions), [RFC-CORE-008](RFC-CORE-008-operation-security-protocol.md), [RFC-CORE-012 (archived)](../../archive/specs/RFC-CORE-012-os-sandbox-network-tiers.md) (superseded; its probed Seatbelt grammar facts and jurisdiction statement are carried into this RFC)
**Implementation feedback (2026-12-02, IG-CORE-015)**: ranking is gap count → mechanism preference → verification (§5.6), so a healthy relay does not displace the structural netns tier for a loopback-only policy; the cross-platform intent includes `metadata: deny`; the hypervisor reports all classes as `uncontrolled`, its guest-local loopback being inert (`loopback_reach: guest_only`).

---

## 1. Abstract

This RFC replaces the per-backend, per-tier network switches of RFC-CORE-012 with a single **backend-neutral intent object**, `security.sandbox.network`, and relocates the entire sandbox configuration block under the `security` section (the top-level `sandbox:` key is part of the hard cut): the operator writes *what* may be reached, never *how* it is enforced. Backends publish **capabilities as data** (`NetworkCapabilities`: which destination classes a mechanism can provide or selectively deny, its scope, its bypass surface, its verification level), and one pure function — `negotiate()` — decides whether the intent is satisfiable, by which mechanism, and emits a **posture** that keeps *intent* and *enforced reachability* in separate columns. Two honest-state rules replace today's conflation: the `enforced` column states reachability as a fact (`allow` / `deny`) and never reuses the `unmanaged` token; and a written rule the platform cannot enforce is either an error (written `allow` with no path; any gap under `strict`) or a reported gap — never a silently weakened key. The change is a **hard cut**: the legacy `backend.*.network` / `egress` keys are loud migration errors, there is no `schema` version field, no boolean shortcut, and no dual-read window. The class formerly called `local_network` is renamed `lan`; `metadata` and `multicast` are first-class classes. Mechanisms beyond the native tiers — a bwrap UDS relay and externally enforced pod/VM policy with mandatory attestation — are specified as capability providers, so adding one no longer means rewriting the policy model.

---

## 2. Scope and Non-Goals

### 2.1 Scope

* A single `security.sandbox.network` configuration object: a closed class registry (`loopback`, `lan`, `public`, `metadata`, `multicast`), three-state class rules (`allow` / `deny` / `unmanaged`), refinements (`loopback_ports`, `domains`, `unix_sockets`, `dns`), a `strict` switch with write-provenance inference, and an `enforcement` block that describes **wiring only**.
* Relocation of the whole `SandboxConfig` block (`enabled`, `backend`, `on_deny`, `placement_overrides`, `max_shuttle_bytes`, `max_sandboxes`, `acknowledge_no_isolation`, and the new `network`) from the top-level `sandbox:` key to `security.sandbox`, so the security-relevant surfaces of the config tree live under one section. The top-level `sandbox:` key becomes a migration error in the same hard cut.
* A capability model (`NetworkCapabilities`) declared by each backend tier and mechanism after selection/probing, and a single negotiation function (`negotiate()`) that filters infeasible mechanisms before ranking and selects the plan.
* A posture contract (`NetworkPosture`) with `intent` / `enforced` / `uncontrolled` / `gaps` as separate fields plus `scope`, `loopback_reach`, `verification`, `fail_closed`, `residual_risk`.
* Two additional enforcement mechanisms as capability providers: `relay` (bwrap netns + Unix-domain-socket egress relay + libc shim) and `external` (k8s `NetworkPolicy` / CNI / Kata VM firewall, with mandatory `attestation_ref`).
* A load-time validation matrix, construction-time capability errors, and negotiation-time unenforceability errors, each with a defined timing.
* A hard-cut migration: legacy keys fail with a message naming the new location (`security.sandbox.network` / `security.sandbox`); the rewrite mapping is documentation, not code.
* Jurisdiction (what processes the policy governs), DNS semantics per mechanism, and address normalization rules.
* Repository placement: implementation lands in the **soothe-nano repository** (`sandbox/network.py` new, `sandbox/os_local.py`, `sandbox/arcbox.py`, `sandbox/factory.py`, `config/models.py`, `agent/builder.py`, docs); the soothe host repo consumes via floor bump and config examples. No host-side runtime code.

### 2.2 Non-Goals

* A compatibility read path, deprecation aliases, a `schema` version field, or boolean `network: true` / `false` shortcuts. RFC-CORE-012 shipped days ago, not releases ago; the repository precedent is the loud rename (`_reject_legacy_egress_key`), and that is the only migration mechanism.
* Changing the macOS Seatbelt profile clauses for the default posture — the generated profile stays byte-identical (broad allow + `localhost:*` deny + resolver UDS).
* Replacing ArcBox SDK internals (NAT / netdev implementation). The SDK's network boolean becomes a value **derived from the plan**.
* Inbound policy, per-user quotas, multicast semantics beyond classification, L7 content inspection.
* Implementing the relay sidecar inside soothe-nano or this repository. The relay is a *mechanism*; its process/protocol/shim are specified by the flowjet egress-relay design, which this RFC demotes to a mechanism implementation note. Policy ownership stays here.
* Removing the `os_sandbox` identity path mapping, the environment allowlist, or the `deny default` filesystem boundary (RFC-CORE-011).

---

## 3. Background & Motivation

RFC-CORE-012 delivered a complete vertical slice for one backend, but the slice cannot absorb a second enforcement mechanism without rewriting the policy model. Five properties of the shipped code (soothe-nano 2.1.6/2.1.7) motivate this RFC:

1. **Policy lives inside backend sub-configs with incompatible types.** `ArcBoxBackendConfig.network` is a `bool`; `OsLocalSandboxConfig.network` is `bool | OsNetworkConfig | None`; `SandboxConfig` has no network field of its own. The `sandbox` block is also a top-level config sibling of `security`, splitting the security-relevant surface across two sections (the `acknowledge_no_isolation` validator already cross-references `security.hard_deny_severities`).
2. **Expressiveness is hard-coded per tier.** `_resolve_network_policy` raises for every explicit policy on bwrap/Landlock and for `local_network: true` on Seatbelt. Adding a relay means changing the resolver, not registering a capability.
3. **Posture conflates intent with fact.** `network_posture` rewrites a configured `local_network: false` into `true` and appends a prose `limitations` string. A consumer cannot tell whether `true` means "the operator allowed it" or "the platform could not deny it". The flowjet relay draft asks for `local_network: false` in relay mode — a direct cross-platform collision. A related documentation defect: `OsNetworkConfig` states that cloud metadata endpoints "are denied in every tier regardless", which Seatbelt cannot deliver.
4. **Extension points are source branches.** `SandboxBackendFactory.create` hard-codes the two backend types; `AgentBuilder._resolve_sandbox_posture` reaches `network_posture` through `getattr`. Kata, gVisor, Docker, and the relay each require edits to three core files.
5. **The deployment plane has already forked.** A deployment generator deletes the `network:` block with a regex because Linux rejects it; a product chart encodes a separate L3/L4 `NetworkPolicy`. Neither shares an object with the nano policy. The host repo's development config carries `enabled: false` plus a `network:` block — rejected by the dead-key validator.

Operators need a different YAML per platform, and the platform difference is enforced by a build script rather than by a declared contract.

---

## 4. Design Principles

1. **P1 — Intent ≠ mechanism.** Operators never write SBPL clauses, `--unshare-net`, `LD_PRELOAD`, CNI rules, or proxy variables. `enforcement` describes wiring; it never repeats policy.
2. **P2 — Capability is data.** No `if tier == "bwrap"` in the policy resolver. Tiers and mechanisms publish capabilities after probing; the capability matrix is the only input to negotiation.
3. **P3 — Allow deficit is fatal; deny deficit is reported or fatal by provenance.** A written `allow` with no feasible mechanism is a hard error. A written `deny` the mechanism cannot enforce is a gap; whether a gap is fatal follows `strict`, which is inferred from **whether a policy was written** (§5.6). A written rule is never silently weakened (P5); the omitted-key default posture never rejects itself.
4. **P4 — The posture is a two-column ledger.** `intent` and `enforced` never share fields; `enforced` states reachability facts; `gaps` and `residual_risk` are derived, not narrated.
5. **P5 — No dead keys.** A written key either takes effect or fails loudly. External enforcement MUST carry an attestation reference.
6. **P6 — Scope is part of semantics.** `loopback: allow` in a KVM guest does not expose host-local credentials; `lan` in a pod includes cluster CIDRs. Both are reported, never assumed.
7. **P7 — Hard cut, loud migration.** No compatibility window. Legacy keys are load-time errors that name the new location.

---

## 5. Specification

### 5.1 Terminology

| Term | Meaning |
|---|---|
| **Intent** | `NetworkPolicy`: what the operator wants, backend-independent. |
| **Capability** | `NetworkCapabilities`: what a backend tier / mechanism can provide or selectively deny, plus scope and verification facts. |
| **Plan** | `NetworkPlan`: the chosen mechanism, its wiring, and the classes it satisfies. |
| **Posture** | `NetworkPosture`: the ledger emitted at build time and logged by the agent builder. |
| **Class** | A named destination category; semantics are **relative to the execution environment**. |
| **Scope** | `host_process` / `netns` / `guest_vm` / `pod`. Determines what "loopback" and "LAN" mean. |
| **Rule** | `NetworkClassRule = allow \| deny \| unmanaged`, in the **intent column only**. `unmanaged` = "no opinion"; it contributes no intent and therefore no gap. |

### 5.2 Class registry (closed set)

Unknown class keys are a load-time error. New classes are additive code changes: a classifier plus capability declarations.

| Class | Addresses | Note |
|---|---|---|
| `loopback` | `127.0.0.0/8`, `::1` | Loopback **of the execution environment**, not of the host (§5.10). |
| `lan` | `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `100.64.0.0/10`, `169.254.0.0/16`, `fc00::/7`, `fe80::/10`, plus Pod/Service CIDRs in pod scope | Lateral-movement surface. Renamed from RFC-CORE-012's `local_network`. |
| `metadata` | `169.254.169.254`, `fd00:ec2::254`, cloud equivalents | Split out of `lan` so it can be denied independently by relay/CNI. |
| `multicast` | `224.0.0.0/4`, `ff00::/8` | Default `unmanaged`. |
| `public` | Every other destination | IPv4-mapped IPv6 is classified by its embedded IPv4 address. |

Address normalization (IPv4-mapped IPv6, `100.64/10`, `169.254/16`, `fd00:ec2::254`, alternate textual forms) happens **before** classification so no denied address can be smuggled past a policy.

### 5.3 Probed platform facts (carried from RFC-CORE-012 §5.2)

These facts bound what the `native` (Seatbelt) mechanism can declare and are part of the contract, not footnotes:

* **Seatbelt filter grammar (probed on macOS 26):** a `(remote …)` address MUST be `host:port` (port mandatory, `*` allowed); the host part accepts only `*` or `localhost`. CIDR notation and address ranges are rejected at profile-compile time. Rules resolve most-specific-wins, order-independent. Consequence: `loopback` is fully addressable; `lan`, `metadata`, and `multicast` **cannot be selected at all**.
* **`ipBlock.except` is enforced only by a CNI with a policy controller**; plain flannel does nothing. An `external` capability therefore carries `verification: static` unless a runtime probe proves otherwise.
* **ArcBox/Kata `127.0.0.1` is guest-local.** `loopback: allow` there does not expose host daemons; host-local services are unreachable even with the guest NIC on. The ArcBox guest NIC is all-or-nothing.
* **bwrap `--unshare-net`** yields a loopback-only netns with no egress path; `/run` is not bound into the namespace.

### 5.4 Configuration surface

```yaml
security:
  sandbox:                            # relocated from the top-level sandbox: key
    enabled: true
    network:                          # single policy entry point; object only
      classes:
        loopback: deny
        lan: deny
        public: allow
        metadata: deny
        multicast: unmanaged
      loopback_ports: null            # only valid with loopback: allow
      domains: null                   # null | ["api.example.com", "*.pypi.org"]
      unix_sockets: []                # explicit UDS allowlist, default deny
      dns: auto                       # auto | resolver | relay | none
      strict: auto                    # auto | true | false
      enforcement:
        mode: auto                    # auto | native | relay | external
        relay:                        # wiring only; never policy
          transport: uds              # uds | http_proxy | socks5
          socket: /var/run/flowjet-egress/relay.sock
          shim: /usr/lib/flowjet/libegressrelay.so
          fail_closed: true
        external:                     # k8s NetworkPolicy / Kata VM firewall
          provider: network_policy    # network_policy | cni | kata_vm
          attestation_ref: "helm:charts/x/templates/egress-networkpolicy.yaml@sha256:…"
          verification: static        # static | probed | runtime
          deny_cidrs: [10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16,
                       169.254.0.0/16, 100.64.0.0/10]
    backend:
      type: os_sandbox                # execution parameters only — no policy
      os_sandbox:
        workspace_root: null
        linux_tier: auto
        allow_degraded: true
        default_timeout: 120
        env_allowlist: [PATH, LANG, LC_ALL, LC_CTYPE, TERM, TMPDIR, HOME]
```

Field contract:

* **Object only.** `security.sandbox.network` MUST be a mapping. A boolean value is a `NetworkPolicyConfigError` naming the classes to write instead.
* **`classes` is partial by design.** A class the operator does not name is `unmanaged`. Writing `classes: {public: allow}` is the complete, honest form of "public egress, no opinion on the rest"; there is no hidden default that invents intent.
* **`enforcement` describes wiring** (which mechanism, where the socket is, which artifact attests external enforcement). It MUST NOT repeat `classes`. There is exactly one policy engine: `negotiate()`.
* **`dns: auto`** resolves to `relay` when the selected mechanism is a relay, to `resolver` when native public egress exists (Seatbelt + the mDNSResponder UDS), and to `none` otherwise. Explicit `dns: relay` requires a relay mechanism. Explicit `dns: resolver` with `public: deny` is a load-time contradiction (the resolver socket would be an egress path the policy denies).
* **`strict: auto`** (default) resolves at load time from whether a policy was written: a written `security.sandbox.network` block → `true`; an omitted key → `false`. Explicit `true` / `false` override the inference. "If you wrote it, we honor it or fail" (P5).
* **`unix_sockets`** is a path allowlist for UDS reachable **inside the execution environment**. The resolver socket is auto-added only on native public tiers. The relay's own UDS is wiring, not policy: it is bound by the plan and is never an operator-listed entry.
* **`attestation_ref`** identifies the rendered external policy artifact (template path plus content digest). It is a deployment claim, not a runtime proof; posture records `verification: static` unless a probe upgrades it.
* **Omitted key (`None`)** means **no operator intent**: the backend keeps its structural default and the posture reports `source: tier_default`. This preserves RFC-CORE-012 §5.1. It does **not** eliminate per-platform configuration: an explicit `public: allow` on bwrap without a relay is an allow deficit and fails loudly, exactly as before. Linux deployments that want public egress still need a relay or `enforcement.mode: external` — the difference is that the platform fact is a declared key with a posture instead of a generator-side regex deletion.

### 5.5 Capability model

Each backend declares `NetworkCapabilities` after tier selection / probing:

```text
mechanism:      native | netns | relay | hypervisor | external | uncontrolled
provides:       set[class]     # classes it can make reachable on demand
selectable:     set[class]     # classes it can independently deny while others are allowed
name_filtering: bool           # can enforce `domains`
dns_modes:      set[resolver | relay | none]
scope:          host_process | netns | guest_vm | pod
loopback_reach: host | netns_local | guest_only | pod_local
bypass_surface: kernel | libc_hook | hypervisor | cni | none
verification:   probed | runtime | static
fail_closed:    bool
```

Capability matrix (the only input to negotiation):

| Execution plane | mechanism | provides | selectable | name filtering | scope | bypass surface | verification |
|---|---|---|---|---|---|---|---|
| macOS Seatbelt | `native` | `loopback`, `public` | `loopback` (+ ports) | no | `host_process` | kernel | probed (macOS 26) |
| Linux bwrap + seccomp | `netns` | `loopback` | none (loopback-only structure) | no | `netns` | kernel | probed |
| Linux Landlock | `uncontrolled` | all (cannot deny) | none | no | `host_process` | none | probed |
| bwrap + UDS relay | `relay` | all classes | all classes incl. `metadata` | yes | `netns` | libc hook; static/raw-syscall tools fail closed because the netns has no route | runtime healthcheck |
| ArcBox KVM | `hypervisor` | all classes when the guest NIC is on | none (all-or-nothing) | no | `guest_vm` | hypervisor | probed |
| k8s Kata / gVisor / pod NetworkPolicy | `external` | CIDR-based classes, DNS exceptions | CIDR-based classes | only with an L7/DNS proxy | `pod` / `guest_vm` | CNI policy controller | static or probed |
| Future backend | registry-declared | — | — | — | — | — | — |

`provides` and `selectable` are distinct on purpose: ArcBox can *provide* `public` (by turning the NIC on) but cannot *selectively deny* anything; the feasibility filter uses `provides`, the gap computation uses reachability.

### 5.6 Negotiation (single decision point)

```text
policy = parse(cfg.security.sandbox.network)  # load time; None = no intent; unspecified classes = unmanaged
caps   = backend.network_capabilities    # after tier selection / probing
# `probes` is an injected callable bundle (relay healthcheck, external probe):
# this module performs no I/O of its own — backends and tests supply it.
avail  = mechanisms_declared_and_healthy(policy.enforcement, caps, probes)

# Step 1 — feasibility filter BEFORE ranking. A mechanism that cannot deliver
# a written `allow` is never a candidate, so a weaker native tier can never
# "win" a tiebreak and then raise while a satisfying relay sits in `avail`.
deficits(m) = {c for c, r in policy.classes.items() if r == "allow" and c not in m.provides}
feasible    = [m for m in avail if not deficits(m)]

# Step 2 — rank the feasible set only.
plan   = max(feasible, key=score)        # fewer gaps first,
                                         # then native > hypervisor > netns > relay > external > uncontrolled,
                                         # then verification runtime > probed > static
enforced     = project(plan.mechanism, caps)   # reachability FACT per class: allow | deny
uncontrolled = classes the mechanism has no independent handle on
gaps         = {c for c, r in policy.classes.items() if r == "deny" and enforced[c] == "allow"}

if mode == external and not attestation_ref:            DeadKeyError
if relay declared and probes.relay_health() fails:       NetworkCapabilityError
if (any "allow" rule and feasible == []) or (strict and gaps):
    raise NetworkPolicyUnenforceable(policy, caps, gaps, candidate_mechanisms)
if gaps: posture.limitations += gaps; posture.residual_risk += gaps
posture = NetworkPosture(intent=policy, enforced=enforced, uncontrolled=uncontrolled,
                         gaps=gaps, plan=plan)
```

Normative rules:

* The negotiation module MUST be pure: it imports no backend and performs no I/O; probes are injected.
* Feasibility filtering MUST precede ranking.
* `gaps` are defined **exactly** as `intent == deny ∧ enforced == allow`. Classes that are unreachable but uncontrolled (ArcBox with the guest NIC off, bwrap loopback-only) produce no gap; `uncontrolled` records that this is structural, not selective.
* Failure is always fail-closed. There is no direct-egress fallback path and no silent downgrade when a mechanism disappears mid-turn (a relay that dies mid-turn leaves subsequent connects denied).
* With `enforcement.mode: auto`, only mechanisms whose wiring is **declared** (a `relay` / `external` block present and healthy) join `avail`; `auto` never conjures a relay the operator did not wire.

### 5.7 Posture

```json
{
  "source": "operator_intent",
  "strict": false,
  "intent":   {"loopback":"deny","lan":"deny","public":"allow","metadata":"deny"},
  "enforced": {"loopback":"deny","lan":"allow","public":"allow","metadata":"allow"},
  "uncontrolled": ["lan", "metadata", "multicast"],
  "gaps": ["lan", "metadata"],
  "mechanism": "native",
  "enforced_by": "seatbelt",
  "scope": "host_process",
  "loopback_reach": "host",
  "dns": "resolver",
  "domains": null,
  "verification": "probed",
  "fail_closed": true,
  "residual_risk": ["private ranges and cloud metadata endpoints remain reachable"],
  "limitations": ["seatbelt remote filters address hosts only as * or localhost"]
}
```

* `enforced` is a **reachability fact** per class (`allow` / `deny`) and MUST NOT use `unmanaged`. The example above is the macOS public-only posture under a written `lan: deny` / `metadata: deny` with an explicit `strict: false`: those ranges **are** reachable, so the ledger says `allow` and lists them in `gaps`.
* `uncontrolled` lists the classes the mechanism has no independent handle on.
* `source: tier_default` policies carry the same shape with `intent: {all classes: unmanaged}` and `strict: false`; the macOS reachability note then lives in `limitations`, not `gaps`.
* The posture carries **no `schema` field**; its shape is versioned by the package release like every other nano config object.
* The agent builder logs the posture at build time and surfaces `NetworkPolicyUnenforceable` there. Posture access is a protocol attribute, not a `getattr` probe.

Cross-platform outcomes for the same written intent `{loopback: deny, lan: deny, metadata: deny, public: allow}` with an explicit `strict: false`:

| Plane | `mechanism` | `enforced.lan` | `uncontrolled` | `gaps` | `verification` |
|---|---|---|---|---|---|
| macOS Seatbelt | `native` / `seatbelt` | `allow` | `lan`, `metadata`, `multicast` | `lan`, `metadata` | `probed` |
| Linux bwrap + relay | `relay` | `deny` | `[]` | `[]` | `runtime` |
| Linux Landlock + pod NetworkPolicy | `external` | `deny` | `[]` (attested) | `[]` | `static` (attested) |
| ArcBox KVM (guest NIC on) | `hypervisor` | `allow` (NAT) | all classes (guest NIC is all-or-nothing; loopback is inert and guest-local) | `lan`, `metadata` | `probed` |
| ArcBox KVM (guest NIC off — omitted key) | `hypervisor` | `deny` | all | `[]` (nothing reachable) | `probed` |
| Linux bwrap, no relay | — | — | — | `NetworkPolicyUnenforceable` | — |

`intent` never changes with platform; `enforced` does. The relay mechanism reports `enforced_by="relay"` with `enforced.lan = "deny"` and `gaps: []`; the Seatbelt case no longer has to collapse into a single boolean.

### 5.8 Validation and error timing

| Condition | Result | Timing |
|---|---|---|
| `security.sandbox.enabled=false` + any `network` | dead-key error | load |
| Legacy `sandbox.backend.os_sandbox.network` / `sandbox.backend.arcbox.network` / `sandbox.backend.os_sandbox.egress` key (top-level `sandbox:` block), with or without `security.sandbox.network` | migration error naming `security.sandbox.network`; no merge, no dual-read | load |
| Top-level `sandbox:` block (any content, including pure placement/lifecycle config with no network key) | migration error naming `security.sandbox` — the whole block moves | load |
| `security.sandbox.network: true` / `false` (boolean) | `NetworkPolicyConfigError`: a policy is an object; name the classes | load |
| Unknown class key / invalid rule value | load-time error | load |
| `loopback_ports` non-null with `loopback != allow` | contradiction error | load |
| `dns: resolver` (explicit) with `public: deny` | contradiction error | load |
| `relay` block with `mode != relay`, or `external` block with `mode != external` | dead-key error | load |
| `external` without `attestation_ref` | error | load |
| `loopback_ports` non-null with a mechanism that cannot select ports | `NetworkPolicyConfigError` (capability form) naming mechanisms that can | construction |
| `domains` non-null with no `name_filtering` capability | `NetworkPolicyConfigError` (capability form; no longer a generic "reserved" error) | construction |
| `dns: relay` without a relay mechanism | `NetworkPolicyConfigError` (capability form) | construction |
| `sandbox-exec` missing, tier probe failed, relay UDS absent or healthcheck failed | `NetworkCapabilityError`; session not created; no fallback | construction |
| Any written `allow` rule with no feasible mechanism | `NetworkPolicyUnenforceable` with candidate mechanisms | negotiation |
| `strict` (inferred or explicit) and any gap | `NetworkPolicyUnenforceable` with capability table | negotiation |
| Written `lan: deny` on Seatbelt, `strict: auto` | `NetworkPolicyUnenforceable` (inferred strict) naming relay / external | negotiation |
| Written `{loopback: deny, public: allow}` on Seatbelt, `strict: auto` | plan `native`; `gaps: []`; `uncontrolled` reported | — |
| Unnamed `lan` on Seatbelt, `public: allow` | posture: `enforced.lan: allow`, `uncontrolled: [lan, …]`, `gaps: []`, limitation note | — |

Error taxonomy: errors are defined in the pure negotiation module and re-raised by the backend with its own exception type so existing callers keep matching; the structured payload (`policy`, `caps`, `gaps`, `candidate_mechanisms`) is attached as an attribute and the original error is kept as `__cause__`.

Rules checkable without a backend are load-time; rules that depend on the probed tier are construction-time; class satisfaction is negotiated. **Error timing follows knowledge.**

### 5.9 Hard cut — legacy keys are migration errors

There is no dual-read window and no normalizer. A legacy key fails at load with a message naming the new location (`security.sandbox.network` for policy keys, `security.sandbox` for the block itself), following the existing `_reject_legacy_egress_key` pattern. The mapping below is documentation for hand-rewrites, not code.

| Legacy key | Load-time result | Rewrite |
|---|---|---|
| Top-level `sandbox:` block | `NetworkPolicyConfigError` (migration) | the whole block moves under `security.sandbox`, verbatim except the network policy |
| `sandbox.backend.os_sandbox.network: false` | `NetworkPolicyConfigError` (migration) | `security.sandbox.network: {classes: {loopback: deny, lan: deny, public: deny, metadata: deny}, dns: none}` |
| `sandbox.backend.os_sandbox.network: true` | `NetworkPolicyConfigError` (migration) | omit the block (tier default), or `security.sandbox.network: {classes: {loopback: deny, public: allow}}` |
| `sandbox.backend.os_sandbox.network: {loopback, loopback_ports, local_network, public, unix_sockets}` | `NetworkPolicyConfigError` (migration) | same keys under `security.sandbox.network` with **`local_network` → `lan`**; booleans → `allow`/`deny`; an absent `local_network` stays absent (`unmanaged`); a written `local_network: false` becomes `lan: deny` and is therefore strict on Seatbelt — write `strict: false` if the reported reachability is acceptable |
| `sandbox.backend.arcbox.network: true` / `false` | `NetworkPolicyConfigError` (migration) | the SDK bool is derived from the plan; write `security.sandbox.network: {classes: {public: allow}}` for a guest NIC, omit for an isolated guest |
| `sandbox.backend.os_sandbox.egress` | unchanged migration error | — |
| `security.sandbox.network: true` / `false` (boolean) | `NetworkPolicyConfigError` | — |

The cut lands as a **single release** (minor-version bump). Consumers at the cut — the host repo's `config/*/nano.yml`, the daemon `nano.yml` template, flowjet's sandbox settings accessor, and the flowspace deployment generator — land in the same train. The host development config that carries a top-level `sandbox:` block with `enabled: false` plus a `network:` block is rewritten by the same mapping: the block moves under `security:`, the legacy network key is dropped or becomes `security.sandbox.network: {classes: {loopback: allow, public: allow}}` (gap-free on Seatbelt), and `enabled: false` + `network` still trips the dead-key rule.

### 5.10 Scope, jurisdiction, and DNS

* **Jurisdiction.** The policy governs exactly the processes the sandbox executes and their descendants (RFC-CORE-011 §5.3, RFC-CORE-012 §5.10). Host/shuttle-placed tools, MCP server processes, framework traffic (LLM provider calls, workspace sync, daemon RPC), and the loop plane are outside it; the posture carries `scope` so a pod-level policy is never mistaken for a process-level one. L3 `OperationSecurityProtocol` (RFC-CORE-008) stays authoritative above the network boundary.
* **Class semantics are relative to `scope`:** host LAN for `host_process`, netns loopback for bwrap, guest stack for KVM, Pod/Service CIDRs for `pod`. `loopback_reach` makes host-credential exposure explicit.
* **Pod-scoped `external` is wider than the sandbox.** A pod `NetworkPolicy` also constrains non-sandbox processes and typically carries exceptions (object store, DNS). `enforced` for `external` is therefore an attested claim; `verification: static` MUST be surfaced, and a CNI without a policy controller is not enforcement.
* **DNS.** Relay DNS is resolved by the relay and the resolved IP is **pinned** before dialing, preventing rebinding and hostname-encoded smuggling of private addresses. Native public DNS on macOS goes through the `/var/run/mDNSResponder` UDS and remains a documented narrow exfiltration channel in `residual_risk`.

### 5.11 Mechanisms

* **`relay`** — bwrap netns + UDS egress relay + libc shim. nano binds the relay socket and the shim into the namespace, retains `--unshare-net`, and injects only the relay's environment keys and `LD_PRELOAD`. Standard proxy variables are never injected on native tiers; `transport: http_proxy | socks5` is an explicit, policy-derived choice. Tools that bypass libc (static binaries, hand-rolled syscalls, raw sockets) have no route out of the netns and fail closed. The relay holds no credentials; it sees destination metadata and stream bytes only. Audit records (decision, requested host, resolved IP, port, reason code) contain no headers, bodies, or credentials. The relay process/protocol/shim are specified by the flowjet egress-relay design (a mechanism implementation note); this RFC owns the capability declaration and the posture.
* **`external`** — k8s `NetworkPolicy` / CNI / Kata VM firewall. Mandatory `attestation_ref`. `deny_cidrs` duplicates the class registry and is therefore a drift surface; see §8.
* **ArcBox** — the SDK network boolean is derived from the plan (`provides` non-empty → NIC on); `scope: guest_vm` is declared and exposed in posture.

### 5.12 Extension model and placement

* `SandboxBackendFactory.create` dispatches through the registry (no hard-coded per-type branches); a backend registers a `(config model, factory, capability provider)` triple so Kata/gVisor/Docker need no core edits.
* `AgentBuilder` reads the posture through a protocol attribute.
* Implementation: soothe-nano. New module `sandbox/network.py` (capabilities, plan, posture, class registry/classifier, `parse_policy()`, `negotiate()`, error types — pure). Host repo: specs, config examples, floor bump. No `BaseSandbox` contract change.

### 5.13 Acceptance criteria

* **Purity**: an import-boundary test proves `sandbox/network.py` imports no backend; every negotiation test supplies a fake probe bundle.
* **Capability matrix**: table-driven — every backend × every class rule × every `strict` / `mode` combination yields exactly one expected plan or error.
* **Feasibility-before-ranking**: on `bwrap + relay` with `{loopback: deny, lan: deny, public: allow}` the chosen mechanism is `relay`; with the relay probe unhealthy the same intent raises and names `external`.
* **`strict: auto`**: a written block → `true`; omitted key → `false`; unnamed classes never produce a gap.
* **Mechanism parity**: the omitted-key config produces byte-identical Seatbelt profiles, bwrap argv, and Landlock behavior to RFC-CORE-012.
* **Legacy rejection**: every legacy form in §5.9 raises the migration error at load, with and without a `security.sandbox` block present.
* **Relay (Linux integration)**: public HTTPS succeeds; `127.0.0.1`, `169.254.169.254`, `10.x`, IPv4-mapped IPv6 denied; relay killed mid-turn → all subsequent connects denied, no direct fallback.
* **External (deployment)**: chart rendering asserts `attestation_ref` matches the rendered `NetworkPolicy` and that `deny_cidrs` agrees with `ipBlock.except`; dual-stack clusters render the IPv6 twin.
* Existing RFC-CORE-012 tests whose expectation is intentionally inverted (the Seatbelt `local_network` refusal, the single-boolean posture) are rewritten against `negotiate()`, none deleted; tests of legacy forms become legacy-key rejection tests.

---

## 6. Examples

### 6.1 Public-only, nothing else named (any platform)

```yaml
security:
  sandbox:
    network:
      classes:
        public: allow
```

Gap-free on Seatbelt under inferred strict (`lan` / `metadata` unnamed → `unmanaged`; reachability reported in `uncontrolled` and `limitations`). On bwrap without a relay this is `NetworkPolicyUnenforceable` naming relay / `external`.

### 6.2 Local LLM on a MacBook

```yaml
security:
  sandbox:
    network:
      classes: {loopback: allow, public: allow}
      loopback_ports: [11434]
```

### 6.3 Strict private-range denial on Linux with a relay

```yaml
security:
  sandbox:
    network:
      classes: {loopback: deny, lan: deny, public: allow, metadata: deny}
      enforcement:
        mode: relay
        relay: {transport: uds, socket: /var/run/flowjet-egress/relay.sock, fail_closed: true}
```

Posture: `mechanism: relay`, `enforced.lan: deny`, `gaps: []`, `verification: runtime`. The same block on macOS is `NetworkPolicyUnenforceable` — Seatbelt cannot write `lan: deny`.

### 6.4 Externally enforced pod policy

```yaml
security:
  sandbox:
    network:
      classes: {loopback: deny, lan: deny, public: allow, metadata: deny}
      enforcement:
        mode: external
        external: {provider: network_policy, attestation_ref: "helm:…@sha256:…", verification: static}
```

Posture: `enforced_by: external`, `verification: static` — an attestation is a claim, not a runtime proof.

---

## 7. Relationship to Other RFCs

* **RFC-CORE-012** — superseded. Its configuration location (`sandbox.backend.os_sandbox.network`), boolean switches, per-tier refusal matrix, and boolean posture are replaced by this RFC's intent object, capability negotiation, and two-column posture. Its probed Seatbelt grammar facts and jurisdiction statement are carried into §5.3 and §5.10; its open questions on IPv4-mapped classification, UDP reachability, and multicast remain open here (§8).
* **RFC-CORE-011** — direct dependency. The backend contract, identity path mapping, env allowlist, and `deny default` filesystem boundary are unchanged; the §5.5 egress seam's subnet half is now a declared capability (`relay` / `external`) rather than a hard-coded refusal. Its **configuration location** (the top-level `sandbox:` block) is superseded by this RFC's `security.sandbox` relocation — the hard cut of §5.9 covers the whole block, not only the network key.
* **RFC-CORE-008** — L3 policy untouched; network mechanisms are L1/L2 beneath it.
* **RFC-CORE-010 / CORE-004 / CORE-007** — orthogonal; workspace binding, thread scoping, and host path mapping compose unchanged.

---

## 8. Open Questions

* **`strict` vs `verification: static`.** An `attestation_ref` is verified only at chart-render time, never by nano; with `strict: true` a wrong reference yields zero gaps and a "strict" posture. Candidate rule: `strict: true` requires `verification != static`, or posture emits an explicit warning.
* **`deny_cidrs` load-time coverage check.** `deny_cidrs` restates the `lan` / `metadata` ranges. Candidate rule: nano validates at load that `deny_cidrs` covers every class with `deny` intent (including IPv6 twins), otherwise it is a dead key under P5.
* **Deployment generator ownership.** Whether the flowspace generator rewrites `enforcement` per target (generator owns policy) or the chart ships explicit per-environment values (operator owns policy). The recommended shape is the latter.
* **Backend config discriminated union.** Replacing the `{type, arcbox, os_sandbox}` shape with a pydantic discriminated union is a larger change than the registry-driven dispatch it would replace; it may be deferred to the new-backend phase.
* **IPv4-mapped classification on Seatbelt** (does `localhost` match cover `::ffff:127.0.0.1`?), **UDP reachability under `(remote ip "localhost:PORT")`**, and **multicast** — carried from RFC-CORE-012 §8.
* **Relay process ownership and namespace** (flowjet sidecar vs nano-managed) — owned by the flowjet egress-relay design; this RFC fixes only the capability contract.

---

## 9. Conclusion

The network plane moves from "three booleans per backend, refused tier by tier" to one backend-neutral intent, capabilities declared as data, and a single negotiation that says — in separate columns — what was asked for and what is actually reachable. The two-column posture removes the conflation that made `local_network: true` ambiguous across platforms; feasibility-before-ranking makes adding a mechanism a registration rather than a rewrite; write-provenance strictness keeps a written rule from being silently weakened without breaking the default posture. The hard cut keeps the surface small: no schema knob, no shortcuts, no compatibility window — the whole `sandbox` block moves under `security`, legacy keys fail loudly with the new location in the message, and the class rename to `lan` lands in the same release.

> Intent never changes with the platform; `enforced` does — and the posture says which is which.
