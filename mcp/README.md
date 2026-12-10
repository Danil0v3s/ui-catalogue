# MCP server

An [MCP](https://modelcontextprotocol.io) server that lets Claude, Cursor, Codex and other agents search this catalogue in plain language and look at the designs, in the spirit of the Mobbin MCP. It's free and needs no account, no API key and no installs beyond Python.

- **5,627 designs** (sites, UI elements, motion, graphics, ads) and **66,846 screens from 192 real apps**, each labelled with its screen type.
- **Search the way you'd ask:** *"a screen where the user picks a subscription plan"*, *"Spotify onboarding on iOS"*, *"2fa code entry"*.
- **Whole flows**, not just single screens: onboarding, checkout, cancelling a subscription.
- **The agent sees the images**, so it can compare and describe them, and credits each one.
- **One Python file** (3.9+, standard library only) that runs on your machine over stdio. No clone needed: it downloads about 18 MB of indexes once and fetches images as they're viewed.

## Quick start

You need Python 3.9 or later (`python3 --version`). Using Claude Code:

```bash
mkdir -p ~/.local/share/ui-catalogue-mcp
curl -fsSLo ~/.local/share/ui-catalogue-mcp/server.py https://raw.githubusercontent.com/Danil0v3s/ui-catalogue/main/mcp/server.py
claude mcp add --scope user ui-catalogue -- python3 ~/.local/share/ui-catalogue-mcp/server.py
```

Then start a new session and ask: *"Use ui-catalogue to show me three paywall screens from different apps."*

For other clients, see [Install](#install) below. Inside a clone of this repo you don't need any of this: the repo's [`.mcp.json`](../.mcp.json) registers the server, and Claude Code asks you to approve it the first time.

## Install

### 1. Get the server

Pick one:

- **Download the file (no clone).** One 70 KB file:

  ```bash
  mkdir -p ~/.local/share/ui-catalogue-mcp
  curl -fsSLo ~/.local/share/ui-catalogue-mcp/server.py https://raw.githubusercontent.com/Danil0v3s/ui-catalogue/main/mcp/server.py
  ```

  On Windows (PowerShell):

  ```powershell
  mkdir -Force "$env:LOCALAPPDATA\ui-catalogue-mcp"
  iwr https://raw.githubusercontent.com/Danil0v3s/ui-catalogue/main/mcp/server.py -OutFile "$env:LOCALAPPDATA\ui-catalogue-mcp\server.py"
  ```

  The first search downloads the indexes to `~/.cache/ui-catalogue-mcp` (a few seconds), then images are fetched from GitHub as they're viewed.

- **Use a clone.** Point your client at `mcp/server.py` inside it. It reads `data/` and `media/` from disk, which is fastest and works offline. A [sparse clone without videos](../README.md#local-gallery) (about 1 GB) works too: images it left out are fetched from GitHub.

Check that it loads: `python3 /path/to/server.py --check` prints the counts and exits.

### 2. Add it to your client

Every client needs the same two things: the command `python3` and the **absolute** path to `server.py`.

**Claude Code**

```bash
claude mcp add --scope user ui-catalogue -- python3 /absolute/path/to/server.py
```

`--scope user` makes it available in every project. Use `--scope project` to share it through the project's `.mcp.json` instead.

**Claude Desktop.** Settings → Developer → Edit Config opens `claude_desktop_config.json` (on macOS in `~/Library/Application Support/Claude/`, on Windows in `%APPDATA%\Claude\`). Add the server and restart Claude Desktop:

```json
{
  "mcpServers": {
    "ui-catalogue": {
      "command": "python3",
      "args": ["/absolute/path/to/server.py"]
    }
  }
}
```

**Cursor.** The same JSON in `~/.cursor/mcp.json` (every project) or `.cursor/mcp.json` (one project).

**Windsurf.** The same JSON in `~/.codeium/windsurf/mcp_config.json`.

**VS Code (Copilot agent mode).** In `.vscode/mcp.json`, note the `servers` key:

```json
{
  "servers": {
    "ui-catalogue": {
      "type": "stdio",
      "command": "python3",
      "args": ["/absolute/path/to/server.py"]
    }
  }
}
```

**Codex**

```toml
# ~/.codex/config.toml
[mcp_servers.ui-catalogue]
command = "python3"
args = ["/absolute/path/to/server.py"]
```

**T3 Code.** T3 has its own list of MCP servers, which it gives to every agent it runs, Claude or Codex. Ask any T3 agent: *"Add an MCP server named ui-catalogue that runs `python3 /absolute/path/to/server.py`."* T3 runs Claude Code and Codex underneath, so a server you set up for either of them above shows up there too. In a clone of this repo, Claude agents also load the repo's `.mcp.json`.

**Windows.** Use `"command": "py"` and `"args": ["-3", "C:\\Users\\you\\AppData\\Local\\ui-catalogue-mcp\\server.py"]`, as `python3` usually isn't on the PATH there.

### 3. Check it's connected

- In Claude Code, run `/mcp` (or `claude mcp list` in a terminal): `ui-catalogue` should show as connected, with its tools.
- In other clients, look for `ui-catalogue` in the MCP or tools settings, then ask the agent to use it.

### Update

- **No clone:** run the `curl` line again. Cached indexes aren't refreshed on their own, so also delete `~/.cache/ui-catalogue-mcp` to pick up new data.
- **Clone:** `git pull`.

### Troubleshooting

| Problem | Fix |
|---|---|
| The client says the server failed to start | Run the client's command yourself, e.g. `python3 /absolute/path/to/server.py --check`. If that works, the client probably can't find `python3`: use its full path (`which python3`, e.g. `/usr/bin/python3` or `/opt/homebrew/bin/python3`). GUI apps like Claude Desktop don't see your shell's PATH. |
| `python3: command not found` on Windows | Use `py -3` (see above) or the full path to `python.exe`. |
| Python is older than 3.9 | Install a newer Python and point the client at it. |
| The first search is slow | It's downloading the indexes once (about 18 MB). Later searches take milliseconds. |
| Images don't load without a clone | The server needs to reach `raw.githubusercontent.com`. Behind a strict proxy, use a clone instead. |
| Results look out of date | Delete `~/.cache/ui-catalogue-mcp` (see Update). |

Server logs go to stderr, prefixed `[ui-catalogue]`, so they appear in the client's MCP logs.

## Try it

Ask your agent things like:

- *"Find dark-mode fintech dashboards and show me the best three."*
- *"How do Duolingo, Headspace and Cal AI design their paywalls? Show me one screen from each."*
- *"Walk me through Airbnb's checkout flow."*
- *"Show me three different ways apps handle cancelling a subscription."*
- *"I like this card hover effect, find more like it."*
- *"I'm designing a settings page for a fintech app. Find references and tell me what they have in common."*
- *"Make me a board of three cancel-subscription flows so I can compare them."*

The agent searches, then calls `view_images` to look at the results before it answers. Name the catalogue (*"use ui-catalogue…"*) if it doesn't pick the tools up on its own.

## Tools

| Tool | Does |
|---|---|
| `search_designs` | Free-text search over 5,627 designs, filtered by section, category, tags, type (image/video) or creator |
| `get_design` | Full record for one design, with its preview image |
| `similar_designs` | Designs sharing the most tags and the category with one design |
| `search_screens` | Search 66,846 app screens by what they show ("paywall annual plan", "enter the 2fa code on Revolut"), at most 2 per app by default |
| `search_flows` | Find whole flows ("onboarding", "checkout", "cancel subscription") as runs of consecutive screens, one per app by default |
| `list_apps` | The 192 apps, with platform, screen count and main flows |
| `get_app` | One app's screens in order, with captions and screen types, so you can follow its flows |
| `view_images` | Up to 8 images at once (design ids or media paths), each labelled with its credit. Videos come back as their poster frame plus the video URL |
| `make_board` | Lays out a search's results, or screens and designs the agent picked, as an HTML board (see below) |
| `list_filters` | Sections, categories, tags and screen types with counts, for exact filter values |

Every tool is read-only except `make_board`, which writes a new HTML file each time and never overwrites one.

## How search reads a query

Queries can be written the way people ask, not only as keywords:

- **Full sentences work.** Filler words ("a screen where the user…", "show me") are dropped, and results are ranked with BM25 over the title, tags, category and description (designs) or the caption, screen type and UI elements (screens). A result has to cover most of the query, weighted by how rare each word is, so one common word can't carry it.
- **Different words for the same thing.** "2fa" also finds "verification code" and "OTP", "sign in" finds "log in", "paywall" finds "subscription", and so on. A synonym never counts for more than the word you typed.
- **Phrases stay phrases.** "sign in" doesn't match screens that only say "sign" and "in" far apart, and adjacent words that appear together rank higher.
- **App names and platforms in the query.** "Spotify onboarding on iOS" searches Spotify's mobile screens. If the app has no match, it searches every app and says so.
- **Variety.** Screen results show at most two screens per app by default, so the first page compares several apps (`max_per_app`, `one_per_app`).
- **Screen types.** Every screen carries pixlpin's screen types (Login, Checkout, Subscription and Paywall… 66 in all) and UI elements, which search uses too.

Each result says how the query was read (`interpreted`) and adds notes when it fell back to partial matches.

## Gallery view (MCP Apps)

Clients that support [MCP Apps](https://modelcontextprotocol.io/docs/extensions/apps) (the `io.modelcontextprotocol/ui` extension) show search results as an interactive gallery instead of JSON: a grid of screens or designs, flows as numbered strips, a lightbox with *More like this* and *Whole app*, and *Load more*. Picking screens shares them with the agent, and *Ask about picks* sends them as a message. Other clients get the same results as text, unchanged.

The view is [`gallery.html`](gallery.html), one file with no dependencies, served as `ui://ui-catalogue/gallery.html`. It has only been tested against a mock host, so report anything that looks off in a real client. `UI_CATALOGUE_UI=1` turns the view on for clients that don't announce the extension.

## Boards

`make_board` turns references into one HTML page you can look at, which works in every client:

- **Flows** become numbered strips, one per app, with the steps that matched the query outlined.
- **Screens and designs** become a grid with captions, screen types, credits, and links to the original post and any video.
- Clicking a picture enlarges it. The page follows the system's light or dark mode, or the host's theme when the host provides one.

The agent either re-runs a search (`tool` and the same `args`, so the board shows exactly the results it saw) or passes the screens and designs it picked (`items`). Images are embedded, so a board works offline and can be sent to someone. A board of 10 screens is about 0.5 MB; 8 long onboarding flows (133 screens) come to about 10 MB.

Boards go to `~/.cache/ui-catalogue-mcp/boards/` (`UI_CATALOGUE_BOARDS` changes this), and the tool returns the file's path. Apps that render HTML in the chat can show the board right there; T3 Code does. Elsewhere, the agent gives you the path to open in a browser. Deleting the cache to update the data also deletes your boards.

## Settings

| Environment variable | Default | Does |
|---|---|---|
| `UI_CATALOGUE_DIR` | the repo `server.py` sits in | Path to a clone to read from |
| `UI_CATALOGUE_REMOTE` | unset | `1` ignores any clone and reads from GitHub |
| `UI_CATALOGUE_CACHE` | `~/.cache/ui-catalogue-mcp` | Where downloaded indexes and images are kept |
| `UI_CATALOGUE_REPO` | `Danil0v3s/ui-catalogue` | GitHub repo to read from in remote mode |
| `UI_CATALOGUE_UI` | unset | `1` sends the gallery view even if the client doesn't announce MCP Apps |
| `UI_CATALOGUE_BOARDS` | `~/.cache/ui-catalogue-mcp/boards` | Where `make_board` writes boards |

Check what it loads with `python3 mcp/server.py --check`.

## Tests

```bash
python3 mcp/test_server.py              # end-to-end tests over stdio (under a second)
python3 mcp/stress_test.py              # stress test and integrity check (about 80 s)
python3 mcp/stress_test.py --quick      # smaller samples
python3 mcp/stress_test.py --remote     # also load-test GitHub mode with an empty cache
```

```bash
python3 mcp/eval.py                     # search quality: P@5 and hit@1 on 71 realistic queries
python3 mcp/eval.py --flows             # also score search_flows against real flows
python3 mcp/eval.py --flows --baseline 8cafbdf --chart mcp/eval.svg
                                        # compare with an older version and redraw the chart
```

![Search quality before and after](eval.svg)

The eval has 71 queries written the way people and agents ask: keywords, full sentences, words that differ from the captions, and app names. Each has a rule for which results count as relevant. Every third query is held out from tuning. Flows are scored against the 61 real flows pixlpin lists for Duolingo (web), the only app with flow ground truth, from [`eval_flows.json`](eval_flows.json).

The stress test checks that every design, app, screen and image is reachable and that counts match `data/stats.json` and `data/taxonomy.json`. It also checks that every design can be found by searching its own title, and fuzzes the tools with 20,000 calls of junk arguments. Finally, it floods the server with 10,000 pipelined requests mixed with malformed input, checking that each one is answered exactly once and that memory stays flat. Run it after rebuilding `data/`.

Typical numbers on a laptop: a cached or narrow search takes under a millisecond, a broad first-time search up to about 20 ms; paging through results reuses the ranking, so it is instant. The indexes load in about 1.5 s from a clone, or about 3 s with the first download from GitHub, and memory stays under 300 MB under load.

## Attribution

The server reminds the agent of this, and every result carries the credit: none of the work belongs to this repo. Credit `creator.name` and link `source_url` when you use a design. App screens belong to the company that makes the app.
