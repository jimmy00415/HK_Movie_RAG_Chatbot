# Knowledge Gallery curation and readiness note

## Curated product layer

The Knowledge Gallery is a presentation layer over the governed v1.2 release. It does not rewrite `movies.parquet`, `movie_tiers.parquet`, the release manifest, source genres, poster authority, or rights status.

The gallery contract is exactly 100 unique films:

- all 50 poster-ready S-tier records;
- 50 poster-ready A-tier records;
- one primary editorial category per film;
- traditional movie metadata only.

## Deterministic A-tier selection

The app first admits only A-tier records with a canonical local poster filename and a valid movie ID. It assigns each candidate to a gallery category from source genre/title signals, then repeatedly fills the currently smallest category. Within a category it prefers records with the most complete conventional metadata, then the most recent release year, then canonical movie ID. This makes the result reproducible for a fixed release and poster archive while keeping the 100-film view broad enough to explore.

Category assignment is editorial navigation, not a new governed taxonomy. The eight category statements are:

1. 江湖有多遠？
2. 身體如何說故事？
3. 城市的暗面在哪裡？
4. 香港怎樣笑？
5. 相遇之後留下甚麼？
6. 現實可以被推多遠？
7. 千禧之後，香港如何入鏡？
8. 一座城市如何記住自己？

## Verified local snapshot — 2026-08-23

Validation inputs:

- release: `data/release/v1.2` in the isolated Graph Atlas worktree;
- poster archive: explicit local archive root containing the reviewed `1-1500posters`, `posters1`, and `posters/posters` directories.

Observed result:

- total films: 100;
- tier counts: S 50, A 50;
- unique IDs: 100;
- year range: 1970–2021;
- category counts: action 21, comedy 13, crime 13, romance 13, new century 13, city 12, wuxia 11, fantasy 4;
- missing director: 0;
- missing cast: 0;
- missing screenwriter: 0;
- missing runtime: 0;
- missing production company: 0;
- same-origin poster responses returning HTTP 200: 100/100.

## Rights and deployment boundary

The project owner confirmed on 2026-08-23 that the exact curated 100-film Gallery and its reviewed posters may be published anonymously at `https://motionexpai.com/knowledge/`. That approval is recorded without secrets or legal-document contents in `src/hk_movie_rag/authorities/knowledge_gallery_publication_authority_v1.json`. The strict loader accepts only an active `public_anonymous` authority for that exact surface, selected film-ID list, and SHA-256 poster mapping; any missing, stale, mismatched, or malformed authority fails closed.

This public publication authority neither rewrites the source release nor changes its source rights status. The existing local Gallery runtime boundary remains: its factory requires an explicit local-demo flag plus explicit release and poster roots, rejects Cloud Run (`K_SERVICE`) execution, and serves posters with no-store and nosniff headers. Public routing and deployment remain separate work from this persisted authority.
