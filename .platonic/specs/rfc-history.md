# RFC History

This document tracks the chronological evolution of RFCs in the Soothe project.

**Last Updated**: 2026-12-12
**Total RFCs**: 101 (82 active + 19 archived)

> Summary statistics (by status and kind) live in [rfc-index.md](rfc-index.md).
> The RFC lifecycle (Draft → Proposed → Accepted → Implemented → Deprecated →
> Archived) and deprecation process are documented inline in this history and
> `rfc-index.md`.

## Recent Changes

### 2026-12-12 (RFC-LOOP-031 — interaction-mode authority and follow-on durability)

- **New RFC-LOOP-031** (Implementation Interface Design, Implemented) with
  implementation guide IG-839. Origin: the `c5a4` plan-approve post-mortem and
  the `agent` / `plan` / `ask` state-machine analysis in
  `.platonic/drafts/2026-12-12-interaction-mode-state-machine-analysis.md` (r2).
- **Decisions D1–D10**:
  - D1/D2 — the goal's persisted `interaction_mode` channel is the authority;
    resume turns (clarification resume, orphan `goto`, static-breakpoint resume,
    crash auto-resume) inherit it instead of the client composer mode.
  - D3 — `ask` gets a routing guard to `FINALIZE`.
  - D4 — read-only goals never take the wired-subagent edge.
  - D5 — hot-swap is refused while the live goal is `plan` / `ask`.
  - D6/D9 — `follow_on_park` rows are sticky durable rows, deleted only on
    confirm / dismiss / supersession; a replacement park voids the older handoff
    explicitly.
  - D7 — `FollowOn.interaction_mode` is removed (`origin_mode` stays; the
    continuation mode is the client's `as_mode`).
  - D8 — a CE goal parked on an unanswered ask emits `completed` without
    `follow_on`.
  - D10 — attach-only readers are labelled with the confirmed `as_mode`.
- No other RFC changed; no archived RFC affected.

### 2026-12-08 (impl archive rotation)

- **Pre-IG-800 guides archived**: the 47 flat implementation guides numbered
  IG-751–IG-799 (IG-772 / IG-773 stay permanently reserved) moved with
  `git mv` from `.platonic/impl/` to `.platonic/archive/impl/`, joining the
  earlier archive (previously max IG-750). Active `.platonic/impl/` now holds
  IG-800 onward; the single flat numbering sequence and the next-guide rule
  from the 2026-12-04 flattening entry are unchanged. Links in `.agents/rules/`
  and `docs/wiki/protocols/planner.md` were repointed to the archive path.

### 2026-12-04 (impl flattening reorg)

- **Impl Directory Flattening**: `.platonic/impl/` namespace subdirectories
  (`coreagent/`, `loop/`, `sloop/`, `client/`, `daemon/`, `deploy/`) were
  removed; all 67 implementation guides now live as flat
  `IG-NNN-slug.md` files. Files were moved with `git mv` (history preserved);
  the archive (`.platonic/archive/impl/`, max IG-750) was not touched.
  - **Pre-partition guides (IG-751–IG-781)**: restored to their original flat
    numbers by inverting the 2026-10-21 Namespace Partition table below.
    Exception: `IG-SLP-004` (sloop eval thread) was a pre-partition
    *duplicate* of IG-754 (two `IG-754-*.md` files existed at partition time;
    the partition mapped the prompts-reexport file to IG-CORE-001 and the
    sloop-eval file to IG-SLP-004). IG-754 stays with the authoritative
    prompts-reexport guide; the sloop-eval duplicate takes the first
    post-partition number, **IG-782**.
  - **Reserved slots**: **IG-772** and **IG-773** stay permanently reserved
    for the deleted IG-CORE-005 (firecracker runner sandbox) and IG-CORE-006
    (boxlite runner sandbox), removed with their feature in commit 02d8bdce2
    (see IG-792). No file will ever carry these numbers.
  - **Post-partition guides (IG-782–IG-819)**: numbered in git first-add
    (creation) order, ties within the same commit broken by the commit's
    file-list order.
  - **File-internal anomalies fixed during the move**: stale `# IG-754:`
    heading in the sloop-eval guide corrected to `# IG-782:`; `# IG-XXX:`
    placeholder headings in the two 2026-11-24 review-remediation guides
    replaced with their real numbers (IG-793, IG-794).
  - **Future numbering rule**: new implementation guides take the next
    number after the highest assigned flat number (currently **IG-820** for
    the next guide), continuing the single flat sequence. Namespace-prefixed
    IG IDs (IG-CORE-NNN etc.) are retired for new guides; historical
    references to them resolve via the partition and flattening tables in
    this document.

  Namespaced ID → flat ID mapping (all 67 files):

  | Namespaced ID | Flat ID | File |
  |---------------|---------|------|
  | IG-SLP-001 | IG-751 | sloop recursive decomposition |
  | IG-SLP-002 | IG-752 | delete legacy plan spine |
  | IG-SLP-003 | IG-753 | delete LLM planner |
  | IG-CORE-001 | IG-754 | soothe prompts reexport wrappers |
  | IG-CORE-002 | IG-755 | unified traced LLM invocation |
  | IG-LOOP-001 | IG-756 | single intake classify LLM |
  | IG-SLP-005 | IG-757 | sloop module layout cleanup |
  | IG-LOOP-002 | IG-758 | composer mode switch ask |
  | IG-CLNT-001 | IG-759 | goal completion card finalization |
  | IG-LOOP-003 | IG-760 | reentrant loop state management |
  | IG-LOOP-004 | IG-761 | token estimation accuracy |
  | IG-LOOP-005 | IG-762 | fix clarification resume fatal |
  | IG-LOOP-006 | IG-763 | ask user inthread continuation |
  | IG-CORE-003 | IG-764 | step thread surfacing consolidation |
  | IG-LOOP-007 | IG-765 | unify ask user interrupt on relay |
  | IG-CLNT-002 | IG-766 | structured ask user widget |
  | IG-CLNT-003 | IG-767 | unify ask user and hitl widget |
  | IG-LOOP-008 | IG-768 | clarification fail fallback |
  | IG-SLP-006 | IG-769 | decompose task simplify no evidence |
  | IG-DAEM-001 | IG-770 | acp server location and integration analysis |
  | IG-CORE-004 | IG-771 | workspace sync implementation |
  | IG-CORE-005 | — | firecracker runner sandbox (deleted 02d8bdce2; IG-772 reserved) |
  | IG-CORE-006 | — | boxlite runner sandbox (deleted 02d8bdce2; IG-773 reserved) |
  | IG-LOOP-009 | IG-774 | loop scoped tool approval allowlist |
  | IG-SLP-007 | IG-775 | loop relay |
  | IG-LOOP-010 | IG-776 | ray actor gpu local model |
  | IG-LOOP-011 | IG-777 | langgraph interrupt alignment |
  | IG-LOOP-012 | IG-778 | tool call efficiency implementation |
  | IG-LOOP-013 | IG-779 | rfc autopilot cleansing and mode alignment |
  | IG-SLP-008 | IG-780 | structured coverage verdict |
  | IG-DAEM-002 | IG-781 | rest user auth api |
  | IG-SLP-004 | IG-782 | sloop eval thread (pre-partition duplicate of IG-754) |
  | IG-LOOP-014 | IG-783 | risk tiered security and veritas decision fast path |
  | IG-LOOP-015 | IG-784 | redesign ask user triggering |
  | IG-LOOP-016 | IG-785 | tui token accounting |
  | IG-LOOP-017 | IG-786 | typesafe llm fallback classifier |
  | IG-SLP-009 | IG-787 | short chain fast finalize |
  | IG-SLP-010 | IG-788 | in loop chitchat direct response |
  | IG-SLP-011 | IG-789 | unified goal coverage evaluation |
  | IG-SLP-012 | IG-790 | intelligent decompose decision |
  | IG-CLNT-004 | IG-791 | queued goal handoff |
  | IG-DAEM-003 | IG-792 | remove firecracker and boxlite runners |
  | (review-remediation f994682f) | IG-793 | full package review remediation f994682f |
  | (review-remediation 8b544d9c2) | IG-794 | full package review remediation 8b544d9c2 |
  | IG-CORE-007 | IG-795 | os local sandbox backend |
  | IG-CLNT-005 | IG-796 | approval dock |
  | IG-LOOP-018 | IG-797 | ask user channel closure and approve remember |
  | IG-LOOP-019 | IG-798 | execution token statistics fixes |
  | IG-SLP-013 | IG-799 | goal completion report first char latency |
  | IG-SLP-014 | IG-800 | goal completion passthrough and synthesis usage |
  | IG-CORE-008 | IG-801 | workspace sync review remediation |
  | IG-CORE-009 | IG-802 | turn scoped workspace sync |
  | IG-CORE-010 | IG-803 | stage b content authoritative sync |
  | IG-CORE-011 | IG-804 | stage c single root single writer |
  | IG-CORE-013 | IG-805 | workspace directory normalization |
  | IG-CORE-012 | IG-806 | vision toolkit and workspace media store |
  | IG-DAEM-004 | IG-807 | daemon restart resilience |
  | IG-LOOP-020 | IG-808 | audit trace replaces conversation jsonl |
  | IG-CORE-014 | IG-809 | structured output stability |
  | IG-SLP-015 | IG-810 | soft coverage eval gate |
  | IG-SLP-016 | IG-811 | plan execution fidelity and cost |
  | IG-LOOP-021 | IG-812 | clarification park integrity |
  | IG-CLNT-006 | IG-813 | slime duet thinking row |
  | IG-CORE-012 | IG-814 | os sandbox network tiers (second file sharing the namespaced ID IG-CORE-012) |
  | IG-CORE-015 | IG-815 | unified sandbox network policy |
  | IG-SLP-017 | IG-816 | clarification gate kinds and veritas confirm |
  | IG-DEP-001 | IG-817 | helm chart migration |
  | IG-SLP-018 | IG-818 | goal status single source of truth |
  | IG-LOOP-022 | IG-819 | follow on surface and supersession |

  Notes on the mapping:
  - Two distinct files shared the namespaced ID `IG-CORE-012` (vision
    toolkit, created 2026-11-27; os sandbox network tiers, created 2026-12-01)
    — a partition-era numbering collision. They receive distinct flat
    numbers IG-806 and IG-814 in creation order.
  - The two review-remediation guides had no namespaced ID (date-named
    files, `2026-11-24-review-*-remediation.md`); they enter the sequence as
    IG-793/IG-794 by creation date.
  - Flat numbers follow file creation order, not namespaced ID order, so
    CORE-namespace guides are interleaved with others in the 782–819 range
    (e.g. IG-CORE-013 → IG-805 precedes IG-CORE-012 → IG-806).

### 2026-12-02 (RFC-CORE-013 unified sandbox network policy)

- **RFC-CORE-013 — Added**: Unified Sandbox Network Policy — Backend-Neutral
  Intent, Capability Negotiation, Honest Posture (Architecture Design,
  Draft). Supersedes RFC-CORE-012 after a three-round design review of the
  2026-12-02 unified sandbox network policy draft (enforced-column
  vocabulary, feasibility-before-ranking negotiation, hard cut without a
  compatibility window, `local_network` → `lan` rename):
  - Policy moves out of backend sub-configs into a single backend-neutral
    `security.sandbox.network` **intent object**: a closed class registry
    (`loopback` / `lan` / `public` / `metadata` / `multicast`), three-state
    rules (`allow` / `deny` / `unmanaged`), refinements (`loopback_ports`,
    `domains`, `unix_sockets`, `dns`), a `strict` switch inferred from
    whether a policy was written, and an `enforcement` block that carries
    wiring only. Unnamed classes are `unmanaged`; there is no hidden default
    that invents intent.
  - The whole `SandboxConfig` block is **relocated under the `security`
    section** (`sandbox.*` → `security.sandbox.*`), so the security-relevant
    config surface lives in one place; the top-level `sandbox:` key is part
    of the hard cut and becomes a migration error (this also supersedes
    RFC-CORE-011's configuration location; its backend semantics are
    unchanged).
  - Backends publish **capabilities as data** (`NetworkCapabilities`:
    `provides` / `selectable` per class, scope, bypass surface,
    verification), and one pure `negotiate()` filters infeasible mechanisms
    **before** ranking (a written `allow` with no feasible mechanism is
    fatal; a weaker native tier can never win a tiebreak and then raise
    while a satisfying relay is available). Probes are injected so the
    negotiation module performs no I/O.
  - The posture becomes a **two-column ledger**: `intent` and `enforced`
    never share fields; `enforced` states reachability facts (`allow` /
    `deny`) and never reuses `unmanaged`; `uncontrolled` lists what the
    mechanism has no handle on; `gaps == written deny ∧ enforced allow`.
    This removes the RFC-CORE-012 conflation where `local_network: true`
    could mean either "operator allowed it" or "platform could not deny it",
    and fixes the RFC-CORE-012 docstring claim that metadata endpoints are
    denied in every tier.
  - Two mechanisms become capability providers: `relay` (bwrap netns + UDS
    egress relay + libc shim, `verification: runtime`) and `external`
    (k8s NetworkPolicy / CNI / Kata VM firewall, mandatory `attestation_ref`,
    `verification: static` — an attestation is a claim, not a runtime
    proof). The flowjet egress-relay design is demoted to a mechanism
    implementation note; policy ownership stays with soothe-nano and this
    RFC. ArcBox's SDK network bool is derived from the plan.
  - Error timing follows knowledge: backend-independent rules at load,
    probed-tier capability rules at construction, class satisfaction at
    negotiation; backends re-raise with their own exception type so
    existing callers keep matching.
  - **Hard cut** (single release): the legacy top-level `sandbox:` block and
    its `backend.os_sandbox.network` / `backend.arcbox.network` / `egress`
    keys, plus boolean `security.sandbox.network`, are load-time migration
    errors naming the new location (the `_reject_legacy_egress_key`
    pattern); no dual-read window, no `schema` field, no boolean shortcuts.
    The class formerly named `local_network` is `lan`.
  - Carried forward from RFC-CORE-012: probed Seatbelt grammar facts (§5.2
    there → §5.3 here), jurisdiction (§5.10 → §5.10), and the IPv4-mapped /
    UDP / multicast open questions. Open here: `strict` vs
    `verification: static`, `deny_cidrs` load-time coverage, deployment
    generator ownership, backend-config discriminated union.
  - Implementation tracked in
    [IG-815](../impl/IG-815-unified-sandbox-network-policy.md)
    (pure `sandbox/network.py` + negotiation, config relocation to
    `security.sandbox` with legacy-key rejection, os_local/arcbox/factory/
    builder rewiring with Seatbelt byte-parity, bwrap relay wiring, host
    config rewrites; flowjet settings accessor recorded as a floor-bump
    follow-up).
- **RFC-CORE-012 — Archived**: archived 2026-12-02 and moved to
  `.platonic/archive/specs/RFC-CORE-012-os-sandbox-network-tiers.md`;
  superseded by RFC-CORE-013 (configuration location, boolean switches,
  per-tier refusal matrix, and boolean posture replaced). Implementation of
  its relay non-goal lands under RFC-CORE-013.

### 2026-12-01 (RFC-CORE-012 os_sandbox network tiers)

- **RFC-CORE-012 — Added**: os_sandbox Network Access Tiers — Loopback,
  Local Network, Public (Architecture Design, Draft). Extends RFC-CORE-011's
  network plane with three **orthogonal boolean** allow switches — `loopback`
  (local machine), `local_network` (private/link-local ranges), `public`
  (all-or-nothing boolean; the `domains` field is reserved for the relay
  RFC) — plus a one-line `network: false` offline shortcut and
  `network: true` public-only shortcut that unfold to the explicit fields
  and are validated identically; implemented purely with OS primitives,
  no relay dependency. **The default
  posture is public-only**: public internet allowed, loopback and local
  network denied (the credential-bearing loopback surface and the
  lateral-movement/metadata surface are opt-ins; the network surface never
  shipped, so the Seatbelt default change is declared, not migrated):
  - Seatbelt profile generation gains a single clause-generation algorithm
    in the **probed grammar** (macOS 26: `(remote …)` addresses are
    `host:port` with host only `*` or `localhost`; rules resolve
    most-specific-wins, order-independent). The default profile is the
    broad allow + `(remote ip "localhost:*")` deny form; **`local_network`
    is inexpressible** on Seatbelt (no subnet selection — any written
    switch is a loud config error), and with `public` enabled the private
    ranges and cloud metadata endpoints remain reachable — a **documented
    limitation surfaced in the posture** (`limitations`), with the
    originally-designed CIDR-complement fallback void (the grammar rejects
    CIDR entirely). `loopback_ports` narrows the credential-bearing
    loopback surface (deny `localhost:*` + re-allow the listed ports,
    pinned by live integration probes); Unix-domain sockets denied by
    default with an explicit path allowlist (the macOS resolver socket
    auto-follows the public tier, so DNS resolves by default);
  - bwrap tier stays structurally loopback-only (`--unshare-net`); an
    **omitted** `network` key means the structural default (reported
    honestly in posture), while **every explicitly-written** request —
    `loopback: false`, `local_network: true`, `public: true` / `false`,
    `loopback_ports`, `unix_sockets`, `network: false`, defaults verbatim
    included — is a loud config error, preserving the unprivileged-usable
    property.
  - Landlock tier cannot enforce any network policy: any explicitly-written
    network config errors; key omitted → posture reports the honest
    `network: uncontrolled` (full host network, public-only default not
    enforced).
  - `sandbox_posture` gains a `network` dimension (`enforced_by`:
    seatbelt | netns | uncontrolled; `dns`; `unix_sockets` count;
    `loopback_ports`; `limitations` — the honest ledger, e.g. Seatbelt
    under `public` reports `local_network: true` with the private-range
    residual named in words).
  - **Cross-surface validation and jurisdiction**: `network` keys are dead
    and refused when `sandbox.enabled: false` or the backend type is not
    `os_sandbox`; §5.10 states the governed process set (sandbox-executed
    shell plane and descendants — not the framework's own networking, MCP
    server processes, or the loop plane) and that L3
    OperationSecurityProtocol stays authoritative above the network
    boundary.
  - Cloud metadata endpoints (`169.254.169.254`, `fd00:ec2::254`) denied
    where the platform can deny (bwrap: structurally unreachable; Seatbelt
    loopback/offline tiers: root-deny) — under Seatbelt `public` they stay
    reachable per the grammar limitation above; multicast excluded by the
    tier model; IPv4-mapped IPv6 classification is a pinned probe (§8 open
    question).
  - The RFC-CORE-011 placeholder `egress` key is deleted in favor of the
    `network` key (no compat alias); under the omitted key the bwrap argv
    and Landlock ruleset are byte-identical to RFC-CORE-011.

### 2026-11-30 (RFC-LOOP-023 §13a park integrity)

- **RFC-LOOP-023 — Revised**: §13a Park Integrity and Orphaned-Answer
  Continuation added (Proposed ahead of code). Root cause: the bf99 incident
  (loop `01a22b19-…bf99`, 2026-11-30) — a human-deferred `ask_user` parked
  mid-execute is not turn-terminal; the coverage eval auto-answered a
  clarification, the goal completed, the boundary committed `completed`
  underneath the pending ask, and the operator's answer then found no pending
  clarification and no resumable CE goal. The resume fallback created a CE
  goal with an **empty description**; the continuation ran with no original
  request and no Q&A in context, planned work contradicting the answer, and
  re-asked the already-answered question.
  - INV-1 park precedence: goal completion and boundary commit are gated
    while a human-deferred clarification is unanswered; the boundary may
    commit `status="awaiting_clarification"` (new terminal boundary status,
    folding surfaces the pending question card as the segment tail).
  - INV-2 no empty-context answer: in-place resume (unchanged) or
    daemon-side orphaned-answer conversion into a follow-on continuation
    goal (`fol_clar_*` id, `goal_prompt` = origin goal text + embedded Q&A)
    through the unified follow-on consumer line; CE goal creation fallback
    must seed a non-empty description.
  - INV-3 loud consistency: terminal transitions attempted while parked are
    refused loudly; the runner-side "no pending clarification" fallback logs
    at ERROR as unreachable defense in depth.
  - §7 gains constraint 8 (park integrity; sloop goal record + relay inbox
    head are the durable source of truth for the park, not the graph
    snapshot's pending flag).
  - Implementation tracked in
    [IG-812](../impl/IG-812-clarification-park-integrity.md)
    (completion park gate, daemon orphan conversion, CE seed, boundary
    vocabulary + folding, repro-first tests). Unified follow-on draft gains
    slice 5 (clarification orphan producer).

### 2026-11-23 (RFC-CORE-011 os_sandbox backend)

- **RFC-CORE-011 — Added**: os_sandbox — Local OS-Primitive Sandbox
  Backend for KVM-less Hosts (Architecture Design, Draft). Formalizes
  the local sandbox backend selected from the
  [agent-sandbox-no-kvm analysis](../analysis/2026-11-23-agent-sandbox-no-kvm.md):
  - New `sandbox.backend.type = "os_sandbox"` implementing the existing
    `BaseSandbox` contract unchanged. Platform matrix: macOS Seatbelt
    `(deny default)` profiles; Linux two-stage bubblewrap mount-namespace +
    launcher seccomp-bpf with mandatory `no_new_privs`; opt-in, explicitly
    degraded Landlock tier (kernel ≥ 5.13, file-access denial only).
  - Session-scoped sandbox instances so `run_background` (setsid),
    `tail_background_log`, and `kill_process` stay namespace-consistent.
  - Defense layers L1-L4: kernel isolation inside the backend, egress +
    credential hygiene at the `CommandExecutor` seam (env allowlist, no
    secrets in child env, default-deny egress contract), application policy
    unchanged (RFC-CORE-008), loop plane out of scope.
  - `sandbox_posture` (`full | subprocess_only | none`) as an explicit,
    observable value with config validation interacting with
    `hard_deny_severities` (RFC-LOOP-030).
  - Two P0 consistency fixes mandated as precursors, landing in the
    soothe-nano repo: config-driven factory path missing `socket_path`;
    builder must not catch sandbox construction errors and silently fall
    back to the host backend.
  - Non-goals: ArcBox unchanged (only hardware-level tier), no loop-plane
    isolation, no auto-wrapping of MCP servers, egress proxy implementation
    deferred to a follow-up spec.
  - Implementation guide: [IG-795](../impl/IG-795-os-local-sandbox-backend.md)
    (module structure, tier spawn pipelines, posture derivation, 10-task
    coding plan; implementation lands in the soothe-nano repo with a host
    floor bump).

### 2026-10-30 (RFC-LOOP-030 + risk-tiered security spec updates)

- **RFC-LOOP-030 — Added**: Risk-Tiered Security, Loop Grants, and the
  Veritas Decision Fast Path (Implementation Interface Design, Proposed).
  Cross-repo spec (soothe-nano + soothe) for autoresearch-oriented
  clarification automation:
  - Security rules consolidate into a single severity-tiered nano registry;
    only `critical` rules hard-deny by default (`hard_deny_severities`,
    uniform for all downstream consumers). Sub-critical matches return a new
    `risk_hint` verdict that downstream consumers without a judgment layer
    treat as allow-with-audit.
  - soothe's built-in `tool_approval.deny_rules` migrate into nano (path
    rules dropped as duplicates); user-configured deny rules remain the
    host-side extension point.
  - The Jev calibrated classifier is inherited into veritas as a built-in
    fast path (Jev first, LLM second; untrusted/unavailable falls to the
    LLM; trusted `escalate` goes to the LLM with a risk hint).
  - Loop-scoped grants (`LoopGrantStore`, 256-record cap) generalize veritas
    / Jev approvals to prefix/family matches so repeated shapes cost zero
    model calls; a normative model-call budget is specified.
  - daemon → UI clarification relay unchanged (guaranteed human-delivery
    path).
  - Implementation guide: [IG-783](../impl/IG-783-risk-tiered-security-and-veritas-decision-fast-path.md).
- **RFC-LOOP-023 — Updated**: changelog entry; `tool_approval` decisions now
  flow through the RFC-LOOP-030 four-layer funnel. Relay architecture and
  daemon → UI path unchanged.
- **RFC-LOOP-024 — Updated**: changelog section added; veritas gains the
  RFC-LOOP-030 decision fast path ahead of the LLM call
  (`VeritasAnswerSchema.source`); structured-output contract and defer
  taxonomy unchanged.
- **RFC-LOOP-028 — Updated**: changelog section added; §4 Phase 2 pointer
  now resolves to RFC-LOOP-030 (realized as a veritas leg, not a direct
  classifier consult in the gate).
- **RFC-CORE-008 — Updated**: `OperationSecurityDecision` verdict set gains
  `risk_hint` with a `severity` field; `hard_deny_severities` on
  `SecurityConfig` defaults to `{"critical"}`.

### 2026-10-07 (RFC-900 + methodology-guide deletion + templates cleanup + specs-refine)

- **RFC-900 — Deleted** (process spec duplicating meta files)
  - Reason: RFC-900 was the only "Process Specification" kind RFC. Its content
    (deprecation list, series semantics, renumbering roadmap, lifecycle model)
    duplicated `rfc-index.md` (deprecation list + archived table) and this
    file (deprecation timeline). Process scaffolding that duplicates meta
    files should not occupy an RFC slot.
  - The file was deleted from `.platonic/specs/archive/` (it had been archived
    earlier the same day); no trace remains in the active or archive tree.
  - References in RFC-304, RFC-306, RFC-801, RFC-302, RFC-303, RFC-305,
    RFC-802, RFC-803, RFC-901, RFC-904, RFC-450 ("per RFC-900 reclassification"
    and deprecation-framework links) simplified to drop the RFC-900
    attribution.
  - RFC-450 `Depends on` dropped RFC-900.
  - The 9xx series is now reserved for security/sloop specs (RFC-901+).

- **`docs/rfc-methodology-guide.md` — Deleted**
  - Reason: The methodology guide was a meta/process document whose content
    (RFC lifecycle, authoring checklist, gap-triage process) overlapped with
    `rfc-index.md`, `rfc-history.md`, and the platonic-coding skill's
    `specs-refine` operation. The RFC lifecycle is now documented inline in
    `rfc-index.md` and `rfc-history.md`.
  - References in `rfc-index.md`, `rfc-history.md`, and `RFC-905` updated to
    remove the link.

- **`.platonic/specs/templates/` — Removed**
  - The local templates directory (`rfc-standard.md`, `rfc-template.md`,
    `architecture-design.md`, `conceptual-design.md`, `impl-guide-template.md`,
    `impl-interface-design.md`) was removed.
  - Templates are now sourced from the platonic-coding skill's shipped assets
    at `~/.agents/skills/platonic-coding/assets/templates/` (which include
    `template-rfc-standard.md` at 16KB — more comprehensive than the local
    3.7KB version — plus `template-rfc-index.md`, `template-rfc-history.md`,
    `template-rfc-namings.md`, `template-impl-readme.md`,
    `template-drafts-readme.md`, `template-platonic.yml`).

- **Full specs-refine pass** (all active RFCs)
  - Trimmed verbose cross-reference lists (`Related`/`Depends on` ≤5 items,
    no annotations).
  - Removed migration-roadmap boilerplate (Phase N week-by-week tables,
    aspirational CI YAML stubs, renumbering scripts, rollback plans).
  - Normalized header fields (`RFC`, `Title`, `Status`, `Kind`, `Created`,
    `Authors`, `Updated`; optional `Depends on`/`Related`/`Supersedes`/
    `Superseded By`).
  - Moved `**Revisions**:` header lines to `## Changelog` sections at end.
  - Condensed "Implementation Status" / "Gap Analysis" sections that were
    really project backlogs.
  - Net reduction: ~1800 lines trimmed across the active RFC corpus.

### 2026-10-07 (autopilot cleansing + agent-mode alignment)

- **RFC-204, RFC-222, RFC-228, RFC-229, RFC-230, RFC-625 — Archived**
  - Reason: Legacy `soothe-autopilot` subsystem replaced in code by LoopRail
    (RFC-231) + ContextEngine (RFC-624). The `packages/soothe-autopilot/`
    package no longer exists in the monorepo.
  - Migration: Still-normative content absorbed into RFC-231:
    - RFC-204 §1.3 (report-commit judgment) → RFC-231 §4.1
    - RFC-222 (AutopilotService runtime) → RFC-231 §4 + §14 (`LoopRailService`)
    - RFC-228 (`autopilot_*` IPC) → RFC-450 (`job_*` IPC)
    - RFC-229 (cron) → RFC-231 §18 (cron as external submit path)
    - RFC-230 (job maturity) → RFC-231 §4 + §8
    - RFC-625 (CE `GoalNode.report` commit) → RFC-231 §17
  - All six RFCs moved to `.platonic/specs/archive/` with supersession notices.
  - Design doc: [IG-779](../impl/IG-779-rfc-autopilot-cleansing-and-mode-alignment.md)

- **RFC-231 — LoopRail rewrite**
  - `AutopilotService` → `LoopRailService` throughout.
  - `soothe/autopilot/rails/` → `soothe/rails/` (matches actual code).
  - `agent.autopilot.*` config keys → `agent.loops.*`.
  - New §4.1 (report-commit judgment), §17 (CE GoalNode.report commit),
    §18 (cron as external submit path) — absorbs normative content from
    archived RFCs.
  - Header `Supersedes:` lists all six archived RFCs.

- **RFC-634 — AutoModeMiddleware bypass-mode fix**
  - §3.5 config default `active_in_bypass: true` → `false` (matches code:
    `auto_mode.py:72`, `config/models.py:1330`).
  - §3.1 decision table row 1 clarified: "bypass mode permits ALL tool calls
    by default".
  - "autopilot" terminology → "loop-rail headless run" (semantics unchanged).

- **RFC-635 — AskUserGateMiddleware bypass-mode extension**
  - §3 decision table extended to cover bypass mode (gate fires in auto AND
    bypass per design rule "all ask_human routed to veritas"). Matches code:
    `ask_user_gate.py:124-126`, `:143`, `:242`, `:259-260`.
  - Bypass mode does NOT silently auto-permit `ask_user` — veritas always
    runs first to avoid the empty-answer spin bug (RFC-622 §1).

- **RFC-622 + RFC-623 — terminology cleanse (semantics unchanged)**
  - "autopilot runs" → "loop-rail runs" / "headless runs" throughout.
  - `GoalEngine.answer_clarification` → `ContextEngine.answer_clarification`.
  - RFC-622 `Depends on`: RFC-222 → RFC-231 (with revision note).
  - RFC-623 §7: RFC-222 reference → RFC-231 (with note about archival).

- **RFC-900 — deprecation list updated**
  - Added all 6 newly-archived RFCs to the archived table with `Superseded By`
    and archive reasons.

- **rfc-index.md — refreshed**
  - Total: 78 active + 15 archived (was 84 + 9).
  - All 6 archived RFCs marked `⚠️ ARCHIVED` and linked to archive paths.
  - RFC-231 / RFC-622 / RFC-623 / RFC-634 / RFC-635 catalog entries show the
    2026-10-07 update note.
  - Top-of-file cleansing notice with link to IG-779.

### 2026-08-20

- **RFC-905 - StrangeLoop Eval Thread**
  - Status: Draft
  - Kind: Architecture Design
  - Coverage as engine-injected `kind=eval` StepNode: fresh readonly
    CoreAgent thread plus `decompose_task`; structured `StepCloseReport`
    early-exit (no keyword heuristics)
  - Supersedes RFC-904 §ROOT_EVAL assess-only / MUST NOT `decompose_task`
    and GapResult new-root continuation
  - Companion header updates: RFC-904, RFC-213; `rfc-index.md`,
    `rfc-namings.md`

### 2026-08-19 (consistency refinement)

- **specs-refine** — comprehensive consistency pass across all 83 active RFCs:
  - **Status field normalization (25 RFCs)**: Removed verbose implementation
    notes from `**Status**:` fields, normalizing to lifecycle values defined in
    `docs/rfc-methodology-guide.md` (Draft, Proposed, Accepted, Implemented,
    Implemented (partial), Implemented (Partially Superseded)). Affected:
    RFC-100, RFC-105, RFC-217, RFC-221, RFC-223, RFC-225, RFC-226, RFC-227,
    RFC-228, RFC-229, RFC-412, RFC-413, RFC-452, RFC-502, RFC-614, RFC-618,
    RFC-619, RFC-620, RFC-621, RFC-624, RFC-626, RFC-627, RFC-628, RFC-632,
    RFC-901.
  - **Missing `Authors` field (41 RFCs)**: Added `**Authors**: Soothe Team`
    to all RFCs lacking the field.
  - **Missing `Updated` field (27 RFCs)**: Added `**Updated**: <created_date>`
    using the creation date as fallback.
  - **Missing `Kind` field (RFC-001)**: Added `**Kind**: Architecture Design`.
  - **Broken dependencies fixed**:
    - RFC-618: Moved archived RFC-613 from `Depends on` to `Related`.
    - RFC-633: Moved IG-656 from `Depends on` to `Related`.
  - **Index summary tables updated**: Status and Kind counts corrected in
    `rfc-index.md` to reflect normalized values.
  - No circular dependencies found. Cross-references to archived RFCs
    (RFC-200, RFC-203, RFC-216, RFC-300, RFC-411, RFC-505, RFC-605, RFC-613,
    RFC-700) are expected historical references, not errors.

### 2026-08-19

- **RFC-904 - Sloop Recursive Step Decomposition**
  - Status: Proposed
  - Kind: Architecture Design
  - Revises: RFC-220 plan/eval spine; RFC-201 upfront plan waves; RFC-213
    assess+generate; RFC-624 StepDAG; RFC-630 Pass 2 (pass1 retained)
  - Design draft: `docs/archive/drafts/2026-08-19-sloop-recursive-decomposition-design.md`
  - Companion header updates: RFC-201, RFC-213, RFC-220, RFC-624, RFC-630,
    RFC-903
  - Design draft moved to `docs/archive/drafts/` after formalization
  - Related RFCs remain **active (partially superseded)** — not archived
    (RFC-900: only fully Deprecated RFCs archive after 90 days)

### 2026-08-18

- **RFC-903 - Sloop Graph Topology and Node Lifecycle**
  - Status: Proposed
  - Kind: Architecture Design
  - Revises: RFC-220 §Loop Graph Topology, §State and Schemas
  - Introduces 5-method `LoopNode` lifecycle (`pre`/`project`/`prompt`/
    `process`/`post`) and typed `RouteDecision`; folds `validate_plan` into
    `commit_plan` and `begin_iteration` into `check_limits` (14→12 nodes,
    11→8 routers). Wire-stable phases preserved.
  - Implementation guide: `.platonic/impl/IG-sloop-generalized-node-topology.md`

### 2026-08-14

- **RFC Methodology Guide** published at `docs/rfc-methodology-guide.md`.
  Synthesizes methodology from RFC-900, the RFC template, `rfc-namings.md`,
  `rfc-index.md`, and IG-744 into a single reusable playbook. Covers lifecycle,
  authoring, kinds, number segments, terminology, index hygiene, dependency
  tracking, deprecation/archival, path-restructure drift, gap inventory, gap
  triage scoring, and series consolidation triggers.

### 2026-08-08

- **RFC-231 §8–§9** revised: streaming slice catalog (no wave/stage CE
  barrier); spawn-ready makers as slice deps; host worktree merge into
  `job/<id>`; per-maker review/QA replaces batch integrate. IG-732 (Draft).
- **RFC-232** amended: optional per-slice `depends_on`; catalog SoT;
  `max_slices` preferred over nested wave rounds.
- **RFC-230** §8: `slices_ready_to_spawn`; deprecate `ready_for_next_wave`
  as spawn barrier.
- **RFC-231 §10**: catalog selection cascade adds structured light-LLM
  auto-pick when submit omits `rail_id` (confidence / abstain / fallback).
  IG-728.
- **RFC-228** `job_create`: optional `rail_id`; processing steps reference
  RFC-231 §10 resolution before rail bind / `job_start`.

### 2026-08-07

- **RFC-232** drafted: Flat WavePlan Wire Ingest (semi-structured markdown+JSON
  allowed; canonical plan is flat leaf `wave_slices` / `slices` only; nested
  waves/slices rejected with no clever-flatten; SoT remains `RailJobState`;
  amends RFC-231 §9).
- **RFC-231** drafted: LoopRail and Rail Exec (composable verb bodies).
  Normative Autopilot workflow patterns; Rail Exec (L0 CE primitives / L1
  catalog recipes / L2 flow) so custom rails match builtin power via YAML
  `verbs:` without `rail_id` forks.

### 2026-08-05

- **RFC-230** drafted: Job Maturity Assessment for Autopilot Rails (host
  assessor, `acceptance_met`, production `dag_idle`, rail-exclusive spawn).
  IG-692. RFC-228 `verification_rules` lifecycle points at RFC-230.

### 2026-07-27

- **RFC-413** Phase 4 complete (IG-655): append-oriented DisplayCardStore
  ledger, live `soothe.card.*` via `event`/`custom`, TUI prefers daemon
  projection for structural cards; inline tool rows remain live-only.

## Chronological Timeline

### Major Changes - 2026-08-08

**RFC-231 §8–§9 / RFC-232 / RFC-230**: Streaming Slice DAG + Host Worktrees

- Wave/stage is not a CE execution boundary; Autopilot grows the DAG via
  spawn-ready + optional WavePlan `depends_on`
- Host merge makers → `job/<id>`; land on main only at job complete
- Per-maker review/QA; batch `spawn_integrate` deprecated for greenfield merge

**RFC-231 §10 / RFC-228**: LLM LoopRail Auto-Pick

- Submit without `rail_id`: structured LLM over merged catalog → confidence
  gate → `.rail-default` / config / no rail
- Prompt: stable system + dynamic candidate cards (external rails first-class)
- **IG-728** implements; `job_create` documents optional `rail_id`

### Major Changes - 2026-08-07

**RFC-232**: Flat WavePlan Wire Ingest (Semi-Structured, No Nesting)

- Completion wire MAY be markdown + flat JSON; SoT remains `RailJobState.wave_slices`
- Nested waves/slices forbidden (reject, do not flatten)
- Architecture gate send-backs must include validation/nesting detail
- Amends RFC-231 §9 fan-out contract

**RFC-231**: LoopRail and Rail Exec (Composable Verb Bodies)

- Normative LoopRail: event → guard → catalog verb → CE DAG
- Rail Exec: verb bodies as L0 primitive sequences and/or NL briefs/intent
- Migration phases M1–M4 (recipe extract → overrides → multi-step → intent expand)
- §9 later amended by RFC-232 (flat WavePlan wire)

### Major Changes - 2026-08-05

**RFC-230**: Job Maturity Assessment for Autopilot Rails

- Host-side `JobMaturityAssessor` (Autopilot + CE) latches `acceptance_met`
- Production `dag_idle` for rail job completion; verifier must not spawn on
  rail-bound jobs; IG-692

**RFC-204 amendment + IG-693**: Rail-bound consensus send-back exhaustion

- Send-back budget is **per subgoal**, not the job root
- Rail-bound subgoals: exhaustion → **`failed`** + LoopRail `goal_failed`
  (not silent suspend); greenfield recovers via `retry_maker`
- Autopilot must not hard-accept via git/pytest for rail jobs

---

### Major Changes - 2026-07-24

**SQLite process-scoped Runtime + layout hard cut** (RFC-801 / RFC-802 / RFC-803)

- `SqliteStoreRuntime` / `SqliteRuntimeRegistry`: one Runtime per DB file; leased readers; `BEGIN IMMEDIATE` writes; uniform WAL + busy_timeout
- All SQLite purpose files under `$SOOTHE_DATA_DIR/databases/{purpose}.db` (`checkpoints`, `context`, `display`, `cron`, `identity`, `metadata`, `persist`, `vectors`, optional `memory`)
- Hard cut: no migration or legacy path shims
- RFC-803: SQLite checkpoint flush is process-scoped (parity with Postgres `LoopPersistenceWriter`)

---

### Major Changes - 2026-07-19

**Unified persistence backend** (AGENTS.md §10)

- `persistence.default_backend` is one mode for the whole process (postgresql XOR sqlite); mixing is forbidden
- Display cards, cron jobs, and identity follow the same backend
- Durability overrides that disagree with `default_backend` raise at daemon configure time

**RFC-413 amendment**: Display card ledger follows `persistence.default_backend`

- PostgreSQL → `soothe_metadata` (same tables as SQLite `display.db`)
- SQLite `display.db` remains the default for local/sqlite backends

---

### Major Changes - 2026-06-30

**RFC-629**: Client Library — Core Upgrade and Appkit Architecture (Go + TypeScript)

- Cross-language client architecture: Layer 0 (core `Client` transport/lifecycle), Layer 1 (`appkit`: `ConnectionPool`/`QueryGate`/`TurnRunner`/`EventClassifier`/`SSEBroadcaster`/`LoopSessionStore`), Layer 2 (product code)
- Layer 0 folds drop detection, `Reconnect`/`ReattachAndProbe`, readiness retry, and concurrent `(type, id)` multiplexing into core `Client`
- Layer 1 extracts reusable mechanics (pool, single-flight query gate, timeout turn loop, event→deliverable classification, SSE fan-out, persistence seam)
- Language-specific adaptations (Go channels/`context.Context` vs TypeScript `EventEmitter`/`AsyncGenerator`/`AbortSignal`); contract identical across both
- Extends RFC-450, RFC-610; implemented by IG-527 (Go), IG-528 (TypeScript)

**RFC-630**: Start-Phase LLM Intake and Branch Routing

- Replaces `IntentClassifier` + `_is_likely_agentic` heuristic bypass with a single 4-class intake LLM (`quiz | trivial | simple | complex`)
- Intake LLM runs `asyncio.gather`-ed with pre-graph IO cluster (checkpoint load, ContextEngine load, file reads, git status) so the round-trip is hidden
- `route_by_intent` edge: `quiz`→END, fresh `trivial`→synthetic 1-step plan, fresh `simple`→lightweight `plan_generate`, continuation `trivial/simple`→`plan_assess` discriminator, `complex`→full spine
- Continuation is structural (checkpoint), not an LLM label; clarification is emergent from the planner
- Feature flag `config.agent.loop.intake.branch_routing.enabled` (default `false`)
- Extends RFC-225, RFC-220; supersedes IG-518 heuristic-bypass path

---

### Major Changes - 2026-06-26

**RFC-628**: Cognition Step Card Display — canonical TUI step card spec

- Extracted `cognition_step_activity.py` (classification, activity tree, status lines)
- Unified `_sync_step_card_surface()` refresh pipeline
- Footer/branch Running lines show total tool counts (main + subgraph + orphan)
- Removed obsolete auto-collapse; manual click-to-collapse retained
- Extends RFC-500 § Event Rendering, RFC-501 § 7.3

---

### Major Changes - 2026-06-19

**RFC-900 Implementation**: Formalized deprecation and reclassification scheme

1. **Archived RFCs** (6):
   - RFC-200: Autonomous Goal Management Loop → Superseded by RFC-222, RFC-625
   - RFC-203: StrangeLoop State & Memory Architecture → Superseded by RFC-626
   - RFC-216: StrangeLoop Multi-Thread Infinite Lifecycle → Superseded by RFC-207
   - RFC-300: Context and Memory Architecture Design → Superseded by RFC-302, RFC-303
   - RFC-411: Event Stream Replay & History Reconstruction → Superseded by RFC-413
   - RFC-605: Explore Subagent and Parallel Spawning → Superseded by RFC-613

2. **Series Reclassification** (per RFC-900 series semantics):
   - **3xx Protocol Specifications**: RFC-302, RFC-303, RFC-304, RFC-305, RFC-306 (moved from 4xx)
   - **8xx Persistence & Backends**: RFC-801 (moved from 6xx)
   - **9xx Security & Policy**: RFC-901 (moved from 6xx)

3. **Process Documentation**:
   - Added RFC-900: Deprecation and Reclassification Scheme
   - Updated ../archive/specs/README.md with archival policy
   - Established 90-day deprecation → archival timeline

---

### 2026-06

- **2026-06-30**: RFC-630 - Start-Phase LLM Intake and Branch Routing
- **2026-06-30**: RFC-629 - Client Library Core Upgrade and Appkit Architecture (Go + TypeScript)
- **2026-06-26**: RFC-628 - Cognition Step Card Display
  - Status: Implemented
  - Kind: Implementation Interface Design
  - Depends on: RFC-500, RFC-501, RFC-607
  - Extends: RFC-500 (step card rendering), RFC-501 (TUI step card body)
  - Implemented by: IG-512, IG-513, IG-514, IG-515

- **2026-06-25**: RFC-307 - IdentityProtocol: AKSK Authentication & JWT Token Management
  - Status: Draft
  - Kind: Architecture Design
  - Dependencies: RFC-000, RFC-001, RFC-305
  - Authors: Platonic brainstorming session

- **2026-06-19**: RFC-200 - Autonomous Goal Management Loop
  - Status: Archived
  - Kind: Architecture Design
  - Superseded By: RFC-222, RFC-625
  - Archive Reason: Control flow replaced by autopilot push model, GoalEngine deleted

- **2026-06-19**: RFC-203 - StrangeLoop State & Memory Architecture
  - Status: Archived
  - Kind: Architecture Design / Impl Interface
  - Superseded By: RFC-626
  - Archive Reason: LoopState eliminated, consolidated into ExecutionState

- **2026-06-19**: RFC-300 - Context and Memory Architecture Design
  - Status: Archived
  - Kind: Architecture Design
  - Superseded By: RFC-302, RFC-303
  - Archive Reason: Combined spec split into separate ContextProtocol and MemoryProtocol specs

- **2026-06-19**: RFC-411 - Event Stream Replay & History Reconstruction
  - Status: Archived
  - Kind: Architecture Design
  - Superseded By: RFC-413
  - Archive Reason: Event stream replay replaced by server-owned display card ledger

- **2026-06-19**: RFC-605 - Explore Subagent and Parallel Spawning
  - Status: Archived
  - Kind: Architecture Design
  - Superseded By: RFC-613
  - Archive Reason: Fixed wave-based search replaced by LLM-orchestrated iterative search

- **2026-06-19**: RFC-216 - StrangeLoop Multi-Thread Infinite Lifecycle
  - Status: Archived
  - Kind: Architecture Design
  - Superseded By: RFC-207
  - Archive Reason: Thread lifecycle and automatic switching incorporated into RFC-207

- **2026-06-19**: RFC-900 - RFC Deprecation List and Number Segment Reclassification Scheme
  - Status: Proposed
  - Kind: Process Specification
  - Authors: Soothe Team

- **2026-06-19**: Series Reclassification
  - RFC-302, RFC-303, RFC-304, RFC-305, RFC-306: Reclassified from 4xx to 3xx (Protocol Specifications)
  - RFC-801: Reclassified from 6xx to 8xx (Persistence & Backends)
  - RFC-901: Reclassified from 6xx to 9xx (Security & Policy)

- **2026-06-16**: RFC-626 - Entity Model and State Management Consolidation
  - Status: Draft
  - Kind: Architecture Design
  - Authors: Soothe Team

- **2026-06-15**: RFC-625 - AutopilotMonitor as ContextEngine Monitor Submodule
  - Status: Implemented
  - Kind: Architecture Design
  - Authors: Soothe Team

- **2026-06-12**: RFC-624 - Context Engine — Unified Context Management
  - Status: Draft
  - Kind: Architecture Design
  - Authors: Soothe Team

- **2026-06-04**: RFC-803 - StrangeLoop Checkpoint Backend Architecture
  - Status: Draft
  - Kind: Architecture Design

- **2026-06-04**: RFC-228 - Autopilot Job IPC Commands for Desktop Integration
  - Status: Proposed
  - Kind: Protocol Specification

- **2026-06-04**: RFC-413 - Server-Owned Display Card Ledger
  - Status: Draft
  - Kind: Architecture Design
  - Authors: xiaming (with Claude)

- **2026-06-04**: RFC-505 - Soothe Desktop Client Architecture
  - Status: Archived (2026-08-06 — desktop submodule removed; see `docs/archive/notes/2026-08-06-desktop-app-removed.md`)
  - Kind: Architecture Design

- **2026-06-04**: RFC-700 - Desktop App Product Redesign
  - Status: Archived (2026-08-06 — desktop submodule removed)
  - Kind: Product Specification

- **2026-06-04**: RFC-413 supersedes RFC-411

- **2026-06-03**: RFC-623 - Veritas Auto-Mode Robustness
  - Status: Draft
  - Kind: Implementation Interface Design
  - Authors: Soothe Team

- **2026-06-02**: RFC-621 - Workspace Host Convention: Path Mapping for Containerized Daemon
  - Status: Draft
  - Kind: Architecture Design
  - Authors: Platonic Coding Workflow

- **2026-06-02**: RFC-622 - CoreAgent Clarification Relay
  - Status: Draft
  - Kind: Architecture Design
  - Authors: Soothe Team

- **2026-06-01**: RFC-227 - Plan-Assess Prior-Progress Digest
  - Status: Draft
  - Kind: Architecture Design
  - Authors: xiaming

### 2026-05

- **2026-05-29**: RFC-105 - Progressive Skill Loading
  - Status: Draft
  - Kind: Implementation Interface Design
  - Authors: Platonic brainstorming session

- **2026-05-29**: RFC-225 - Loop Continuity and Goal Record Enrichment
  - Status: Draft
  - Kind: Architecture Design
  - Authors: xiaming

- **2026-05-29**: RFC-226 - Continuation-Aware plan_assess and Post-Execute Fast Exit
  - Status: Draft
  - Kind: Architecture Design
  - Authors: xiaming

- **2026-05-29**: RFC-412 - MCP Management
  - Status: Draft
  - Kind: Implementation Interface Design
  - Authors: Platonic brainstorming session

- **2026-05-29**: RFC-620 - Unified Channel Architecture for Extensible Communication Endpoints
  - Status: Draft
  - Kind: Architecture Design

- **2026-05-28**: RFC-200 - Autonomous Goal Management Loop
  - Status: Implemented → Archived (2026-06-19)
  - Kind: Architecture Design
  - Note: Superseded by RFC-222 (control flow) and RFC-625 (GoalEngine deletion)

- **2026-05-28**: RFC-204 - Autopilot Mode (Layer 3 Extension)
  - Status: Implemented
  - Kind: Architecture Design

- **2026-05-27**: RFC-222 - Autopilot and Goal Engine Architecture (Daemon-Owned)
  - Status: Draft
  - Kind: Architecture Design

- **2026-05-27**: RFC-223 - Thread Inheritance with LangGraph Checkpoint Forking
  - Status: Draft
  - Kind: Architecture Design

- **2026-05-27**: RFC-224 - Automatic Context Window Management
  - Status: Draft
  - Kind: Architecture Design

- **2026-05-26**: RFC-000 - System Conceptual Design
  - Status: Implemented
  - Kind: Conceptual Design

- **2026-05-26**: RFC-100 - CoreAgent Runtime Architecture
  - Status: Draft
  - Kind: Architecture Design

- **2026-07-07**: RFC-619 revised — Deep Research Subagent (`deep_research` web-only + `academic_research`; adaptive report)
  - Status: Accepted (revised)
  - Kind: Architecture Design

- **2026-05-21**: RFC-619 - Deep Research Subagent (superseded by 2026-07-07 revision)
  - Status: Accepted
  - Kind: Architecture Design
  - Authors: Soothe Team

- **2026-05-21**: RFC-619 supersedes RFC-601

- **2026-05-13**: RFC-214 - Volatility-Tiered Prompt Architecture & Unified Message Ledger
  - Status: Draft
  - Kind: Architecture Design

- **2026-05-11**: RFC-618 - Plan Subagent — Structured Planning with Explore Delegation
  - Status: Draft
  - Kind: Architecture Design
  - Authors: Soothe Team

- **2026-05-09**: RFC-221 - LoopRunnerProtocol: Unified Subprocess-Isolated Agent Loop Execution
  - Status: Draft
  - Kind: Architecture Design

- **2026-05-05**: RFC-213 - StrangeLoop Reasoning Quality & Robustness
  - Status: Draft
  - Kind: Architecture Design
  - Authors: Claude Code

- **2026-05-05**: RFC-220 - LangGraph Agent Loop Orchestrator
  - Status: Draft
  - Kind: Architecture Design

- **2026-05-05**: RFC-604 - Plan Phase Robustness (Three-Layer Defense)
  - Status: Implemented
  - Kind: Architecture Design
  - Authors: Claude Sonnet 4.6

- **2026-05-05**: RFC-220 supersedes RFC-201

- **2026-05-04**: RFC-603 - Reasoning Quality & Progressive Actions
  - Status: Draft
  - Kind: Feature Enhancement
  - Authors: Claude Code

- **2026-05-01**: RFC-403 - Unified Event Naming Semantics
  - Status: Draft
  - Kind: Implementation Interface Design
  - Authors: Platonic Brainstorming Session

- **2026-05-01**: RFC-501 - Display & Verbosity
  - Status: Draft
  - Kind: Implementation Interface Design
  - Authors: Soothe Team

- **2026-05-01**: RFC-613 - Explore Agent — LLM-Orchestrated Iterative Search
  - Status: Draft
  - Kind: Architecture Design
  - Authors: Platonic Coding Workflow

- **2026-05-01**: RFC-501 supersedes RFC-0020

- **2026-05-01**: RFC-501 supersedes RFC-0024

- **2026-05-01**: RFC-613 supersedes RFC-605

### 2026-04

- **2026-04-30**: RFC-901 - OperationSecurityProtocol: Unified Workspace and Tool Operation Security
  - Status: Draft
  - Kind: Architecture Design
  - Note: Reclassified from 6xx to 9xx per RFC-900

- **2026-04-29**: RFC-201 - StrangeLoop Plan-Execute Loop Architecture (Consolidated Layer 2)
  - Status: Implemented
  - Kind: Architecture Design

- **2026-04-29**: RFC-401 - Event Processing & Filtering
  - Status: Implemented
  - Kind: Implementation Interface Design
  - Authors: Soothe Team

- **2026-04-29**: RFC-500 - CLI TUI Architecture Design
  - Status: Implemented
  - Kind: Architecture Design

- **2026-04-29**: RFC-401 supersedes RFC-0015

- **2026-04-29**: RFC-401 supersedes RFC-0019

- **2026-04-29**: RFC-401 supersedes RFC-0022

- **2026-04-28**: RFC-219 - Goal Completion Module Architecture
  - Status: Implemented
  - Kind: Architecture Design

- **2026-04-28**: RFC-616 - Scenario-Driven Goal Completion Synthesis
  - Status: Draft
  - Kind: Architecture Design

- **2026-04-27**: RFC-614 - Unified Daemon → Client Streaming Messaging Framework
  - Status: Draft
  - Kind: Architecture Design
  - Authors: Soothe Team

- **2026-04-22**: RFC-218 - StrangeLoop Checkpoint Tree Architecture
  - Status: Draft
  - Kind: Architecture Design

- **2026-04-22**: RFC-411 - Event Stream Replay & History Reconstruction
  - Status: Deprecated → Archived (2026-06-19)
  - Kind: Architecture Design
  - Superseded by: RFC-413 (Server-Owned Display Card Ledger)

- **2026-04-22**: RFC-503 - Loop-First User Experience Architecture
  - Status: Draft
  - Kind: Architecture Design

- **2026-04-22**: RFC-504 - Loop Management CLI Commands
  - Status: Draft
  - Kind: Implementation Interface Design

- **2026-04-22**: RFC-802 - Persistence Architecture Refactor
  - Status: Draft
  - Kind: Architecture Design
  - Authors: Platonic Coding Workflow

- **2026-04-17**: RFC-001 - Architecture Design for Core Protocol Modules
  - Status: Implemented

- **2026-04-17**: RFC-203 - StrangeLoop State & Memory Architecture
  - Status: Draft → Archived (2026-06-19)
  - Kind: Architecture Design / Impl Interface
  - Superseded by: RFC-626

- **2026-04-17**: RFC-207 - StrangeLoop Thread Management & Goal Context
  - Status: Draft
  - Kind: Architecture Design

- **2026-04-17**: RFC-217 - Goal Context Management for StrangeLoop
  - Status: Draft
  - Kind: Architecture Design

- **2026-04-17**: RFC-302 - ContextProtocol: Unbounded Knowledge & Goal-Centric Retrieval
  - Status: Implemented (partial)
  - Kind: Architecture Design
  - Note: Reclassified from 4xx to 3xx per RFC-900; implemented 2026-08-17 (HMX-05) — ContextProtocol/ContextRetrievalModule/KeywordContext in soothe.context.retrieval

- **2026-04-17**: RFC-303 - MemoryProtocol: Cross-Thread Memory & Context Separation
  - Status: Draft
  - Kind: Architecture Design
  - Note: Reclassified from 4xx to 3xx per RFC-900

- **2026-04-17**: RFC-304 - PlannerProtocol: Plan Creation & Two-Phase Implementation Pattern
  - Status: Draft
  - Kind: Architecture Design
  - Note: Reclassified from 4xx to 3xx per RFC-900

- **2026-04-17**: RFC-305 - PolicyProtocol: Permission Checking & Scope Matching
  - Status: Draft
  - Kind: Architecture Design
  - Note: Reclassified from 4xx to 3xx per RFC-900

- **2026-04-17**: RFC-306 - DurabilityProtocol: Thread Lifecycle & Metadata Management
  - Status: Draft
  - Kind: Architecture Design
  - Note: Reclassified from 4xx to 3xx per RFC-900

- **2026-04-17**: RFC-610 - SDK Module Structure Refactoring
  - Status: Draft
  - Kind: Architecture Design

- **2026-04-16**: RFC-216 - StrangeLoop Multi-Thread Infinite Lifecycle with Automatic Thread Switching
  - Status: Draft
  - Kind: Architecture Design
  - Note: Superseded by RFC-207 on 2026-06-19

- **2026-04-16**: RFC-454 - Slash Command Architecture
  - Status: Draft
  - Kind: Architecture Design

- **2026-04-14**: RFC-450 - Unified Daemon Communication Protocol for WebSocket IPC
  - Status: Implemented
  - Kind: Architecture Design

- **2026-04-14**: RFC-607 - Progressive Display Refinements Post-Migration
  - Status: Draft
  - Kind: Implementation Interface Design
  - Authors: Claude Code, Xiaming Chen

- **2026-04-13**: RFC-605 - Explore Subagent and Parallel Spawning
  - Status: Superseded → Archived (2026-06-19)
  - Kind: Architecture Design
  - Superseded by: RFC-613

- **2026-04-13**: RFC-606 - DeepAgents CLI TUI Migration
  - Status: Draft
  - Kind: Architecture Design + Implementation Interface Design

- **2026-04-10**: RFC-211 - Layer 2 Tool Result Optimization
  - Status: Draft
  - Kind: Architecture Design

- **2026-04-08**: RFC-206 - Hierarchical Prompt Architecture with System/User Separation
  - Status: Draft
  - Kind: Architecture Design

- **2026-04-05**: RFC-601 - Built-in Plugin Agents
  - Status: Implemented
  - Kind: Architecture Design
  - Authors: Soothe Team

- **2026-04-05**: RFC-601 supersedes RFC-0004

- **2026-04-05**: RFC-601 supersedes RFC-0005

- **2026-04-05**: RFC-601 supersedes RFC-0021

- **2026-04-04**: RFC-801 - SQLite Backend for Persistence, Durability, and Vector Store
  - Status: Draft
  - Kind: Architecture Design + Implementation Interface Design
  - Note: Reclassified from 6xx to 8xx per RFC-900

- **2026-04-02**: RFC-502 - Unified Presentation Engine
  - Status: Implemented (partial)
  - Kind: Implementation Interface Design
  - Authors: Soothe Team

### 2026-03

- **2026-03-31**: RFC-101 - Tool Interface & Event Naming
  - Status: Implemented
  - Kind: Implementation Interface Design
  - Authors: Xiaming Chen

- **2026-03-31**: RFC-103 - Thread-Aware Workspace
  - Status: Draft
  - Kind: Implementation Interface Design

- **2026-03-31**: RFC-104 - Dynamic System Context Injection
  - Status: Implemented
  - Kind: Implementation Interface Design

- **2026-03-31**: RFC-301 - Protocol Registry
  - Status: Implemented
  - Kind: Implementation Interface Design
  - Authors: Xiaming Chen

- **2026-03-31**: RFC-101 supersedes RFC-0016

- **2026-03-31**: RFC-101 supersedes RFC-0025

- **2026-03-27**: RFC-300 - Context and Memory Architecture Design
  - Status: Superseded → Archived (2026-06-19)
  - Superseded by: RFC-302, RFC-303

- **2026-03-27**: RFC-600 - Plugin Extension Specification
  - Status: Implemented
  - Kind: Architecture Design

- **2026-03-22**: RFC-452 - Unified Thread Management Architecture
  - Status: Draft
  - Kind: Architecture Design

- **2026-03-18**: RFC-102 - Secure Filesystem Path Handling and Security Policy
  - Status: Implemented
  - Kind: Implementation Interface Design

## Supersede Relationships

This section tracks which RFCs supersede older ones.

| RFC | Supersedes |
|-----|------------|
| RFC-101 | RFC-0016, RFC-0025 |
| RFC-220 | RFC-201 |
| RFC-401 | RFC-0015, RFC-0019, RFC-0022 |
| RFC-413 | RFC-411 |
| RFC-501 | RFC-0020, RFC-0024 |
| RFC-601 | RFC-0004, RFC-0005, RFC-0021 |
| RFC-613 | RFC-605 |
| RFC-619 | RFC-601 |
| RFC-622 |  |

## RFC Lifecycle Milestones

### Implemented RFCs

- **2026-05-28**: RFC-200 implemented
- **2026-05-28**: RFC-204 implemented
- **2026-05-26**: RFC-000 implemented
- **2026-05-05**: RFC-604 implemented
- **2026-04-29**: RFC-201 implemented
- **2026-04-29**: RFC-401 implemented
- **2026-04-29**: RFC-500 implemented
- **2026-04-28**: RFC-219 implemented
- **2026-04-17**: RFC-001 implemented
- **2026-04-14**: RFC-450 implemented
- **2026-04-05**: RFC-601 implemented
- **2026-03-31**: RFC-101 implemented
- **2026-03-31**: RFC-104 implemented
- **2026-03-31**: RFC-301 implemented
- **2026-03-27**: RFC-600 implemented
- **2026-03-18**: RFC-102 implemented

### Deprecated/Superseded RFCs

- **2026-04-22**: RFC-411 - Deprecated. Superseded by RFC-413.
- **2026-04-13**: RFC-605 - Superseded
- **2026-03-27**: RFC-300 - Superseded

## RFC Numbering Series

RFCs are organized into numbered series by category:

### 0xx - Foundation (System Design)

- RFC-000: System Conceptual Design
- RFC-001: Architecture Design for Core Protocol Modules

### 1xx - Core Agent (Runtime)

- RFC-100: CoreAgent Runtime Architecture
- RFC-101: Tool Interface & Event Naming
- RFC-102: Secure Filesystem Path Handling and Security Policy
- RFC-103: Thread-Aware Workspace
- RFC-104: Dynamic System Context Injection
- RFC-105: Progressive Skill Loading

### 2xx - StrangeLoop & Cognition

- RFC-200: Autonomous Goal Management Loop *(archived 2026-06-16)*
- RFC-201: StrangeLoop Plan-Execute Loop Architecture
- RFC-203: StrangeLoop State & Memory Architecture *(archived 2026-06-16)*
- RFC-204: Autopilot Mode
- RFC-206: Hierarchical Prompt Architecture
- RFC-207: StrangeLoop Thread Lifecycle & Goal Context Management
- RFC-211: Layer 2 Tool Result Optimization
- RFC-213: StrangeLoop Reasoning Quality & Robustness
- RFC-214: Volatility-Tiered Prompt Architecture & Unified Message Ledger
- RFC-216: StrangeLoop Multi-Thread Infinite Lifecycle *(archived)*
- RFC-217: Goal Context Management for StrangeLoop
- RFC-218: StrangeLoop Checkpoint Tree Architecture
- RFC-219: Goal Completion Module Architecture
- RFC-220: LangGraph Agent Loop Orchestrator
- RFC-221: Loop Runner Protocol and Subprocess Isolation
- RFC-222: Autopilot Daemon Architecture
- RFC-223: Thread Inheritance with LangGraph Checkpoint Forking
- RFC-224: Automatic Context Window Management
- RFC-225: Loop Continuity and Goal Record Enrichment
- RFC-226: Continuation-Aware plan_assess and Post-Execute Fast Exit
- RFC-227: Plan-Assess Prior-Progress Digest
- RFC-228: Autopilot Job IPC Commands
- RFC-229: Cron Service for Autopilot
- RFC-230: Job Maturity Assessment for Autopilot Rails
- RFC-231: LoopRail and Rail Exec (Composable Verb Bodies)
- RFC-232: Flat WavePlan Wire Ingest (Semi-Structured, No Nesting)

### 3xx - Protocols

- RFC-300: Context and Memory Architecture Design *(archived 2026-06-16)*
- RFC-301: Protocol Registry
- RFC-302: ContextProtocol Architecture
- RFC-303: MemoryProtocol Architecture
- RFC-304: PlannerProtocol Architecture
- RFC-305: PolicyProtocol Architecture
- RFC-306: DurabilityProtocol Architecture
- RFC-307: IdentityProtocol Architecture

### 4xx - Daemon & Transport

- RFC-401: Event Processing & Filtering
- RFC-403: Unified Event Naming Semantics
- RFC-411: Event Stream Replay & History Reconstruction *(archived 2026-06-16)*
- RFC-412: MCP Management
- RFC-413: Server-Owned Display Card Ledger
- RFC-450: Unified Daemon Communication Protocol
- RFC-452: Unified Thread Management Architecture
- RFC-454: Slash Command Architecture

### 5xx - CLI & TUI

- RFC-500: CLI TUI Architecture Design
- RFC-501: Display & Verbosity
- RFC-502: Unified Presentation Engine
- RFC-503: Loop-First User Experience Architecture
- RFC-504: Loop Management CLI Commands
- RFC-505: Soothe Desktop Client Architecture *(archived)*

### 6xx - Plugin System & Extensions

- RFC-600: Plugin Extension Specification
- RFC-601: Built-in Plugin Agents
- RFC-603: Reasoning Quality & Progressive Actions
- RFC-604: Plan Phase Robustness (Three-Layer Defense)
- RFC-605: Explore Subagent and Parallel Spawning *(archived 2026-06-16)*
- RFC-606: DeepAgents CLI TUI Migration Specification
- RFC-607: Progressive Display Refinements Post-Migration
- RFC-610: SDK Module Structure Refactoring
- RFC-613: Explore Agent — LLM-Orchestrated Iterative Search *(archived)*
- RFC-614: Unified Daemon → Client Streaming Messaging Framework
- RFC-616: Scenario-Driven Goal Completion Synthesis
- RFC-618: Plan Subagent — Structured Planning with Explore Delegation
- RFC-619: Deep Research Subagent
- RFC-620: Unified Channel Architecture
- RFC-621: Workspace Host Convention for Container Deployments
- RFC-622: CoreAgent Clarification Relay
- RFC-623: Veritas Auto-Mode Robustness
- RFC-624: Context Engine
- RFC-625: AutopilotMonitor and ContextEngine Unification
- RFC-626: Entity Model and State Management Consolidation
- RFC-627: Unified LLM Utilities Module
- RFC-628: Cognition Step Card & SubAgent Card Display
- RFC-629: Client Library — Core Upgrade and Appkit Architecture
- RFC-630: Start-Phase LLM Intake and Branch Routing
- RFC-631: Goal-Bound Display Snapshots
- RFC-632: Loop-Scoped Router Profile Override
- RFC-633: Planner Plan Artifact and Human Review

### 7xx - Product & Applications

- RFC-700: Desktop App Product Redesign *(archived)*

### 8xx - Persistence

- RFC-801: SQLite Backend Specification
- RFC-802: Persistence Architecture Refactor
- RFC-803: StrangeLoop Checkpoint Backend Architecture

### 9xx - Process / Deprecation / Sloop

- RFC-900: RFC Deprecation List and Number Segment Reclassification Scheme
- RFC-901: OperationSecurityProtocol for Workspace and Tool Execution
- RFC-902: Same-File Edit Concurrency and Optimization
- RFC-903: Sloop Graph Topology and Node Lifecycle
- RFC-904: Sloop Recursive Step Decomposition
- RFC-905: StrangeLoop Eval Thread

---

This history is auto-generated from RFC metadata. To update:
```bash
python scripts/generate_rfc_history.py
```
### 2026-10-21 - Namespace Partition

**Namespaces created**: coreagent (CORE), loop (LOOP), protocol (PROT), daemon (DAEM), client (CLNT), plugin (PLUG), sdk (SDK), persist (PERS), sloop (SLP)
**Cross-reference rewrite**: 81 link paths + 1777 bare ID tokens updated (phase 1)

| Old ID | New ID |
|--------|--------|
| IG-751 | IG-SLP-001 |
| IG-752 | IG-SLP-002 |
| IG-753 | IG-SLP-003 |
| IG-754 | IG-CORE-001 |
| IG-755 | IG-CORE-002 |
| IG-756 | IG-LOOP-001 |
| IG-757 | IG-SLP-005 |
| IG-758 | IG-LOOP-002 |
| IG-759 | IG-CLNT-001 |
| IG-760 | IG-LOOP-003 |
| IG-761 | IG-LOOP-004 |
| IG-762 | IG-LOOP-005 |
| IG-763 | IG-LOOP-006 |
| IG-764 | IG-CORE-003 |
| IG-765 | IG-LOOP-007 |
| IG-766 | IG-CLNT-002 |
| IG-767 | IG-CLNT-003 |
| IG-768 | IG-LOOP-008 |
| IG-769 | IG-SLP-006 |
| IG-770 | IG-DAEM-001 |
| IG-771 | IG-CORE-004 |
| IG-772 | IG-CORE-005 |
| IG-773 | IG-CORE-006 |
| IG-774 | IG-LOOP-009 |
| IG-775 | IG-SLP-007 |
| IG-776 | IG-LOOP-010 |
| IG-777 | IG-LOOP-011 |
| IG-778 | IG-LOOP-012 |
| IG-779 | IG-LOOP-013 |
| IG-780 | IG-SLP-008 |
| IG-781 | IG-DAEM-002 |
| RFC-000 | RFC-000 |
| RFC-001 | RFC-001 |
| RFC-100 | RFC-CORE-001 |
| RFC-101 | RFC-CORE-002 |
| RFC-102 | RFC-CORE-003 |
| RFC-103 | RFC-CORE-004 |
| RFC-104 | RFC-CORE-005 |
| RFC-105 | RFC-CORE-006 |
| RFC-201 | RFC-LOOP-001 |
| RFC-206 | RFC-LOOP-002 |
| RFC-207 | RFC-LOOP-003 |
| RFC-211 | RFC-LOOP-004 |
| RFC-213 | RFC-LOOP-005 |
| RFC-214 | RFC-LOOP-006 |
| RFC-217 | RFC-LOOP-007 |
| RFC-218 | RFC-LOOP-008 |
| RFC-219 | RFC-LOOP-009 |
| RFC-220 | RFC-LOOP-010 |
| RFC-221 | RFC-LOOP-011 |
| RFC-223 | RFC-LOOP-012 |
| RFC-224 | RFC-LOOP-013 |
| RFC-225 | RFC-LOOP-014 |
| RFC-226 | RFC-LOOP-015 |
| RFC-227 | RFC-LOOP-016 |
| RFC-231 | RFC-LOOP-017 |
| RFC-232 | RFC-LOOP-018 |
| RFC-233 | RFC-LOOP-019 |
| RFC-301 | RFC-PROT-001 |
| RFC-302 | RFC-PROT-002 |
| RFC-303 | RFC-PROT-003 |
| RFC-304 | RFC-PROT-004 |
| RFC-305 | RFC-PROT-005 |
| RFC-306 | RFC-PROT-006 |
| RFC-307 | RFC-PROT-007 |
| RFC-401 | RFC-DAEM-001 |
| RFC-403 | RFC-DAEM-002 |
| RFC-412 | RFC-DAEM-003 |
| RFC-413 | RFC-DAEM-004 |
| RFC-450 | RFC-DAEM-005 |
| RFC-452 | RFC-DAEM-006 |
| RFC-454 | RFC-DAEM-007 |
| RFC-500 | RFC-CLNT-001 |
| RFC-501 | RFC-CLNT-002 |
| RFC-502 | RFC-CLNT-003 |
| RFC-503 | RFC-CLNT-004 |
| RFC-504 | RFC-CLNT-005 |
| RFC-600 | RFC-PLUG-001 |
| RFC-601 | RFC-PLUG-002 |
| RFC-603 | RFC-LOOP-020 |
| RFC-604 | RFC-LOOP-021 |
| RFC-606 | RFC-CLNT-006 |
| RFC-607 | RFC-CLNT-007 |
| RFC-610 | RFC-SDK-001 |
| RFC-614 | RFC-CLNT-008 |
| RFC-616 | RFC-LOOP-022 |
| RFC-618 | RFC-PLUG-003 |
| RFC-619 | RFC-PLUG-004 |
| RFC-620 | RFC-DAEM-008 |
| RFC-621 | RFC-CORE-007 |
| RFC-622 | RFC-LOOP-023 |
| RFC-623 | RFC-LOOP-024 |
| RFC-624 | RFC-SDK-002 |
| RFC-626 | RFC-SDK-003 |
| RFC-627 | RFC-SDK-004 |
| RFC-628 | RFC-CLNT-009 |
| RFC-629 | RFC-CLNT-010 |
| RFC-630 | RFC-LOOP-025 |
| RFC-631 | RFC-CLNT-011 |
| RFC-632 | RFC-LOOP-026 |
| RFC-633 | RFC-LOOP-027 |
| RFC-634 | RFC-LOOP-028 |
| RFC-635 | RFC-LOOP-029 |
| RFC-801 | RFC-PERS-001 |
| RFC-802 | RFC-PERS-002 |
| RFC-803 | RFC-PERS-003 |
| RFC-901 | RFC-CORE-008 |
| RFC-902 | RFC-CORE-009 |
| RFC-903 | RFC-SLP-001 |
| RFC-904 | RFC-SLP-002 |
| RFC-905 | RFC-SLP-003 |
| RFC-906 | RFC-CORE-010 |

(RFC-000, RFC-001 and all archived RFCs keep their pre-partition IDs.)

### 2026-10-21 - Namespace Partition

**Namespaces created**: coreagent (CORE), loop (LOOP), protocol (PROT), daemon (DAEM), client (CLNT), plugin (PLUG), sdk (SDK), persist (PERS), sloop (SLP)
**Cross-reference rewrite**: 81 link paths + 1777 bare ID tokens updated (phase 1)

| Old ID | New ID |
|--------|--------|
| IG-751 | IG-SLP-001 |
| IG-752 | IG-SLP-002 |
| IG-753 | IG-SLP-003 |
| IG-754 | IG-CORE-001 |
| IG-755 | IG-CORE-002 |
| IG-756 | IG-LOOP-001 |
| IG-757 | IG-SLP-005 |
| IG-758 | IG-LOOP-002 |
| IG-759 | IG-CLNT-001 |
| IG-760 | IG-LOOP-003 |
| IG-761 | IG-LOOP-004 |
| IG-762 | IG-LOOP-005 |
| IG-763 | IG-LOOP-006 |
| IG-764 | IG-CORE-003 |
| IG-765 | IG-LOOP-007 |
| IG-766 | IG-CLNT-002 |
| IG-767 | IG-CLNT-003 |
| IG-768 | IG-LOOP-008 |
| IG-769 | IG-SLP-006 |
| IG-770 | IG-DAEM-001 |
| IG-771 | IG-CORE-004 |
| IG-772 | IG-CORE-005 |
| IG-773 | IG-CORE-006 |
| IG-774 | IG-LOOP-009 |
| IG-775 | IG-SLP-007 |
| IG-776 | IG-LOOP-010 |
| IG-777 | IG-LOOP-011 |
| IG-778 | IG-LOOP-012 |
| IG-779 | IG-LOOP-013 |
| IG-780 | IG-SLP-008 |
| IG-781 | IG-DAEM-002 |
| RFC-000 | RFC-000 |
| RFC-001 | RFC-001 |
| RFC-100 | RFC-CORE-001 |
| RFC-101 | RFC-CORE-002 |
| RFC-102 | RFC-CORE-003 |
| RFC-103 | RFC-CORE-004 |
| RFC-104 | RFC-CORE-005 |
| RFC-105 | RFC-CORE-006 |
| RFC-201 | RFC-LOOP-001 |
| RFC-206 | RFC-LOOP-002 |
| RFC-207 | RFC-LOOP-003 |
| RFC-211 | RFC-LOOP-004 |
| RFC-213 | RFC-LOOP-005 |
| RFC-214 | RFC-LOOP-006 |
| RFC-217 | RFC-LOOP-007 |
| RFC-218 | RFC-LOOP-008 |
| RFC-219 | RFC-LOOP-009 |
| RFC-220 | RFC-LOOP-010 |
| RFC-221 | RFC-LOOP-011 |
| RFC-223 | RFC-LOOP-012 |
| RFC-224 | RFC-LOOP-013 |
| RFC-225 | RFC-LOOP-014 |
| RFC-226 | RFC-LOOP-015 |
| RFC-227 | RFC-LOOP-016 |
| RFC-231 | RFC-LOOP-017 |
| RFC-232 | RFC-LOOP-018 |
| RFC-233 | RFC-LOOP-019 |
| RFC-301 | RFC-PROT-001 |
| RFC-302 | RFC-PROT-002 |
| RFC-303 | RFC-PROT-003 |
| RFC-304 | RFC-PROT-004 |
| RFC-305 | RFC-PROT-005 |
| RFC-306 | RFC-PROT-006 |
| RFC-307 | RFC-PROT-007 |
| RFC-401 | RFC-DAEM-001 |
| RFC-403 | RFC-DAEM-002 |
| RFC-412 | RFC-DAEM-003 |
| RFC-413 | RFC-DAEM-004 |
| RFC-450 | RFC-DAEM-005 |
| RFC-452 | RFC-DAEM-006 |
| RFC-454 | RFC-DAEM-007 |
| RFC-500 | RFC-CLNT-001 |
| RFC-501 | RFC-CLNT-002 |
| RFC-502 | RFC-CLNT-003 |
| RFC-503 | RFC-CLNT-004 |
| RFC-504 | RFC-CLNT-005 |
| RFC-600 | RFC-PLUG-001 |
| RFC-601 | RFC-PLUG-002 |
| RFC-603 | RFC-LOOP-020 |
| RFC-604 | RFC-LOOP-021 |
| RFC-606 | RFC-CLNT-006 |
| RFC-607 | RFC-CLNT-007 |
| RFC-610 | RFC-SDK-001 |
| RFC-614 | RFC-CLNT-008 |
| RFC-616 | RFC-LOOP-022 |
| RFC-618 | RFC-PLUG-003 |
| RFC-619 | RFC-PLUG-004 |
| RFC-620 | RFC-DAEM-008 |
| RFC-621 | RFC-CORE-007 |
| RFC-622 | RFC-LOOP-023 |
| RFC-623 | RFC-LOOP-024 |
| RFC-624 | RFC-SDK-002 |
| RFC-626 | RFC-SDK-003 |
| RFC-627 | RFC-SDK-004 |
| RFC-628 | RFC-CLNT-009 |
| RFC-629 | RFC-CLNT-010 |
| RFC-630 | RFC-LOOP-025 |
| RFC-631 | RFC-CLNT-011 |
| RFC-632 | RFC-LOOP-026 |
| RFC-633 | RFC-LOOP-027 |
| RFC-634 | RFC-LOOP-028 |
| RFC-635 | RFC-LOOP-029 |
| RFC-801 | RFC-PERS-001 |
| RFC-802 | RFC-PERS-002 |
| RFC-803 | RFC-PERS-003 |
| RFC-901 | RFC-CORE-008 |
| RFC-902 | RFC-CORE-009 |
| RFC-903 | RFC-SLP-001 |
| RFC-904 | RFC-SLP-002 |
| RFC-905 | RFC-SLP-003 |
| RFC-906 | RFC-CORE-010 |

(RFC-000, RFC-001 and all archived RFCs keep their pre-partition IDs.)

### 2026-10-21 - Spec Status Sync (Review vs Code)

Full review of all 81 active RFCs against the implementation (8 parallel review passes, symbol-level verification).

**Status corrections**: 45 RFCs
- Upgraded to Implemented: RFC-CORE-001, RFC-CORE-004, RFC-CORE-006, RFC-CORE-010, RFC-LOOP-013, RFC-LOOP-019, RFC-LOOP-022, RFC-PLUG-004, RFC-DAEM-005, RFC-CLNT-003, RFC-CLNT-011
- Set to Implemented (partial): RFC-CORE-002, RFC-CORE-009, RFC-LOOP-001, RFC-LOOP-003, RFC-LOOP-004, RFC-LOOP-005, RFC-LOOP-006, RFC-LOOP-007, RFC-LOOP-009, RFC-LOOP-010, RFC-LOOP-014, RFC-LOOP-015, RFC-LOOP-016, RFC-LOOP-017, RFC-LOOP-018, RFC-LOOP-021, RFC-LOOP-025, RFC-PROT-001, RFC-PROT-005, RFC-PROT-006, RFC-PROT-007, RFC-PLUG-002, RFC-DAEM-007, RFC-SDK-004, RFC-CLNT-002, RFC-CLNT-004, RFC-CLNT-005, RFC-CLNT-010, RFC-PERS-001, RFC-PERS-002, RFC-PERS-003, RFC-SLP-001, RFC-SLP-002, RFC-SLP-003

**Archived**: 4 deprecated RFCs (moved to .platonic/specs/archive/)
- RFC-CLNT-006 (RFC-CLNT-006-deepagents-cli-tui-migration.md) - Superseded By: Soothe-native TUI (RFC-CLNT-009 step cards, RFC-CLNT-003 presentation engine); deepagents migration withdrawn (IG-166 archived)
- RFC-CLNT-007 (RFC-CLNT-007-progressive-display-refinements.md) - Superseded By: RFC-CLNT-009 (step-card display) and RFC-CLNT-003 (runtime presentation engine); StreamDisplayPipeline removed by IG-348
- RFC-SDK-001 (RFC-SDK-001-sdk-module-structure-refactoring.md) - Superseded By: soothe-sdk package dissolved 2026-10-13 (commit 23b14a4c7); contracts moved to soothe-nano (PyPI) agent-axis + soothe host-axis
- RFC-LOOP-020 (RFC-LOOP-020-reasoning-quality-progressive-actions.md) - Superseded By: RFC-SLP-002 (decompose_task) and RFC-LOOP-021; LLMPlanner removed by IG-753

Note: RFC-DAEM-002 (unified event naming) kept as Draft - its proposed taxonomy was not adopted by the shipped event catalog; revisit or rewrite later.

Supersession annotations added: RFC-LOOP-015 -> Partially Superseded By RFC-SLP-002.

### 2026-10-22 - Relocation to Skill-Default Paths (docs/ -> .platonic/)

Platonic Coding layout migration. Artifact trees moved from `docs/` to the
skill's default paths so that `.platonic.yml` (which declares no path
overrides) now resolves correctly:

- `docs/specs/` -> `.platonic/specs/`
- `docs/impl/` -> `.platonic/impl/`
- `docs/drafts/` -> `.platonic/drafts/`
- `docs/archive/specs/` -> `.platonic/specs/archive/`

No IDs, statuses, or content were changed. `docs/archive/impl/` stays in place
(historical IG records). Live references across rules files, benchmarks, code
docstrings, and wiki were rewritten; archived IGs and CHANGELOG entries keep
their historical paths.

### 2026-12-08 - Step Completion Report Field (RFC-LOOP-006)

RFC-LOOP-006 (RFC-214) amended with §3.2 "Step Completion Report Field" and an
update to §5 "Output Processing and Ledger Recording":

- One fast-model structured call produces both the display-only step-completion
  cognition line (IG-573) and a detailed step report.
- The report is an independent typed field on `LoopAIMessage`; `content` stays the
  final assistant text. The one-pair-per-step ledger invariant, Slice A/B/C
  projection, and §4.3 read-side caps are unchanged.
- Eval, toolless, clarification-paused, and failed steps are excluded. No new
  ledger phase. No projection into CoreAgent/plan/synthesis prompts in this revision.

Status unchanged (Implemented (partial)). Implementation guide: IG-827.
