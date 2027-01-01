"""Run the evaluation and write its report (S2-14a).

    python -m remitops.evaluation --output eval/reports/2027-01-01-baseline.md

Run it where the API runs, with the API's settings: the stack's database as remitops_app and the
configured embedding model. With Compose, a one-off container from the API image, with eval/
mounted so the report lands in the repository:

    docker compose -f infra/compose.yaml --env-file .env run --rm --no-deps \
      -v "$PWD/eval:/app/eval" api python -m remitops.evaluation --output eval/reports/<name>.md

The questions are asked as one role (viewer by default), under row-level security, with no
cache. The identity is made here, not signed in: the evaluation asks as a role, not as a person,
and the database applies that role's rules exactly as for a signed-in user. An existing report
is never replaced: it is committed evidence.
"""

import argparse
import asyncio
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx2
from sqlalchemy import text

from remitops.core.db import as_user, create_engine
from remitops.core.settings import Settings, get_settings
from remitops.evaluation.datasets import load_abstention_set, load_retrieval_set
from remitops.evaluation.report import RunInfo, render
from remitops.evaluation.runner import Mode, run_abstention, run_retrieval
from remitops.harness.decisions import effective
from remitops.harness.policy_file import load_policy
from remitops.harness.redaction import load_redactor
from remitops.identity.principal import Principal
from remitops.knowledge.chunking import CHUNKER_VERSION
from remitops.knowledge.searcher import QueryProviders
from remitops.knowledge.sources import load_sources

DATASETS = Path("eval/datasets")
MODES: tuple[Mode, ...] = ("hybrid", "vector", "text")

_CORPUS = text(
    """
    SELECT (SELECT generation FROM remitops.corpus_state),
           m.model, m.dimensions
    FROM remitops.embedding_models m
    WHERE m.is_active
    """
)
_CHUNKING = text("SELECT DISTINCT chunking FROM remitops.documents ORDER BY chunking")


def arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m remitops.evaluation", description="Run the retrieval evaluation."
    )
    parser.add_argument("--output", type=Path, required=True, help="the report to write (.md)")
    parser.add_argument("--retrieval", type=Path, default=DATASETS / "retrieval.yaml")
    parser.add_argument("--abstention", type=Path, default=DATASETS / "abstention.yaml")
    parser.add_argument("--role", default="viewer", help="the role the questions are asked as")
    return parser.parse_args(argv)


async def evaluate(args: argparse.Namespace, settings: Settings) -> str:
    retrieval_set = load_retrieval_set(args.retrieval)
    abstention_set = load_abstention_set(args.abstention)
    policy = load_policy(settings.policy_path)
    if args.role not in policy.policy.roles:
        raise SystemExit(f"unknown role: {args.role}")
    reader = Principal(
        subject=f"evaluation-{args.role}",
        roles=frozenset({args.role}),
        teams=frozenset(),
        session_id="none",  # no session: nothing here is signed in
    )
    capabilities = effective(reader, None, policy.policy).capabilities
    engine = create_engine(settings.db)
    try:
        async with httpx2.AsyncClient() as http:
            provider_for = QueryProviders(settings.embeddings, http)
            redactor = load_redactor(settings.redaction_path)
            async with as_user(
                engine,
                reader,
                capabilities=capabilities,
                statement_timeout_ms=settings.retrieval.statement_timeout_ms,
            ) as connection:
                corpus = (await connection.execute(_CORPUS)).one()
                chunking = tuple(row[0] for row in await connection.execute(_CHUNKING))
            modes = [
                await run_retrieval(
                    engine,
                    reader,
                    retrieval_set,
                    capabilities=capabilities,
                    provider_for=provider_for,
                    provider_kind=settings.embeddings.provider,
                    redactor=redactor,
                    settings=settings.retrieval,
                    mode=mode,
                )
                for mode in MODES
            ]
            abstention = await run_abstention(
                engine,
                reader,
                answerable=[question.question for question in retrieval_set.questions],
                no_source=list(abstention_set.no_source),
                capabilities=capabilities,
                provider_for=provider_for,
                provider_kind=settings.embeddings.provider,
                redactor=redactor,
                settings=settings.retrieval,
            )
    finally:
        await engine.dispose()
    info = RunInfo(
        date=datetime.now(UTC),
        model=corpus[1],
        dimensions=corpus[2],
        chunker_version=CHUNKER_VERSION,
        generation=corpus[0],
        commits={source.name: source.commit for source in load_sources(settings.sources_path)},
        settings=settings.retrieval,
        reader=args.role,
        chunking=chunking,
    )
    return render(
        info,
        retrieval_description=retrieval_set.description,
        retrieval=modes,
        abstention_description=abstention_set.description,
        abstention=abstention,
    )


def main(argv: Sequence[str] | None = None) -> None:
    args = arguments(argv)
    if args.output.exists():
        raise SystemExit(f"{args.output} exists: a committed report is never replaced")
    report = asyncio.run(evaluate(args, get_settings()))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(report, encoding="utf-8")
    sys.stdout.write(f"wrote {args.output}\n")


if __name__ == "__main__":
    main()
