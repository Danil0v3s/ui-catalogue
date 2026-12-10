# UI Catalogue

**5,627 designs and 192 apps. Free, credited and in the open.**

This is a full mirror of the design catalogue sold by [pixlpin.com](https://pixlpin.com): sites, UI elements, motion, graphics, ads and real app screens, with every image and video file included.

## Why this exists

Pixlpin was announced as a paid product ([announcement on Reddit](https://www.reddit.com/r/ClaudeDesign/comments/1y7y1y9/66000_real_app_screens_mcp_so_claude_stops/)) built on work that other companies and creators made. In my view, a catalogue made from other people's work shouldn't be sold as if it were original, so here is the whole thing for free.

Nothing in here is mine or pixlpin's. Every design belongs to its creator, and every app screen belongs to the company that makes the app. Wherever the creator and the original post are known, the catalogue links to them. Please credit them, not this repo.

If you made something in here and want it removed, [open an issue](https://github.com/Danil0v3s/ui-catalogue/issues) and it will come out.

## Browse

| | |
|---|---|
| **[Catalogue](catalogue/README.md)** | Markdown pages by section and category, with previews, creators and source links |
| **[Wiki](https://github.com/Danil0v3s/ui-catalogue/wiki)** | The same catalogue as a wiki, with a sidebar |
| **[Tags](tags/README.md)** | 374 tags (Dark mode, Fintech, Hover effect, Bento grid…) with every design that uses them |
| **[Creators](creators/README.md)** | 2,919 creators, A to Z, with their designs and profile links |
| **[Data](data/README.md)** | Clean JSON / JSONL indexes for scripts and AI agents |
| **Local gallery** | Searchable, filterable grid with a video player (see below) |
| **[MCP server](mcp/README.md)** | Search and view it all from Claude, Cursor, Codex and other AI agents (see below) |

| Section | Designs |
|---|---:|
| [Sites](catalogue/Sites.md) | 2,129 |
| [UI Elements](catalogue/UI-Elements.md) | 1,644 |
| [Graphic](catalogue/Graphic.md) | 566 |
| [Motion](catalogue/Motion.md) | 520 |
| [Apps & Screenshots](catalogue/Apps-and-Screenshots.md) | 469 |
| [Ads](catalogue/Ads.md) | 299 |
| [Apps](catalogue/Apps.md) · [A–Z](catalogue/Apps-A-Z.md) | 192 apps, 66,846 screens |

## Use it from Claude, Cursor or Codex (MCP)

The catalogue comes with an [MCP server](mcp/README.md), so your AI agent can search it and look at the designs while you work. It's free, needs no account or API key, and doesn't need a clone of this 15 GB repo: just Python 3.9+.

With Claude Code:

```bash
mkdir -p ~/.local/share/ui-catalogue-mcp
curl -fsSLo ~/.local/share/ui-catalogue-mcp/server.py https://raw.githubusercontent.com/Danil0v3s/ui-catalogue/main/mcp/server.py
claude mcp add --scope user ui-catalogue -- python3 ~/.local/share/ui-catalogue-mcp/server.py
```

Then ask things like:

- *"Use ui-catalogue to show me how Duolingo, Headspace and Cal AI design their paywalls."*
- *"Walk me through Airbnb's checkout flow."*
- *"Find dark-mode fintech dashboards and show me the best three."*
- *"Make me a board of three cancel-subscription flows so I can compare them."*

The agent searches in plain language across designs, app screens and whole flows, looks at the images, and credits each one. It can also lay the results out as an HTML board you can open in a browser, or see right in the chat in apps that render HTML, such as T3 Code. **[Setup for Claude Desktop, Cursor, VS Code, Windsurf, Codex, T3 Code and Windows →](mcp/README.md#install)** Inside a clone, `.mcp.json` already registers it for Claude Code.

## For AI agents

The repo is built to be searched by agents (Claude Code, Cursor, Codex, ChatGPT and the like):

- **[MCP server](mcp/README.md)** (see [above](#use-it-from-claude-cursor-or-codex-mcp)) gives any MCP client tools to search designs, app screens and flows and look at them, Mobbin MCP style.
- **[AGENTS.md](AGENTS.md)** explains the layout, gives ready-made `jq` / `grep` / Python recipes and the attribution rules. `CLAUDE.md` points to it.
- **[llms.txt](llms.txt)** is a short map of the repo for LLMs ([llmstxt.org](https://llmstxt.org) format).
- **[data/](data/README.md)** has one clean record per design, app and screen, plus tag, creator and taxonomy indexes, with a full field reference.
- **`media/designs/<id>/meta.json`** sits next to every file, so an agent that lands in a media folder knows what it's looking at.

Example: ask your agent to *"find dark-mode fintech dashboards in ui-catalogue and show me the posters"*. It reads AGENTS.md, filters `data/designs.jsonl` and opens only the matching images.

### Local gallery

```bash
git clone https://github.com/Danil0v3s/ui-catalogue.git
cd ui-catalogue
python3 -m http.server 8765
```

Then open http://localhost:8765. You can search by title, creator or keyword, filter by section, category or video only, and use the arrow keys in the detail view.

The full clone is about 15 GB, almost all of it video. To skip the videos and get everything else (around 1 GB):

```bash
git clone --filter=blob:none --sparse https://github.com/Danil0v3s/ui-catalogue.git
cd ui-catalogue
git sparse-checkout set --no-cone '/*' '!*.mp4' '!*.webm'
```

## What's in the repo

```
AGENTS.md         guide for AI agents: layout, search recipes, attribution
llms.txt          short repo map for LLMs
data/             clean indexes: designs.jsonl, apps.jsonl, screens.jsonl, tags, creators, taxonomy
media/            13,991 images (WebP) and videos (MP4/WebM)
  designs/<id>/     one folder per design, with meta.json
  apps/<id>/        one folder per app, with meta.json
catalogue/        Markdown catalogue by section and category, with previews
tags/             one page per tag
creators/         creators A to Z
output/           raw crawl: pages.jsonl and CSVs
gallery/data.json index used by the local gallery
index.html        the local gallery
mcp/              MCP server for agents (search, browse and view designs and screens)
raw/              sitemaps the crawl started from
scripts/          everything used to build this (see scripts/README.md)
```

## Rebuilding it

The designs and the first 20 screens of each app come from pixlpin's public pages and sitemaps. The rest of the app screens come from the screen lists pixlpin loads for signed-in users (`/api/apps/<slug>/screens`), fetched with a free account.

```bash
python3 scripts/crawl.py raw output            # fetch every sitemap page (resumable)
python3 scripts/flatten.py output              # pages.jsonl -> CSVs
python3 scripts/download_media.py output/pages.jsonl media   # images and videos (resumable)
python3 scripts/build_screen_taxonomy.py       # raw/app.html -> data/screen_taxonomy.json (screen types)
python3 scripts/build_index.py .               # CSVs -> gallery/data.json
python3 scripts/build_ai_index.py              # CSVs -> data/, meta.json files, tags/, creators/
python3 scripts/build_catalogue.py             # data.json -> catalogue/ and wiki/
```

Every listed screen of every app is here. The first 20 of each app are full size; the rest are pixlpin's 480px versions. That's readable for mobile apps, but small for desktop screenshots, so the web apps' full-size screens may be added later. 68 screens that pixlpin itself fails to serve are missing.
