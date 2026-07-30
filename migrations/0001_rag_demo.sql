CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE rag_releases (
    release_id text PRIMARY KEY,
    status text NOT NULL CHECK (status IN ('loading', 'active', 'failed')),
    expected_movies integer NOT NULL CHECK (expected_movies >= 0),
    expected_assets integer NOT NULL CHECK (expected_assets >= 0),
    expected_metadata_passages integer NOT NULL CHECK (expected_metadata_passages >= 0),
    expected_documents integer NOT NULL CHECK (expected_documents >= 0),
    expected_pdf_passages integer NOT NULL CHECK (expected_pdf_passages >= 0),
    embedding_model text NOT NULL,
    embedding_dimension integer NOT NULL CHECK (embedding_dimension = 768),
    generation_model text NOT NULL,
    access_mode text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    activated_at timestamptz
);

CREATE TABLE ingestion_runs (
    release_id text NOT NULL REFERENCES rag_releases(release_id) ON DELETE RESTRICT,
    run_id text NOT NULL,
    status text NOT NULL CHECK (status IN ('running', 'complete', 'failed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    PRIMARY KEY (release_id, run_id)
);

CREATE TABLE movies (
    release_id text NOT NULL REFERENCES rag_releases(release_id) ON DELETE RESTRICT,
    movie_id text NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY (release_id, movie_id)
);

CREATE TABLE media_assets (
    release_id text NOT NULL,
    asset_id text NOT NULL,
    movie_id text NOT NULL,
    asset_type text NOT NULL,
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    original_object_uri text NOT NULL,
    derived_object_uri text NOT NULL,
    is_primary boolean NOT NULL DEFAULT false,
    payload jsonb NOT NULL,
    PRIMARY KEY (release_id, asset_id),
    FOREIGN KEY (release_id, movie_id) REFERENCES movies(release_id, movie_id) ON DELETE RESTRICT
);

CREATE UNIQUE INDEX media_assets_one_primary_poster_per_movie
    ON media_assets (release_id, movie_id)
    WHERE is_primary AND asset_type = 'poster';

CREATE TABLE movie_documents (
    release_id text NOT NULL,
    document_id text NOT NULL,
    movie_id text NOT NULL,
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    source_filename text NOT NULL,
    rights_status text NOT NULL,
    quality_status text NOT NULL,
    payload jsonb NOT NULL,
    PRIMARY KEY (release_id, document_id),
    FOREIGN KEY (release_id, movie_id) REFERENCES movies(release_id, movie_id) ON DELETE RESTRICT
);

CREATE TABLE document_chunks (
    release_id text NOT NULL,
    passage_id text NOT NULL,
    movie_id text NOT NULL,
    document_id text,
    passage_kind text NOT NULL CHECK (passage_kind IN ('metadata', 'pdf')),
    page_number integer NOT NULL CHECK (page_number >= 0),
    body text NOT NULL,
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    embedding vector(768),
    PRIMARY KEY (release_id, passage_id),
    FOREIGN KEY (release_id, movie_id) REFERENCES movies(release_id, movie_id) ON DELETE RESTRICT,
    FOREIGN KEY (release_id, document_id) REFERENCES movie_documents(release_id, document_id) ON DELETE RESTRICT,
    CHECK ((passage_kind = 'metadata' AND document_id IS NULL AND page_number = 0)
        OR (passage_kind = 'pdf' AND document_id IS NOT NULL AND page_number > 0))
);

CREATE INDEX document_chunks_embedding_hnsw
    ON document_chunks USING hnsw (embedding vector_cosine_ops)
    WHERE embedding IS NOT NULL;

CREATE FUNCTION reject_content_hash_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.content_sha256 <> OLD.content_sha256 THEN
        RAISE EXCEPTION 'content hash is immutable';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER media_assets_content_hash_immutable
    BEFORE UPDATE OF content_sha256 ON media_assets
    FOR EACH ROW EXECUTE FUNCTION reject_content_hash_change();

CREATE TRIGGER movie_documents_content_hash_immutable
    BEFORE UPDATE OF content_sha256 ON movie_documents
    FOR EACH ROW EXECUTE FUNCTION reject_content_hash_change();

CREATE TRIGGER document_chunks_content_hash_immutable
    BEFORE UPDATE OF content_sha256 ON document_chunks
    FOR EACH ROW EXECUTE FUNCTION reject_content_hash_change();
