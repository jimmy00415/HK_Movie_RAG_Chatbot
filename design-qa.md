# Knowledge Gallery design QA

## Comparison target

- Source visual truth: `C:\Users\陈奕炜\AppData\Local\Temp\codex-clipboard-5c86968f-58a1-4176-a65c-5728cb556a11.png` (the user-supplied 2913 × 1638 desktop capture showing poster/poster, poster/copy, and poster/hero collisions and no visible node-to-theme edges).
- Visual-language reference retained from the approved direction: `C:\Users\陈奕炜\AppData\Local\Temp\codex-clipboard-a2510db2-d822-4863-aef5-03f8292ccff4.png`.
- Final rendered implementation: `C:\Users\陈奕炜\AppData\Local\Temp\knowledge-gallery-edges-audit\07-desktop-final.png` from `http://127.0.0.1:8011/knowledge`.
- Mobile evidence: `C:\Users\陈奕炜\AppData\Local\Temp\knowledge-gallery-edges-audit\06-mobile-final.png`.
- State: real 100-film catalog, all posters loaded, overview/reset state, light theme, no dialog open.

## Normalization

- Source pixels: 2913 × 1638.
- Desktop implementation pixels: 2757 × 1638. The in-app browser's maximum content capture was 2757 CSS px wide after requesting a 2913 × 1638 viewport; both artifacts were supplied together to the comparison input and normalized to the same displayed width for the full-view judgment.
- CSS viewport requested: 2913 × 1638; implementation content viewport: 2757 × 1570 below the fixed 68 px header.
- Device density: 1 CSS-pixel capture; no device frame or browser chrome was included.
- Mobile implementation: requested 390 × 844; captured content was 375 × 812 after the in-app scrollbar/chrome exclusion.

## Full-view comparison evidence

### Iteration 1

- **P1 · spacing/layout:** the source capture had multiple poster/poster collisions and posters occupying category-copy and hero-word regions. Fixed by replacing free offsets and random dimensions with a deterministic 4 × 2 theme grid, one reserved 400 × 224 copy rectangle per theme, tier-sized poster rectangles, and a 375 px orbit per category.
- **P1 · graph legibility:** the source did not visually encode the movie-to-theme relationship. Added one clipped, thin neutral edge for each of the 100 movie nodes. Edges stop at the copy and poster boundaries so they do not run through text or imagery; the active movie edge receives the accent state.
- **P2 · hero hierarchy:** posters crossed the large corner statement. Added explicit safe zones for both hero words and verified that no poster intersects them.
- Post-fix evidence: `C:\Users\陈奕炜\AppData\Local\Temp\knowledge-gallery-edges-audit\02-layout-with-edges.png`; deterministic layout tests initially exposed poster/poster and poster/copy collisions, then passed after the final orbit/stage dimensions.

### Iteration 2

- **P2 · mobile control wrapping:** at 390 px, the four-character category-index label wrapped onto two lines. Added a non-shrinking, single-line button rule.
- Post-fix evidence: `C:\Users\陈奕炜\AppData\Local\Temp\knowledge-gallery-edges-audit\06-mobile-final.png`; 100 poster buttons and 8 theme headings remain present.

## Final findings

- No actionable P0, P1, or P2 differences remain for the requested collision, edge, clarity, or responsive scope.
- **Fonts and typography:** the editorial serif/sans hierarchy is preserved; all eight category headings and descriptions remain readable, with intentional Chinese wrapping only inside their reserved copy areas. The mobile category-index label no longer wraps.
- **Spacing and layout rhythm:** the desktop live-DOM audit found zero intersections among 100 poster rectangles, 8 theme-copy rectangles, and 2 hero-word rectangles. Tablet 1024 × 768 also produced zero intersections after the stage fit transform.
- **Colors and tokens:** the ivory/black/grey system remains consistent with the approved archival direction. Edges are intentionally low-contrast neutral grey so posters remain primary; the active edge uses the existing burgundy focus token.
- **Image quality and asset fidelity:** 100/100 real local poster assets loaded, with zero failed images. Posters retain their portrait proportions and no CSS/SVG placeholder art replaces a real asset.
- **Copy and content:** the 8 approved category descriptions and exact film counts remain unchanged; no chat or article-reading controls were introduced.
- **Icons and controls:** controls remain text-labelled; no approximate custom icon or SVG artwork was added.
- **Interaction states:** category navigation, pan/zoom/reset, poster selection, traditional director/writer/actor metadata drawer, close behavior, focus-visible styling, and reduced-motion handling remain available. The mobile detail check opened `廟街皇后` and exposed director, writer, cast, genre, runtime, production, and region fields.
- **Responsive behavior:** desktop and tablet keep the graph canvas and edges; mobile intentionally becomes semantic vertical themes with horizontal poster rows and hides the dense edge canvas. This is an expected product adaptation, not fidelity drift.

## Focused-region comparison evidence

- Focused region checks were performed on the densest 21-film action cluster, both hero-word safe zones, the mobile header, and a mobile traditional-data drawer. The full-view alone was not used to judge these small areas.
- Live desktop counts: 100 film nodes, 8 theme headings, 100 canvas edges, 100 loaded posters, 0 failed posters, 0 DOM rectangle collisions.
- Tablet 1024 × 768: 100 film nodes, 8 themes, fit scale 0.295, 0 DOM rectangle collisions.
- Mobile 390 × 844: 100 film buttons, 8 themes, single-line category control, semantic poster rows, and working film drawer.

## Residual P3 polish

- On a cold reload, local poster requests can briefly show the neutral paper-colored loading surface before all 100 local assets finish. This does not block use or the final loaded composition.

## Implementation checklist

- [x] Remove poster/poster collisions.
- [x] Remove poster/category-copy and poster/hero collisions.
- [x] Draw one movie-to-theme edge for every movie.
- [x] Keep copy legible above the edge layer.
- [x] Preserve 100-film content and traditional metadata interaction.
- [x] Verify desktop, tablet, and mobile layouts.
- [x] Verify the real catalog and poster API regression suite.

final result: passed
