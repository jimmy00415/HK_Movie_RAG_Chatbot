"use strict";

const ENTITY_TYPE_LABELS = Object.freeze({
  movie: "電影",
  person: "人物名稱群組",
  genre: "類型",
});
const PREDICATE_LABELS = Object.freeze({
  ACTED_IN: "演出",
  DIRECTED_BY: "導演",
  HAS_GENRE: "類型",
  WRITTEN_BY: "編劇",
});

function element(document, tagName, text = "", className = "") {
  const node = document.createElement(tagName);
  node.textContent = text;
  if (className) node.className = className;
  return node;
}

function liveMessage(document, text, className, { assertive = false } = {}) {
  const message = element(document, "p", text, className);
  message.setAttribute("role", assertive ? "alert" : "status");
  message.setAttribute("aria-live", assertive ? "assertive" : "polite");
  message.setAttribute("aria-atomic", "true");
  message.tabIndex = -1;
  return message;
}

function listen(actions, node, eventName, listener) {
  if (typeof actions.listen === "function") {
    actions.listen(node, eventName, listener);
  } else {
    node.addEventListener(eventName, listener);
  }
}

function appendFact(document, list, label, value) {
  if (value === null || value === undefined || value === "") return;
  const row = document.createElement("div");
  row.append(element(document, "dt", label), element(document, "dd", String(value)));
  list.append(row);
}

function appendMovieInspector(document, container, entity) {
  const movie = entity.movie_payload;
  const bareMovieId = typeof entity.entity_id === "string"
    && entity.entity_id.startsWith("movie:")
    ? entity.entity_id.slice("movie:".length)
    : null;
  const expectedPoster = bareMovieId ? `/api/posters/${bareMovieId}` : null;
  if (expectedPoster !== null && entity.poster_url === expectedPoster) {
    const image = document.createElement("img");
    image.className = "atlas-inspector-poster";
    image.setAttribute("alt", `《${entity.canonical_label}》海報`);
    image.src = expectedPoster;
    container.append(image);
  } else {
    container.append(element(document, "p", "海報不可用", "poster-unavailable"));
  }
  if (!movie || typeof movie !== "object") return;
  if (movie.english_title) {
    container.append(element(document, "p", movie.english_title, "english-title"));
  }
  const facts = document.createElement("dl");
  for (const [label, value] of [
    ["上映", movie.release_date],
    ["地區", movie.production_region],
    ["導演", movie.director],
    ["編劇", movie.screenwriter],
    ["演員", movie.cast],
    ["類型", movie.genre],
    ["片長（分鐘）", movie.runtime_minutes],
    ["製作公司", movie.production_company],
    ["資料來源", movie.data_source],
  ]) appendFact(document, facts, label, value);
  container.append(facts);
}

function appendRelatedFilms(document, container, relatedFilms, actions, cardsByEntityId) {
  const section = document.createElement("section");
  section.className = "related-films";
  section.append(element(document, "h3", "Related films"));
  const status = relatedFilms?.status ?? "idle";
  let statusTarget = null;
  let retryButton = null;
  let loadButton = null;
  if (status === "loading") {
    statusTarget = liveMessage(
      document,
      "正在載入受控相關電影…",
      "related-films-status",
    );
    section.append(statusTarget);
  } else if (status === "error") {
    statusTarget = liveMessage(
      document,
      "相關電影暫時無法載入；主圖譜與路徑保持不變。",
      "related-films-error",
      { assertive: true },
    );
    section.append(statusTarget);
    if (typeof actions.onRetryRelated === "function") {
      const retry = element(document, "button", "重試相關電影", "related-films-retry");
      retry.type = "button";
      listen(actions, retry, "click", actions.onRetryRelated);
      section.append(retry);
      retryButton = retry;
    }
  } else if (status === "ready" || status === "empty") {
    for (const group of relatedFilms.groups ?? []) {
      const movie = group.entity;
      const card = document.createElement("article");
      card.className = "related-film-card";
      card.dataset.entityId = movie.entity_id;
      card.tabIndex = -1;
      card.append(element(document, "h4", movie.canonical_label));
      for (const graphEdge of group.edges ?? []) {
        card.append(element(
          document,
          "p",
          `${PREDICATE_LABELS[graphEdge.predicate] ?? graphEdge.predicate} · ${graphEdge.source_movie_id} · ${graphEdge.source_field}`,
          "related-film-evidence",
        ));
      }
      section.append(card);
      cardsByEntityId.set(movie.entity_id, card);
    }
    if (cardsByEntityId.size === 0) {
      statusTarget = liveMessage(
        document,
        "這個 Release 沒有相連電影。",
        "related-films-empty",
      );
      section.append(statusTarget);
    } else {
      statusTarget = liveMessage(
        document,
        `已載入 ${cardsByEntityId.size} 部受控相關電影。`,
        "related-films-status",
      );
      section.append(statusTarget);
    }
    if (relatedFilms.hasMore === true && typeof actions.onLoadMoreRelated === "function") {
      const more = element(document, "button", "更多相關電影", "related-films-more");
      more.type = "button";
      listen(actions, more, "click", actions.onLoadMoreRelated);
      section.append(more);
    }
  } else if (typeof actions.onLoadRelated === "function") {
    const load = element(document, "button", "載入相關電影", "related-films-load");
    load.type = "button";
    listen(actions, load, "click", actions.onLoadRelated);
    section.append(load);
    loadButton = load;
  }
  container.append(section);
  return Object.freeze({ statusTarget, retryButton, loadButton });
}

function labelledControl(document, labelText, control) {
  const label = document.createElement("label");
  label.append(control, element(document, "span", labelText));
  return label;
}

function appendEdgeReference(document, container, label, edgeId, evidenceEdgeIds) {
  const row = document.createElement("p");
  row.className = "recommendation-edge-reference";
  row.append(element(document, "span", `${label}: `));
  if (evidenceEdgeIds?.has(edgeId)) {
    const link = element(document, "a", edgeId);
    link.setAttribute("href", `#relationship-evidence-${edgeId}`);
    row.append(link);
  } else {
    row.append(element(document, "code", edgeId));
  }
  container.append(row);
}

function appendRecommendationForm(document, section, viewModel, actions) {
  if (typeof actions.onRecommend !== "function") {
    return Object.freeze({ form: null, submitButton: null });
  }
  const hasDraft = viewModel.recommendationDraft !== null
    && viewModel.recommendationDraft !== undefined;
  const draft = hasDraft ? viewModel.recommendationDraft : {};
  const form = document.createElement("form");
  form.className = "recommendation-form";
  const requiredInputs = [];
  if ((viewModel.recommendationOptions ?? []).length > 0) {
    const required = document.createElement("fieldset");
    required.append(element(document, "legend", "必要人物或類型"));
    for (const option of viewModel.recommendationOptions) {
      const input = document.createElement("input");
      input.type = "checkbox";
      input.className = "recommendation-required";
      input.dataset.entityId = option.entityId;
      input.checked = (draft.requiredEntityIds ?? []).includes(option.entityId);
      requiredInputs.push(input);
      required.append(labelledControl(document, option.label, input));
    }
    form.append(required);
  }
  const yearMin = document.createElement("input");
  yearMin.type = "number";
  yearMin.className = "recommendation-year-min";
  yearMin.setAttribute("min", "1888");
  yearMin.setAttribute("max", "2100");
  yearMin.value = draft.releaseYearMin ?? "";
  const yearMax = document.createElement("input");
  yearMax.type = "number";
  yearMax.className = "recommendation-year-max";
  yearMax.setAttribute("min", "1888");
  yearMax.setAttribute("max", "2100");
  yearMax.value = draft.releaseYearMax ?? "";
  form.append(
    labelledControl(document, "最早年份", yearMin),
    labelledControl(document, "最晚年份", yearMax),
  );
  const tierInputs = [];
  const tiers = document.createElement("fieldset");
  tiers.append(element(document, "legend", "資料層級"));
  for (const tier of ["S", "A", "B"]) {
    const input = document.createElement("input");
    input.type = "checkbox";
    input.className = "recommendation-tier";
    input.value = tier;
    input.checked = (draft.dataTiers ?? []).includes(tier);
    tierInputs.push(input);
    tiers.append(labelledControl(document, tier, input));
  }
  form.append(tiers);
  const preference = document.createElement("textarea");
  preference.className = "recommendation-preference";
  preference.setAttribute("maxlength", "500");
  preference.value = draft.preference ?? "";
  form.append(labelledControl(document, "可選語意偏好", preference));
  const exclusionInputs = [];
  if ((viewModel.exclusionOptions ?? []).length > 0) {
    const exclusions = document.createElement("fieldset");
    exclusions.append(element(document, "legend", "排除已載入電影"));
    for (const option of viewModel.exclusionOptions) {
      const input = document.createElement("input");
      input.type = "checkbox";
      input.className = "recommendation-exclusion";
      input.dataset.entityId = option.entityId;
      input.checked = !hasDraft
        || (draft.excludedMovieEntityIds ?? []).includes(option.entityId);
      exclusionInputs.push(input);
      exclusions.append(labelledControl(document, option.label, input));
    }
    form.append(exclusions);
  }
  const submit = element(document, "button", "取得受控推薦", "recommendation-submit");
  submit.type = "submit";
  form.append(submit);
  listen(actions, form, "submit", (event) => {
    event.preventDefault();
    const parseYear = (value) => value === "" ? null : Number(value);
    return actions.onRecommend({
      requiredEntityIds: requiredInputs.filter((input) => input.checked)
        .map((input) => input.dataset.entityId),
      releaseYearMin: parseYear(yearMin.value),
      releaseYearMax: parseYear(yearMax.value),
      dataTiers: tierInputs.filter((input) => input.checked).map((input) => input.value),
      preference: preference.value.trim(),
      excludedMovieEntityIds: exclusionInputs.filter((input) => input.checked)
        .map((input) => input.dataset.entityId),
    });
  });
  section.append(form);
  return Object.freeze({ form, submitButton: submit });
}

function appendRecommendations(document, container, viewModel, actions) {
  const section = document.createElement("section");
  section.className = "recommendations";
  section.append(element(document, "h3", "Recommendations"));
  const formRender = appendRecommendationForm(document, section, viewModel, actions);
  const recommendations = viewModel.recommendations ?? { status: "idle", items: [] };
  let statusTarget = null;
  const cards = [];
  if (recommendations.status === "loading") {
    statusTarget = liveMessage(
      document,
      "正在取得受控推薦…",
      "recommendation-status",
    );
    section.append(statusTarget);
  } else if (recommendations.status === "error") {
    statusTarget = liveMessage(
      document,
      "推薦暫時無法載入；主圖譜與路徑保持不變。",
      "recommendation-error",
      { assertive: true },
    );
    section.append(statusTarget);
  } else if (recommendations.status === "empty") {
    statusTarget = liveMessage(
      document,
      "目前篩選條件沒有圖譜合格推薦。",
      "recommendation-empty",
    );
    section.append(statusTarget);
  } else if (recommendations.status === "ready") {
    statusTarget = liveMessage(
      document,
      `已取得 ${recommendations.items?.length ?? 0} 項受控推薦。`,
      "recommendation-status",
    );
    section.append(statusTarget);
    for (const item of recommendations.items ?? []) {
      const card = document.createElement("article");
      card.className = "recommendation-card";
      card.dataset.entityId = item.entity.entity_id;
      card.tabIndex = -1;
      card.append(
        element(document, "h4", item.entity.canonical_label),
        element(document, "p", `graph_score: ${item.graph_score}`, "recommendation-score"),
      );
      for (const reason of item.reasons) {
        const reasonBlock = document.createElement("section");
        reasonBlock.className = "recommendation-reason";
        reasonBlock.append(element(document, "h5", reason.component));
        for (const contributor of reason.contributors) {
          reasonBlock.append(element(
            document,
            "p",
            contributor.entity.canonical_label,
            "recommendation-contributor",
          ));
          appendEdgeReference(
            document,
            reasonBlock,
            "anchor_edge_id",
            contributor.anchor_edge_id,
            viewModel.evidenceEdgeIds,
          );
          appendEdgeReference(
            document,
            reasonBlock,
            "candidate_edge_id",
            contributor.candidate_edge_id,
            viewModel.evidenceEdgeIds,
          );
        }
        reasonBlock.append(element(
          document,
          "p",
          `additional_shared_count: ${reason.additional_shared_count}`,
        ));
        card.append(reasonBlock);
      }
      if (item.semantic_distance !== null) {
        card.append(element(
          document,
          "p",
          `semantic_distance: ${item.semantic_distance}`,
          "recommendation-semantic-distance",
        ));
      }
      section.append(card);
      cards.push(card);
    }
  }
  container.append(section);
  return Object.freeze({
    statusTarget,
    cards: Object.freeze(cards),
    form: formRender.form,
    submitButton: formRender.submitButton,
  });
}

export function renderGraphInspector(container, viewModel = {}, actions = {}) {
  if (!container?.ownerDocument || typeof container.replaceChildren !== "function") {
    throw new TypeError("A graph inspector container is required.");
  }
  const document = container.ownerDocument;
  container.replaceChildren();
  const entity = viewModel.entity;
  if (!entity || typeof entity !== "object") {
    container.append(element(document, "p", "選擇一個受控實體以檢查資料。", "atlas-empty-state"));
    return Object.freeze({});
  }

  if (typeof actions.onClose === "function") {
    const close = element(document, "button", "關閉檢查器", "inspector-close");
    close.type = "button";
    listen(actions, close, "click", actions.onClose);
    container.append(close);
  }
  const title = element(document, "h2", entity.canonical_label);
  const typeRow = document.createElement("p");
  typeRow.className = "atlas-entity-type";
  const shape = element(
    document,
    "span",
    "",
    `entity-shape entity-shape-${entity.entity_type}`,
  );
  shape.setAttribute("aria-hidden", "true");
  typeRow.append(shape, element(
    document,
    "span",
    ENTITY_TYPE_LABELS[entity.entity_type] ?? String(entity.entity_type),
  ));
  container.append(title, typeRow);
  const status = document.createElement("dl");
  appendFact(document, status, "身份狀態", entity.identity_status);
  container.append(status);
  if (entity.identity_caveat) {
    container.append(element(document, "p", entity.identity_caveat, "atlas-identity-caveat"));
  }
  if (entity.entity_type === "movie") appendMovieInspector(document, container, entity);
  const relatedCardsByEntityId = new Map();
  let relatedRender = null;
  if (entity.entity_type === "person" || entity.entity_type === "genre") {
    relatedRender = appendRelatedFilms(
      document,
      container,
      viewModel.relatedFilms,
      actions,
      relatedCardsByEntityId,
    );
  }
  const recommendationRender = entity.entity_type === "movie"
    ? appendRecommendations(document, container, viewModel, actions)
    : null;
  return Object.freeze({
    title,
    relatedCardsByEntityId,
    relatedStatusTarget: relatedRender?.statusTarget ?? null,
    relatedRetryButton: relatedRender?.retryButton ?? null,
    relatedLoadButton: relatedRender?.loadButton ?? null,
    recommendationStatusTarget: recommendationRender?.statusTarget ?? null,
    recommendationCards: recommendationRender?.cards ?? Object.freeze([]),
    recommendationSubmitButton: recommendationRender?.submitButton ?? null,
  });
}

export function renderRelationshipList(container, groups = [], actions = {}) {
  if (!container?.ownerDocument || typeof container.replaceChildren !== "function") {
    throw new TypeError("A graph relationship-list container is required.");
  }
  const document = container.ownerDocument;
  container.replaceChildren();
  container.tabIndex = -1;
  container.setAttribute("role", "list");
  const itemsByEdgeId = new Map();
  for (const group of groups) {
    for (const relationship of group?.edges ?? []) {
      const graphEdge = relationship?.edge ?? relationship;
      const subject = relationship?.subject;
      const object = relationship?.object;
      if (!graphEdge || !subject || !object) continue;
      const row = document.createElement("article");
      row.className = "relationship-item";
      row.setAttribute("role", "listitem");
      row.id = `relationship-evidence-${graphEdge.edge_id}`;
      row.dataset.edgeId = graphEdge.edge_id;
      row.tabIndex = -1;
      row.append(element(
        document,
        "h3",
        `${subject.canonical_label} · ${PREDICATE_LABELS[graphEdge.predicate] ?? graphEdge.predicate} · ${object.canonical_label}`,
      ));
      row.append(element(
        document,
        "p",
        `來源證據：${graphEdge.source_movie_id} · ${graphEdge.source_field}`,
        "relationship-evidence",
      ));
      const caveats = [...new Set(
        [subject.identity_caveat, object.identity_caveat].filter(Boolean),
      )];
      for (const caveat of caveats) {
        row.append(element(document, "p", caveat, "atlas-identity-caveat"));
      }
      for (const endpoint of [subject, object]) {
        const inspect = element(
          document,
          "button",
          `檢查 ${endpoint.canonical_label}`,
          "relationship-inspect",
        );
        inspect.type = "button";
        inspect.dataset.edgeId = graphEdge.edge_id;
        inspect.dataset.inspectEntityId = endpoint.entity_id;
        if (typeof actions.onInspect === "function") {
          listen(actions, inspect, "click", () => actions.onInspect(
            endpoint.entity_id,
            graphEdge.edge_id,
          ));
        }
        row.append(inspect);
      }
      if (relationship.canFollow === true && typeof actions.onFollow === "function") {
        const follow = element(document, "button", "Follow relationship", "relationship-follow");
        follow.type = "button";
        follow.dataset.edgeId = graphEdge.edge_id;
        follow.dataset.adjacentEntityId = relationship.adjacentEntityId;
        listen(actions, follow, "click", () => actions.onFollow(
          graphEdge.edge_id,
          relationship.adjacentEntityId,
        ));
        row.append(follow);
      }
      container.append(row);
      itemsByEdgeId.set(graphEdge.edge_id, row);
    }
  }
  if (itemsByEdgeId.size === 0) {
    container.append(element(document, "p", "尚未載入關係。", "atlas-empty-state"));
  }
  return itemsByEdgeId;
}
