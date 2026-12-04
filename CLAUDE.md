# CLAUDE.md — AEP-X Core

## Mission
Improve AEP-X Core safely as a governed SOA/microservices platform. Preserve existing architecture, APIs, contracts, connector policy gates, auditability, and backwards compatibility unless a task explicitly authorises a breaking change.

## Repository orientation
- Core services live under `services/`.
- SOA connector bus and connector implementations live under `connector-bus/` and `connectors/`.
- Python SDK lives under `sdk/python/`.
- Platform applications live under `platform/`; the LLM console also exists under `console/`.
- Solidity contracts and related governance material live under `governance/contracts/`.
- Existing CI is `.github/workflows/ci.yml`; inspect and extend it rather than replacing it.
- OCI and container deployment assets already exist under `deploy/`, root compose files, and `.github/workflows/`. Inspect the actual current files before proposing changes. Do not create a parallel deployment stack without a documented reason.

## Development rules
- Read the relevant service README, requirements, implementation, tests, and API contracts before changing a component.
- Follow the repository's current Python version and lint/test conventions. The current primary CI uses Python 3.11, Ruff, and pytest; verify current workflow configuration before relying on this.
- Preserve service boundaries. Prefer explicit HTTP/API contracts over cross-service imports.
- Connector adapters must remain policy-gated. Do not convert stub/catalogue entries into claimed live integrations unless a real provider implementation, credentials contract, tests, and documentation exist.
- Fail closed for trust, identity, governance, safety, verification, and write-capable connector operations.
- Keep audit events and correlation identifiers intact. Never bypass Governance or the connector bus to make a feature work.
- Do not expose Docker socket access to application or agent containers.
- Do not add a real wallet key, provider token, database password, or cloud credential to source control.
- For Docker changes, inspect all compose profiles and service dependencies. Prefer internal-only service networking; expose only the intended edge entrypoint.
- For Terraform/OCI changes, plan first, separate dev/staging/prod, use least privilege and state protection, and require human approval before apply to shared or production infrastructure.

## Validation
Run the narrow component tests and lint first, then the relevant existing CI matrix. For connector catalogue changes, run the repository's catalogue consistency check. For Solidity changes, run the contract test workflow. For deployment changes, run syntax/plan/compose validation without applying infrastructure.

## Completion standard
A task is complete only when code, tests, documentation, operational impact, and known limitations are addressed. Open a PR; do not merge or deploy it.
