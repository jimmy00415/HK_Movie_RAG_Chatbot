# HK Movie Knowledge Gallery — Design Specification

**Date:** 2026-08-23  
**Status:** Approved by user direction  
**Reference:** Anthropic “Path to Hope” constellation layout and the user-supplied screenshot

## 1. Product decision

Build a standalone, local-first Knowledge experience that is structurally separate from Graph Atlas and Chat. The experience is an editorial constellation of exactly 100 Hong Kong films: all 50 S-tier films plus 50 curated A-tier films. It is a visual discovery surface, not a chatbot, article reader, or technical graph explorer.

## 2. Audience and job

The demo is for a stakeholder who wants to understand the breadth and character of Hong Kong cinema at a glance, then inspect the conventional credits of any film without leaving the visual map.

Primary journey:

1. Open the Knowledge Gallery directly.
2. Scan large editorial category statements and surrounding real film posters.
3. Pan or zoom the constellation.
4. Select a poster.
5. Read traditional metadata in a focused film drawer.
6. Close the drawer and continue exploring.

## 3. Information architecture

The route is a dedicated application surface:

- `/knowledge` — standalone gallery shell.
- `/api/knowledge/catalog` — exactly 100 curated film records and category copy.
- `/api/knowledge/posters/{movie_id}` — same-origin, local-only poster delivery with a strict ID contract.
- `/health` — local process health.

The page must not expose Chat, Graph Atlas controls, paths, recommendations, evidence, citations, article links, or article-reading affordances.

## 4. Curation contract

- Include every S-tier film in the governed v1.2 release.
- Add exactly 50 A-tier films.
- Admit only films with a real local poster and minimally useful traditional metadata.
- Select A-tier films deterministically to balance category breadth and time coverage.
- Present exactly 100 unique movie IDs.
- Keep tier visible in the detail drawer but subordinate to film identity.

The presentation taxonomy is editorial and local to this product. It does not overwrite the governed source data. Categories describe recognizable film traditions and the visual/cultural character of each cluster. A movie appears in one primary gallery category even when its source genres overlap.

## 5. Visual direction

Match the reference’s editorial confidence rather than the existing dashboard design:

- warm ivory paper-like background;
- high-contrast black display serif for the title and category statements;
- quiet sans-serif for controls, metadata, and supporting copy;
- irregular poster constellations with deliberate scale variation;
- generous negative space and very light connectors;
- no dashboard cards, side navigation, chat input, technical badges, or dense toolbars;
- minimal chrome: title, count, category jump menu, zoom controls, reset control, and a help hint;
- one right-side detail drawer with a large poster and traditional credits.

Desktop uses a navigable oversized canvas. Tablet preserves the constellation with reduced density. Mobile changes to an editorial category list with horizontally scrollable poster rows so text and controls remain usable.

## 6. Interaction specification

- Drag empty canvas space to pan.
- Mouse wheel or zoom buttons scale the canvas within safe limits.
- “Reset” returns to the authored overview.
- Category menu focuses a category and closes after selection.
- Poster click or keyboard activation opens the detail drawer.
- Escape closes the drawer or open menu.
- Focus is visible; every poster is a semantic button with an accessible label.
- Reduced-motion preference disables animated transitions.

## 7. Film drawer data

The drawer contains only traditional film information:

- Chinese and English title;
- release year/date;
- director;
- screenwriter;
- cast;
- genre;
- runtime;
- production company;
- production region;
- S/A tier.

Missing values render as `資料待補` instead of being fabricated. No generated synopsis is shown.

## 8. Data and poster safety

- Read release Parquet files without mutating them.
- Resolve poster files only from an explicit local poster root.
- Normalize and validate movie IDs before resolving paths.
- Never accept arbitrary file paths from requests.
- Return image bytes with `nosniff`, no-store caching, and a restrictive CSP for the app shell.
- Fail closed when release data or poster assets are absent or malformed.

## 9. Success criteria

- Direct `/knowledge` link opens a visually complete gallery, not the chatbot.
- Catalog returns exactly 50 S + 50 A, all unique, all with real posters.
- The 50 governed S-tier IDs are all present.
- Category descriptions and poster clusters are visible at the overview state.
- Selecting representative films opens correct traditional metadata.
- Pan, zoom, reset, category focus, drawer close, keyboard access, desktop, and mobile layouts work.
- Existing Graph Atlas and static tests continue to pass.
- Browser console has no uncaught errors in the verified core journey.

## 10. Explicit non-goals

- Public deployment or production authorization.
- Chat/RAG question answering.
- Knowledge-graph path search or graph editing.
- Recommendations.
- Article reading or editorial essays.
- Altering source tiers, taxonomy, poster rights, or release authority.

