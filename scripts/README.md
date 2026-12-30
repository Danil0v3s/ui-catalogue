# scripts/

Everything used to collect and rebuild this repo. Python 3 standard library only, no installs needed. Run from the repo root.

| Order | Script | Reads | Writes |
|---:|---|---|---|
| 1 | `crawl.py raw output` | sitemaps in `raw/` | `output/pages.jsonl` (resumable) |
| 2 | `flatten.py output` | `output/pages.jsonl` | `output/*.csv` |
| 3 | `download_media.py output/pages.jsonl media` | `output/pages.jsonl` | `media/` (resumable, skips existing) |
| 3a | `crawl_app_screens.py --small` | `/api/apps/<slug>/screens` while signed in (cookie in `.pixlpin-cookie`, gitignored) | `output/app_screens/<slug>.json` (resumable) |
| 3b | `import_app_screens.py` | `output/app_screens/` | `output/app_screens.csv` |
| 3c | `download_media.py output/app_screens.csv media` | `output/app_screens.csv` | `media/apps/` |
| 3d | `build_screen_taxonomy.py` | `raw/app.html` (a saved pixlpin app page) | `data/screen_taxonomy.json`, `mcp/eval_flows.json` |
| 4 | `build_index.py .` | `output/*.csv` | `gallery/data.json` for the local gallery |
| 5 | `build_ai_index.py` | `output/*.csv` | `data/`, `media/**/meta.json`, `tags/`, `creators/` |
| 6 | `build_catalogue.py` | `gallery/data.json` | `catalogue/`, `wiki/` |

Publishing helpers:

| Script | Does |
|---|---|
| `commit_media_batches.sh` | Commits `media/` in ~900 MB batches |
| `push_each_commit.sh` | Pushes one commit at a time to stay under GitHub's 2 GB push limit |
| `publish_wiki.sh` | Rebuilds `wiki/` and pushes it to the GitHub wiki |

`crawl.py` reads only public pages listed in the sitemaps, about 3 requests a second. `crawl_app_screens.py` is the one step that needs a signed-in session: it reads the full screen lists pixlpin shows to signed-in users, one request every 3 seconds, and stops if pixlpin rate-limits it. Without `--small` it also fetches full-size links for web apps, which pixlpin limits more tightly.
