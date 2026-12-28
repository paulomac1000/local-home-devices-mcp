---
description: State which ai-skills compliance claims are implemented, verified, or still pending.
doc_id: reference.ai-skills-adoption-status
type: reference
status: evolving
rigor: operational
owners: [repository-maintainers]
verification: Run candidate-local diagnostics, then bind external provider evidence and an independent review to the exact immutable candidate SHA.
---

# AI skills adoption status

## Answer

This branch is a candidate adoption of `mcp-server-architect` 1.2.0 from ai-skills revision `a94d46f13f5ce4b91c1ec43d61211f0045073a70`. The application package is 2.1.0, an additive release on top of the 2.0.0 compatibility migration that removes transports and changes public target-selection, response, and retry semantics.

It does **not** claim an approved maturity level. The repository-controlled CI workflow is useful diagnostic evidence but cannot approve the same candidate tree that controls the verifier pin and workflow definition.

## Implemented controls

- One FastMCP composition root and one application-owned invocation kernel.
- Capability and selector authorization before network-backed target resolution, followed by exact stable-target authorization and pre-I/O identity revalidation.
- Official stdio and Streamable HTTP only.
- Conservative canonical manifests; unclassified legacy capabilities fail closed.
- Bounded HTTP admission, queue wait, ingress read, body size, header size, connection count, and response capture.
- Bounded principal rate-limiter state.
- Stable machine-readable public error codes with mutation-only unknown-outcome semantics.
- Principal-owned artifacts with confined paths, integrity, retention, quota, and governed resource access.
- Exact wheel/image CI plus quarantine-digest release promotion with no candidate execution in the protected publisher.

## Release and deployment status (2026-12-13)

The v2.0.0 release is published and deployed from the exact published artifact:

- Release source revision `5dde2055ee6eb44441902037ea21d6969e4ae6c9` (annotated tag `v2.0.0`); GitHub Release published (non-draft) with the revision, image digest and notes digest bound into the release body.
- Image `ghcr.io/paulomac1000/local-home-devices-mcp@sha256:855fde3f55df6f645ab072e4c1dc54263ab037235f2f53f3aa0eb17c1196568a`; immutable `sha-5dde2055…`, `2.0.0` and `latest` refs verified equal; registry attestation verified.
- The deployment host runs this exact digest (containerd image store: the container image id equals the registry manifest digest; the image config digest is sha256:86bec538991158b51c5290adfa08cb5d239b04c30dc69e20a20c244e2fcf58ce) over loopback Streamable HTTP with a static-token development auth profile; official-client runtime acceptance (anonymous denial, scoped tool surface, pre-I/O target/authorization denial, legacy route absence, fail-closed MQTT/camera controls) and OpenHASP capability deactivation (secret-egress boundary unreachable) were independently observed on it.

Still outstanding, and explicitly **not** superseded by the release:

- Provider-backed external adoption assessment from an immutable verifier outside this repository (schema-valid, bound to the exact candidate SHA), plus independent reviewer evidence at that boundary.
- Real-system acceptance per `tests/real_system_todos.py`: physical reads (OpenBK/Tasmota/Tuya/OpenHASP/Hikvision) on authorized devices, target-identity behavior across address changes, mutation reconciliation on real devices, and `/ready` transitions — several of which are currently blocked because the related capabilities remain inactive by policy.
- Unattended-PSE approval: the deployed loopback static-token profile is a development authentication profile and does not satisfy production JWT/JWKS authentication requirements.

## Candidate-local verification

Run:

```bash
MCP_MOCK_MODE=1 ENABLE_WRITE_OPERATIONS=1 python server.py --mock-self-test
python -m pytest -m 'not real_system'
```

Hosted CI additionally executes Ruff, mypy, Bandit, capability-manifest validation, AFDS/AGENTS/workflow policy checks, exact-wheel installation, official-client stdio/HTTP probes, and the exact container artifact. Every source change invalidates previous exact-SHA CI evidence.

## Pending acceptance evidence

Final approval requires all of the following to reference one immutable candidate SHA:

- a schema-valid provider-backed migration/adoption assessment;
- exact workflow/run and wheel/image identities;
- acceptance validation from an immutable verifier outside the assessed candidate tree;
- an independent reviewer who did not author the candidate or its evidence;
- authorized real-system evidence for the physical-device cases listed in `tests/real_system_todos.py`.

Release quarantine credentials and registry isolation are deployment-owner configuration and must be exercised before the first production 2.0.0 promotion.

## Failure and recovery

Keep unsafe adapters inactive when any required evidence is missing. Do not weaken the assessment, restore the removed REST/SSE bridges, interpret an unassigned runner as success, or manufacture placeholder reviewer/run/digest identities.
