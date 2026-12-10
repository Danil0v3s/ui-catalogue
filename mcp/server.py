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
import gzip
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SERVER_NAME = "ui-catalogue"
SERVER_VERSION = "1.1.0"
PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
REPO_SLUG = os.environ.get("UI_CATALOGUE_REPO", "Danil0v3s/ui-catalogue")
RAW_BASE = f"https://raw.githubusercontent.com/{REPO_SLUG}/main/"
USER_AGENT = f"{SERVER_NAME}-mcp/{SERVER_VERSION}"

MAX_LIMIT = 50
MAX_IMAGES = 8
MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_STRING = 1000
MEDIA_PATH_RE = re.compile(r"^media/(designs|apps)/[A-Za-z0-9]+/[A-Za-z0-9._-]+\.(webp|png|jpe?g|gif)$")
IMAGE_MIME = {"webp": "image/webp", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif"}

# Image fetches run here so a remote view_images call loads its images in parallel.
IO_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="io")

INSTRUCTIONS = """\
UI Catalogue: a free design reference library. 5,627 designs (sites, UI elements, motion, graphics, ads, app shots; images and videos) and 192 real apps with 66,846 captioned screens.

Typical flow:
- Designs: search_designs (free text plus section/category/tag filters; list_filters gives valid values), then view_images on the ids you want to look at. similar_designs finds more like one you liked.
- App screens: search_screens finds screens by what they show across every app ("checkout", "paywall", "empty state"). list_apps and get_app browse one app's screens in order, which shows its flows. Pass screen paths to view_images.
- Look before you recommend: descriptions and captions are good, but view_images shows the real thing. Videos are viewed through their poster frame; give the user the video url to watch it.

Attribution: none of this work belongs to the catalogue. When you use or cite a design, credit creator.name and link source_url (or creator.url). App screens belong to the company that makes the app."""


def log(*args):
    print(f"[{SERVER_NAME}]", *args, file=sys.stderr, flush=True)


def dumps(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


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


def _http_get(url, timeout=60, attempts=3):
    """GET with gzip and a couple of retries on network errors and 5xx."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    data = gzip.decompress(data)
                return data
        except urllib.error.HTTPError as e:
            if e.code < 500 or attempt == attempts - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if attempt == attempts - 1:
                raise
        time.sleep(0.5 * 2**attempt)


def _write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.part")
    tmp.write_bytes(data)
    tmp.replace(path)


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
            _write_atomic(p, _http_get(self.url(rel), timeout=300))
        return p

    def read_media(self, rel):
        local = self.local_path(rel)
        if local:
            return Path(local).read_bytes()
        data = _http_get(self.url(rel))
        try:
            _write_atomic(self.cache / rel, data)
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


_popcount = getattr(int, "bit_count", None) or (lambda x: bin(x).count("1"))  # int.bit_count is 3.10+


def norm(text):
    return " ".join(_WORD.findall((text or "").lower()))


class TextIndex:
    """Inverted index over weighted fields: field -> token -> [item index].

    A query matches an item when every term is found in some field. If no item
    matches every term, items matching the most terms are returned instead.
    A term found nowhere is widened to the words it is a prefix of ("nav" ->
    "navigation"), so partial words still work."""

    def __init__(self, fields):
        self.fields = sorted(fields, key=lambda f: -f[1])  # [(name, weight)], heaviest first
        self.post = {name: {} for name, _ in fields}
        self._vocab = None

    def add(self, i, field, toks):
        p = self.post[field]
        for t in toks:
            lst = p.get(t)
            if lst is None:
                p[t] = [i]
            else:
                lst.append(i)

    def _variants(self, term):
        if any(term in p for p in self.post.values()):
            return [term]
        if len(term) < 3:
            return []
        if self._vocab is None:
            self._vocab = sorted(set().union(*self.post.values()))
        import bisect

        out, j = [], bisect.bisect_left(self._vocab, term)
        while j < len(self._vocab) and self._vocab[j].startswith(term) and len(out) < 50:
            out.append(self._vocab[j])
            j += 1
        return out

    def search(self, terms, allowed=None):
        """-> (ids, matched, score, partial). ids are unsorted."""
        matched, score = {}, {}
        for t in terms:
            best = {}
            for v in self._variants(t):
                for name, w in self.fields:
                    for i in self.post[name].get(v, ()):
                        if best.get(i, 0) < w:
                            best[i] = w
            for i, w in best.items():
                matched[i] = matched.get(i, 0) + 1
                score[i] = score.get(i, 0.0) + w
        if allowed is not None:
            ids = [i for i in matched if i in allowed]
        else:
            ids = list(matched)
        full = [i for i in ids if matched[i] == len(terms)]
        if full:
            return full, matched, score, False
        return ids, matched, score, bool(ids)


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
        t0 = time.perf_counter()
        items, by_id = [], {}
        index = TextIndex([("title", 5), ("tags", 4), ("category", 3), ("creator", 2), ("description", 1.5)])
        by_tag, by_section, by_category, by_type = {}, {}, {}, {}
        tag_names, tag_counts, tag_bits = {}, {}, {}
        with open(self.src.data_file("data/designs.jsonl"), encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                d = json.loads(line)
                i = len(items)
                tags = d.get("tags") or []
                creator = (d.get("creator") or {}).get("name") or ""
                title_tok = tokens(d.get("title")) | tokens(d.get("slug"))
                index.add(i, "title", title_tok)
                index.add(i, "tags", set().union(*map(tokens, tags)) if tags else ())
                index.add(i, "category", tokens(d.get("category")) | tokens(d.get("section")))
                index.add(i, "creator", tokens(creator))
                index.add(i, "description", tokens(d.get("description")))
                d["_i"] = i
                d["_title_tok"] = title_tok
                d["_title_norm"] = norm(d.get("title"))
                d["_creator_lower"] = creator.lower()
                d["_tags_lower"] = frozenset(t.lower() for t in tags)
                mask = 0
                for tl in d["_tags_lower"]:
                    mask |= 1 << tag_bits.setdefault(tl, len(tag_bits))
                d["_tagmask"], d["_ntags"] = mask, len(d["_tags_lower"])
                for t in tags:
                    tl = t.lower()
                    by_tag.setdefault(tl, set()).add(i)
                    tag_names.setdefault(tl, t)
                    tag_counts[t] = tag_counts.get(t, 0) + 1
                by_section.setdefault((d.get("section") or "").lower(), set()).add(i)
                by_category.setdefault((d.get("category") or "").lower(), set()).add(i)
                by_type.setdefault(d.get("type"), set()).add(i)
                items.append(d)
                by_id[d["id"]] = d
                by_id[d["slug"]] = d
        self.design_by_id = by_id
        self.design_index = index
        self.by_tag, self.by_section, self.by_category, self.by_type = by_tag, by_section, by_category, by_type
        self.tag_names = tag_names
        self.tag_counts = dict(sorted(tag_counts.items(), key=lambda kv: (-kv[1], kv[0])))
        sections = {}
        for d in items:
            sec = sections.setdefault(d.get("section"), {"total": 0, "categories": {}})
            sec["total"] += 1
            if d.get("category"):
                sec["categories"][d["category"]] = sec["categories"].get(d["category"], 0) + 1
        for sec in sections.values():
            sec["categories"] = dict(sorted(sec["categories"].items(), key=lambda kv: -kv[1]))
        self.sections = sections
        log(f"loaded {len(items)} designs in {(time.perf_counter() - t0) * 1000:.0f}ms ({self.src.mode})")
        return items

    def _load_apps(self):
        t0 = time.perf_counter()
        apps, screens = [], []
        app_index = TextIndex([("name", 3), ("topics", 1)])
        screen_index = TextIndex([("caption", 2), ("app", 1)])
        by_platform = {}
        with open(self.src.data_file("data/apps.jsonl"), encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                a = json.loads(line)
                ai = len(apps)
                name_tok = tokens(a["name"]) | tokens(a["slug"])
                app_index.add(ai, "name", name_tok)
                app_index.add(ai, "topics", tokens(" ".join(a.get("screen_topics") or [])))
                start = len(screens)
                for s in a.get("screens") or []:
                    i = len(screens)
                    s["app_id"], s["app"], s["platform"] = a["id"], a["name"], a["platform"]
                    screen_index.add(i, "caption", tokens(s.get("caption")))
                    screen_index.add(i, "app", name_tok)
                    screens.append(s)
                a["_range"] = range(start, len(screens))
                by_platform.setdefault(a["platform"], set()).update(a["_range"])
                apps.append(a)
        self.screens = screens
        self.screen_by_file = {s["file"]: s for s in screens}
        self.app_index, self.screen_index = app_index, screen_index
        self.screens_by_platform = by_platform
        log(f"loaded {len(apps)} apps, {len(screens)} screens in {(time.perf_counter() - t0) * 1000:.0f}ms ({self.src.mode})")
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
            "preview": m.get("poster") or m.get("file"),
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


class ToolError(Exception):
    pass


# ---------------------------------------------------------------- arguments

def validate(tool, args):
    """Check and coerce arguments against the tool's input schema, so handlers
    get clean values and bad input gets a clear message instead of a crash."""
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ToolError("arguments must be a JSON object")
    schema = tool["inputSchema"]
    props = schema["properties"]
    out = {}
    for key, v in args.items():
        spec = props.get(key)
        if spec is None or v is None:
            continue  # ignore unknown and null arguments
        typ = spec["type"]
        if typ == "string":
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                v = str(v)
            if not isinstance(v, str):
                raise ToolError(f"{key} must be a string")
            v = v.strip()
            if len(v) > MAX_STRING:
                raise ToolError(f"{key} is too long (at most {MAX_STRING} characters)")
            if not v:
                continue
            if "enum" in spec:
                match = next((e for e in spec["enum"] if e.lower() == v.lower()), None)
                if match is None:
                    raise ToolError(f"{key} must be one of {spec['enum']}")
                v = match
        elif typ == "integer":
            if isinstance(v, float) and v.is_integer():
                v = int(v)
            elif isinstance(v, str) and re.fullmatch(r"\s*-?\d{1,12}\s*", v):
                v = int(v)
            if not isinstance(v, int) or isinstance(v, bool):
                raise ToolError(f"{key} must be an integer")
            v = max(spec.get("minimum", v), min(v, spec.get("maximum", v)))
        elif typ == "boolean":
            if isinstance(v, str) and v.strip().lower() in ("true", "false", "1", "0", "yes", "no"):
                v = v.strip().lower() in ("true", "1", "yes")
            if not isinstance(v, bool):
                raise ToolError(f"{key} must be true or false")
        elif typ == "array":
            if isinstance(v, str):
                v = [v]
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ToolError(f"{key} must be a list of strings")
            v = [x.strip() for x in v if x.strip()]
            if any(len(x) > MAX_STRING for x in v):
                raise ToolError(f"{key} has an item that is too long")
            if len(v) > spec.get("maxItems", 100):
                raise ToolError(f"{key} takes at most {spec.get('maxItems', 100)} items")
        out[key] = v
    for key in schema.get("required", []):
        if key not in out or out[key] in ("", []):
            raise ToolError(f"{key} is required")
    for key, spec in props.items():
        if key not in out and "default" in spec:
            out[key] = spec["default"]
    return out


def _page(items, args):
    limit, offset = args["limit"], args["offset"]
    page = items[offset : offset + limit]
    nxt = offset + limit if offset + limit < len(items) else None
    return page, {"total": len(items), "offset": offset, "returned": len(page), "next_offset": nxt}


# ---------------------------------------------------------------- tools

def tool_search_designs(cat, args):
    designs = cat.designs
    notes = []
    allowed = None

    def narrow(ids):
        nonlocal allowed
        allowed = set(ids) if allowed is None else allowed & ids

    if "section" in args:
        narrow(cat.by_section.get(args["section"].lower(), set()))
    if "category" in args:
        narrow(cat.by_category.get(args["category"].lower(), set()))
    if "type" in args:
        narrow(cat.by_type.get(args["type"], set()))
    if "creator" in args:
        c = args["creator"].lower()
        narrow({d["_i"] for d in designs if c in d["_creator_lower"]})
    unknown = []
    for t in args.get("tags", []):
        ids = cat.by_tag.get(t.lower())
        if ids is None:
            unknown.append(t)
        else:
            narrow(ids)
    if unknown:
        notes.append(f"Unknown tags ignored: {unknown}. list_filters shows valid tags.")
    for t in args.get("exclude_tags", []):
        ids = cat.by_tag.get(t.lower())
        if ids:
            allowed = (allowed if allowed is not None else set(range(len(designs)))) - ids

    terms = query_terms(args.get("query"))
    if terms:
        ids, matched, score, partial = cat.design_index.search(terms, allowed)
        qn = norm(args.get("query"))

        def key(i):
            d = designs[i]
            bonus = 20 if d["_title_norm"] == qn else 0
            if d["_title_tok"]:
                bonus += 2 * sum(t in d["_title_tok"] for t in terms) / len(d["_title_tok"])
            return (matched[i], score[i] + bonus, d.get("published") or "")

        ids.sort(key=key, reverse=True)
        if partial:
            notes.append("No design matched every word of the query; these match some of them.")
    else:
        ids = sorted(allowed) if allowed is not None else range(len(designs))  # file order: newest first
    ranked = [designs[i] for i in ids]
    page, meta = _page(ranked, args)
    out = {**meta, "results": [cat.design_summary(d) for d in page]}
    if notes:
        out["notes"] = notes
    if not ranked:
        out["hint"] = "Try fewer words or filters, or list_filters to see sections, categories and tags."
    return out


def tool_get_design(cat, args):
    d = cat.get_design(args["id"])
    out = cat.design_summary(d, full=True)
    images = []
    if args["include_image"]:
        m = d.get("media") or {}
        images = [load_image(cat, m.get("poster") or m.get("file"))]
    return out, images


def tool_similar_designs(cat, args):
    d = cat.get_design(args["id"])
    base, nbase = d["_tagmask"], d["_ntags"]
    sec, category = d.get("section"), d.get("category")
    same_section = args["same_section"]
    pop = _popcount
    scored = []
    for o in cat.designs:
        inter = base & o["_tagmask"]
        if not inter or o is d:
            continue
        osec = o.get("section")
        if same_section and osec != sec:
            continue
        n = pop(inter)
        s = n / (nbase + o["_ntags"] - n)
        if category and o.get("category") == category:
            s += 0.15
        if osec == sec:
            s += 0.05
        scored.append((-s, o["_i"]))
    scored.sort()
    page, meta = _page(scored, args)
    return {"like": {"id": d["id"], "title": d.get("title")}, **meta, "results": [cat.design_summary(cat.designs[i]) for _, i in page]}


def tool_search_screens(cat, args):
    apps = cat.apps
    screens = cat.screens
    platform = args.get("platform")
    allowed = cat.screens_by_platform.get(platform, set()) if platform else None
    if "app" in args:
        hits = cat.find_apps(args["app"], platform)
        if not hits:
            raise ToolError(f"No app matches {args['app']!r}{' on ' + platform if platform else ''}. Use list_apps to find one.")
        allowed = set().union(*(a["_range"] for a in hits))
    terms = query_terms(args.get("query"))
    if not terms:
        raise ToolError("query must contain words: describe what the screen shows, e.g. 'checkout with apple pay'.")
    ids, matched, score, partial = cat.screen_index.search(terms, allowed)
    ids.sort(key=lambda i: (matched[i], score[i], -i), reverse=True)
    if args["one_per_app"]:
        seen, uniq = set(), []
        for i in ids:
            a = screens[i]["app_id"]
            if a not in seen:
                seen.add(a)
                uniq.append(i)
        ids = uniq
    page, meta = _page(ids, args)
    out = {**meta, "results": [cat.screen_summary(screens[i]) for i in page]}
    if partial:
        out["notes"] = ["No screen matched every word of the query; these match some of them."]
    return out


def tool_list_apps(cat, args):
    apps = cat.apps
    ids = range(len(apps))
    terms = query_terms(args.get("query"))
    if terms:
        ids, matched, score, _ = cat.app_index.search(terms)
        ids.sort(key=lambda i: (matched[i], score[i], -i), reverse=True)
    items = [apps[i] for i in ids if "platform" not in args or apps[i]["platform"] == args["platform"]]
    page, meta = _page(items, args)
    return {**meta, "results": [cat.app_summary(a) for a in page]}


def tool_get_app(cat, args):
    apps = cat.find_apps(args["app"], args.get("platform"))
    if not apps:
        raise ToolError(f"No app matches {args['app']!r}{' on ' + args['platform'] if args.get('platform') else ''}. Use list_apps to find one.")
    if len(apps) > 1:
        same = len({a["name"] for a in apps}) == 1
        hint = "This name exists on more than one platform; pass platform or the id." if same else "Call again with the exact name or id (and platform if needed)."
        return {"ambiguous": True, "matches": [cat.app_summary(a) for a in apps[:20]], "hint": hint}
    a = apps[0]
    page, meta = _page(a.get("screens") or [], args)
    return {**cat.app_summary(a), "screens": {**meta, "items": [{"position": s["position"], "caption": s.get("caption"), "path": s["file"]} for s in page]}}


def tool_list_filters(cat, args):
    cat.designs
    tags = cat.tag_counts
    q = args.get("tag_query", "").lower()
    if q:
        tags = {t: n for t, n in tags.items() if q in t.lower()}
    return {
        "sections": cat.sections,
        "types": ["image", "video"],
        "app_platforms": ["web", "mobile"],
        "tags": tags,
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


def _resolve_ref(cat, ref):
    """-> (label, path to load)"""
    if ref.startswith("media/"):
        label = {"path": ref}
        d = cat.design_by_id.get(ref.split("/")[2]) if ref.startswith("media/designs/") and ref.count("/") >= 3 else None
        s = cat.screen_by_file.get(ref) if ref.startswith("media/apps/") else None
        if d:
            label = {"id": d["id"], "title": d.get("title"), "creator": d.get("creator"), "source_url": d.get("source_url"), "path": ref}
        elif s:
            label = {"app": s["app"], "platform": s["platform"], "position": s["position"], "caption": s.get("caption"), "path": ref}
        return label, ref
    d = cat.get_design(ref)
    m = d.get("media") or {}
    rel = m.get("poster") or m.get("file")
    label = {"id": d["id"], "title": d.get("title"), "type": d.get("type"), "creator": d.get("creator"), "source_url": d.get("source_url"), "path": rel}
    if d.get("type") == "video":
        label["note"] = "Poster frame of a video."
        label["video_url"] = cat.src.url(m.get("file"))
    return label, rel


def tool_view_images(cat, args):
    cat.designs, cat.apps
    jobs = []
    for ref in args["items"]:
        try:
            label, rel = _resolve_ref(cat, ref)
            jobs.append((ref, label, IO_POOL.submit(load_image, cat, rel)))
        except ToolError as e:
            jobs.append((ref, {"ref": ref, "error": str(e)}, None))
    content = []
    for ref, label, fut in jobs:
        if fut is None:
            content.append({"type": "text", "text": dumps(label)})
            continue
        try:
            img = fut.result()
        except ToolError as e:
            content.append({"type": "text", "text": dumps({"ref": ref, "error": str(e)})})
            continue
        content.append({"type": "text", "text": dumps(label)})
        content.append(img)
    return content


def _str(desc, **kw):
    return {"type": "string", "description": desc, **kw}


def _int(desc, default, minimum=1, maximum=MAX_LIMIT):
    return {"type": "integer", "description": desc, "default": default, "minimum": minimum, "maximum": maximum}


def _paging(default=10, maximum=MAX_LIMIT):
    return {
        "limit": _int("Results per page.", default, 1, maximum),
        "offset": _int("Offset for paging; use next_offset from the previous call.", 0, 0, 1_000_000),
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
                "tags": {"type": "array", "items": {"type": "string"}, "maxItems": 20, "description": "Designs must have every one of these tags (case-insensitive), e.g. ['Dark mode', 'Saas']. See list_filters."},
                "exclude_tags": {"type": "array", "items": {"type": "string"}, "maxItems": 20, "description": "Drop designs with any of these tags."},
                "type": _str("Media type.", enum=["image", "video"]),
                "creator": _str("Part of a creator's name."),
                **_paging(),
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
            "properties": {"id": _str("Design id or slug."), "same_section": {"type": "boolean", "default": False, "description": "Only return designs in the same section."}, **_paging()},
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
                **_paging(15),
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
            "properties": {"query": _str("App name or flow topic."), "platform": _str("Platform.", enum=["web", "mobile"]), **_paging(50, 200)},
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
                **_paging(30, 200),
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
            "properties": {"items": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": MAX_IMAGES, "description": "Design ids/slugs or 'media/...' paths."}},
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

TOOLS_BY_NAME = {t["name"]: t for t in TOOLS}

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
        return {"content": [{"type": "text", "text": f"Unknown tool: {name}. Available: {', '.join(HANDLERS)}"}], "isError": True}
    try:
        result = handler(cat, validate(TOOLS_BY_NAME[name], args))
    except ToolError as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    except Exception as e:  # keep the server alive
        log(f"tool {name} failed: {e!r}")
        return {"content": [{"type": "text", "text": f"internal error in {name}: {e!r}"}], "isError": True}
    if isinstance(result, list):
        return {"content": result}
    images = []
    if isinstance(result, tuple):
        result, images = result
    return {"content": [{"type": "text", "text": dumps(result)}] + images}


# ---------------------------------------------------------------- JSON-RPC

class Server:
    def __init__(self, workers=4):
        self.cat = Catalogue(Source())
        self.out_lock = threading.Lock()
        # tools/call runs here, so a slow call (say, images over the network)
        # doesn't hold up pings or other calls.
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tool")

    def send(self, msg):
        data = dumps(msg) + "\n"
        with self.out_lock:
            sys.stdout.write(data)
            sys.stdout.flush()

    def error(self, mid, code, message):
        self.send({"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}})

    def dispatch(self, msg):
        if not isinstance(msg, dict):
            return self.error(None, -32600, "Invalid Request: expected a JSON object")
        mid = msg.get("id")
        method = msg.get("method")
        if not isinstance(method, str):
            if "result" in msg or "error" in msg:
                return  # a response; we never send requests
            return self.error(mid, -32600, "Invalid Request: missing method")
        params = msg.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            if mid is not None:
                self.error(mid, -32602, "Invalid params: expected an object")
            return
        if method == "tools/call":
            if mid is not None:
                self.pool.submit(self._tools_call, mid, params)
            return
        try:
            if method == "initialize":
                requested = params.get("protocolVersion")
                version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
                # Load the indexes in the background so the first call is fast.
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
            elif method.startswith("notifications/"):
                return
            else:
                if mid is not None:
                    self.error(mid, -32601, f"Method not found: {method}")
                return
        except Exception as e:
            log(f"{method} failed: {e!r}")
            if mid is not None:
                self.error(mid, -32603, str(e))
            return
        if mid is not None:
            self.send({"jsonrpc": "2.0", "id": mid, "result": result})

    def _tools_call(self, mid, params):
        try:
            result = call_tool(self.cat, params.get("name"), params.get("arguments"))
            self.send({"jsonrpc": "2.0", "id": mid, "result": result})
        except Exception as e:
            log(f"tools/call failed: {e!r}")
            self.error(mid, -32603, str(e))

    def _warm(self):
        try:
            self.cat.designs
            self.cat.apps
        except Exception as e:
            log(f"loading data failed: {e!r}")

    def serve(self):
        log(f"serving over stdio ({self.cat.src.mode}: {self.cat.src.root or RAW_BASE})")
        stdin = sys.stdin.buffer
        for raw in stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                self.error(None, -32700, "Parse error")
                continue
            if isinstance(msg, list):
                if not msg:
                    self.error(None, -32600, "Invalid Request: empty batch")
                for m in msg:
                    self.dispatch(m)
            else:
                self.dispatch(msg)
        self.pool.shutdown(wait=True)  # answer everything in flight before exiting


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
