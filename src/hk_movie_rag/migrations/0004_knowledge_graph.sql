ALTER TABLE ingestion_runs
    ADD COLUMN run_kind text NOT NULL DEFAULT 'rag_release',
    ADD COLUMN projection_id text,
    ADD CONSTRAINT ingestion_runs_run_kind_check
        CHECK (run_kind IN ('rag_release', 'kg_projection')),
    ADD CONSTRAINT ingestion_runs_graph_projection_required CHECK (
        run_kind <> 'kg_projection' OR projection_id IS NOT NULL
    );

CREATE TABLE kg_projections (
    projection_id text NOT NULL,
    rag_release_id text NOT NULL,
    schema_version text NOT NULL,
    release_manifest_file_sha256 text NOT NULL,
    upstream_source_manifest_sha256 text NOT NULL,
    movies_artifact_sha256 text NOT NULL,
    rag_config_sha256 text NOT NULL,
    rag_movie_set_sha256 text NOT NULL,
    normalization_policy_sha256 text NOT NULL,
    recommendation_policy_sha256 text NOT NULL,
    projection_digest text NOT NULL,
    expected_counts jsonb NOT NULL,
    actual_counts jsonb,
    status text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    activated_at timestamptz,
    CONSTRAINT kg_projections_pkey PRIMARY KEY (projection_id),
    CONSTRAINT kg_projections_rag_release_id_fkey
        FOREIGN KEY (rag_release_id) REFERENCES rag_releases(release_id) ON DELETE RESTRICT,
    CONSTRAINT kg_projections_projection_digest_key UNIQUE (projection_digest),
    CONSTRAINT kg_projections_projection_id_rag_release_id_key
        UNIQUE (projection_id, rag_release_id),
    CONSTRAINT kg_projections_release_manifest_file_sha256_check
        CHECK (release_manifest_file_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT kg_projections_upstream_source_manifest_sha256_check
        CHECK (upstream_source_manifest_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT kg_projections_movies_artifact_sha256_check
        CHECK (movies_artifact_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT kg_projections_rag_config_sha256_check
        CHECK (rag_config_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT kg_projections_rag_movie_set_sha256_check
        CHECK (rag_movie_set_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT kg_projections_normalization_policy_sha256_check
        CHECK (normalization_policy_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT kg_projections_recommendation_policy_sha256_check
        CHECK (recommendation_policy_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT kg_projections_projection_digest_check
        CHECK (projection_digest ~ '^[0-9a-f]{64}$'),
    CONSTRAINT kg_projections_status_check
        CHECK (status IN ('loading', 'active', 'failed')),
    CONSTRAINT kg_projections_lifecycle_check CHECK (
        (status = 'active' AND actual_counts IS NOT NULL AND activated_at IS NOT NULL)
        OR (status IN ('loading', 'failed') AND activated_at IS NULL)
    )
);

CREATE TABLE kg_entities (
    projection_id text NOT NULL,
    rag_release_id text NOT NULL,
    entity_id text NOT NULL,
    entity_type text NOT NULL,
    canonical_label text NOT NULL,
    canonical_key text NOT NULL,
    identity_status text NOT NULL,
    movie_payload_sha256 text,
    evidence_set_sha256 text,
    payload jsonb NOT NULL,
    CONSTRAINT kg_entities_pkey PRIMARY KEY (projection_id, entity_id),
    CONSTRAINT kg_entities_projection_release_fkey
        FOREIGN KEY (projection_id, rag_release_id)
        REFERENCES kg_projections(projection_id, rag_release_id) ON DELETE RESTRICT,
    CONSTRAINT kg_entities_entity_type_check
        CHECK (entity_type IN ('movie', 'person', 'genre')),
    CONSTRAINT kg_entities_canonical_label_check CHECK (canonical_label <> ''),
    CONSTRAINT kg_entities_canonical_key_check CHECK (canonical_key <> ''),
    CONSTRAINT kg_entities_identity_status_check
        CHECK (identity_status IN ('authoritative', 'name_only')),
    CONSTRAINT kg_entities_movie_payload_sha256_check CHECK (
        movie_payload_sha256 IS NULL OR movie_payload_sha256 ~ '^[0-9a-f]{64}$'
    ),
    CONSTRAINT kg_entities_evidence_set_sha256_check CHECK (
        evidence_set_sha256 IS NULL OR evidence_set_sha256 ~ '^[0-9a-f]{64}$'
    ),
    CONSTRAINT kg_entities_semantics_check CHECK (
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
    alias_id text NOT NULL,
    entity_id text NOT NULL,
    source_label text NOT NULL,
    normalized_exact_key text NOT NULL,
    simplified_query_key text NOT NULL,
    source_fields text[] NOT NULL,
    occurrence_count integer NOT NULL,
    source_occurrences jsonb NOT NULL,
    evidence_set_sha256 text NOT NULL,
    CONSTRAINT kg_aliases_pkey PRIMARY KEY (projection_id, alias_id),
    CONSTRAINT kg_aliases_projection_entity_fkey
        FOREIGN KEY (projection_id, entity_id)
        REFERENCES kg_entities(projection_id, entity_id) ON DELETE RESTRICT,
    CONSTRAINT kg_aliases_alias_id_check CHECK (alias_id ~ '^[0-9a-f]{64}$'),
    CONSTRAINT kg_aliases_source_label_check CHECK (source_label <> ''),
    CONSTRAINT kg_aliases_normalized_exact_key_check CHECK (normalized_exact_key <> ''),
    CONSTRAINT kg_aliases_simplified_query_key_check CHECK (simplified_query_key <> ''),
    CONSTRAINT kg_aliases_occurrence_count_check CHECK (occurrence_count > 0),
    CONSTRAINT kg_aliases_evidence_set_sha256_check
        CHECK (evidence_set_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT kg_aliases_source_fields_check CHECK (cardinality(source_fields) > 0),
    CONSTRAINT kg_aliases_source_occurrences_type_check
        CHECK (jsonb_typeof(source_occurrences) = 'array'),
    CONSTRAINT kg_aliases_source_occurrences_count_check
        CHECK (jsonb_array_length(source_occurrences) = occurrence_count)
);

CREATE TABLE kg_edges (
    projection_id text NOT NULL,
    edge_id text NOT NULL,
    rag_release_id text NOT NULL,
    subject_entity_id text NOT NULL,
    predicate text NOT NULL,
    object_entity_id text NOT NULL,
    source_movie_id text NOT NULL,
    source_field text NOT NULL,
    source_value_sha256 text NOT NULL,
    source_token_positions integer[] NOT NULL,
    occurrence_count integer NOT NULL,
    edge_payload_sha256 text NOT NULL,
    CONSTRAINT kg_edges_pkey PRIMARY KEY (projection_id, edge_id),
    CONSTRAINT kg_edges_projection_release_fkey
        FOREIGN KEY (projection_id, rag_release_id)
        REFERENCES kg_projections(projection_id, rag_release_id) ON DELETE RESTRICT,
    CONSTRAINT kg_edges_subject_entity_fkey
        FOREIGN KEY (projection_id, subject_entity_id)
        REFERENCES kg_entities(projection_id, entity_id) ON DELETE RESTRICT,
    CONSTRAINT kg_edges_object_entity_fkey
        FOREIGN KEY (projection_id, object_entity_id)
        REFERENCES kg_entities(projection_id, entity_id) ON DELETE RESTRICT,
    CONSTRAINT kg_edges_source_movie_fkey
        FOREIGN KEY (rag_release_id, source_movie_id)
        REFERENCES movies(release_id, movie_id) ON DELETE RESTRICT,
    CONSTRAINT kg_edges_edge_id_check CHECK (edge_id ~ '^[0-9a-f]{64}$'),
    CONSTRAINT kg_edges_predicate_check
        CHECK (predicate IN ('DIRECTED_BY', 'WRITTEN_BY', 'ACTED_IN', 'HAS_GENRE')),
    CONSTRAINT kg_edges_source_field_check
        CHECK (source_field IN ('director', 'screenwriter', 'cast', 'genre')),
    CONSTRAINT kg_edges_source_value_sha256_check
        CHECK (source_value_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT kg_edges_occurrence_count_check CHECK (occurrence_count > 0),
    CONSTRAINT kg_edges_edge_payload_sha256_check
        CHECK (edge_payload_sha256 ~ '^[0-9a-f]{64}$'),
    CONSTRAINT kg_edges_source_token_positions_nonempty_check
        CHECK (cardinality(source_token_positions) > 0),
    CONSTRAINT kg_edges_source_token_positions_count_check
        CHECK (cardinality(source_token_positions) = occurrence_count),
    CONSTRAINT kg_edges_source_movie_endpoint_check
        CHECK ('movie:' || source_movie_id IN (subject_entity_id, object_entity_id)),
    CONSTRAINT kg_edges_semantics_check CHECK (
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

CREATE FUNCTION public.reject_immutable_graph_record_change()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    projection_status text;
BEGIN
    IF TG_OP = 'INSERT' THEN
        SELECT status INTO projection_status
        FROM public.kg_projections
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

CREATE FUNCTION public.enforce_kg_projection_lifecycle()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status IS DISTINCT FROM 'loading'
            OR NEW.actual_counts IS NOT NULL
            OR NEW.activated_at IS NOT NULL THEN
            RAISE EXCEPTION 'initial graph projections must be loading without counts or activation time';
        END IF;
        RETURN NEW;
    END IF;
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

CREATE FUNCTION public.reject_failed_kg_projection_retry()
RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM public.kg_projections
        WHERE projection_id = NEW.projection_id AND status = 'failed'
    ) THEN
        RAISE EXCEPTION 'failed graph projection IDs cannot be retried';
    END IF;
    RETURN NEW;
END;
$$;

CREATE TRIGGER kg_entities_immutable
    BEFORE INSERT OR UPDATE OR DELETE ON public.kg_entities
    FOR EACH ROW EXECUTE FUNCTION public.reject_immutable_graph_record_change();

CREATE TRIGGER kg_aliases_immutable
    BEFORE INSERT OR UPDATE OR DELETE ON public.kg_aliases
    FOR EACH ROW EXECUTE FUNCTION public.reject_immutable_graph_record_change();

CREATE TRIGGER kg_edges_immutable
    BEFORE INSERT OR UPDATE OR DELETE ON public.kg_edges
    FOR EACH ROW EXECUTE FUNCTION public.reject_immutable_graph_record_change();

CREATE TRIGGER kg_projections_lifecycle
    BEFORE INSERT OR UPDATE OR DELETE ON public.kg_projections
    FOR EACH ROW EXECUTE FUNCTION public.enforce_kg_projection_lifecycle();

CREATE TRIGGER kg_projections_failed_id_no_retry
    BEFORE INSERT ON public.kg_projections
    FOR EACH ROW EXECUTE FUNCTION public.reject_failed_kg_projection_retry();
