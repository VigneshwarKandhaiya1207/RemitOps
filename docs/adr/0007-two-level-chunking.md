# ADR-0007: Two-level chunking: small units are matched, whole sections and code blocks are read, and a fragment never drives an action

- **Status:** Accepted
- **Date:** 2026-12-25
- **Amends:** ADR-0004, rules 4 and 5 (where a code block may be cut, and what a chunk quotes)

## Context

RemitOps' agents act on what retrieval returns: a command to run, a manifest to apply, a value to check. Code blocks are therefore the most consequential text in a runbook. ADR-0004 cuts at headings and keeps blocks whole where it can, but any size limit can be exceeded, and one unit has to serve two jobs that want different sizes:

- **Matching** wants small, focused units. A 2,000-token section's embedding averages several topics and ranks below a 400-token chunk about the one the question asks.
- **Reading** wants complete units. A manifest missing half its spec, or step 4 without the `NAMESPACE` set in step 2, looks complete and is wrong. For an agent that acts, this is worse than no evidence.

What the first real ingestion (1,793 chunks from 448 documents) showed:

- In `HCOGoldenImageWithNoSupportedArchitecture.md`, a YAML block inside numbered step 3 is cut between two chunks, with no fence on either side of the cut. The splitter treats a long list item as prose and does not see the code inside it.
- Retrieval that returns one of those chunks and not the other hands the agent half a manifest. Nothing downstream would notice.
- About 865 fenced code blocks sit in 695 chunks; 56 of the 211 Kubernetes chunks also hold Hugo shortcodes (`{{< note >}}`, `{{< glossary_tooltip … >}}`), which are markup, not text a reader sees.

## Decision

**Index small units for matching; read whole parents; decide the expansion in code; and refuse to act on anything incomplete.**

### What is stored

Every unit is cut from the document after redaction (ADR-0005) and rendering (rule 8). Each line of a unit is text from that document, so a citation can quote it.

| Unit | What it is | Embedded and in full text | Read |
|---|---|---|---|
| **Section** (parent) | The text under one heading, levels 1 to 3, as ADR-0004 rule 1 finds it | No | When a hit falls in a procedure (rule 5) |
| **Chunk** (child) | As ADR-0004: heading-aware, about 500 tokens, carrying its heading path | Yes | Expanded first (rule 5) |
| **Code unit** | One code block, **whole**, with its context: the heading path, the first line of the step it sits in, the lead-in paragraph before it that ends in a colon, and the output block after it if that one is introduced as output | Yes | Always whole |

Each chunk records its section. A chunk that holds all or part of a code block records that block's code unit.

### The rules

1. **Code is cut rarely.** Inside a chunk, a code block stays whole up to `code_max_tokens` (a setting, 1,500 by default, under the embedding model's input limit less the heading prefix), even past the chunk target. Only a block larger than that is split for embedding. Its code unit stays whole regardless, embedded from its leading part if the model cannot take all of it.
2. **A split is recorded, never implied.** Every piece of a split block stores `split_group`, `part` and `parts`, so "2 of 3" is data, not something inferred from ordinals.
3. **Cut points follow the code's own structure.** In order:
   - YAML and JSON: at the shallowest indentation first, and at `---` document separators, so each piece holds whole subtrees.
   - Shell: between commands, never inside a `\` continuation or a heredoc.
   - Any code: at blank lines, then at line breaks.
   - A single line is never cut. A line larger than the limit is kept whole, over the limit, and the unit is flagged oversized.
4. **What belongs together stays together.**
   - A paragraph or step line ending in a colon stays in the chunk of the block after it ("To disable it, run:").
   - A command block and the output block that follows it as its expected output are kept together: the output is how a step is verified.
   - A long numbered step is split at its own children: paragraphs, code blocks and sub-steps. Each later piece starts with the step's first line, as a split table repeats its header.
   - Each tab of a tabbed block (Linux and macOS variants) keeps its label with its code.
5. **Reading is at the parent, decided in code, not by the model.** A search hit is expanded before anything reads it:
   - A hit on a code unit, or on a chunk holding part of a block, returns the **whole block** (its code unit).
   - A hit inside a numbered procedure returns its **section from the start through the matched step**, in order, so earlier steps' variables come with it.
   - Any other hit returns the chunk.
   - When a chunk and its code unit both match, they are returned once, at the better score.
6. **Incomplete evidence cannot drive an action.** Expansions must fit the context budget. If one does not, its evidence is marked **incomplete**. The evidence gate (design §7) lets incomplete evidence support an answer, flagged as partial and with citations, but never a tool call or an action proposal. Whether evidence is complete is set by the retrieval code, never by the model.
7. **The rest of the pipeline treats every unit as it treats chunks.**
   - Sections and code units carry their document's row-level security.
   - They are matched to the stored ones by content hash when a document is chunked again, so unchanged units keep their IDs and embeddings (ADR-0005).
   - The retrieval cache holds their IDs only, and every hit is read again under row-level security (ADR-0006).
8. **Rendering is part of chunking.** Hugo shortcodes are rendered before cutting:
   - paired tags are removed and their text kept;
   - a shortcode with a `text` argument becomes that text;
   - `ref` becomes the file it names;
   - unknown shortcodes lose their tags.

   Go and Helm templates (`{{ .Values.x }}`) are text and are left alone. Rendering depends only on the text, so it is covered by the chunker version: a change re-chunks every document.

### Changes to ADR-0004

- **Rule 4** said a section is never split inside a fenced code block or a numbered step. Rules 1 to 4 here replace that, with a ceiling, recorded splits, structural cut points and step splitting.
- **Rule 5** cut a large code block at blank lines and then at lines. Its order is now rule 3's.
- **What may be repeated in a chunk:** fences and a table's header, plus, with this ADR, a step's first line.
- **What a chunk quotes:** "text from the document" becomes "text from the rendered, redacted document".

## Consequences

- An agent never reads part of a code block or a procedure. The guarantee does not depend on the chunk size, on what the model infers, or on how retrieval ranked the parts.
- Matching stays precise: chunks and code units are small, and a query that names a manifest field or a command can match the code itself, not only the prose near it.
- **More embeddings:** roughly one per code block, about 865 on the current corpus, on top of 1,793 chunks, so about 50% more. A one-off cost per change, since unchanged units are reused.
- **More storage:** the section text, which is smaller than the documents.
- **More retrieval code:** expansion, deduplication and the budget check, all in one place and covered by golden tests.
- Larger reads: a procedure hit may return several steps. The context budget, and the incomplete flag, bound this.
- One migration adds sections, code units and the links from chunks, with row-level security; another may follow when embeddings start (S2-7).
- The chunker's snapshot and its property tests are extended:
  - the pieces of a split group, joined without their repeated fences, give exactly the original block;
  - no chunk has an unbalanced fence;
  - every corner case in rules 3 and 4 has a fixture.
- After each real run, a corpus check lists every split code block, so that splits stay rare and are reviewed.
- `code_max_tokens`, and expanding to "the section through the matched step" rather than the whole section, are **starting choices, not findings.** The retrieval evaluation compares them on the golden questions (ADR-0004's evaluation, extended).
- The work is split: S2-6f stores sections and code units and applies rules 1 to 4 and 8; S2-7 embeds code units; S2-8 and S2-9 build rules 5 and 6.

## Alternatives considered

- **One level, with bigger chunks.** This blurs the embeddings and still cuts blocks larger than the limit. Rejected.
- **More overlap between chunks.** It duplicates text and still cannot guarantee a block is whole, because overlap is a fixed width while blocks are not. Rejected.
- **Expanding each hit by one chunk either side.** The window follows ordinals, not structure: it misses the third part of a block split in three, and adds unrelated text. Rejected in favour of the recorded `split_group` and the section link.
- **Indexing whole sections only.** Reads are complete, but matching is too coarse for long runbooks. Rejected, though sections are kept as the parents.
- **LLM-written context or summaries for each chunk ("contextual retrieval").** It costs a model call per chunk at every re-chunk and is not deterministic. The heading path, the step's first line and the lead-in do the same job deterministically. Deferred: it could be evaluated later as an extra representation.
- **Late chunking (embedding the whole document, then pooling per chunk).** It needs a long-context embedding model and ties the design to it, while the embedding provider must stay pluggable. Rejected for now.
- **Leaving completeness to the model's judgement.** A model cannot see what was not retrieved, and must not police its own evidence (ADR-0001). Rejected.
