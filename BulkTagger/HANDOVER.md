# BulkTagger rewrite — handover

Written when work was stopped early. Read this first; everything below is verified unless marked *(unverified)*.

## 1. State in one paragraph

An audit of the existing Bulk Tagger found real defects and a design that is inverted relative to the intended
vision. A rewrite was started **alongside** the old app. Only the foundation exists: a new `bt/` Python package
with a tested, crash-safe vector store, a Stash client and a catalog cache. **Nothing is wired into the running
app.** The live server (python `scripts/serve_suite.py`, PID 37756, port 8777) and `BulkTagger/bulk.html` are
unchanged and still work exactly as before. Nothing was written to the Stash database except reversible
experiments (section 5), each restored and verified.

## 2. Decisions made (confirmed with the user)

| Topic | Decision |
|---|---|
| Parent tags | **Virtual** (Hydrus-style). Applying a tag writes only that tag. Ancestors are *implied* at display/filter time (coverage, counts, filters use the closure). Never write ancestors. Pool-by-tag should pass `depth: -1`. |
| Stack | Keep stdlib `ThreadingHTTPServer`, restructure into a package; frontend as native ES modules (no build step, no new dependencies). FastAPI was rejected: single-user LAN tool, ML work is in worker processes anyway. |
| Rollout | New UI served at `/bulk2/`, old UI untouched until parity, then swap `/bulk` -> new and move old to `/bulk/legacy`. |
| Suggestions | Never auto-apply. Show as ghost chips with confidence tiers. |

## 3. What exists now (commit it was built on: `5758b98` = legacy checkpoint)

```
BulkTagger/
  bt/__init__.py     package doc / module map
  bt/config.py       paths, STASH url (env STASH_URL), limits (MAX_POOL 20000, APPLY_CHUNK 20, MAX_GROUP_N 6000)
  bt/stash.py        Stash client: per-thread keep-alive, timeouts, typed StashError (also on GraphQL `errors`)
  bt/catalog.py      cached tags/performers/studios (5 min TTL) + ancestors() closure   [live-tested]
  bt/vectors.py      append-only numpy segment stores (clip float16[512], phash uint64, face float32[128] multi-row)
                     atomic temp+rename writes, latest-segment-wins, auto-compaction, one-time non-destructive
                     import of legacy clip_vecs.json / phash.json / face_vecs.json
  tests/test_vectors.py   10 tests (unittest). Run:  cd Stash && BT_LIVE=1 python -m unittest discover -s BulkTagger/tests -v
  data/              generated segments (gitignored). Already populated by the import check below.
```
Verified on real data: clip 1013 scanned/1013 vectors, phash 2004/2003 (1 failure remembered), face 2053 images/2057 faces
— identical to the legacy JSON counts. Legacy JSON files were not modified.

**Bug found and fixed by the tests:** segment filenames used `time.time_ns()` alone; Windows' coarse clock produced
collisions that silently overwrote segments (4 of 53 lost). Names are now `seg_<ns>_<pid>_<seq>`. Do not simplify this.

## 4. Key facts learned (these change the design)

1. **Stash applies at ~290–430 ms per image** whether via `bulkImageUpdate` or `imageUpdate` (15 imgs: 4.3 s bulk vs
   4.7 s single; 30-image REMOVE 12.9 s). Four plugins hook image updates (`setPerformersFromTags`,
   `stashdb-performer-gallery`, `tagImagesWithPerfTags`, `timestampTrade`) — probable cost. So a 500-image apply takes
   ~2.5 min. **Apply must be an async job** (single worker, chunks of ~20 images, progress polling, optimistic UI,
   re-fetch failed chunks). The old synchronous `/bulk/apply` holds an HTTP request for minutes. Worth asking the user
   whether those hooks are needed for *image* updates.
2. `bulkImageUpdate` accepts `studio_id: null` (clears studio) and `rating100: null` (clears rating) — verified.
   `tag_ids`/`performer_ids` take `{mode: ADD|REMOVE|SET, ids}` (one mode per call => max 2 calls per op).
3. Scale: 1,724,820 images; 86% no performer, 97% no studio, 96% no tags. Cached scans cover ~0.1% of the library.
4. Tags: 977 total, 185 ever used, top 21 tags = 80% of 107,671 applications; 530 roots, depth<=4, 69 multi-parent.
5. Face suggestion calibration (226 clean one-face/one-performer images, dlib 128-d vs 7,473 reference encodings):
   top-1 80.9%, top-5 90.7%, top-20 93.0%. Precision by best distance: <0.35 100% (n=14); 0.35–0.42 98% (55);
   0.42–0.48 77% (115); 0.48–0.55 58% (31). Use these as confidence tiers; 5% of performers lack a reference encoding.
6. Zero-shot CLIP (current ViT-B/32 laion2b + 122 text prompts) mean AUC 0.66 on the 10 testable tags — weak, but the
   sample is tiny and labels are sparse. A learned per-tag probe could not be tested: scikit-learn is not installed and
   the tagged corpus is not embedded yet. scipy 1.15 *is* installed (use it for clustering); no faiss/hnswlib/hdbscan/pytest.
7. Image thumbnails: Stash sends `Cache-Control: no-cache` + `Last-Modified`; the old proxy forced `no-store` and is 3x
   slower (65 ms vs 20 ms). Serve with conditional GET + `max-age`, or point `<img>` at Stash directly.
8. Stash random sort needs `random_<seed>`; `rating100: {modifier: IS_NULL}` needs a dummy `value: 0`.

## 5. Safety protocol for live Stash experiments (used, and verified restored exactly)

Pick test images with no performer/studio/rating/tags (`findImages` with `performers IS_NULL, studios IS_NULL,
tag_count EQUALS 0, sort "random_<n>"`), snapshot full state, use tag **Workflow (id 1031)** and studio **867**,
and restore in a `finally`, then assert the snapshot is identical. Hooks fire on every update, so always re-verify.

## 6. Audit findings still open (IDs referenced in code review)

Correctness: **C1** right panel is a no-op stub and only lists tags already in the pool; real tagging lives in the left
"Tags" tab. **C2** client adds direct parents, server adds full closure (moot once parents are virtual — remove
write-through in `serve_suite.tag_with_parents`/`bulk_apply` and the client lines `bulk.html:1597,1902`). **C3** client
ignores per-image `errs`. **C4** read-modify-write tag race (use ADD/REMOVE). **C5** `dist > 0` in `hash_groups`
(serve_suite.py:690) drops exact-duplicate hashes. **C6** bulk journal lines pollute Face Review's undo stack
(`image_stacks`/`handle_decision` has no `bulk` branch) — give bulk its own op log. **C7** every error returns HTTP 200;
`.catch(()=>{})` x4. **C8** unescaped `innerHTML` in >=10 places. **C9** shift-range/lasso only see rendered tiles; no autoscroll.
Efficiency: **E1** frontend calls `/bulk/groups` twice per tick (`bulk.html:831-837`). **E2** `/bulk/suggest` reparses
11 MB JSON per selection change (0.45 s). **E3** face grouping reloads 7,473x128 reference matrix + all performer names
every call (4.4 s + 0.3 s). **E5** single-link union-find chains (810/1013 in one cluster at default) — use scipy
average linkage (cache the linkage per pool; slider only calls `fcluster`). **E7/E9** JSON vectors/journal. **E8** every
selection click rebuilds 6 panels.

## 7. Remaining plan, in order

**Backend (`bt/`)** — design is settled, none of it written:
1. `labels.py` — move `CLIP_CATS`/`CLIP_LABELS` out of serve_suite.py (lines ~412–550) by script, not retyping.
2. `scan.py` + `jobs.py` — port `_phash_one/_face_one/_clip_chunk/run_scan` writing to `vectors` stores; failures go in
   `scanned`; flush every ~256 results; keep heartbeat/cancel semantics. Workers must be module-level (Windows spawn).
3. `groups.py` — phash (xor+popcount blocks, include dist 0, csgraph components), clip (scipy average linkage, cached),
   face (average linkage on faces; image -> cluster with most of its faces; cluster suggestion by mean distance + margin).
4. `suggest.py` — calibrated face tiers (table above, recomputable), cluster vote, CLIP tags by tag id; `cooccur.py` —
   tag x tag cosine from ~64k tagged images (single sparse matrix, 977x977).
5. `ops.py` — plan (one `findImages` snapshot -> per-image effects), group identical effects, chunked ADD/REMOVE calls on a
   single worker thread, own `data/ops.jsonl`, **inverse-diff undo**, partial-failure reporting.
6. `pool.py` — as old `bulk_pool` plus `size`/`mod_time`, `depth:-1` tag filter, offset/sort/limit up to 20k.
7. `app.py` — router with proper status codes, same-origin (Origin==Host) + `application/json` check on POST, static
   serving for `/bulk2/`, conditional-GET image proxy, id validation. Then in `serve_suite.py`: call `bt.app.dispatch`
   first in `do_GET/do_POST`, swap `_proxy`, delegate legacy `/bulk/scan|groups|suggest|job|apply` to `bt`, and patch
   legacy client parent write-through. serve_suite is re-imported by spawn workers — keep `bt` imports side-effect free.
8. Develop on port **8778** (`PORT` env/arg) so the user's 8777 is never broken; restart 8777 only at a milestone
   (kill PID on 8777; relaunch: `cd Stash && nohup python scripts/serve_suite.py > /tmp/serve_suite.log 2>&1 &`).

**Frontend (`app/`)** — virtualized grid (fixed row model, absolute positioning, DOM pooling; bands drawn geometrically),
central store with batched notifications, selection model over the ordered array (range across all items, marquee in
content coordinates with autoscroll, keyboard cursor), one tri-state chip component (none/some/all, "k of n", ghost =
suggested, pending = staged), left navigator = what applies to the selection, right tagger over the *whole* catalog
(pinned hotbar, frequent, recent, by-type using root tags, tree, suggested, search incl. aliases), mutex axes
(from `attribute_tag_sync` MUTEX_GROUPS), apply-on-click when a selection exists, op tray with progress + Ctrl+Z.
Then: painter (armed brush, Alt = erase, similarity brush), bucket tray (apply / hold / filter buckets), manual clusters
+ grow-cluster, browse view (lightbox + tag rail + face boxes + auto-advance), embedding map, active-learning queue.

## 8. Testing the UI

Playwright MCP failed this session with "firefox-1578 not installed" although `ms-playwright/firefox-1573` and `-1578`
both contain `firefox`; an earlier session worked by junctioning 1573 -> 1578. Check `firefox-1578/firefox/firefox.exe`
exists before blaming the app. *(not investigated)*

## 9. Do not forget

- `BulkTagger/bulk.html` is the working app; do not edit it except the two parent write-through lines when virtual
  parents land. Legacy checkpoint commit: `5758b98`.
- `data/` is regenerable but the legacy JSON files are the only other copy of the scans — never delete them.
- `serve_suite.py` also hosts Face Review and the comparison tool; do not break `/review/*` (it shares `decisions.jsonl`).
- Writes to `C:\...\Temp` exist in `serve_suite.py` (`TMP`, `save_rejects`); the user prefers nothing on C:.
