# PairRole

[![Tests](https://github.com/ogto90/pairrole/actions/workflows/tests.yml/badge.svg)](https://github.com/ogto90/pairrole/actions/workflows/tests.yml)
[![CodeQL](https://github.com/ogto90/pairrole/actions/workflows/codeql.yml/badge.svg)](https://github.com/ogto90/pairrole/actions/workflows/codeql.yml)
[![Security regressions](https://github.com/ogto90/pairrole/actions/workflows/security-regressions.yml/badge.svg)](https://github.com/ogto90/pairrole/actions/workflows/security-regressions.yml)

**A personal workspace for job research and application tracking.**

PairRole brings job discovery, CV-based role comparisons and application tracking into one place. I created it to make my own job search more structured and keep the decisions and documents together.

**Python · TypeScript · Streamlit · PostgreSQL · OpenAI API**

## What it does

<p>
  <img src="assets/readme/workflow.svg" width="100%" alt="Discover listings, check eligibility, review fit and evidence, then track applications. You decide what moves forward.">
</p>

- Collects job listings and flags incomplete or uncertain information for review.
- Compares selected roles with CV evidence and helps prepare application documents.
- Tracks applications and keeps interview preparation with the relevant role.

The user chooses which roles to evaluate and pursue; PairRole does not submit applications.

Local deployments also support a loopback-only Supabase backend, scheduled workers and verified backups. See the [local deployment guide](docs/local-supabase.md).

## Security design

PairRole treats job pages, uploaded CVs and model output as untrusted. The main threats and controls:

| Threat | Control |
| --- | --- |
| Server-side request forgery through URLs taken from listings | One [HTTP client](tools/safe_http.ts) rejects non-HTTP schemes, credentials in URLs, internal hostnames and private, loopback or link-local addresses. It connects only to the address it checked, which blocks DNS rebinding, re-checks every redirect and caps response size. |
| Code execution through CV LaTeX | Compilation runs in a [bubblewrap sandbox](matching/latex_sandbox.py) with no network, shell escape disabled and CPU, memory and file-size limits. Without the sandbox it refuses to compile rather than run unsandboxed. |
| Invented or malformed AI output | Responses are parsed into typed schemas, and references to CV evidence must match stored evidence. The model has no database, shell or storage access. |
| Reading or changing another user's data | Queries are scoped to the owner in application code as well as by row-level security, because the server uses a privileged database key. |
| Leaked secrets and vulnerable dependencies | CI runs gitleaks across the full history, CodeQL, hash-locked dependency checks and security regression tests. |

**Not covered:** there is no built-in login, so a deployment must stay behind private access. Resistance to prompt injection and the accuracy of AI output are not claimed. The [security overview](docs/security-threat-model.md) covers scope, data sent to OpenAI and operational limits.

## My contribution

I defined the product workflows and security requirements and directed development using OpenAI Codex for implementation. The project combines my interests in application security, Python/API automation and practical AI tooling.

## Explore or run it

See the [technical guide](docs/technical-guide.md) for a short architecture overview, local setup and test commands. The public copy uses synthetic candidate evidence; running it requires your own database and API credentials.

**Scope:** a personal application with no built-in login. Keep access private and review AI-generated content before using it.

[Report a vulnerability](SECURITY.md) · [MIT License](LICENSE)
