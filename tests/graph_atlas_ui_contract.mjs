import assert from "node:assert/strict";
import test from "node:test";

const inspectorModule = await import("../src/hk_movie_rag/static/graph-inspector.js");
const explanationModule = await import("../src/hk_movie_rag/static/graph-explanation.js");

const DIGEST = "a".repeat(64);
const BINDING = Object.freeze({
  projection_id: "v1.2-kg1",
  projection_digest: DIGEST,
  rag_release_id: "v1.2-demo",
});
const MOVIE_ID = "movie:1978_ZQ_001";
const OTHER_MOVIE_ID = "movie:1982_ZJPD_001";
const PERSON_ID = `person-name:${"1".repeat(64)}`;
const OTHER_PERSON_ID = `person-name:${"8".repeat(64)}`;
const GENRE_ID = "genre:%E5%8B%95%E4%BD%9C";
const CAVEAT =
  "Matched by exact governed credit name within this Release; same-name people may be combined.";

class FakeElement {
  constructor(tagName, ownerDocument) {
    this.tagName = String(tagName).toUpperCase();
    this.ownerDocument = ownerDocument;
    this.children = [];
    this.attributes = new Map();
    this.dataset = {};
    this.listeners = new Map();
    this.className = "";
    this.id = "";
    this.hidden = false;
    this.disabled = false;
    this.checked = false;
    this.value = "";
    this.type = "";
    this.name = "";
    this.tabIndex = 0;
    this.focusCount = 0;
    this.srcAssignments = [];
    this._textContent = "";
    this._src = "";
  }

  get textContent() {
    return this._textContent + this.children.map((child) => child.textContent ?? "").join("");
  }

  set textContent(value) {
    this._textContent = String(value ?? "");
    this.children = [];
  }

  get src() {
    return this._src;
  }

  set src(value) {
    this._src = String(value);
    this.srcAssignments.push(String(value));
  }

  set innerHTML(_value) {
    assert.fail("Graph Atlas renderers must never assign innerHTML");
  }

  insertAdjacentHTML() {
    assert.fail("Graph Atlas renderers must never call insertAdjacentHTML");
  }

  append(...children) {
    for (const child of children) {
      if (child && typeof child === "object") child.parentNode = this;
      this.children.push(child);
    }
  }

  replaceChildren(...children) {
    const activeElement = this.ownerDocument.activeElement;
    if (
      activeElement
      && this.children.some((child) => descendants(child).includes(activeElement))
    ) this.ownerDocument.activeElement = this.ownerDocument.body;
    for (const child of this.children) {
      if (child && typeof child === "object") child.parentNode = null;
    }
    this._textContent = "";
    this.children = [];
    this.append(...children);
  }

  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) ?? [];
    listeners.push(listener);
    this.listeners.set(type, listeners);
  }

  removeEventListener(type, listener) {
    const listeners = (this.listeners.get(type) ?? []).filter((item) => item !== listener);
    if (listeners.length === 0) this.listeners.delete(type);
    else this.listeners.set(type, listeners);
  }

  setAttribute(name, value) {
    this.attributes.set(name, String(value));
  }

  getAttribute(name) {
    return this.attributes.get(name) ?? null;
  }

  removeAttribute(name) {
    this.attributes.delete(name);
  }

  querySelectorAll(selector) {
    if (selector === "[data-inspect-entity-id]") {
      return descendants(this).slice(1).filter((item) => item.dataset.inspectEntityId);
    }
    if (!String(selector).includes("a[href]")) return [];
    return descendants(this).slice(1).filter((item) => {
      if (item.hidden || item.disabled) return false;
      if (item.tagName === "A") return item.getAttribute("href") !== null;
      if (["BUTTON", "INPUT", "SELECT", "TEXTAREA"].includes(item.tagName)) return true;
      return item.getAttribute("tabindex") !== null && item.getAttribute("tabindex") !== "-1";
    });
  }

  focus() {
    this.focusCount += 1;
    this.ownerDocument.activeElement = this;
  }

  async dispatch(type, event = {}) {
    const listeners = this.listeners.get(type) ?? [];
    assert.notEqual(listeners.length, 0, `missing ${type} listener on ${this.tagName}`);
    const payload = { preventDefault() {}, target: this, currentTarget: this, ...event };
    for (const listener of [...listeners]) await listener(payload);
  }
}

class FakeDocument {
  constructor() {
    this.body = new FakeElement("body", this);
    this.activeElement = this.body;
    this.mediaQueries = new Map();
    this.defaultView = {
      matchMedia: (query) => this.mediaQueryFor(query),
    };
    this.mediaQuery = this.mediaQueryFor("(prefers-reduced-motion: reduce)");
  }

  createElement(tagName) {
    return new FakeElement(tagName, this);
  }

  mediaQueryFor(query) {
    if (!this.mediaQueries.has(query)) {
      const mediaQuery = {
        media: query,
        matches: false,
        listeners: new Set(),
        addEventListener: (_type, listener) => mediaQuery.listeners.add(listener),
        removeEventListener: (_type, listener) => mediaQuery.listeners.delete(listener),
      };
      this.mediaQueries.set(query, mediaQuery);
    }
    return this.mediaQueries.get(query);
  }
}

function descendants(element) {
  return [element, ...(element.children ?? []).flatMap(descendants)];
}

function byTag(element, tagName) {
  return descendants(element).filter((item) => item.tagName === tagName.toUpperCase());
}

function byClass(element, className) {
  return descendants(element).filter(
    (item) => String(item.className).split(/\s+/u).includes(className),
  );
}

function byText(element, text) {
  return descendants(element).find((item) => item._textContent === text) ?? null;
}

function movieEntity({
  posterUrl = null,
  label = "醉拳",
  entityId = MOVIE_ID,
  releaseDate = "1978-10-05",
  englishTitle = "Drunken Master",
} = {}) {
  const bareMovieId = entityId.slice("movie:".length);
  return {
    ...BINDING,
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
      movie_id: bareMovieId,
      chinese_title: label,
      english_title: englishTitle,
      release_date: releaseDate,
      production_region: "香港",
      director: "袁和平",
      screenwriter: "袁和平",
      cast: "成龍、袁小田",
      genre: "動作、喜劇",
      runtime_minutes: "111",
      production_company: "思遠影業公司",
      data_source: "Release v1.2",
    },
    poster_url: posterUrl,
  };
}

function otherMovieEntity({
  entityId = OTHER_MOVIE_ID,
  label = "醉拳（續作）",
  releaseDate = "1982-01-21",
  englishTitle = "Drunken Master II",
} = {}) {
  return movieEntity({ entityId, label, releaseDate, englishTitle });
}

function whiteHairedWitchMovie(year) {
  return otherMovieEntity({
    entityId: `movie:${year}_BFMNC_001`,
    label: "白髮魔女傳",
    releaseDate: `${year}-${year === 1980 ? "01-01" : "08-26"}`,
    englishTitle: year === 1980 ? "The White-Haired Witch" : "The Bride with White Hair",
  });
}

function personEntity({ entityId = PERSON_ID, label = "袁和平" } = {}) {
  return {
    ...BINDING,
    entity_id: entityId,
    entity_type: "person",
    canonical_label: label,
    identity_status: "name_only",
    identity_caveat: CAVEAT,
    movie_payload_sha256: null,
    evidence_set_sha256: "e".repeat(64),
    aliases: [],
    movie_payload: null,
    poster_url: null,
  };
}

function genreEntity() {
  return {
    ...BINDING,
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

function edge({ edgeId, predicate, sourceField }) {
  return {
    ...BINDING,
    edge_id: edgeId,
    predicate,
    subject_entity_id: MOVIE_ID,
    object_entity_id: PERSON_ID,
    source_movie_id: "1978_ZQ_001",
    source_field: sourceField,
    source_value_sha256: "2".repeat(64),
    occurrence_count: 1,
    edge_payload_sha256: "3".repeat(64),
  };
}

function personMovieEdge({
  edgeId = "4".repeat(64),
  movieId = OTHER_MOVIE_ID,
  sourceMovieId = "1982_ZJPD_001",
} = {}) {
  return {
    ...BINDING,
    edge_id: edgeId,
    predicate: "ACTED_IN",
    subject_entity_id: PERSON_ID,
    object_entity_id: movieId,
    source_movie_id: sourceMovieId,
    source_field: "cast",
    source_value_sha256: "5".repeat(64),
    occurrence_count: 1,
    edge_payload_sha256: "6".repeat(64),
  };
}

function recommendationItem({
  candidate = otherMovieEntity({ entityId: "movie:1994_ZJZJ_001", label: "醉拳二" }),
  anchorEdgeId = "1".repeat(64),
  candidateEdgeId = "b".repeat(64),
} = {}) {
  return {
    entity: candidate,
    graph_score: 5,
    reasons: [{
      component: "shared_director",
      contributors: [{
        entity: personEntity(),
        anchor_edge_id: anchorEdgeId,
        candidate_edge_id: candidateEdgeId,
      }],
      additional_shared_count: 2,
    }],
    semantic_distance: 0.25,
  };
}

function genreMovieEdge() {
  return {
    ...BINDING,
    edge_id: "5".repeat(64),
    predicate: "HAS_GENRE",
    subject_entity_id: OTHER_MOVIE_ID,
    object_entity_id: GENRE_ID,
    source_movie_id: "1982_ZJPD_001",
    source_field: "genre",
    source_value_sha256: "7".repeat(64),
    occurrence_count: 1,
    edge_payload_sha256: "8".repeat(64),
  };
}

function pathsResponse({ paths, incomplete = false } = {}) {
  const directed = edge({
    edgeId: "1".repeat(64),
    predicate: "DIRECTED_BY",
    sourceField: "director",
  });
  const written = edge({
    edgeId: "9".repeat(64),
    predicate: "WRITTEN_BY",
    sourceField: "screenwriter",
  });
  const acted = personMovieEdge();
  const genreEdge = genreMovieEdge();
  const entities = [movieEntity(), personEntity(), otherMovieEntity(), genreEntity()];
  return {
    ...BINDING,
    source_entity_id: MOVIE_ID,
    target_entity_id: GENRE_ID,
    paths: paths ?? [
      { entities, edges: [directed, acted, genreEdge] },
      { entities, edges: [written, acted, genreEdge] },
    ],
    incomplete,
  };
}

function fullIncompletePathsResponse() {
  const base = pathsResponse();
  const entities = base.paths[0].entities;
  const tailEdges = base.paths[0].edges.slice(1);
  const paths = Array.from({ length: 20 }, (_unused, index) => {
    const written = index === 1;
    return {
      entities,
      edges: [
        edge({
          edgeId: index.toString(16).padStart(64, "0"),
          predicate: written ? "WRITTEN_BY" : "DIRECTED_BY",
          sourceField: written ? "screenwriter" : "director",
        }),
        ...tailEdges,
      ],
    };
  });
  return pathsResponse({ paths, incomplete: true });
}

function explanationResponse({
  pathEntityIds = [MOVIE_ID, PERSON_ID],
  pathEdgeIds = ["1".repeat(64)],
  answerMarkdown = null,
  citationIds = null,
  citations = null,
} = {}) {
  const graphCitation = {
    citation_id: `graph:${pathEdgeIds[0]}`,
    source_kind: "graph_edge",
    edge_id: pathEdgeIds[0],
    predicate: "DIRECTED_BY",
    subject_entity_id: pathEntityIds[0],
    subject_label: "醉拳",
    object_entity_id: pathEntityIds[1],
    object_label: "袁和平",
    source_movie_id: "1978_ZQ_001",
    source_field: "director",
    source_value_sha256: "2".repeat(64),
  };
  const pdfCitation = {
    citation_id: "pdf:drunken:p2",
    source_kind: "pdf_page",
    movie_id: "1978_ZQ_001",
    page_number: 2,
    source_filename: "S 級港片-醉拳.pdf",
  };
  const resolvedCitationIds = citationIds ?? [graphCitation.citation_id, pdfCitation.citation_id];
  return {
    ...BINDING,
    answer_markdown: answerMarkdown
      ?? `**受控關係**。[${graphCitation.citation_id}][${pdfCitation.citation_id}]`,
    citation_ids: resolvedCitationIds,
    citations: citations ?? [graphCitation, pdfCitation],
    path_entity_ids: pathEntityIds,
    path_edge_ids: pathEdgeIds,
  };
}

function fakeCytoscapeFactory(layouts = null) {
  const elements = new Map();
  return () => ({
    on() {},
    off() {},
    batch(callback) { callback(); },
    elements() { return { remove() { elements.clear(); } }; },
    getElementById(id) {
      return elements.get(id) ?? { length: 0, classes() {}, remove() {} };
    },
    add(specs) {
      for (const spec of specs) {
        let classes = spec.classes ?? "";
        const item = {
          length: 1,
          classes(value) {
            if (value === undefined) return classes;
            classes = value;
            return item;
          },
          remove() { elements.delete(spec.data.id); },
        };
        elements.set(spec.data.id, item);
      }
    },
    layout(options) {
      if (layouts) layouts.push(structuredClone(options));
      return { run() {} };
    },
    fit() {},
    reset() {},
    destroy() {},
  });
}

function atlasFixture() {
  const document = new FakeDocument();
  const selectors = [
    "#atlas-search-form",
    "#atlas-search",
    "#atlas-search-status",
    "#atlas-search-results",
    "#atlas-search-more",
    "#atlas-release-status",
    "#atlas-app-error",
    "#graph-canvas",
    "#relationship-list",
    "#atlas-inspector",
    "#atlas-inspector-sheet",
    "#atlas-inspector-open",
    "#atlas-inspector-close",
    "#atlas-breadcrumb",
    "#atlas-back",
    "#atlas-clear",
    "#atlas-path-status",
    "#atlas-fit",
    "#atlas-reset",
    "#atlas-expand",
    "#atlas-neighborhood-more",
    "#atlas-path-start",
    "#atlas-path-start-search",
    "#atlas-path-start-results",
    "#atlas-path-start-status",
    "#atlas-path-end",
    "#atlas-path-end-search",
    "#atlas-path-end-results",
    "#atlas-path-end-status",
    "#atlas-path-find",
    "#atlas-path-results",
    "#atlas-path-finder-status",
    "#atlas-explanation",
  ];
  const elements = Object.fromEntries(
    selectors.map((selector) => [selector, document.createElement("div")]),
  );
  const filters = ["ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY"].map(
    (predicate) => {
      const input = document.createElement("input");
      input.dataset.predicateFilter = predicate;
      input.checked = true;
      return input;
    },
  );
  const root = {
    ownerDocument: document,
    querySelector(selector) { return elements[selector] ?? null; },
    querySelectorAll(selector) {
      return selector === "[data-predicate-filter]" ? filters : [];
    },
  };
  return { document, root, elements, filters };
}

async function mountRelationshipFocusFixture({ tablet = false, mobile = false } = {}) {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  fixture.document.mediaQueryFor(
    "(min-width: 768px) and (max-width: 1023px)",
  ).matches = tablet;
  fixture.document.mediaQueryFor("(max-width: 767px)").matches = mobile;
  const written = edge({
    edgeId: "9".repeat(64),
    predicate: "WRITTEN_BY",
    sourceField: "screenwriter",
  });
  const directed = edge({
    edgeId: "1".repeat(64),
    predicate: "DIRECTED_BY",
    sourceField: "director",
  });
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() { return searchResponse(movieEntity()); },
      async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
      async getGraphNeighborhood(body) {
        return neighborhoodResponse(body, {
          groups: [{ entity: personEntity(), edges: [written, directed] }],
        });
      },
      async getGraphPaths() { throw new Error("not used"); },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidate = descendants(fixture.elements["#atlas-search-results"])
    .find((item) => item.dataset.entityId === MOVIE_ID);
  await candidate.dispatch("click");
  return { atlas, firstEdge: written, fixture, targetEdge: directed };
}

function searchResponse(entity) {
  return {
    ...BINDING,
    items: [{
      entity,
      match_kind: "exact_source_label",
      matched_aliases: [],
      simplified_collision: false,
    }],
    next_cursor: null,
    has_more: false,
  };
}

function searchResponseItems(entities) {
  return {
    ...BINDING,
    items: entities.map((entity) => ({
      entity,
      match_kind: "exact_source_label",
      matched_aliases: [],
      simplified_collision: entities.length > 1,
    })),
    next_cursor: null,
    has_more: false,
  };
}

function publicAlias({
  label = "袁和平",
  fields = ["director", "screenwriter"],
  movieIds = ["1978_ZQ_001", "1982_ZJPD_001"],
} = {}) {
  return {
    source_label: label,
    source_fields: fields,
    occurrence_count: 2,
    source_movie_ids: movieIds,
    evidence_set_sha256: "7".repeat(64),
  };
}

function neighborhoodResponse(body, { groups = [], cursor = null } = {}) {
  return {
    ...BINDING,
    origin_entity_id: body.origin_entity_id,
    expanded_entity_id: body.expanded_entity_id,
    groups,
    next_cursor: cursor,
    has_more: cursor !== null,
  };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((resolvePromise, rejectPromise) => {
    resolve = resolvePromise;
    reject = rejectPromise;
  });
  return { promise, resolve, reject };
}

async function submitExplanationFixture(response) {
  const document = new FakeDocument();
  const container = document.createElement("div");
  const selectedPath = {
    projectionId: BINDING.projection_id,
    projectionDigest: BINDING.projection_digest,
    ragReleaseId: BINDING.rag_release_id,
    entityIds: [MOVIE_ID, PERSON_ID],
    edgeIds: ["1".repeat(64)],
  };
  const panel = explanationModule.createGraphExplanationPanel(container, {
    api: { async explainGraph() { return response; } },
    getSelectedPath() { return selectedPath; },
  });
  await byClass(container, "graph-explanation-open")[0].dispatch("click");
  const question = byClass(container, "graph-explanation-question")[0];
  question.value = "關係依據？";
  await byClass(container, "graph-explanation-form")[0].dispatch("submit");
  return { container, panel, question };
}

test("movie inspector renders only governed metadata and an exact same-origin poster", () => {
  assert.equal(typeof inspectorModule.renderGraphInspector, "function");
  const document = new FakeDocument();
  const container = document.createElement("aside");

  inspectorModule.renderGraphInspector(container, {
    entity: movieEntity({ posterUrl: "/api/posters/1978_ZQ_001" }),
  }, {});

  assert.equal(byText(container, "醉拳") !== null, true);
  assert.equal(byText(container, "Drunken Master") !== null, true);
  assert.equal(byText(container, "1978-10-05") !== null, true);
  assert.equal(byText(container, "Release v1.2") !== null, true);
  assert.equal(byText(container, "authoritative") !== null, true);
  const images = byTag(container, "img");
  assert.equal(images.length, 1);
  assert.deepEqual(images[0].srcAssignments, ["/api/posters/1978_ZQ_001"]);
  assert.equal(images[0].getAttribute("alt"), "《醉拳》海報");
  assert.equal(container.textContent.includes("GCS"), false);
});

test("null or noncanonical movie poster renders explicit unavailability with zero image requests", () => {
  assert.equal(typeof inspectorModule.renderGraphInspector, "function");
  for (const posterUrl of [null, "https://example.invalid/poster.webp", "/api/posters/wrong"] ) {
    const document = new FakeDocument();
    const container = document.createElement("aside");
    inspectorModule.renderGraphInspector(container, { entity: movieEntity({ posterUrl }) }, {});

    assert.equal(byTag(container, "img").length, 0);
    assert.equal(byText(container, "海報不可用") !== null, true);
  }
});

test("person and genre inspector identity is text-and-shape only and preserves the exact caveat", () => {
  assert.equal(typeof inspectorModule.renderGraphInspector, "function");
  for (const [entity, typeText, shapeClass] of [
    [personEntity(), "人物名稱群組", "entity-shape-person"],
    [genreEntity(), "類型", "entity-shape-genre"],
  ]) {
    const document = new FakeDocument();
    const container = document.createElement("aside");
    inspectorModule.renderGraphInspector(container, { entity }, {});

    assert.equal(byText(container, typeText) !== null, true);
    assert.equal(byClass(container, shapeClass).length, 1);
    assert.equal(byTag(container, "img").length, 0);
    assert.equal(container.textContent.includes("avatar"), false);
  }
  const document = new FakeDocument();
  const personContainer = document.createElement("aside");
  inspectorModule.renderGraphInspector(personContainer, { entity: personEntity() }, {});
  assert.equal(byText(personContainer, CAVEAT) !== null, true);
});

test("relationship list preserves group and parallel-edge order with stable evidence actions", async () => {
  assert.equal(typeof inspectorModule.renderRelationshipList, "function");
  const document = new FakeDocument();
  const container = document.createElement("section");
  const inspected = [];
  const followed = [];
  const movie = movieEntity();
  const person = personEntity();
  const writer = edge({ edgeId: "9".repeat(64), predicate: "WRITTEN_BY", sourceField: "screenwriter" });
  const director = edge({ edgeId: "1".repeat(64), predicate: "DIRECTED_BY", sourceField: "director" });

  const rendered = inspectorModule.renderRelationshipList(container, [{
    entity: person,
    edges: [
      { edge: writer, subject: movie, object: person, adjacentEntityId: PERSON_ID, canFollow: true },
      { edge: director, subject: movie, object: person, adjacentEntityId: PERSON_ID, canFollow: true },
    ],
  }], {
    onInspect(entityId) { inspected.push(entityId); },
    onFollow(edgeId, adjacentEntityId) { followed.push([edgeId, adjacentEntityId]); },
  });

  const rows = byClass(container, "relationship-item");
  assert.equal(container.getAttribute("role"), "list");
  assert.equal(rows.length, 2);
  assert.equal(rows.every((row) => row.getAttribute("role") === "listitem"), true);
  assert.deepEqual(rows.map((row) => row.dataset.edgeId), [writer.edge_id, director.edge_id]);
  assert.deepEqual(rows.map((row) => row.id), [
    `relationship-evidence-${writer.edge_id}`,
    `relationship-evidence-${director.edge_id}`,
  ]);
  assert.equal(rows[0].textContent.includes("編劇"), true);
  assert.equal(rows[0].textContent.includes("醉拳"), true);
  assert.equal(rows[0].textContent.includes("袁和平"), true);
  assert.equal(rows[0].textContent.includes("1978_ZQ_001 · screenwriter"), true);
  assert.equal(rows[0].textContent.includes(CAVEAT), true);
  assert.deepEqual([...rendered.keys()], [writer.edge_id, director.edge_id]);

  const inspectButtons = byClass(rows[0], "relationship-inspect");
  assert.equal(inspectButtons.length, 2);
  assert.deepEqual(
    inspectButtons.map((button) => button.dataset.inspectEntityId),
    [MOVIE_ID, PERSON_ID],
  );
  assert.deepEqual(
    inspectButtons.map((button) => button.dataset.edgeId),
    [writer.edge_id, writer.edge_id],
  );
  await inspectButtons[1].dispatch("click");
  const followButton = byClass(rows[0], "relationship-follow")[0];
  await followButton.dispatch("click");
  assert.deepEqual(inspected, [PERSON_ID]);
  assert.deepEqual(followed, [[writer.edge_id, PERSON_ID]]);
});

test("person related films render server facts and pagination controls without inferred scores", async () => {
  const document = new FakeDocument();
  const container = document.createElement("aside");
  const loads = [];
  const relatedMovie = otherMovieEntity();
  const acted = personMovieEdge();

  const rendered = inspectorModule.renderGraphInspector(container, {
    entity: personEntity(),
    relatedFilms: {
      status: "ready",
      groups: [{ entity: relatedMovie, edges: [acted] }],
      hasMore: true,
    },
  }, {
    onLoadMoreRelated() { loads.push("more"); },
  });

  assert.equal(byText(container, "Related films") !== null, true);
  const cards = byClass(container, "related-film-card");
  assert.equal(cards.length, 1);
  assert.equal(cards[0].dataset.entityId, OTHER_MOVIE_ID);
  assert.equal(cards[0].textContent.includes("醉拳（續作）"), true);
  assert.equal(cards[0].textContent.includes("演出"), true);
  assert.equal(cards[0].textContent.includes("1982_ZJPD_001 · cast"), true);
  assert.equal(cards[0].textContent.includes("score"), false);
  assert.equal(rendered.relatedCardsByEntityId.get(OTHER_MOVIE_ID), cards[0]);
  const more = byClass(container, "related-films-more")[0];
  await more.dispatch("click");
  assert.deepEqual(loads, ["more"]);
});

test("related-film and recommendation async states expose polite status or assertive alert semantics", () => {
  const cases = [
    {
      entity: personEntity(),
      viewModel: {
        relatedFilms: { status: "loading", groups: [], hasMore: false },
      },
      actions: {},
      className: "related-films-status",
      role: "status",
      live: "polite",
    },
    {
      entity: personEntity(),
      viewModel: {
        relatedFilms: {
          status: "ready",
          groups: [{ entity: otherMovieEntity(), edges: [personMovieEdge()] }],
          hasMore: false,
        },
      },
      actions: {},
      className: "related-films-status",
      role: "status",
      live: "polite",
    },
    {
      entity: personEntity(),
      viewModel: {
        relatedFilms: { status: "empty", groups: [], hasMore: false },
      },
      actions: {},
      className: "related-films-empty",
      role: "status",
      live: "polite",
    },
    {
      entity: personEntity(),
      viewModel: {
        relatedFilms: { status: "error", groups: [], hasMore: false },
      },
      actions: { onRetryRelated() {} },
      className: "related-films-error",
      role: "alert",
      live: "assertive",
    },
    {
      entity: movieEntity(),
      viewModel: {
        recommendations: { status: "loading", items: [] },
      },
      actions: { onRecommend() {} },
      className: "recommendation-status",
      role: "status",
      live: "polite",
    },
    {
      entity: movieEntity(),
      viewModel: {
        recommendations: { status: "ready", items: [recommendationItem()] },
      },
      actions: { onRecommend() {} },
      className: "recommendation-status",
      role: "status",
      live: "polite",
    },
    {
      entity: movieEntity(),
      viewModel: {
        recommendations: { status: "empty", items: [] },
      },
      actions: { onRecommend() {} },
      className: "recommendation-empty",
      role: "status",
      live: "polite",
    },
    {
      entity: movieEntity(),
      viewModel: {
        recommendations: { status: "error", items: [] },
      },
      actions: { onRecommend() {} },
      className: "recommendation-error",
      role: "alert",
      live: "assertive",
    },
  ];

  for (const current of cases) {
    const document = new FakeDocument();
    const container = document.createElement("aside");
    inspectorModule.renderGraphInspector(container, {
      entity: current.entity,
      ...current.viewModel,
      recommendationOptions: [],
      exclusionOptions: [],
      evidenceEdgeIds: new Set(),
    }, current.actions);
    const message = byClass(container, current.className)[0];
    assert.equal(Boolean(message), true, `${current.className} must be rendered`);
    assert.equal(message.getAttribute("role"), current.role);
    assert.equal(message.getAttribute("aria-live"), current.live);
    assert.equal(message.getAttribute("aria-atomic"), "true");
  }
});

test("tablet related-film rerenders focus loading status, page card, and retry within the open sheet", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  fixture.document.mediaQueryFor(
    "(min-width: 768px) and (max-width: 1023px)",
  ).matches = true;
  const ready = deferred();
  const failed = deferred();
  const relatedCalls = [];
  const relatedMovie = otherMovieEntity();
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() { return searchResponse(personEntity()); },
      async getGraphEntity() { return { ...BINDING, entity: personEntity() }; },
      async getGraphNeighborhood(body) {
        if (body.predicates.includes("HAS_GENRE")) return neighborhoodResponse(body);
        relatedCalls.push(structuredClone(body));
        return relatedCalls.length === 1 ? ready.promise : failed.promise;
      },
      async getGraphPaths() { throw new Error("not used"); },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-search"].value = "袁和平";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidate = descendants(fixture.elements["#atlas-search-results"])
    .find((item) => item.dataset.entityId === PERSON_ID);
  candidate.focus();
  await candidate.dispatch("click");

  let load = byClass(fixture.elements["#atlas-inspector"], "related-films-load")[0];
  load.focus();
  const readyRequest = load.dispatch("click");
  await Promise.resolve();
  let loading = byClass(fixture.elements["#atlas-inspector"], "related-films-status")[0];
  assert.equal(fixture.document.activeElement, loading);
  ready.resolve(neighborhoodResponse(relatedCalls[0], {
    groups: [{ entity: relatedMovie, edges: [personMovieEdge()] }],
    cursor: "related-next",
  }));
  await readyRequest;
  const card = byClass(fixture.elements["#atlas-inspector"], "related-film-card")[0];
  assert.equal(fixture.document.activeElement, card);

  const more = byClass(fixture.elements["#atlas-inspector"], "related-films-more")[0];
  more.focus();
  const failedRequest = more.dispatch("click");
  await Promise.resolve();
  loading = byClass(fixture.elements["#atlas-inspector"], "related-films-status")[0];
  assert.equal(fixture.document.activeElement, loading);
  failed.reject(Object.assign(new Error("controlled"), { status: 503 }));
  await failedRequest;
  const retry = byClass(fixture.elements["#atlas-inspector"], "related-films-retry")[0];
  assert.equal(fixture.document.activeElement, retry);
  atlas.destroy();
});

test("tablet recommendation rerenders focus loading status, first result, empty status, and error alert", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  fixture.document.mediaQueryFor(
    "(min-width: 768px) and (max-width: 1023px)",
  ).matches = true;
  const ready = deferred();
  const empty = deferred();
  const failed = deferred();
  const requests = [ready, empty, failed];
  let requestIndex = 0;
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() { return searchResponse(movieEntity()); },
      async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
      async getGraphNeighborhood(body) { return neighborhoodResponse(body); },
      async getGraphPaths() { throw new Error("not used"); },
      async getGraphRecommendations() {
        const request = requests[requestIndex];
        requestIndex += 1;
        return request.promise;
      },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidate = descendants(fixture.elements["#atlas-search-results"])
    .find((item) => item.dataset.entityId === MOVIE_ID);
  candidate.focus();
  await candidate.dispatch("click");

  let form = byClass(fixture.elements["#atlas-inspector"], "recommendation-form")[0];
  let submit = byClass(form, "recommendation-submit")[0];
  submit.focus();
  const readyRequest = form.dispatch("submit");
  await Promise.resolve();
  let loading = byClass(fixture.elements["#atlas-inspector"], "recommendation-status")[0];
  assert.equal(fixture.document.activeElement, loading);
  ready.resolve({
    ...BINDING,
    anchor_entity_id: MOVIE_ID,
    items: [recommendationItem()],
  });
  await readyRequest;
  const card = byClass(fixture.elements["#atlas-inspector"], "recommendation-card")[0];
  assert.equal(fixture.document.activeElement, card);

  form = byClass(fixture.elements["#atlas-inspector"], "recommendation-form")[0];
  submit = byClass(form, "recommendation-submit")[0];
  submit.focus();
  const emptyRequest = form.dispatch("submit");
  await Promise.resolve();
  loading = byClass(fixture.elements["#atlas-inspector"], "recommendation-status")[0];
  assert.equal(fixture.document.activeElement, loading);
  empty.resolve({ ...BINDING, anchor_entity_id: MOVIE_ID, items: [] });
  await emptyRequest;
  const emptyStatus = byClass(fixture.elements["#atlas-inspector"], "recommendation-empty")[0];
  assert.equal(fixture.document.activeElement, emptyStatus);

  form = byClass(fixture.elements["#atlas-inspector"], "recommendation-form")[0];
  submit = byClass(form, "recommendation-submit")[0];
  submit.focus();
  const failedRequest = form.dispatch("submit");
  await Promise.resolve();
  loading = byClass(fixture.elements["#atlas-inspector"], "recommendation-status")[0];
  assert.equal(fixture.document.activeElement, loading);
  failed.reject(Object.assign(new Error("controlled"), { status: 503 }));
  await failedRequest;
  const errorStatus = byClass(fixture.elements["#atlas-inspector"], "recommendation-error")[0];
  assert.equal(fixture.document.activeElement, errorStatus);
  atlas.destroy();
});

test("related-film lookup uses independent one-entity state and focuses each returned page", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const neighborhoodCalls = [];
  const firstMovie = otherMovieEntity();
  const secondMovie = otherMovieEntity({
    entityId: "movie:1984_KG_001",
    label: "快餐車",
  });
  const firstEdge = personMovieEdge();
  const secondEdge = personMovieEdge({
    edgeId: "7".repeat(64),
    movieId: secondMovie.entity_id,
    sourceMovieId: "1984_KG_001",
  });
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() { return searchResponse(personEntity()); },
      async getGraphEntity() { return { ...BINDING, entity: personEntity() }; },
      async getGraphNeighborhood(body) {
        neighborhoodCalls.push(structuredClone(body));
        if (body.predicates.includes("HAS_GENRE")) return neighborhoodResponse(body);
        if (body.cursor === "related-next") {
          return neighborhoodResponse(body, {
            groups: [{ entity: secondMovie, edges: [secondEdge] }],
          });
        }
        return neighborhoodResponse(body, {
          groups: [{ entity: firstMovie, edges: [firstEdge] }],
          cursor: "related-next",
        });
      },
      async getGraphPaths() { throw new Error("not used"); },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });

  fixture.elements["#atlas-search"].value = "袁和平";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidate = descendants(fixture.elements["#atlas-search-results"])
    .find((item) => item.dataset.entityId === PERSON_ID);
  await candidate.dispatch("click");
  const breadcrumbBefore = fixture.elements["#atlas-breadcrumb"].textContent;
  const load = byClass(fixture.elements["#atlas-inspector"], "related-films-load")[0];
  assert.equal(Boolean(load), true);
  await load.dispatch("click");

  const relatedCall = neighborhoodCalls.find(
    (body) => !body.predicates.includes("HAS_GENRE"),
  );
  const mainCall = neighborhoodCalls.find(
    (body) => body.predicates.includes("HAS_GENRE"),
  );
  assert.equal(mainCall.page_size, 30);
  assert.deepEqual(relatedCall, {
    origin_entity_id: PERSON_ID,
    expanded_entity_id: PERSON_ID,
    path: { entity_ids: [PERSON_ID], edge_ids: [] },
    predicates: ["ACTED_IN", "DIRECTED_BY", "WRITTEN_BY"],
    page_size: 1,
    cursor: null,
  });
  let cards = byClass(fixture.elements["#atlas-inspector"], "related-film-card");
  assert.equal(cards.length, 1);
  assert.equal(cards[0].focusCount, 1);
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, breadcrumbBefore);

  const more = byClass(fixture.elements["#atlas-inspector"], "related-films-more")[0];
  await more.dispatch("click");
  cards = byClass(fixture.elements["#atlas-inspector"], "related-film-card");
  assert.deepEqual(cards.map((card) => card.dataset.entityId), [
    OTHER_MOVIE_ID,
    secondMovie.entity_id,
  ]);
  assert.equal(cards[1].focusCount, 1);
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, breadcrumbBefore);
  atlas.destroy();
});

test("a stale related-film response cannot replace a newer inspector selection", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const pendingRelated = deferred();
  let relatedBody = null;
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph({ query }) {
        return searchResponse(query === "袁和平"
          ? personEntity()
          : personEntity({ entityId: OTHER_PERSON_ID, label: "成龍" }));
      },
      async getGraphEntity(entityId) {
        return {
          ...BINDING,
          entity: entityId === PERSON_ID
            ? personEntity()
            : personEntity({ entityId: OTHER_PERSON_ID, label: "成龍" }),
        };
      },
      async getGraphNeighborhood(body) {
        if (!body.predicates.includes("HAS_GENRE")) {
          relatedBody = structuredClone(body);
          return pendingRelated.promise;
        }
        return neighborhoodResponse(body);
      },
      async getGraphPaths() { throw new Error("not used"); },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-search"].value = "袁和平";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  let candidate = descendants(fixture.elements["#atlas-search-results"])
    .find((item) => item.dataset.entityId === PERSON_ID);
  await candidate.dispatch("click");
  const pendingDispatch = byClass(
    fixture.elements["#atlas-inspector"],
    "related-films-load",
  )[0].dispatch("click");
  await Promise.resolve();
  assert.notEqual(relatedBody, null);

  fixture.elements["#atlas-search"].value = "成龍";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  candidate = descendants(fixture.elements["#atlas-search-results"])
    .find((item) => item.dataset.entityId === OTHER_PERSON_ID);
  await candidate.dispatch("click");
  pendingRelated.resolve(neighborhoodResponse(relatedBody, {
    groups: [{ entity: otherMovieEntity(), edges: [personMovieEdge()] }],
  }));
  await pendingDispatch;

  assert.equal(byText(fixture.elements["#atlas-inspector"], "成龍") !== null, true);
  assert.equal(byClass(fixture.elements["#atlas-inspector"], "related-film-card").length, 0);
  assert.equal(byClass(fixture.elements["#atlas-inspector"], "related-films-load").length, 1);
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent.includes("成龍"), true);
  atlas.destroy();
});

test("movie recommendations render only raw server reasons and link only loaded evidence", () => {
  const document = new FakeDocument();
  const container = document.createElement("aside");
  const anchorEdgeId = "1".repeat(64);
  const candidateEdgeId = "b".repeat(64);

  inspectorModule.renderGraphInspector(container, {
    entity: movieEntity(),
    recommendations: {
      status: "ready",
      items: [recommendationItem({ anchorEdgeId, candidateEdgeId })],
    },
    evidenceEdgeIds: new Set([anchorEdgeId]),
    recommendationOptions: [],
    exclusionOptions: [],
  }, { onRecommend() {} });

  const card = byClass(container, "recommendation-card")[0];
  assert.equal(Boolean(card), true);
  assert.equal(card.textContent.includes("graph_score: 5"), true);
  assert.equal(card.textContent.includes("shared_director"), true);
  assert.equal(card.textContent.includes("袁和平"), true);
  assert.equal(card.textContent.includes("additional_shared_count: 2"), true);
  assert.equal(card.textContent.includes("semantic_distance: 0.25"), true);
  assert.equal(card.textContent.includes("%"), false);
  const links = byTag(card, "a");
  assert.equal(links.length, 1);
  assert.equal(links[0].textContent, anchorEdgeId);
  assert.equal(links[0].getAttribute("href"), `#relationship-evidence-${anchorEdgeId}`);
  assert.equal(
    links.some((link) => link.textContent === candidateEdgeId),
    false,
  );
  assert.equal(card.textContent.includes(candidateEdgeId), true);
});

test("recommendation submission sends fixed bounded fields and failures preserve the graph path", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const directed = edge({
    edgeId: "1".repeat(64),
    predicate: "DIRECTED_BY",
    sourceField: "director",
  });
  const connectedMovie = otherMovieEntity();
  const acted = personMovieEdge();
  const recommendationCalls = [];
  let recommendationFailure = false;
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() { return searchResponse(movieEntity()); },
      async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
      async getGraphNeighborhood(body) {
        if (body.expanded_entity_id === MOVIE_ID) {
          return neighborhoodResponse(body, {
            groups: [{ entity: personEntity(), edges: [directed] }],
          });
        }
        if (body.expanded_entity_id === PERSON_ID) {
          return neighborhoodResponse(body, {
            groups: [{ entity: connectedMovie, edges: [acted] }],
          });
        }
        return neighborhoodResponse(body);
      },
      async getGraphRecommendations(body) {
        recommendationCalls.push(structuredClone(body));
        if (recommendationFailure) {
          const error = new Error("private provider detail");
          error.status = 503;
          throw error;
        }
        return {
          ...BINDING,
          anchor_entity_id: MOVIE_ID,
          items: [recommendationItem({ anchorEdgeId: directed.edge_id })],
        };
      },
      async getGraphPaths() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidate = descendants(fixture.elements["#atlas-search-results"])
    .find((item) => item.dataset.entityId === MOVIE_ID);
  await candidate.dispatch("click");
  let follow = byClass(fixture.elements["#relationship-list"], "relationship-follow")[0];
  await follow.dispatch("click");
  await fixture.elements["#atlas-expand"].dispatch("click");
  const inspectOrigin = descendants(fixture.elements["#relationship-list"]).find(
    (item) => item.dataset.inspectEntityId === MOVIE_ID,
  );
  await inspectOrigin.dispatch("click");
  const pathBefore = fixture.elements["#atlas-breadcrumb"].textContent;

  const required = byClass(fixture.elements["#atlas-inspector"], "recommendation-required")[0];
  const yearMin = byClass(fixture.elements["#atlas-inspector"], "recommendation-year-min")[0];
  const yearMax = byClass(fixture.elements["#atlas-inspector"], "recommendation-year-max")[0];
  const tier = byClass(fixture.elements["#atlas-inspector"], "recommendation-tier")[0];
  const preference = byClass(fixture.elements["#atlas-inspector"], "recommendation-preference")[0];
  const form = byClass(fixture.elements["#atlas-inspector"], "recommendation-form")[0];
  assert.equal(Boolean(form), true);
  required.checked = true;
  yearMin.value = "1970";
  yearMax.value = "2000";
  tier.checked = true;
  preference.value = "  功夫喜劇  ";
  await form.dispatch("submit");

  assert.deepEqual(recommendationCalls[0], {
    anchor_entity_id: MOVIE_ID,
    path: {
      entity_ids: [MOVIE_ID, PERSON_ID],
      edge_ids: [directed.edge_id],
    },
    required_entity_ids: [PERSON_ID],
    release_year_min: 1970,
    release_year_max: 2000,
    data_tiers: ["S"],
    preference: "功夫喜劇",
    limit: 8,
    excluded_movie_entity_ids: [OTHER_MOVIE_ID],
  });
  assert.equal(byClass(fixture.elements["#atlas-inspector"], "recommendation-card").length, 1);
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, pathBefore);

  const exclusion = byClass(
    fixture.elements["#atlas-inspector"],
    "recommendation-exclusion",
  )[0];
  assert.equal(exclusion.checked, true);
  exclusion.checked = false;
  await byClass(fixture.elements["#atlas-inspector"], "recommendation-form")[0]
    .dispatch("submit");
  assert.deepEqual(recommendationCalls[1].excluded_movie_entity_ids, []);
  assert.equal(
    byClass(fixture.elements["#atlas-inspector"], "recommendation-exclusion")[0].checked,
    false,
  );

  recommendationFailure = true;
  const retryForm = byClass(fixture.elements["#atlas-inspector"], "recommendation-form")[0];
  await retryForm.dispatch("submit");
  assert.equal(
    byText(
      fixture.elements["#atlas-inspector"],
      "推薦暫時無法載入；主圖譜與路徑保持不變。",
    ) !== null,
    true,
  );
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, pathBefore);
  assert.equal(fixture.elements["#relationship-list"].children.length > 0, true);
  atlas.destroy();
});

test("recommendation client rejects anchor, explicit exclusions, and every movie on the selected path", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  for (const forbidden of ["anchor", "explicit_exclusion", "selected_path_movie"]) {
    const fixture = atlasFixture();
    const directed = edge({
      edgeId: "1".repeat(64),
      predicate: "DIRECTED_BY",
      sourceField: "director",
    });
    const connectedMovie = otherMovieEntity();
    const acted = personMovieEdge();
    const recommendationCalls = [];
    const atlas = mountGraphAtlas(fixture.root, {
      api: {
        async searchGraph() { return searchResponse(movieEntity()); },
        async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
        async getGraphNeighborhood(body) {
          return neighborhoodResponse(body, {
            groups: body.expanded_entity_id === MOVIE_ID
              ? [{ entity: personEntity(), edges: [directed] }]
              : [{ entity: connectedMovie, edges: [acted] }],
          });
        },
        async getGraphRecommendations(body) {
          recommendationCalls.push(structuredClone(body));
          return {
            ...BINDING,
            anchor_entity_id: MOVIE_ID,
            items: [recommendationItem({
              candidate: forbidden === "anchor" ? movieEntity() : connectedMovie,
              anchorEdgeId: directed.edge_id,
            })],
          };
        },
        async getGraphPaths() { throw new Error("not used"); },
        async explainGraph() { throw new Error("not used"); },
      },
      cytoscapeFactory: fakeCytoscapeFactory(),
      initialConfig: {
        graph_enabled: true,
        graph_projection_id: BINDING.projection_id,
        graph_projection_sha256: BINDING.projection_digest,
        rag_release_id: BINDING.rag_release_id,
      },
    });
    fixture.elements["#atlas-search"].value = "醉拳";
    await fixture.elements["#atlas-search-form"].dispatch("submit");
    await descendants(fixture.elements["#atlas-search-results"])
      .find((item) => item.dataset.entityId === MOVIE_ID).dispatch("click");
    await byClass(fixture.elements["#relationship-list"], "relationship-follow")[0]
      .dispatch("click");
    await fixture.elements["#atlas-expand"].dispatch("click");
    if (forbidden === "selected_path_movie") {
      await byClass(fixture.elements["#relationship-list"], "relationship-follow")[0]
        .dispatch("click");
    }
    const inspectOrigin = descendants(fixture.elements["#relationship-list"])
      .find((item) => item.dataset.inspectEntityId === MOVIE_ID);
    await inspectOrigin.dispatch("click");
    const form = byClass(fixture.elements["#atlas-inspector"], "recommendation-form")[0];
    if (forbidden === "selected_path_movie") {
      const exclusion = byClass(form, "recommendation-exclusion")[0];
      assert.equal(exclusion.checked, true);
      exclusion.checked = false;
    }
    await form.dispatch("submit");

    assert.equal(recommendationCalls.length, 1);
    if (forbidden === "selected_path_movie") {
      assert.deepEqual(recommendationCalls[0].path.entity_ids, [
        MOVIE_ID,
        PERSON_ID,
        OTHER_MOVIE_ID,
      ]);
      assert.deepEqual(recommendationCalls[0].excluded_movie_entity_ids, []);
    }
    assert.equal(byClass(fixture.elements["#atlas-inspector"], "recommendation-card").length, 0);
    assert.notEqual(
      byText(
        fixture.elements["#atlas-inspector"],
        "推薦暫時無法載入；主圖譜與路徑保持不變。",
      ),
      null,
    );
    atlas.destroy();
  }
});

test("path finder requires two explicit candidates and commits only the chosen server path", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  fixture.document.mediaQueryFor(
    "(min-width: 768px) and (max-width: 1023px)",
  ).matches = true;
  const pathCalls = [];
  let explainCalls = 0;
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph({ query }) {
        return query === "起點"
          ? searchResponseItems([movieEntity(), otherMovieEntity()])
          : searchResponseItems([personEntity(), genreEntity()]);
      },
      async getGraphEntity() { throw new Error("not used"); },
      async getGraphNeighborhood() { throw new Error("not used"); },
      async getGraphPaths(body) {
        pathCalls.push(structuredClone(body));
        return fullIncompletePathsResponse();
      },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { explainCalls += 1; throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-path-start"].value = "起點";
  await fixture.elements["#atlas-path-start-search"].dispatch("click");
  fixture.elements["#atlas-path-end"].value = "終點";
  await fixture.elements["#atlas-path-end-search"].dispatch("click");
  assert.equal(fixture.elements["#atlas-path-find"].disabled, true);
  assert.equal(pathCalls.length, 0);

  const startCandidates = byClass(
    fixture.elements["#atlas-path-start-results"],
    "path-endpoint-candidate",
  );
  const endCandidates = byClass(
    fixture.elements["#atlas-path-end-results"],
    "path-endpoint-candidate",
  );
  assert.deepEqual(startCandidates.map((item) => item.dataset.entityId), [
    MOVIE_ID,
    OTHER_MOVIE_ID,
  ]);
  assert.deepEqual(endCandidates.map((item) => item.dataset.entityId), [PERSON_ID, GENRE_ID]);
  await startCandidates[0].dispatch("click");
  await endCandidates[1].dispatch("click");
  assert.equal(fixture.elements["#atlas-path-find"].disabled, false);
  fixture.elements["#atlas-path-start"].value = "已改動的起點";
  await fixture.elements["#atlas-path-start"].dispatch("input");
  assert.equal(fixture.elements["#atlas-path-find"].disabled, true);
  assert.equal(pathCalls.length, 0);
  fixture.elements["#atlas-path-start"].value = "起點";
  await fixture.elements["#atlas-path-start-search"].dispatch("click");
  await byClass(
    fixture.elements["#atlas-path-start-results"],
    "path-endpoint-candidate",
  )[0].dispatch("click");
  assert.equal(fixture.elements["#atlas-path-find"].disabled, false);
  await fixture.elements["#atlas-path-find"].dispatch("click");

  assert.deepEqual(pathCalls, [{
    source_entity_id: MOVIE_ID,
    target_entity_id: GENRE_ID,
    max_depth: 3,
    max_paths: 20,
  }]);
  const pathCards = byClass(fixture.elements["#atlas-path-results"], "path-candidate");
  assert.equal(pathCards.length, 20);
  assert.equal(pathCards[0].textContent.includes("導演"), true);
  assert.equal(pathCards[1].textContent.includes("編劇"), true);
  assert.equal(
    byText(
      fixture.elements["#atlas-path-results"],
      "結果未必完整：伺服器已達 20 條路徑上限。",
    ) !== null,
    true,
  );
  assert.equal(fixture.elements["#atlas-breadcrumb"].children.length, 0);
  assert.equal(explainCalls, 0);

  const useButtons = byClass(fixture.elements["#atlas-path-results"], "path-use");
  await useButtons[1].dispatch("click");
  assert.equal(byClass(fixture.elements["#atlas-path-results"], "path-candidate").length, 0);
  assert.equal(
    fixture.elements["#atlas-path-finder-status"].textContent,
    "已套用明確選擇的伺服器路徑。",
  );
  assert.equal(fixture.elements["#atlas-path-status"].textContent, "3 / 3");
  assert.equal(fixture.elements["#atlas-expand"].disabled, true);
  assert.equal(fixture.elements["#atlas-expand"].textContent, "已達三段關係上限");
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent.includes("醉拳"), true);
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent.includes("動作"), true);
  const relationships = byClass(fixture.elements["#relationship-list"], "relationship-item");
  assert.equal(relationships.length, 3);
  assert.equal(relationships[0].textContent.includes("編劇"), true);
  assert.equal(relationships[0].focusCount, 1);
  assert.equal(fixture.document.activeElement, relationships[0]);
  assert.equal(
    fixture.elements["#atlas-inspector-sheet"].className.includes("is-open"),
    false,
  );
  assert.equal(explainCalls, 0);
  atlas.destroy();
});

test("identical movie endpoint labels expose year and governed ID and retain selected focus", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const calls = [];
  const startResponse = searchResponseItems([
    whiteHairedWitchMovie(1980),
    whiteHairedWitchMovie(1993),
  ]);
  startResponse.items.forEach((item, index) => {
    item.match_kind = "query_key";
    item.matched_aliases = [publicAlias({
      label: "白发魔女传",
      fields: ["chinese_title"],
      movieIds: [index === 0 ? "1980_BFMNC_001" : "1993_BFMNC_001"],
    })];
  });
  const endResponse = searchResponse(genreEntity());
  endResponse.items[0].match_kind = "exact_source_label";
  endResponse.items[0].matched_aliases = [publicAlias({
    label: "動作",
    fields: ["genre"],
    movieIds: ["1978_ZQ_001", "1982_ZJPD_001"],
  })];
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph({ query }) {
        return query === "別名起點" ? startResponse : endResponse;
      },
      async getGraphEntity() { throw new Error("not used"); },
      async getGraphNeighborhood() { throw new Error("not used"); },
      async getGraphPaths(body) {
        calls.push(structuredClone(body));
        throw Object.assign(new Error("controlled"), { status: 422 });
      },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-path-start"].value = "別名起點";
  await fixture.elements["#atlas-path-start-search"].dispatch("click");
  fixture.elements["#atlas-path-end"].value = "別名終點";
  await fixture.elements["#atlas-path-end-search"].dispatch("click");
  const startCandidates = byClass(
    fixture.elements["#atlas-path-start-results"],
    "path-endpoint-candidate",
  );
  assert.deepEqual(startCandidates.map((item) => item.dataset.entityId), [
    "movie:1980_BFMNC_001",
    "movie:1993_BFMNC_001",
  ]);
  assert.deepEqual(startCandidates.map((item) => item.textContent), [
    "白髮魔女傳 · 電影 · 1980 年 · 1980_BFMNC_001",
    "白髮魔女傳 · 電影 · 1993 年 · 1993_BFMNC_001",
  ]);
  assert.deepEqual(startCandidates.map((item) => item.getAttribute("aria-label")), [
    "選擇白髮魔女傳；電影；1980 年；電影 ID 1980_BFMNC_001",
    "選擇白髮魔女傳；電影；1993 年；電影 ID 1993_BFMNC_001",
  ]);
  assert.equal(fixture.elements["#atlas-path-find"].disabled, true);
  const selectedName = "選擇白髮魔女傳；電影；1993 年；電影 ID 1993_BFMNC_001";
  await startCandidates.find((item) => item.getAttribute("aria-label") === selectedName)
    .dispatch("click");
  const selectedCandidate = byClass(
    fixture.elements["#atlas-path-start-results"],
    "path-endpoint-candidate",
  ).find((item) => item.getAttribute("aria-label") === selectedName);
  assert.equal(selectedCandidate.getAttribute("aria-pressed"), "true");
  assert.equal(fixture.document.activeElement, selectedCandidate);
  assert.equal(
    fixture.elements["#atlas-path-start-status"].textContent,
    "已選擇 白髮魔女傳 · 電影 · 1993 年 · 1993_BFMNC_001",
  );
  const endCandidate = byClass(
    fixture.elements["#atlas-path-end-results"],
    "path-endpoint-candidate",
  )[0];
  assert.equal(endCandidate.textContent, "動作 · 類型");
  assert.equal(endCandidate.getAttribute("aria-label"), null);
  await endCandidate.dispatch("click");
  await fixture.elements["#atlas-path-find"].dispatch("click");
  assert.deepEqual(calls, [{
    source_entity_id: "movie:1993_BFMNC_001",
    target_entity_id: GENRE_ID,
    max_depth: 3,
    max_paths: 20,
  }]);
  atlas.destroy();
});

test("identical main-search movie labels remain visibly distinct without hidden-ID selection", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const selectedIds = [];
  const movies = [whiteHairedWitchMovie(1980), whiteHairedWitchMovie(1993)];
  const response = searchResponseItems(movies);
  response.items.forEach((item, index) => {
    item.match_kind = "query_key";
    item.simplified_collision = false;
    item.matched_aliases = [publicAlias({
      label: "白发魔女传",
      fields: ["chinese_title"],
      movieIds: [index === 0 ? "1980_BFMNC_001" : "1993_BFMNC_001"],
    })];
  });
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() { return response; },
      async getGraphEntity(entityId) {
        selectedIds.push(entityId);
        return { ...BINDING, entity: movies.find((movie) => movie.entity_id === entityId) };
      },
      async getGraphNeighborhood(body) { return neighborhoodResponse(body); },
      async getGraphPaths() { throw new Error("not used"); },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-search"].value = "白发魔女传";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const buttons = byClass(fixture.elements["#atlas-search-results"], "search-candidate")
    .map((item) => item.children[0]);
  assert.deepEqual(buttons.map((item) => item.textContent), [
    "白髮魔女傳 · 電影 · 1980 年 · 1980_BFMNC_001",
    "白髮魔女傳 · 電影 · 1993 年 · 1993_BFMNC_001",
  ]);
  const selectedName = "選擇白髮魔女傳；電影；1993 年；電影 ID 1993_BFMNC_001";
  await buttons.find((item) => item.getAttribute("aria-label") === selectedName)
    .dispatch("click");
  assert.deepEqual(selectedIds, ["movie:1993_BFMNC_001"]);
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, "白髮魔女傳");
  atlas.destroy();
});

test("movie title aliases are accepted in nested entities and matched search evidence", async () => {
  for (const fields of [
    ["chinese_title"],
    ["english_title"],
    ["chinese_title", "english_title"],
  ]) {
    const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
    const fixture = atlasFixture();
    const entity = movieEntity();
    entity.aliases = [publicAlias({
      label: "醉拳",
      fields,
      movieIds: ["1978_ZQ_001"],
    })];
    const response = searchResponse(entity);
    response.items[0].matched_aliases = [publicAlias({
      label: "醉拳",
      fields,
      movieIds: ["1978_ZQ_001"],
    })];
    const atlas = mountGraphAtlas(fixture.root, {
      api: {
        async searchGraph() { return response; },
        async getGraphEntity() { throw new Error("not used"); },
        async getGraphNeighborhood() { throw new Error("not used"); },
        async getGraphPaths() { throw new Error("not used"); },
        async getGraphRecommendations() { throw new Error("not used"); },
        async explainGraph() { throw new Error("not used"); },
      },
      cytoscapeFactory: fakeCytoscapeFactory(),
      initialConfig: {
        graph_enabled: true,
        graph_projection_id: BINDING.projection_id,
        graph_projection_sha256: BINDING.projection_digest,
        rag_release_id: BINDING.rag_release_id,
      },
    });
    fixture.elements["#atlas-path-start"].value = "醉拳";
    await fixture.elements["#atlas-path-start-search"].dispatch("click");
    assert.equal(
      byClass(fixture.elements["#atlas-path-start-results"], "path-endpoint-candidate").length,
      1,
      `expected governed movie title fields ${fields.join(",")} to be accepted`,
    );
    assert.equal(fixture.elements["#atlas-app-error"].textContent, "");
    atlas.destroy();
  }
});

test("person credit and genre aliases are accepted in nested and matched evidence", async () => {
  for (const [entityFactory, fields] of [
    [personEntity, ["director"]],
    [personEntity, ["screenwriter"]],
    [personEntity, ["cast"]],
    [personEntity, ["director", "screenwriter", "cast"]],
    [genreEntity, ["genre"]],
  ]) {
    const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
    const fixture = atlasFixture();
    const entity = entityFactory();
    entity.aliases = [publicAlias({ fields, movieIds: ["1978_ZQ_001"] })];
    const response = searchResponse(entity);
    response.items[0].matched_aliases = [publicAlias({
      fields,
      movieIds: ["1978_ZQ_001"],
    })];
    const atlas = mountGraphAtlas(fixture.root, {
      api: {
        async searchGraph() { return response; },
        async getGraphEntity() { throw new Error("not used"); },
        async getGraphNeighborhood() { throw new Error("not used"); },
        async getGraphPaths() { throw new Error("not used"); },
        async getGraphRecommendations() { throw new Error("not used"); },
        async explainGraph() { throw new Error("not used"); },
      },
      cytoscapeFactory: fakeCytoscapeFactory(),
      initialConfig: {
        graph_enabled: true,
        graph_projection_id: BINDING.projection_id,
        graph_projection_sha256: BINDING.projection_digest,
        rag_release_id: BINDING.rag_release_id,
      },
    });
    fixture.elements["#atlas-path-start"].value = "別名";
    await fixture.elements["#atlas-path-start-search"].dispatch("click");
    assert.equal(
      byClass(fixture.elements["#atlas-path-start-results"], "path-endpoint-candidate").length,
      1,
      `expected ${entity.entity_type} fields ${fields.join(",")} to be accepted`,
    );
    assert.equal(fixture.elements["#atlas-app-error"].textContent, "");
    atlas.destroy();
  }
});

test("endpoint aliases reject cross-entity and duplicate source fields in both locations", async () => {
  for (const [entityFactory, location, fields] of [
    [movieEntity, "matched", ["director"]],
    [movieEntity, "nested", ["genre"]],
    [movieEntity, "matched", ["chinese_title", "chinese_title"]],
    [movieEntity, "nested", ["english_title", "english_title"]],
    [personEntity, "matched", ["chinese_title"]],
    [personEntity, "nested", ["english_title"]],
    [personEntity, "matched", ["director", "director"]],
    [personEntity, "nested", ["cast", "cast"]],
    [genreEntity, "matched", ["cast"]],
    [genreEntity, "nested", ["director"]],
    [genreEntity, "matched", ["genre", "genre"]],
    [genreEntity, "nested", ["genre", "genre"]],
  ]) {
    const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
    const fixture = atlasFixture();
    const entity = entityFactory();
    const response = searchResponse(entity);
    const alias = publicAlias({ fields, movieIds: ["1978_ZQ_001"] });
    if (location === "nested") entity.aliases = [alias];
    else response.items[0].matched_aliases = [alias];
    const atlas = mountGraphAtlas(fixture.root, {
      api: {
        async searchGraph() { return response; },
        async getGraphEntity() { throw new Error("not used"); },
        async getGraphNeighborhood() { throw new Error("not used"); },
        async getGraphPaths() { throw new Error("not used"); },
        async getGraphRecommendations() { throw new Error("not used"); },
        async explainGraph() { throw new Error("not used"); },
      },
      cytoscapeFactory: fakeCytoscapeFactory(),
      initialConfig: {
        graph_enabled: true,
        graph_projection_id: BINDING.projection_id,
        graph_projection_sha256: BINDING.projection_digest,
        rag_release_id: BINDING.rag_release_id,
      },
    });
    fixture.elements["#atlas-path-start"].value = "別名";
    await fixture.elements["#atlas-path-start-search"].dispatch("click");
    assert.equal(
      byClass(fixture.elements["#atlas-path-start-results"], "path-endpoint-candidate").length,
      0,
      `expected ${entity.entity_type} ${location} fields ${fields.join(",")} to fail closed`,
    );
    assert.equal(fixture.elements["#atlas-app-error"].textContent.length > 0, true);
    atlas.destroy();
  }
});

test("endpoint aliases and match kinds fail closed on malformed or private fields", async () => {
  const defects = [
    (item) => { item.match_kind = "private_rank"; },
    (item) => { item.matched_aliases[0].private_source = "must not pass"; },
    (item) => { item.matched_aliases[0].source_fields = ["private_notes"]; },
    (item) => { item.matched_aliases[0].source_movie_ids = ["../private"]; },
  ];
  for (const mutate of defects) {
    const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
    const fixture = atlasFixture();
    const response = searchResponse(movieEntity());
    response.items[0].matched_aliases = [publicAlias({
      fields: ["chinese_title"],
      movieIds: ["1978_ZQ_001"],
    })];
    mutate(response.items[0]);
    const atlas = mountGraphAtlas(fixture.root, {
      api: {
        async searchGraph() { return response; },
        async getGraphEntity() { throw new Error("not used"); },
        async getGraphNeighborhood() { throw new Error("not used"); },
        async getGraphPaths() { throw new Error("not used"); },
        async getGraphRecommendations() { throw new Error("not used"); },
        async explainGraph() { throw new Error("not used"); },
      },
      cytoscapeFactory: fakeCytoscapeFactory(),
      initialConfig: {
        graph_enabled: true,
        graph_projection_id: BINDING.projection_id,
        graph_projection_sha256: BINDING.projection_digest,
        rag_release_id: BINDING.rag_release_id,
      },
    });
    fixture.elements["#atlas-path-start"].value = "別名";
    await fixture.elements["#atlas-path-start-search"].dispatch("click");
    assert.equal(
      byClass(fixture.elements["#atlas-path-start-results"], "path-endpoint-candidate").length,
      0,
    );
    assert.equal(
      fixture.elements["#atlas-path-start-status"].textContent,
      "",
    );
    assert.equal(fixture.elements["#atlas-path-start"].value, "");
    assert.equal(fixture.elements["#atlas-app-error"].textContent.length > 0, true);
    assert.equal(fixture.elements["#atlas-path-start-results"].textContent.includes("private"), false);
    atlas.destroy();
  }
});

test("path finder shows an honest no-path state without calling explanation", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  let explainCalls = 0;
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph({ query }) {
        return searchResponse(query === "起點" ? movieEntity() : genreEntity());
      },
      async getGraphEntity() { throw new Error("not used"); },
      async getGraphNeighborhood() { throw new Error("not used"); },
      async getGraphPaths() { return pathsResponse({ paths: [], incomplete: false }); },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { explainCalls += 1; throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  for (const endpoint of ["start", "end"]) {
    fixture.elements[`#atlas-path-${endpoint}`].value = endpoint === "start" ? "起點" : "終點";
    await fixture.elements[`#atlas-path-${endpoint}-search`].dispatch("click");
    const candidate = byClass(
      fixture.elements[`#atlas-path-${endpoint}-results`],
      "path-endpoint-candidate",
    )[0];
    await candidate.dispatch("click");
  }
  await fixture.elements["#atlas-path-find"].dispatch("click");
  assert.equal(
    byText(
      fixture.elements["#atlas-path-results"],
      "No relationship found in this Release within three edges.",
    ) !== null,
    true,
  );
  assert.equal(explainCalls, 0);
  atlas.destroy();
});

test("relationship explanation is path-gated, single-turn, safely rendered, and focus managed", async () => {
  assert.equal(typeof explanationModule.createGraphExplanationPanel, "function");
  const document = new FakeDocument();
  const container = document.createElement("div");
  const calls = [];
  let selectedPath = null;
  const response = explanationResponse({
    answerMarkdown: `<img src=x> ~~unsafe~~ **受控關係**. [graph:${"1".repeat(64)}][pdf:drunken:p2]`,
  });
  const panel = explanationModule.createGraphExplanationPanel(container, {
    api: {
      async explainGraph(body) {
        calls.push(structuredClone(body));
        return response;
      },
    },
    getSelectedPath() { return selectedPath; },
  });

  const open = byClass(container, "graph-explanation-open")[0];
  assert.equal(open.disabled, true);
  selectedPath = {
    projectionId: BINDING.projection_id,
    projectionDigest: BINDING.projection_digest,
    ragReleaseId: BINDING.rag_release_id,
    entityIds: [MOVIE_ID, PERSON_ID],
    edgeIds: ["1".repeat(64)],
  };
  panel.sync();
  assert.equal(open.disabled, false);
  document.activeElement = open;
  await open.dispatch("click");
  const dialog = byClass(container, "graph-explanation-dialog")[0];
  const question = byClass(container, "graph-explanation-question")[0];
  assert.equal(dialog.hidden, false);
  assert.equal(question.focusCount, 1);
  question.value = "  這段關係有什麼依據？  ";
  await byClass(container, "graph-explanation-form")[0].dispatch("submit");

  assert.deepEqual(calls, [{
    question: "這段關係有什麼依據？",
    path_entity_ids: [MOVIE_ID, PERSON_ID],
    path_edge_ids: ["1".repeat(64)],
  }]);
  const answer = byClass(container, "graph-explanation-answer")[0];
  assert.equal(answer.textContent.includes("<img src=x>"), true);
  assert.equal(answer.textContent.includes("~~unsafe~~"), true);
  assert.equal(byTag(answer, "img").length, 0);
  assert.equal(byTag(answer, "strong").length, 1);
  const citationLinks = byClass(answer, "graph-citation-link");
  assert.equal(citationLinks.length, 1);
  assert.equal(
    citationLinks[0].getAttribute("href"),
    `#relationship-evidence-${"1".repeat(64)}`,
  );
  assert.deepEqual(
    byClass(container, "graph-explanation-citation").map((item) => item.dataset.citationId),
    [`graph:${"1".repeat(64)}`, "pdf:drunken:p2"],
  );
  assert.equal(container.textContent.includes(CAVEAT), true);

  const submit = byClass(container, "graph-explanation-submit")[0];
  const answerLinks = byTag(answer, "a");
  assert.equal(answerLinks.length, 3);
  document.activeElement = submit;
  await dialog.dispatch("keydown", { key: "Tab" });
  assert.equal(answerLinks[0].focusCount, 1);
  document.activeElement = byClass(container, "graph-explanation-close")[0];
  await dialog.dispatch("keydown", { key: "Tab", shiftKey: true });
  assert.equal(answerLinks.at(-1).focusCount, 1);

  await byClass(container, "graph-explanation-close")[0].dispatch("click");
  assert.equal(dialog.hidden, true);
  assert.equal(open.focusCount, 1);
  panel.destroy();
});

test("relationship explanation exposes and updates its disclosure state", async () => {
  const document = new FakeDocument();
  const container = document.createElement("div");
  const selectedPath = {
    projectionId: BINDING.projection_id,
    projectionDigest: BINDING.projection_digest,
    ragReleaseId: BINDING.rag_release_id,
    entityIds: [MOVIE_ID, PERSON_ID],
    edgeIds: ["1".repeat(64)],
  };
  const panel = explanationModule.createGraphExplanationPanel(container, {
    api: { async explainGraph() { throw new Error("not used"); } },
    getSelectedPath() { return selectedPath; },
  });
  const open = byClass(container, "graph-explanation-open")[0];
  const dialog = byClass(container, "graph-explanation-dialog")[0];
  assert.equal(open.getAttribute("aria-controls"), "graph-explanation-dialog");
  assert.equal(open.getAttribute("aria-expanded"), "false");
  assert.equal(dialog.id, "graph-explanation-dialog");
  await open.dispatch("click");
  assert.equal(open.getAttribute("aria-expanded"), "true");
  await byClass(container, "graph-explanation-close")[0].dispatch("click");
  assert.equal(open.getAttribute("aria-expanded"), "false");
  panel.destroy();
});

test("relationship explanation rejects malformed binding path citation order and payloads", async () => {
  assert.equal(typeof explanationModule.createGraphExplanationPanel, "function");
  const defects = [
    (response) => { response.projection_digest = "b".repeat(64); },
    (response) => { response.path_entity_ids = [MOVIE_ID, GENRE_ID]; },
    (response) => { response.citation_ids = [response.citation_ids[0], response.citation_ids[0]]; },
    (response) => { response.citations.reverse(); },
    (response) => { response.citations[0].subject_entity_id = GENRE_ID; },
    (response) => { response.citations[1].source_filename = "../private.pdf"; },
  ];
  for (const mutate of defects) {
    const document = new FakeDocument();
    const container = document.createElement("div");
    const selectedPath = {
      projectionId: BINDING.projection_id,
      projectionDigest: BINDING.projection_digest,
      ragReleaseId: BINDING.rag_release_id,
      entityIds: [MOVIE_ID, PERSON_ID],
      edgeIds: ["1".repeat(64)],
    };
    const response = structuredClone(explanationResponse());
    mutate(response);
    const panel = explanationModule.createGraphExplanationPanel(container, {
      api: { async explainGraph() { return response; } },
      getSelectedPath() { return selectedPath; },
    });
    const open = byClass(container, "graph-explanation-open")[0];
    await open.dispatch("click");
    const question = byClass(container, "graph-explanation-question")[0];
    question.value = "關係依據？";
    await byClass(container, "graph-explanation-form")[0].dispatch("submit");
    assert.equal(
      byText(container, "關係解釋暫時無法驗證；請保留目前路徑後重試。") !== null,
      true,
    );
    assert.equal(byClass(container, "graph-explanation-answer").length, 0);
    assert.equal(question.focusCount >= 2, true);
    panel.destroy();
  }
});

test("a graph-prefixed citation ID cannot carry a passage payload", async () => {
  const response = explanationResponse();
  response.citations[0] = {
    citation_id: response.citation_ids[0],
    source_kind: "movie_metadata",
    movie_id: "1978_ZQ_001",
    page_number: null,
    source_filename: null,
  };
  const { container, panel, question } = await submitExplanationFixture(response);
  assert.equal(byClass(container, "graph-explanation-answer").length, 0);
  assert.equal(
    byText(container, "關係解釋暫時無法驗證；請保留目前路徑後重試。") !== null,
    true,
  );
  assert.equal(question.focusCount >= 2, true);
  panel.destroy();
});

test("an invented bracket citation marker rejects the whole explanation", async () => {
  const response = explanationResponse({
    answerMarkdown: `受控關係。[graph:${"1".repeat(64)}][graph:attacker][pdf:drunken:p2]`,
  });
  const { container, panel, question } = await submitExplanationFixture(response);
  assert.equal(byClass(container, "graph-explanation-answer").length, 0);
  assert.equal(container.textContent.includes("graph:attacker"), false);
  assert.equal(
    byText(container, "關係解釋暫時無法驗證；請保留目前路徑後重試。") !== null,
    true,
  );
  assert.equal(question.focusCount >= 2, true);
  panel.destroy();
});

test("an overlong invented bracket marker cannot bypass explanation validation", async () => {
  const attacker = `graph:${"x".repeat(513)}`;
  const response = explanationResponse({
    answerMarkdown: `受控關係。[graph:${"1".repeat(64)}][pdf:drunken:p2][${attacker}]`,
  });
  const { container, panel, question } = await submitExplanationFixture(response);
  assert.equal(byClass(container, "graph-explanation-answer").length, 0);
  assert.equal(container.textContent.includes(attacker), false);
  assert.equal(
    byText(container, "關係解釋暫時無法驗證；請保留目前路徑後重試。") !== null,
    true,
  );
  assert.equal(question.focusCount >= 2, true);
  panel.destroy();
});

test("Graph Atlas binds the explanation panel only to its explicit committed path", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const directed = edge({
    edgeId: "1".repeat(64),
    predicate: "DIRECTED_BY",
    sourceField: "director",
  });
  const explanationCalls = [];
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() { return searchResponse(movieEntity()); },
      async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
      async getGraphNeighborhood(body) {
        return neighborhoodResponse(body, {
          groups: [{ entity: personEntity(), edges: [directed] }],
        });
      },
      async getGraphPaths() { throw new Error("not used"); },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph(body) {
        explanationCalls.push(structuredClone(body));
        return explanationResponse();
      },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  const explanationHost = fixture.elements["#atlas-explanation"];
  const open = byClass(explanationHost, "graph-explanation-open")[0];
  assert.equal(Boolean(open), true);
  assert.equal(open.disabled, true);

  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidate = descendants(fixture.elements["#atlas-search-results"])
    .find((item) => item.dataset.entityId === MOVIE_ID);
  await candidate.dispatch("click");
  await byClass(fixture.elements["#relationship-list"], "relationship-follow")[0]
    .dispatch("click");
  assert.equal(open.disabled, false);
  const breadcrumbBefore = fixture.elements["#atlas-breadcrumb"].textContent;
  await open.dispatch("click");
  const question = byClass(explanationHost, "graph-explanation-question")[0];
  question.value = "這段關係？";
  await byClass(explanationHost, "graph-explanation-form")[0].dispatch("submit");
  assert.deepEqual(explanationCalls, [{
    question: "這段關係？",
    path_entity_ids: [MOVIE_ID, PERSON_ID],
    path_edge_ids: [directed.edge_id],
  }]);
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, breadcrumbBefore);
  assert.equal(byClass(explanationHost, "graph-explanation-answer").length, 1);

  await fixture.elements["#atlas-back"].dispatch("click");
  assert.equal(open.disabled, true);
  assert.equal(byClass(explanationHost, "graph-explanation-answer").length, 0);
  atlas.destroy();
  assert.equal(explanationHost.children.length, 0);
});

test("explanation failure and stale completion clear old prose without changing the selected path", async () => {
  assert.equal(typeof explanationModule.createGraphExplanationPanel, "function");
  const document = new FakeDocument();
  const container = document.createElement("div");
  const pending = deferred();
  const edgeId = "1".repeat(64);
  let selectedPath = {
    projectionId: BINDING.projection_id,
    projectionDigest: BINDING.projection_digest,
    ragReleaseId: BINDING.rag_release_id,
    entityIds: [MOVIE_ID, PERSON_ID],
    edgeIds: [edgeId],
  };
  let mode = "success";
  const panel = explanationModule.createGraphExplanationPanel(container, {
    api: {
      async explainGraph() {
        if (mode === "success") return explanationResponse();
        if (mode === "pending") return pending.promise;
        const error = new Error("private provider failure");
        error.status = 503;
        throw error;
      },
    },
    getSelectedPath() { return selectedPath; },
  });
  await byClass(container, "graph-explanation-open")[0].dispatch("click");
  let question = byClass(container, "graph-explanation-question")[0];
  question.value = "第一次";
  await byClass(container, "graph-explanation-form")[0].dispatch("submit");
  assert.equal(byClass(container, "graph-explanation-answer").length, 1);

  const pathBeforeFailure = structuredClone(selectedPath);
  mode = "failure";
  question.value = "第二次";
  await byClass(container, "graph-explanation-form")[0].dispatch("submit");
  assert.equal(byClass(container, "graph-explanation-answer").length, 0);
  assert.equal(
    byText(container, "關係解釋暫時無法驗證；請保留目前路徑後重試。") !== null,
    true,
  );
  assert.deepEqual(selectedPath, pathBeforeFailure);

  mode = "pending";
  question.value = "舊路徑";
  const stale = byClass(container, "graph-explanation-form")[0].dispatch("submit");
  await Promise.resolve();
  selectedPath = {
    ...selectedPath,
    entityIds: [MOVIE_ID, GENRE_ID],
    edgeIds: ["5".repeat(64)],
  };
  panel.sync();
  pending.resolve(explanationResponse());
  await stale;
  assert.equal(byClass(container, "graph-explanation-answer").length, 0);
  assert.equal(container.textContent.includes("受控關係"), false);
  panel.destroy();
});

test("tablet inspector is dismissible, traps focus only while open, and restores its opener", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const tablet = fixture.document.mediaQueryFor(
    "(min-width: 768px) and (max-width: 1023px)",
  );
  tablet.matches = true;
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() { return searchResponse(movieEntity()); },
      async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
      async getGraphNeighborhood(body) { return neighborhoodResponse(body); },
      async getGraphPaths() { throw new Error("not used"); },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  const sheet = fixture.elements["#atlas-inspector-sheet"];
  const open = fixture.elements["#atlas-inspector-open"];
  const close = fixture.elements["#atlas-inspector-close"];
  assert.equal(sheet.className.includes("is-open"), false);
  assert.equal(open.getAttribute("aria-expanded"), "false");
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidate = descendants(fixture.elements["#atlas-search-results"])
    .find((item) => item.dataset.entityId === MOVIE_ID);
  fixture.document.activeElement = candidate;
  await candidate.dispatch("click");
  assert.equal(sheet.className.includes("is-open"), true);
  assert.equal(sheet.getAttribute("role"), "dialog");
  assert.equal(sheet.getAttribute("aria-modal"), "true");
  assert.equal(open.getAttribute("aria-expanded"), "true");
  assert.equal(close.focusCount, 1);

  await close.dispatch("click");
  assert.equal(sheet.className.includes("is-open"), false);
  assert.equal(open.getAttribute("aria-expanded"), "false");
  assert.equal(candidate.focusCount, 1);
  let prevented = 0;
  await sheet.dispatch("keydown", {
    key: "Tab",
    preventDefault() { prevented += 1; },
  });
  assert.equal(prevented, 0);

  fixture.document.activeElement = open;
  await open.dispatch("click");
  assert.equal(sheet.className.includes("is-open"), true);
  await sheet.dispatch("keydown", {
    key: "Tab",
    preventDefault() { prevented += 1; },
  });
  assert.equal(prevented, 1);
  await sheet.dispatch("keydown", { key: "Escape" });
  assert.equal(sheet.className.includes("is-open"), false);
  assert.equal(open.getAttribute("aria-expanded"), "false");
  assert.equal(open.focusCount, 1);
  await open.dispatch("click");
  assert.equal(open.getAttribute("aria-expanded"), "true");
  tablet.matches = false;
  for (const listener of [...tablet.listeners]) listener({ matches: false });
  assert.equal(open.getAttribute("aria-expanded"), "false");
  atlas.destroy();
  assert.equal(open.getAttribute("aria-expanded"), "false");
  assert.equal(tablet.listeners.size, 0);
});

test("tablet relationship Inspect restores focus to the newly rendered exact action", async () => {
  const { atlas, firstEdge, fixture, targetEdge } = await mountRelationshipFocusFixture({
    tablet: true,
  });
  await fixture.elements["#atlas-inspector-close"].dispatch("click");

  const oldRows = byClass(fixture.elements["#relationship-list"], "relationship-item");
  assert.equal(oldRows.length, 2);
  assert.equal(oldRows[0].textContent.includes("編劇"), true);
  assert.equal(oldRows[1].textContent.includes("導演"), true);
  const firstInspect = byClass(oldRows[0], "relationship-inspect")[1];
  const inspect = byClass(oldRows[1], "relationship-inspect")[1];
  inspect.focus();
  await inspect.dispatch("click");

  const freshRows = byClass(fixture.elements["#relationship-list"], "relationship-item");
  const firstFreshInspect = byClass(freshRows[0], "relationship-inspect")[1];
  const freshInspect = byClass(freshRows[1], "relationship-inspect")[1];
  assert.equal(firstFreshInspect.dataset.edgeId, firstEdge.edge_id);
  assert.equal(firstFreshInspect.dataset.inspectEntityId, PERSON_ID);
  assert.equal(freshInspect.dataset.edgeId, targetEdge.edge_id);
  assert.equal(freshInspect.dataset.inspectEntityId, PERSON_ID);
  assert.notEqual(freshInspect, inspect);
  assert.notEqual(freshInspect, firstFreshInspect);
  assert.equal(fixture.document.activeElement, fixture.elements["#atlas-inspector-close"]);

  await fixture.elements["#atlas-inspector-sheet"].dispatch("keydown", { key: "Escape" });
  assert.equal(fixture.document.activeElement, freshInspect);
  assert.notEqual(fixture.document.activeElement, firstFreshInspect);
  assert.notEqual(fixture.document.activeElement, firstInspect);
  assert.notEqual(fixture.document.activeElement, inspect);
  assert.notEqual(fixture.document.activeElement, fixture.document.body);
  atlas.destroy();
});

test("mobile relationship Follow focuses the freshly rendered row for the exact edge", async () => {
  const { atlas, firstEdge, fixture, targetEdge } = await mountRelationshipFocusFixture({
    mobile: true,
  });
  const oldRows = byClass(fixture.elements["#relationship-list"], "relationship-item");
  assert.equal(oldRows.length, 2);
  assert.equal(oldRows[0].textContent.includes("編劇"), true);
  assert.equal(oldRows[1].textContent.includes("導演"), true);
  const oldTargetRow = oldRows[1];
  const follow = byClass(oldTargetRow, "relationship-follow")[0];
  follow.focus();
  await follow.dispatch("click");

  const freshRows = byClass(fixture.elements["#relationship-list"], "relationship-item");
  const firstFreshRow = freshRows[0];
  const freshTargetRow = freshRows[1];
  assert.equal(firstFreshRow.dataset.edgeId, firstEdge.edge_id);
  assert.equal(freshTargetRow.dataset.edgeId, targetEdge.edge_id);
  assert.equal(fixture.document.activeElement, freshTargetRow);
  assert.notEqual(fixture.document.activeElement, firstFreshRow);
  assert.notEqual(fixture.document.activeElement, oldTargetRow);
  assert.notEqual(fixture.document.activeElement, fixture.document.body);
  atlas.destroy();
});

test("stable Back retains focus when its activation rerenders the relationship list", async () => {
  const { atlas, fixture } = await mountRelationshipFocusFixture();
  await byClass(fixture.elements["#relationship-list"], "relationship-follow")[0]
    .dispatch("click");

  const back = fixture.elements["#atlas-back"];
  back.focus();
  await back.dispatch("click");
  assert.equal(fixture.document.activeElement, back);
  atlas.destroy();
});

test("reduced-motion changes reach the canvas and the terminal breadcrumb is current", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const layouts = [];
  const reduced = fixture.document.mediaQueryFor("(prefers-reduced-motion: reduce)");
  let currentEntity = movieEntity();
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph({ query }) {
        currentEntity = query === "醉拳" ? movieEntity() : personEntity();
        return searchResponse(currentEntity);
      },
      async getGraphEntity() { return { ...BINDING, entity: currentEntity }; },
      async getGraphNeighborhood(body) { return neighborhoodResponse(body); },
      async getGraphPaths() { throw new Error("not used"); },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(layouts),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });

  for (const query of ["醉拳", "袁和平"]) {
    fixture.elements["#atlas-search"].value = query;
    await fixture.elements["#atlas-search-form"].dispatch("submit");
    const candidate = descendants(fixture.elements["#atlas-search-results"])
      .find((item) => item.dataset.entityId === currentEntity.entity_id);
    await candidate.dispatch("click");
    const terminal = fixture.elements["#atlas-breadcrumb"].children.at(-1).children[0];
    assert.equal(terminal.getAttribute("aria-current"), "page");
    if (query === "醉拳") {
      assert.equal(layouts.at(-1).animate, true);
      reduced.matches = true;
      for (const listener of [...reduced.listeners]) listener({ matches: true });
    }
  }
  assert.equal(layouts.at(-1).animate, false);
  assert.equal(layouts.at(-1).animationDuration, 0);
  atlas.destroy();
  assert.equal(reduced.listeners.size, 0);
});

test("one malformed shortest-path sibling rejects the whole response before display", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const malformed = structuredClone(pathsResponse());
  malformed.paths[1].edges[0].source_field = "director";
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph({ query }) {
        return searchResponse(query === "起點" ? movieEntity() : genreEntity());
      },
      async getGraphEntity() { throw new Error("not used"); },
      async getGraphNeighborhood() { throw new Error("not used"); },
      async getGraphPaths() { return malformed; },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  for (const endpoint of ["start", "end"]) {
    fixture.elements[`#atlas-path-${endpoint}`].value = endpoint === "start" ? "起點" : "終點";
    await fixture.elements[`#atlas-path-${endpoint}-search`].dispatch("click");
    await byClass(
      fixture.elements[`#atlas-path-${endpoint}-results`],
      "path-endpoint-candidate",
    )[0].dispatch("click");
  }
  await fixture.elements["#atlas-path-find"].dispatch("click");
  assert.equal(byClass(fixture.elements["#atlas-path-results"], "path-candidate").length, 0);
  assert.equal(
    fixture.elements["#atlas-path-finder-status"].textContent,
    "",
  );
  assert.equal(fixture.elements["#atlas-breadcrumb"].children.length, 0);
  assert.equal(fixture.elements["#atlas-path-start"].value, "");
  assert.equal(fixture.elements["#atlas-path-end"].value, "");
  assert.equal(fixture.elements["#atlas-app-error"].textContent.length > 0, true);
  atlas.destroy();
});

test("path client rejects false truncation, mixed depths, and descending edge order", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const directMovieGenreEdge = {
    ...genreMovieEdge(),
    edge_id: "0".repeat(64),
    subject_entity_id: MOVIE_ID,
    source_movie_id: "1978_ZQ_001",
  };
  const cases = [
    () => pathsResponse({ paths: [], incomplete: true }),
    () => pathsResponse({ incomplete: true }),
    () => {
      const response = pathsResponse();
      response.paths = [
        { entities: [movieEntity(), genreEntity()], edges: [directMovieGenreEdge] },
        response.paths[0],
      ];
      return response;
    },
    () => {
      const response = pathsResponse();
      response.paths.reverse();
      return response;
    },
  ];

  for (const makeResponse of cases) {
    const fixture = atlasFixture();
    const atlas = mountGraphAtlas(fixture.root, {
      api: {
        async searchGraph({ query }) {
          return searchResponse(query === "起點" ? movieEntity() : genreEntity());
        },
        async getGraphEntity() { throw new Error("not used"); },
        async getGraphNeighborhood() { throw new Error("not used"); },
        async getGraphPaths() { return makeResponse(); },
        async getGraphRecommendations() { throw new Error("not used"); },
        async explainGraph() { throw new Error("not used"); },
      },
      cytoscapeFactory: fakeCytoscapeFactory(),
      initialConfig: {
        graph_enabled: true,
        graph_projection_id: BINDING.projection_id,
        graph_projection_sha256: BINDING.projection_digest,
        rag_release_id: BINDING.rag_release_id,
      },
    });
    for (const endpoint of ["start", "end"]) {
      fixture.elements[`#atlas-path-${endpoint}`].value = endpoint === "start" ? "起點" : "終點";
      await fixture.elements[`#atlas-path-${endpoint}-search`].dispatch("click");
      await byClass(
        fixture.elements[`#atlas-path-${endpoint}-results`],
        "path-endpoint-candidate",
      )[0].dispatch("click");
    }
    await fixture.elements["#atlas-path-find"].dispatch("click");
    assert.equal(byClass(fixture.elements["#atlas-path-results"], "path-candidate").length, 0);
    assert.equal(fixture.elements["#atlas-breadcrumb"].children.length, 0);
    assert.equal(fixture.elements["#atlas-app-error"].textContent.length > 0, true);
    atlas.destroy();
  }
});

test("a returned path conflicting with loaded same-ID facts fails closed before display", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const directed = edge({
    edgeId: "1".repeat(64),
    predicate: "DIRECTED_BY",
    sourceField: "director",
  });
  const conflicting = pathsResponse();
  for (const path of conflicting.paths) {
    path.entities[0].canonical_label = "衝突標題";
  }
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph({ query }) {
        if (query === "終點") return searchResponse(genreEntity());
        return searchResponse(movieEntity());
      },
      async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
      async getGraphNeighborhood(body) {
        return neighborhoodResponse(body, {
          groups: [{ entity: personEntity(), edges: [directed] }],
        });
      },
      async getGraphPaths() { return conflicting; },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  await byClass(fixture.elements["#atlas-search-results"], "search-candidate")[0]
    .children[0].dispatch("click");
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, "醉拳");
  assert.equal(byClass(fixture.elements["#relationship-list"], "relationship-item").length, 1);
  for (const endpoint of ["start", "end"]) {
    fixture.elements[`#atlas-path-${endpoint}`].value = endpoint === "start" ? "起點" : "終點";
    await fixture.elements[`#atlas-path-${endpoint}-search`].dispatch("click");
    await byClass(
      fixture.elements[`#atlas-path-${endpoint}-results`],
      "path-endpoint-candidate",
    )[0].dispatch("click");
  }
  await fixture.elements["#atlas-path-find"].dispatch("click");
  assert.equal(byClass(fixture.elements["#atlas-path-results"], "path-candidate").length, 0);
  assert.equal(fixture.elements["#atlas-path-results"].textContent.includes("衝突標題"), false);
  assert.equal(fixture.elements["#atlas-breadcrumb"].children.length, 0);
  assert.equal(fixture.elements["#relationship-list"].textContent.includes("醉拳"), false);
  assert.equal(fixture.elements["#atlas-release-status"].textContent, "");
  assert.equal(fixture.elements["#atlas-path-start"].value, "");
  assert.equal(fixture.elements["#atlas-path-end"].value, "");
  assert.equal(fixture.elements["#atlas-app-error"].textContent.length > 0, true);
  atlas.destroy();
});

test("rendered path candidates expire when a pending main detail and neighborhood mutate state", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const pendingDetail = deferred();
  const directed = edge({
    edgeId: "1".repeat(64),
    predicate: "DIRECTED_BY",
    sourceField: "director",
  });
  const pathResponse = pathsResponse();
  for (const path of pathResponse.paths) {
    path.entities[1] = personEntity({ label: "路徑人物" });
  }
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph({ query }) {
        if (query === "終點") return searchResponse(genreEntity());
        return searchResponse(movieEntity());
      },
      async getGraphEntity() { return pendingDetail.promise; },
      async getGraphNeighborhood(body) {
        return neighborhoodResponse(body, {
          groups: [{ entity: personEntity(), edges: [directed] }],
        });
      },
      async getGraphPaths() { return pathResponse; },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const selectMain = byClass(fixture.elements["#atlas-search-results"], "search-candidate")[0]
    .children[0].dispatch("click");
  await Promise.resolve();
  for (const endpoint of ["start", "end"]) {
    fixture.elements[`#atlas-path-${endpoint}`].value = endpoint === "start" ? "起點" : "終點";
    await fixture.elements[`#atlas-path-${endpoint}-search`].dispatch("click");
    await byClass(
      fixture.elements[`#atlas-path-${endpoint}-results`],
      "path-endpoint-candidate",
    )[0].dispatch("click");
  }
  await fixture.elements["#atlas-path-find"].dispatch("click");
  assert.equal(byClass(fixture.elements["#atlas-path-results"], "path-candidate").length, 2);
  assert.equal(fixture.elements["#atlas-path-results"].textContent.includes("路徑人物"), true);

  pendingDetail.resolve({ ...BINDING, entity: movieEntity() });
  await selectMain;
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, "醉拳");
  assert.equal(fixture.elements["#relationship-list"].textContent.includes("袁和平"), true);
  assert.equal(byClass(fixture.elements["#atlas-path-results"], "path-candidate").length, 0);
  assert.equal(fixture.elements["#atlas-path-results"].textContent.includes("路徑人物"), false);
  assert.equal(fixture.elements["#atlas-path-start"].value, "起點");
  assert.equal(fixture.elements["#atlas-path-end"].value, "終點");
  assert.equal(fixture.elements["#atlas-path-find"].disabled, false);
  atlas.destroy();
});

test("rendered path candidates also expire when only a pending neighborhood mutates state", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const pendingNeighborhood = deferred();
  let neighborhoodRequested = false;
  const directed = edge({
    edgeId: "1".repeat(64),
    predicate: "DIRECTED_BY",
    sourceField: "director",
  });
  const pathResponse = pathsResponse();
  for (const path of pathResponse.paths) {
    path.entities[1] = personEntity({ label: "路徑人物" });
  }
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph({ query }) {
        if (query === "終點") return searchResponse(genreEntity());
        return searchResponse(movieEntity());
      },
      async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
      async getGraphNeighborhood() {
        neighborhoodRequested = true;
        return pendingNeighborhood.promise;
      },
      async getGraphPaths() { return pathResponse; },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const selectMain = byClass(fixture.elements["#atlas-search-results"], "search-candidate")[0]
    .children[0].dispatch("click");
  for (let attempt = 0; attempt < 5 && !neighborhoodRequested; attempt += 1) {
    await Promise.resolve();
  }
  assert.equal(neighborhoodRequested, true);
  for (const endpoint of ["start", "end"]) {
    fixture.elements[`#atlas-path-${endpoint}`].value = endpoint === "start" ? "起點" : "終點";
    await fixture.elements[`#atlas-path-${endpoint}-search`].dispatch("click");
    await byClass(
      fixture.elements[`#atlas-path-${endpoint}-results`],
      "path-endpoint-candidate",
    )[0].dispatch("click");
  }
  await fixture.elements["#atlas-path-find"].dispatch("click");
  assert.equal(byClass(fixture.elements["#atlas-path-results"], "path-candidate").length, 2);
  assert.equal(fixture.elements["#atlas-path-results"].textContent.includes("路徑人物"), true);

  pendingNeighborhood.resolve(neighborhoodResponse({
    path: { entity_ids: [MOVIE_ID], edge_ids: [] },
    origin_entity_id: MOVIE_ID,
    expanded_entity_id: MOVIE_ID,
    predicates: ["ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY"],
    page_size: 30,
  }, {
    groups: [{ entity: personEntity(), edges: [directed] }],
  }));
  await selectMain;
  assert.equal(fixture.elements["#relationship-list"].textContent.includes("袁和平"), true);
  assert.equal(byClass(fixture.elements["#atlas-path-results"], "path-candidate").length, 0);
  assert.equal(fixture.elements["#atlas-path-results"].textContent.includes("路徑人物"), false);
  assert.equal(fixture.elements["#atlas-path-start"].value, "起點");
  assert.equal(fixture.elements["#atlas-path-end"].value, "終點");
  atlas.destroy();
});

test("successful main neighborhood invalidation restores a pending shortest-path control", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const pendingPath = deferred();
  const directed = edge({
    edgeId: "1".repeat(64),
    predicate: "DIRECTED_BY",
    sourceField: "director",
  });
  const written = edge({
    edgeId: "9".repeat(64),
    predicate: "WRITTEN_BY",
    sourceField: "screenwriter",
  });
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph({ query }) {
        if (query === "終點") return searchResponse(genreEntity());
        return searchResponse(movieEntity());
      },
      async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
      async getGraphNeighborhood(body) {
        if (body.cursor === null) {
          return neighborhoodResponse(body, {
            groups: [{ entity: personEntity(), edges: [directed] }],
            cursor: "main-next",
          });
        }
        return neighborhoodResponse(body, {
          groups: [{ entity: personEntity(), edges: [written] }],
        });
      },
      async getGraphPaths() { return pendingPath.promise; },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  await byClass(fixture.elements["#atlas-search-results"], "search-candidate")[0]
    .children[0].dispatch("click");
  for (const endpoint of ["start", "end"]) {
    fixture.elements[`#atlas-path-${endpoint}`].value = endpoint === "start" ? "起點" : "終點";
    await fixture.elements[`#atlas-path-${endpoint}-search`].dispatch("click");
    await byClass(
      fixture.elements[`#atlas-path-${endpoint}-results`],
      "path-endpoint-candidate",
    )[0].dispatch("click");
  }

  const stalePath = fixture.elements["#atlas-path-find"].dispatch("click");
  await Promise.resolve();
  assert.equal(fixture.elements["#atlas-path-find"].disabled, true);
  assert.equal(
    fixture.elements["#atlas-path-finder-status"].textContent,
    "正在查找最短受控路徑…",
  );
  await fixture.elements["#atlas-neighborhood-more"].dispatch("click");

  assert.equal(byClass(fixture.elements["#relationship-list"], "relationship-item").length, 2);
  assert.equal(fixture.elements["#atlas-path-start"].value, "起點");
  assert.equal(fixture.elements["#atlas-path-end"].value, "終點");
  assert.equal(fixture.elements["#atlas-path-find"].disabled, false);
  assert.equal(fixture.elements["#atlas-path-finder-status"].textContent, "");
  assert.equal(byClass(fixture.elements["#atlas-path-results"], "path-candidate").length, 0);

  pendingPath.resolve(pathsResponse());
  await stalePath;
  assert.equal(fixture.elements["#atlas-path-find"].disabled, false);
  assert.equal(fixture.elements["#atlas-path-finder-status"].textContent, "");
  assert.equal(byClass(fixture.elements["#atlas-path-results"], "path-candidate").length, 0);
  atlas.destroy();
});

test("replacement search invalidation restores an in-flight main expansion control", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const pendingNeighborhood = deferred();
  let neighborhoodCalls = 0;
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph({ query }) {
        if (query === "錯誤查詢") {
          throw Object.assign(new Error("controlled"), { status: 422 });
        }
        return searchResponse(movieEntity());
      },
      async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
      async getGraphNeighborhood(body) {
        neighborhoodCalls += 1;
        if (neighborhoodCalls === 1) return neighborhoodResponse(body);
        return pendingNeighborhood.promise;
      },
      async getGraphPaths() { throw new Error("not used"); },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  await byClass(fixture.elements["#atlas-search-results"], "search-candidate")[0]
    .children[0].dispatch("click");
  const staleExpansion = fixture.elements["#atlas-expand"].dispatch("click");
  await Promise.resolve();
  assert.equal(fixture.elements["#atlas-expand"].disabled, true);

  fixture.elements["#atlas-search"].value = "錯誤查詢";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, "醉拳");
  assert.equal(fixture.elements["#atlas-expand"].disabled, false);

  pendingNeighborhood.resolve(neighborhoodResponse({
    origin_entity_id: MOVIE_ID,
    expanded_entity_id: MOVIE_ID,
    path: { entity_ids: [MOVIE_ID], edge_ids: [] },
    predicates: ["ACTED_IN", "DIRECTED_BY", "HAS_GENRE", "WRITTEN_BY"],
    page_size: 30,
  }));
  await staleExpansion;
  assert.equal(fixture.elements["#atlas-expand"].disabled, false);
  atlas.destroy();
});

test("a primary graph trust failure resets both endpoint searches and every returned-path generation", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const pendingStart = deferred();
  const pendingEnd = deferred();
  const unavailable = Object.assign(new Error("unavailable"), { status: 503 });
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph({ query }) {
        if (query === "主圖失敗") throw unavailable;
        if (query === "待定起點") return pendingStart.promise;
        if (query === "待定終點") return pendingEnd.promise;
        return searchResponse(query.includes("起點") ? movieEntity() : genreEntity());
      },
      async getGraphEntity() { throw new Error("not used"); },
      async getGraphNeighborhood() { throw new Error("not used"); },
      async getGraphPaths() { return pathsResponse(); },
      async getGraphRecommendations() { throw new Error("not used"); },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  for (const endpoint of ["start", "end"]) {
    fixture.elements[`#atlas-path-${endpoint}`].value = endpoint === "start" ? "起點" : "終點";
    await fixture.elements[`#atlas-path-${endpoint}-search`].dispatch("click");
    await byClass(
      fixture.elements[`#atlas-path-${endpoint}-results`],
      "path-endpoint-candidate",
    )[0].dispatch("click");
  }
  const oldStartCandidates = byClass(
    fixture.elements["#atlas-path-start-results"],
    "path-endpoint-candidate",
  );
  const oldEndCandidates = byClass(
    fixture.elements["#atlas-path-end-results"],
    "path-endpoint-candidate",
  );
  await fixture.elements["#atlas-path-find"].dispatch("click");
  const oldPathActions = byClass(fixture.elements["#atlas-path-results"], "path-use");
  assert.equal(oldPathActions.length, 2);

  fixture.elements["#atlas-search"].value = "主圖失敗";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  for (const endpoint of ["start", "end"]) {
    assert.equal(fixture.elements[`#atlas-path-${endpoint}`].value, "");
    assert.equal(fixture.elements[`#atlas-path-${endpoint}-results`].children.length, 0);
    assert.equal(fixture.elements[`#atlas-path-${endpoint}-status`].textContent, "");
  }
  assert.equal(fixture.elements["#atlas-path-results"].children.length, 0);
  assert.equal(fixture.elements["#atlas-path-finder-status"].textContent, "");
  assert.equal(fixture.elements["#atlas-path-find"].disabled, true);
  for (const oldControl of [...oldStartCandidates, ...oldEndCandidates, ...oldPathActions]) {
    assert.equal(oldControl.listeners.has("click"), false);
  }

  fixture.elements["#atlas-path-start"].value = "待定起點";
  const staleStart = fixture.elements["#atlas-path-start-search"].dispatch("click");
  fixture.elements["#atlas-path-end"].value = "待定終點";
  const staleEnd = fixture.elements["#atlas-path-end-search"].dispatch("click");
  await Promise.resolve();
  fixture.elements["#atlas-search"].value = "主圖失敗";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  pendingStart.resolve(searchResponse(movieEntity()));
  pendingEnd.resolve(searchResponse(genreEntity()));
  await Promise.all([staleStart, staleEnd]);
  assert.equal(fixture.elements["#atlas-path-start-results"].children.length, 0);
  assert.equal(fixture.elements["#atlas-path-end-results"].children.length, 0);
  assert.equal(fixture.elements["#atlas-path-start"].value, "");
  assert.equal(fixture.elements["#atlas-path-end"].value, "");
  atlas.destroy();
});

test("endpoint-search trust failures clear primary facts while 422 retains and 401 logs out", async () => {
  const defects = [
    () => { throw Object.assign(new Error("not found"), { status: 404 }); },
    () => { throw Object.assign(new Error("unavailable"), { status: 503 }); },
    () => { throw new Error("network"); },
    () => ({ ...searchResponse(movieEntity()), projection_digest: "b".repeat(64) }),
    () => {
      const malformed = searchResponse(movieEntity());
      malformed.items[0].private_payload = "must not pass";
      return malformed;
    },
  ];
  for (const defect of defects) {
    const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
    const fixture = atlasFixture();
    const atlas = mountGraphAtlas(fixture.root, {
      api: {
        async searchGraph({ query }) {
          return query === "醉拳" ? searchResponse(movieEntity()) : defect();
        },
        async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
        async getGraphNeighborhood(body) { return neighborhoodResponse(body); },
        async getGraphPaths() { throw new Error("not used"); },
        async getGraphRecommendations() { throw new Error("not used"); },
        async explainGraph() { throw new Error("not used"); },
      },
      cytoscapeFactory: fakeCytoscapeFactory(),
      initialConfig: {
        graph_enabled: true,
        graph_projection_id: BINDING.projection_id,
        graph_projection_sha256: BINDING.projection_digest,
        rag_release_id: BINDING.rag_release_id,
      },
    });
    fixture.elements["#atlas-search"].value = "醉拳";
    await fixture.elements["#atlas-search-form"].dispatch("submit");
    await byClass(fixture.elements["#atlas-search-results"], "search-candidate")[0]
      .children[0].dispatch("click");
    assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, "醉拳");
    fixture.elements["#atlas-path-start"].value = "壞端點";
    await fixture.elements["#atlas-path-start-search"].dispatch("click");
    assert.equal(fixture.elements["#atlas-breadcrumb"].children.length, 0);
    assert.equal(fixture.elements["#atlas-release-status"].textContent, "");
    assert.equal(fixture.elements["#atlas-path-start"].value, "");
    assert.equal(fixture.elements["#atlas-app-error"].textContent.length > 0, true);
    atlas.destroy();
  }

  for (const status of [422, 401]) {
    const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
    const fixture = atlasFixture();
    let unauthorized = 0;
    const atlas = mountGraphAtlas(fixture.root, {
      api: {
        async searchGraph({ query }) {
          if (query === "醉拳") return searchResponse(movieEntity());
          throw Object.assign(new Error("controlled"), { status });
        },
        async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
        async getGraphNeighborhood(body) { return neighborhoodResponse(body); },
        async getGraphPaths() { throw new Error("not used"); },
        async getGraphRecommendations() { throw new Error("not used"); },
        async explainGraph() { throw new Error("not used"); },
      },
      cytoscapeFactory: fakeCytoscapeFactory(),
      initialConfig: {
        graph_enabled: true,
        graph_projection_id: BINDING.projection_id,
        graph_projection_sha256: BINDING.projection_digest,
        rag_release_id: BINDING.rag_release_id,
      },
      onUnauthorized() { unauthorized += 1; },
    });
    fixture.elements["#atlas-search"].value = "醉拳";
    await fixture.elements["#atlas-search-form"].dispatch("submit");
    await byClass(fixture.elements["#atlas-search-results"], "search-candidate")[0]
      .children[0].dispatch("click");
    fixture.elements["#atlas-path-start"].value = "受控錯誤";
    await fixture.elements["#atlas-path-start-search"].dispatch("click");
    assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, "醉拳");
    assert.equal(unauthorized, status === 401 ? 1 : 0);
    if (status === 422) {
      assert.equal(
        fixture.elements["#atlas-path-start-status"].textContent,
        "端點搜尋暫時無法完成，請稍後再試。",
      );
    }
    atlas.destroy();
  }
});

test("shortest-path trust failures clear primary facts while 422 retains and 401 logs out", async () => {
  const defects = [
    () => { throw Object.assign(new Error("not found"), { status: 404 }); },
    () => { throw Object.assign(new Error("unavailable"), { status: 503 }); },
    () => { throw new Error("network"); },
    () => ({ ...pathsResponse(), projection_digest: "b".repeat(64) }),
    () => ({ ...pathsResponse(), private_payload: "must not pass" }),
  ];
  const runCase = async (getPaths, status = null) => {
    const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
    const fixture = atlasFixture();
    let unauthorized = 0;
    const atlas = mountGraphAtlas(fixture.root, {
      api: {
        async searchGraph({ query }) {
          if (query === "終點") return searchResponse(genreEntity());
          return searchResponse(movieEntity());
        },
        async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
        async getGraphNeighborhood(body) { return neighborhoodResponse(body); },
        async getGraphPaths() { return getPaths(); },
        async getGraphRecommendations() { throw new Error("not used"); },
        async explainGraph() { throw new Error("not used"); },
      },
      cytoscapeFactory: fakeCytoscapeFactory(),
      initialConfig: {
        graph_enabled: true,
        graph_projection_id: BINDING.projection_id,
        graph_projection_sha256: BINDING.projection_digest,
        rag_release_id: BINDING.rag_release_id,
      },
      onUnauthorized() { unauthorized += 1; },
    });
    fixture.elements["#atlas-search"].value = "醉拳";
    await fixture.elements["#atlas-search-form"].dispatch("submit");
    await byClass(fixture.elements["#atlas-search-results"], "search-candidate")[0]
      .children[0].dispatch("click");
    for (const endpoint of ["start", "end"]) {
      fixture.elements[`#atlas-path-${endpoint}`].value = endpoint === "start" ? "起點" : "終點";
      await fixture.elements[`#atlas-path-${endpoint}-search`].dispatch("click");
      await byClass(
        fixture.elements[`#atlas-path-${endpoint}-results`],
        "path-endpoint-candidate",
      )[0].dispatch("click");
    }
    await fixture.elements["#atlas-path-find"].dispatch("click");
    if (status === 422) {
      assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, "醉拳");
      assert.equal(fixture.elements["#atlas-path-find"].disabled, false);
      assert.equal(
        fixture.elements["#atlas-path-finder-status"].textContent,
        "路徑暫時無法驗證，請重新搜尋端點後再試。",
      );
    } else if (status === 401) {
      assert.equal(unauthorized, 1);
      assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, "醉拳");
    } else {
      assert.equal(fixture.elements["#atlas-breadcrumb"].children.length, 0);
      assert.equal(fixture.elements["#atlas-release-status"].textContent, "");
      assert.equal(fixture.elements["#atlas-path-start"].value, "");
      assert.equal(fixture.elements["#atlas-path-end"].value, "");
      assert.equal(fixture.elements["#atlas-app-error"].textContent.length > 0, true);
    }
    atlas.destroy();
  };
  for (const defect of defects) await runCase(defect);
  await runCase(
    () => { throw Object.assign(new Error("controlled"), { status: 422 }); },
    422,
  );
  await runCase(
    () => { throw Object.assign(new Error("login"), { status: 401 }); },
    401,
  );
});

test("stale and malformed recommendations never survive a breadcrumb identity change", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const directed = edge({
    edgeId: "1".repeat(64),
    predicate: "DIRECTED_BY",
    sourceField: "director",
  });
  const pending = deferred();
  let recommendationMode = "pending";
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() { return searchResponse(movieEntity()); },
      async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
      async getGraphNeighborhood(body) {
        return neighborhoodResponse(body, {
          groups: [{ entity: personEntity(), edges: [directed] }],
        });
      },
      async getGraphPaths() { throw new Error("not used"); },
      async getGraphRecommendations() {
        if (recommendationMode === "pending") return pending.promise;
        const malformedItem = recommendationItem();
        malformedItem.private_payload = "must not render";
        return {
          ...BINDING,
          anchor_entity_id: MOVIE_ID,
          items: [malformedItem],
        };
      },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidate = descendants(fixture.elements["#atlas-search-results"])
    .find((item) => item.dataset.entityId === MOVIE_ID);
  await candidate.dispatch("click");
  await byClass(fixture.elements["#relationship-list"], "relationship-follow")[0]
    .dispatch("click");
  const inspectMovie = descendants(fixture.elements["#relationship-list"])
    .find((item) => item.dataset.inspectEntityId === MOVIE_ID);
  await inspectMovie.dispatch("click");
  const pendingSubmit = byClass(
    fixture.elements["#atlas-inspector"],
    "recommendation-form",
  )[0].dispatch("submit");
  await Promise.resolve();
  await fixture.elements["#atlas-back"].dispatch("click");
  pending.resolve({
    ...BINDING,
    anchor_entity_id: MOVIE_ID,
    items: [recommendationItem()],
  });
  await pendingSubmit;
  assert.equal(byClass(fixture.elements["#atlas-inspector"], "recommendation-card").length, 0);
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, "醉拳");

  recommendationMode = "malformed";
  await byClass(fixture.elements["#atlas-inspector"], "recommendation-form")[0]
    .dispatch("submit");
  assert.equal(byClass(fixture.elements["#atlas-inspector"], "recommendation-card").length, 0);
  assert.equal(
    byText(
      fixture.elements["#atlas-inspector"],
      "推薦暫時無法載入；主圖譜與路徑保持不變。",
    ) !== null,
    true,
  );
  assert.equal(fixture.elements["#atlas-breadcrumb"].textContent, "醉拳");
  assert.equal(fixture.elements["#atlas-inspector"].textContent.includes("must not render"), false);
  atlas.destroy();
});

test("a newer same-anchor recommendation request owns its full submitted preference identity", async () => {
  const { mountGraphAtlas } = await import("../src/hk_movie_rag/static/graph-atlas.js");
  const fixture = atlasFixture();
  const first = deferred();
  const second = deferred();
  const calls = [];
  const atlas = mountGraphAtlas(fixture.root, {
    api: {
      async searchGraph() { return searchResponse(movieEntity()); },
      async getGraphEntity() { return { ...BINDING, entity: movieEntity() }; },
      async getGraphNeighborhood(body) { return neighborhoodResponse(body); },
      async getGraphPaths() { throw new Error("not used"); },
      async getGraphRecommendations(body) {
        calls.push(structuredClone(body));
        return calls.length === 1 ? first.promise : second.promise;
      },
      async explainGraph() { throw new Error("not used"); },
    },
    cytoscapeFactory: fakeCytoscapeFactory(),
    initialConfig: {
      graph_enabled: true,
      graph_projection_id: BINDING.projection_id,
      graph_projection_sha256: BINDING.projection_digest,
      rag_release_id: BINDING.rag_release_id,
    },
  });
  fixture.elements["#atlas-search"].value = "醉拳";
  await fixture.elements["#atlas-search-form"].dispatch("submit");
  const candidate = descendants(fixture.elements["#atlas-search-results"])
    .find((item) => item.dataset.entityId === MOVIE_ID);
  await candidate.dispatch("click");

  let form = byClass(fixture.elements["#atlas-inspector"], "recommendation-form")[0];
  byClass(form, "recommendation-preference")[0].value = "第一偏好";
  const older = form.dispatch("submit");
  await Promise.resolve();
  form = byClass(fixture.elements["#atlas-inspector"], "recommendation-form")[0];
  byClass(form, "recommendation-preference")[0].value = "第二偏好";
  const newer = form.dispatch("submit");
  await Promise.resolve();
  const newerCandidate = otherMovieEntity({ entityId: "movie:1984_KG_001", label: "快餐車" });
  second.resolve({
    ...BINDING,
    anchor_entity_id: MOVIE_ID,
    items: [recommendationItem({ candidate: newerCandidate })],
  });
  await newer;
  first.resolve({
    ...BINDING,
    anchor_entity_id: MOVIE_ID,
    items: [recommendationItem()],
  });
  await older;

  assert.deepEqual(calls.map((body) => body.preference), ["第一偏好", "第二偏好"]);
  const cards = byClass(fixture.elements["#atlas-inspector"], "recommendation-card");
  assert.equal(cards.length, 1);
  assert.equal(cards[0].textContent.includes("快餐車"), true);
  assert.equal(cards[0].textContent.includes("醉拳二"), false);
  atlas.destroy();
});
