import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import {
  clampTransform,
  closeCategoryMenu,
  createConstellationLayout,
  focusMobileCategory,
  normalizeFilmForDisplay,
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

function catalogFixture() {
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
    poster_url: `/api/knowledge/posters/movie_${index}`,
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

test("standalone markup exposes the complete gallery journey without chat or article controls", () => {
  for (const marker of [
    'id="knowledge-viewport"',
    'id="knowledge-stage"',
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
  assert.equal(first.stage.width, 2600);
  assert.equal(first.stage.height, 1500);
  assert.equal(first.categories.length, 8);
  assert.equal(first.films.length, 100);
  for (const film of first.films) {
    assert.equal(film.x >= 0 && film.x + film.width <= first.stage.width, true);
    assert.equal(film.y >= 0 && film.y + film.height <= first.stage.height, true);
    assert.equal(film.width >= 52 && film.width <= 84, true);
    assert.equal(film.height > film.width, true);
  }
});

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
