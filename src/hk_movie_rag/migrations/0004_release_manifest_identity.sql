ALTER TABLE rag_releases
    ADD COLUMN IF NOT EXISTS manifest_sha256 text,
    ADD COLUMN IF NOT EXISTS document_embedding_profile text,
    ADD COLUMN IF NOT EXISTS contract_json jsonb;

CREATE OR REPLACE FUNCTION public.rag_release_manifest_identity_v2_is_valid(
    manifest_sha256_value text,
    document_embedding_profile_value text,
    contract_json_value jsonb
)
RETURNS boolean
LANGUAGE sql
IMMUTABLE
AS $function$
SELECT (
    manifest_sha256_value IS NULL
    AND document_embedding_profile_value IS NULL
    AND contract_json_value IS NULL
) OR (
    manifest_sha256_value IS NOT NULL
    AND (manifest_sha256_value ~ '^[0-9a-f]{64}$') IS TRUE
    AND document_embedding_profile_value IS NOT NULL
    AND document_embedding_profile_value <> ''
    AND (
        contract_json_value IS NULL
        OR (
            contract_json_value IS NOT NULL
            AND jsonb_typeof(contract_json_value) = 'object'
        )
    )
);
$function$;

ALTER TABLE rag_releases
    DROP CONSTRAINT IF EXISTS rag_releases_manifest_identity_format;

ALTER TABLE rag_releases
    ADD CONSTRAINT rag_releases_manifest_identity_format CHECK (
        public.rag_release_manifest_identity_v2_is_valid(
            manifest_sha256, document_embedding_profile, contract_json
        )
    );

CREATE OR REPLACE FUNCTION public.enforce_release_manifest_identity()
RETURNS trigger
LANGUAGE plpgsql
AS $function$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NOT public.rag_release_manifest_identity_v2_is_valid(
            NEW.manifest_sha256,
            NEW.document_embedding_profile,
            NEW.contract_json
        ) OR NEW.contract_json IS NULL THEN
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
       AND OLD.document_embedding_profile IS NULL
       AND OLD.contract_json IS NULL THEN
        IF NOT public.rag_release_manifest_identity_v2_is_valid(
            NEW.manifest_sha256,
            NEW.document_embedding_profile,
            NEW.contract_json
        ) OR NEW.contract_json IS NULL THEN
            RAISE EXCEPTION 'legacy release identity claim must be complete';
        END IF;
        RETURN NEW;
    END IF;

    IF OLD.manifest_sha256 IS NOT NULL
       AND OLD.document_embedding_profile IS NOT NULL
       AND OLD.contract_json IS NULL
       AND NEW.manifest_sha256 IS NOT DISTINCT FROM OLD.manifest_sha256
       AND NEW.document_embedding_profile IS NOT DISTINCT FROM OLD.document_embedding_profile
       AND NEW.contract_json IS NOT NULL
       AND public.rag_release_manifest_identity_v2_is_valid(
           NEW.manifest_sha256,
           NEW.document_embedding_profile,
           NEW.contract_json
       ) THEN
        RETURN NEW;
    END IF;

    IF NEW.manifest_sha256 IS DISTINCT FROM OLD.manifest_sha256
       OR NEW.document_embedding_profile IS DISTINCT FROM OLD.document_embedding_profile
       OR NEW.contract_json IS DISTINCT FROM OLD.contract_json THEN
        RAISE EXCEPTION 'release manifest identity is immutable';
    END IF;
    RETURN NEW;
END;
$function$;

DROP TRIGGER IF EXISTS rag_releases_manifest_identity_immutable ON rag_releases;

CREATE TRIGGER rag_releases_manifest_identity_immutable
    BEFORE INSERT OR UPDATE ON rag_releases
    FOR EACH ROW EXECUTE FUNCTION public.enforce_release_manifest_identity();
