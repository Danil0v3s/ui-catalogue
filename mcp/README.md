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
| `search_screens` | Search 66,846 app screens by what they show ("paywall annual plan", "two-factor code"), optionally one per app |
| `list_apps` | The 192 apps, with platform, screen count and main flows |
| `get_app` | One app's screens in order, with captions, so you can follow its flows |
| `view_images` | Up to 8 images at once (design ids or media paths), each labelled with its credit. Videos come back as their poster frame plus the video URL |
| `list_filters` | Sections, categories and tags with counts, for exact filter values |

Every tool is read-only.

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
- *"I like this card hover effect, find more like it."*

## Settings

| Environment variable | Default | Does |
|---|---|---|
| `UI_CATALOGUE_DIR` | the repo `server.py` sits in | Path to a clone to read from |
| `UI_CATALOGUE_REMOTE` | unset | `1` ignores any clone and reads from GitHub |
| `UI_CATALOGUE_CACHE` | `~/.cache/ui-catalogue-mcp` | Where downloaded indexes and images are kept |
| `UI_CATALOGUE_REPO` | `Danil0v3s/ui-catalogue` | GitHub repo to read from in remote mode |

Check what it loads with `python3 mcp/server.py --check`.

## Tests

```bash
python3 mcp/test_server.py              # end-to-end tests over stdio (under a second)
python3 mcp/stress_test.py              # stress test and integrity check (about 40 s)
python3 mcp/stress_test.py --quick      # smaller samples
python3 mcp/stress_test.py --remote     # also load-test GitHub mode with an empty cache
```

The stress test checks that every design, app, screen and image is reachable and that counts match `data/stats.json` and `data/taxonomy.json`. It also checks that every design can be found by searching its own title, and fuzzes the tools with 20,000 calls of junk arguments. Finally, it floods the server with 10,000 pipelined requests mixed with malformed input, checking that each one is answered exactly once and that memory stays flat. Run it after rebuilding `data/`.

Typical numbers on a laptop: a call takes about 0.3 ms round trip; the server handles about 2,000 requests a second; the indexes load in 0.4 s from a clone, or in about 2 s with the first download from GitHub; memory is about 150 MB.

## Attribution

The server reminds the agent of this, and every result carries the credit: none of the work belongs to this repo. Credit `creator.name` and link `source_url` when you use a design. App screens belong to the company that makes the app.
