const STAGE = Object.freeze({ width: 2600, height: 1500 });
const MIN_SCALE = 0.28;
const MAX_SCALE = 1.6;
const CATEGORY_ANCHORS = Object.freeze([
  { x: 360, y: 405 },
  { x: 985, y: 360 },
  { x: 1625, y: 410 },
  { x: 2255, y: 360 },
  { x: 405, y: 1060 },
  { x: 1035, y: 1025 },
  { x: 1665, y: 1080 },
  { x: 2270, y: 1020 },
]);
const POSTER_OFFSETS = Object.freeze([
  [-285, -250], [-178, -300], [-58, -316], [74, -308], [194, -284],
  [284, -198], [300, -44], [286, 126], [218, 248], [98, 300],
  [-34, 314], [-170, 288], [-276, 208], [-306, 52],
  [302, 210], [-286, -116], [176, 324], [-160, 332],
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

export function validateCatalog(catalog) {
  if (!catalog || catalog.total !== 100 || !Array.isArray(catalog.films) || catalog.films.length !== 100) {
    throw new Error("Knowledge Gallery requires exactly 100 films");
  }
  if (!Array.isArray(catalog.categories) || catalog.categories.length !== CATEGORY_IDS.length) {
    throw new Error("Knowledge Gallery requires all eight categories");
  }
  const ids = new Set(catalog.films.map((film) => film?.movie_id));
  if (ids.has(undefined) || ids.size !== 100) {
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
    if (film.poster_url !== `/api/knowledge/posters/${film.movie_id}`) {
      throw new Error("Knowledge Gallery poster path is not canonical");
    }
  }
  return catalog;
}

export function createConstellationLayout(catalog) {
  validateCatalog(catalog);
  const categoryIndex = new Map(
    catalog.categories.map((category, index) => [category.category_id, index]),
  );
  const categories = catalog.categories.map((category, index) => {
    const anchor = CATEGORY_ANCHORS[index % CATEGORY_ANCHORS.length];
    return {
      ...category,
      x: anchor.x - 180,
      y: anchor.y - 66,
      anchorX: anchor.x,
      anchorY: anchor.y,
    };
  });
  const categorySlots = new Map(catalog.categories.map((category) => [category.category_id, 0]));
  const films = catalog.films.map((film) => {
    const index = categoryIndex.get(film.category_id);
    const anchor = CATEGORY_ANCHORS[index % CATEGORY_ANCHORS.length];
    const slot = categorySlots.get(film.category_id);
    categorySlots.set(film.category_id, slot + 1);
    const ring = Math.floor(slot / POSTER_OFFSETS.length);
    const offset = POSTER_OFFSETS[slot % POSTER_OFFSETS.length];
    const hash = stableHash(film.movie_id);
    const width = 52 + (hash % 33);
    const height = Math.round(width * 1.46);
    const x = clamp(
      Math.round(anchor.x + offset[0] * (1 + ring * 0.34) + ((hash >> 4) % 15) - 7),
      0,
      STAGE.width - width,
    );
    const y = clamp(
      Math.round(anchor.y + offset[1] * (1 + ring * 0.28) + ((hash >> 8) % 15) - 7),
      0,
      STAGE.height - height,
    );
    return {
      movie_id: film.movie_id,
      category_id: film.category_id,
      x,
      y,
      width,
      height,
      rotation: ((hash % 9) - 4) * 0.45,
    };
  });
  return { stage: { ...STAGE }, categories, films };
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
  try {
    const response = await fetchImpl("/api/knowledge/catalog", { headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error("catalog unavailable");
    catalog = validateCatalog(await response.json());
  } catch {
    elements.status.textContent = "目前無法載入策展資料，請確認本地資料與海報路徑。";
    elements.status.classList.add("is-error");
    elements.stage.setAttribute("aria-busy", "false");
    return { ready: false };
  }

  const layout = createConstellationLayout(catalog);
  const filmsById = new Map(catalog.films.map((film) => [film.movie_id, film]));
  const layoutById = new Map(layout.films.map((film) => [film.movie_id, film]));
  const categoryElements = new Map();
  const transform = { x: 0, y: 0, scale: MIN_SCALE };
  let drag = null;
  let dialogOpener = null;

  elements.count.textContent = `${catalog.total} FILMS · 50 S + 50 A`;
  elements.stage.style.width = `${layout.stage.width}px`;
  elements.stage.style.height = `${layout.stage.height}px`;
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

function stableHash(value) {
  let hash = 2166136261;
  for (const character of value) {
    hash ^= character.codePointAt(0);
    hash = Math.imul(hash, 16777619);
  }
  return hash >>> 0;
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
