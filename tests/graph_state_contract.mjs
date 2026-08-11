import assert from "node:assert/strict";
import test from "node:test";

import * as graphStateModule from "../src/hk_movie_rag/static/graph-state.js";

import {
  backtrackPath,
  canExpandTerminal,
  clearPath,
  createGraphState,
  createNeighborhoodRequestContext,
  followRelationship,
  inspectEntity,
  mergeEntityDetail,
  mergeNeighborhood,
  setPredicateFilters,
  startPathFromEntity,
} from "../src/hk_movie_rag/static/graph-state.js";

const PROJECTION_DIGEST = "a".repeat(64);
const BINDING = Object.freeze({
  projectionId: "v1.2-kg1",
  projectionDigest: PROJECTION_DIGEST,
  ragReleaseId: "v1.2-demo",
});
const API_BINDING = Object.freeze({
  projection_id: "v1.2-kg1",
  projection_digest: PROJECTION_DIGEST,
  rag_release_id: "v1.2-demo",
});

const ORIGIN_ID = "movie:1978_ZQ_001";
const SECOND_MOVIE_ID = "movie:1981_YM_001";
const THIRD_MOVIE_ID = "movie:1984_KG_001";
const PERSON_ID = `person-name:${"b".repeat(64)}`;
const OTHER_PERSON_ID = `person-name:${"c".repeat(64)}`;
const GENRE_ID = "genre:%E5%8B%95%E4%BD%9C";

function movieEntity(entityId, label) {
  const movieId = entityId.slice("movie:".length);
  return {
    ...API_BINDING,
    entity_id: entityId,
    entity_type: "movie",
    canonical_label: label,
    identity_status: "authoritative",
    identity_caveat: null,
    movie_payload_sha256: "d".repeat(64),
    evidence_set_sha256: null,
    aliases: [],
    movie_payload: {
      record_kind: "movie",
      movie_id: movieId,
      chinese_title: label,
      english_title: "",
      release_date: "1978",
      production_region: "香港",
      director: "袁和平",
      screenwriter: "",
      cast: "成龍",
      genre: "動作",
      runtime_minutes: "",
      production_company: "",
      data_source: "Release v1.2",
    },
    poster_url: null,
  };
}

function personEntity(entityId = PERSON_ID, label = "袁和平") {
  return {
    ...API_BINDING,
    entity_id: entityId,
    entity_type: "person",
    canonical_label: label,
    identity_status: "name_only",
    identity_caveat:
      "Matched by exact governed credit name within this Release; same-name people may be combined.",
    movie_payload_sha256: null,
    evidence_set_sha256: "e".repeat(64),
    aliases: [],
    movie_payload: null,
    poster_url: null,
  };
}

function genreEntity() {
  return {
    ...API_BINDING,
    entity_id: GENRE_ID,
    entity_type: "genre",
    canonical_label: "動作",
    identity_status: "authoritative",
    identity_caveat: null,
    movie_payload_sha256: null,
    evidence_set_sha256: "f".repeat(64),
    aliases: [],
    movie_payload: null,
    poster_url: null,
  };
}

function edge({
  edgeId,
  predicate,
  subject,
  object,
  sourceMovieId,
  sourceField,
}) {
  return {
    ...API_BINDING,
    edge_id: edgeId,
    predicate,
    subject_entity_id: subject,
    object_entity_id: object,
    source_movie_id: sourceMovieId,
    source_field: sourceField,
    source_value_sha256: "1".repeat(64),
    occurrence_count: 1,
    edge_payload_sha256: "2".repeat(64),
  };
}

const DIRECTED_EDGE = edge({
  edgeId: "1".repeat(64),
  predicate: "DIRECTED_BY",
  subject: ORIGIN_ID,
  object: PERSON_ID,
  sourceMovieId: "1978_ZQ_001",
  sourceField: "director",
});
const WRITTEN_EDGE = edge({
  edgeId: "2".repeat(64),
  predicate: "WRITTEN_BY",
  subject: ORIGIN_ID,
  object: PERSON_ID,
  sourceMovieId: "1978_ZQ_001",
  sourceField: "screenwriter",
});
const ACTED_EDGE = edge({
  edgeId: "3".repeat(64),
  predicate: "ACTED_IN",
  subject: PERSON_ID,
  object: ORIGIN_ID,
  sourceMovieId: "1978_ZQ_001",
  sourceField: "cast",
});
const PERSON_TO_SECOND = edge({
  edgeId: "4".repeat(64),
  predicate: "ACTED_IN",
  subject: PERSON_ID,
  object: SECOND_MOVIE_ID,
  sourceMovieId: "1981_YM_001",
  sourceField: "cast",
});
const PERSON_TO_THIRD = edge({
  edgeId: "5".repeat(64),
  predicate: "ACTED_IN",
  subject: PERSON_ID,
  object: THIRD_MOVIE_ID,
  sourceMovieId: "1984_KG_001",
  sourceField: "cast",
});
const SECOND_TO_GENRE = edge({
  edgeId: "6".repeat(64),
  predicate: "HAS_GENRE",
  subject: SECOND_MOVIE_ID,
  object: GENRE_ID,
  sourceMovieId: "1981_YM_001",
  sourceField: "genre",
});

function neighborhood({
  expanded = ORIGIN_ID,
  groups = [],
  cursor = null,
  hasMore = cursor !== null,
  binding = API_BINDING,
} = {}) {
  return {
    ...binding,
    origin_entity_id: ORIGIN_ID,
    expanded_entity_id: expanded,
    groups,
    next_cursor: cursor,
    has_more: hasMore,
  };
}

function initialState() {
  return startPathFromEntity(
    createGraphState(BINDING),
    movieEntity(ORIGIN_ID, "醉拳"),
  );
}

function originNeighborhood({ cursor = null } = {}) {
  return neighborhood({
    cursor,
    groups: [
      {
        entity: personEntity(),
        edges: [DIRECTED_EDGE, WRITTEN_EDGE, ACTED_EDGE].map((item) => structuredClone(item)),
      },
      { entity: genreEntity(), edges: [edge({
        edgeId: "7".repeat(64),
        predicate: "HAS_GENRE",
        subject: ORIGIN_ID,
        object: GENRE_ID,
        sourceMovieId: "1978_ZQ_001",
        sourceField: "genre",
      })] },
    ],
  });
}

function stateAtPerson() {
  const loaded = mergeNeighborhood(initialState(), originNeighborhood());
  return followRelationship(loaded, DIRECTED_EDGE.edge_id, PERSON_ID);
}

function returnedPathResponse({
  paths,
  source = ORIGIN_ID,
  target = GENRE_ID,
  binding = API_BINDING,
  incomplete = false,
} = {}) {
  return {
    ...binding,
    source_entity_id: source,
    target_entity_id: target,
    paths: paths ?? [{
      entities: [
        movieEntity(ORIGIN_ID, "醉拳"),
        personEntity(),
        movieEntity(SECOND_MOVIE_ID, "勇者無懼"),
        genreEntity(),
      ],
      edges: [DIRECTED_EDGE, PERSON_TO_SECOND, SECOND_TO_GENRE].map(
        (item) => structuredClone(item),
      ),
    }],
    incomplete,
  };
}

test("an explicit returned-path choice atomically replaces the visible graph snapshot", () => {
  const { commitReturnedPath } = graphStateModule;
  const prior = mergeNeighborhood(
    stateAtPerson(),
    personNeighborhood({ includeThird: true, cursor: "next-page" }),
  );
  const response = returnedPathResponse();

  assert.equal(prior.neighborhoodCursors.size, 1);
  const committed = commitReturnedPath(prior, response, 0);

  assert.deepEqual([...committed.nodesById.keys()], [
    ORIGIN_ID,
    PERSON_ID,
    SECOND_MOVIE_ID,
    GENRE_ID,
  ]);
  assert.deepEqual([...committed.edgesById.keys()], [
    DIRECTED_EDGE.edge_id,
    PERSON_TO_SECOND.edge_id,
    SECOND_TO_GENRE.edge_id,
  ]);
  assert.deepEqual(committed.path.entityIds, [
    ORIGIN_ID,
    PERSON_ID,
    SECOND_MOVIE_ID,
    GENRE_ID,
  ]);
  assert.deepEqual(committed.path.edgeIds, [
    DIRECTED_EDGE.edge_id,
    PERSON_TO_SECOND.edge_id,
    SECOND_TO_GENRE.edge_id,
  ]);
  assert.equal(committed.selectedEntityId, GENRE_ID);
  assert.deepEqual([...committed.nodeIntroductionDepth.entries()], [
    [ORIGIN_ID, 0],
    [PERSON_ID, 1],
    [SECOND_MOVIE_ID, 2],
    [GENRE_ID, 3],
  ]);
  assert.deepEqual([...committed.edgeIntroductionDepth.entries()], [
    [DIRECTED_EDGE.edge_id, 1],
    [PERSON_TO_SECOND.edge_id, 2],
    [SECOND_TO_GENRE.edge_id, 3],
  ]);
  assert.deepEqual(
    [...committed.predicateFilters],
    ["ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY"],
  );
  assert.equal(committed.neighborhoodCursors.size, 0);
  assert.deepEqual(prior.path.entityIds, [ORIGIN_ID, PERSON_ID]);
  assert.equal(prior.nodesById.has(THIRD_MOVIE_ID), true);

  const filtered = setPredicateFilters(prior, ["DIRECTED_BY", "HAS_GENRE"]);
  const filteredCommit = commitReturnedPath(filtered, response, 0);
  assert.deepEqual([...filteredCommit.predicateFilters], ["DIRECTED_BY", "HAS_GENRE"]);
});

test("returned-path commit validates the complete response and rejects every defect atomically", () => {
  const { commitReturnedPath } = graphStateModule;
  assert.equal(typeof commitReturnedPath, "function");
  const state = stateAtPerson();
  const before = {
    nodes: [...state.nodesById.entries()],
    edges: [...state.edgesById.entries()],
    selected: state.selectedEntityId,
    path: state.path,
    filters: [...state.predicateFilters],
  };
  const valid = returnedPathResponse();
  const malformed = [];

  const cyclic = returnedPathResponse();
  cyclic.paths[0].cycle = cyclic;
  malformed.push(cyclic);
  malformed.push({ ...valid, projection_digest: "9".repeat(64) });
  malformed.push({ ...valid, source_entity_id: "movie:../escape" });
  malformed.push({ ...valid, target_entity_id: SECOND_MOVIE_ID });
  malformed.push({ ...valid, incomplete: "false" });
  malformed.push({ ...valid, paths: [] });

  const tooShort = structuredClone(valid);
  tooShort.paths[0] = { entities: [tooShort.paths[0].entities[0]], edges: [] };
  malformed.push(tooShort);
  const tooLong = structuredClone(valid);
  tooLong.paths[0].entities.push(movieEntity(THIRD_MOVIE_ID, "快餐車"));
  tooLong.paths[0].edges.push(PERSON_TO_THIRD);
  malformed.push(tooLong);
  const duplicateEntity = structuredClone(valid);
  duplicateEntity.paths[0].entities[2] = structuredClone(duplicateEntity.paths[0].entities[0]);
  malformed.push(duplicateEntity);
  const duplicateEdge = structuredClone(valid);
  duplicateEdge.paths[0].edges[1] = structuredClone(duplicateEdge.paths[0].edges[0]);
  malformed.push(duplicateEdge);
  const discontinuous = structuredClone(valid);
  discontinuous.paths[0].edges[1].object_entity_id = THIRD_MOVIE_ID;
  discontinuous.paths[0].edges[1].source_movie_id = "1984_KG_001";
  malformed.push(discontinuous);
  const reversedDirection = structuredClone(valid);
  reversedDirection.paths[0].edges[1].subject_entity_id = SECOND_MOVIE_ID;
  reversedDirection.paths[0].edges[1].object_entity_id = PERSON_ID;
  malformed.push(reversedDirection);
  const wrongSource = structuredClone(valid);
  wrongSource.paths[0].edges[1].source_field = "director";
  malformed.push(wrongSource);
  const nestedCrossBinding = structuredClone(valid);
  nestedCrossBinding.paths[0].entities[1].projection_digest = "9".repeat(64);
  malformed.push(nestedCrossBinding);
  const conflictWithLoadedEntity = structuredClone(valid);
  conflictWithLoadedEntity.paths[0].entities[0].canonical_label = "衝突標題";
  malformed.push(conflictWithLoadedEntity);
  const conflictWithLoadedEdge = structuredClone(valid);
  conflictWithLoadedEdge.paths[0].edges[0].occurrence_count = 2;
  malformed.push(conflictWithLoadedEdge);
  const conflictingCandidate = structuredClone(valid);
  const secondPath = structuredClone(conflictingCandidate.paths[0]);
  secondPath.entities[1].canonical_label = "衝突人物";
  conflictingCandidate.paths.push(secondPath);
  malformed.push(conflictingCandidate);
  const duplicateCandidate = structuredClone(valid);
  duplicateCandidate.paths.push(structuredClone(duplicateCandidate.paths[0]));
  malformed.push(duplicateCandidate);

  for (const response of malformed) {
    assert.throws(() => commitReturnedPath(state, response, 0), TypeError);
    assert.deepEqual([...state.nodesById.entries()], before.nodes);
    assert.deepEqual([...state.edgesById.entries()], before.edges);
    assert.equal(state.selectedEntityId, before.selected);
    assert.equal(state.path, before.path);
    assert.deepEqual([...state.predicateFilters], before.filters);
  }
  for (const pathIndex of [-1, 1, 0.5, "0", null]) {
    assert.throws(() => commitReturnedPath(state, valid, pathIndex), TypeError);
  }
});

function personNeighborhood({ includeThird = false, cursor = null } = {}) {
  const groups = [
    {
      entity: movieEntity(SECOND_MOVIE_ID, "勇者無懼"),
      edges: [structuredClone(PERSON_TO_SECOND)],
    },
  ];
  if (includeThird) {
    groups.push({
      entity: movieEntity(THIRD_MOVIE_ID, "快餐車"),
      edges: [structuredClone(PERSON_TO_THIRD)],
    });
  }
  return neighborhood({ expanded: PERSON_ID, groups, cursor });
}

test("an explicit bound candidate establishes the only one-node origin", () => {
  const empty = createGraphState(BINDING);
  const candidate = movieEntity(ORIGIN_ID, "醉拳");
  const started = startPathFromEntity(empty, candidate);

  assert.deepEqual(empty.path, { entityIds: [], edgeIds: [] });
  assert.deepEqual(started.path, { entityIds: [ORIGIN_ID], edgeIds: [] });
  assert.equal(started.selectedEntityId, ORIGIN_ID);
  assert.equal(started.nodesById.get(ORIGIN_ID).canonical_label, "醉拳");

  const stale = movieEntity(ORIGIN_ID, "醉拳");
  stale.projection_digest = "9".repeat(64);
  assert.throws(() => startPathFromEntity(empty, stale), /binding/i);
  assert.deepEqual(empty.path, { entityIds: [], edgeIds: [] });
});

test("entity detail merges atomically and conflicting detail is rejected", () => {
  const state = initialState();
  const detail = { ...API_BINDING, entity: movieEntity(ORIGIN_ID, "醉拳") };
  const merged = mergeEntityDetail(state, detail);
  assert.equal(merged.nodesById.get(ORIGIN_ID).canonical_label, "醉拳");
  assert.notStrictEqual(merged.nodesById, state.nodesById);

  const conflict = structuredClone(detail);
  conflict.entity.canonical_label = "錯誤標題";
  assert.throws(() => mergeEntityDetail(state, conflict), /conflicting entity/i);

  const stale = structuredClone(detail);
  stale.projection_id = "stale-projection";
  assert.throws(() => mergeEntityDetail(state, stale), /binding/i);
  assert.equal(state.nodesById.get(ORIGIN_ID).canonical_label, "醉拳");
});

test("neighborhood request context snapshots path terminal filters and page size", () => {
  const state = setPredicateFilters(initialState(), ["HAS_GENRE", "DIRECTED_BY"]);
  assert.deepEqual(createNeighborhoodRequestContext(state, 12), {
    path: { entityIds: [ORIGIN_ID], edgeIds: [] },
    terminalEntityId: ORIGIN_ID,
    predicates: ["DIRECTED_BY", "HAS_GENRE"],
    pageSize: 12,
  });
});

test("a same-binding response cannot merge after its request context becomes stale", () => {
  const requestedState = initialState();
  const requestContext = createNeighborhoodRequestContext(requestedState, 30);
  const currentState = setPredicateFilters(requestedState, ["DIRECTED_BY"]);

  assert.throws(
    () => mergeNeighborhood(currentState, originNeighborhood(), {
      pageSize: 30,
      requestContext,
    }),
    /stale request context/i,
  );
  assert.equal(currentState.nodesById.size, 1);
  assert.equal(currentState.edgesById.size, 0);
});

test("neighborhood edges must remain inside the captured predicate filter", () => {
  const state = setPredicateFilters(initialState(), ["DIRECTED_BY"]);
  const response = neighborhood({
    groups: [{ entity: personEntity(), edges: [structuredClone(ACTED_EDGE)] }],
  });
  assert.throws(() => mergeNeighborhood(state, response), /predicate filter/i);
  assert.equal(state.edgesById.size, 0);
});

test("state collections and paths are immutable across inspection", () => {
  const before = mergeNeighborhood(initialState(), originNeighborhood());
  const beforePath = structuredClone(before.path);
  const after = inspectEntity(before, PERSON_ID);

  assert.equal(before.selectedEntityId, ORIGIN_ID);
  assert.equal(after.selectedEntityId, PERSON_ID);
  assert.deepEqual(after.path, beforePath);
  assert.notStrictEqual(after.path.entityIds, before.path.entityIds);
  assert.notStrictEqual(after.path.edgeIds, before.path.edgeIds);
  assert.notStrictEqual(after.nodesById, before.nodesById);
  assert.notStrictEqual(after.edgesById, before.edgesById);
  assert.notStrictEqual(after.predicateFilters, before.predicateFilters);
  assert.notStrictEqual(after.neighborhoodCursors, before.neighborhoodCursors);
  assert.doesNotThrow(() => JSON.stringify([...after.nodesById.values()]));
});

test("every public state collection rejects direct external mutation", () => {
  const state = mergeNeighborhood(initialState(), originNeighborhood({ cursor: "next-page" }));
  const maps = [
    state.nodesById,
    state.edgesById,
    state.neighborhoodCursors,
    state.nodeIntroductionDepth,
    state.edgeIntroductionDepth,
  ];
  for (const collection of maps) {
    const before = [...collection];
    assert.equal(collection instanceof Map, true);
    assert.throws(
      () => collection.set("attacker", { uri: "gs://private-bucket/object" }),
      /read-only/i,
    );
    assert.throws(() => collection.delete(before[0][0]), /read-only/i);
    assert.throws(() => collection.clear(), /read-only/i);
    assert.deepEqual([...collection], before);
  }

  const predicatesBefore = [...state.predicateFilters];
  assert.equal(state.predicateFilters instanceof Set, true);
  assert.throws(() => state.predicateFilters.add("ATTACKER_FACT"), /read-only/i);
  assert.throws(() => state.predicateFilters.delete("ACTED_IN"), /read-only/i);
  assert.throws(() => state.predicateFilters.clear(), /read-only/i);
  assert.deepEqual([...state.predicateFilters], predicatesBefore);

  assert.equal(Object.isFrozen(state), true);
  assert.equal(Object.isFrozen(state.binding), true);
  assert.equal(Object.isFrozen(state.path), true);
  assert.equal(Object.isFrozen(state.path.entityIds), true);
  assert.equal(Object.isFrozen(state.path.edgeIds), true);
  assert.equal(Object.isFrozen(state.nodesById), true);
  assert.equal(Object.isFrozen(state.edgesById), true);
  assert.equal(Object.isFrozen(state.predicateFilters), true);
  assert.equal(Object.isFrozen(state.neighborhoodCursors), true);
  assert.equal(Object.isFrozen(state.nodeIntroductionDepth), true);
  assert.equal(Object.isFrozen(state.edgeIntroductionDepth), true);
  assert.equal(Object.isFrozen(state.nodesById.get(ORIGIN_ID)), true);
  assert.equal(Object.isFrozen(state.nodesById.get(ORIGIN_ID).movie_payload), true);
  assert.equal(Object.isFrozen(state.edgesById.get(DIRECTED_EDGE.edge_id)), true);
});

const PUBLIC_MAP_FIELDS = Object.freeze([
  "nodesById",
  "edgesById",
  "neighborhoodCursors",
  "nodeIntroductionDepth",
  "edgeIntroductionDepth",
]);

const NATIVE_MAP_MUTATIONS = Object.freeze([
  ["set", (collection) => Map.prototype.set.call(
    collection,
    "attacker",
    { uri: "gs://private-bucket/object" },
  )],
  ["delete", (collection, before) => Map.prototype.delete.call(collection, before[0][0])],
  ["clear", (collection) => Map.prototype.clear.call(collection)],
]);

for (const field of PUBLIC_MAP_FIELDS) {
  for (const [method, mutate] of NATIVE_MAP_MUTATIONS) {
    test(`Map.prototype.${method}.call cannot mutate ${field}`, () => {
      const state = mergeNeighborhood(
        initialState(),
        originNeighborhood({ cursor: "next-page" }),
      );
      const collection = state[field];
      const before = [...collection];
      assert.equal(before.length > 0, true, `${field} fixture must be populated`);

      assert.throws(() => mutate(collection, before), TypeError);

      assert.deepEqual([...collection], before);
    });
  }
}

const NATIVE_SET_MUTATIONS = Object.freeze([
  ["add", (collection) => Set.prototype.add.call(collection, "ATTACKER_FACT")],
  ["delete", (collection, before) => Set.prototype.delete.call(collection, before[0])],
  ["clear", (collection) => Set.prototype.clear.call(collection)],
]);

for (const [method, mutate] of NATIVE_SET_MUTATIONS) {
  test(`Set.prototype.${method}.call cannot mutate predicateFilters`, () => {
    const collection = initialState().predicateFilters;
    const before = [...collection];

    assert.throws(() => mutate(collection, before), TypeError);

    assert.deepEqual([...collection], before);
  });
}

test("readonly collection read APIs never expose their backing collections", () => {
  const state = mergeNeighborhood(initialState(), originNeighborhood({ cursor: "next-page" }));
  for (const field of PUBLIC_MAP_FIELDS) {
    const collection = state[field];
    const expectedEntries = [...collection];
    const [firstKey, firstValue] = expectedEntries[0];
    assert.equal(collection instanceof Map, true);
    assert.equal(collection.size, expectedEntries.length);
    assert.equal(collection.has(firstKey), true);
    assert.strictEqual(collection.get(firstKey), firstValue);
    assert.deepEqual([...collection.entries()], expectedEntries);
    assert.deepEqual([...collection.keys()], expectedEntries.map(([key]) => key));
    assert.deepEqual([...collection.values()], expectedEntries.map(([, value]) => value));

    const receiver = Object.freeze({ field });
    const callbackEntries = [];
    collection.forEach(function collect(value, key, exposedCollection) {
      assert.strictEqual(this, receiver);
      assert.strictEqual(exposedCollection, collection);
      assert.throws(
        () => Map.prototype.set.call(exposedCollection, "attacker", "fact"),
        TypeError,
      );
      callbackEntries.push([key, value]);
    }, receiver);
    assert.deepEqual(callbackEntries, expectedEntries);
    assert.equal(Object.isFrozen(collection), true);
  }

  const predicates = state.predicateFilters;
  const expectedPredicates = [...predicates];
  assert.equal(predicates instanceof Set, true);
  assert.equal(predicates.size, expectedPredicates.length);
  assert.equal(predicates.has(expectedPredicates[0]), true);
  assert.deepEqual([...predicates.entries()], expectedPredicates.map((value) => [value, value]));
  assert.deepEqual([...predicates.keys()], expectedPredicates);
  assert.deepEqual([...predicates.values()], expectedPredicates);
  const callbackValues = [];
  predicates.forEach((value, key, exposedCollection) => {
    assert.equal(key, value);
    assert.strictEqual(exposedCollection, predicates);
    assert.throws(
      () => Set.prototype.add.call(exposedCollection, "ATTACKER_FACT"),
      TypeError,
    );
    callbackValues.push(value);
  });
  assert.deepEqual(callbackValues, expectedPredicates);
  assert.equal(Object.isFrozen(predicates), true);
});

test("readonly collection reflection cannot replace properties prototypes or extensibility", () => {
  const state = mergeNeighborhood(initialState(), originNeighborhood({ cursor: "next-page" }));
  const collections = [
    ...PUBLIC_MAP_FIELDS.map((field) => state[field]),
    state.predicateFilters,
  ];
  for (const collection of collections) {
    const before = [...collection];
    const expectedPrototype = collection instanceof Map ? Map.prototype : Set.prototype;
    for (const mutate of [
      () => Reflect.set(collection, "escape", "attacker"),
      () => Reflect.defineProperty(collection, "escape", { value: "attacker" }),
      () => Reflect.deleteProperty(collection, "size"),
      () => Reflect.setPrototypeOf(collection, null),
      () => Reflect.preventExtensions(collection),
    ]) {
      assert.throws(mutate, TypeError);
    }
    assert.strictEqual(Object.getPrototypeOf(collection), expectedPrototype);
    assert.equal(Object.isFrozen(collection), true);
    assert.deepEqual([...collection], before);
  }
});

function interceptCollectionPrototypeReads(prototype, methodKeys, capturedReceivers) {
  const methodDescriptors = methodKeys.map((key) => [
    key,
    Object.getOwnPropertyDescriptor(prototype, key),
  ]);
  const sizeDescriptor = Object.getOwnPropertyDescriptor(prototype, "size");
  for (const [key, descriptor] of methodDescriptors) {
    Object.defineProperty(prototype, key, {
      ...descriptor,
      value: function interceptedCollectionRead(...args) {
        capturedReceivers.push(this);
        return Reflect.apply(descriptor.value, this, args);
      },
    });
  }
  Object.defineProperty(prototype, "size", {
    ...sizeDescriptor,
    get() {
      capturedReceivers.push(this);
      return Reflect.apply(sizeDescriptor.get, this, []);
    },
  });
  return () => {
    for (const [key, descriptor] of methodDescriptors) {
      Object.defineProperty(prototype, key, descriptor);
    }
    Object.defineProperty(prototype, "size", sizeDescriptor);
  };
}

test("post-import Map prototype monkeypatches cannot observe a readonly backing Map", () => {
  const collection = mergeNeighborhood(
    initialState(),
    originNeighborhood({ cursor: "next-page" }),
  ).nodesById;
  const capturedReceivers = [];
  const restore = interceptCollectionPrototypeReads(
    Map.prototype,
    ["get", "has", "entries", "keys", "values", "forEach", Symbol.iterator],
    capturedReceivers,
  );
  try {
    assert.equal(collection.size, 3);
    assert.equal(collection.has(ORIGIN_ID), true);
    assert.equal(collection.get(ORIGIN_ID).canonical_label, "醉拳");
    assert.equal(collection.entries().next().done, false);
    assert.equal(collection.keys().next().done, false);
    assert.equal(collection.values().next().done, false);
    collection.forEach(() => {});
    assert.equal(collection[Symbol.iterator]().next().done, false);
  } finally {
    restore();
  }

  for (const backing of capturedReceivers) {
    Reflect.apply(Map.prototype.set, backing, ["attacker", "fact"]);
  }
  assert.deepEqual(capturedReceivers, []);
  assert.equal(collection.has("attacker"), false);
});

test("post-import Set prototype monkeypatches cannot observe a readonly backing Set", () => {
  const collection = initialState().predicateFilters;
  const capturedReceivers = [];
  const restore = interceptCollectionPrototypeReads(
    Set.prototype,
    ["has", "entries", "keys", "values", "forEach", Symbol.iterator],
    capturedReceivers,
  );
  try {
    assert.equal(collection.size, 4);
    assert.equal(collection.has("ACTED_IN"), true);
    assert.equal(collection.entries().next().done, false);
    assert.equal(collection.keys().next().done, false);
    assert.equal(collection.values().next().done, false);
    collection.forEach(() => {});
    assert.equal(collection[Symbol.iterator]().next().done, false);
  } finally {
    restore();
  }

  for (const backing of capturedReceivers) {
    Reflect.apply(Set.prototype.add, backing, ["ATTACKER_FACT"]);
  }
  assert.deepEqual(capturedReceivers, []);
  assert.equal(collection.has("ATTACKER_FACT"), false);
});

for (const [kind, collectionFactory] of [
  ["Map", () => initialState().nodesById],
  ["Set", () => initialState().predicateFilters],
]) {
  test(`readonly ${kind} forEach ignores a callback's shadowed call property`, () => {
    const collection = collectionFactory();
    let calls = 0;
    function callback(_value, _key, exposedCollection) {
      calls += 1;
      assert.strictEqual(exposedCollection, collection);
    }
    Object.defineProperty(callback, "call", { value: null });

    collection.forEach(callback);

    assert.equal(calls, collection.size);
  });
}

test("merge retains parallel edges and canonical person to ACTED_IN to movie direction", () => {
  const response = originNeighborhood();
  const before = initialState();
  const after = mergeNeighborhood(before, response);

  assert.equal(before.nodesById.size, 1);
  assert.equal(before.edgesById.size, 0);
  assert.equal(after.nodesById.size, 3);
  assert.equal(after.edgesById.size, 4);
  assert.equal(after.edgesById.get(ACTED_EDGE.edge_id).subject_entity_id, PERSON_ID);
  assert.equal(after.edgesById.get(ACTED_EDGE.edge_id).object_entity_id, ORIGIN_ID);

  response.groups[0].entity.canonical_label = "tampered after merge";
  assert.equal(after.nodesById.get(PERSON_ID).canonical_label, "袁和平");
  assert.equal(Object.isFrozen(after.nodesById.get(PERSON_ID)), true);
  assert.equal(Object.isFrozen(after.nodesById.get(PERSON_ID).aliases), true);
});

test("structural equality ignores object key insertion order", () => {
  const once = mergeNeighborhood(initialState(), originNeighborhood());
  const reordered = originNeighborhood();
  reordered.groups[0].entity = Object.fromEntries(
    Object.entries(reordered.groups[0].entity).reverse(),
  );
  reordered.groups[0].entity.movie_payload = null;
  reordered.groups[0].edges[0] = Object.fromEntries(
    Object.entries(reordered.groups[0].edges[0]).reverse(),
  );

  const twice = mergeNeighborhood(once, reordered);
  assert.equal(twice.nodesById.size, once.nodesById.size);
  assert.equal(twice.edgesById.size, once.edgesById.size);
});

test("non-JSON-safe nested response values reject without partial mutation", () => {
  const unsafeValues = [undefined, () => {}, Symbol("unsafe"), Number.NaN, Infinity];
  for (const unsafe of unsafeValues) {
    const response = originNeighborhood();
    response.groups[0].entity.aliases = [{ unsafe }];
    const before = initialState();
    assert.throws(() => mergeNeighborhood(before, response), /JSON-safe/i);
    assert.equal(before.nodesById.size, 1);
    assert.equal(before.edgesById.size, 0);
  }

  const cyclic = originNeighborhood();
  cyclic.groups[0].entity.aliases = [];
  cyclic.groups[0].entity.aliases.push(cyclic.groups[0].entity.aliases);
  assert.throws(() => mergeNeighborhood(initialState(), cyclic), /JSON-safe/i);
});

test("identical duplicate nodes and edges de-duplicate while conflicts reject atomically", () => {
  const once = mergeNeighborhood(initialState(), originNeighborhood());
  const twice = mergeNeighborhood(once, originNeighborhood());
  assert.equal(twice.nodesById.size, once.nodesById.size);
  assert.equal(twice.edgesById.size, once.edgesById.size);

  const nodeConflict = originNeighborhood();
  nodeConflict.groups[0].entity.canonical_label = "另一位人物";
  assert.throws(() => mergeNeighborhood(once, nodeConflict), /conflicting entity/i);

  const edgeConflict = originNeighborhood();
  edgeConflict.groups[0].edges[0].occurrence_count = 2;
  assert.throws(() => mergeNeighborhood(once, edgeConflict), /conflicting edge/i);
  assert.equal(once.nodesById.get(PERSON_ID).canonical_label, "袁和平");
  assert.equal(once.edgesById.get(DIRECTED_EDGE.edge_id).occurrence_count, 1);
});

test("nested bindings and stale top-level bindings reject before state mutation", () => {
  const before = initialState();
  const staleTop = originNeighborhood();
  staleTop.projection_digest = "9".repeat(64);
  assert.throws(() => mergeNeighborhood(before, staleTop), /binding/i);

  const staleNode = originNeighborhood();
  staleNode.groups[0].entity.rag_release_id = "stale-release";
  assert.throws(() => mergeNeighborhood(before, staleNode), /binding/i);

  const staleEdge = originNeighborhood();
  staleEdge.groups[0].edges[0].projection_id = "stale-projection";
  assert.throws(() => mergeNeighborhood(before, staleEdge), /binding/i);
  assert.equal(before.nodesById.size, 1);
  assert.equal(before.edgesById.size, 0);
});

test("malformed IDs, endpoints, and reversed ACTED_IN direction reject", () => {
  const malformedNode = originNeighborhood();
  malformedNode.groups[0].entity.entity_id = "person-name:not-a-digest";
  assert.throws(() => mergeNeighborhood(initialState(), malformedNode), /entity id/i);

  const wrongEndpoint = originNeighborhood();
  wrongEndpoint.groups[0].edges[0].object_entity_id = OTHER_PERSON_ID;
  assert.throws(() => mergeNeighborhood(initialState(), wrongEndpoint), /endpoint/i);

  const reversedCast = originNeighborhood();
  reversedCast.groups[0].edges[2].subject_entity_id = ORIGIN_ID;
  reversedCast.groups[0].edges[2].object_entity_id = PERSON_ID;
  assert.throws(() => mergeNeighborhood(initialState(), reversedCast), /direction/i);

  const invalidGenre = originNeighborhood();
  invalidGenre.groups[1].entity.entity_id = "genre:%FF";
  assert.throws(() => mergeNeighborhood(initialState(), invalidGenre), /entity id/i);

  for (const invalidId of [
    "genre:%2F",
    "genre:%5C",
    "genre:%EF%BC%8F",
    "genre:%EF%BC%BC",
    "genre:%E2%88%95",
    "genre:%E2%81%84",
    "genre:%E2%A7%B5",
    "genre:.",
    "genre:..",
    "movie:.",
    "movie:..",
  ]) {
    const invalid = genreEntity();
    invalid.entity_id = invalidId;
    assert.throws(
      () => startPathFromEntity(createGraphState(BINDING), invalid),
      /entity id/i,
    );
  }

  const dotMovie = movieEntity("movie:.governed", "點號電影");
  const dotState = startPathFromEntity(createGraphState(BINDING), dotMovie);
  assert.deepEqual(dotState.path.entityIds, ["movie:.governed"]);

  const wrongSourceMovie = originNeighborhood();
  wrongSourceMovie.groups[0].edges[0].source_movie_id = "another_movie";
  assert.throws(() => mergeNeighborhood(initialState(), wrongSourceMovie), /source movie/i);
});

test("person and genre identity caveats remain bound to their governed entity types", () => {
  const missingPersonCaveat = originNeighborhood();
  missingPersonCaveat.groups[0].entity.identity_caveat = null;
  assert.throws(() => mergeNeighborhood(initialState(), missingPersonCaveat), /identity/i);

  const inventedGenreCaveat = originNeighborhood();
  inventedGenreCaveat.groups[1].entity.identity_caveat = "invented caveat";
  assert.throws(() => mergeNeighborhood(initialState(), inventedGenreCaveat), /identity/i);
});

test("duplicate groups and duplicate page edges reject atomically", () => {
  const duplicateGroup = originNeighborhood();
  duplicateGroup.groups.push(structuredClone(duplicateGroup.groups[0]));
  assert.throws(() => mergeNeighborhood(initialState(), duplicateGroup), /duplicate group/i);

  const duplicateEdge = originNeighborhood();
  duplicateEdge.groups[0].edges.push(structuredClone(DIRECTED_EDGE));
  assert.throws(() => mergeNeighborhood(initialState(), duplicateEdge), /duplicate edge/i);

  const seeded = mergeNeighborhood(initialState(), originNeighborhood());
  const lateConflict = neighborhood({
    groups: [
      {
        entity: movieEntity(SECOND_MOVIE_ID, "勇者無懼"),
        edges: [edge({
          edgeId: "8".repeat(64),
          predicate: "DIRECTED_BY",
          subject: SECOND_MOVIE_ID,
          object: OTHER_PERSON_ID,
          sourceMovieId: "1981_YM_001",
          sourceField: "director",
        })],
      },
      {
        entity: personEntity(PERSON_ID, "錯誤人物"),
        edges: [DIRECTED_EDGE],
      },
    ],
  });
  lateConflict.groups[0].entity = personEntity(OTHER_PERSON_ID, "另一人物");
  lateConflict.groups[0].edges[0].subject_entity_id = ORIGIN_ID;
  lateConflict.groups[0].edges[0].source_movie_id = "1978_ZQ_001";

  assert.throws(() => mergeNeighborhood(seeded, lateConflict), /conflicting entity/i);
  assert.equal(seeded.nodesById.has(OTHER_PERSON_ID), false);
  assert.equal(seeded.edgesById.has("8".repeat(64)), false);
});

test("a neighborhood group must name the distinct adjacent edge endpoint", () => {
  const before = initialState();
  const malformed = neighborhood({
    groups: [{
      entity: movieEntity(ORIGIN_ID, "醉拳"),
      edges: [structuredClone(DIRECTED_EDGE)],
    }],
  });

  assert.throws(() => mergeNeighborhood(before, malformed), /group|adjacent|endpoint/i);
  assert.equal(before.edgesById.size, 0);
  assert.equal(before.nodesById.has(PERSON_ID), false);
});

test("following one exact parallel edge appends only that edge", () => {
  const before = mergeNeighborhood(initialState(), originNeighborhood());
  const after = followRelationship(before, WRITTEN_EDGE.edge_id, PERSON_ID);

  assert.deepEqual(after.path.edgeIds, [WRITTEN_EDGE.edge_id]);
  assert.deepEqual(after.path.entityIds, [ORIGIN_ID, PERSON_ID]);
  assert.equal(after.selectedEntityId, PERSON_ID);
  assert.deepEqual(before.path.edgeIds, []);
  assert.deepEqual(before.path.entityIds, [ORIGIN_ID]);
});

test("following rejects discontinuity, unknown adjacency, repeated edges, and cycles", () => {
  const loaded = mergeNeighborhood(initialState(), originNeighborhood());
  assert.throws(
    () => followRelationship(loaded, DIRECTED_EDGE.edge_id, GENRE_ID),
    /exact edge/i,
  );
  assert.throws(
    () => followRelationship(loaded, "9".repeat(64), PERSON_ID),
    /loaded edge/i,
  );

  const atPerson = followRelationship(loaded, DIRECTED_EDGE.edge_id, PERSON_ID);
  assert.throws(
    () => followRelationship(atPerson, DIRECTED_EDGE.edge_id, ORIGIN_ID),
    /repeated edge|cycle/i,
  );
  assert.deepEqual(atPerson.path.entityIds, [ORIGIN_ID, PERSON_ID]);
});

test("only the exact breadcrumb terminal can expand and a three-edge path cannot add a fourth", () => {
  let state = stateAtPerson();
  assert.equal(canExpandTerminal(state, ORIGIN_ID), false);
  assert.equal(canExpandTerminal(state, PERSON_ID), true);
  assert.throws(
    () => mergeNeighborhood(state, neighborhood({ expanded: ORIGIN_ID })),
    /terminal/i,
  );

  state = mergeNeighborhood(state, personNeighborhood());
  state = followRelationship(state, PERSON_TO_SECOND.edge_id, SECOND_MOVIE_ID);
  state = mergeNeighborhood(state, neighborhood({
    expanded: SECOND_MOVIE_ID,
    groups: [{ entity: genreEntity(), edges: [SECOND_TO_GENRE] }],
  }));
  state = followRelationship(state, SECOND_TO_GENRE.edge_id, GENRE_ID);

  assert.equal(state.path.edgeIds.length, 3);
  assert.equal(canExpandTerminal(state, GENRE_ID), false);
  assert.throws(
    () => mergeNeighborhood(state, neighborhood({ expanded: GENRE_ID })),
    /three edges/i,
  );
  assert.throws(
    () => followRelationship(state, "7".repeat(64), ORIGIN_ID),
    /three edges/i,
  );
});

test("inspection of a loaded nonterminal node never changes the committed path", () => {
  const before = stateAtPerson();
  const after = inspectEntity(before, GENRE_ID);
  assert.deepEqual(after.path.entityIds, [ORIGIN_ID, PERSON_ID]);
  assert.deepEqual(after.path.edgeIds, [DIRECTED_EDGE.edge_id]);
  assert.equal(after.selectedEntityId, GENRE_ID);
});

test("backtracking removes only elements introduced beyond the retained depth", () => {
  let state = stateAtPerson();
  state = mergeNeighborhood(state, personNeighborhood({ includeThird: true }));
  state = followRelationship(state, PERSON_TO_SECOND.edge_id, SECOND_MOVIE_ID);
  state = inspectEntity(state, THIRD_MOVIE_ID);

  const after = backtrackPath(state, PERSON_ID);

  assert.deepEqual(after.path.entityIds, [ORIGIN_ID, PERSON_ID]);
  assert.deepEqual(after.path.edgeIds, [DIRECTED_EDGE.edge_id]);
  assert.equal(after.nodesById.has(ORIGIN_ID), true);
  assert.equal(after.nodesById.has(PERSON_ID), true);
  assert.equal(after.nodesById.has(GENRE_ID), true);
  assert.equal(after.edgesById.has(WRITTEN_EDGE.edge_id), true);
  assert.equal(after.edgesById.has(ACTED_EDGE.edge_id), true);
  assert.equal(after.nodesById.has(SECOND_MOVIE_ID), false);
  assert.equal(after.nodesById.has(THIRD_MOVIE_ID), false);
  assert.equal(after.edgesById.has(PERSON_TO_SECOND.edge_id), false);
  assert.equal(after.edgesById.has(PERSON_TO_THIRD.edge_id), false);
  assert.equal(after.selectedEntityId, PERSON_ID);
});

test("clear resets graph content and cursors while preserving binding and filters", () => {
  const filtered = setPredicateFilters(stateAtPerson(), ["HAS_GENRE", "DIRECTED_BY"]);
  const after = clearPath(filtered);

  assert.deepEqual(after.binding, BINDING);
  assert.deepEqual([...after.predicateFilters], ["DIRECTED_BY", "HAS_GENRE"]);
  assert.equal(after.nodesById.size, 0);
  assert.equal(after.edgesById.size, 0);
  assert.equal(after.selectedEntityId, null);
  assert.deepEqual(after.path, { entityIds: [], edgeIds: [] });
  assert.equal(after.neighborhoodCursors.size, 0);
});

test("predicate filters have stable governed order and never mutate the caller", () => {
  const before = initialState();
  const after = setPredicateFilters(before, ["HAS_GENRE", "DIRECTED_BY"]);
  assert.deepEqual([...after.predicateFilters], ["DIRECTED_BY", "HAS_GENRE"]);
  assert.deepEqual([...before.predicateFilters], [
    "ACTED_IN",
    "DIRECTED_BY",
    "HAS_GENRE",
    "WRITTEN_BY",
  ]);
  assert.throws(
    () => setPredicateFilters(before, ["DIRECTED_BY", "INVENTED_EDGE"]),
    /predicate/i,
  );
  assert.throws(() => setPredicateFilters(before, []), /predicate/i);
});

test("pagination merges complete groups and binds cursors to path, filters, and page size", () => {
  const pageOne = neighborhood({
    groups: [{ entity: personEntity(), edges: [DIRECTED_EDGE, WRITTEN_EDGE, ACTED_EDGE] }],
    cursor: "next-neighborhood-page",
  });
  const first = mergeNeighborhood(initialState(), pageOne, { pageSize: 1 });
  const firstKey = [...first.neighborhoodCursors.keys()][0];
  assert.equal(first.neighborhoodCursors.get(firstKey), "next-neighborhood-page");

  const second = mergeNeighborhood(first, neighborhood({
    groups: [{ entity: genreEntity(), edges: [edge({
      edgeId: "7".repeat(64),
      predicate: "HAS_GENRE",
      subject: ORIGIN_ID,
      object: GENRE_ID,
      sourceMovieId: "1978_ZQ_001",
      sourceField: "genre",
    })] }],
  }), { pageSize: 1 });
  assert.equal(second.nodesById.size, 3);
  assert.equal(second.edgesById.size, 4);
  assert.equal(second.neighborhoodCursors.get(firstKey), null);

  const differentPageSize = mergeNeighborhood(initialState(), pageOne, { pageSize: 2 });
  const pageSizeKey = [...differentPageSize.neighborhoodCursors.keys()][0];
  assert.notEqual(pageSizeKey, firstKey);

  const filtered = setPredicateFilters(initialState(), ["DIRECTED_BY"]);
  const directedPage = neighborhood({
    groups: [{ entity: personEntity(), edges: [structuredClone(DIRECTED_EDGE)] }],
    cursor: "next-neighborhood-page",
  });
  const differentFilter = mergeNeighborhood(filtered, directedPage, { pageSize: 1 });
  const filterKey = [...differentFilter.neighborhoodCursors.keys()][0];
  assert.notEqual(filterKey, firstKey);

  const reordered = setPredicateFilters(initialState(), ["HAS_GENRE", "DIRECTED_BY"]);
  const canonicalA = mergeNeighborhood(reordered, directedPage, { pageSize: 1 });
  const canonicalB = mergeNeighborhood(
    setPredicateFilters(initialState(), ["DIRECTED_BY", "HAS_GENRE"]),
    directedPage,
    { pageSize: 1 },
  );
  assert.equal(
    [...canonicalA.neighborhoodCursors.keys()][0],
    [...canonicalB.neighborhoodCursors.keys()][0],
  );
});

test("invalid pagination cannot overwrite a previously valid cursor", () => {
  const valid = mergeNeighborhood(initialState(), neighborhood({
    groups: [{ entity: personEntity(), edges: [DIRECTED_EDGE] }],
    cursor: "next-page",
  }), { pageSize: 1 });
  const key = [...valid.neighborhoodCursors.keys()][0];
  const invalid = neighborhood({ groups: [], cursor: null, hasMore: true });

  assert.throws(() => mergeNeighborhood(valid, invalid, { pageSize: 1 }), /pagination/i);
  assert.equal(valid.neighborhoodCursors.get(key), "next-page");
});
