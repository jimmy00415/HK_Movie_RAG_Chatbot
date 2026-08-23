# HK Movie Knowledge Gallery Implementation Plan

> **Required subskill:** Use `superpowers:executing-plans` to implement this plan task-by-task in the existing isolated `codex/graph-atlas` worktree. Use `superpowers:test-driven-development` for every behavior change, `product-design:design-qa` before handoff, `superpowers:requesting-code-review` after implementation, and `superpowers:verification-before-completion` before claiming success.

**Goal:** Deliver a standalone local Knowledge Gallery at `/knowledge` containing exactly 100 real-poster films (50 S + 50 A) with an editorial constellation UI and a traditional-metadata detail drawer.

**Architecture:** Add a separate FastAPI factory dedicated to the Knowledge Gallery. It reads governed v1.2 Parquet data, applies a checked-in presentation taxonomy and deterministic A-tier selection, and serves same-origin local poster assets. Add an independent HTML/CSS/ES-module frontend; do not modify the Graph Atlas/Chat shell beyond shared packaging declarations. The gallery is local-only and requires explicit release and poster roots.

**Tech stack:** Python 3.11+, FastAPI, PyArrow, vanilla HTML/CSS/ES modules, Node test runner, pytest/httpx, Codex Desktop in-app browser.

**Specification:** `docs/superpowers/specs/2026-08-23-hk-movie-knowledge-gallery-design.md`

**Global constraints:** Preserve governed Parquet data; use real poster files; exactly 100 unique films; include every S-tier film and exactly 50 A-tier films; expose only traditional film metadata; no chat, article reader, graph paths, recommendations, or fabricated synopsis; fail closed on missing/malformed data; keep the final local preview process running.

---

### Task 1: Lock the backend catalog contract with failing tests

**Files:**
- Create: `tests/test_knowledge_demo.py`
- Create: `src/hk_movie_rag/knowledge_demo.py`

**Steps:**

1. Add fixture-backed tests that build a minimal release and poster root, then request `/api/knowledge/catalog`.
2. Assert the response contains exactly 100 unique films, every S-tier fixture film, exactly 50 S and 50 A, category membership, and traditional metadata only.
3. Add path-hardening and missing-poster tests for `/api/knowledge/posters/{movie_id}`.
4. Run `uv run pytest tests/test_knowledge_demo.py -q` and observe the expected import/route failure.
5. Implement the minimal standalone FastAPI factory, catalog loader, deterministic curator, and guarded poster route.
6. Run the focused pytest file until green.

### Task 2: Lock the standalone UI contract with failing tests

**Files:**
- Create: `tests/knowledge_gallery_ui_contract.mjs`
- Modify: `package.json`
- Create: `src/hk_movie_rag/static/knowledge.html`
- Create: `src/hk_movie_rag/static/knowledge.css`
- Create: `src/hk_movie_rag/static/knowledge.js`

**Steps:**

1. Add real DOM-contract tests for the standalone route assets, semantic controls, film drawer, status/error state, and absence of chat/article/graph affordances.
2. Add behavior tests for deterministic layout, transform clamping, and catalog validation using exported pure helpers.
3. Add the new test file to `npm run test:static` and run it to observe failure.
4. Implement the shell, responsive editorial constellation, pan/zoom/reset/category focus, poster selection, drawer, keyboard behavior, loading, and error states.
5. Run `npm run test:static` until green.

### Task 3: Validate the real 100-film corpus and poster delivery

**Files:**
- Modify: `src/hk_movie_rag/knowledge_demo.py`
- Modify: `tests/test_knowledge_demo.py`
- Create: `docs/knowledge-gallery-curation.md`

**Steps:**

1. Run the catalog loader against `data/release/v1.2` and the explicit local archive poster root.
2. Record the actual 100-film counts, unique IDs, category counts, year range, missing-field counts, and poster existence checks.
3. Add regression assertions for the real-release invariant: every governed S ID, 50 A IDs, 100 accessible posters.
4. Document the presentation taxonomy, deterministic A selection rule, rights/readiness boundary, and non-production status.
5. Run the focused real-data validation tests.

### Task 4: Browser implementation and design QA

**Files:**
- Modify as needed: `knowledge.html`, `knowledge.css`, `knowledge.js`
- Create: `design-qa.md`

**Steps:**

1. Start the dedicated app on a loopback port with explicit release and poster roots.
2. Open `/knowledge` in the previously selected in-app browser.
3. Capture matching desktop and mobile screenshots plus representative drawer and category-focus states.
4. Compare the source screenshot and implementation screenshot together using the design QA rubric.
5. Test pan, wheel/button zoom, reset, category focus, poster open/close, Escape, keyboard focus, loading/error behavior, and console errors.
6. Fix every P0/P1/P2 finding and repeat comparison until passed.
7. Write `design-qa.md` with evidence and the exact final line `final result: passed`.

### Task 5: Review, regression verification, and persistent preview

**Files:**
- Modify as required by review findings.

**Steps:**

1. Run focused Python and Node suites, then the full relevant regression suites.
2. Run Ruff on changed Python and package/build checks.
3. Commit the implementation on `codex/graph-atlas` so the reviewer has a stable diff.
4. Dispatch the required read-only code reviewer against the plan and base/head range.
5. Fix all Critical and Important findings, rerun affected tests, and commit fixes.
6. Re-run fresh verification: catalog invariants, poster requests, static tests, Python tests, browser core journey, mobile layout, and console.
7. Start the verified dedicated preview process on loopback and leave it running.
8. Return the clickable `/knowledge` URL first, with the local-only/non-production boundary kept concise.

