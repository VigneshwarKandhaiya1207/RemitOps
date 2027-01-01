# Chunk limits compared

| Run | |
|---|---|
| Date (UTC) | 2027-01-01T19:05:17Z |
| Embedding model | text-embedding-3-small (1536 dimensions) |
| Chunker version | 5 |
| Source `kubernetes-debugging` | commit `1f2ee10414166b51c494e4a6fb90a74056c2b455` |
| Source `openshift-runbooks` | commit `dbe71e8ede3341f9db8714a91b4e6a04d587b527` |
| Source `prometheus-operator-runbooks` | commit `a685d14cf5128bb30e2bf935c3983decd772d885` |
| Retrieval settings | `top_k=8 k_candidates=50 rrf_k=60 weight_vector=1.0 weight_text=1.0 min_relevance={'text-embedding-3-small': 0.5} min_sources=1` |
| Asked as | viewer, under row-level security, with no cache |

## Question sets

- **Retrieval:** 60 questions over the three real sources, 20 each (10 asked by name, 10 by symptom). Each names the document that answers it and quotes the answering sentences. Written by a model, reviewed by a person.
- **Abstention:** 24 operations questions on tools and services outside the corpus (message brokers, databases, cloud services, CI, service meshes), none answered by its documents. Written by a model, reviewed by a person.

## What changed between settings

Only the chunk target and whether the heading prefix is embedded. The overlap, the merge floor and the code ceiling are the same in every setting, and full text indexes the headings in every setting: the prefix switch changes only the text that is embedded. Each setting chunked the same sources again, in one database of its own.

## Reproduction

500-prefix reproduced the baseline (`2027-01-01-baseline.md`) within 0.05 in Hit@8 and MRR, in every mode, so the isolated database answers as the stack's does.

## Retrieval

| Setting | Mode | Chunks | Hit@1 | Hit@5 | Hit@8 | MRR | nDCG@8 |
|---|---|---|---|---|---|---|---|
| 500-prefix | hybrid | 1,783 | 0.417 | 0.783 | 0.833 | 0.562 | 0.629 |
| 500-prefix | vector | 1,783 | 0.650 | 0.933 | 0.950 | 0.768 | 0.810 |
| 500-prefix | text | 1,783 | 0.150 | 0.350 | 0.417 | 0.229 | 0.272 |
| 500-no-prefix | hybrid | 1,783 | 0.400 | 0.750 | 0.817 | 0.540 | 0.603 |
| 500-no-prefix | vector | 1,783 | 0.467 | 0.800 | 0.817 | 0.592 | 0.648 |
| 500-no-prefix | text | 1,783 | 0.150 | 0.333 | 0.417 | 0.228 | 0.271 |
| 300-prefix | hybrid | 2,188 | 0.483 | 0.800 | 0.883 | 0.619 | 0.683 |
| 300-prefix | vector | 2,188 | 0.567 | 0.850 | 0.917 | 0.697 | 0.751 |
| 300-prefix | text | 2,188 | 0.233 | 0.417 | 0.467 | 0.316 | 0.353 |
| 300-no-prefix | hybrid | 2,188 | 0.417 | 0.750 | 0.783 | 0.550 | 0.608 |
| 300-no-prefix | vector | 2,188 | 0.433 | 0.783 | 0.817 | 0.563 | 0.625 |
| 300-no-prefix | text | 2,188 | 0.233 | 0.417 | 0.483 | 0.315 | 0.356 |
| 800-prefix | hybrid | 1,656 | 0.450 | 0.833 | 0.900 | 0.597 | 0.671 |
| 800-prefix | vector | 1,656 | 0.600 | 0.900 | 0.933 | 0.731 | 0.782 |
| 800-prefix | text | 1,656 | 0.150 | 0.300 | 0.450 | 0.232 | 0.283 |
| 800-no-prefix | hybrid | 1,656 | 0.383 | 0.750 | 0.833 | 0.523 | 0.598 |
| 800-no-prefix | vector | 1,656 | 0.433 | 0.800 | 0.833 | 0.583 | 0.645 |
| 800-no-prefix | text | 1,656 | 0.150 | 0.300 | 0.450 | 0.229 | 0.281 |

### By style

| Setting | Mode | Style | Hit@8 | MRR |
|---|---|---|---|---|
| 500-prefix | hybrid | name | 1.000 | 0.729 |
| 500-prefix | hybrid | symptom | 0.667 | 0.394 |
| 500-prefix | vector | name | 1.000 | 0.917 |
| 500-prefix | vector | symptom | 0.900 | 0.620 |
| 500-prefix | text | name | 0.533 | 0.378 |
| 500-prefix | text | symptom | 0.300 | 0.081 |
| 500-no-prefix | hybrid | name | 0.833 | 0.660 |
| 500-no-prefix | hybrid | symptom | 0.800 | 0.420 |
| 500-no-prefix | vector | name | 0.900 | 0.672 |
| 500-no-prefix | vector | symptom | 0.733 | 0.513 |
| 500-no-prefix | text | name | 0.533 | 0.378 |
| 500-no-prefix | text | symptom | 0.300 | 0.079 |
| 300-prefix | hybrid | name | 1.000 | 0.781 |
| 300-prefix | hybrid | symptom | 0.767 | 0.456 |
| 300-prefix | vector | name | 1.000 | 0.861 |
| 300-prefix | vector | symptom | 0.833 | 0.533 |
| 300-prefix | text | name | 0.600 | 0.404 |
| 300-prefix | text | symptom | 0.333 | 0.229 |
| 300-no-prefix | hybrid | name | 0.800 | 0.687 |
| 300-no-prefix | hybrid | symptom | 0.767 | 0.412 |
| 300-no-prefix | vector | name | 0.933 | 0.659 |
| 300-no-prefix | vector | symptom | 0.700 | 0.468 |
| 300-no-prefix | text | name | 0.600 | 0.408 |
| 300-no-prefix | text | symptom | 0.367 | 0.223 |
| 800-prefix | hybrid | name | 1.000 | 0.776 |
| 800-prefix | hybrid | symptom | 0.800 | 0.419 |
| 800-prefix | vector | name | 1.000 | 0.900 |
| 800-prefix | vector | symptom | 0.867 | 0.563 |
| 800-prefix | text | name | 0.567 | 0.367 |
| 800-prefix | text | symptom | 0.333 | 0.096 |
| 800-no-prefix | hybrid | name | 0.867 | 0.662 |
| 800-no-prefix | hybrid | symptom | 0.800 | 0.385 |
| 800-no-prefix | vector | name | 0.933 | 0.686 |
| 800-no-prefix | vector | symptom | 0.733 | 0.480 |
| 800-no-prefix | text | name | 0.533 | 0.357 |
| 800-no-prefix | text | symptom | 0.367 | 0.101 |

## Abstention

| Setting | Precision | Recall | Answerable answered |
|---|---|---|---|
| 500-prefix | 0.880 | 0.917 | 57 of 60 |
| 500-no-prefix | 0.846 | 0.917 | 56 of 60 |
| 300-prefix | 0.913 | 0.875 | 58 of 60 |
| 300-no-prefix | 0.875 | 0.875 | 57 of 60 |
| 800-prefix | 0.917 | 0.917 | 58 of 60 |
| 800-no-prefix | 0.846 | 0.917 | 56 of 60 |
