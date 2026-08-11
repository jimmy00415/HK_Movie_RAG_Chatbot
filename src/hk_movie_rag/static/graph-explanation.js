"use strict";

const SHA256_PATTERN = /^[0-9a-f]{64}$/;
const MOVIE_ENTITY_PATTERN = /^movie:([A-Za-z0-9._~-]+)$/;
const PERSON_ENTITY_PATTERN = /^person-name:[0-9a-f]{64}$/;
const GENRE_ENTITY_PATTERN = /^genre:(?:[A-Za-z0-9._~-]|%[0-9A-F]{2})+$/;
const BARE_MOVIE_PATTERN = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/;
const PATH_SEPARATOR_PATTERN = /[\/\\\uFF0F\uFF3C\u2215\u2044\u29F5]/u;
const UNSAFE_FILENAME_PATTERN = /[\/\\\u0000-\u001F\u007F]/u;
const PERSON_CAVEAT =
  "Matched by exact governed credit name within this Release; same-name people may be combined.";
const CONTROLLED_ERROR =
  "關係解釋暫時無法驗證；請保留目前路徑後重試。";
const RESPONSE_KEYS = Object.freeze([
  "answer_markdown",
  "citation_ids",
  "citations",
  "path_edge_ids",
  "path_entity_ids",
  "projection_digest",
  "projection_id",
  "rag_release_id",
]);
const GRAPH_CITATION_KEYS = Object.freeze([
  "citation_id",
  "edge_id",
  "object_entity_id",
  "object_label",
  "predicate",
  "source_field",
  "source_kind",
  "source_movie_id",
  "source_value_sha256",
  "subject_entity_id",
  "subject_label",
]);
const PASSAGE_CITATION_KEYS = Object.freeze([
  "citation_id",
  "movie_id",
  "page_number",
  "source_filename",
  "source_kind",
]);
const EDGE_CONTRACTS = Object.freeze({
  ACTED_IN: Object.freeze({ sourceField: "cast", subjectKind: "person", objectKind: "movie" }),
  DIRECTED_BY: Object.freeze({ sourceField: "director", subjectKind: "movie", objectKind: "person" }),
  HAS_GENRE: Object.freeze({ sourceField: "genre", subjectKind: "movie", objectKind: "genre" }),
  WRITTEN_BY: Object.freeze({ sourceField: "screenwriter", subjectKind: "movie", objectKind: "person" }),
});

function fail() {
  throw new TypeError("Graph explanation response is invalid.");
}

function isPlainObject(value) {
  if (value === null || typeof value !== "object" || Array.isArray(value)) return false;
  const prototype = Object.getPrototypeOf(value);
  return prototype === Object.prototype || prototype === null;
}

function assertJsonSafe(value, ancestors = new Set()) {
  if (value === null || typeof value === "string" || typeof value === "boolean") return;
  if (typeof value === "number") {
    if (!Number.isFinite(value)) fail();
    return;
  }
  if (typeof value !== "object" || (!Array.isArray(value) && !isPlainObject(value))) fail();
  if (ancestors.has(value)) fail();
  ancestors.add(value);
  for (const nested of Array.isArray(value) ? value : Object.values(value)) {
    assertJsonSafe(nested, ancestors);
  }
  ancestors.delete(value);
}

function hasExactKeys(value, keys) {
  if (!isPlainObject(value)) return false;
  const actual = Object.keys(value).sort();
  return actual.length === keys.length && actual.every((key, index) => key === keys[index]);
}

function entityKind(entityId) {
  if (typeof entityId !== "string" || entityId.length === 0 || entityId.length > 256) fail();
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
        && !PATH_SEPARATOR_PATTERN.test(normalized)
        && encoded === suffix
      ) return "genre";
    } catch {
      fail();
    }
  }
  fail();
}

function exactStringArray(value, { min, max, validator }) {
  if (!Array.isArray(value) || value.length < min || value.length > max) fail();
  const result = value.map((item) => {
    if (typeof item !== "string" || !validator(item)) fail();
    return item;
  });
  if (new Set(result).size !== result.length) fail();
  return Object.freeze(result);
}

function snapshotSelectedPath(getSelectedPath) {
  const raw = getSelectedPath();
  if (!isPlainObject(raw)) fail();
  const projectionId = raw.projectionId;
  const projectionDigest = raw.projectionDigest;
  const ragReleaseId = raw.ragReleaseId;
  if (
    typeof projectionId !== "string"
    || projectionId.length === 0
    || typeof projectionDigest !== "string"
    || !SHA256_PATTERN.test(projectionDigest)
    || typeof ragReleaseId !== "string"
    || ragReleaseId.length === 0
  ) fail();
  const entityIds = exactStringArray(raw.entityIds, {
    min: 2,
    max: 4,
    validator(value) {
      try {
        entityKind(value);
        return true;
      } catch {
        return false;
      }
    },
  });
  const edgeIds = exactStringArray(raw.edgeIds, {
    min: 1,
    max: 3,
    validator: (value) => SHA256_PATTERN.test(value),
  });
  if (edgeIds.length !== entityIds.length - 1) fail();
  return Object.freeze({ projectionId, projectionDigest, ragReleaseId, entityIds, edgeIds });
}

function pathFingerprint(path) {
  return JSON.stringify([
    path.projectionId,
    path.projectionDigest,
    path.ragReleaseId,
    path.entityIds,
    path.edgeIds,
  ]);
}

function validateGraphCitation(citation, path, edgeIndex) {
  if (!hasExactKeys(citation, GRAPH_CITATION_KEYS)) fail();
  const contract = EDGE_CONTRACTS[citation.predicate];
  if (
    !contract
    || citation.source_kind !== "graph_edge"
    || citation.edge_id !== path.edgeIds[edgeIndex]
    || citation.citation_id !== `graph:${citation.edge_id}`
    || !SHA256_PATTERN.test(citation.edge_id)
    || !SHA256_PATTERN.test(citation.source_value_sha256)
    || citation.source_field !== contract.sourceField
    || typeof citation.subject_label !== "string"
    || citation.subject_label.length < 1
    || citation.subject_label.length > 256
    || typeof citation.object_label !== "string"
    || citation.object_label.length < 1
    || citation.object_label.length > 256
    || !BARE_MOVIE_PATTERN.test(citation.source_movie_id)
  ) fail();
  const subjectKind = entityKind(citation.subject_entity_id);
  const objectKind = entityKind(citation.object_entity_id);
  if (subjectKind !== contract.subjectKind || objectKind !== contract.objectKind) fail();
  const expectedEndpoints = new Set([path.entityIds[edgeIndex], path.entityIds[edgeIndex + 1]]);
  if (
    expectedEndpoints.size !== 2
    || !expectedEndpoints.has(citation.subject_entity_id)
    || !expectedEndpoints.has(citation.object_entity_id)
  ) fail();
  const movieEntityId = subjectKind === "movie"
    ? citation.subject_entity_id
    : citation.object_entity_id;
  if (citation.source_movie_id !== movieEntityId.slice("movie:".length)) fail();
  return Object.freeze({ ...citation });
}

function validatePassageCitation(citation, path) {
  if (!hasExactKeys(citation, PASSAGE_CITATION_KEYS)) fail();
  if (
    typeof citation.citation_id !== "string"
    || citation.citation_id.length < 1
    || citation.citation_id.length > 512
    || !BARE_MOVIE_PATTERN.test(citation.movie_id)
    || !path.entityIds.includes(`movie:${citation.movie_id}`)
  ) fail();
  if (citation.source_kind === "pdf_page") {
    if (
      !Number.isInteger(citation.page_number)
      || citation.page_number < 1
      || citation.page_number > 100_000
      || typeof citation.source_filename !== "string"
      || citation.source_filename.length < 1
      || citation.source_filename.length > 256
      || citation.source_filename === "."
      || citation.source_filename === ".."
      || UNSAFE_FILENAME_PATTERN.test(citation.source_filename)
    ) fail();
  } else if (
    citation.source_kind !== "movie_metadata"
    || citation.page_number !== null
    || citation.source_filename !== null
  ) fail();
  return Object.freeze({ ...citation });
}

function bracketMarkers(markdown) {
  const markers = [];
  for (const match of markdown.matchAll(/\[([^\[\]\r\n]+)\]/gu)) {
    markers.push(match[1]);
  }
  return markers;
}

function validateExplanationResponse(response, path) {
  assertJsonSafe(response);
  if (!hasExactKeys(response, RESPONSE_KEYS)) fail();
  if (
    response.projection_id !== path.projectionId
    || response.projection_digest !== path.projectionDigest
    || response.rag_release_id !== path.ragReleaseId
    || !Array.isArray(response.path_entity_ids)
    || !Array.isArray(response.path_edge_ids)
    || response.path_entity_ids.length !== path.entityIds.length
    || response.path_edge_ids.length !== path.edgeIds.length
    || !response.path_entity_ids.every((value, index) => value === path.entityIds[index])
    || !response.path_edge_ids.every((value, index) => value === path.edgeIds[index])
    || typeof response.answer_markdown !== "string"
    || response.answer_markdown.trim().length < 1
    || response.answer_markdown.length > 10_000
  ) fail();
  const citationIds = exactStringArray(response.citation_ids, {
    min: 1,
    max: 11,
    validator: (value) => value.length >= 1 && value.length <= 512,
  });
  if (!Array.isArray(response.citations) || response.citations.length !== citationIds.length) fail();
  const graphCitationIds = citationIds.filter((citationId) => citationId.startsWith("graph:"));
  const expectedGraphCitationIds = path.edgeIds.map((edgeId) => `graph:${edgeId}`);
  const markers = bracketMarkers(response.answer_markdown);
  if (
    graphCitationIds.length !== expectedGraphCitationIds.length
    || !graphCitationIds.every((citationId, index) => citationId === expectedGraphCitationIds[index])
    || markers.length !== citationIds.length
    || !markers.every((citationId, index) => citationId === citationIds[index])
  ) fail();
  const citations = response.citations.map((citation, index) => {
    if (!isPlainObject(citation) || citation.citation_id !== citationIds[index]) fail();
    if (
      citation.citation_id.startsWith("graph:")
      !== (citation.source_kind === "graph_edge")
    ) fail();
    if (citation.source_kind === "graph_edge") {
      const edgeIndex = path.edgeIds.indexOf(citation.edge_id);
      if (edgeIndex < 0) fail();
      return validateGraphCitation(citation, path, edgeIndex);
    }
    return validatePassageCitation(citation, path);
  });
  return Object.freeze({
    answerMarkdown: response.answer_markdown.trim(),
    citationIds,
    citations: Object.freeze(citations),
  });
}

function textSpan(document, text) {
  const span = document.createElement("span");
  span.textContent = text;
  return span;
}

function appendInline(document, container, text, citationTargets) {
  const tokenPattern = /(\*\*[^*\r\n]+\*\*|`[^`\r\n]+`|\*[^*\r\n]+\*|\[[^\[\]\r\n]{1,512}\])/gu;
  let cursor = 0;
  for (const match of text.matchAll(tokenPattern)) {
    if (match.index > cursor) container.append(textSpan(document, text.slice(cursor, match.index)));
    const token = match[0];
    const markerId = token.startsWith("[") ? token.slice(1, -1) : null;
    const citationTarget = markerId === null ? null : citationTargets.get(markerId);
    if (citationTarget) {
      const link = document.createElement("a");
      link.className = citationTarget.graph ? "graph-citation-link" : "passage-citation-link";
      link.setAttribute("href", citationTarget.href);
      link.textContent = token;
      container.append(link);
    } else if (token.startsWith("**") && token.endsWith("**")) {
      const strong = document.createElement("strong");
      strong.textContent = token.slice(2, -2);
      container.append(strong);
    } else if (token.startsWith("`") && token.endsWith("`")) {
      const code = document.createElement("code");
      code.textContent = token.slice(1, -1);
      container.append(code);
    } else if (token.startsWith("*") && token.endsWith("*")) {
      const emphasis = document.createElement("em");
      emphasis.textContent = token.slice(1, -1);
      container.append(emphasis);
    } else {
      container.append(textSpan(document, token));
    }
    cursor = match.index + token.length;
  }
  if (cursor < text.length) container.append(textSpan(document, text.slice(cursor)));
}

function renderSafeMarkdown(document, container, markdown, citationTargets) {
  container.replaceChildren();
  const lines = markdown.split(/\r?\n/u);
  for (let index = 0; index < lines.length;) {
    const line = lines[index];
    if (!line.trim()) {
      index += 1;
      continue;
    }
    if (/^[-*]\s+/u.test(line)) {
      const list = document.createElement("ul");
      while (index < lines.length && /^[-*]\s+/u.test(lines[index])) {
        const item = document.createElement("li");
        appendInline(document, item, lines[index].replace(/^[-*]\s+/u, ""), citationTargets);
        list.append(item);
        index += 1;
      }
      container.append(list);
      continue;
    }
    const headingMatch = /^(#{1,3})\s+(.+)$/u.exec(line);
    if (headingMatch) {
      const heading = document.createElement(`h${Math.min(headingMatch[1].length + 2, 5)}`);
      appendInline(document, heading, headingMatch[2], citationTargets);
      container.append(heading);
    } else {
      const paragraph = document.createElement("p");
      appendInline(document, paragraph, line, citationTargets);
      container.append(paragraph);
    }
    index += 1;
  }
}

function renderCitationList(document, container, citations) {
  container.replaceChildren();
  const targets = new Map();
  citations.forEach((citation, index) => {
    const item = document.createElement("li");
    item.className = "graph-explanation-citation";
    item.dataset.citationId = citation.citation_id;
    item.id = `graph-explanation-citation-${index}`;
    const title = document.createElement("h4");
    title.textContent = citation.citation_id;
    item.append(title);
    if (citation.source_kind === "graph_edge") {
      item.append(textSpan(
        document,
        `${citation.subject_label} — ${citation.predicate} → ${citation.object_label}`,
      ));
      const source = document.createElement("p");
      source.textContent = `${citation.source_movie_id} · ${citation.source_field}`;
      item.append(source);
      if (
        entityKind(citation.subject_entity_id) === "person"
        || entityKind(citation.object_entity_id) === "person"
      ) {
        const caveat = document.createElement("p");
        caveat.className = "atlas-identity-caveat";
        caveat.textContent = PERSON_CAVEAT;
        item.append(caveat);
      }
      const evidenceLink = document.createElement("a");
      evidenceLink.setAttribute("href", `#relationship-evidence-${citation.edge_id}`);
      evidenceLink.textContent = "查看圖譜證據";
      item.append(evidenceLink);
      targets.set(citation.citation_id, {
        graph: true,
        href: `#relationship-evidence-${citation.edge_id}`,
      });
    } else {
      const source = document.createElement("p");
      source.textContent = citation.source_kind === "pdf_page"
        ? `${citation.movie_id} · 第 ${citation.page_number} 頁 · ${citation.source_filename}`
        : `${citation.movie_id} · 電影資料`;
      item.append(source);
      targets.set(citation.citation_id, {
        graph: false,
        href: `#${item.id}`,
      });
    }
    container.append(item);
  });
  return targets;
}

export function createGraphExplanationPanel(container, { api, getSelectedPath } = {}) {
  if (
    !container
    || typeof container.replaceChildren !== "function"
    || !container.ownerDocument
    || !api
    || typeof api.explainGraph !== "function"
    || typeof getSelectedPath !== "function"
  ) throw new TypeError("A graph explanation container, API, and path getter are required.");
  const document = container.ownerDocument;
  const listeners = [];
  let destroyed = false;
  let generation = 0;
  let selectedPath = null;
  let selectedFingerprint = null;
  let returnFocus = null;

  function listen(element, eventName, listener) {
    element.addEventListener(eventName, listener);
    listeners.push([element, eventName, listener]);
  }

  const openButton = document.createElement("button");
  openButton.type = "button";
  openButton.className = "graph-explanation-open";
  openButton.textContent = "Ask about this relationship";
  openButton.disabled = true;
  openButton.setAttribute("aria-controls", "graph-explanation-dialog");
  openButton.setAttribute("aria-expanded", "false");

  const dialog = document.createElement("section");
  dialog.id = "graph-explanation-dialog";
  dialog.className = "graph-explanation-dialog";
  dialog.setAttribute("role", "dialog");
  dialog.setAttribute("aria-modal", "true");
  dialog.setAttribute("aria-labelledby", "graph-explanation-title");
  dialog.hidden = true;

  const headingRow = document.createElement("div");
  headingRow.className = "graph-explanation-heading";
  const heading = document.createElement("h3");
  heading.id = "graph-explanation-title";
  heading.textContent = "Ask about this relationship";
  const closeButton = document.createElement("button");
  closeButton.type = "button";
  closeButton.className = "graph-explanation-close";
  closeButton.setAttribute("aria-label", "關閉關係解釋");
  closeButton.textContent = "關閉";
  headingRow.append(heading, closeButton);

  const form = document.createElement("form");
  form.className = "graph-explanation-form";
  const label = document.createElement("label");
  label.setAttribute("for", "graph-explanation-question");
  label.textContent = "針對目前路徑提問";
  const question = document.createElement("textarea");
  question.id = "graph-explanation-question";
  question.className = "graph-explanation-question";
  question.name = "question";
  question.setAttribute("maxlength", "1000");
  question.setAttribute("rows", "3");
  const submit = document.createElement("button");
  submit.type = "submit";
  submit.className = "graph-explanation-submit";
  submit.textContent = "解釋目前路徑";
  const status = document.createElement("p");
  status.className = "graph-explanation-status";
  status.setAttribute("role", "status");
  status.setAttribute("aria-live", "polite");
  const error = document.createElement("p");
  error.className = "graph-explanation-error";
  error.setAttribute("role", "alert");
  error.setAttribute("aria-live", "assertive");
  form.append(label, question, submit, status, error);

  const output = document.createElement("div");
  output.className = "graph-explanation-output";
  dialog.append(headingRow, form, output);
  container.replaceChildren(openButton, dialog);

  function clearExplanation() {
    output.replaceChildren();
  }

  function close({ restoreFocus = true } = {}) {
    if (dialog.hidden) return;
    generation += 1;
    dialog.hidden = true;
    dialog.setAttribute("aria-hidden", "true");
    openButton.setAttribute("aria-expanded", "false");
    status.textContent = "";
    submit.disabled = false;
    if (restoreFocus && returnFocus && typeof returnFocus.focus === "function") {
      returnFocus.focus();
    }
    returnFocus = null;
  }

  function sync() {
    if (destroyed) return false;
    let nextPath = null;
    let nextFingerprint = null;
    try {
      nextPath = snapshotSelectedPath(getSelectedPath);
      nextFingerprint = pathFingerprint(nextPath);
    } catch {
      // A zero-edge or malformed path is an expected disabled state.
    }
    if (nextFingerprint !== selectedFingerprint) {
      generation += 1;
      selectedPath = nextPath;
      selectedFingerprint = nextFingerprint;
      clearExplanation();
      error.textContent = "";
      status.textContent = "";
      question.value = "";
      close();
    } else {
      selectedPath = nextPath;
    }
    openButton.disabled = selectedPath === null;
    return selectedPath !== null;
  }

  function open() {
    if (!sync() || destroyed) return;
    returnFocus = document.activeElement && typeof document.activeElement.focus === "function"
      ? document.activeElement
      : openButton;
    if (returnFocus === question || returnFocus === submit || returnFocus === closeButton) {
      returnFocus = openButton;
    }
    dialog.hidden = false;
    dialog.removeAttribute("aria-hidden");
    openButton.setAttribute("aria-expanded", "true");
    question.focus();
  }

  function dialogFocusables() {
    if (typeof dialog.querySelectorAll !== "function") return [];
    return [...dialog.querySelectorAll(
      "a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex='-1'])",
    )].filter((item) => !item.hidden && !item.disabled);
  }

  function renderExplanation(validated) {
    const wrapper = document.createElement("section");
    wrapper.className = "graph-explanation-answer";
    wrapper.tabIndex = -1;
    const answerHeading = document.createElement("h4");
    answerHeading.textContent = "受控解釋";
    const markdown = document.createElement("div");
    markdown.className = "graph-explanation-markdown";
    const citationsHeading = document.createElement("h4");
    citationsHeading.textContent = "引用證據";
    const citationList = document.createElement("ol");
    citationList.className = "graph-explanation-citations";
    const citationTargets = renderCitationList(document, citationList, validated.citations);
    renderSafeMarkdown(document, markdown, validated.answerMarkdown, citationTargets);
    wrapper.append(answerHeading, markdown, citationsHeading, citationList);
    output.replaceChildren(wrapper);
    wrapper.focus();
  }

  async function submitExplanation(event) {
    event.preventDefault();
    if (destroyed || !sync() || !selectedPath) return;
    const submittedQuestion = String(question.value ?? "").trim();
    if (!submittedQuestion || submittedQuestion.length > 1000) {
      clearExplanation();
      error.textContent = "請輸入一個不超過 1000 字的關係問題。";
      question.focus();
      return;
    }
    const requestPath = selectedPath;
    const requestFingerprint = selectedFingerprint;
    const requestGeneration = ++generation;
    clearExplanation();
    error.textContent = "";
    status.textContent = "正在驗證目前路徑並整理證據…";
    submit.disabled = true;
    try {
      const response = await api.explainGraph({
        question: submittedQuestion,
        path_entity_ids: [...requestPath.entityIds],
        path_edge_ids: [...requestPath.edgeIds],
      });
      let currentFingerprint = null;
      try {
        currentFingerprint = pathFingerprint(snapshotSelectedPath(getSelectedPath));
      } catch {
        // Discarded below as stale.
      }
      if (
        destroyed
        || requestGeneration !== generation
        || requestFingerprint !== selectedFingerprint
        || requestFingerprint !== currentFingerprint
      ) return;
      const validated = validateExplanationResponse(response, requestPath);
      renderExplanation(validated);
      status.textContent = "已依目前路徑驗證引用。";
    } catch {
      if (
        destroyed
        || requestGeneration !== generation
        || requestFingerprint !== selectedFingerprint
      ) return;
      clearExplanation();
      status.textContent = "";
      error.textContent = CONTROLLED_ERROR;
      question.focus();
    } finally {
      if (!destroyed && requestGeneration === generation) submit.disabled = false;
    }
  }

  listen(openButton, "click", open);
  listen(closeButton, "click", () => close());
  listen(form, "submit", submitExplanation);
  listen(dialog, "keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      close();
      return;
    }
    if (event.key !== "Tab" || dialog.hidden) return;
    const focusOrder = dialogFocusables();
    if (focusOrder.length === 0) return;
    const currentIndex = focusOrder.indexOf(document.activeElement);
    const nextIndex = event.shiftKey
      ? (currentIndex <= 0 ? focusOrder.length - 1 : currentIndex - 1)
      : (currentIndex < 0 || currentIndex === focusOrder.length - 1 ? 0 : currentIndex + 1);
    event.preventDefault();
    focusOrder[nextIndex].focus();
  });
  sync();

  return Object.freeze({
    sync,
    close,
    reset() {
      if (destroyed) return;
      generation += 1;
      clearExplanation();
      error.textContent = "";
      status.textContent = "";
      question.value = "";
      close();
      sync();
    },
    destroy() {
      if (destroyed) return;
      destroyed = true;
      generation += 1;
      openButton.setAttribute("aria-expanded", "false");
      for (const [element, eventName, listener] of listeners) {
        element.removeEventListener(eventName, listener);
      }
      listeners.length = 0;
      container.replaceChildren();
    },
  });
}
