ALTER TABLE ingestion_runs
    ADD COLUMN run_kind text NOT NULL DEFAULT 'rag_release'
        CHECK (run_kind IN ('rag_release', 'kg_projection')),
    ADD COLUMN projection_id text,
    ADD CONSTRAINT ingestion_runs_graph_projection_required CHECK (
        run_kind <> 'kg_projection' OR projection_id IS NOT NULL
    );

CREATE TABLE kg_projections (
    projection_id text PRIMARY KEY,
    rag_release_id text NOT NULL REFERENCES rag_releases(release_id) ON DELETE RESTRICT,
    schema_version text NOT NULL,
    release_manifest_file_sha256 text NOT NULL
        CHECK (release_manifest_file_sha256 ~ '^[0-9a-f]{64}$'),
    upstream_source_manifest_sha256 text NOT NULL
        CHECK (upstream_source_manifest_sha256 ~ '^[0-9a-f]{64}$'),
    movies_artifact_sha256 text NOT NULL
        CHECK (movies_artifact_sha256 ~ '^[0-9a-f]{64}$'),
    rag_config_sha256 text NOT NULL CHECK (rag_config_sha256 ~ '^[0-9a-f]{64}$'),
    rag_movie_set_sha256 text NOT NULL CHECK (rag_movie_set_sha256 ~ '^[0-9a-f]{64}$'),
    normalization_policy_sha256 text NOT NULL
        CHECK (normalization_policy_sha256 ~ '^[0-9a-f]{64}$'),
    recommendation_policy_sha256 text NOT NULL
        CHECK (recommendation_policy_sha256 ~ '^[0-9a-f]{64}$'),
    projection_digest text NOT NULL UNIQUE CHECK (projection_digest ~ '^[0-9a-f]{64}$'),
    expected_counts jsonb NOT NULL,
    actual_counts jsonb,
    status text NOT NULL CHECK (status IN ('loading', 'active', 'failed')),
    created_at timestamptz NOT NULL DEFAULT now(),
    activated_at timestamptz,
    UNIQUE (projection_id, rag_release_id),
    CHECK (
        (status = 'active' AND actual_counts IS NOT NULL AND activated_at IS NOT NULL)
        OR (status IN ('loading', 'failed') AND activated_at IS NULL)
    )
);

CREATE TABLE kg_entities (
    projection_id text NOT NULL,
    rag_release_id text NOT NULL,
    entity_id text NOT NULL,
    entity_type text NOT NULL CHECK (entity_type IN ('movie', 'person', 'genre')),
    canonical_label text NOT NULL CHECK (canonical_label <> ''),
    canonical_key text NOT NULL CHECK (canonical_key <> ''),
    identity_status text NOT NULL CHECK (identity_status IN ('authoritative', 'name_only')),
    movie_payload_sha256 text CHECK (
        movie_payload_sha256 IS NULL OR movie_payload_sha256 ~ '^[0-9a-f]{64}$'
    ),
    evidence_set_sha256 text CHECK (
        evidence_set_sha256 IS NULL OR evidence_set_sha256 ~ '^[0-9a-f]{64}$'
    ),
    payload jsonb NOT NULL,
    PRIMARY KEY (projection_id, entity_id),
    FOREIGN KEY (projection_id, rag_release_id)
        REFERENCES kg_projections(projection_id, rag_release_id) ON DELETE RESTRICT,
    CHECK (
        (entity_type = 'movie'
            AND entity_id LIKE 'movie:%'
            AND identity_status = 'authoritative'
            AND movie_payload_sha256 IS NOT NULL
            AND evidence_set_sha256 IS NULL
            AND jsonb_typeof(payload) = 'object'
            AND payload ? 'movie_id')
        OR (entity_type = 'person'
            AND entity_id LIKE 'person-name:%'
            AND identity_status = 'name_only'
            AND movie_payload_sha256 IS NULL
            AND evidence_set_sha256 IS NOT NULL
            AND payload = '{}'::jsonb)
        OR (entity_type = 'genre'
            AND entity_id LIKE 'genre:%'
            AND identity_status = 'authoritative'
            AND movie_payload_sha256 IS NULL
            AND evidence_set_sha256 IS NOT NULL
            AND payload = '{}'::jsonb)
    )
);

CREATE TABLE kg_aliases (
    projection_id text NOT NULL,
    alias_id text NOT NULL CHECK (alias_id ~ '^[0-9a-f]{64}$'),
    entity_id text NOT NULL,
    source_label text NOT NULL CHECK (source_label <> ''),
    normalized_exact_key text NOT NULL CHECK (normalized_exact_key <> ''),
    simplified_query_key text NOT NULL CHECK (simplified_query_key <> ''),
    source_fields text[] NOT NULL,
    occurrence_count integer NOT NULL CHECK (occurrence_count > 0),
    source_occurrences jsonb NOT NULL,
    evidence_set_sha256 text NOT NULL CHECK (evidence_set_sha256 ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (projection_id, alias_id),
    FOREIGN KEY (projection_id, entity_id)
        REFERENCES kg_entities(projection_id, entity_id) ON DELETE RESTRICT,
    CHECK (cardinality(source_fields) > 0),
    CHECK (jsonb_typeof(source_occurrences) = 'array'),
    CHECK (jsonb_array_length(source_occurrences) = occurrence_count)
);

CREATE TABLE kg_edges (
    projection_id text NOT NULL,
    edge_id text NOT NULL CHECK (edge_id ~ '^[0-9a-f]{64}$'),
    rag_release_id text NOT NULL,
    subject_entity_id text NOT NULL,
    predicate text NOT NULL
        CHECK (predicate IN ('DIRECTED_BY', 'WRITTEN_BY', 'ACTED_IN', 'HAS_GENRE')),
    object_entity_id text NOT NULL,
    source_movie_id text NOT NULL,
    source_field text NOT NULL
        CHECK (source_field IN ('director', 'screenwriter', 'cast', 'genre')),
    source_value_sha256 text NOT NULL CHECK (source_value_sha256 ~ '^[0-9a-f]{64}$'),
    source_token_positions integer[] NOT NULL,
    occurrence_count integer NOT NULL CHECK (occurrence_count > 0),
    edge_payload_sha256 text NOT NULL CHECK (edge_payload_sha256 ~ '^[0-9a-f]{64}$'),
    PRIMARY KEY (projection_id, edge_id),
    FOREIGN KEY (projection_id, rag_release_id)
        REFERENCES kg_projections(projection_id, rag_release_id) ON DELETE RESTRICT,
    FOREIGN KEY (projection_id, subject_entity_id)
        REFERENCES kg_entities(projection_id, entity_id) ON DELETE RESTRICT,
    FOREIGN KEY (projection_id, object_entity_id)
        REFERENCES kg_entities(projection_id, entity_id) ON DELETE RESTRICT,
    FOREIGN KEY (rag_release_id, source_movie_id)
        REFERENCES movies(release_id, movie_id) ON DELETE RESTRICT,
    CHECK (cardinality(source_token_positions) > 0),
    CHECK (cardinality(source_token_positions) = occurrence_count),
    CHECK ('movie:' || source_movie_id IN (subject_entity_id, object_entity_id)),
    CHECK (
        (predicate = 'DIRECTED_BY' AND source_field = 'director'
            AND subject_entity_id LIKE 'movie:%'
            AND object_entity_id LIKE 'person-name:%')
        OR (predicate = 'WRITTEN_BY' AND source_field = 'screenwriter'
            AND subject_entity_id LIKE 'movie:%'
            AND object_entity_id LIKE 'person-name:%')
        OR (predicate = 'ACTED_IN' AND source_field = 'cast'
            AND subject_entity_id LIKE 'person-name:%'
            AND object_entity_id LIKE 'movie:%')
        OR (predicate = 'HAS_GENRE' AND source_field = 'genre'
            AND subject_entity_id LIKE 'movie:%'
            AND object_entity_id LIKE 'genre:%')
    )
);

ALTER TABLE ingestion_runs
    ADD CONSTRAINT ingestion_runs_projection_release_fk
    FOREIGN KEY (projection_id, release_id)
    REFERENCES kg_projections(projection_id, rag_release_id) ON DELETE RESTRICT;

CREATE INDEX kg_aliases_normalized_exact_lookup
    ON kg_aliases (projection_id, normalized_exact_key, entity_id);

CREATE INDEX kg_aliases_simplified_query_lookup
    ON kg_aliases (projection_id, simplified_query_key, entity_id);

CREATE INDEX kg_edges_forward_lookup
    ON kg_edges (projection_id, subject_entity_id, predicate, object_entity_id, edge_id);

CREATE INDEX kg_edges_reverse_lookup
    ON kg_edges (projection_id, object_entity_id, predicate, subject_entity_id, edge_id);

CREATE FUNCTION reject_immutable_graph_record_change() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    projection_status text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        SELECT status INTO projection_status
        FROM kg_projections
        WHERE projection_id = NEW.projection_id
        FOR SHARE;
        IF projection_status IS DISTINCT FROM 'loading' THEN
            RAISE EXCEPTION 'graph records may be inserted only while the projection is loading';
        END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'graph projection records are immutable';
END;
$$;

CREATE FUNCTION enforce_kg_projection_lifecycle() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'graph projections cannot be deleted';
    END IF;
    IF OLD.status IN ('active', 'failed') THEN
        RAISE EXCEPTION 'terminal graph projections are immutable';
    END IF;
    IF (NEW.projection_id, NEW.rag_release_id, NEW.schema_version,
        NEW.release_manifest_file_sha256, NEW.upstream_source_manifest_sha256,
        NEW.movies_artifact_sha256, NEW.rag_config_sha256, NEW.rag_movie_set_sha256,
        NEW.normalization_policy_sha256, NEW.recommendation_policy_sha256,
        NEW.projection_digest, NEW.expected_counts, NEW.created_at)
        IS DISTINCT FROM
       (OLD.projection_id, OLD.rag_release_id, OLD.schema_version,
        OLD.release_manifest_file_sha256, OLD.upstream_source_manifest_sha256,
        OLD.movies_artifact_sha256, OLD.rag_config_sha256, OLD.rag_movie_set_sha256,
        OLD.normalization_policy_sha256, OLD.recommendation_policy_sha256,
        OLD.projection_digest, OLD.expected_counts, OLD.created_at) THEN
        RAISE EXCEPTION 'graph projection identity and authority are immutable';
    END IF;
    IF NEW.status = 'loading' AND NEW.activated_at IS DISTINCT FROM OLD.activated_at THEN
        RAISE EXCEPTION 'loading projections cannot set activation time';
    END IF;
    IF NEW.status = 'active' AND (NEW.actual_counts IS NULL OR NEW.activated_at IS NULL) THEN
        RAISE EXCEPTION 'active graph projections require verified counts and activation time';
    END IF;
    IF NEW.status = 'failed' AND NEW.activated_at IS NOT NULL THEN
        RAISE EXCEPTION 'failed graph projections cannot have an activation time';
    END IF;
    RETURN NEW;
END;
$$;

CREATE FUNCTION reject_failed_kg_projection_retry() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM kg_projections
        WHERE projection_id = NEW.projection_id AND status = 'failed'
    ) THEN
        RAISE EXCEPTION 'failed graph projection IDs cannot be retried';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER kg_entities_immutable
    BEFORE INSERT OR UPDATE OR DELETE ON kg_entities
    FOR EACH ROW EXECUTE FUNCTION reject_immutable_graph_record_change();

CREATE TRIGGER kg_aliases_immutable
    BEFORE INSERT OR UPDATE OR DELETE ON kg_aliases
    FOR EACH ROW EXECUTE FUNCTION reject_immutable_graph_record_change();

CREATE TRIGGER kg_edges_immutable
    BEFORE INSERT OR UPDATE OR DELETE ON kg_edges
    FOR EACH ROW EXECUTE FUNCTION reject_immutable_graph_record_change();

CREATE TRIGGER kg_projections_lifecycle
    BEFORE UPDATE OR DELETE ON kg_projections
    FOR EACH ROW EXECUTE FUNCTION enforce_kg_projection_lifecycle();

CREATE TRIGGER kg_projections_failed_id_no_retry
    BEFORE INSERT ON kg_projections
    FOR EACH ROW EXECUTE FUNCTION reject_failed_kg_projection_retry();
