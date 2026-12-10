# MCP server

An [MCP](https://modelcontextprotocol.io) server that lets Claude, Cursor, Codex and other agents search this catalogue and look at the designs, in the spirit of the Mobbin MCP. It is one Python file with no dependencies (Python 3.9+), and it runs over stdio.

It works with or without a clone:

- **In a clone** (full or sparse), it reads `data/` and `media/` from disk. Images a sparse clone left out are fetched from GitHub.
- **Without a clone**, it downloads the two indexes it needs (about 18 MB) once to `~/.cache/ui-catalogue-mcp` and fetches images from GitHub when they are viewed.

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
| `list_filters` | Sections, categories, tags and screen types with counts, for exact filter values |

Every tool is read-only.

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

## Set it up

### Claude Code

Inside a clone, nothing to do: the repo's [`.mcp.json`](../.mcp.json) registers the server, and Claude Code asks you to approve it the first time.

To use it from any project:

```bash
# with a clone
claude mcp add --scope user ui-catalogue -- python3 /path/to/ui-catalogue/mcp/server.py

# without a clone
mkdir -p ~/.local/share/ui-catalogue-mcp
curl -fsSLo ~/.local/share/ui-catalogue-mcp/server.py https://raw.githubusercontent.com/Danil0v3s/ui-catalogue/main/mcp/server.py
claude mcp add --scope user ui-catalogue -- python3 ~/.local/share/ui-catalogue-mcp/server.py
```

### Claude Desktop, Cursor, Windsurf and others

Add this to the client's MCP config (`claude_desktop_config.json`, `~/.cursor/mcp.json`, …), with the absolute path to `server.py`:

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

### Codex

```toml
# ~/.codex/config.toml
[mcp_servers.ui-catalogue]
command = "python3"
args = ["/absolute/path/to/server.py"]
```

## Try it

Ask your agent things like:

- *"Find dark-mode fintech dashboards and show me the best three."*
- *"How do Duolingo, Headspace and Cal AI design their paywalls? Show me one screen from each."*
- *"Walk me through Airbnb's checkout flow."*
- *"Show me three different ways apps handle cancelling a subscription."*
- *"I like this card hover effect, find more like it."*

## Settings

| Environment variable | Default | Does |
|---|---|---|
| `UI_CATALOGUE_DIR` | the repo `server.py` sits in | Path to a clone to read from |
| `UI_CATALOGUE_REMOTE` | unset | `1` ignores any clone and reads from GitHub |
| `UI_CATALOGUE_CACHE` | `~/.cache/ui-catalogue-mcp` | Where downloaded indexes and images are kept |
| `UI_CATALOGUE_REPO` | `Danil0v3s/ui-catalogue` | GitHub repo to read from in remote mode |
| `UI_CATALOGUE_UI` | unset | `1` sends the gallery view even if the client doesn't announce MCP Apps |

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
