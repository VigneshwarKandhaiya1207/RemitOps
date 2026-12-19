# RemitOps

**IT incident agents that act only within your remit.**

RemitOps is a public reference implementation of governed AI agents for IT operations: multi-agent incident triage and remediation where every permission check and guardrail is enforced deterministically in code, never delegated to the language model.

> Status: under active development, built story by story. See the [roadmap](docs/superpowers/plans/2026-12-20-roadmap.md), the [product requirements](docs/PRD.md) and the [technical design](docs/superpowers/specs/2026-12-20-remitops-design.md).

## Security starts at the import layer

The core principle is **the model proposes, code decides**. The first place that principle is enforced is the code structure itself: the agent layer cannot import the code that executes actions, and the enforcement layer cannot import the code it polices. These are not conventions. They are [import-linter](https://import-linter.readthedocs.io/) contracts, checked on every pull request, and a pull request that breaks one cannot be merged.

![RemitOps import contracts](docs/architecture/import-contracts.svg)

| # | Contract | Forbids | Why |
|---|---|---|---|
| 1 | Core is the bottom layer | `core` importing any other RemitOps package | Settings and clients stay reusable, with no circular dependencies at the foundation. |
| 2 | Harness depends only on core and identity | `harness` importing `knowledge`, `agents`, `actions`, `audit`, `api`, `workers` | The enforcement layer never depends on what it polices, so a change to agent code cannot weaken a permission check. |
| 3 | Agents can never reach actions or the composition roots | `agents` importing `actions`, `api`, `workers` | Agents can only *propose*. The only route from a proposal to an executed action is the policy and approval path wired in the composition roots. |
| 4 | Only the composition roots import `api` and `workers` | Every other package importing `api` or `workers` | Wiring stays in two places, so no layer can quietly pull in the whole application. |

Contracts also catch indirect imports: if `agents` imported `knowledge` and `knowledge` imported `actions`, contract 3 would still fail.

### How it is enforced

1. The contracts live in [`pyproject.toml`](pyproject.toml) under `[tool.importlinter]`.
2. CI runs `uv run lint-imports` on every pull request and every push to `main`.
3. Branch protection on `main` requires CI to pass, so a broken contract blocks the merge.

### Verify it yourself

```bash
uv sync
uv run lint-imports            # Contracts: 4 kept, 0 broken.
```

Then add a forbidden import to `src/remitops/harness/__init__.py`:

```python
import remitops.agents  # noqa: F401
```

and run `uv run lint-imports` again. It reports `Contracts: 3 kept, 1 broken.` and names *harness depends only on core and identity* with the import chain. Remove the line to restore the build.

## Licence

MIT
