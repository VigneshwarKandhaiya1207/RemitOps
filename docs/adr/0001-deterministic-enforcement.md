# ADR-0001: The model proposes, code decides - every permission and guardrail is deterministic

- **Status:** Accepted
- **Date:** 2026-12-20

## Context

RemitOps lets AI agents investigate IT incidents and propose remediations on behalf of people
with different permissions: a viewer may only read, a responder may run approved actions on the
services they own, an approver signs off on risky changes.

Many agent systems enforce such rules by instructing the model ("only use tools the user is
allowed to use") or by asking a second model to judge the first. Both make the model its own
police. A model's behaviour can be changed by the content it reads: an instruction planted in a
log line, a ticket, a runbook or a retrieved document can talk it out of its rules (prompt
injection). Its output also varies between runs, so a rule it follows today is not a guarantee
for tomorrow. Permission decisions that are probabilistic cannot be audited, tested exhaustively
or explained to a security reviewer.

## Decision

Every permission check, tool-visibility decision, guardrail and approval is made by
deterministic code. The model's output is untrusted input: code validates it, and code decides
whether anything happens.

Enforcement is layered, so that no single mistake grants access:

| Layer | What it enforces | Where |
|---|---|---|
| 0. Import contracts | Agent code cannot import the code that performs actions, serves the API or runs workers; the boundary is checked in CI | `pyproject.toml` (import-linter); in place since S0-2 |
| 1. Route dependency | Every API route requires an authenticated user and the permission the route names; the API does not start if a route names none | `requires(...)` in `api/permissions.py`; in place since S1-10, audited from S1-11 |
| 2. Tool visibility | The model is only ever shown the tools the signed-in user's role allows; tools it cannot see, it cannot call | `ToolVisibilityMiddleware` (`wrap_model_call`); S4-5 |
| 3. Tool call re-check | Each tool call is checked again against the policy, with its arguments, before it runs | `ToolGateMiddleware` (`wrap_tool_call`); S4-6 |
| 4. Row-level security | Postgres returns only rows the user may see, whatever query runs; the user's identity and capabilities are set per transaction | Postgres RLS with transaction-local settings; in place since S2-3 for the knowledge tables |

Tools take the user's identity from the session, never from the model: a user ID the model puts
in a tool call is ignored (S4-3). All decisions read one policy file through one policy engine
(S1-8, S1-9), so the layers cannot disagree about what a role may do.

The database roles follow the same rule: the application connects as a role that can read and
write data but never change the schema, and it never holds the schema owner's credentials (see
ADR-0003).

An LLM-as-judge is used only offline, to evaluate answer quality in test runs. It never decides
anything at runtime.

## Consequences

- Permissions are reviewable and testable: each layer has tests that try to get past it, and a
  policy change is a code change in a pull request.
- Prompt injection can change what the model says, but not what it is allowed to do: a tool
  that is not visible cannot be called, a visible tool is re-checked, and the database still
  filters rows.
- The cost: every tool needs an explicit policy entry, written by a person, before any agent can
  use it. The model cannot improvise a capability nobody granted. This is intended, but it is
  slower than letting the model decide.
- The cost: the same rule is enforced in several places (route, middleware, database). The
  layers must stay consistent; the policy engine is the single source they all read.
- Some judgements cannot be made deterministically (is this answer correct, is this summary
  faithful). Those are measured offline with evaluations and shown to people as information,
  never used as a gate.

## Alternatives considered

- **Rules in the system prompt.** Simple, but advisory: injected content can override it, and
  nothing proves it was followed. Rejected as an enforcement mechanism; prompts still describe
  the rules so the model behaves sensibly, but code enforces them.
- **A guard model judging each action at runtime.** Adds a second probabilistic decision on top
  of the first, can itself be manipulated by the same content, adds latency and cost, and gives
  no auditable reason for a decision. Rejected for runtime; used offline for evaluation only.
- **A single check at the API.** Catches unauthenticated requests, but not an agent that, inside
  an authorised session, tries a tool or a row the user may not touch. Rejected as insufficient
  on its own; it is layer 1 of 5.
