# Knowledge Gallery design QA

## Source and scope

- Visual reference: user-supplied Anthropic “Path to Hope” screenshot at `C:\Users\陈奕炜\AppData\Local\Temp\codex-clipboard-a2510db2-d822-4863-aef5-03f8292ccff4.png`.
- Implementation: `http://127.0.0.1:8011/knowledge` served from the isolated `codex/graph-atlas` worktree.
- Required product differences: real portrait movie posters replace abstract tiles; eight Hong Kong film categories replace five AI themes; selecting a poster opens traditional film metadata, not an article; no connectors are drawn because the current product groups films editorially and must not imply unsupported relationships.

## Comparison passes

The source and implementation were inspected together at the same 2048 × 1101 viewport in three comparison passes.

### Pass 1 findings and fixes

- **P1 · typography/readability:** category headings, descriptions, and counts were too small after the authored stage was fit into the viewport. Increased the display and supporting type scales while retaining the reference’s serif/sans hierarchy.
- **P1 · spacing/layout:** several posters occupied the central reading area of a category. Re-authored the constellation anchors and poster offsets into eight bounded but irregular perimeter clusters, leaving a readable center for each category statement.
- **P2 · hero hierarchy:** the large corner words competed with posters. Adjusted stacking and placement so they remain dominant anchors while posters stay visible.

### Pass 2 findings and fixes

- **P2 · image quality:** a temporary paper-colored masking treatment caused poster-edge halos and partial fades. Removed it entirely and solved the collision at layout level.
- **P2 · mobile typography:** the large hero phrase wrapped at awkward character boundaries. Reduced the mobile display scale and set a deliberate single-line treatment.
- **P2 · accessibility:** choosing or dismissing the category menu could leave focus inside the hidden menu. Closing now restores focus to the menu trigger.

### Final visual assessment

- **Fidelity:** warm archival surface, black editorial serif hierarchy, widely distributed image constellation, large corner phrase, quiet controls, and sparse chrome match the reference’s intended visual language. Portrait posters and the omission of unsupported connector lines are intentional product adaptations.
- **Spacing/layout:** eight category centers remain readable; 100 poster assets are distributed around them without masking artifacts. Fixed controls remain inside the viewport.
- **Typography:** display and supporting type remain legible at the verified overview scale; long Chinese category titles wrap cleanly.
- **Color:** restrained ivory/black/grey palette keeps real poster color as the primary visual accent; contrast is sufficient for controls and metadata.
- **Imagery:** 100/100 gallery posters are real local film assets. Images preserve aspect ratio with cover cropping and have an explicit text fallback only on load failure.
- **Icons:** the design uses clear text-labelled controls rather than substitute symbols or custom SVG/CSS icon art.
- **States/interactions:** loading, controlled failure, poster hover/focus, category menu, category focus, pan, wheel/button zoom, reset, film drawer, backdrop close, close button, and Escape behavior are implemented.

## Responsive and accessibility evidence

- Desktop 2048 × 1101: 100 film buttons, 8 category statements, successful zoom/reset/category focus, complete metadata drawer, no article links.
- Tablet 1024 × 768: body width equals viewport width, all 100 films remain present, stage fit is valid, drawer remains 510 px, and panning changes the stage transform.
- Mobile 390 × 844: document width remains within the viewport; canvas transforms are disabled; zoom controls are hidden; categories become vertical sections with horizontally scrollable 112 × 164 poster rows; the hero is single-line; menu and drawer both close with Escape.
- Keyboard: every poster is a semantic button with an accessible film-specific label; visible focus styling is present; menu focus returns to its opener.
- Motion: reduced-motion media query removes meaningful transition duration.
- Console: final desktop journey produced zero browser warnings or errors.

## Remaining boundary

This pass verifies a complete local stakeholder demo. It does not clear poster rights for public publication and does not claim public deployment or production readiness.

final result: passed
