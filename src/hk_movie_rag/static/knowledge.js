const STAGE = Object.freeze({ width: 3360, height: 2200 });
const MIN_SCALE = 0.28;
const MAX_SCALE = 1.6;
const CATEGORY_ANCHORS = Object.freeze([
  { x: 460, y: 650 },
  { x: 1280, y: 650 },
  { x: 2100, y: 650 },
  { x: 2920, y: 650 },
  { x: 460, y: 1510 },
  { x: 1280, y: 1510 },
  { x: 2100, y: 1510 },
  { x: 2920, y: 1510 },
]);
const CATEGORY_COPY = Object.freeze({ width: 400, height: 224 });
const CATEGORY_ORBIT = Object.freeze({ radiusX: 375, radiusY: 375 });
const STAGE_LANDMARKS = Object.freeze([
  Object.freeze({ id: "stage-word-first", x: 70, y: 55, width: 920, height: 140 }),
  Object.freeze({ id: "stage-word-last", x: 2220, y: 2010, width: 1070, height: 135 }),
]);
const DISPLAY_FIELDS = Object.freeze([
  "movie_id",
  "chinese_title",
  "english_title",
  "release_date",
  "year",
  "production_region",
  "director",
  "screenwriter",
  "cast",
  "genre",
  "runtime_minutes",
  "production_company",
  "tier",
  "category_id",
  "poster_url",
]);
const CATEGORY_IDS = Object.freeze([
  "wuxia",
  "action",
  "crime",
  "comedy",
  "romance",
  "fantasy",
  "new_century",
  "city",
]);
const MOVIE_ID = /^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$/;

export function validateCatalog(catalog, { catalogUrl } = {}) {
  const posterPathIsCanonical = createPosterPathPolicy(catalogUrl);
  if (!catalog || catalog.total !== 100 || !Array.isArray(catalog.films) || catalog.films.length !== 100) {
    throw new Error("Knowledge Gallery requires exactly 100 films");
  }
  if (!Array.isArray(catalog.categories) || catalog.categories.length !== CATEGORY_IDS.length) {
    throw new Error("Knowledge Gallery requires all eight categories");
  }
  const ids = new Set(catalog.films.map((film) => film?.movie_id));
  if (ids.size !== 100 || [...ids].some(
    (movieId) => typeof movieId !== "string" || !MOVIE_ID.test(movieId),
  )) {
    throw new Error("Knowledge Gallery film IDs must be unique");
  }
  const sCount = catalog.films.filter((film) => film.tier === "S").length;
  const aCount = catalog.films.filter((film) => film.tier === "A").length;
  if (sCount !== 50 || aCount !== 50) {
    throw new Error("Knowledge Gallery requires 50 S films and 50 A films");
  }
  const categories = new Set(catalog.categories.map((category) => category.category_id));
  if (categories.size !== CATEGORY_IDS.length || CATEGORY_IDS.some((categoryId) => !categories.has(categoryId))) {
    throw new Error("Knowledge Gallery requires all eight categories");
  }
  for (const film of catalog.films) {
    if (!categories.has(film.category_id)) {
      throw new Error("Knowledge Gallery film category is unknown");
    }
    if (!posterPathIsCanonical(film)) {
      throw new Error("Knowledge Gallery poster path is not canonical");
    }
  }
  return catalog;
}

function createPosterPathPolicy(catalogUrl) {
  if (catalogUrl === undefined) {
    return publicPosterPathIsCanonical;
  }
  if (!pathIsSafe(catalogUrl)) {
    throw new Error("Knowledge Gallery catalog path is not canonical");
  }
  if (catalogUrl[0] !== "/") {
    return publicPosterPathIsCanonical;
  }
  const catalogBase = catalogUrl.slice(0, catalogUrl.lastIndexOf("/"));
  return (film) => film.poster_url === `${catalogBase}/posters/${film.movie_id}`;
}

function publicPosterPathIsCanonical(film) {
  return new RegExp(
    `^posters/${film.movie_id}\\.[0-9a-f]{12}\\.(?:jpg|png|webp)$`,
  ).test(film.poster_url);
}

function pathIsSafe(value) {
  if (typeof value !== "string" || value === "" || value.includes("\\")) return false;
  const rootRelative = value[0] === "/";
  if (rootRelative && value[1] === "/") return false;
  const path = rootRelative ? value.slice(1) : value;
  return path.split("/").every(
    (segment) => segment !== "" && segment !== "." && segment !== ".."
      && !segment.includes(":") && !segment.includes("?") && !segment.includes("#"),
  );
}

export function createConstellationLayout(catalog, validationOptions = {}) {
  validateCatalog(catalog, validationOptions);
  const categoryIndex = new Map(
    catalog.categories.map((category, index) => [category.category_id, index]),
  );
  const categories = catalog.categories.map((category, index) => {
    const anchor = CATEGORY_ANCHORS[index % CATEGORY_ANCHORS.length];
    return {
      ...category,
      x: anchor.x - CATEGORY_COPY.width / 2,
      y: anchor.y - CATEGORY_COPY.height / 2,
      anchorX: anchor.x,
      anchorY: anchor.y,
      copyWidth: CATEGORY_COPY.width,
      copyHeight: CATEGORY_COPY.height,
    };
  });
  const categoryTotals = new Map(
    catalog.categories.map((category) => [
      category.category_id,
      catalog.films.filter((film) => film.category_id === category.category_id).length,
    ]),
  );
  const categorySlots = new Map(catalog.categories.map((category) => [category.category_id, 0]));
  const films = catalog.films.map((film) => {
    const index = categoryIndex.get(film.category_id);
    const anchor = CATEGORY_ANCHORS[index % CATEGORY_ANCHORS.length];
    const slot = categorySlots.get(film.category_id);
    categorySlots.set(film.category_id, slot + 1);
    const total = categoryTotals.get(film.category_id);
    const orbit = orbitPosition(slot, total);
    const width = film.tier === "S" ? 60 : 52;
    const height = film.tier === "S" ? 88 : 76;
    const x = Math.round(anchor.x + orbit.x - width / 2);
    const y = Math.round(anchor.y + orbit.y - height / 2);
    return {
      movie_id: film.movie_id,
      category_id: film.category_id,
      x,
      y,
      width,
      height,
      rotation: 0,
    };
  });
  return {
    stage: { ...STAGE },
    landmarks: STAGE_LANDMARKS.map((landmark) => ({ ...landmark })),
    categories,
    films,
  };
}

export function createCategoryEdges(layout) {
  const categories = new Map(
    layout.categories.map((category) => [category.category_id, category]),
  );
  return layout.films.map((film) => {
    const category = categories.get(film.category_id);
    const categoryRectangle = {
      x: category.x,
      y: category.y,
      width: category.copyWidth,
      height: category.copyHeight,
    };
    const filmCenterX = film.x + film.width / 2;
    const filmCenterY = film.y + film.height / 2;
    const categoryCenterX = category.x + category.copyWidth / 2;
    const categoryCenterY = category.y + category.copyHeight / 2;
    const start = rectangleBoundaryPoint(categoryRectangle, filmCenterX, filmCenterY);
    const end = rectangleBoundaryPoint(film, categoryCenterX, categoryCenterY);
    return {
      movie_id: film.movie_id,
      category_id: film.category_id,
      startX: round(start.x),
      startY: round(start.y),
      endX: round(end.x),
      endY: round(end.y),
    };
  });
}

function orbitPosition(slot, total) {
  const angle = -Math.PI / 2 + (slot * Math.PI * 2) / total;
  return {
    x: Math.cos(angle) * CATEGORY_ORBIT.radiusX,
    y: Math.sin(angle) * CATEGORY_ORBIT.radiusY,
  };
}

function rectangleBoundaryPoint(rectangle, towardX, towardY) {
  const centerX = rectangle.x + rectangle.width / 2;
  const centerY = rectangle.y + rectangle.height / 2;
  const deltaX = towardX - centerX;
  const deltaY = towardY - centerY;
  const scale = 1 / Math.max(
    Math.abs(deltaX) / (rectangle.width / 2),
    Math.abs(deltaY) / (rectangle.height / 2),
  );
  return {
    x: centerX + deltaX * scale,
    y: centerY + deltaY * scale,
  };
}

export function renderCategoryEdges(canvas, layout, activeMovieId = null) {
  const context = canvas.getContext("2d");
  if (canvas.width !== layout.stage.width) canvas.width = layout.stage.width;
  if (canvas.height !== layout.stage.height) canvas.height = layout.stage.height;
  canvas.style.width = `${layout.stage.width}px`;
  canvas.style.height = `${layout.stage.height}px`;
  context.clearRect(0, 0, canvas.width, canvas.height);
  for (const edge of createCategoryEdges(layout)) {
    const isActive = edge.movie_id === activeMovieId;
    context.beginPath();
    context.moveTo(edge.startX, edge.startY);
    context.lineTo(edge.endX, edge.endY);
    context.lineWidth = isActive ? 2.2 : 1.15;
    context.strokeStyle = isActive
      ? "rgba(140, 47, 31, 0.76)"
      : activeMovieId
        ? "rgba(80, 75, 67, 0.11)"
        : "rgba(80, 75, 67, 0.28)";
    context.stroke();
  }
}

export function clampTransform(transform, viewport, stage = STAGE) {
  const scale = clamp(Number(transform.scale) || MIN_SCALE, MIN_SCALE, MAX_SCALE);
  const ratio = (scale - MIN_SCALE) / (MAX_SCALE - MIN_SCALE);
  const horizontalAllowance = 160 + ratio * 120;
  const verticalAllowance = 160 + ratio * 240;
  const scaledWidth = stage.width * scale;
  const scaledHeight = stage.height * scale;
  const xBounds = axisBounds(viewport.width, scaledWidth, horizontalAllowance);
  const yBounds = axisBounds(viewport.height, scaledHeight, verticalAllowance);
  return {
    x: round(clamp(Number(transform.x) || 0, xBounds.min, xBounds.max)),
    y: round(clamp(Number(transform.y) || 0, yBounds.min, yBounds.max)),
    scale: round(scale),
  };
}

export function normalizeFilmForDisplay(film) {
  const normalized = {};
  for (const field of DISPLAY_FIELDS) {
    const value = film?.[field];
    normalized[field] = value === null || value === undefined || String(value).trim() === ""
      ? "資料待補"
      : String(value).trim();
  }
  return normalized;
}

export async function bootstrapKnowledgeGallery({
  documentRef = globalThis.document,
  windowRef = globalThis.window,
  fetchImpl = globalThis.fetch,
} = {}) {
  const elements = {
    viewport: documentRef.querySelector("#knowledge-viewport"),
    stage: documentRef.querySelector("#knowledge-stage"),
    edgeCanvas: documentRef.querySelector("#edge-layer"),
    layer: documentRef.querySelector("#gallery-layer"),
    status: documentRef.querySelector("#gallery-status"),
    count: documentRef.querySelector("#catalog-count"),
    menuButton: documentRef.querySelector("#category-menu-button"),
    menu: documentRef.querySelector("#category-menu"),
    zoomIn: documentRef.querySelector("#zoom-in"),
    zoomOut: documentRef.querySelector("#zoom-out"),
    reset: documentRef.querySelector("#reset-view"),
    dialog: documentRef.querySelector("#film-dialog"),
    dialogClose: documentRef.querySelector("#film-dialog-close"),
    detail: documentRef.querySelector("#film-detail"),
  };
  let catalog;
  let catalogUrl;
  try {
    const catalogMeta = documentRef.querySelector('meta[name="knowledge-catalog"]');
    catalogUrl = catalogMeta?.getAttribute("content")?.trim();
    if (!catalogUrl) throw new Error("catalog URL unavailable");
    const response = await fetchImpl(catalogUrl, { headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error("catalog unavailable");
    catalog = validateCatalog(await response.json(), { catalogUrl });
  } catch {
    elements.status.textContent = "目前無法載入策展資料，請確認本地資料與海報路徑。";
    elements.status.classList.add("is-error");
    elements.stage.setAttribute("aria-busy", "false");
    return { ready: false };
  }

  const layout = createConstellationLayout(catalog, { catalogUrl });
  const filmsById = new Map(catalog.films.map((film) => [film.movie_id, film]));
  const layoutById = new Map(layout.films.map((film) => [film.movie_id, film]));
  const categoryElements = new Map();
  const transform = { x: 0, y: 0, scale: MIN_SCALE };
  let drag = null;
  let dialogOpener = null;

  elements.count.textContent = `${catalog.total} FILMS · 50 S + 50 A`;
  elements.stage.style.width = `${layout.stage.width}px`;
  elements.stage.style.height = `${layout.stage.height}px`;
  renderCategoryEdges(elements.edgeCanvas, layout);
  elements.layer.replaceChildren();
  elements.menu.replaceChildren();

  for (const category of layout.categories) {
    const cluster = documentRef.createElement("section");
    cluster.className = "category-cluster";
    cluster.dataset.categoryId = category.category_id;
    const copy = documentRef.createElement("div");
    copy.className = "category-copy";
    copy.style.left = `${category.x}px`;
    copy.style.top = `${category.y}px`;
    copy.style.width = `${category.copyWidth}px`;
    copy.style.minHeight = `${category.copyHeight}px`;
    const heading = documentRef.createElement("h2");
    heading.textContent = category.title;
    const description = documentRef.createElement("p");
    description.textContent = category.description;
    const count = documentRef.createElement("small");
    count.textContent = `${category.film_count} films`;
    copy.append(heading, description, count);
    const row = documentRef.createElement("div");
    row.className = "category-film-row";
    cluster.append(copy, row);
    elements.layer.append(cluster);
    categoryElements.set(category.category_id, { cluster, row });

    const menuItem = documentRef.createElement("button");
    menuItem.type = "button";
    const menuTitle = documentRef.createElement("strong");
    menuTitle.textContent = category.title;
    const menuCount = documentRef.createElement("span");
    menuCount.textContent = `${category.film_count} 部`;
    menuItem.append(menuTitle, menuCount);
    menuItem.addEventListener("click", () => {
      const target = categoryElements.get(category.category_id).cluster;
      if (isMobile(windowRef)) {
        closeCategoryMenu(elements, { restoreFocus: false });
        focusMobileCategory(target, {
          reducedMotion: Boolean(windowRef.matchMedia?.("(prefers-reduced-motion: reduce)").matches),
        });
      } else {
        focusCategory(category, elements.viewport, layout.stage, transform);
        applyTransform(elements.stage, transform);
        closeCategoryMenu(elements);
      }
    });
    elements.menu.append(menuItem);
  }

  for (const film of catalog.films) {
    const placement = layoutById.get(film.movie_id);
    const button = documentRef.createElement("button");
    button.type = "button";
    button.className = "film-button";
    button.dataset.tier = film.tier;
    button.dataset.movieId = film.movie_id;
    button.style.left = `${placement.x}px`;
    button.style.top = `${placement.y}px`;
    button.style.width = `${placement.width}px`;
    button.style.height = `${placement.height}px`;
    button.style.rotate = `${placement.rotation}deg`;
    button.setAttribute("aria-label", `查看《${film.chinese_title || film.english_title}》電影資料`);
    button.title = `${film.chinese_title || film.english_title} · ${film.year || film.release_date}`;
    const image = documentRef.createElement("img");
    image.src = film.poster_url;
    image.alt = `${film.chinese_title || film.english_title}海報`;
    image.loading = placement.width > 72 ? "eager" : "lazy";
    image.decoding = "async";
    const fallback = documentRef.createElement("span");
    fallback.className = "poster-fallback";
    fallback.textContent = film.chinese_title || film.english_title || "海報未能顯示";
    image.addEventListener("error", () => button.classList.add("poster-missing"), { once: true });
    button.append(image, fallback);
    button.addEventListener("click", () => {
      dialogOpener = button;
      openFilm(film, elements, documentRef);
    });
    button.addEventListener("pointerenter", () => {
      renderCategoryEdges(elements.edgeCanvas, layout, film.movie_id);
    });
    button.addEventListener("pointerleave", () => {
      renderCategoryEdges(elements.edgeCanvas, layout);
    });
    button.addEventListener("focus", () => {
      renderCategoryEdges(elements.edgeCanvas, layout, film.movie_id);
    });
    button.addEventListener("blur", () => {
      renderCategoryEdges(elements.edgeCanvas, layout);
    });
    categoryElements.get(film.category_id).row.append(button);
  }

  const resetView = () => {
    Object.assign(transform, fitTransform(elements.viewport, layout.stage));
    applyTransform(elements.stage, transform);
  };
  elements.zoomIn.addEventListener("click", () => zoomAtCenter(1.18, elements, layout.stage, transform));
  elements.zoomOut.addEventListener("click", () => zoomAtCenter(1 / 1.18, elements, layout.stage, transform));
  elements.reset.addEventListener("click", resetView);
  elements.menuButton.addEventListener("click", () => toggleMenu(elements));
  elements.dialogClose.addEventListener("click", () => elements.dialog.close());
  elements.dialog.addEventListener("click", (event) => {
    if (event.target === elements.dialog) elements.dialog.close();
  });
  elements.dialog.addEventListener("close", () => {
    restoreDialogOpener(dialogOpener);
    dialogOpener = null;
  });
  elements.viewport.addEventListener("pointerdown", (event) => {
    if (event.button !== 0 || event.target.closest?.(".film-button")) return;
    drag = { pointerId: event.pointerId, x: event.clientX, y: event.clientY, originX: transform.x, originY: transform.y };
    elements.viewport.setPointerCapture?.(event.pointerId);
    elements.viewport.classList.add("is-dragging");
  });
  elements.viewport.addEventListener("pointermove", (event) => {
    if (!drag || event.pointerId !== drag.pointerId) return;
    Object.assign(transform, clampTransform({
      x: drag.originX + event.clientX - drag.x,
      y: drag.originY + event.clientY - drag.y,
      scale: transform.scale,
    }, viewportSize(elements.viewport), layout.stage));
    applyTransform(elements.stage, transform);
  });
  const endDrag = () => {
    drag = null;
    elements.viewport.classList.remove("is-dragging");
  };
  elements.viewport.addEventListener("pointerup", endDrag);
  elements.viewport.addEventListener("pointercancel", endDrag);
  elements.viewport.addEventListener("wheel", (event) => {
    if (isMobile(windowRef)) return;
    event.preventDefault();
    const rect = elements.viewport.getBoundingClientRect();
    const factor = event.deltaY < 0 ? 1.08 : 1 / 1.08;
    zoomAroundPoint(factor, event.clientX - rect.left, event.clientY - rect.top, elements, layout.stage, transform);
  }, { passive: false });
  windowRef.addEventListener("resize", resetView);
  windowRef.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (elements.dialog.open) {
      event.preventDefault();
      elements.dialog.close();
      return;
    }
    if (!elements.menu.hidden) {
      event.preventDefault();
      closeCategoryMenu(elements);
    }
  });

  resetView();
  elements.stage.setAttribute("aria-busy", "false");
  elements.status.textContent = "";
  return { ready: true, catalog, filmsById, resetView };
}

function axisBounds(viewportSizeValue, contentSize, allowance) {
  if (contentSize <= viewportSizeValue) {
    const centered = (viewportSizeValue - contentSize) / 2;
    const position = Math.min(centered, allowance);
    return { min: position, max: position };
  }
  return { min: viewportSizeValue - contentSize - allowance, max: allowance };
}

function fitTransform(viewport, stage) {
  const size = viewportSize(viewport);
  const scale = clamp(Math.min((size.width - 32) / stage.width, (size.height - 32) / stage.height), MIN_SCALE, 1);
  return clampTransform({
    x: (size.width - stage.width * scale) / 2,
    y: (size.height - stage.height * scale) / 2,
    scale,
  }, size, stage);
}

function focusCategory(category, viewport, stage, transform) {
  const size = viewportSize(viewport);
  const scale = clamp(Math.max(transform.scale, 0.72), MIN_SCALE, MAX_SCALE);
  Object.assign(transform, clampTransform({
    x: size.width / 2 - category.anchorX * scale,
    y: size.height / 2 - category.anchorY * scale,
    scale,
  }, size, stage));
}

function zoomAtCenter(factor, elements, stage, transform) {
  const size = viewportSize(elements.viewport);
  zoomAroundPoint(factor, size.width / 2, size.height / 2, elements, stage, transform);
}

function zoomAroundPoint(factor, pointX, pointY, elements, stage, transform) {
  const nextScale = clamp(transform.scale * factor, MIN_SCALE, MAX_SCALE);
  const ratio = nextScale / transform.scale;
  Object.assign(transform, clampTransform({
    x: pointX - (pointX - transform.x) * ratio,
    y: pointY - (pointY - transform.y) * ratio,
    scale: nextScale,
  }, viewportSize(elements.viewport), stage));
  applyTransform(elements.stage, transform);
}

function applyTransform(stage, transform) {
  stage.style.transform = `translate(${transform.x}px, ${transform.y}px) scale(${transform.scale})`;
}

function viewportSize(viewport) {
  const rect = viewport.getBoundingClientRect();
  return { width: rect.width, height: rect.height };
}

function openFilm(film, elements, documentRef) {
  const detail = normalizeFilmForDisplay(film);
  const poster = documentRef.createElement("div");
  poster.className = "detail-poster";
  const image = documentRef.createElement("img");
  image.src = film.poster_url;
  image.alt = `${film.chinese_title || film.english_title}海報`;
  poster.append(image);
  const tier = documentRef.createElement("p");
  tier.className = "detail-tier";
  tier.textContent = `${detail.tier} TIER · ${detail.year}`;
  const title = documentRef.createElement("h1");
  title.id = "film-title";
  title.textContent = detail.chinese_title;
  const english = documentRef.createElement("p");
  english.className = "detail-english";
  english.textContent = detail.english_title;
  const grid = documentRef.createElement("dl");
  grid.className = "detail-grid";
  const fields = [
    ["上映", detail.release_date],
    ["導演", detail.director],
    ["編劇", detail.screenwriter],
    ["演員", detail.cast],
    ["類型", detail.genre],
    ["片長", detail.runtime_minutes === "資料待補" ? detail.runtime_minutes : `${detail.runtime_minutes} 分鐘`],
    ["製作", detail.production_company],
    ["地區", detail.production_region],
  ];
  for (const [label, value] of fields) {
    const row = documentRef.createElement("div");
    const term = documentRef.createElement("dt");
    term.textContent = label;
    const description = documentRef.createElement("dd");
    description.textContent = value;
    row.append(term, description);
    grid.append(row);
  }
  elements.detail.replaceChildren(poster, tier, title, english, grid);
  elements.dialog.showModal();
  elements.dialogClose.focus();
}

function toggleMenu(elements) {
  const willOpen = elements.menu.hidden;
  elements.menu.hidden = !willOpen;
  elements.menuButton.setAttribute("aria-expanded", String(willOpen));
  if (willOpen) elements.menu.querySelector("button")?.focus();
}

export function focusMobileCategory(cluster, { reducedMotion = false } = {}) {
  cluster.setAttribute("tabindex", "-1");
  cluster.scrollIntoView({ block: "start", behavior: reducedMotion ? "auto" : "smooth" });
  cluster.focus({ preventScroll: true });
}

export function restoreDialogOpener(opener) {
  opener?.focus?.({ preventScroll: true });
}

export function closeCategoryMenu(elements, { restoreFocus = true } = {}) {
  if (elements.menu.hidden) return false;
  elements.menu.hidden = true;
  elements.menuButton.setAttribute("aria-expanded", "false");
  if (restoreFocus) elements.menuButton.focus();
  return true;
}

function isMobile(windowRef) {
  return Boolean(windowRef.matchMedia?.("(max-width: 720px)").matches);
}

function clamp(value, minimum, maximum) {
  return Math.min(maximum, Math.max(minimum, value));
}

function round(value) {
  return Math.round(value * 1000) / 1000;
}

if (typeof document !== "undefined" && typeof window !== "undefined") {
  bootstrapKnowledgeGallery();
}
