#!/usr/bin/env python3
"""UI Catalogue MCP server.

Search 5,600+ designs and 66,000+ captioned app screens and let the model look
at them, in the spirit of the Mobbin MCP. Python 3.9+ standard library only.

Runs over stdio (newline-delimited JSON-RPC, as the MCP spec describes).

Data source, in order:
  1. A local clone: the repo this file sits in, or UI_CATALOGUE_DIR.
     Media missing from a sparse clone is fetched from GitHub.
  2. Otherwise GitHub: the indexes are downloaded once to a cache directory
     (UI_CATALOGUE_CACHE, default ~/.cache/ui-catalogue-mcp) and images are
     fetched on demand. No clone needed.

    python3 mcp/server.py            # serve over stdio
    python3 mcp/server.py --check    # load the data, print counts, exit
"""

import base64
import json
import os
import re
import sys
import threading
import urllib.request
from pathlib import Path

SERVER_NAME = "ui-catalogue"
SERVER_VERSION = "1.0.0"
PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
REPO_SLUG = os.environ.get("UI_CATALOGUE_REPO", "Danil0v3s/ui-catalogue")
RAW_BASE = f"https://raw.githubusercontent.com/{REPO_SLUG}/main/"
USER_AGENT = f"{SERVER_NAME}-mcp/{SERVER_VERSION}"

MAX_LIMIT = 50
MAX_IMAGES = 8
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MEDIA_PATH_RE = re.compile(r"^media/(designs|apps)/[A-Za-z0-9]+/[A-Za-z0-9._-]+\.(webp|png|jpe?g|gif)$")
IMAGE_MIME = {"webp": "image/webp", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif"}

INSTRUCTIONS = """\
UI Catalogue: a free design reference library. 5,627 designs (sites, UI elements, motion, graphics, ads, app shots; images and videos) and 192 real apps with 66,846 captioned screens.

Typical flow:
- Designs: search_designs (free text plus section/category/tag filters; list_filters gives valid values), then view_images on the ids you want to look at. similar_designs finds more like one you liked.
- App screens: search_screens finds screens by what they show across every app ("checkout", "paywall", "empty state"). list_apps and get_app browse one app's screens in order, which shows its flows. Pass screen paths to view_images.
- Look before you recommend: descriptions and captions are good, but view_images shows the real thing. Videos are viewed through their poster frame; give the user the video url to watch it.

Attribution: none of this work belongs to the catalogue. When you use or cite a design, credit creator.name and link source_url (or creator.url). App screens belong to the company that makes the app."""


def log(*args):
    print(f"[{SERVER_NAME}]", *args, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- data source

def _find_local_root():
    candidates = []
    if os.environ.get("UI_CATALOGUE_DIR"):
        candidates.append(Path(os.environ["UI_CATALOGUE_DIR"]).expanduser())
    candidates.append(Path(__file__).resolve().parent.parent)
    for c in candidates:
        if (c / "data" / "designs.jsonl").is_file() and (c / "data" / "apps.jsonl").is_file():
            return c.resolve()
    return None


def _http_get(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


class Source:
    """Reads repo files from a local clone, falling back to GitHub."""

    def __init__(self):
        self.root = None if os.environ.get("UI_CATALOGUE_REMOTE") == "1" else _find_local_root()
        self.cache = Path(os.environ.get("UI_CATALOGUE_CACHE", "~/.cache/ui-catalogue-mcp")).expanduser()

    @property
    def mode(self):
        return "local" if self.root else "remote"

    def url(self, rel):
        return RAW_BASE + rel if rel else None

    def local_path(self, rel):
        """Absolute path if the file exists on disk (clone or cache)."""
        if not rel:
            return None
        for base in ([self.root] if self.root else []) + [self.cache]:
            p = base / rel
            if p.is_file():
                return str(p)
        return None

    def data_file(self, rel):
        if self.root:
            return self.root / rel
        p = self.cache / rel
        if not p.is_file():
            log(f"downloading {rel} from GitHub…")
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(p.suffix + ".part")
            tmp.write_bytes(_http_get(self.url(rel), timeout=300))
            tmp.replace(p)
        return p

    def read_media(self, rel):
        local = self.local_path(rel)
        if local:
            return Path(local).read_bytes()
        data = _http_get(self.url(rel))
        try:
            p = self.cache / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        except OSError:
            pass
        return data


# ---------------------------------------------------------------- search

_WORD = re.compile(r"[a-z0-9]+")


def stem(w):
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith(("ches", "shes", "sses", "xes")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def tokens(text):
    return {stem(w) for w in _WORD.findall((text or "").lower())}


def query_terms(query):
    return [stem(w) for w in dict.fromkeys(_WORD.findall((query or "").lower()))]


def rank(items, query, fields, tiebreak=None):
    """Score items against query terms. fields: [(key, weight)] where
    item["_tok"][key] is a token set. Every term must match, unless nothing
    matches every term; then the best partial matches are returned."""
    terms = query_terms(query)
    if not terms:
        return items, False
    scored = []
    for it in items:
        tok = it["_tok"]
        matched, score = 0, 0.0
        for t in terms:
            best = 0.0
            for key, weight in fields:
                if t in tok[key] and weight > best:
                    best = weight
            if best:
                matched += 1
                score += best
        if matched:
            scored.append((matched, score, it))
    full = [s for s in scored if s[0] == len(terms)]
    partial = not full and bool(scored)
    pool = full or scored
    pool.sort(key=lambda s: (s[0], s[1], tiebreak(s[2]) if tiebreak else 0), reverse=True)
    return [s[2] for s in pool], partial


# ---------------------------------------------------------------- catalogue

class Catalogue:
    def __init__(self, source):
        self.src = source
        self._designs = None
        self._apps = None
        self._lock = threading.Lock()

    # -- loading

    @property
    def designs(self):
        if self._designs is None:
            with self._lock:
                if self._designs is None:
                    self._designs = self._load_designs()
        return self._designs

    @property
    def apps(self):
        if self._apps is None:
            with self._lock:
                if self._apps is None:
                    self._apps = self._load_apps()
        return self._apps

    def _load_designs(self):
        items, by_id = [], {}
        with open(self.src.data_file("data/designs.jsonl"), encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                d = json.loads(line)
                creator = (d.get("creator") or {}).get("name") or ""
                d["_tags_lower"] = {t.lower() for t in d.get("tags") or []}
                d["_tok"] = {
                    "title": tokens(d.get("title")) | tokens(d.get("slug")),
                    "tags": set().union(*(tokens(t) for t in d.get("tags") or [])) if d.get("tags") else set(),
                    "category": tokens(d.get("category")) | tokens(d.get("section")),
                    "description": tokens(d.get("description")),
                    "creator": tokens(creator),
                }
                items.append(d)
                by_id[d["id"]] = d
                by_id[d["slug"]] = d
        self.design_by_id = by_id
        log(f"loaded {len(items)} designs ({self.src.mode})")
        return items

    def _load_apps(self):
        apps, screens = [], []
        with open(self.src.data_file("data/apps.jsonl"), encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                a = json.loads(line)
                a["_tok"] = {"name": tokens(a["name"]) | tokens(a["slug"]), "topics": tokens(" ".join(a.get("screen_topics") or []))}
                apps.append(a)
                for s in a.get("screens") or []:
                    s["app_id"], s["app"], s["platform"] = a["id"], a["name"], a["platform"]
                    s["_tok"] = {"caption": tokens(s.get("caption")), "app": a["_tok"]["name"]}
                    screens.append(s)
        self.screens = screens
        self.screen_by_file = {s["file"]: s for s in screens}
        log(f"loaded {len(apps)} apps, {len(screens)} screens ({self.src.mode})")
        return apps

    # -- formatting

    def media_ref(self, rel):
        out = {"path": rel, "url": self.src.url(rel)}
        local = self.src.local_path(rel)
        if local:
            out["local_path"] = local
        return out

    def design_summary(self, d, full=False):
        m = d.get("media") or {}
        preview = m.get("poster") or m.get("file")
        out = {
            "id": d["id"],
            "title": d.get("title"),
            "description": d.get("description"),
            "section": d.get("section"),
            "category": d.get("category"),
            "type": d.get("type"),
            "tags": d.get("tags"),
            "creator": d.get("creator"),
            "source_url": d.get("source_url"),
            "preview": preview,
        }
        if full:
            out["slug"] = d.get("slug")
            out["published"] = d.get("published")
            out["pixlpin_url"] = d.get("pixlpin_url")
            out["media"] = {
                "file": self.media_ref(m.get("file")),
                "poster": self.media_ref(m["poster"]) if m.get("poster") else None,
                "width": m.get("width"),
                "height": m.get("height"),
                "duration_s": m.get("duration_s"),
            }
        return out

    @staticmethod
    def screen_summary(s):
        return {"app": s["app"], "app_id": s["app_id"], "platform": s["platform"], "position": s["position"], "caption": s.get("caption"), "path": s["file"]}

    @staticmethod
    def app_summary(a):
        return {"id": a["id"], "name": a["name"], "platform": a["platform"], "screen_count": a.get("screen_count"), "screen_topics": a.get("screen_topics")}

    # -- lookups

    def get_design(self, ident):
        self.designs
        d = self.design_by_id.get((ident or "").strip())
        if not d:
            raise ToolError(f"No design with id or slug {ident!r}. Use search_designs to find ids.")
        return d

    def find_apps(self, ident, platform=None):
        ident = (ident or "").strip()
        low = ident.lower()
        hits = [a for a in self.apps if a["id"] == ident or a["slug"].lower() == low or a["name"].lower() == low]
        if not hits:
            hits = [a for a in self.apps if low and low in a["name"].lower()]
        if platform:
            hits = [a for a in hits if a["platform"] == platform]
        return hits

    def canonical_tags(self, tags):
        known = {}
        for d in self.designs:
            for t in d.get("tags") or []:
                known.setdefault(t.lower(), t)
        out, unknown = [], []
        for t in tags or []:
            k = known.get(t.strip().lower())
            (out if k else unknown).append(k or t)
        return out, unknown


class ToolError(Exception):
    pass


def _limit(args, default=10, maximum=MAX_LIMIT):
    try:
        n = int(args.get("limit", default))
    except (TypeError, ValueError):
        n = default
    return max(1, min(n, maximum))


def _offset(args):
    try:
        return max(0, int(args.get("offset", 0)))
    except (TypeError, ValueError):
        return 0


def _page(items, args, default=10):
    limit, offset = _limit(args, default), _offset(args)
    page = items[offset : offset + limit]
    nxt = offset + limit if offset + limit < len(items) else None
    return page, {"total": len(items), "offset": offset, "returned": len(page), "next_offset": nxt}


# ---------------------------------------------------------------- tools

def tool_search_designs(cat, args):
    items = cat.designs
    notes = []
    section = (args.get("section") or "").strip().lower()
    category = (args.get("category") or "").strip().lower()
    typ = (args.get("type") or "").strip().lower()
    creator = (args.get("creator") or "").strip().lower()
    if section:
        items = [d for d in items if (d.get("section") or "").lower() == section]
    if category:
        items = [d for d in items if (d.get("category") or "").lower() == category]
    if typ in ("image", "video"):
        items = [d for d in items if d.get("type") == typ]
    if creator:
        items = [d for d in items if creator in (((d.get("creator") or {}).get("name")) or "").lower()]
    tags, unknown = cat.canonical_tags(args.get("tags") or [])
    if unknown:
        notes.append(f"Unknown tags ignored: {unknown}. list_filters shows valid tags.")
    for t in tags:
        tl = t.lower()
        items = [d for d in items if tl in d["_tags_lower"]]
    for t in args.get("exclude_tags") or []:
        tl = t.strip().lower()
        items = [d for d in items if tl not in d["_tags_lower"]]
    ranked, partial = rank(
        items,
        args.get("query"),
        [("title", 4), ("tags", 4), ("category", 3), ("creator", 2), ("description", 1.5)],
        tiebreak=lambda d: d.get("published") or "",
    )
    if partial:
        notes.append("No design matched every word of the query; these match some of them.")
    page, meta = _page(ranked, args)
    out = {**meta, "results": [cat.design_summary(d) for d in page]}
    if notes:
        out["notes"] = notes
    if not ranked:
        out["hint"] = "Try fewer words or filters, or list_filters to see sections, categories and tags."
    return out


def tool_get_design(cat, args):
    d = cat.get_design(args.get("id"))
    out = cat.design_summary(d, full=True)
    images = []
    if args.get("include_image", True):
        rel = (d.get("media") or {}).get("poster") or (d.get("media") or {}).get("file")
        images = [load_image(cat, rel)]
    return out, images


def tool_similar_designs(cat, args):
    d = cat.get_design(args.get("id"))
    base = d["_tags_lower"]
    scored = []
    for o in cat.designs:
        if o is d:
            continue
        inter = len(base & o["_tags_lower"])
        if not inter:
            continue
        union = len(base | o["_tags_lower"]) or 1
        s = inter / union
        if o.get("category") and o.get("category") == d.get("category"):
            s += 0.15
        if o.get("section") == d.get("section"):
            s += 0.05
        if args.get("same_section") and o.get("section") != d.get("section"):
            continue
        scored.append((s, o))
    scored.sort(key=lambda x: x[0], reverse=True)
    page, meta = _page([o for _, o in scored], args)
    return {"like": {"id": d["id"], "title": d.get("title")}, **meta, "results": [cat.design_summary(o) for o in page]}


def tool_search_screens(cat, args):
    items = cat.screens if cat.apps else []
    platform = (args.get("platform") or "").strip().lower()
    if platform in ("web", "mobile"):
        items = [s for s in items if s["platform"] == platform]
    if args.get("app"):
        apps = cat.find_apps(args["app"], platform or None)
        if not apps:
            raise ToolError(f"No app matches {args['app']!r}. Use list_apps to find one.")
        ids = {a["id"] for a in apps}
        items = [s for s in items if s["app_id"] in ids]
    if not query_terms(args.get("query")):
        raise ToolError("query is required: describe what the screen shows, e.g. 'checkout with apple pay'.")
    ranked, partial = rank(items, args.get("query"), [("caption", 2), ("app", 1)])
    if args.get("one_per_app", False):
        seen, uniq = set(), []
        for s in ranked:
            if s["app_id"] not in seen:
                seen.add(s["app_id"])
                uniq.append(s)
        ranked = uniq
    page, meta = _page(ranked, args, default=15)
    out = {**meta, "results": [cat.screen_summary(s) for s in page]}
    if partial:
        out["notes"] = ["No screen matched every word of the query; these match some of them."]
    return out


def tool_list_apps(cat, args):
    items = cat.apps
    platform = (args.get("platform") or "").strip().lower()
    if platform in ("web", "mobile"):
        items = [a for a in items if a["platform"] == platform]
    ranked, _ = rank(items, args.get("query"), [("name", 3), ("topics", 1)])
    page, meta = _page(ranked, args, default=50 if not args.get("query") else 10)
    return {**meta, "results": [cat.app_summary(a) for a in page]}


def tool_get_app(cat, args):
    apps = cat.find_apps(args.get("app"), (args.get("platform") or "").strip().lower() or None)
    if not apps:
        raise ToolError(f"No app matches {args.get('app')!r}. Use list_apps to find one.")
    if len(apps) > 1 and len({a['name'] for a in apps}) > 1:
        return {"ambiguous": True, "matches": [cat.app_summary(a) for a in apps[:20]], "hint": "Call again with the exact name or id (and platform if needed)."}
    if len(apps) > 1:
        return {"ambiguous": True, "matches": [cat.app_summary(a) for a in apps], "hint": "This name exists on more than one platform; pass platform or the id."}
    a = apps[0]
    screens = a.get("screens") or []
    page, meta = _page(screens, args, default=30)
    return {**cat.app_summary(a), "screens": {**meta, "items": [{"position": s["position"], "caption": s.get("caption"), "path": s["file"]} for s in page]}}


def tool_list_filters(cat, args):
    sections = {}
    for d in cat.designs:
        sec = sections.setdefault(d.get("section"), {"total": 0, "categories": {}})
        sec["total"] += 1
        if d.get("category"):
            sec["categories"][d["category"]] = sec["categories"].get(d["category"], 0) + 1
    for sec in sections.values():
        sec["categories"] = dict(sorted(sec["categories"].items(), key=lambda kv: -kv[1]))
    counts = {}
    for d in cat.designs:
        for t in d.get("tags") or []:
            counts[t] = counts.get(t, 0) + 1
    tags = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    q = (args.get("tag_query") or "").strip().lower()
    if q:
        tags = [kv for kv in tags if q in kv[0].lower()]
    return {
        "sections": sections,
        "types": ["image", "video"],
        "app_platforms": ["web", "mobile"],
        "tags": {t: n for t, n in tags},
        "totals": {"designs": len(cat.designs), "apps": len(cat.apps), "screens": len(cat.screens)},
    }


def load_image(cat, rel):
    if not rel or not MEDIA_PATH_RE.match(rel):
        raise ToolError(f"Not an image path in the catalogue: {rel!r}")
    try:
        data = cat.src.read_media(rel)
    except Exception as e:  # network or disk
        raise ToolError(f"Could not load {rel}: {e}")
    if len(data) > MAX_IMAGE_BYTES:
        raise ToolError(f"{rel} is too large to return ({len(data)} bytes).")
    ext = rel.rsplit(".", 1)[-1].lower()
    return {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mimeType": IMAGE_MIME[ext]}


def tool_view_images(cat, args):
    refs = args.get("items") or []
    if isinstance(refs, str):
        refs = [refs]
    if not refs:
        raise ToolError("items is required: design ids/slugs or media paths from search results.")
    if len(refs) > MAX_IMAGES:
        raise ToolError(f"At most {MAX_IMAGES} images per call.")
    content = []
    for ref in refs:
        ref = str(ref).strip()
        try:
            if ref.startswith("media/"):
                label = {"path": ref}
                d = None
                if ref.startswith("media/designs/"):
                    cat.designs
                    d = cat.design_by_id.get(ref.split("/")[2])
                if d:
                    label = {"id": d["id"], "title": d.get("title"), "creator": d.get("creator"), "source_url": d.get("source_url"), "path": ref}
                else:
                    s = cat.screen_by_file.get(ref) if ref.startswith("media/apps/") and cat.apps else None
                    if s:
                        label = {"app": s["app"], "platform": s["platform"], "position": s["position"], "caption": s.get("caption"), "path": ref}
                rel = ref
            else:
                d = cat.get_design(ref)
                m = d.get("media") or {}
                rel = m.get("poster") or m.get("file")
                label = {"id": d["id"], "title": d.get("title"), "type": d.get("type"), "creator": d.get("creator"), "source_url": d.get("source_url"), "path": rel}
                if d.get("type") == "video":
                    label["note"] = "Poster frame of a video."
                    label["video_url"] = cat.src.url(m.get("file"))
            img = load_image(cat, rel)
            content.append({"type": "text", "text": json.dumps(label, ensure_ascii=False)})
            content.append(img)
        except ToolError as e:
            content.append({"type": "text", "text": json.dumps({"ref": ref, "error": str(e)})})
    return content


def _str(desc, **kw):
    return {"type": "string", "description": desc, **kw}


def _int(desc, default, maximum=MAX_LIMIT):
    return {"type": "integer", "description": desc, "default": default, "minimum": 0 if "offset" in desc.lower() else 1, "maximum": maximum}


PAGING = {
    "limit": _int("Results per page.", 10),
    "offset": _int("Offset for paging; use next_offset from the previous call.", 0, 100000),
}

TOOLS = [
    {
        "name": "search_designs",
        "title": "Search designs",
        "description": "Search 5,627 designs (sites, UI elements, motion, graphics, ads, app shots) by free text over titles, tags, categories, creators and descriptions, with optional filters. Returns ids, descriptions, tags, credits and a preview path; pass ids to view_images to see them. Examples: query='pricing table', tags=['Dark mode']; section='UI Elements', category='Buttons'; query='onboarding', type='video'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": _str("Free-text query, e.g. 'fintech dashboard', 'hover effect cards'. Optional when filters are given."),
                "section": _str("Exact section name.", enum=["Apps & Screenshots", "Sites", "UI Elements", "Motion", "Graphic", "Ads"]),
                "category": _str("Category within a section, e.g. 'Buttons', 'Pricing', 'Fintech'. See list_filters."),
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Designs must have every one of these tags (case-insensitive), e.g. ['Dark mode', 'Saas']. See list_filters."},
                "exclude_tags": {"type": "array", "items": {"type": "string"}, "description": "Drop designs with any of these tags."},
                "type": _str("Media type.", enum=["image", "video"]),
                "creator": _str("Part of a creator's name."),
                **PAGING,
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "get_design",
        "title": "Get a design",
        "description": "Full record for one design (by id or slug): description, tags, creator, source link, media files with local paths and URLs, size and duration. Includes the preview image unless include_image is false.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": _str("Design id (26 characters) or slug."), "include_image": {"type": "boolean", "default": True, "description": "Attach the preview image."}},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "similar_designs",
        "title": "Similar designs",
        "description": "Designs that share the most tags (and the category) with a given design. Use it to widen a set of references from one good example.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": _str("Design id or slug."), "same_section": {"type": "boolean", "default": False, "description": "Only return designs in the same section."}, **PAGING},
            "required": ["id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_screens",
        "title": "Search app screens",
        "description": "Search 66,846 screens from 192 real web and mobile apps by what the screen shows (captions), e.g. 'checkout apple pay', 'paywall annual plan', 'empty state inbox', 'two-factor code'. Filter by app or platform. Pass result paths to view_images.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": _str("What the screen shows."),
                "app": _str("App name, slug or id to search within."),
                "platform": _str("Platform.", enum=["web", "mobile"]),
                "one_per_app": {"type": "boolean", "default": False, "description": "Keep only the best screen per app, for comparing how different apps solve the same screen."},
                **PAGING,
                "limit": _int("Results per page.", 15),
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_apps",
        "title": "List apps",
        "description": "List the 192 apps (name, platform, screen count, main flows covered). Optional query matches app names and flow topics (e.g. 'banking', 'checkout').",
        "inputSchema": {
            "type": "object",
            "properties": {"query": _str("App name or flow topic."), "platform": _str("Platform.", enum=["web", "mobile"]), **PAGING, "limit": _int("Results per page.", 50, 200)},
            "additionalProperties": False,
        },
    },
    {
        "name": "get_app",
        "title": "Get an app's screens",
        "description": "One app's screens in app order with captions, which shows its flows end to end (onboarding, checkout, settings…). Page through with offset. Pass paths to view_images.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app": _str("App name, slug or id."),
                "platform": _str("Platform, when an app exists on both.", enum=["web", "mobile"]),
                **PAGING,
                "limit": _int("Screens per page.", 30, 200),
            },
            "required": ["app"],
            "additionalProperties": False,
        },
    },
    {
        "name": "view_images",
        "title": "View images",
        "description": f"Return up to {MAX_IMAGES} images so you can look at them: design ids/slugs (videos give their poster frame) and/or media paths from search_screens, get_app or get_design. Each image comes with its credit.",
        "inputSchema": {
            "type": "object",
            "properties": {"items": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_IMAGES, "description": "Design ids/slugs or 'media/...' paths."}},
            "required": ["items"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_filters",
        "title": "List filters",
        "description": "Sections and categories with counts, every tag with its count (colors, theme, platform, layout, components, motion, industry) and app platforms. Use it to pick exact filter values for search_designs.",
        "inputSchema": {
            "type": "object",
            "properties": {"tag_query": _str("Only tags containing this text.")},
            "additionalProperties": False,
        },
    },
]

for t in TOOLS:
    t["annotations"] = {"readOnlyHint": True, "openWorldHint": False}

HANDLERS = {
    "search_designs": tool_search_designs,
    "get_design": tool_get_design,
    "similar_designs": tool_similar_designs,
    "search_screens": tool_search_screens,
    "list_apps": tool_list_apps,
    "get_app": tool_get_app,
    "view_images": tool_view_images,
    "list_filters": tool_list_filters,
}


def call_tool(cat, name, args):
    handler = HANDLERS.get(name)
    if not handler:
        return {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
    try:
        result = handler(cat, args or {})
    except ToolError as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    except Exception as e:  # keep the server alive
        log(f"tool {name} failed: {e!r}")
        return {"content": [{"type": "text", "text": f"{name} failed: {e}"}], "isError": True}
    if isinstance(result, list):
        return {"content": result}
    images = []
    if isinstance(result, tuple):
        result, images = result
    return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}] + images}


# ---------------------------------------------------------------- JSON-RPC

class Server:
    def __init__(self):
        self.cat = Catalogue(Source())
        self.out_lock = threading.Lock()

    def send(self, msg):
        data = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
        with self.out_lock:
            sys.stdout.write(data + "\n")
            sys.stdout.flush()

    def handle(self, msg):
        method = msg.get("method")
        mid = msg.get("id")
        params = msg.get("params") or {}
        if method is None:
            return  # a response to something we never send
        try:
            if method == "initialize":
                requested = params.get("protocolVersion")
                version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
                # Warm the indexes in the background so the first call is fast.
                threading.Thread(target=self._warm, daemon=True).start()
                result = {
                    "protocolVersion": version,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "title": "UI Catalogue", "version": SERVER_VERSION},
                    "instructions": INSTRUCTIONS,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                result = call_tool(self.cat, params.get("name"), params.get("arguments"))
            elif method.startswith("notifications/"):
                return
            else:
                if mid is not None:
                    self.send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}})
                return
        except Exception as e:
            log(f"{method} failed: {e!r}")
            if mid is not None:
                self.send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}})
            return
        if mid is not None:
            self.send({"jsonrpc": "2.0", "id": mid, "result": result})

    def _warm(self):
        try:
            self.cat.designs
            self.cat.apps
        except Exception as e:
            log(f"loading data failed: {e!r}")

    def serve(self):
        log(f"serving over stdio ({self.cat.src.mode}: {self.cat.src.root or RAW_BASE})")
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                self.send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                continue
            for m in msg if isinstance(msg, list) else [msg]:
                if isinstance(m, dict):
                    self.handle(m)


def main(argv):
    if "--check" in argv:
        cat = Catalogue(Source())
        print(json.dumps({"mode": cat.src.mode, "root": str(cat.src.root or RAW_BASE), "designs": len(cat.designs), "apps": len(cat.apps), "screens": len(cat.screens)}))
        return 0
    if "--help" in argv or "-h" in argv:
        print(__doc__)
        return 0
    Server().serve()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
