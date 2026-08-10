ALTER TABLE rag_releases
    ADD COLUMN IF NOT EXISTS manifest_sha256 text,
    ADD COLUMN IF NOT EXISTS document_embedding_profile text;

DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conrelid = to_regclass('public.rag_releases')
          AND conname = 'rag_releases_manifest_identity_format'
          AND contype = 'c'
    ) THEN
        ALTER TABLE rag_releases
            ADD CONSTRAINT rag_releases_manifest_identity_format CHECK (
                (
                    manifest_sha256 IS NULL
                    AND document_embedding_profile IS NULL
                )
                OR (
                    manifest_sha256 ~ '^[0-9a-f]{64}$'
                    AND document_embedding_profile <> ''
                )
            );
    END IF;
END
$migration$;

CREATE OR REPLACE FUNCTION enforce_release_manifest_identity()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.manifest_sha256 IS NULL
           OR NEW.manifest_sha256 !~ '^[0-9a-f]{64}$'
           OR NEW.document_embedding_profile IS NULL
           OR NEW.document_embedding_profile = '' THEN
            RAISE EXCEPTION 'new release requires verified manifest identity';
        END IF;
        RETURN NEW;
    END IF;

    IF NEW.expected_movies IS DISTINCT FROM OLD.expected_movies
       OR NEW.expected_assets IS DISTINCT FROM OLD.expected_assets
       OR NEW.expected_metadata_passages IS DISTINCT FROM OLD.expected_metadata_passages
       OR NEW.expected_documents IS DISTINCT FROM OLD.expected_documents
       OR NEW.expected_pdf_passages IS DISTINCT FROM OLD.expected_pdf_passages
       OR NEW.embedding_model IS DISTINCT FROM OLD.embedding_model
       OR NEW.embedding_dimension IS DISTINCT FROM OLD.embedding_dimension
       OR NEW.generation_model IS DISTINCT FROM OLD.generation_model
       OR NEW.access_mode IS DISTINCT FROM OLD.access_mode THEN
        RAISE EXCEPTION 'release contract is immutable';
    END IF;

    IF OLD.manifest_sha256 IS NULL
       AND OLD.document_embedding_profile IS NULL THEN
        IF NEW.manifest_sha256 IS NULL
           OR NEW.manifest_sha256 !~ '^[0-9a-f]{64}$'
           OR NEW.document_embedding_profile IS NULL
           OR NEW.document_embedding_profile = '' THEN
            RAISE EXCEPTION 'legacy release identity claim must be complete';
        END IF;
        RETURN NEW;
    END IF;

    IF NEW.manifest_sha256 IS DISTINCT FROM OLD.manifest_sha256
       OR NEW.document_embedding_profile IS DISTINCT FROM OLD.document_embedding_profile THEN
        RAISE EXCEPTION 'release manifest identity is immutable';
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS rag_releases_manifest_identity_immutable ON rag_releases;

CREATE TRIGGER rag_releases_manifest_identity_immutable
    BEFORE INSERT OR UPDATE ON rag_releases
    FOR EACH ROW EXECUTE FUNCTION enforce_release_manifest_identity();
