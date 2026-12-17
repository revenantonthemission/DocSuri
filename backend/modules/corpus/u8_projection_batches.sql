-- U8: a paper's chunks written in batches (the maintainer's decision of 2026-12-17,
-- "split the write, remove the limit", which replaces L1-74's lowered chunk limit).
--
-- An imported version's chunks are written in batches, each in a transaction of its own
-- under the owner's 3 s statement and 5 s transaction bounds, while the version stays
-- ineligible; the last transaction makes it eligible. Two changes make that possible:
--
-- 1. The version-wide words vector grows by each statement's own text. u8_search.sql's
--    insert trigger rebuilt it from every chunk of the version on each statement, so the
--    batches of a large paper grew slower as the version filled. Appending is the same
--    vector while a version's chunks are inserted in ordinal order, as every writer
--    inserts them; past tsvector's 1 MB the version keeps its distinct lexemes without
--    positions, as refresh_lexical_all does. Updates and deletes still rebuild it.
-- 2. corpus.import_progress holds one row per version whose batches are not all written:
--    the import carries on from the chunks already written, or removes them, and deletes
--    the row once the version is complete. A version with no row is complete.

CREATE FUNCTION corpus.projection_lexical_all_append() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog AS $$
DECLARE batch record;
BEGIN
  FOR batch IN SELECT version_id, string_agg(text_content, ' ' ORDER BY ordinal) AS added
                 FROM changed GROUP BY version_id LOOP
    BEGIN
      UPDATE corpus.version
         SET lexical_all = coalesce(lexical_all, ''::tsvector)
                           || to_tsvector('simple', batch.added)
       WHERE id = batch.version_id;
    EXCEPTION WHEN program_limit_exceeded THEN
      UPDATE corpus.version
         SET lexical_all = strip(coalesce(lexical_all, ''::tsvector))
                           || strip(to_tsvector('simple', batch.added))
       WHERE id = batch.version_id;
    END;
  END LOOP;
  RETURN NULL;
END $$;

DROP TRIGGER projection_lexical_all_insert ON corpus.projection;
CREATE TRIGGER projection_lexical_all_insert AFTER INSERT ON corpus.projection
  REFERENCING NEW TABLE AS changed FOR EACH STATEMENT
  EXECUTE FUNCTION corpus.projection_lexical_all_append();

REVOKE ALL ON FUNCTION corpus.projection_lexical_all_append() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION corpus.projection_lexical_all_append() TO docsuri_corpus;

CREATE TABLE corpus.import_progress (
    version_id text PRIMARY KEY REFERENCES corpus.version(id),
    chunk_count integer NOT NULL CHECK (chunk_count > 0)
);
GRANT SELECT, INSERT, DELETE ON corpus.import_progress TO docsuri_corpus;
