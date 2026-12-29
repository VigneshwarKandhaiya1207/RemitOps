-- What the knowledge tables hold, per source. Read-only: run as the database administrator,
-- who is not subject to row-level security, for example
--   docker exec -i remitops-postgres-1 psql -U postgres -d postgres < scripts/corpus_counts.sql
--
-- tokens is the chunker's estimate: one token per three bytes of UTF-8, rounded up. A code unit
-- over the ceiling (chunk_code_max_tokens, 1500 by default) is the one the chunker cuts in parts.

WITH units AS (
    SELECT u.document_id,
           u.id,
           ceil(octet_length(u.code) / 3.0)::int AS tokens,
           coalesce(max(l.parts), 0) AS parts
    FROM remitops.code_units u
    LEFT JOIN remitops.chunk_code_units l ON l.code_unit_id = u.id
    GROUP BY u.document_id, u.id
)
SELECT s.name                                                         AS source,
       count(DISTINCT d.id)                                           AS documents,
       (SELECT count(*) FROM remitops.sections x
          JOIN remitops.documents y ON y.id = x.document_id
         WHERE y.source_id = s.id)                                    AS sections,
       (SELECT count(*) FROM remitops.chunks x
          JOIN remitops.documents y ON y.id = x.document_id
         WHERE y.source_id = s.id)                                    AS chunks,
       count(u.id)                                                    AS code_units,
       count(u.id) FILTER (WHERE u.parts > 1)                         AS code_units_split,
       count(u.id) FILTER (WHERE u.parts = 0)                         AS code_units_unlinked,
       coalesce(max(u.tokens), 0)                                     AS largest_code_tokens
FROM remitops.sources s
LEFT JOIN remitops.documents d ON d.source_id = s.id
LEFT JOIN units u ON u.document_id = d.id
GROUP BY s.id, s.name
ORDER BY s.name;
