# Offline Wikipedia links index

Builds a compact SQLite index over aard2 `.slob` Wikipedia dumps:

- **`docs`** — one row per article: canonical title, folded norm, volume, `(bin,item)`, and its own coordinate (lat/lon) when the article is a place.
- **`aliases`** — every ref → doc id. A `(bin,item)` slot holds the article *plus* all its redirects/aliases (43% of slots have more than one), so `Weimar` must resolve even though the slot's first ref is `Ilm-Athen`.
- **`edges`** — `(src, dst)` integer link graph. `dst = 0` means a red link.
- **`lead`** — first 240 chars of each article.

Full German Wikipedia: 3.2 M docs, 141 M edges, ~3.6 GB.
All scripts are **standard library only** — nothing to install.

## Why there are checks

An earlier build silently mislabelled 8% of articles: the canonical title was taken from an arbitrary ref instead of the page header, so `Reutlingen`, `Deutschland`, `Weimar` and `Helsinki` were absent and 9.9% of links went red. `verify_links.py` exists to make that impossible to ship again — it compares `docs.key` against the `a2-title` anchor inside the `.slob`.

## Usage

```bash
# 1. fetch dumps (RWTH Aachen aarddict mirror), resumable with progress + ETA
python3 fetch_slobs.py --lang de --dest ./slobs

# 2. build (two passes: enumerate titles, then read each article once)
python3 build_links.py --db links.db ./slobs/*.slob

# 3. indexes (edges_dst is the expensive one: ~141 M rows)
python3 build_indexes.py --db links.db

# 4. verify — do not skip
python3 verify_links.py --db links.db --lang de --slob-dir ./slobs --sample 300

# 5. query
python3 wikilinks.py --db links.db map  "Reutlingen"
python3 wikilinks.py --db links.db near "Reutlingen" --radius 25
```

## GitHub Actions

`.github/workflows/build-links.yml` runs the whole thing on a runner and uploads the DB split into <2 GB parts (the per-file artifact cap). Use it when the phone/library machines lack the RAM for the 141 M-row index sort.

## Notes

- Titles are folded with NFKD + casefold, so lookup is diacritic-insensitive (`Usti nad Orlici` finds `Ústí nad Orlicí`).
- Coordinates are stored only when the page has exactly **one** `geo:` link. List articles ("Kirchengebäude in München") carry dozens — one per listed item — and none describe the article itself.
- The dumps legitimately contain duplicate articles under different `(bin,item)` slots (vol-03 has sixty slots titled "Patrick Stewart"). The index mirrors the source rather than deduplicating.
