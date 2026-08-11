"use strict";

const SHA256_PATTERN = /^[0-9a-f]{64}$/;
const MOVIE_ENTITY_PATTERN = /^movie:([A-Za-z0-9._~-]+)$/;
const PERSON_ENTITY_PATTERN = /^person-name:[0-9a-f]{64}$/;
const GENRE_ENTITY_PATTERN = /^genre:(?:[A-Za-z0-9._~-]|%[0-9A-F]{2})+$/;
const PATH_LIKE_SEPARATOR_PATTERN = /[\/\\\uFF0F\uFF3C\u2215\u2044\u29F5]/u;
const PREDICATES = Object.freeze([
  "ACTED_IN",
  "DIRECTED_BY",
  "HAS_GENRE",
  "WRITTEN_BY",
]);
const PREDICATE_SET = new Set(PREDICATES);
const NATIVE_MAP = Map;
const NATIVE_SET = Set;
const INTRINSIC_APPLY = Reflect.apply;
const MAP_SET = Map.prototype.set;
const MAP_GET = Map.prototype.get;
const MAP_HAS = Map.prototype.has;
const MAP_ENTRIES = Map.prototype.entries;
const MAP_KEYS = Map.prototype.keys;
const MAP_VALUES = Map.prototype.values;
const MAP_FOR_EACH = Map.prototype.forEach;
const MAP_ITERATOR = Map.prototype[Symbol.iterator];
const MAP_SIZE_GETTER = Object.getOwnPropertyDescriptor(Map.prototype, "size").get;
const SET_HAS = Set.prototype.has;
const SET_ADD = Set.prototype.add;
const SET_ENTRIES = Set.prototype.entries;
const SET_KEYS = Set.prototype.keys;
const SET_VALUES = Set.prototype.values;
const SET_FOR_EACH = Set.prototype.forEach;
const SET_ITERATOR = Set.prototype[Symbol.iterator];
const SET_SIZE_GETTER = Object.getOwnPropertyDescriptor(Set.prototype, "size").get;
const WEAK_MAP_GET = WeakMap.prototype.get;
const WEAK_MAP_SET = WeakMap.prototype.set;
const READONLY_MAP_BACKINGS = new WeakMap();
const READONLY_SET_BACKINGS = new WeakMap();
const PERSON_IDENTITY_CAVEAT =
  "Matched by exact governed credit name within this Release; same-name people may be combined.";
const EDGE_CONTRACTS = Object.freeze({
  ACTED_IN: Object.freeze({ sourceField: "cast", subject: "person", object: "movie" }),
  DIRECTED_BY: Object.freeze({ sourceField: "director", subject: "movie", object: "person" }),
  HAS_GENRE: Object.freeze({ sourceField: "genre", subject: "movie", object: "genre" }),
  WRITTEN_BY: Object.freeze({ sourceField: "screenwriter", subject: "movie", object: "person" }),
});

function fail(message) {
  throw new TypeError(message);
}

function rejectReadonlyMutation() {
  fail("Graph state collections are read-only.");
}

const READONLY_COLLECTION_HANDLER = Object.freeze({
  set: rejectReadonlyMutation,
  defineProperty: rejectReadonlyMutation,
  deleteProperty: rejectReadonlyMutation,
  setPrototypeOf: rejectReadonlyMutation,
  preventExtensions: rejectReadonlyMutation,
});

function readonlyFacade(prototype, descriptors) {
  const facade = Object.create(prototype);
  Object.defineProperties(facade, descriptors);
  Object.freeze(facade);
  return new Proxy(facade, READONLY_COLLECTION_HANDLER);
}

function readonlyMap(entries) {
  const backing = new NATIVE_MAP();
  const source = INTRINSIC_APPLY(WEAK_MAP_GET, READONLY_MAP_BACKINGS, [entries])
    ?? entries;
  INTRINSIC_APPLY(MAP_FOR_EACH, source, [
    (value, key) => INTRINSIC_APPLY(MAP_SET, backing, [key, value]),
  ]);
  let exposed;
  exposed = readonlyFacade(Map.prototype, {
    size: { get: () => INTRINSIC_APPLY(MAP_SIZE_GETTER, backing, []) },
    get: { value: (key) => INTRINSIC_APPLY(MAP_GET, backing, [key]) },
    has: { value: (key) => INTRINSIC_APPLY(MAP_HAS, backing, [key]) },
    entries: { value: () => INTRINSIC_APPLY(MAP_ENTRIES, backing, []) },
    keys: { value: () => INTRINSIC_APPLY(MAP_KEYS, backing, []) },
    values: { value: () => INTRINSIC_APPLY(MAP_VALUES, backing, []) },
    forEach: {
      value(callback, thisArg) {
        if (typeof callback !== "function") fail("Map forEach callback must be a function.");
        INTRINSIC_APPLY(MAP_FOR_EACH, backing, [
          (value, key) => INTRINSIC_APPLY(callback, thisArg, [value, key, exposed]),
        ]);
      },
    },
    [Symbol.iterator]: { value: () => INTRINSIC_APPLY(MAP_ITERATOR, backing, []) },
    set: { value: rejectReadonlyMutation },
    delete: { value: rejectReadonlyMutation },
    clear: { value: rejectReadonlyMutation },
  });
  INTRINSIC_APPLY(WEAK_MAP_SET, READONLY_MAP_BACKINGS, [exposed, backing]);
  return exposed;
}

function readonlySet(values) {
  const backing = new NATIVE_SET();
  const source = INTRINSIC_APPLY(WEAK_MAP_GET, READONLY_SET_BACKINGS, [values])
    ?? values;
  INTRINSIC_APPLY(SET_FOR_EACH, source, [
    (value) => INTRINSIC_APPLY(SET_ADD, backing, [value]),
  ]);
  let exposed;
  exposed = readonlyFacade(Set.prototype, {
    size: { get: () => INTRINSIC_APPLY(SET_SIZE_GETTER, backing, []) },
    has: { value: (value) => INTRINSIC_APPLY(SET_HAS, backing, [value]) },
    entries: { value: () => INTRINSIC_APPLY(SET_ENTRIES, backing, []) },
    keys: { value: () => INTRINSIC_APPLY(SET_KEYS, backing, []) },
    values: { value: () => INTRINSIC_APPLY(SET_VALUES, backing, []) },
    forEach: {
      value(callback, thisArg) {
        if (typeof callback !== "function") fail("Set forEach callback must be a function.");
        INTRINSIC_APPLY(SET_FOR_EACH, backing, [
          (value) => INTRINSIC_APPLY(callback, thisArg, [value, value, exposed]),
        ]);
      },
    },
    [Symbol.iterator]: { value: () => INTRINSIC_APPLY(SET_ITERATOR, backing, []) },
    add: { value: rejectReadonlyMutation },
    delete: { value: rejectReadonlyMutation },
    clear: { value: rejectReadonlyMutation },
  });
  INTRINSIC_APPLY(WEAK_MAP_SET, READONLY_SET_BACKINGS, [exposed, backing]);
  return exposed;
}

function isPlainObject(value) {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return false;
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
}

function assertJsonSafe(value, ancestors = new Set()) {
  if (value === null || typeof value === "string" || typeof value === "boolean") return;
  if (typeof value === "number") {
    if (!Number.isFinite(value)) fail("Graph values must be JSON-safe.");
    return;
  }
  if (typeof value !== "object") fail("Graph values must be JSON-safe.");
  if (ancestors.has(value)) fail("Graph values must be JSON-safe and acyclic.");
  if (!Array.isArray(value) && !isPlainObject(value)) {
    fail("Graph values must be JSON-safe plain objects.");
  }
  ancestors.add(value);
  if (Array.isArray(value)) {
    for (const item of value) assertJsonSafe(item, ancestors);
  } else {
    for (const item of Object.values(value)) assertJsonSafe(item, ancestors);
  }
  ancestors.delete(value);
}

function cloneAndFreezeJson(value) {
  assertJsonSafe(value);
  function clone(item) {
    if (item === null || typeof item !== "object") return item;
    if (Array.isArray(item)) return Object.freeze(item.map(clone));
    const output = {};
    for (const [key, nested] of Object.entries(item)) output[key] = clone(nested);
    return Object.freeze(output);
  }
  return clone(value);
}

function canonicalJson(value) {
  if (value === null || typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) return `[${value.map(canonicalJson).join(",")}]`;
  return `{${Object.keys(value).sort().map(
    (key) => `${JSON.stringify(key)}:${canonicalJson(value[key])}`,
  ).join(",")}}`;
}

function structurallyEqual(left, right) {
  return canonicalJson(left) === canonicalJson(right);
}

function entityKind(entityId) {
  if (typeof entityId !== "string" || new TextEncoder().encode(entityId).length > 256) {
    fail("Graph entity ID is invalid.");
  }
  const movieMatch = MOVIE_ENTITY_PATTERN.exec(entityId);
  if (movieMatch && movieMatch[1] !== "." && movieMatch[1] !== "..") return "movie";
  if (PERSON_ENTITY_PATTERN.test(entityId)) return "person";
  if (GENRE_ENTITY_PATTERN.test(entityId)) {
    const suffix = entityId.slice("genre:".length);
    try {
      const decoded = decodeURIComponent(suffix);
      const normalized = decoded.normalize("NFC").trim();
      const encoded = encodeURIComponent(normalized)
        .replace(/[!'()*]/g, (character) => `%${character.charCodeAt(0).toString(16).toUpperCase()}`);
      if (
        normalized
        && normalized !== "."
        && normalized !== ".."
        && !PATH_LIKE_SEPARATOR_PATTERN.test(normalized)
        && encoded === suffix
      ) return "genre";
    } catch {
      // Rejected below with the same controlled entity-ID error.
    }
  }
  fail("Graph entity ID is invalid.");
}

function assertDigest(value, label) {
  if (typeof value !== "string" || !SHA256_PATTERN.test(value)) {
    fail(`${label} must be a lowercase SHA-256 digest.`);
  }
}

function normalizeBinding(binding) {
  if (!isPlainObject(binding)) fail("Graph binding is invalid.");
  const { projectionId, projectionDigest, ragReleaseId } = binding;
  if (
    typeof projectionId !== "string"
    || !projectionId
    || typeof ragReleaseId !== "string"
    || !ragReleaseId
  ) {
    fail("Graph binding is invalid.");
  }
  assertDigest(projectionDigest, "Graph projection digest");
  return Object.freeze({ projectionId, projectionDigest, ragReleaseId });
}

function assertApiBinding(value, binding) {
  if (
    !isPlainObject(value)
    || value.projection_id !== binding.projectionId
    || value.projection_digest !== binding.projectionDigest
    || value.rag_release_id !== binding.ragReleaseId
  ) {
    fail("Graph response binding does not match the active projection binding.");
  }
}

function validateEntity(rawEntity, binding) {
  assertJsonSafe(rawEntity);
  assertApiBinding(rawEntity, binding);
  const kind = entityKind(rawEntity.entity_id);
  if (rawEntity.entity_type !== kind) fail("Graph entity ID and type do not match.");
  if (
    typeof rawEntity.canonical_label !== "string"
    || rawEntity.canonical_label.length === 0
    || Array.from(rawEntity.canonical_label).length > 256
    || !Array.isArray(rawEntity.aliases)
  ) {
    fail("Graph entity payload is invalid.");
  }
  if (kind === "movie") {
    const bareMovieId = rawEntity.entity_id.slice("movie:".length);
    if (
      rawEntity.identity_status !== "authoritative"
      || rawEntity.identity_caveat !== null
      || !isPlainObject(rawEntity.movie_payload)
      || rawEntity.movie_payload.movie_id !== bareMovieId
      || rawEntity.movie_payload.record_kind !== "movie"
      || typeof rawEntity.movie_payload_sha256 !== "string"
      || !SHA256_PATTERN.test(rawEntity.movie_payload_sha256)
      || rawEntity.evidence_set_sha256 !== null
      || ![null, `/api/posters/${bareMovieId}`].includes(rawEntity.poster_url)
    ) {
      fail("Graph movie entity payload is invalid.");
    }
  } else {
    if (
      rawEntity.movie_payload !== null
      || rawEntity.movie_payload_sha256 !== null
      || rawEntity.poster_url !== null
      || typeof rawEntity.evidence_set_sha256 !== "string"
      || !SHA256_PATTERN.test(rawEntity.evidence_set_sha256)
    ) {
      fail("Graph non-movie entity payload is invalid.");
    }
    if (kind === "person" && (
      rawEntity.identity_status !== "name_only"
      || rawEntity.identity_caveat !== PERSON_IDENTITY_CAVEAT
    )) {
      fail("Graph entity identity status is invalid.");
    }
    if (kind === "genre" && (
      rawEntity.identity_status !== "authoritative"
      || rawEntity.identity_caveat !== null
    )) {
      fail("Graph entity identity status is invalid.");
    }
  }
  return cloneAndFreezeJson(rawEntity);
}

function validateEdge(rawEdge, binding) {
  assertJsonSafe(rawEdge);
  assertApiBinding(rawEdge, binding);
  assertDigest(rawEdge.edge_id, "Graph edge ID");
  assertDigest(rawEdge.source_value_sha256, "Graph source value digest");
  assertDigest(rawEdge.edge_payload_sha256, "Graph edge payload digest");
  const contract = EDGE_CONTRACTS[rawEdge.predicate];
  if (!contract) fail("Graph edge predicate is invalid.");
  const subjectKind = entityKind(rawEdge.subject_entity_id);
  const objectKind = entityKind(rawEdge.object_entity_id);
  if (subjectKind !== contract.subject || objectKind !== contract.object) {
    fail("Graph edge direction is invalid.");
  }
  if (rawEdge.source_field !== contract.sourceField) {
    fail("Graph edge source field is invalid.");
  }
  const movieEndpoint = subjectKind === "movie"
    ? rawEdge.subject_entity_id
    : rawEdge.object_entity_id;
  if (
    typeof rawEdge.source_movie_id !== "string"
    || `movie:${rawEdge.source_movie_id}` !== movieEndpoint
  ) {
    fail("Graph edge source movie does not match its movie endpoint.");
  }
  if (!Number.isInteger(rawEdge.occurrence_count) || rawEdge.occurrence_count < 1) {
    fail("Graph edge occurrence count is invalid.");
  }
  return cloneAndFreezeJson(rawEdge);
}

function freezePath(entityIds, edgeIds) {
  return Object.freeze({
    entityIds: Object.freeze([...entityIds]),
    edgeIds: Object.freeze([...edgeIds]),
  });
}

function buildState({
  binding,
  nodesById = new Map(),
  edgesById = new Map(),
  selectedEntityId = null,
  path = { entityIds: [], edgeIds: [] },
  predicateFilters = new Set(PREDICATES),
  neighborhoodCursors = new Map(),
  nodeIntroductionDepth = new Map(),
  edgeIntroductionDepth = new Map(),
}) {
  return Object.freeze({
    binding,
    nodesById: readonlyMap(nodesById),
    edgesById: readonlyMap(edgesById),
    selectedEntityId,
    path: freezePath(path.entityIds, path.edgeIds),
    predicateFilters: readonlySet(predicateFilters),
    neighborhoodCursors: readonlyMap(neighborhoodCursors),
    nodeIntroductionDepth: readonlyMap(nodeIntroductionDepth),
    edgeIntroductionDepth: readonlyMap(edgeIntroductionDepth),
  });
}

function copyState(state, overrides = {}) {
  return buildState({
    binding: state.binding,
    nodesById: state.nodesById,
    edgesById: state.edgesById,
    selectedEntityId: state.selectedEntityId,
    path: state.path,
    predicateFilters: state.predicateFilters,
    neighborhoodCursors: state.neighborhoodCursors,
    nodeIntroductionDepth: state.nodeIntroductionDepth,
    edgeIntroductionDepth: state.edgeIntroductionDepth,
    ...overrides,
  });
}

function terminalEntityId(state) {
  return state.path.entityIds.at(-1) || null;
}

export function createGraphState(binding) {
  return buildState({ binding: normalizeBinding(binding) });
}

export function startPathFromEntity(state, rawEntity) {
  const entity = validateEntity(rawEntity, state.binding);
  return buildState({
    binding: state.binding,
    nodesById: new Map([[entity.entity_id, entity]]),
    selectedEntityId: entity.entity_id,
    path: { entityIds: [entity.entity_id], edgeIds: [] },
    predicateFilters: state.predicateFilters,
    nodeIntroductionDepth: new Map([[entity.entity_id, 0]]),
  });
}

export function mergeEntityDetail(state, response) {
  assertJsonSafe(response);
  assertApiBinding(response, state.binding);
  const entity = validateEntity(response.entity, state.binding);
  const existing = state.nodesById.get(entity.entity_id);
  if (existing && !structurallyEqual(existing, entity)) {
    fail("Conflicting entity payload for an existing graph entity.");
  }
  const nodesById = new Map(state.nodesById);
  nodesById.set(entity.entity_id, entity);
  const nodeIntroductionDepth = new Map(state.nodeIntroductionDepth);
  if (!nodeIntroductionDepth.has(entity.entity_id)) {
    nodeIntroductionDepth.set(entity.entity_id, state.path.edgeIds.length);
  }
  return copyState(state, { nodesById, nodeIntroductionDepth });
}

export function createNeighborhoodRequestContext(state, pageSize) {
  if (!Number.isInteger(pageSize) || pageSize < 1 || pageSize > 30) {
    fail("Graph neighborhood page size is invalid.");
  }
  const terminal = terminalEntityId(state);
  if (terminal === null) fail("A graph path is required before neighborhood expansion.");
  return Object.freeze({
    path: freezePath(state.path.entityIds, state.path.edgeIds),
    terminalEntityId: terminal,
    predicates: Object.freeze([...state.predicateFilters].sort()),
    pageSize,
  });
}

function currentRequestContext(state, pageSize) {
  return createNeighborhoodRequestContext(state, pageSize);
}

function cursorKey(state, context) {
  return canonicalJson({
    projectionDigest: state.binding.projectionDigest,
    path: context.path,
    terminalEntityId: context.terminalEntityId,
    predicates: context.predicates,
    pageSize: context.pageSize,
  });
}

export function mergeNeighborhood(
  state,
  response,
  { pageSize = 30, requestContext = currentRequestContext(state, pageSize) } = {},
) {
  if (state.path.edgeIds.length >= 3) {
    fail("A graph path already contains three edges and cannot expand further.");
  }
  const expectedContext = currentRequestContext(state, pageSize);
  assertJsonSafe(requestContext);
  if (!structurallyEqual(requestContext, expectedContext)) {
    fail("The graph neighborhood response has a stale request context.");
  }
  assertJsonSafe(response);
  assertApiBinding(response, state.binding);
  if (
    response.origin_entity_id !== state.path.entityIds[0]
    || response.expanded_entity_id !== terminalEntityId(state)
  ) {
    fail("Graph neighborhood expansion must target the exact breadcrumb terminal.");
  }
  if (
    typeof response.has_more !== "boolean"
    || (response.next_cursor !== null && typeof response.next_cursor !== "string")
    || response.has_more !== (response.next_cursor !== null)
    || (typeof response.next_cursor === "string" && response.next_cursor.length > 1024)
    || !Array.isArray(response.groups)
    || response.groups.length > 30
  ) {
    fail("Graph neighborhood pagination is invalid.");
  }

  const validatedGroups = [];
  const pageEntityIds = new Set();
  const pageEdgeIds = new Set();
  let edgeCount = 0;
  for (const group of response.groups) {
    if (!isPlainObject(group) || !Array.isArray(group.edges) || group.edges.length < 1 || group.edges.length > 4) {
      fail("Graph neighborhood group is invalid.");
    }
    const entity = validateEntity(group.entity, state.binding);
    if (entity.entity_id === response.expanded_entity_id) {
      fail("Graph neighborhood group must identify a distinct adjacent entity.");
    }
    if (pageEntityIds.has(entity.entity_id)) fail("Duplicate group in graph neighborhood page.");
    pageEntityIds.add(entity.entity_id);
    const edges = [];
    for (const rawEdge of group.edges) {
      const validatedEdge = validateEdge(rawEdge, state.binding);
      if (!expectedContext.predicates.includes(validatedEdge.predicate)) {
        fail("Graph neighborhood edge is outside the captured predicate filter.");
      }
      if (pageEdgeIds.has(validatedEdge.edge_id)) {
        fail("Duplicate edge in graph neighborhood page.");
      }
      pageEdgeIds.add(validatedEdge.edge_id);
      edgeCount += 1;
      if (edgeCount > 120) fail("Graph neighborhood edge budget is invalid.");
      const endpoints = new Set([
        validatedEdge.subject_entity_id,
        validatedEdge.object_entity_id,
      ]);
      if (
        endpoints.size !== 2
        || !endpoints.has(response.expanded_entity_id)
        || !endpoints.has(entity.entity_id)
      ) {
        fail("Graph neighborhood edge endpoint does not match its group.");
      }
      edges.push(validatedEdge);
    }
    validatedGroups.push({ entity, edges });
  }

  const nodesById = new Map(state.nodesById);
  const edgesById = new Map(state.edgesById);
  const nodeIntroductionDepth = new Map(state.nodeIntroductionDepth);
  const edgeIntroductionDepth = new Map(state.edgeIntroductionDepth);
  const introductionDepth = state.path.edgeIds.length + 1;
  for (const { entity, edges } of validatedGroups) {
    const existingEntity = nodesById.get(entity.entity_id);
    if (existingEntity && !structurallyEqual(existingEntity, entity)) {
      fail("Conflicting entity payload for an existing graph entity.");
    }
    if (!existingEntity) {
      nodesById.set(entity.entity_id, entity);
      nodeIntroductionDepth.set(entity.entity_id, introductionDepth);
    }
    for (const graphEdge of edges) {
      const existingEdge = edgesById.get(graphEdge.edge_id);
      if (existingEdge && !structurallyEqual(existingEdge, graphEdge)) {
        fail("Conflicting edge payload for an existing graph edge.");
      }
      if (!existingEdge) {
        edgesById.set(graphEdge.edge_id, graphEdge);
        edgeIntroductionDepth.set(graphEdge.edge_id, introductionDepth);
      }
    }
  }

  const neighborhoodCursors = new Map(state.neighborhoodCursors);
  neighborhoodCursors.set(cursorKey(state, expectedContext), response.next_cursor);
  return copyState(state, {
    nodesById,
    edgesById,
    nodeIntroductionDepth,
    edgeIntroductionDepth,
    neighborhoodCursors,
  });
}

export function inspectEntity(state, entityId) {
  entityKind(entityId);
  if (!state.nodesById.has(entityId)) fail("The selected graph entity is not loaded.");
  return copyState(state, { selectedEntityId: entityId });
}

export function followRelationship(state, edgeId, adjacentEntityId) {
  if (state.path.edgeIds.length >= 3) {
    fail("A graph path already contains three edges and cannot follow a fourth edge.");
  }
  assertDigest(edgeId, "Graph edge ID");
  entityKind(adjacentEntityId);
  const graphEdge = state.edgesById.get(edgeId);
  if (!graphEdge) fail("The requested graph relationship is not a loaded edge.");
  if (!state.nodesById.has(adjacentEntityId)) fail("The adjacent graph entity is not loaded.");
  const terminal = terminalEntityId(state);
  const endpoints = new Set([graphEdge.subject_entity_id, graphEdge.object_entity_id]);
  if (endpoints.size !== 2 || !endpoints.has(terminal) || !endpoints.has(adjacentEntityId)) {
    fail("The exact edge does not join the current terminal and adjacent entity.");
  }
  if (state.path.edgeIds.includes(edgeId)) fail("A graph path cannot contain a repeated edge.");
  if (state.path.entityIds.includes(adjacentEntityId)) fail("A graph path cannot contain a cycle.");
  return copyState(state, {
    selectedEntityId: adjacentEntityId,
    path: {
      entityIds: [...state.path.entityIds, adjacentEntityId],
      edgeIds: [...state.path.edgeIds, edgeId],
    },
    neighborhoodCursors: new Map(),
  });
}

export function commitReturnedPath(state, response, pathIndex) {
  assertJsonSafe(response);
  assertApiBinding(response, state.binding);
  const sourceEntityId = response.source_entity_id;
  const targetEntityId = response.target_entity_id;
  entityKind(sourceEntityId);
  entityKind(targetEntityId);
  if (
    sourceEntityId === targetEntityId
    || typeof response.incomplete !== "boolean"
    || !Array.isArray(response.paths)
    || response.paths.length < 1
    || response.paths.length > 20
    || !Number.isInteger(pathIndex)
    || pathIndex < 0
    || pathIndex >= response.paths.length
  ) {
    fail("Graph path response is invalid.");
  }

  const entitiesById = new Map();
  const edgesById = new Map();
  const pathKeys = new Set();
  const validatedPaths = [];
  for (const rawPath of response.paths) {
    if (
      !isPlainObject(rawPath)
      || !Array.isArray(rawPath.entities)
      || !Array.isArray(rawPath.edges)
      || rawPath.entities.length < 2
      || rawPath.entities.length > 4
      || rawPath.edges.length !== rawPath.entities.length - 1
    ) {
      fail("Graph path candidate is invalid.");
    }
    const pathEntities = rawPath.entities.map((entity) => validateEntity(entity, state.binding));
    const pathEdges = rawPath.edges.map((graphEdge) => validateEdge(graphEdge, state.binding));
    const entityIds = pathEntities.map((entity) => entity.entity_id);
    const edgeIds = pathEdges.map((graphEdge) => graphEdge.edge_id);
    if (
      new Set(entityIds).size !== entityIds.length
      || new Set(edgeIds).size !== edgeIds.length
      || entityIds[0] !== sourceEntityId
      || entityIds.at(-1) !== targetEntityId
    ) {
      fail("Graph path candidate endpoints or uniqueness are invalid.");
    }
    const pathKey = canonicalJson({ entityIds, edgeIds });
    if (pathKeys.has(pathKey)) fail("Duplicate graph path candidate.");
    pathKeys.add(pathKey);

    for (const entity of pathEntities) {
      const loaded = state.nodesById.get(entity.entity_id);
      if (loaded && !structurallyEqual(loaded, entity)) {
        fail("Graph path entity conflicts with the loaded graph state.");
      }
      const existing = entitiesById.get(entity.entity_id);
      if (existing && !structurallyEqual(existing, entity)) {
        fail("Conflicting entity payload in graph path response.");
      }
      if (!existing) entitiesById.set(entity.entity_id, entity);
    }
    for (let index = 0; index < pathEdges.length; index += 1) {
      const graphEdge = pathEdges[index];
      const loaded = state.edgesById.get(graphEdge.edge_id);
      if (loaded && !structurallyEqual(loaded, graphEdge)) {
        fail("Graph path edge conflicts with the loaded graph state.");
      }
      const endpoints = new Set([
        graphEdge.subject_entity_id,
        graphEdge.object_entity_id,
      ]);
      if (
        endpoints.size !== 2
        || !endpoints.has(entityIds[index])
        || !endpoints.has(entityIds[index + 1])
      ) {
        fail("Graph path edge does not join consecutive entities.");
      }
      const existing = edgesById.get(graphEdge.edge_id);
      if (existing && !structurallyEqual(existing, graphEdge)) {
        fail("Conflicting edge payload in graph path response.");
      }
      if (!existing) edgesById.set(graphEdge.edge_id, graphEdge);
    }
    validatedPaths.push({ entities: pathEntities, edges: pathEdges });
  }

  const selectedPath = validatedPaths[pathIndex];
  const selectedNodes = new Map();
  const selectedEdges = new Map();
  const nodeIntroductionDepth = new Map();
  const edgeIntroductionDepth = new Map();
  selectedPath.entities.forEach((entity, index) => {
    selectedNodes.set(entity.entity_id, entity);
    nodeIntroductionDepth.set(entity.entity_id, index);
  });
  selectedPath.edges.forEach((graphEdge, index) => {
    selectedEdges.set(graphEdge.edge_id, graphEdge);
    edgeIntroductionDepth.set(graphEdge.edge_id, index + 1);
  });
  return buildState({
    binding: state.binding,
    nodesById: selectedNodes,
    edgesById: selectedEdges,
    selectedEntityId: selectedPath.entities.at(-1).entity_id,
    path: {
      entityIds: selectedPath.entities.map((entity) => entity.entity_id),
      edgeIds: selectedPath.edges.map((graphEdge) => graphEdge.edge_id),
    },
    predicateFilters: state.predicateFilters,
    neighborhoodCursors: new Map(),
    nodeIntroductionDepth,
    edgeIntroductionDepth,
  });
}

export function canExpandTerminal(state, entityId) {
  return (
    state.path.entityIds.length > 0
    && state.path.edgeIds.length < 3
    && entityId === terminalEntityId(state)
  );
}

export function backtrackPath(state, retainedEntityId) {
  entityKind(retainedEntityId);
  const retainedDepth = state.path.entityIds.indexOf(retainedEntityId);
  if (retainedDepth < 0) fail("Backtracking target is not in the committed graph path.");
  const path = {
    entityIds: state.path.entityIds.slice(0, retainedDepth + 1),
    edgeIds: state.path.edgeIds.slice(0, retainedDepth),
  };
  const keptEdgeIds = new Set(path.edgeIds);
  for (const [edgeId, depth] of state.edgeIntroductionDepth) {
    if (depth <= retainedDepth) keptEdgeIds.add(edgeId);
  }
  const referencedNodeIds = new Set(path.entityIds);
  for (const edgeId of keptEdgeIds) {
    const graphEdge = state.edgesById.get(edgeId);
    if (graphEdge) {
      referencedNodeIds.add(graphEdge.subject_entity_id);
      referencedNodeIds.add(graphEdge.object_entity_id);
    }
  }

  const nodesById = new Map();
  const nodeIntroductionDepth = new Map();
  for (const [entityId, entity] of state.nodesById) {
    const depth = state.nodeIntroductionDepth.get(entityId);
    if (referencedNodeIds.has(entityId) || depth <= retainedDepth) {
      nodesById.set(entityId, entity);
      nodeIntroductionDepth.set(entityId, depth);
    }
  }
  const edgesById = new Map();
  const edgeIntroductionDepth = new Map();
  for (const edgeId of keptEdgeIds) {
    const graphEdge = state.edgesById.get(edgeId);
    if (graphEdge) {
      edgesById.set(edgeId, graphEdge);
      edgeIntroductionDepth.set(edgeId, state.edgeIntroductionDepth.get(edgeId));
    }
  }
  const selectedEntityId = nodesById.has(state.selectedEntityId)
    ? state.selectedEntityId
    : retainedEntityId;
  return copyState(state, {
    nodesById,
    edgesById,
    selectedEntityId,
    path,
    nodeIntroductionDepth,
    edgeIntroductionDepth,
    neighborhoodCursors: new Map(),
  });
}

export function clearPath(state) {
  return buildState({
    binding: state.binding,
    predicateFilters: state.predicateFilters,
  });
}

export function setPredicateFilters(state, predicates) {
  if (
    !Array.isArray(predicates)
    || predicates.length < 1
    || predicates.length > PREDICATES.length
    || new Set(predicates).size !== predicates.length
    || predicates.some((predicate) => !PREDICATE_SET.has(predicate))
  ) {
    fail("Graph predicate filters are invalid.");
  }
  return copyState(state, {
    predicateFilters: new Set([...predicates].sort()),
    neighborhoodCursors: new Map(),
  });
}
