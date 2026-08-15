"use strict";

import { createGraphCanvas } from "./graph-canvas.js";
import { createGraphExplanationPanel } from "./graph-explanation.js";
import { renderGraphInspector, renderRelationshipList } from "./graph-inspector.js";
import {
  backtrackPath,
  canExpandTerminal,
  clearPath,
  commitReturnedPath,
  createGraphState,
  createNeighborhoodRequestContext,
  followRelationship,
  inspectEntity,
  mergeEntityDetail,
  mergeNeighborhood,
  setPredicateFilters,
  startPathFromEntity,
} from "./graph-state.js";

const SHA256_PATTERN = /^[0-9a-f]{64}$/;
const BARE_MOVIE_ID_PATTERN = /^[A-Za-z0-9._~-]+$/;
const ENTITY_TYPES = Object.freeze(["movie", "person", "genre"]);
const ENDPOINT_MATCH_KINDS = new Set([
  "exact_source_label",
  "query_key",
  "prefix",
  "contained",
]);
const PUBLIC_ALIAS_SOURCE_FIELDS = new Set([
  "chinese_title",
  "english_title",
  "director",
  "screenwriter",
  "cast",
  "genre",
]);
const PUBLIC_ALIAS_FIELDS_BY_ENTITY_TYPE = Object.freeze({
  movie: new Set(["chinese_title", "english_title"]),
  person: new Set(["director", "screenwriter", "cast"]),
  genre: new Set(["genre"]),
});
const PREDICATE_LABELS = Object.freeze({
  ACTED_IN: "演出",
  DIRECTED_BY: "導演",
  HAS_GENRE: "類型",
  WRITTEN_BY: "編劇",
});
const ENTITY_TYPE_LABELS = Object.freeze({
  movie: "電影",
  person: "人物名稱群組",
  genre: "類型",
});
const SEARCH_LIMIT = 20;
const NEIGHBORHOOD_PAGE_SIZE = 30;
const RELATED_NEIGHBORHOOD_PAGE_SIZE = 1;

function bindingFromConfig(config) {
  if (
    !config
    || config.graph_enabled !== true
    || typeof config.graph_projection_id !== "string"
    || !config.graph_projection_id
    || typeof config.graph_projection_sha256 !== "string"
    || !SHA256_PATTERN.test(config.graph_projection_sha256)
    || typeof config.rag_release_id !== "string"
    || !config.rag_release_id
  ) {
    throw new TypeError("An exact verified graph binding is required.");
  }
  return Object.freeze({
    projectionId: config.graph_projection_id,
    projectionDigest: config.graph_projection_sha256,
    ragReleaseId: config.rag_release_id,
  });
}

function assertResponseBinding(response, binding) {
  if (
    !response
    || response.projection_id !== binding.projectionId
    || response.projection_digest !== binding.projectionDigest
    || response.rag_release_id !== binding.ragReleaseId
  ) {
    throw new TypeError("Graph response binding mismatch.");
  }
}

function paragraph(document, text, className = "") {
  const element = document.createElement("p");
  element.textContent = text;
  if (className) element.className = className;
  return element;
}

function toggleClass(element, className, enabled) {
  const classes = new Set(String(element.className || "").split(/\s+/u).filter(Boolean));
  if (enabled) classes.add(className);
  else classes.delete(className);
  element.className = [...classes].join(" ");
}

function exactSearchFingerprint(query) {
  return JSON.stringify({ query, entityTypes: ENTITY_TYPES, limit: SEARCH_LIMIT });
}

function isPlainObject(value) {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return false;
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
}

function hasExactKeys(value, expectedKeys) {
  if (!isPlainObject(value)) return false;
  const actual = Object.keys(value).sort();
  const expected = [...expectedKeys].sort();
  return actual.length === expected.length
    && actual.every((key, index) => key === expected[index]);
}

function assertJsonSafe(value, ancestors = new Set()) {
  if (value === null || typeof value === "string" || typeof value === "boolean") return;
  if (typeof value === "number") {
    if (!Number.isFinite(value)) throw new TypeError("Graph response is not JSON-safe.");
    return;
  }
  if (typeof value !== "object" || (!Array.isArray(value) && !isPlainObject(value))) {
    throw new TypeError("Graph response is not JSON-safe.");
  }
  if (ancestors.has(value)) throw new TypeError("Graph response is not JSON-safe.");
  ancestors.add(value);
  const nested = Array.isArray(value) ? value : Object.values(value);
  for (const item of nested) assertJsonSafe(item, ancestors);
  ancestors.delete(value);
}

function validatePublicEntity(rawEntity, binding) {
  const validatedState = startPathFromEntity(createGraphState(binding), rawEntity);
  const entity = validatedState.nodesById.get(rawEntity.entity_id);
  if (entity.aliases.length > 128) throw new TypeError("Graph public aliases are invalid.");
  entity.aliases.forEach((alias) => validatePublicAlias(alias, entity.entity_type));
  return entity;
}

function validatePublicAlias(alias, entityType) {
  const allowedFields = PUBLIC_ALIAS_FIELDS_BY_ENTITY_TYPE[entityType];
  if (
    !hasExactKeys(alias, [
      "evidence_set_sha256",
      "occurrence_count",
      "source_fields",
      "source_label",
      "source_movie_ids",
    ])
    || typeof alias.source_label !== "string"
    || Array.from(alias.source_label).length < 1
    || Array.from(alias.source_label).length > 256
    || !Array.isArray(alias.source_fields)
    || alias.source_fields.length < 1
    || alias.source_fields.length > 4
    || alias.source_fields.some((field) => !PUBLIC_ALIAS_SOURCE_FIELDS.has(field))
    || new Set(alias.source_fields).size !== alias.source_fields.length
    || !(allowedFields instanceof Set)
    || alias.source_fields.some((field) => !allowedFields.has(field))
    || !Number.isInteger(alias.occurrence_count)
    || alias.occurrence_count < 1
    || alias.occurrence_count > 18_632
    || !Array.isArray(alias.source_movie_ids)
    || alias.source_movie_ids.length < 1
    || alias.source_movie_ids.length > 4_658
    || alias.source_movie_ids.some((movieId) => (
      typeof movieId !== "string"
      || movieId === "."
      || movieId === ".."
      || !BARE_MOVIE_ID_PATTERN.test(movieId)
    ))
    || new Set(alias.source_movie_ids).size !== alias.source_movie_ids.length
    || typeof alias.evidence_set_sha256 !== "string"
    || !SHA256_PATTERN.test(alias.evidence_set_sha256)
  ) throw new TypeError("Graph public alias is invalid.");
}

function freezePublicAlias(alias, entityType) {
  validatePublicAlias(alias, entityType);
  return Object.freeze({
    source_label: alias.source_label,
    source_fields: Object.freeze([...alias.source_fields]),
    occurrence_count: alias.occurrence_count,
    source_movie_ids: Object.freeze([...alias.source_movie_ids]),
    evidence_set_sha256: alias.evidence_set_sha256,
  });
}

function candidatePresentation(searchItem, allItems) {
  const { entity } = searchItem;
  const typeLabel = ENTITY_TYPE_LABELS[entity.entity_type] || entity.entity_type;
  const duplicateLabelAndType = allItems.some((other) => (
    other !== searchItem
    && other.entity.entity_type === entity.entity_type
    && other.entity.canonical_label === entity.canonical_label
  ));
  if (!searchItem.simplified_collision && !duplicateLabelAndType) {
    return Object.freeze({ ambiguous: false, typeLabel });
  }
  if (entity.entity_type === "movie") {
    const governedMovieId = entity.movie_payload.movie_id;
    const releaseYear = /^(\d{4})(?:-|$)/u.exec(entity.movie_payload.release_date)?.[1]
      ?? "年份不詳";
    const yearText = releaseYear === "年份不詳" ? releaseYear : `${releaseYear} 年`;
    return Object.freeze({
      ambiguous: true,
      typeLabel,
      visibleText: `${entity.canonical_label} · ${typeLabel} · ${yearText} · ${governedMovieId}`,
      accessibleName: `選擇${entity.canonical_label}；${typeLabel}；${yearText}；電影 ID ${governedMovieId}`,
    });
  }
  return Object.freeze({
    ambiguous: true,
    typeLabel,
    visibleText: `${entity.canonical_label} · ${typeLabel} · ${entity.entity_id}`,
    accessibleName: `選擇${entity.canonical_label}；${typeLabel}；實體 ID ${entity.entity_id}`,
  });
}

function validateRecommendationResponse(response, binding, anchorId, forbiddenMovieIds) {
  assertJsonSafe(response);
  assertResponseBinding(response, binding);
  if (
    !hasExactKeys(response, [
      "anchor_entity_id",
      "items",
      "projection_digest",
      "projection_id",
      "rag_release_id",
    ])
    || response.anchor_entity_id !== anchorId
    || !Array.isArray(response.items)
    || response.items.length > 8
  ) {
    throw new TypeError("Graph recommendation response is invalid.");
  }
  const components = Object.freeze({
    shared_director: Object.freeze({ type: "person", cap: 1 }),
    shared_screenwriter: Object.freeze({ type: "person", cap: 1 }),
    shared_cast: Object.freeze({ type: "person", cap: 3 }),
    shared_genre: Object.freeze({ type: "genre", cap: 2 }),
  });
  const candidateIds = new Set();
  const items = response.items.map((rawItem) => {
    if (
      !hasExactKeys(rawItem, ["entity", "graph_score", "reasons", "semantic_distance"])
      || !Number.isInteger(rawItem.graph_score)
      || rawItem.graph_score < 1
      || rawItem.graph_score > 17
      || !Array.isArray(rawItem.reasons)
      || rawItem.reasons.length < 1
      || rawItem.reasons.length > 4
      || !(
        rawItem.semantic_distance === null
        || (
          typeof rawItem.semantic_distance === "number"
          && Number.isFinite(rawItem.semantic_distance)
          && rawItem.semantic_distance >= 0
          && rawItem.semantic_distance <= 2
        )
      )
    ) throw new TypeError("Graph recommendation item is invalid.");
    const entity = validatePublicEntity(rawItem.entity, binding);
    if (
      entity.entity_type !== "movie"
      || entity.entity_id === anchorId
      || forbiddenMovieIds.has(entity.entity_id)
      || candidateIds.has(entity.entity_id)
    ) throw new TypeError("Graph recommendation candidate is invalid.");
    candidateIds.add(entity.entity_id);
    const seenComponents = new Set();
    const reasons = rawItem.reasons.map((rawReason) => {
      const contract = components[rawReason?.component];
      if (
        !hasExactKeys(rawReason, [
          "additional_shared_count",
          "component",
          "contributors",
        ])
        || !contract
        || seenComponents.has(rawReason.component)
        || !Array.isArray(rawReason.contributors)
        || rawReason.contributors.length < 1
        || rawReason.contributors.length > contract.cap
        || !Number.isInteger(rawReason.additional_shared_count)
        || rawReason.additional_shared_count < 0
        || rawReason.additional_shared_count > 4_657
        || rawReason.contributors.length !== Math.min(
          rawReason.contributors.length + rawReason.additional_shared_count,
          contract.cap,
        )
      ) throw new TypeError("Graph recommendation reason is invalid.");
      seenComponents.add(rawReason.component);
      const contributorIds = new Set();
      const edgeIds = new Set();
      const contributors = rawReason.contributors.map((rawContributor) => {
        if (!hasExactKeys(rawContributor, [
          "anchor_edge_id",
          "candidate_edge_id",
          "entity",
        ])) throw new TypeError("Graph recommendation contributor is invalid.");
        const contributor = validatePublicEntity(rawContributor?.entity, binding);
        const anchorEdgeId = rawContributor?.anchor_edge_id;
        const candidateEdgeId = rawContributor?.candidate_edge_id;
        if (
          contributor.entity_type !== contract.type
          || contributorIds.has(contributor.entity_id)
          || typeof anchorEdgeId !== "string"
          || typeof candidateEdgeId !== "string"
          || !SHA256_PATTERN.test(anchorEdgeId)
          || !SHA256_PATTERN.test(candidateEdgeId)
          || anchorEdgeId === candidateEdgeId
          || edgeIds.has(anchorEdgeId)
          || edgeIds.has(candidateEdgeId)
        ) throw new TypeError("Graph recommendation contributor is invalid.");
        contributorIds.add(contributor.entity_id);
        edgeIds.add(anchorEdgeId);
        edgeIds.add(candidateEdgeId);
        return Object.freeze({
          entity: contributor,
          anchor_edge_id: anchorEdgeId,
          candidate_edge_id: candidateEdgeId,
        });
      });
      return Object.freeze({
        component: rawReason.component,
        contributors: Object.freeze(contributors),
        additional_shared_count: rawReason.additional_shared_count,
      });
    });
    return Object.freeze({
      entity,
      graph_score: rawItem.graph_score,
      reasons: Object.freeze(reasons),
      semantic_distance: rawItem.semantic_distance,
    });
  });
  return Object.freeze(items);
}

function validateEndpointSearchResponse(response, binding) {
  assertJsonSafe(response);
  assertResponseBinding(response, binding);
  if (
    !hasExactKeys(response, [
      "has_more",
      "items",
      "next_cursor",
      "projection_digest",
      "projection_id",
      "rag_release_id",
    ])
    || !Array.isArray(response.items)
    || response.items.length > SEARCH_LIMIT
    || typeof response.has_more !== "boolean"
    || (response.next_cursor !== null && typeof response.next_cursor !== "string")
    || response.has_more !== (response.next_cursor !== null)
    || (typeof response.next_cursor === "string" && response.next_cursor.length > 1024)
  ) throw new TypeError("Graph endpoint search response is invalid.");
  const ids = new Set();
  return Object.freeze(response.items.map((item) => {
    if (
      !hasExactKeys(item, [
        "entity",
        "match_kind",
        "matched_aliases",
        "simplified_collision",
      ])
      || !ENDPOINT_MATCH_KINDS.has(item.match_kind)
      || !Array.isArray(item.matched_aliases)
      || item.matched_aliases.length > 128
      || typeof item.simplified_collision !== "boolean"
    ) throw new TypeError("Graph endpoint search item is invalid.");
    const entity = validatePublicEntity(item.entity, binding);
    const matchedAliases = item.matched_aliases.map(
      (alias) => freezePublicAlias(alias, entity.entity_type),
    );
    if (ids.has(entity.entity_id)) throw new TypeError("Duplicate graph endpoint candidate.");
    ids.add(entity.entity_id);
    return Object.freeze({
      entity,
      match_kind: item.match_kind,
      matched_aliases: Object.freeze(matchedAliases),
      simplified_collision: item.simplified_collision,
    });
  }));
}

function validateReturnedPathsForDisplay(
  response,
  binding,
  sourceEntityId,
  targetEntityId,
  currentState,
  maxPaths,
) {
  assertJsonSafe(response);
  assertResponseBinding(response, binding);
  if (
    !hasExactKeys(response, [
      "incomplete",
      "paths",
      "projection_digest",
      "projection_id",
      "rag_release_id",
      "source_entity_id",
      "target_entity_id",
    ])
    || response.source_entity_id !== sourceEntityId
    || response.target_entity_id !== targetEntityId
    || typeof response.incomplete !== "boolean"
    || !Array.isArray(response.paths)
    || !Number.isInteger(maxPaths)
    || maxPaths < 1
    || maxPaths > 20
    || response.paths.length > maxPaths
    || (response.incomplete && response.paths.length !== maxPaths)
  ) throw new TypeError("Graph path response does not match the selected endpoints.");
  if (response.paths.length === 0) {
    if (response.incomplete) {
      throw new TypeError("An empty graph path response cannot be incomplete.");
    }
    return Object.freeze({
      response: Object.freeze({
        projection_id: response.projection_id,
        projection_digest: response.projection_digest,
        rag_release_id: response.rag_release_id,
        source_entity_id: sourceEntityId,
        target_entity_id: targetEntityId,
        paths: Object.freeze([]),
        incomplete: response.incomplete,
      }),
      candidates: Object.freeze([]),
    });
  }
  const candidates = response.paths.map((_path, index) => {
    const candidateState = commitReturnedPath(currentState, response, index);
    return Object.freeze({
      entities: Object.freeze(candidateState.path.entityIds.map(
        (entityId) => candidateState.nodesById.get(entityId),
      )),
      edges: Object.freeze(candidateState.path.edgeIds.map(
        (edgeId) => candidateState.edgesById.get(edgeId),
      )),
    });
  });
  const depths = new Set(candidates.map((candidate) => candidate.edges.length));
  const edgeSequences = candidates.map((candidate) => (
    candidate.edges.map((graphEdge) => graphEdge.edge_id).join("")
  ));
  if (
    depths.size !== 1
    || edgeSequences.some((sequence, index) => (
      index > 0 && edgeSequences[index - 1] >= sequence
    ))
  ) throw new TypeError("Graph paths are not the canonical global shortest set.");
  const normalizedResponse = Object.freeze({
    projection_id: response.projection_id,
    projection_digest: response.projection_digest,
    rag_release_id: response.rag_release_id,
    source_entity_id: sourceEntityId,
    target_entity_id: targetEntityId,
    paths: Object.freeze(candidates.map((candidate) => Object.freeze({
      entities: candidate.entities,
      edges: candidate.edges,
    }))),
    incomplete: response.incomplete,
  });
  return Object.freeze({
    response: normalizedResponse,
    candidates: Object.freeze(candidates),
  });
}

export function mountGraphAtlas(root, {
  api,
  cytoscapeFactory,
  initialConfig,
  onUnauthorized = () => {},
} = {}) {
  const binding = bindingFromConfig(initialConfig);
  if (!root || typeof root.querySelector !== "function" || !root.ownerDocument) {
    throw new TypeError("A Graph Atlas root with an owner document is required.");
  }
  if (
    !api
    || typeof api.searchGraph !== "function"
    || typeof api.getGraphEntity !== "function"
    || typeof api.getGraphNeighborhood !== "function"
  ) {
    throw new TypeError("A Graph Atlas API client is required.");
  }
  const document = root.ownerDocument;
  const searchForm = root.querySelector("#atlas-search-form");
  const searchInput = root.querySelector("#atlas-search");
  const searchStatus = root.querySelector("#atlas-search-status");
  const searchResults = root.querySelector("#atlas-search-results");
  const searchMore = root.querySelector("#atlas-search-more");
  const releaseStatus = root.querySelector("#atlas-release-status");
  const appError = root.querySelector("#atlas-app-error");
  const graphContainer = root.querySelector("#graph-canvas");
  const relationshipList = root.querySelector("#relationship-list");
  const inspector = root.querySelector("#atlas-inspector");
  const inspectorSheet = root.querySelector("#atlas-inspector-sheet");
  const inspectorOpenButton = root.querySelector("#atlas-inspector-open");
  const inspectorCloseButton = root.querySelector("#atlas-inspector-close");
  const breadcrumb = root.querySelector("#atlas-breadcrumb");
  const backButton = root.querySelector("#atlas-back");
  const clearButton = root.querySelector("#atlas-clear");
  const pathStatus = root.querySelector("#atlas-path-status");
  const fitButton = root.querySelector("#atlas-fit");
  const resetButton = root.querySelector("#atlas-reset");
  const expandButton = root.querySelector("#atlas-expand");
  const neighborhoodMore = root.querySelector("#atlas-neighborhood-more");
  const pathStartInput = root.querySelector("#atlas-path-start");
  const pathStartSearch = root.querySelector("#atlas-path-start-search");
  const pathStartResults = root.querySelector("#atlas-path-start-results");
  const pathStartStatus = root.querySelector("#atlas-path-start-status");
  const pathEndInput = root.querySelector("#atlas-path-end");
  const pathEndSearch = root.querySelector("#atlas-path-end-search");
  const pathEndResults = root.querySelector("#atlas-path-end-results");
  const pathEndStatus = root.querySelector("#atlas-path-end-status");
  const pathFindButton = root.querySelector("#atlas-path-find");
  const pathResults = root.querySelector("#atlas-path-results");
  const pathFinderStatus = root.querySelector("#atlas-path-finder-status");
  const explanationHost = root.querySelector("#atlas-explanation");
  const filterInputs = [...root.querySelectorAll("[data-predicate-filter]")];
  const listeners = [];
  const renderedListeners = [];
  const inspectorListeners = [];
  const candidateListeners = [];
  const pathStartListeners = [];
  const pathEndListeners = [];
  const pathResultListeners = [];
  const mediaListeners = [];
  let state = createGraphState(binding);
  let destroyed = false;
  let searchGeneration = 0;
  let selectionGeneration = 0;
  let neighborhoodGeneration = 0;
  let searchCriteria = null;
  let searchCursor = null;
  let searchFingerprint = null;
  let neighborhoodCursor = null;
  const candidateStates = new Map();
  const candidateSearchItems = new Map();
  let relationshipOrder = [];
  const orderedEdgeIds = new Set();
  let lastInspectorRender = null;
  let relatedEntityId = null;
  let relatedState = null;
  let relatedStatus = "idle";
  let relatedCursor = null;
  let relatedGroups = [];
  let relatedGeneration = 0;
  let recommendationEntityId = null;
  let recommendationStatus = "idle";
  let recommendationItems = [];
  let recommendationDraft = null;
  let recommendationGeneration = 0;
  let recommendationRequestFingerprint = null;
  const pathEndpoints = {
    start: { generation: 0, selection: null, candidates: [] },
    end: { generation: 0, selection: null, candidates: [] },
  };
  let pathGeneration = 0;
  let returnedPathResponse = null;
  let returnedPathCandidates = [];
  let inspectorSheetOpen = false;
  let inspectorReturnFocus = null;

  function listen(element, eventName, listener) {
    element.addEventListener(eventName, listener);
    listeners.push([element, eventName, listener]);
  }

  function listenTransient(collection, element, eventName, listener) {
    element.addEventListener(eventName, listener);
    collection.push([element, eventName, listener]);
  }

  function clearTransientListeners(collection) {
    for (const [element, eventName, listener] of collection) {
      element.removeEventListener(eventName, listener);
    }
    collection.length = 0;
  }

  function listenMedia(mediaQuery, listener) {
    if (!mediaQuery) return;
    if (typeof mediaQuery.addEventListener === "function") {
      mediaQuery.addEventListener("change", listener);
      mediaListeners.push([mediaQuery, "modern", listener]);
    } else if (typeof mediaQuery.addListener === "function") {
      mediaQuery.addListener(listener);
      mediaListeners.push([mediaQuery, "legacy", listener]);
    }
  }

  function clearCandidateUi() {
    clearTransientListeners(candidateListeners);
    candidateStates.clear();
    candidateSearchItems.clear();
    searchResults.replaceChildren();
  }

  function clearRelationshipOrder() {
    relationshipOrder = [];
    orderedEdgeIds.clear();
  }

  function recordRelationshipGroups(groups) {
    for (const group of groups) {
      const edgeIds = [];
      for (const graphEdge of group.edges) {
        if (orderedEdgeIds.has(graphEdge.edge_id)) continue;
        orderedEdgeIds.add(graphEdge.edge_id);
        edgeIds.push(graphEdge.edge_id);
      }
      if (edgeIds.length > 0) {
        relationshipOrder.push({ entityId: group.entity.entity_id, edgeIds });
      }
    }
  }

  function resetRelatedSurface() {
    relatedGeneration += 1;
    relatedEntityId = null;
    relatedState = null;
    relatedStatus = "idle";
    relatedCursor = null;
    relatedGroups = [];
  }

  function resetRecommendationSurface() {
    recommendationGeneration += 1;
    recommendationEntityId = null;
    recommendationStatus = "idle";
    recommendationItems = [];
    recommendationDraft = null;
    recommendationRequestFingerprint = null;
  }

  function endpointUi(endpoint) {
    return endpoint === "start"
      ? {
        input: pathStartInput,
        results: pathStartResults,
        status: pathStartStatus,
        listeners: pathStartListeners,
      }
      : {
        input: pathEndInput,
        results: pathEndResults,
        status: pathEndStatus,
        listeners: pathEndListeners,
      };
  }

  function syncPathFindControl() {
    const source = pathEndpoints.start.selection?.entity_id ?? null;
    const target = pathEndpoints.end.selection?.entity_id ?? null;
    pathFindButton.disabled = source === null || target === null || source === target;
  }

  function clearReturnedPathResults() {
    pathGeneration += 1;
    returnedPathResponse = null;
    returnedPathCandidates = [];
    clearTransientListeners(pathResultListeners);
    pathResults.replaceChildren();
    pathFinderStatus.textContent = "";
    syncPathFindControl();
  }

  function resetPathFinder({ clearInputs = true } = {}) {
    clearReturnedPathResults();
    for (const endpoint of ["start", "end"]) {
      const ui = endpointUi(endpoint);
      const model = pathEndpoints[endpoint];
      model.generation += 1;
      model.selection = null;
      model.candidates = [];
      clearTransientListeners(ui.listeners);
      ui.results.replaceChildren();
      ui.status.textContent = "";
      if (clearInputs) ui.input.value = "";
    }
    syncPathFindControl();
  }

  function invalidatePathEndpoint(endpoint) {
    const ui = endpointUi(endpoint);
    const model = pathEndpoints[endpoint];
    model.generation += 1;
    model.selection = null;
    model.candidates = [];
    clearTransientListeners(ui.listeners);
    ui.results.replaceChildren();
    ui.status.textContent = "";
    clearReturnedPathResults();
    syncPathFindControl();
  }

  function renderPathEndpointCandidates(endpoint, { focusEntityId = null } = {}) {
    const ui = endpointUi(endpoint);
    const model = pathEndpoints[endpoint];
    const presentations = new Map(model.candidates.map((searchItem) => [
      searchItem.entity.entity_id,
      candidatePresentation(searchItem, model.candidates),
    ]));
    let focusTarget = null;
    clearTransientListeners(ui.listeners);
    ui.results.replaceChildren();
    for (const searchItem of model.candidates) {
      const { entity } = searchItem;
      const presentation = presentations.get(entity.entity_id);
      const item = document.createElement("li");
      const button = document.createElement("button");
      button.type = "button";
      button.className = "path-endpoint-candidate";
      button.dataset.entityId = entity.entity_id;
      button.textContent = presentation.ambiguous
        ? presentation.visibleText
        : `${entity.canonical_label} · ${presentation.typeLabel}`;
      if (presentation.ambiguous) {
        button.setAttribute("aria-label", presentation.accessibleName);
      }
      button.setAttribute(
        "aria-pressed",
        String(model.selection?.entity_id === entity.entity_id),
      );
      if (focusEntityId === entity.entity_id) focusTarget = button;
      listenTransient(ui.listeners, button, "click", () => {
        model.selection = entity;
        clearReturnedPathResults();
        renderPathEndpointCandidates(endpoint, { focusEntityId: entity.entity_id });
        ui.status.textContent = `已選擇 ${presentation.ambiguous
          ? presentation.visibleText
          : entity.canonical_label}`;
        syncPathFindControl();
      });
      item.append(button);
      ui.results.append(item);
    }
    focusTarget?.focus();
  }

  async function searchPathEndpoint(endpoint) {
    if (destroyed) return;
    const ui = endpointUi(endpoint);
    const model = pathEndpoints[endpoint];
    const query = ui.input.value.trim();
    if (!query) {
      ui.status.textContent = "請先輸入受控實體搜尋詞。";
      ui.input.focus();
      return;
    }
    model.selection = null;
    model.candidates = [];
    clearReturnedPathResults();
    renderPathEndpointCandidates(endpoint);
    syncPathFindControl();
    const generation = ++model.generation;
    ui.status.textContent = "正在搜尋受控端點…";
    try {
      const response = await api.searchGraph({
        query,
        entityTypes: [...ENTITY_TYPES],
        limit: SEARCH_LIMIT,
        cursor: null,
      });
      if (destroyed || generation !== model.generation) return;
      model.candidates = [...validateEndpointSearchResponse(response, binding)];
      renderPathEndpointCandidates(endpoint);
      ui.status.textContent = model.candidates.length === 0
        ? "這個 Release 沒有相符端點。"
        : `找到 ${model.candidates.length} 個候選，請明確選擇。`;
    } catch (error) {
      if (destroyed || generation !== model.generation) return;
      if (error?.status === 401) {
        onUnauthorized();
        return;
      }
      if (!retainsVerifiedFacts(error)) {
        handleError(error);
        return;
      }
      model.candidates = [];
      renderPathEndpointCandidates(endpoint);
      ui.status.textContent = "端點搜尋暫時無法完成，請稍後再試。";
    }
  }

  function renderReturnedPaths() {
    clearTransientListeners(pathResultListeners);
    pathResults.replaceChildren();
    if (!returnedPathResponse) return;
    if (returnedPathCandidates.length === 0) {
      pathResults.append(paragraph(
        document,
        "No relationship found in this Release within three edges.",
        "path-empty",
      ));
      return;
    }
    returnedPathCandidates.forEach((candidate, index) => {
      const card = document.createElement("article");
      card.className = "path-candidate";
      card.dataset.pathIndex = String(index);
      const sequence = [candidate.entities[0].canonical_label];
      candidate.edges.forEach((graphEdge, edgeIndex) => {
        sequence.push(
          PREDICATE_LABELS[graphEdge.predicate] ?? graphEdge.predicate,
          candidate.entities[edgeIndex + 1].canonical_label,
        );
      });
      card.append(paragraph(document, sequence.join(" · "), "path-sequence"));
      const use = document.createElement("button");
      use.type = "button";
      use.className = "path-use";
      use.textContent = "Use this path";
      listenTransient(pathResultListeners, use, "click", () => commitChosenPath(index));
      card.append(use);
      pathResults.append(card);
    });
    if (returnedPathResponse.incomplete) {
      pathResults.append(paragraph(
        document,
        "結果未必完整：伺服器已達 20 條路徑上限。",
        "path-incomplete",
      ));
    }
  }

  async function findReturnedPaths() {
    const sourceEntityId = pathEndpoints.start.selection?.entity_id ?? null;
    const targetEntityId = pathEndpoints.end.selection?.entity_id ?? null;
    if (
      destroyed
      || !sourceEntityId
      || !targetEntityId
      || sourceEntityId === targetEntityId
      || typeof api.getGraphPaths !== "function"
    ) return;
    clearReturnedPathResults();
    const generation = pathGeneration;
    const requestState = state;
    pathFinderStatus.textContent = "正在查找最短受控路徑…";
    pathFindButton.disabled = true;
    try {
      const response = await api.getGraphPaths({
        source_entity_id: sourceEntityId,
        target_entity_id: targetEntityId,
        max_depth: 3,
        max_paths: 20,
      });
      if (
        destroyed
        || generation !== pathGeneration
        || state !== requestState
        || pathEndpoints.start.selection?.entity_id !== sourceEntityId
        || pathEndpoints.end.selection?.entity_id !== targetEntityId
      ) return;
      const validated = validateReturnedPathsForDisplay(
        response,
        binding,
        sourceEntityId,
        targetEntityId,
        requestState,
        20,
      );
      returnedPathResponse = validated.response;
      returnedPathCandidates = [...validated.candidates];
      pathFinderStatus.textContent = "";
      renderReturnedPaths();
    } catch (error) {
      if (destroyed || generation !== pathGeneration) return;
      if (error?.status === 401) {
        onUnauthorized();
        return;
      }
      if (!retainsVerifiedFacts(error)) {
        handleError(error);
        return;
      }
      returnedPathResponse = null;
      returnedPathCandidates = [];
      pathFinderStatus.textContent = "路徑暫時無法驗證，請重新搜尋端點後再試。";
    } finally {
      if (!destroyed && generation === pathGeneration) syncPathFindControl();
    }
  }

  function commitChosenPath(pathIndex) {
    if (!returnedPathResponse || !Number.isInteger(pathIndex)) return;
    const sourceEntityId = pathEndpoints.start.selection?.entity_id ?? null;
    const targetEntityId = pathEndpoints.end.selection?.entity_id ?? null;
    if (
      sourceEntityId !== returnedPathResponse.source_entity_id
      || targetEntityId !== returnedPathResponse.target_entity_id
    ) return;
    try {
      const candidate = returnedPathCandidates[pathIndex];
      invalidateSelection({ preserveReturnedPath: true });
      state = commitReturnedPath(state, returnedPathResponse, pathIndex);
      neighborhoodCursor = null;
      clearRelationshipOrder();
      candidate.edges.forEach((graphEdge, index) => {
        orderedEdgeIds.add(graphEdge.edge_id);
        relationshipOrder.push({
          entityId: candidate.entities[index + 1].entity_id,
          edgeIds: [graphEdge.edge_id],
        });
      });
      clearReturnedPathResults();
      showVerifiedRelease();
      const relationshipItems = render();
      relationshipItems.get(candidate.edges[0].edge_id)?.focus();
      pathFinderStatus.textContent = "已套用明確選擇的伺服器路徑。";
    } catch {
      pathFinderStatus.textContent = "所選路徑無法安全套用。";
    }
  }

  function clearSearchUi() {
    clearCandidateUi();
    searchCriteria = null;
    searchCursor = null;
    searchFingerprint = null;
    searchInput.value = "";
    searchStatus.textContent = "";
    searchMore.disabled = false;
    searchMore.hidden = true;
  }

  function resetPredicateControls() {
    for (const input of filterInputs) input.checked = true;
  }

  function clearRenderedGraphUi() {
    clearTransientListeners(renderedListeners);
    clearTransientListeners(inspectorListeners);
    relationshipList.replaceChildren();
    inspector.replaceChildren();
    breadcrumb.replaceChildren();
    pathStatus.textContent = "0 / 3";
    backButton.disabled = true;
    clearButton.disabled = true;
    expandButton.disabled = true;
    neighborhoodMore.disabled = false;
    neighborhoodMore.hidden = true;
  }

  function syncPaginationControls() {
    searchMore.hidden = searchCursor === null;
    neighborhoodMore.hidden = neighborhoodCursor === null;
  }

  function invalidateSelection({ preserveReturnedPath = false } = {}) {
    searchGeneration += 1;
    selectionGeneration += 1;
    neighborhoodGeneration += 1;
    neighborhoodCursor = null;
    if (searchStatus.textContent === "正在搜尋受控圖譜…") {
      searchStatus.textContent = "";
    }
    searchMore.disabled = false;
    neighborhoodMore.disabled = false;
    const currentTerminal = state.path.entityIds.at(-1) || null;
    expandButton.disabled = currentTerminal === null
      || !canExpandTerminal(state, currentTerminal);
    if (!preserveReturnedPath) clearReturnedPathResults();
    syncPaginationControls();
  }

  function showControlledError(message = "知識圖譜暫時無法驗證，請稍後再試。") {
    appError.textContent = message;
  }

  function showVerifiedRelease() {
    releaseStatus.textContent = `${binding.ragReleaseId} · ${binding.projectionId}`;
  }

  function retainsVerifiedFacts(error) {
    return error?.status === 422;
  }

  function clearVerifiedFacts() {
    searchGeneration += 1;
    selectionGeneration += 1;
    neighborhoodGeneration += 1;
    const retainedPredicates = [...state.predicateFilters];
    state = setPredicateFilters(createGraphState(binding), retainedPredicates);
    clearCandidateUi();
    searchCriteria = null;
    searchCursor = null;
    searchFingerprint = null;
    neighborhoodCursor = null;
    clearRelationshipOrder();
    resetRelatedSurface();
    resetRecommendationSurface();
    resetPathFinder();
    searchMore.disabled = false;
    neighborhoodMore.disabled = false;
    releaseStatus.textContent = "";
    render();
  }

  function handleError(error) {
    if (error?.status === 401) {
      onUnauthorized();
      return;
    }
    if (!retainsVerifiedFacts(error)) clearVerifiedFacts();
    showControlledError();
  }

  const canvas = createGraphCanvas({
    cytoscapeFactory,
    container: graphContainer,
    onInspectEntity(entityId) {
      if (destroyed) return;
      try {
        clearReturnedPathResults();
        state = inspectEntity(state, entityId);
        render();
        openInspectorSheet();
      } catch {
        showControlledError();
      }
    },
  });
  const explanationPanel = createGraphExplanationPanel(explanationHost, {
    api: {
      async explainGraph(body) {
        try {
          if (typeof api.explainGraph !== "function") {
            throw new TypeError("The graph explanation API is unavailable.");
          }
          return await api.explainGraph(body);
        } catch (error) {
          if (error?.status === 401) onUnauthorized();
          throw error;
        }
      },
    },
    getSelectedPath() {
      if (
        state.path.edgeIds.length < 1
        || state.path.edgeIds.length > 3
        || state.path.entityIds.length !== state.path.edgeIds.length + 1
      ) return null;
      return {
        projectionId: binding.projectionId,
        projectionDigest: binding.projectionDigest,
        ragReleaseId: binding.ragReleaseId,
        entityIds: [...state.path.entityIds],
        edgeIds: [...state.path.edgeIds],
      };
    },
  });
  const reducedMotionQuery = document.defaultView
    ?.matchMedia?.("(prefers-reduced-motion: reduce)") ?? null;
  const tabletQuery = document.defaultView
    ?.matchMedia?.("(min-width: 768px) and (max-width: 1023px)") ?? null;
  const mobileQuery = document.defaultView
    ?.matchMedia?.("(max-width: 767px)") ?? null;
  const isTablet = () => tabletQuery?.matches === true;
  const isMobile = () => mobileQuery?.matches === true;

  function closeInspectorSheet({ restoreFocus = true } = {}) {
    const wasOpen = inspectorSheetOpen;
    inspectorSheetOpen = false;
    toggleClass(inspectorSheet, "is-open", false);
    inspectorOpenButton.setAttribute("aria-expanded", "false");
    if (isTablet()) {
      inspectorSheet.setAttribute("role", "dialog");
      inspectorSheet.setAttribute("aria-modal", "true");
      inspectorSheet.setAttribute("aria-hidden", "true");
    } else {
      inspectorSheet.removeAttribute("role");
      inspectorSheet.removeAttribute("aria-modal");
      inspectorSheet.removeAttribute("aria-hidden");
    }
    if (
      wasOpen
      && restoreFocus
      && inspectorReturnFocus
      && typeof inspectorReturnFocus.focus === "function"
    ) inspectorReturnFocus.focus();
    inspectorReturnFocus = null;
  }

  function openInspectorSheet(returnFocusTarget = null) {
    if (destroyed || !isTablet()) return;
    const explicitReturnFocus = returnFocusTarget
      && typeof returnFocusTarget.focus === "function"
      ? returnFocusTarget
      : null;
    if (explicitReturnFocus || !inspectorSheetOpen) {
      const activeElement = document.activeElement;
      inspectorReturnFocus = explicitReturnFocus
        ?? (activeElement && typeof activeElement.focus === "function"
          ? activeElement
          : inspectorOpenButton);
    }
    inspectorSheetOpen = true;
    toggleClass(inspectorSheet, "is-open", true);
    inspectorOpenButton.setAttribute("aria-expanded", "true");
    inspectorSheet.setAttribute("role", "dialog");
    inspectorSheet.setAttribute("aria-modal", "true");
    inspectorSheet.removeAttribute("aria-hidden");
    inspectorCloseButton.focus();
  }

  function syncInspectorMode() {
    if (isTablet()) {
      inspectorSheet.setAttribute("role", "dialog");
      inspectorSheet.setAttribute("aria-modal", "true");
      if (!inspectorSheetOpen) inspectorSheet.setAttribute("aria-hidden", "true");
      inspectorOpenButton.setAttribute("aria-expanded", String(inspectorSheetOpen));
      return;
    }
    closeInspectorSheet({ restoreFocus: false });
  }

  function inspectorFocusables() {
    if (typeof inspectorSheet.querySelectorAll === "function") {
      const focusables = [...inspectorSheet.querySelectorAll(
        "a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex='-1'])",
      )].filter((element) => !element.hidden);
      if (focusables.length > 0) return focusables;
    }
    return [inspectorCloseButton];
  }

  function syncReducedMotion(event = reducedMotionQuery) {
    canvas.setReducedMotion(event?.matches === true);
  }

  syncReducedMotion();
  syncInspectorMode();
  listenMedia(reducedMotionQuery, syncReducedMotion);
  listenMedia(tabletQuery, syncInspectorMode);

  function selectedEntity() {
    return state.selectedEntityId ? state.nodesById.get(state.selectedEntityId) : null;
  }

  function ensureRelatedSurface(entity) {
    const entityId = entity?.entity_id ?? null;
    if (relatedEntityId === entityId) return;
    resetRelatedSurface();
    relatedEntityId = entityId;
    if (entity?.entity_type !== "person" && entity?.entity_type !== "genre") return;
    const predicates = entity.entity_type === "person"
      ? ["ACTED_IN", "DIRECTED_BY", "WRITTEN_BY"]
      : ["HAS_GENRE"];
    relatedState = setPredicateFilters(
      startPathFromEntity(createGraphState(binding), entity),
      predicates,
    );
  }

  function ensureRecommendationSurface(entity) {
    const entityId = entity?.entity_id ?? null;
    if (recommendationEntityId === entityId) return;
    resetRecommendationSurface();
    recommendationEntityId = entityId;
  }

  function recommendationOptions(entity) {
    if (entity?.entity_type !== "movie") return [];
    return [...state.nodesById.values()]
      .filter((item) => item.entity_type === "person" || item.entity_type === "genre")
      .map((item) => ({ entityId: item.entity_id, label: item.canonical_label }));
  }

  function exclusionOptions(entity) {
    if (entity?.entity_type !== "movie") return [];
    return [...state.nodesById.values()]
      .filter((item) => item.entity_type === "movie" && item.entity_id !== entity.entity_id)
      .map((item) => ({ entityId: item.entity_id, label: item.canonical_label }));
  }

  function visibleEvidenceEdgeIds() {
    const committed = new Set(state.path.edgeIds);
    return new Set(relationshipOrder.flatMap((group) => group.edgeIds).filter((edgeId) => {
      const graphEdge = state.edgesById.get(edgeId);
      return graphEdge
        && (state.predicateFilters.has(graphEdge.predicate) || committed.has(edgeId));
    }));
  }

  function relatedViewGroups() {
    if (!relatedState) return [];
    return relatedGroups.map((group) => ({
      entity: relatedState.nodesById.get(group.entityId),
      edges: group.edgeIds.map((edgeId) => relatedState.edgesById.get(edgeId)).filter(Boolean),
    })).filter((group) => group.entity && group.edges.length > 0);
  }

  function renderInspector() {
    clearTransientListeners(inspectorListeners);
    const entity = selectedEntity();
    ensureRelatedSurface(entity);
    ensureRecommendationSurface(entity);
    lastInspectorRender = renderGraphInspector(inspector, {
      entity,
      relatedFilms: entity && (entity.entity_type === "person" || entity.entity_type === "genre")
        ? {
          status: relatedStatus,
          groups: relatedViewGroups(),
          hasMore: relatedCursor !== null,
        }
        : null,
      recommendations: entity?.entity_type === "movie"
        ? { status: recommendationStatus, items: recommendationItems }
        : null,
      recommendationDraft,
      recommendationOptions: recommendationOptions(entity),
      exclusionOptions: exclusionOptions(entity),
      evidenceEdgeIds: visibleEvidenceEdgeIds(),
    }, {
      onLoadRelated: () => loadRelatedFilms({ cursor: null }),
      onLoadMoreRelated: () => loadRelatedFilms({ cursor: relatedCursor }),
      onRetryRelated: () => loadRelatedFilms({ cursor: null }),
      onRecommend: (draft) => runRecommendations(draft),
      listen: (element, eventName, listener) => listenTransient(
        inspectorListeners,
        element,
        eventName,
        listener,
      ),
    });
    return lastInspectorRender;
  }

  function focusOpenTabletInspector(target) {
    if (
      isTablet()
      && inspectorSheetOpen
      && target
      && typeof target.focus === "function"
    ) target.focus();
  }

  function adjacentEntityId(edge, terminal) {
    if (edge.subject_entity_id === terminal) return edge.object_entity_id;
    if (edge.object_entity_id === terminal) return edge.subject_entity_id;
    return null;
  }

  function followExactEdge(edgeId, adjacentId) {
    if (destroyed) return;
    try {
      invalidateSelection();
      state = followRelationship(state, edgeId, adjacentId);
      const relationshipItems = render();
      if (isMobile()) relationshipItems.get(edgeId)?.focus();
      openInspectorSheet();
    } catch {
      showControlledError("這段關係不能加入目前路徑。");
    }
  }

  function inspectFromList(entityId, edgeId) {
    if (destroyed) return;
    try {
      clearReturnedPathResults();
      state = inspectEntity(state, entityId);
      const relationshipItems = render();
      const returnFocusTarget = [...(
        relationshipItems.get(edgeId)?.querySelectorAll?.("[data-inspect-entity-id]") ?? []
      )].find((control) => (
        control.dataset.edgeId === edgeId
        && control.dataset.inspectEntityId === entityId
      )) ?? null;
      openInspectorSheet(returnFocusTarget);
    } catch {
      showControlledError();
    }
  }

  function renderRelationships() {
    const terminal = state.path.entityIds.at(-1) || null;
    const committedEdges = new Set(state.path.edgeIds);
    const groups = relationshipOrder.map((orderedGroup) => ({
      entity: state.nodesById.get(orderedGroup.entityId),
      edges: orderedGroup.edgeIds.map((edgeId) => {
        const graphEdge = state.edgesById.get(edgeId);
        if (!graphEdge) return null;
        if (!state.predicateFilters.has(graphEdge.predicate) && !committedEdges.has(edgeId)) {
          return null;
        }
        const subject = state.nodesById.get(graphEdge.subject_entity_id);
        const object = state.nodesById.get(graphEdge.object_entity_id);
        if (!subject || !object) return null;
        const adjacentId = adjacentEntityId(graphEdge, terminal);
        return {
          edge: graphEdge,
          subject,
          object,
          adjacentEntityId: adjacentId,
          canFollow: Boolean(
            adjacentId
            && !state.path.edgeIds.includes(edgeId)
            && !state.path.entityIds.includes(adjacentId)
            && state.path.edgeIds.length < 3
          ),
        };
      }).filter(Boolean),
    })).filter((group) => group.entity && group.edges.length > 0);
    return renderRelationshipList(relationshipList, groups, {
      onInspect: inspectFromList,
      onFollow: followExactEdge,
      listen: (element, eventName, listener) => listenTransient(
        renderedListeners,
        element,
        eventName,
        listener,
      ),
    });
  }

  function backtrackTo(entityId) {
    try {
      invalidateSelection();
      state = backtrackPath(state, entityId);
      render();
    } catch {
      showControlledError("目前路徑無法回退到該節點。");
    }
  }

  function renderBreadcrumb() {
    breadcrumb.replaceChildren();
    const terminalEntityId = state.path.entityIds.at(-1) || null;
    for (const entityId of state.path.entityIds) {
      const entity = state.nodesById.get(entityId);
      if (!entity) continue;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "breadcrumb-entity";
      button.textContent = entity.canonical_label;
      button.dataset.entityId = entityId;
      if (entityId === terminalEntityId) button.setAttribute("aria-current", "page");
      listenTransient(renderedListeners, button, "click", () => backtrackTo(entityId));
      const item = document.createElement("li");
      item.append(button);
      breadcrumb.append(item);
    }
    pathStatus.textContent = `${state.path.edgeIds.length} / 3`;
    backButton.disabled = state.path.entityIds.length <= 1;
    clearButton.disabled = state.path.entityIds.length === 0;
    const terminal = state.path.entityIds.at(-1) || null;
    expandButton.disabled = terminal === null || !canExpandTerminal(state, terminal);
    expandButton.textContent = state.path.edgeIds.length >= 3
      ? "已達三段關係上限"
      : "展開路徑終點";
  }

  function render() {
    clearTransientListeners(renderedListeners);
    syncPaginationControls();
    canvas.render(state);
    renderInspector();
    const relationshipItems = renderRelationships();
    renderBreadcrumb();
    explanationPanel.sync();
    return relationshipItems;
  }

  function recordRelatedGroups(groups, nextRelatedState, replace) {
    if (replace) relatedGroups = [];
    const existingEdgeIds = new Set(relatedGroups.flatMap((group) => group.edgeIds));
    for (const group of groups) {
      const entityId = group.entity.entity_id;
      const edgeIds = group.edges.map((graphEdge) => graphEdge.edge_id)
        .filter((edgeId) => !existingEdgeIds.has(edgeId));
      for (const edgeId of edgeIds) existingEdgeIds.add(edgeId);
      if (
        edgeIds.length > 0
        && nextRelatedState.nodesById.has(entityId)
        && edgeIds.every((edgeId) => nextRelatedState.edgesById.has(edgeId))
      ) {
        relatedGroups.push({ entityId, edgeIds });
      }
    }
  }

  async function loadRelatedFilms({ cursor = null } = {}) {
    if (destroyed || !relatedState || !relatedEntityId) return;
    const requestState = relatedState;
    const requestEntityId = relatedEntityId;
    const requestContext = createNeighborhoodRequestContext(
      requestState,
      RELATED_NEIGHBORHOOD_PAGE_SIZE,
    );
    const generation = ++relatedGeneration;
    relatedStatus = "loading";
    renderInspector();
    focusOpenTabletInspector(lastInspectorRender?.relatedStatusTarget);
    try {
      const response = await api.getGraphNeighborhood(neighborhoodBody(requestContext, cursor));
      if (
        destroyed
        || generation !== relatedGeneration
        || requestEntityId !== relatedEntityId
      ) return;
      const nextRelatedState = mergeNeighborhood(requestState, response, {
        pageSize: RELATED_NEIGHBORHOOD_PAGE_SIZE,
        requestContext,
      });
      relatedState = nextRelatedState;
      relatedCursor = response.next_cursor;
      recordRelatedGroups(response.groups, nextRelatedState, cursor === null);
      relatedStatus = relatedGroups.length === 0 ? "empty" : "ready";
      renderInspector();
      const firstEntityId = response.groups[0]?.entity?.entity_id;
      const firstPageCard = firstEntityId
        ? lastInspectorRender?.relatedCardsByEntityId.get(firstEntityId)
        : null;
      if (firstPageCard) firstPageCard.focus();
      else focusOpenTabletInspector(lastInspectorRender?.relatedStatusTarget);
    } catch (error) {
      if (destroyed || generation !== relatedGeneration) return;
      if (error?.status === 401) {
        onUnauthorized();
        return;
      }
      relatedStatus = "error";
      renderInspector();
      focusOpenTabletInspector(
        lastInspectorRender?.relatedRetryButton ?? lastInspectorRender?.relatedStatusTarget,
      );
    }
  }

  async function runRecommendations(draft) {
    const anchor = selectedEntity();
    if (
      destroyed
      || anchor?.entity_type !== "movie"
      || anchor.entity_id !== recommendationEntityId
      || typeof api.getGraphRecommendations !== "function"
    ) return;
    const arraysAreUnique = (values) => Array.isArray(values)
      && new Set(values).size === values.length;
    if (
      !isPlainObject(draft)
      || !arraysAreUnique(draft.requiredEntityIds)
      || draft.requiredEntityIds.length > 8
      || !arraysAreUnique(draft.dataTiers)
      || draft.dataTiers.some((tier) => !["S", "A", "B"].includes(tier))
      || !arraysAreUnique(draft.excludedMovieEntityIds)
      || draft.excludedMovieEntityIds.length > 32
      || typeof draft.preference !== "string"
      || Array.from(draft.preference).length > 500
      || ![draft.releaseYearMin, draft.releaseYearMax].every(
        (year) => year === null || (Number.isInteger(year) && year >= 1888 && year <= 2100),
      )
      || (
        draft.releaseYearMin !== null
        && draft.releaseYearMax !== null
        && draft.releaseYearMin > draft.releaseYearMax
      )
    ) {
      recommendationStatus = "error";
      renderInspector();
      focusOpenTabletInspector(lastInspectorRender?.recommendationStatusTarget);
      return;
    }
    const capturedAnchorId = anchor.entity_id;
    const capturedPath = state.path.entityIds[0] === capturedAnchorId
      ? {
        entity_ids: [...state.path.entityIds],
        edge_ids: [...state.path.edgeIds],
      }
      : null;
    const capturedPathFingerprint = JSON.stringify(capturedPath);
    const exclusions = new Set(draft.excludedMovieEntityIds);
    const forbiddenMovieIds = new Set([capturedAnchorId, ...exclusions]);
    for (const entityId of capturedPath?.entity_ids ?? []) {
      if (state.nodesById.get(entityId)?.entity_type === "movie") {
        forbiddenMovieIds.add(entityId);
      }
    }
    const body = {
      anchor_entity_id: capturedAnchorId,
      path: capturedPath,
      required_entity_ids: [...draft.requiredEntityIds],
      release_year_min: draft.releaseYearMin,
      release_year_max: draft.releaseYearMax,
      data_tiers: [...draft.dataTiers],
      preference: draft.preference,
      limit: 8,
      excluded_movie_entity_ids: [...exclusions],
    };
    const requestFingerprint = JSON.stringify(body);
    const recommendationContextFingerprint = () => JSON.stringify({
      path: state.path.entityIds[0] === capturedAnchorId
        ? {
          entity_ids: [...state.path.entityIds],
          edge_ids: [...state.path.edgeIds],
        }
        : null,
      predicate_filters: [...state.predicateFilters].sort(),
      loaded_movie_entity_ids: [...state.nodesById.values()]
        .filter((entity) => entity.entity_type === "movie")
        .map((entity) => entity.entity_id)
        .sort(),
    });
    const capturedContextFingerprint = recommendationContextFingerprint();
    const generation = ++recommendationGeneration;
    recommendationRequestFingerprint = requestFingerprint;
    recommendationDraft = Object.freeze({
      requiredEntityIds: Object.freeze([...draft.requiredEntityIds]),
      releaseYearMin: draft.releaseYearMin,
      releaseYearMax: draft.releaseYearMax,
      dataTiers: Object.freeze([...draft.dataTiers]),
      preference: draft.preference,
      excludedMovieEntityIds: Object.freeze([...draft.excludedMovieEntityIds]),
    });
    recommendationStatus = "loading";
    renderInspector();
    focusOpenTabletInspector(lastInspectorRender?.recommendationStatusTarget);
    try {
      const response = await api.getGraphRecommendations(body);
      if (
        destroyed
        || generation !== recommendationGeneration
        || recommendationEntityId !== capturedAnchorId
        || recommendationRequestFingerprint !== requestFingerprint
      ) return;
      const currentPath = state.path.entityIds[0] === capturedAnchorId
        ? {
          entity_ids: [...state.path.entityIds],
          edge_ids: [...state.path.edgeIds],
        }
        : null;
      if (
        JSON.stringify(currentPath) !== capturedPathFingerprint
        || recommendationContextFingerprint() !== capturedContextFingerprint
      ) {
        recommendationItems = [];
        recommendationStatus = "idle";
        recommendationDraft = null;
        recommendationRequestFingerprint = null;
        renderInspector();
        focusOpenTabletInspector(lastInspectorRender?.recommendationSubmitButton);
        return;
      }
      recommendationItems = validateRecommendationResponse(
        response,
        binding,
        capturedAnchorId,
        forbiddenMovieIds,
      );
      recommendationStatus = recommendationItems.length === 0 ? "empty" : "ready";
      renderInspector();
      focusOpenTabletInspector(
        recommendationStatus === "ready"
          ? lastInspectorRender?.recommendationCards[0]
          : lastInspectorRender?.recommendationStatusTarget,
      );
    } catch (error) {
      if (destroyed || generation !== recommendationGeneration) return;
      const currentPath = state.path.entityIds[0] === capturedAnchorId
        ? {
          entity_ids: [...state.path.entityIds],
          edge_ids: [...state.path.edgeIds],
        }
        : null;
      if (
        recommendationEntityId !== capturedAnchorId
        || JSON.stringify(currentPath) !== capturedPathFingerprint
        || recommendationRequestFingerprint !== requestFingerprint
        || recommendationContextFingerprint() !== capturedContextFingerprint
      ) {
        if (
          recommendationEntityId === capturedAnchorId
          && recommendationRequestFingerprint === requestFingerprint
        ) {
          recommendationItems = [];
          recommendationStatus = "idle";
          recommendationDraft = null;
          recommendationRequestFingerprint = null;
          renderInspector();
          focusOpenTabletInspector(lastInspectorRender?.recommendationSubmitButton);
        }
        return;
      }
      if (error?.status === 401) {
        onUnauthorized();
        return;
      }
      recommendationItems = [];
      recommendationStatus = "error";
      renderInspector();
      focusOpenTabletInspector(lastInspectorRender?.recommendationStatusTarget);
    }
  }

  function neighborhoodBody(context, cursor) {
    return {
      origin_entity_id: context.path.entityIds[0],
      expanded_entity_id: context.terminalEntityId,
      path: {
        entity_ids: [...context.path.entityIds],
        edge_ids: [...context.path.edgeIds],
      },
      predicates: [...context.predicates],
      page_size: context.pageSize,
      cursor,
    };
  }

  async function expandNeighborhood({ cursor = null, focus = true } = {}) {
    if (destroyed || state.path.entityIds.length === 0) return;
    const terminal = state.path.entityIds.at(-1);
    if (!canExpandTerminal(state, terminal)) return;
    const requestContext = createNeighborhoodRequestContext(state, NEIGHBORHOOD_PAGE_SIZE);
    const generation = ++neighborhoodGeneration;
    expandButton.disabled = true;
    neighborhoodMore.disabled = true;
    appError.textContent = "";
    try {
      const response = await api.getGraphNeighborhood(
        neighborhoodBody(requestContext, cursor),
      );
      if (destroyed || generation !== neighborhoodGeneration) return;
      const nextState = mergeNeighborhood(state, response, {
        pageSize: NEIGHBORHOOD_PAGE_SIZE,
        requestContext,
      });
      clearReturnedPathResults();
      state = nextState;
      recordRelationshipGroups(response.groups);
      neighborhoodCursor = response.next_cursor;
      showVerifiedRelease();
      const relationshipItems = render();
      if (focus) {
        const pageEdgeIds = response.groups.flatMap(
          (group) => group.edges.map((edge) => edge.edge_id),
        );
        const firstPageItem = pageEdgeIds
          .map((edgeId) => relationshipItems.get(edgeId))
          .find(Boolean);
        firstPageItem?.focus();
      }
    } catch (error) {
      if (!destroyed && generation === neighborhoodGeneration) handleError(error);
    } finally {
      if (!destroyed && generation === neighborhoodGeneration) {
        const currentTerminal = state.path.entityIds.at(-1) || null;
        expandButton.disabled = currentTerminal === null
          || !canExpandTerminal(state, currentTerminal);
        neighborhoodMore.disabled = false;
      }
    }
  }

  function renderCandidates() {
    clearTransientListeners(candidateListeners);
    searchResults.replaceChildren();
    const allSearchItems = [...candidateSearchItems.values()];
    for (const [entityId, candidateState] of candidateStates) {
      const entity = candidateState.nodesById.get(entityId);
      const searchItem = candidateSearchItems.get(entityId);
      const presentation = candidatePresentation(searchItem, allSearchItems);
      const item = document.createElement("li");
      item.className = "search-candidate";
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.entityId = entityId;
      if (presentation.ambiguous) {
        button.textContent = presentation.visibleText;
        button.setAttribute("aria-label", presentation.accessibleName);
      } else {
        button.textContent = entity.canonical_label;
        const type = document.createElement("span");
        type.textContent = presentation.typeLabel;
        button.append(type);
      }
      listenTransient(
        candidateListeners,
        button,
        "click",
        async () => selectCandidate(entityId),
      );
      item.append(button);
      searchResults.append(item);
    }
  }

  function validateSearchResponse(response, append) {
    const searchItems = validateEndpointSearchResponse(response, binding);
    const nextCandidateStates = append ? new Map(candidateStates) : new Map();
    const nextSearchItems = append ? new Map(candidateSearchItems) : new Map();
    for (const searchItem of searchItems) {
      const candidateState = startPathFromEntity(createGraphState(binding), searchItem.entity);
      const entityId = searchItem.entity.entity_id;
      const existing = nextCandidateStates.get(entityId);
      if (existing) {
        mergeEntityDetail(existing, {
          projection_id: binding.projectionId,
          projection_digest: binding.projectionDigest,
          rag_release_id: binding.ragReleaseId,
          entity: searchItem.entity,
        });
      } else {
        nextCandidateStates.set(entityId, candidateState);
      }
      nextSearchItems.set(entityId, searchItem);
    }
    candidateStates.clear();
    for (const [entityId, candidateState] of nextCandidateStates) {
      candidateStates.set(entityId, candidateState);
    }
    candidateSearchItems.clear();
    for (const [entityId, searchItem] of nextSearchItems) {
      candidateSearchItems.set(entityId, searchItem);
    }
  }

  async function runSearch({ append = false } = {}) {
    if (destroyed) return;
    const query = append ? searchCriteria?.query : searchInput.value.trim();
    if (!query) {
      searchStatus.textContent = "請先輸入電影、人物或類型。";
      searchInput.focus();
      return;
    }
    if (!append) {
      invalidateSelection();
      clearCandidateUi();
      searchCriteria = { query, entityTypes: [...ENTITY_TYPES], limit: SEARCH_LIMIT };
      searchFingerprint = exactSearchFingerprint(query);
      searchCursor = null;
      syncPaginationControls();
    }
    if (!searchCriteria || searchFingerprint !== exactSearchFingerprint(searchCriteria.query)) {
      showControlledError();
      return;
    }
    const cursor = append ? searchCursor : null;
    if (append && cursor === null) return;
    const generation = ++searchGeneration;
    searchMore.disabled = true;
    searchStatus.textContent = "正在搜尋受控圖譜…";
    appError.textContent = "";
    try {
      const response = await api.searchGraph({ ...searchCriteria, cursor });
      if (destroyed || generation !== searchGeneration) return;
      validateSearchResponse(response, append);
      searchCursor = response.next_cursor;
      showVerifiedRelease();
      renderCandidates();
      syncPaginationControls();
      searchStatus.textContent = candidateStates.size === 0
        ? "這個 Release 沒有相符實體。"
        : `找到 ${candidateStates.size} 個候選，請明確選擇。`;
    } catch (error) {
      if (!destroyed && generation === searchGeneration) {
        searchStatus.textContent = "搜尋暫時無法完成，請稍後再試。";
        handleError(error);
      }
    } finally {
      if (!destroyed && generation === searchGeneration) searchMore.disabled = false;
    }
  }

  async function selectCandidate(entityId) {
    const candidateState = candidateStates.get(entityId);
    if (!candidateState || destroyed) return;
    invalidateSelection();
    const generation = selectionGeneration;
    state = startPathFromEntity(state, candidateState.nodesById.get(entityId));
    clearRelationshipOrder();
    appError.textContent = "";
    neighborhoodCursor = null;
    render();
    try {
      const response = await api.getGraphEntity(entityId);
      if (destroyed || generation !== selectionGeneration) return;
      assertResponseBinding(response, binding);
      if (response.entity?.entity_id !== entityId) {
        throw new TypeError("Graph entity detail does not match the selected candidate.");
      }
      const nextState = mergeEntityDetail(state, response);
      clearReturnedPathResults();
      state = nextState;
      showVerifiedRelease();
      render();
      await expandNeighborhood({ cursor: null, focus: true });
      openInspectorSheet();
    } catch (error) {
      if (!destroyed && generation === selectionGeneration) handleError(error);
    }
  }

  listen(searchForm, "submit", async (event) => {
    event.preventDefault();
    await runSearch();
  });
  listen(searchMore, "click", async () => runSearch({ append: true }));
  listen(neighborhoodMore, "click", async () => {
    if (neighborhoodCursor !== null) {
      await expandNeighborhood({ cursor: neighborhoodCursor, focus: true });
    }
  });
  listen(pathStartSearch, "click", async () => searchPathEndpoint("start"));
  listen(pathEndSearch, "click", async () => searchPathEndpoint("end"));
  listen(pathStartInput, "input", () => invalidatePathEndpoint("start"));
  listen(pathEndInput, "input", () => invalidatePathEndpoint("end"));
  listen(pathFindButton, "click", async () => findReturnedPaths());
  listen(inspectorOpenButton, "click", openInspectorSheet);
  listen(inspectorCloseButton, "click", () => closeInspectorSheet());
  listen(inspectorSheet, "keydown", (event) => {
    if (!inspectorSheetOpen || !isTablet()) return;
    if (event.key === "Escape") {
      event.preventDefault();
      closeInspectorSheet();
      return;
    }
    if (event.key !== "Tab") return;
    const focusables = inspectorFocusables();
    if (focusables.length === 0) return;
    const currentIndex = focusables.indexOf(document.activeElement);
    const nextIndex = event.shiftKey
      ? (currentIndex <= 0 ? focusables.length - 1 : currentIndex - 1)
      : (currentIndex < 0 || currentIndex === focusables.length - 1 ? 0 : currentIndex + 1);
    event.preventDefault();
    focusables[nextIndex].focus();
  });
  listen(expandButton, "click", async () => expandNeighborhood({ cursor: null, focus: true }));
  listen(backButton, "click", () => {
    if (state.path.entityIds.length > 1) {
      backtrackTo(state.path.entityIds.at(-2));
    }
  });
  listen(clearButton, "click", () => {
    invalidateSelection();
    state = clearPath(state);
    clearRelationshipOrder();
    closeInspectorSheet({ restoreFocus: false });
    render();
  });
  listen(fitButton, "click", () => canvas.fit());
  listen(resetButton, "click", () => canvas.reset());
  for (const input of filterInputs) {
    listen(input, "change", () => {
      const predicates = filterInputs
        .filter((candidate) => candidate.checked)
        .map((candidate) => candidate.dataset.predicateFilter);
      try {
        invalidateSelection();
        state = setPredicateFilters(state, predicates);
        render();
      } catch {
        input.checked = true;
        showControlledError("至少保留一種關係篩選。");
      }
    });
  }

  clearSearchUi();
  resetPathFinder();
  resetPredicateControls();
  showVerifiedRelease();
  relationshipList.removeAttribute("aria-hidden");
  relationshipList.hidden = false;
  neighborhoodMore.hidden = true;
  appError.textContent = "";
  render();
  searchInput.focus();

  return Object.freeze({
    focus() {
      if (!destroyed) searchInput.focus();
    },
    reset() {
      if (destroyed) return;
      invalidateSelection();
      state = createGraphState(binding);
      clearRelationshipOrder();
      resetRelatedSurface();
      resetRecommendationSurface();
      resetPathFinder();
      clearSearchUi();
      resetPredicateControls();
      appError.textContent = "";
      closeInspectorSheet({ restoreFocus: false });
      render();
    },
    destroy() {
      if (destroyed) return;
      destroyed = true;
      searchGeneration += 1;
      selectionGeneration += 1;
      neighborhoodGeneration += 1;
      relatedGeneration += 1;
      recommendationGeneration += 1;
      pathGeneration += 1;
      for (const [element, eventName, listener] of listeners) {
        element.removeEventListener(eventName, listener);
      }
      listeners.length = 0;
      closeInspectorSheet({ restoreFocus: false });
      for (const [mediaQuery, mode, listener] of mediaListeners) {
        if (mode === "modern") mediaQuery.removeEventListener("change", listener);
        else mediaQuery.removeListener(listener);
      }
      mediaListeners.length = 0;
      clearSearchUi();
      clearTransientListeners(pathStartListeners);
      clearTransientListeners(pathEndListeners);
      clearTransientListeners(pathResultListeners);
      clearRenderedGraphUi();
      appError.textContent = "";
      releaseStatus.textContent = "";
      explanationPanel.destroy();
      canvas.destroy();
    },
  });
}
