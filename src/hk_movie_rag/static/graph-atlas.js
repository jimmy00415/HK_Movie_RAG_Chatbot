"use strict";

import { createGraphCanvas } from "./graph-canvas.js";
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
} from "./graph-state.js";

const SHA256_PATTERN = /^[0-9a-f]{64}$/;
const ENTITY_TYPES = Object.freeze(["movie", "person", "genre"]);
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

function exactSearchFingerprint(query) {
  return JSON.stringify({ query, entityTypes: ENTITY_TYPES, limit: SEARCH_LIMIT });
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
  const breadcrumb = root.querySelector("#atlas-breadcrumb");
  const backButton = root.querySelector("#atlas-back");
  const clearButton = root.querySelector("#atlas-clear");
  const pathStatus = root.querySelector("#atlas-path-status");
  const fitButton = root.querySelector("#atlas-fit");
  const resetButton = root.querySelector("#atlas-reset");
  const expandButton = root.querySelector("#atlas-expand");
  const neighborhoodMore = root.querySelector("#atlas-neighborhood-more");
  const filterInputs = [...root.querySelectorAll("[data-predicate-filter]")];
  const listeners = [];
  const renderedListeners = [];
  const candidateListeners = [];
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

  function clearCandidateUi() {
    clearTransientListeners(candidateListeners);
    candidateStates.clear();
    searchResults.replaceChildren();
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

  function invalidateSelection() {
    searchGeneration += 1;
    selectionGeneration += 1;
    neighborhoodGeneration += 1;
    neighborhoodCursor = null;
    if (searchStatus.textContent === "正在搜尋受控圖譜…") {
      searchStatus.textContent = "";
    }
    searchMore.disabled = false;
    neighborhoodMore.disabled = false;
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
        state = inspectEntity(state, entityId);
        render();
      } catch {
        showControlledError();
      }
    },
  });
  const reducedMotion = document.defaultView?.matchMedia?.("(prefers-reduced-motion: reduce)")
    ?.matches === true;
  canvas.setReducedMotion(reducedMotion);

  function selectedEntity() {
    return state.selectedEntityId ? state.nodesById.get(state.selectedEntityId) : null;
  }

  function renderInspector() {
    inspector.replaceChildren();
    const entity = selectedEntity();
    if (!entity) return;
    const heading = document.createElement("h2");
    heading.textContent = entity.canonical_label;
    const entityType = paragraph(
      document,
      ENTITY_TYPE_LABELS[entity.entity_type] || entity.entity_type,
      "atlas-entity-type",
    );
    inspector.append(heading, entityType);
    if (entity.identity_caveat) {
      inspector.append(paragraph(document, entity.identity_caveat, "atlas-identity-caveat"));
    }
    if (entity.entity_type === "movie" && entity.movie_payload) {
      const facts = document.createElement("dl");
      const rows = [
        ["上映", entity.movie_payload.release_date],
        ["導演", entity.movie_payload.director],
        ["編劇", entity.movie_payload.screenwriter],
        ["演員", entity.movie_payload.cast],
        ["類型", entity.movie_payload.genre],
      ];
      for (const [label, value] of rows) {
        if (!value) continue;
        const row = document.createElement("div");
        const term = document.createElement("dt");
        term.textContent = label;
        const description = document.createElement("dd");
        description.textContent = value;
        row.append(term, description);
        facts.append(row);
      }
      inspector.append(facts);
    }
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
      render();
    } catch {
      showControlledError("這段關係不能加入目前路徑。");
    }
  }

  function inspectFromList(entityId) {
    if (destroyed) return;
    try {
      state = inspectEntity(state, entityId);
      render();
    } catch {
      showControlledError();
    }
  }

  function renderRelationships() {
    const itemsByEdgeId = new Map();
    relationshipList.replaceChildren();
    relationshipList.tabIndex = -1;
    const terminal = state.path.entityIds.at(-1) || null;
    const committedEdges = new Set(state.path.edgeIds);
    const visibleEdges = [...state.edgesById.values()]
      .filter(
        (edge) => state.predicateFilters.has(edge.predicate) || committedEdges.has(edge.edge_id),
      )
      .sort((left, right) => left.edge_id.localeCompare(right.edge_id));
    if (visibleEdges.length === 0) {
      relationshipList.append(paragraph(document, "尚未載入關係。", "atlas-empty-state"));
      return itemsByEdgeId;
    }
    for (const edge of visibleEdges) {
      const subject = state.nodesById.get(edge.subject_entity_id);
      const object = state.nodesById.get(edge.object_entity_id);
      if (!subject || !object) continue;
      const group = document.createElement("article");
      group.className = "relationship-item";
      group.dataset.edgeId = edge.edge_id;
      group.tabIndex = -1;
      itemsByEdgeId.set(edge.edge_id, group);
      const title = document.createElement("h3");
      title.textContent = `${subject.canonical_label} · ${PREDICATE_LABELS[edge.predicate]} · ${object.canonical_label}`;
      group.append(title);
      for (const entity of [subject, object]) {
        const inspectButton = document.createElement("button");
        inspectButton.type = "button";
        inspectButton.className = "relationship-inspect";
        inspectButton.textContent = `查看 ${entity.canonical_label}`;
        inspectButton.dataset.inspectEntityId = entity.entity_id;
        listenTransient(
          renderedListeners,
          inspectButton,
          "click",
          () => inspectFromList(entity.entity_id),
        );
        group.append(inspectButton);
      }
      const adjacentId = adjacentEntityId(edge, terminal);
      if (
        adjacentId
        && !state.path.edgeIds.includes(edge.edge_id)
        && !state.path.entityIds.includes(adjacentId)
        && state.path.edgeIds.length < 3
      ) {
        const followButton = document.createElement("button");
        followButton.type = "button";
        followButton.className = "relationship-follow";
        followButton.textContent = "跟隨這段關係";
        followButton.dataset.edgeId = edge.edge_id;
        followButton.dataset.adjacentEntityId = adjacentId;
        listenTransient(
          renderedListeners,
          followButton,
          "click",
          () => followExactEdge(edge.edge_id, adjacentId),
        );
        group.append(followButton);
      }
      relationshipList.append(group);
    }
    return itemsByEdgeId;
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
    for (const entityId of state.path.entityIds) {
      const entity = state.nodesById.get(entityId);
      if (!entity) continue;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "breadcrumb-entity";
      button.textContent = entity.canonical_label;
      button.dataset.entityId = entityId;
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
  }

  function render() {
    clearTransientListeners(renderedListeners);
    syncPaginationControls();
    canvas.render(state);
    renderInspector();
    const relationshipItems = renderRelationships();
    renderBreadcrumb();
    return relationshipItems;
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
      state = mergeNeighborhood(state, response, {
        pageSize: NEIGHBORHOOD_PAGE_SIZE,
        requestContext,
      });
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
    for (const [entityId, candidateState] of candidateStates) {
      const entity = candidateState.nodesById.get(entityId);
      const item = document.createElement("li");
      item.className = "search-candidate";
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.entityId = entityId;
      button.textContent = entity.canonical_label;
      const type = document.createElement("span");
      type.textContent = ENTITY_TYPE_LABELS[entity.entity_type] || entity.entity_type;
      button.append(type);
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
    assertResponseBinding(response, binding);
    if (
      !Array.isArray(response.items)
      || typeof response.has_more !== "boolean"
      || (response.next_cursor !== null && typeof response.next_cursor !== "string")
      || response.has_more !== (response.next_cursor !== null)
    ) {
      throw new TypeError("Graph search response pagination is invalid.");
    }
    const nextCandidateStates = append ? new Map(candidateStates) : new Map();
    for (const item of response.items) {
      const candidateState = startPathFromEntity(createGraphState(binding), item.entity);
      const entityId = item.entity.entity_id;
      const existing = nextCandidateStates.get(entityId);
      if (existing) {
        mergeEntityDetail(existing, {
          projection_id: binding.projectionId,
          projection_digest: binding.projectionDigest,
          rag_release_id: binding.ragReleaseId,
          entity: item.entity,
        });
      } else {
        nextCandidateStates.set(entityId, candidateState);
      }
    }
    candidateStates.clear();
    for (const [entityId, candidateState] of nextCandidateStates) {
      candidateStates.set(entityId, candidateState);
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
      state = mergeEntityDetail(state, response);
      showVerifiedRelease();
      render();
      await expandNeighborhood({ cursor: null, focus: true });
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
  listen(expandButton, "click", async () => expandNeighborhood({ cursor: null, focus: true }));
  listen(backButton, "click", () => {
    if (state.path.entityIds.length > 1) {
      backtrackTo(state.path.entityIds.at(-2));
    }
  });
  listen(clearButton, "click", () => {
    invalidateSelection();
    state = clearPath(state);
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
      clearSearchUi();
      resetPredicateControls();
      appError.textContent = "";
      render();
    },
    destroy() {
      if (destroyed) return;
      destroyed = true;
      searchGeneration += 1;
      selectionGeneration += 1;
      neighborhoodGeneration += 1;
      for (const [element, eventName, listener] of listeners) {
        element.removeEventListener(eventName, listener);
      }
      listeners.length = 0;
      clearSearchUi();
      clearRenderedGraphUi();
      appError.textContent = "";
      releaseStatus.textContent = "";
      canvas.destroy();
    },
  });
}
