# ADR-0004: Runbooks are chunked at their headings, within a size limit, and every chunk carries its heading path

- **Status:** Accepted
- **Amended by:** ADR-0007 (rules 4 and 5: where a code block may be cut, and what a chunk quotes)
- **Date:** 2026-12-24

## Context

Retrieval finds chunks, not documents, so where a document is cut decides what a search can find. A chunk that mixes two topics produces a vector that matches neither well. A chunk cut off from its topic ("check the image pull secret and restart") matches nothing useful.

The corpus is written by people who already divided it into meaningful sections. These sizes were measured at the pinned commits in `sources/sources.yaml`; token counts are estimates, at about four characters a token:

| Source | Files | Average size | Shape |
|---|---|---|---|
| `prometheus-operator/runbooks` | 117 | about 230 tokens | Short runbooks: Meaning, Impact, Diagnosis, Mitigation |
| `openshift/runbooks` | 318 | about 630 tokens | The same four sections, often with command blocks |
| `kubernetes/website`, debugging tasks | 22 | about 1,900 tokens | Long task pages with numbered steps and many code blocks |

A question such as "how do I fix KubePodCrashLooping?" is answered by one section of one runbook. Operational text also has parts that must never be split: a command, a code block, a numbered step.

Other forces:

- **Chunking must be deterministic.** An unchanged document is skipped and an unchanged chunk keeps its embedding (ADR-0005). Both depend on the same input always producing the same chunks.
- **Embedding models have input limits.** OpenAI's embedding models accept about 8,000 tokens; many Hugging Face models accept only 512. A model silently truncates longer input, so the end of the chunk is never searched.
- **Retrieval is hybrid** (vectors and full text, fused by RRF). Exact alert names are found by full text even when a vector blurs them.

## Decision

The chunker follows these rules, in order:

1. **Split at headings**, levels 1 to 3. Each section is a candidate chunk.
2. **Every chunk carries its full heading path**, from the document title down to its own section: for example `Debug Pods › Debugging a Pod › My pod stays pending`. This includes every piece of a section that had to be split, so no chunk loses its topic.
3. **A section within the size limit stays whole.** Very short neighbouring sections under the same parent heading are merged, up to the limit, so that a one-line "Impact" does not become a chunk of its own.
4. **A section over the limit is split** at paragraphs, then list items, then sentences. It is **never split inside a fenced code block or a numbered step.** Consecutive pieces overlap by about 15%, so a step cut at a boundary is still readable. The overlap is **only between pieces of one section, never across a heading.**
5. **A block larger than the limit** is split inside it: a code block at blank lines, then at lines, each piece fenced again; a table between rows, under its repeated header; prose between sentences. A single word larger than the limit is kept whole, never cut.
6. **The size limit comes from the active embedding model**: its input limit minus the length of the heading prefix. It is never a fixed number in the code. The starting target is about 500 tokens. Until an embedding model is active, tokens are estimated high, at one per three bytes of UTF-8.
7. **The heading path is stored apart from the text.** `chunks.heading_path` holds it, and `chunks.content` holds the section text alone, so a citation does not repeat the heading inside the quotation. The prefix (title and heading path) is added in front of the text **when the chunk is embedded and when it is indexed for full-text search**, so both halves of hybrid search use it. Citations show it as "Runbook › Section".
8. **The chunker has a version.** It is part of `retrieval_cfg_hash` (design §7.1) and is stored on each document (ADR-0005), so changing the rules re-chunks every document. A recorded snapshot of the chunker's output on sample runbooks fails any change in that output until the version is raised.

The 500-token target and the 15% overlap are **starting values, not findings.** The retrieval evaluation compares limits of 300, 500 and 800 tokens, with and without the heading prefix, on the golden questions, and the result is recorded under `eval/reports/`. The values change only on that evidence.

## Consequences

- Chunks match how runbooks are written, so a section answers a question whole and the citation points at a named section.
- No chunk crosses a heading or splits a command, which tests can check on every fixture.
- Chunks vary in size, from a merged few lines to the limit. Search must not assume equal sizes; the evaluation measures whether small chunks are under-ranked.
- A Markdown file with no headings becomes one section, split by rule 4. This is the same as recursive splitting, so quality falls back to the common approach rather than failing.
- The full-text column is generated from `content` only today (migration 0004). It must change to cover the title and heading path, and a generated column accepts only immutable expressions, so the chunking story must decide how (a generated column over a stored heading text, or a column the ingest role writes).
- The rules are ours to maintain. Library splitters (LangChain's Markdown header splitter and recursive splitter) may be used inside the implementation, but the tests specify the behaviour, not the library.

## Alternatives considered

- **Fixed-size windows** (every N tokens, with overlap): simple and predictable, but they cut steps, commands and code blocks in half, and put the end of Diagnosis and the start of Mitigation in one chunk. Rejected.
- **Recursive splitting alone** (paragraphs, then lines, then sentences): respects paragraphs but not what a heading means, and loses the topic of every piece after the first. Kept only as rule 4, inside a section that is too long.
- **Semantic chunking** (cut where the embedding similarity of consecutive sentences drops): costs embedding calls at ingest, and the cuts depend on the embedding model, so switching models would also change the chunks and invalidate every stored chunk. Headings already mark where the topic changes. Rejected.
- **One chunk per document:** works for the short prometheus-operator runbooks, but a 1,900-token page becomes one blurred vector that may exceed a model's input limit and fills the answering model's context. Rejected.
- **Parent-child retrieval** (search small chunks, return their whole section): a real improvement for long sections, at the cost of a second level of chunks. Deferred until the evaluation shows that long sections are answered badly.
- **Contextual retrieval** (a model writes a short context sentence for each chunk before it is embedded): published results show better retrieval, but it costs a model call per chunk, sends every chunk to a model, and the output is not deterministic, which breaks ADR-0005's reuse of unchanged chunks. The heading prefix is the deterministic version of the same idea. Deferred, as an evaluation experiment.
- **Model-decided chunks:** expensive, not reproducible, and unreviewable. Rejected.
