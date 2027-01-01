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

from remitops.core.db import create_engine
from remitops.core.settings import Settings, get_settings
from remitops.evaluation.context import read_corpus, reader_for
from remitops.evaluation.datasets import load_abstention_set, load_retrieval_set
from remitops.evaluation.report import RunInfo, render
from remitops.evaluation.runner import run_sets
from remitops.harness.redaction import load_redactor
from remitops.knowledge.chunking import CHUNKER_VERSION
from remitops.knowledge.searcher import QueryProviders
from remitops.knowledge.sources import load_sources

DATASETS = Path("eval/datasets")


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
    reader, capabilities = reader_for(args.role, settings.policy_path)
    engine = create_engine(settings.db)
    try:
        async with httpx2.AsyncClient() as http:
            corpus = await read_corpus(
                engine,
                reader,
                capabilities=capabilities,
                statement_timeout_ms=settings.retrieval.statement_timeout_ms,
            )
            modes, abstention = await run_sets(
                engine,
                reader,
                retrieval_set,
                abstention_set.no_source,
                capabilities=capabilities,
                provider_for=QueryProviders(settings.embeddings, http),
                provider_kind=settings.embeddings.provider,
                redactor=load_redactor(settings.redaction_path),
                settings=settings.retrieval,
            )
    finally:
        await engine.dispose()
    info = RunInfo(
        date=datetime.now(UTC),
        model=corpus.model,
        dimensions=corpus.dimensions,
        chunker_version=CHUNKER_VERSION,
        generation=corpus.generation,
        commits={source.name: source.commit for source in load_sources(settings.sources_path)},
        settings=settings.retrieval,
        reader=args.role,
        chunking=corpus.chunking,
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
    # Async psycopg cannot use Windows' default Proactor loop (as in audit/verify.py).
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    report = asyncio.run(evaluate(args, get_settings()), loop_factory=loop_factory)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(report, encoding="utf-8", newline="\n")  # the same bytes on Windows
    sys.stdout.write(f"wrote {args.output}\n")


if __name__ == "__main__":
    main()
