"""Chunk limits compared (S2-14b, ADR-0004): the S2-14a evaluation at six chunkings.

    python -m remitops.evaluation.sweep --name 2027-01-02-chunking \
      --baseline eval/reports/2027-01-01-baseline.md

Each declared source is downloaded once, at its pinned commit. For each setting it is written
again through ingestion's own write with that chunking (which chunks every document again when
its chunking key changes), the new chunks are embedded, and the S2-14a sets are asked as a
reader role under row-level security with no cache. Only the target and the heading prefix
change; the other limits come from the settings. No Celery, no Redis: ingestion's write, the
embed job and the evaluation are called directly.

It writes only to a database of its own, on this machine and named remitops_eval: the stack's
and Supabase's are named postgres, so neither is ever chunked again by it. The stack's own
setting runs first, and must give the committed baseline's numbers again; if not, the sweep stops
after it, since what follows could not be trusted. Each setting's report, then the comparison,
is written; an existing one is never replaced, checked before anything runs.
"""

import argparse
import asyncio
import sys
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import httpx2
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from remitops.core.db import Asker, as_user, create_engine
from remitops.core.settings import KnowledgeSettings, RetrievalSettings, Settings, get_settings
from remitops.evaluation.comparison import render_comparison
from remitops.evaluation.context import read_corpus, reader_for
from remitops.evaluation.datasets import (
    AbstentionSet,
    RetrievalSet,
    load_abstention_set,
    load_retrieval_set,
)
from remitops.evaluation.report import RunInfo, read_overall, render
from remitops.evaluation.runner import (
    NDCG_K,
    AbstentionReport,
    ProviderFor,
    RetrievalReport,
    run_sets,
)
from remitops.harness.redaction import Redactor, load_redactor
from remitops.knowledge.chunking import CHUNKER_VERSION, ChunkLimits
from remitops.knowledge.embed import embed_source
from remitops.knowledge.embeddings import EmbeddingProvider, check_fits, open_provider
from remitops.knowledge.github import Fetched, Limits, fetch_source
from remitops.knowledge.ingest import write as write_source
from remitops.knowledge.preparation import Preparer
from remitops.knowledge.searcher import QueryProviders
from remitops.knowledge.sources import Source, load_sources

EVAL_DATABASE = "remitops_eval"
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})
TOLERANCE = 0.05  # in Hit@8 and MRR: 3 questions in 60
DATASETS = Path("eval/datasets")
CONNECT_TIMEOUT_SECONDS = 10

_CHUNKS_READ = text(
    """
    SELECT count(*)
    FROM remitops.chunks c
    JOIN remitops.documents d ON d.id = c.document_id
    JOIN remitops.sources s ON s.id = d.source_id
    WHERE s.name = ANY(:names)
    """
)


class NotIsolated(ValueError):
    """A database the sweep must not write: not on this machine, or not the evaluation's own."""


def check_isolated(url: str) -> None:
    """Refuse any database but a local one named remitops_eval. The password is never said."""
    parsed = make_url(url)
    if parsed.host not in LOCAL_HOSTS or parsed.database != EVAL_DATABASE:
        raise NotIsolated(
            f"the sweep writes only to a database named {EVAL_DATABASE} on this machine,"
            f" not {parsed.database!r} on {parsed.host!r}"
        )


@dataclass(frozen=True)
class Setting:
    target_tokens: int
    heading_prefix: bool

    @property
    def name(self) -> str:
        return f"{self.target_tokens}-{'prefix' if self.heading_prefix else 'no-prefix'}"


# The stack's own first: the check that the isolated run answers as the stack does.
SETTINGS: tuple[Setting, ...] = tuple(
    Setting(target, prefix) for target in (500, 300, 800) for prefix in (True, False)
)


def limits_for(setting: Setting, knowledge: KnowledgeSettings) -> ChunkLimits:
    return ChunkLimits(
        target_tokens=setting.target_tokens,
        overlap=knowledge.chunk_overlap,
        merge_below_tokens=knowledge.chunk_merge_below_tokens,
        code_max_tokens=knowledge.chunk_code_max_tokens,
    )


def planned_outputs(directory: Path, name: str) -> list[Path]:
    """Each setting's report, in the order they run, then the comparison."""
    return [
        *(directory / f"{name}-{setting.name}.md" for setting in SETTINGS),
        directory / f"{name}-comparison.md",
    ]


def check_new(paths: Sequence[Path]) -> None:
    for path in paths:
        if path.exists():
            raise SystemExit(f"{path} exists: a committed report is never replaced")


@dataclass(frozen=True)
class SettingResult:
    setting: Setting
    chunks: int  # the chunks the reader could read, in the swept sources
    retrieval: tuple[RetrievalReport, ...]
    abstention: AbstentionReport


def differences(
    baseline: Mapping[str, tuple[float, float]],
    result: SettingResult,
    tolerance: float = TOLERANCE,
) -> list[str]:
    """Where a run's overall Hit@8 or MRR is further than the tolerance from the baseline's."""
    found: list[str] = []
    for mode, (hit, mrr) in baseline.items():
        report = next((r for r in result.retrieval if r.mode == mode), None)
        if report is None:
            found.append(f"{mode}: not run")
            continue
        measured = report.overall
        if abs(measured.hit_at[NDCG_K] - hit) > tolerance:
            found.append(f"{mode}: Hit@8 {measured.hit_at[NDCG_K]:.3f}, baseline {hit:.3f}")
        if abs(measured.mrr - mrr) > tolerance:
            found.append(f"{mode}: MRR {measured.mrr:.3f}, baseline {mrr:.3f}")
    return found


@dataclass(frozen=True)
class Sweep:
    """Everything a setting's run needs besides the setting."""

    sources: tuple[Source, ...]
    ingest_engine: AsyncEngine  # as the ingest role: writes the chunks and their vectors
    app_engine: AsyncEngine  # as the application: asks the questions as the reader
    http: httpx2.AsyncClient
    redactor: Redactor
    provider: EmbeddingProvider  # embeds the chunks
    provider_for: ProviderFor  # embeds the questions, as search asks for it
    provider_kind: str
    reader: Asker
    capabilities: AbstractSet[str]
    knowledge: KnowledgeSettings
    retrieval: RetrievalSettings
    retrieval_set: RetrievalSet
    abstention_set: AbstentionSet
    max_texts: int = 5000  # per source and run, as the embed job's budget
    # Each source as downloaded for the first setting. The commits are pinned, so every setting
    # chunks the same files: downloading them again only spends GitHub's hourly allowance.
    fetched: dict[str, Fetched] = field(default_factory=dict)

    async def run(self, setting: Setting) -> SettingResult:
        preparer = Preparer(
            self.redactor,
            limits_for(setting, self.knowledge),
            heading_prefix=setting.heading_prefix,
        )
        for source in self.sources:
            if source.name not in self.fetched:
                # known={}: every file, so that any chunking key can be written from it.
                self.fetched[source.name] = await fetch_source(
                    source, self.http, Limits(), known={}
                )
            # Ingestion's own write: the same re-chunking, hashing and matching of stored rows.
            async with self.ingest_engine.begin() as connection:
                await write_source(connection, self.fetched[source.name], preparer)
            await embed_source(
                source.name,
                self.ingest_engine,
                self.provider,
                provider_kind=self.provider_kind,
                max_texts=self.max_texts,
            )
        modes, abstention = await run_sets(
            self.app_engine,
            self.reader,
            self.retrieval_set,
            self.abstention_set.no_source,
            capabilities=self.capabilities,
            provider_for=self.provider_for,
            provider_kind=self.provider_kind,
            redactor=self.redactor,
            settings=self.retrieval,
        )
        return SettingResult(setting, await self._chunks_read(), modes, abstention)

    async def _chunks_read(self) -> int:
        async with as_user(
            self.app_engine,
            self.reader,
            capabilities=self.capabilities,
            statement_timeout_ms=self.retrieval.statement_timeout_ms,
        ) as connection:
            names = [source.name for source in self.sources]
            return int((await connection.execute(_CHUNKS_READ, {"names": names})).scalar_one())


# --- The command -------------------------------------------------------------------------------


def arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m remitops.evaluation.sweep", description="Compare chunk limits."
    )
    parser.add_argument("--name", required=True, help="the reports' common name")
    parser.add_argument("--baseline", type=Path, required=True, help="the report to reproduce")
    parser.add_argument("--output-dir", type=Path, default=Path("eval/reports"))
    parser.add_argument("--retrieval", type=Path, default=DATASETS / "retrieval.yaml")
    parser.add_argument("--abstention", type=Path, default=DATASETS / "abstention.yaml")
    parser.add_argument("--role", default="viewer", help="the role the questions are asked as")
    return parser.parse_args(argv)


async def sweep(args: argparse.Namespace, settings: Settings, paths: Sequence[Path]) -> bool:
    """Run every setting and write the reports. False if the baseline was not reproduced."""
    baseline = read_overall(args.baseline.read_text(encoding="utf-8"))
    retrieval_set = load_retrieval_set(args.retrieval)
    abstention_set = load_abstention_set(args.abstention)
    reader, capabilities = reader_for(args.role, settings.policy_path)
    sources = load_sources(settings.sources_path)
    ingest_engine = create_async_engine(
        settings.db.require_ingest_url().get_secret_value(),
        poolclass=NullPool,
        connect_args={"prepare_threshold": None, "connect_timeout": CONNECT_TIMEOUT_SECONDS},
    )
    app_engine = create_engine(settings.db)
    results: list[SettingResult] = []
    found: list[str] = []
    info: RunInfo | None = None
    try:
        async with httpx2.AsyncClient() as http:
            provider = await open_provider(settings.embeddings, http)
            check_fits(provider.max_input_tokens, settings.knowledge)
            run = Sweep(
                sources=sources,
                ingest_engine=ingest_engine,
                app_engine=app_engine,
                http=http,
                redactor=load_redactor(settings.redaction_path),
                provider=provider,
                provider_for=QueryProviders(settings.embeddings, http),
                provider_kind=settings.embeddings.provider,
                reader=reader,
                capabilities=capabilities,
                knowledge=settings.knowledge,
                retrieval=settings.retrieval,
                retrieval_set=retrieval_set,
                abstention_set=abstention_set,
                max_texts=settings.embeddings.max_texts_per_run,
            )
            for setting, path in zip(SETTINGS, paths, strict=False):
                result = await run.run(setting)
                results.append(result)
                corpus = await read_corpus(
                    app_engine,
                    reader,
                    capabilities=capabilities,
                    statement_timeout_ms=settings.retrieval.statement_timeout_ms,
                )
                info = RunInfo(
                    date=datetime.now(UTC),
                    model=corpus.model,
                    dimensions=corpus.dimensions,
                    chunker_version=CHUNKER_VERSION,
                    generation=corpus.generation,
                    commits={source.name: source.commit for source in sources},
                    settings=settings.retrieval,
                    reader=args.role,
                    chunking=corpus.chunking,
                    chunks=result.chunks,
                    heading_prefix=setting.heading_prefix,
                )
                write(
                    path,
                    render(
                        info,
                        retrieval_description=retrieval_set.description,
                        retrieval=result.retrieval,
                        abstention_description=abstention_set.description,
                        abstention=result.abstention,
                    ),
                )
                if setting == SETTINGS[0]:
                    found = differences(baseline, result)
                    if found:
                        break
    finally:
        await ingest_engine.dispose()
        await app_engine.dispose()
    if info is not None:
        write(
            paths[-1],
            render_comparison(
                info,
                results,
                baseline=args.baseline.name,
                differences=found,
                retrieval_description=retrieval_set.description,
                abstention_description=abstention_set.description,
            ),
        )
    return not found


def write(path: Path, report: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report, encoding="utf-8", newline="\n")  # the same bytes on Windows
    sys.stdout.write(f"wrote {path}\n")


def main(argv: Sequence[str] | None = None) -> None:
    args = arguments(argv)
    settings = get_settings()
    check_isolated(settings.db.require_ingest_url().get_secret_value())
    check_isolated(settings.db.app_url.get_secret_value())
    paths = planned_outputs(args.output_dir, args.name)
    check_new(paths)
    # Async psycopg cannot use Windows' default Proactor loop (as in audit/verify.py).
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    if not asyncio.run(sweep(args, settings, paths), loop_factory=loop_factory):
        raise SystemExit("the stack's setting did not reproduce the baseline: the sweep stopped")


if __name__ == "__main__":
    main()
