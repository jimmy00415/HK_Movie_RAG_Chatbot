import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import {
  bootstrapKnowledgeGallery,
  clampTransform,
  closeCategoryMenu,
  createCategoryEdges,
  createConstellationLayout,
  focusMobileCategory,
  normalizeFilmForDisplay,
  renderCategoryEdges,
  restoreDialogOpener,
  validateCatalog,
} from "../src/hk_movie_rag/static/knowledge.js";

const html = await readFile(
  new URL("../src/hk_movie_rag/static/knowledge.html", import.meta.url),
  "utf8",
);
const css = await readFile(
  new URL("../src/hk_movie_rag/static/knowledge.css", import.meta.url),
  "utf8",
);
const javascript = await readFile(
  new URL("../src/hk_movie_rag/static/knowledge.js", import.meta.url),
  "utf8",
);

function catalogFixture({ localPosters = false } = {}) {
  const categoryIds = [
    "wuxia",
    "action",
    "crime",
    "comedy",
    "romance",
    "fantasy",
    "new_century",
    "city",
  ];
  const films = Array.from({ length: 100 }, (_, index) => ({
    movie_id: `movie_${index}`,
    chinese_title: `電影${index}`,
    english_title: `Film ${index}`,
    release_date: `${1970 + (index % 50)}-01-01`,
    year: `${1970 + (index % 50)}`,
    production_region: "香港",
    director: `導演${index}`,
    screenwriter: `編劇${index}`,
    cast: `演員${index}`,
    genre: "劇情",
    runtime_minutes: "100",
    production_company: "測試片廠",
    tier: index < 50 ? "S" : "A",
    category_id: categoryIds[index % categoryIds.length],
    poster_url: localPosters
      ? `/api/knowledge/posters/movie_${index}`
      : `posters/movie_${index}.0123456789ab.jpg`,
  }));
  return {
    title: "香港電影，如何被看見？",
    subtitle: "100 部電影，八種觀看香港的方法",
    total: 100,
    categories: categoryIds.map((category_id, index) => ({
      category_id,
      title: `分類${index}`,
      description: `分類描述${index}`,
      film_count: films.filter((film) => film.category_id === category_id).length,
    })),
    films,
  };
}

function realDistributionFixture() {
  const catalog = catalogFixture();
  const counts = [11, 21, 13, 13, 13, 4, 13, 12];
  let cursor = 0;
  for (let categoryIndex = 0; categoryIndex < catalog.categories.length; categoryIndex += 1) {
    const category = catalog.categories[categoryIndex];
    category.film_count = counts[categoryIndex];
    for (let count = 0; count < counts[categoryIndex]; count += 1) {
      catalog.films[cursor].category_id = category.category_id;
      cursor += 1;
    }
  }
  return catalog;
}

function rectanglesOverlap(left, right, gap = 0) {
  return left.x < right.x + right.width + gap
    && left.x + left.width + gap > right.x
    && left.y < right.y + right.height + gap
    && left.y + left.height + gap > right.y;
}

test("standalone markup exposes the complete gallery journey without chat or article controls", () => {
  for (const marker of [
    'id="knowledge-viewport"',
    'id="knowledge-stage"',
    'id="edge-layer"',
    'id="category-menu"',
    'id="zoom-in"',
    'id="zoom-out"',
    'id="reset-view"',
    'id="film-dialog"',
    'id="film-detail"',
    'id="gallery-status"',
    'src="/static/knowledge.js"',
  ]) {
    assert.match(html, new RegExp(marker));
  }
  assert.doesNotMatch(html, /chat-panel|question-form|read article|閱讀文章|graph-panel/i);
  assert.match(css, /@media\s*\(max-width:\s*720px\)/);
  assert.match(css, /prefers-reduced-motion/);
  assert.match(css, /:focus-visible/);
});

test("the shared gallery script loads the catalog URL from HTML metadata", async () => {
  assert.match(
    html,
    /<meta\s+name="knowledge-catalog"\s+content="\/api\/knowledge\/catalog">/,
  );
  const requestedUrls = [];
  const meta = { getAttribute: (name) => name === "content" ? "catalog.abc123.json" : null };
  const status = { textContent: "", classList: { add() {} } };
  const stage = { setAttribute() {} };
  const documentRef = {
    querySelector(selector) {
      if (selector === 'meta[name="knowledge-catalog"]') return meta;
      if (selector === "#gallery-status") return status;
      if (selector === "#knowledge-stage") return stage;
      return null;
    },
  };
  await bootstrapKnowledgeGallery({
    documentRef,
    windowRef: {},
    fetchImpl: async (url) => {
      requestedUrls.push(url);
      return { ok: false };
    },
  });
  assert.deepEqual(requestedUrls, ["catalog.abc123.json"]);
});

test("poster URL policy follows local or public catalog context without API literals", () => {
  const localCatalogUrl = "/api/knowledge/catalog";
  assert.match(
    html,
    new RegExp(`<meta\\s+name="knowledge-catalog"\\s+content="${localCatalogUrl}">`),
  );
  assert.doesNotMatch(javascript, /\/api\/knowledge/);
  assert.doesNotMatch(javascript, /\b(?:https?|ftp):\/\//i);
  assert.doesNotMatch(javascript, /["'`]\/\/[^"'`\r\n]/);
  assert.doesNotMatch(javascript, /["'`][^"'`\r\n]*\/\.\.\//);

  const local = catalogFixture({ localPosters: true });
  assert.equal(validateCatalog(local, { catalogUrl: localCatalogUrl }), local);
  assert.throws(
    () => validateCatalog(local, { catalogUrl: "catalog.0123456789ab.json" }),
    /poster path/i,
  );
});

test("public catalog mode accepts hashed posters and rejects unsafe poster URLs", () => {
  const catalogUrl = "catalog.0123456789ab.json";
  for (const extension of ["jpg", "png", "webp"]) {
    const catalog = catalogFixture();
    catalog.films[0].poster_url = `posters/movie_0.0123456789ab.${extension}`;
    assert.equal(validateCatalog(catalog, { catalogUrl }), catalog);
  }

  for (const unsafeUrl of [
    "/api/knowledge/posters/movie_0",
    "/posters/movie_0.0123456789ab.jpg",
    "https://example.invalid/movie_0.0123456789ab.jpg",
    "//example.invalid/movie_0.0123456789ab.jpg",
    "../posters/movie_0.0123456789ab.jpg",
    "posters/../movie_0.0123456789ab.jpg",
    "posters/movie_0.0123456789ab.jpeg",
  ]) {
    const catalog = catalogFixture();
    catalog.films[0].poster_url = unsafeUrl;
    assert.throws(() => validateCatalog(catalog, { catalogUrl }), /poster path/i);
  }
});

test("catalog validation rejects count drift, duplicate IDs, and tier drift", () => {
  const valid = catalogFixture();
  assert.equal(validateCatalog(valid), valid);

  const wrongTotal = structuredClone(valid);
  wrongTotal.total = 99;
  assert.throws(() => validateCatalog(wrongTotal), /100 films/i);

  const duplicate = structuredClone(valid);
  duplicate.films[99].movie_id = duplicate.films[0].movie_id;
  assert.throws(() => validateCatalog(duplicate), /unique/i);

  const tierDrift = structuredClone(valid);
  tierDrift.films[0].tier = "A";
  assert.throws(() => validateCatalog(tierDrift), /50 S.*50 A/i);

  const missingCategory = structuredClone(valid);
  missingCategory.categories.pop();
  assert.throws(() => validateCatalog(missingCategory), /eight categories/i);
});

test("mobile category focus scrolls and focuses the selected semantic cluster", () => {
  const calls = [];
  const cluster = {
    setAttribute(name, value) { calls.push(["attribute", name, value]); },
    scrollIntoView(options) { calls.push(["scroll", options]); },
    focus(options) { calls.push(["focus", options]); },
  };

  focusMobileCategory(cluster);

  assert.deepEqual(calls, [
    ["attribute", "tabindex", "-1"],
    ["scroll", { block: "start", behavior: "smooth" }],
    ["focus", { preventScroll: true }],
  ]);

  calls.length = 0;
  focusMobileCategory(cluster, { reducedMotion: true });
  assert.deepEqual(calls[1], ["scroll", { block: "start", behavior: "auto" }]);
  assert.match(css, /\.category-cluster\s*\{[^}]*scroll-margin-top:\s*80px/s);
});

test("mobile category index stays legible on one line", () => {
  assert.match(css, /\.header-button\s*\{[^}]*white-space:\s*nowrap/s);
  assert.match(css, /@media\s*\(max-width:\s*720px\)[\s\S]*?\.header-button\s*\{[^}]*flex:\s*0\s+0\s+auto/s);
});

test("overlay focus restoration is conditional and returns to the film opener", () => {
  let menuFocuses = 0;
  const elements = {
    menu: { hidden: true },
    menuButton: {
      setAttribute() {},
      focus() { menuFocuses += 1; },
    },
  };

  assert.equal(closeCategoryMenu(elements), false);
  assert.equal(menuFocuses, 0);
  elements.menu.hidden = false;
  assert.equal(closeCategoryMenu(elements), true);
  assert.equal(menuFocuses, 1);

  let openerFocuses = 0;
  restoreDialogOpener({ focus(options) {
    openerFocuses += 1;
    assert.deepEqual(options, { preventScroll: true });
  } });
  assert.equal(openerFocuses, 1);
});

test("constellation layout is deterministic, complete, and remains inside the authored stage", () => {
  const catalog = catalogFixture();
  const first = createConstellationLayout(catalog);
  const second = createConstellationLayout(structuredClone(catalog));

  assert.deepEqual(first, second);
  assert.equal(first.stage.width, 3360);
  assert.equal(first.stage.height, 2200);
  assert.equal(first.categories.length, 8);
  assert.equal(first.films.length, 100);
  for (const film of first.films) {
    assert.equal(film.x >= 0 && film.x + film.width <= first.stage.width, true);
    assert.equal(film.y >= 0 && film.y + film.height <= first.stage.height, true);
    assert.equal(film.width >= 52 && film.width <= 84, true);
    assert.equal(film.height > film.width, true);
  }
});

test("real category distribution has no poster or theme-copy collisions", () => {
  const layout = createConstellationLayout(realDistributionFixture());

  for (let leftIndex = 0; leftIndex < layout.films.length; leftIndex += 1) {
    const left = layout.films[leftIndex];
    for (let rightIndex = leftIndex + 1; rightIndex < layout.films.length; rightIndex += 1) {
      const right = layout.films[rightIndex];
      assert.equal(
        rectanglesOverlap(left, right, 8),
        false,
        `poster collision: ${left.movie_id} with ${right.movie_id}`,
      );
    }
    const category = layout.categories.find((candidate) => candidate.category_id === left.category_id);
    assert.equal(
      rectanglesOverlap(left, {
        x: category.x,
        y: category.y,
        width: category.copyWidth ?? 360,
        height: category.copyHeight ?? 200,
      }, 12),
      false,
      `theme-copy collision: ${left.movie_id} with ${left.category_id}`,
    );
  }
});

test("hero words occupy explicit safe zones outside every movie node", () => {
  const layout = createConstellationLayout(realDistributionFixture());

  assert.deepEqual(layout.landmarks.map((landmark) => landmark.id), [
    "stage-word-first",
    "stage-word-last",
  ]);
  for (const film of layout.films) {
    for (const landmark of layout.landmarks) {
      assert.equal(
        rectanglesOverlap(film, landmark, 16),
        false,
        `hero-word collision: ${film.movie_id} with ${landmark.id}`,
      );
    }
  }
});

test("every movie node has one finite edge clipped between its theme and poster", () => {
  const layout = createConstellationLayout(realDistributionFixture());
  const edges = createCategoryEdges(layout);

  assert.equal(edges.length, 100);
  assert.equal(new Set(edges.map((edge) => edge.movie_id)).size, 100);
  for (const edge of edges) {
    const film = layout.films.find((candidate) => candidate.movie_id === edge.movie_id);
    const category = layout.categories.find((candidate) => candidate.category_id === edge.category_id);
    assert.equal(film.category_id, category.category_id);
    assert.equal(
      [edge.startX, edge.startY, edge.endX, edge.endY].every(Number.isFinite),
      true,
    );
    assert.equal(
      pointTouchesRectangle(edge.startX, edge.startY, {
        x: category.x,
        y: category.y,
        width: category.copyWidth,
        height: category.copyHeight,
      }),
      true,
      `theme edge is not clipped: ${edge.movie_id}`,
    );
    assert.equal(
      pointTouchesRectangle(edge.endX, edge.endY, film),
      true,
      `poster edge is not clipped: ${edge.movie_id}`,
    );
  }
});

test("edge highlighting redraws without reallocating the full canvas", () => {
  const layout = createConstellationLayout(realDistributionFixture());
  let widthWrites = 0;
  let heightWrites = 0;
  const context = {
    beginPath() {},
    clearRect() {},
    lineTo() {},
    moveTo() {},
    stroke() {},
  };
  const canvas = {
    _width: 0,
    _height: 0,
    style: {},
    get width() { return this._width; },
    set width(value) { this._width = value; widthWrites += 1; },
    get height() { return this._height; },
    set height(value) { this._height = value; heightWrites += 1; },
    getContext() { return context; },
  };

  renderCategoryEdges(canvas, layout);
  renderCategoryEdges(canvas, layout, layout.films[0].movie_id);

  assert.equal(widthWrites, 1);
  assert.equal(heightWrites, 1);
});

function pointTouchesRectangle(x, y, rectangle) {
  const epsilon = 0.01;
  const withinX = x >= rectangle.x - epsilon && x <= rectangle.x + rectangle.width + epsilon;
  const withinY = y >= rectangle.y - epsilon && y <= rectangle.y + rectangle.height + epsilon;
  const onHorizontal = Math.abs(y - rectangle.y) <= epsilon
    || Math.abs(y - (rectangle.y + rectangle.height)) <= epsilon;
  const onVertical = Math.abs(x - rectangle.x) <= epsilon
    || Math.abs(x - (rectangle.x + rectangle.width)) <= epsilon;
  return withinX && withinY && (onHorizontal || onVertical);
}

test("transform clamping preserves usable zoom bounds and prevents losing the stage", () => {
  assert.deepEqual(
    clampTransform(
      { x: 5000, y: -5000, scale: 9 },
      { width: 1200, height: 700 },
      { width: 2600, height: 1500 },
    ),
    { x: 280, y: -2100, scale: 1.6 },
  );
  assert.deepEqual(
    clampTransform(
      { x: -9000, y: 9000, scale: 0.05 },
      { width: 1200, height: 700 },
      { width: 2600, height: 1500 },
    ),
    { x: 160, y: 140, scale: 0.28 },
  );
});

test("traditional detail normalization never fabricates missing data", () => {
  const film = catalogFixture().films[0];
  film.director = "";
  film.cast = null;
  const detail = normalizeFilmForDisplay(film);

  assert.equal(detail.director, "資料待補");
  assert.equal(detail.cast, "資料待補");
  assert.equal(detail.chinese_title, "電影0");
  assert.equal("synopsis" in detail, false);
  assert.equal("article_url" in detail, false);
});
