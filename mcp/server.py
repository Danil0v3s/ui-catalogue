#!/usr/bin/env python3
"""UI Catalogue MCP server.

Search 5,600+ designs and 66,000+ captioned app screens, find whole flows, and
let the model look at them, in the spirit of the Mobbin MCP. Python 3.9+
standard library only.

Runs over stdio (newline-delimited JSON-RPC, as the MCP spec describes). Hosts
that support MCP Apps also get an interactive gallery for search results.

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
import bisect
import gzip
import html
import json
import math
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from array import array
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SERVER_NAME = "ui-catalogue"
SERVER_VERSION = "2.0.0"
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
UI Catalogue: a free design reference library. 5,627 designs (sites, UI elements, motion, graphics, ads, app shots; images and videos) and 192 real apps with 66,846 captioned screens, each labelled with its screen type (Login, Checkout, Subscription and Paywall…) and UI elements.

Typical flow:
- App screens: search_screens finds screens by what they show, across every app ("paywall with annual plan", "2fa code entry", "spotify onboarding"). Write queries the way you'd describe the screen; app names and platform words in the query are understood. search_flows returns whole sequences (onboarding, checkout, cancelling a subscription) as ordered screens. get_app walks one app end to end.
- Designs: search_designs (free text plus section/category/tag filters; list_filters gives valid values). similar_designs finds more like one you liked.
- Look before you recommend: captions are good, but view_images shows the real thing. Videos are viewed through their poster frame; give the user the video url to watch it.
- Show the user: make_board lays out a search's results (or references you picked) as an HTML file with the images embedded. If your app renders HTML files in the chat, show it there; otherwise give the user the path. Offer one when the user is comparing several screens, flows or designs.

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

    def data_file(self, rel, optional=False):
        if self.root:
            p = self.root / rel
            return p if p.is_file() or not optional else None
        p = self.cache / rel
        if not p.is_file():
            log(f"downloading {rel} from GitHub…")
            try:
                _write_atomic(p, _http_get(self.url(rel), timeout=300))
            except urllib.error.HTTPError as e:
                if optional and e.code == 404:
                    return None
                raise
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


# ---------------------------------------------------------------- text analysis

_WORD = re.compile(r"[a-z0-9]+")


_DOUBLE = re.compile(r"([bdfgkmnprt])\1$")


def stem(w):
    """A light suffix stripper: plurals, -ing, -ed and a final -e, so "pricing",
    "prices" and "price" meet, as do "finishing" and "finished"."""
    if len(w) > 4 and w.endswith("ies"):
        w = w[:-3] + "y"
    elif len(w) > 4 and w.endswith(("ches", "shes", "sses", "xes")):
        w = w[:-2]
    elif len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        w = w[:-1]
    if len(w) > 5 and w.endswith("ing"):
        w = _DOUBLE.sub(r"\1", w[:-3])
    elif len(w) > 4 and w.endswith("ed") and not w.endswith("eed"):
        w = _DOUBLE.sub(r"\1", w[:-2])
    if len(w) > 4 and w.endswith("e") and not w.endswith("ee"):
        w = w[:-1]
    return w


def words(text):
    return _WORD.findall((text or "").lower())


# Skipped when pairing adjacent words, so "list of items" pairs as list_item
# and "drag and drop" as drag_drop. Phrasal words (in, out, up, to, on, off)
# stay, so "sign in" and "log out" remain phrases.
PAIR_SKIP = {"a", "an", "the", "and", "with", "of", "for", "at", "by", "from", "its", "it", "their", "this", "that", "as", "is", "are", "or", "your", "his", "her", "s"}


def _pairs(ws):
    ws = [w for w in ws if w not in PAIR_SKIP]
    return [f"{a}_{b}" for a, b in zip(ws, ws[1:])]


def analyze(text):
    """Stemmed words plus adjacent-word pairs ("sign_in"), so phrases can be
    matched exactly and "pull to refresh" doesn't match "pull request"."""
    ws = [stem(w) for w in words(text)]
    toks = set(ws)
    toks.update(_pairs(ws))
    return toks


def phrase_tokens(phrase):
    """Index tokens that a phrase must all match: the word for one word, the
    adjacent pairs for several."""
    ws = [stem(w) for w in words(phrase)]
    if len(ws) == 1:
        return tuple(ws)
    return tuple(_pairs(ws)) or tuple(ws)


def norm(text):
    return " ".join(words(text))


_popcount = getattr(int, "bit_count", None) or (lambda x: bin(x).count("1"))  # int.bit_count is 3.10+

# Words that carry no meaning in a search query.
STOP = set("""
a an the and or of for to in on at by with from into onto over under about as is are was were be been being it its
this that these those there here how what which who whom whose where when why do does did doing can could should would
will shall may might must i me my we our you your they them their he she his her him s show shows showing shown find
finding give get gets looking look want need some any all example examples like such very really just please good great
best nice cool one ones lets let using use used way ways after before when while than then also into user users people
someone
""".split())
# Extra filler when searching app screens: every result is a screen of an app.
SCREEN_FILLER = {"screen", "screens", "page", "pages", "view", "views", "ui", "ux", "app", "apps", "interface", "design", "designs", "mobile", "web", "flow", "flows"}
PLATFORM_WORDS = {"ios": "mobile", "iphone": "mobile", "android": "mobile", "mobile": "mobile", "phone": "mobile",
                  "web": "web", "desktop": "web", "website": "web", "browser": "web", "webapp": "web"}

# UI vocabulary: phrases that mean the same thing. A query using any of them
# also matches the others, at a slightly lower weight than the words typed.
SYNONYMS = [
    ["sign in", "log in", "login", "signin", "log on"],
    ["sign up", "signup", "register", "registration", "create account", "create an account"],
    ["log out", "logout", "sign out", "signout"],
    ["2fa", "two factor", "otp", "one time code", "one time password", "verification code", "security code", "sms code", "authentication code", "passcode"],
    ["cart", "basket", "shopping bag", "bag"],
    ["settings", "preferences", "setting", "preference"],
    ["paywall", "subscription", "premium", "upgrade", "membership"],
    ["delete", "remove", "deactivate"],
    ["empty state", "no results", "nothing found", "no items", "empty"],
    ["pull to refresh", "refresh", "reload"],
    ["toggle", "switch"],
    ["dark mode", "dark theme", "night mode"],
    ["popup", "pop up", "modal", "dialog", "overlay"],
    ["toast", "snackbar"],
    ["nav", "navigation", "navbar", "nav bar", "navigation bar", "menu"],
    ["tab bar", "tabbar", "bottom navigation", "bottom nav", "dock"],
    ["ecommerce", "e commerce", "online store", "shop", "store", "retail"],
    ["onboarding", "onboard", "welcome", "get started", "walkthrough", "intro"],
    ["chatbot", "chat bot", "ai assistant", "assistant", "chat"],
    ["ai", "artificial intelligence", "llm", "gpt"],
    ["forgot password", "reset password", "password reset", "recover password"],
    ["invite", "refer", "referral"],
    ["date picker", "datepicker", "calendar"],
    ["chart", "graph"],
    ["credit card", "debit card", "payment card", "card details", "payment method"],
    ["glassmorphism", "glass", "frosted"],
    ["loading", "loader", "spinner", "skeleton", "progress indicator"],
    ["upload", "drag and drop", "dropzone"],
    ["rate", "rating", "star rating"],
    ["error", "failed", "failure", "declined", "went wrong"],
    ["workout", "exercise", "training"],
    ["testimonial", "testimonials", "customer quotes"],
    ["push notification", "notification", "notifications"],
    ["permission", "allow access", "enable access"],
    ["profile", "account page", "my account"],
    ["dashboard", "analytics"],
    ["send money", "transfer money", "money transfer"],
    ["ad", "ads", "advert", "advertisement", "advertising"],
    ["pick", "choose", "select", "selection", "picker", "chooser"],
]
SYNONYM_WEIGHT = 0.85


def _build_synonyms():
    table = {}
    for group in SYNONYMS:
        alts = [(phrase_tokens(p), p) for p in group]
        for p in group:
            key = tuple(stem(w) for w in words(p))
            table[key] = alts
    return table


SYNONYM_TABLE = _build_synonyms()
SYNONYM_MAXLEN = max(len(k) for k in SYNONYM_TABLE)


# ---------------------------------------------------------------- ranking

# Field weights. Screen types are pixlpin's human labels, so they count about
# as much as the caption; UI elements and the app name a little.
DESIGN_FIELDS = {"title": 3.0, "tags": 2.0, "category": 2.0, "creator": 1.0, "description": 1.0}
SCREEN_FIELDS = {"caption": 1.0, "types": 0.8, "elements": 0.4, "app": 0.5}

class Corpus:
    """BM25F over a few weighted fields with an inverted index.

    Documents are token sets per field. A query is a list of slots; each slot
    has alternative token tuples (a word, a phrase, synonyms) and matches a
    document when any alternative does. Scores add up over slots, then are
    scaled by how much of the query (by rarity) the document covers, so a
    document missing a rare word ranks well below one that has them all, and
    a document missing only a common word loses little."""

    K1 = 1.2
    B = 0.75

    def __init__(self, fields):
        self.fields = fields  # {name: weight}
        self.post = {f: {} for f in fields}
        self.lens = {f: array("H") for f in fields}
        self.n = 0
        self.fac = None
        self._cache = {}
        self._cache_lock = threading.Lock()
        self._vocab = None

    def add(self, doc):
        i = self.n
        self.n += 1
        for f in self.fields:
            toks = doc.get(f) or ()
            self.lens[f].append(min(len(toks), 65535))
            p = self.post[f]
            for t in toks:
                lst = p.get(t)
                if lst is None:
                    p[t] = [i]
                else:
                    lst.append(i)
        return i

    def finalize(self):
        self.fac = {}
        for f, w in self.fields.items():
            lens = self.lens[f]
            avg = (sum(lens) / len(lens)) if lens else 1.0
            avg = avg or 1.0
            self.fac[f] = array("d", (w / ((1 - self.B) + self.B * (n / avg)) for n in lens))

    def has(self, t):
        return any(t in p for p in self.post.values())

    def prefix_variants(self, t, limit=30):
        if self._vocab is None:
            self._vocab = sorted({t for p in self.post.values() for t in p if "_" not in t})
        out, j = [], bisect.bisect_left(self._vocab, t)
        while j < len(self._vocab) and self._vocab[j].startswith(t) and len(out) < limit:
            out.append(self._vocab[j])
            j += 1
        return out

    def contrib(self, t):
        """-> ({doc: bm25 score of token t}, idf)"""
        hit = self._cache.get(t)
        if hit is not None:
            return hit
        tf = {}
        df = 0
        for f in self.fields:
            lst = self.post[f].get(t)
            if not lst:
                continue
            df = max(df, len(lst))
            fac = self.fac[f]
            get = tf.get
            for i in lst:
                tf[i] = get(i, 0.0) + fac[i]
        idf = math.log(1 + (self.n - df + 0.5) / (df + 0.5)) if df else 0.0
        k1 = self.K1
        out = ({i: idf * x * (k1 + 1) / (x + k1) for i, x in tf.items()}, idf)
        with self._cache_lock:
            if len(self._cache) > 2048:
                self._cache.clear()
            self._cache[t] = out
        return out

    def score(self, slots, allowed=None):
        """-> (sorted [(score, doc)], coverage {doc: 0..1}, best coverage)"""
        total, covered = {}, {}
        need = 0.0
        for slot in slots:
            best, slot_idf = {}, 0.0
            # a synonym never counts for more than the word typed: a rare
            # synonym ("membership") must not outrank the word itself ("paywall")
            typed_idf = 0.0
            for n_alt, (toks, w) in enumerate(slot["alts"]):
                if len(toks) == 1:
                    d, idf = self.contrib(toks[0])
                    if not d:
                        continue
                    if n_alt == 0 and "synonyms" in slot:
                        typed_idf = idf
                    elif typed_idf and idf > typed_idf:
                        w *= typed_idf / idf
                    slot_idf = max(slot_idf, idf * w)
                    for i, s in d.items():
                        v = w * s
                        if v > best.get(i, 0.0):
                            best[i] = v
                else:
                    ds = [self.contrib(t) for t in toks]
                    if not all(d for d, _ in ds):
                        continue
                    idf = sum(x for _, x in ds) / len(ds)
                    if n_alt == 0 and "synonyms" in slot:
                        typed_idf = idf
                    elif typed_idf and idf > typed_idf:
                        w *= typed_idf / idf
                    slot_idf = max(slot_idf, w * idf)
                    ds.sort(key=lambda x: len(x[0]))
                    first, rest = ds[0][0], [d for d, _ in ds[1:]]
                    for i, s in first.items():
                        if all(i in d for d in rest):
                            v = w * (s + sum(d[i] for d in rest)) / len(ds)
                            if v > best.get(i, 0.0):
                                best[i] = v
            if not best:
                if slot["required"]:
                    slot["missing"] = True
                continue
            weight = slot.get("weight", 1.0)
            for i, v in best.items():
                total[i] = total.get(i, 0.0) + v * weight
            if slot["required"]:
                need += slot_idf
                for i in best:
                    covered[i] = covered.get(i, 0.0) + slot_idf
        if not total:
            return [], {}, 0.0
        need = need or 1.0
        cov = {i: covered.get(i, 0.0) / need for i in total}
        if allowed is not None:
            neg = [(-(s * cov[i] * cov[i]), i) for i, s in total.items() if cov[i] > 0 and i in allowed]
        else:
            neg = [(-(s * cov[i] * cov[i]), i) for i, s in total.items() if cov[i] > 0]
        neg.sort()  # plain tuple sort: best first, ties by document order
        best_cov = max((cov[i] for _, i in neg), default=0.0)
        return [(-ns, i) for ns, i in neg], cov, best_cov


def build_slots(ws, corpus, notes):
    """Turn query words (already filtered for apps/platforms) into slots."""
    slots = []
    stems = [stem(w) for w in ws]
    i = 0
    content = []  # (stemmed word, original) kept for bigram bonuses
    while i < len(ws):
        # longest synonym phrase starting here
        for n in range(min(SYNONYM_MAXLEN, len(ws) - i), 0, -1):
            key = tuple(stems[i : i + n])
            if key in SYNONYM_TABLE and not (n == 1 and ws[i] in STOP):
                typed = phrase_tokens(" ".join(ws[i : i + n]))
                others = [(a, p) for a, p in SYNONYM_TABLE[key] if a != typed]
                alts = [(typed, 1.0)] + [(a, SYNONYM_WEIGHT) for a, _ in others]
                slots.append({"label": " ".join(ws[i : i + n]), "alts": alts, "required": True, "synonyms": [p for _, p in others]})
                content.extend(stems[i : i + n])
                i += n
                break
        else:
            w, s = ws[i], stems[i]
            i += 1
            if w in STOP or not s:
                continue
            alts = [((s,), 1.0)]
            if not corpus.has(s):
                variants = corpus.prefix_variants(s) if len(s) >= 3 else []
                if variants:
                    alts = [((v,), 0.9) for v in variants]
                    notes.append(f"'{w}' read as a prefix of: {', '.join(variants[:5])}{'…' if len(variants) > 5 else ''}")
            slots.append({"label": w, "alts": alts, "required": True})
            content.append(s)
    # adjacent pairs of typed words reward phrases ("kanban board", "apple pay")
    for pair in _pairs(stems):
        a, b = pair.split("_", 1)
        if a in STOP and b in STOP:
            continue
        slots.append({"label": f"{a} {b}", "alts": [((pair,), 1.0)], "required": False, "weight": 0.5})
    return slots


def diversify(ids, key_of, cap, need):
    """Keep at most `cap` results per key in order; the rest follow after.
    Stops once `need` results are placed: the order up to there is the same
    whatever `need` is, so pages stay consistent."""
    if not cap:
        return ids
    seen, first, rest = {}, [], []
    n = 0
    for n, i in enumerate(ids, 1):
        k = key_of[i]
        c = seen.get(k, 0)
        (first if c < cap else rest).append(i)
        seen[k] = c + 1
        if len(first) >= need:
            break
    else:
        n = len(ids)
    return first + rest + list(ids[n:])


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
        corpus = Corpus(dict(DESIGN_FIELDS))
        by_tag, by_section, by_category, by_type = {}, {}, {}, {}
        tag_counts, tag_bits = {}, {}
        with open(self.src.data_file("data/designs.jsonl"), encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                d = json.loads(line)
                tags = d.get("tags") or []
                creator = (d.get("creator") or {}).get("name") or ""
                i = corpus.add({
                    "title": analyze(d.get("title")) | analyze((d.get("slug") or "").replace("-", " ")),
                    "tags": set().union(*map(analyze, tags)) if tags else set(),
                    "category": analyze(d.get("category")) | analyze(d.get("section")),
                    "creator": analyze(creator),
                    "description": analyze(d.get("description")),
                })
                d["_i"] = i
                d["_title_norm"] = norm(d.get("title"))
                d["_creator_lower"] = creator.lower()
                d["_tags_lower"] = frozenset(t.lower() for t in tags)
                mask = 0
                for tl in d["_tags_lower"]:
                    mask |= 1 << tag_bits.setdefault(tl, len(tag_bits))
                d["_tagmask"], d["_ntags"] = mask, len(d["_tags_lower"])
                for t in tags:
                    by_tag.setdefault(t.lower(), set()).add(i)
                    tag_counts[t] = tag_counts.get(t, 0) + 1
                by_section.setdefault((d.get("section") or "").lower(), set()).add(i)
                by_category.setdefault((d.get("category") or "").lower(), set()).add(i)
                by_type.setdefault(d.get("type"), set()).add(i)
                items.append(d)
                by_id[d["id"]] = d
                by_id[d["slug"]] = d
        corpus.finalize()
        self.design_by_id = by_id
        self.design_corpus = corpus
        self.by_tag, self.by_section, self.by_category, self.by_type = by_tag, by_section, by_category, by_type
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
        # screen types and UI elements with their synonym words (optional file)
        type_words = {}
        tax_path = self.src.data_file("data/screen_taxonomy.json", optional=True)
        self.taxonomy = json.loads(Path(tax_path).read_text()) if tax_path else {}
        for group in ("screens", "elements"):
            for t in self.taxonomy.get(group, []):
                type_words[t["name"]] = analyze(t["name"]).union(*(analyze(w) for w in t.get("words") or []))
        type_counts = {}

        apps, screens = [], []
        app_corpus = Corpus({"name": 3.0, "topics": 1.0})
        corpus = Corpus(dict(SCREEN_FIELDS))
        by_platform = {}
        with open(self.src.data_file("data/apps.jsonl"), encoding="utf-8") as f:
            for line in f:
                if not line.strip():
                    continue
                a = json.loads(line)
                name_tok = analyze(a["name"]) | analyze(a["slug"].replace("-", " "))
                app_corpus.add({"name": name_tok, "topics": analyze(" ".join(a.get("screen_topics") or []))})
                start = len(screens)
                for s in a.get("screens") or []:
                    s["app_id"], s["app"], s["platform"] = a["id"], a["name"], a["platform"]
                    types, elements = s.get("types") or [], s.get("elements") or []
                    for t in types:
                        type_counts[t] = type_counts.get(t, 0) + 1
                    corpus.add({
                        "caption": analyze(s.get("caption")),
                        "types": set().union(*(type_words.get(t) or analyze(t) for t in types)) if types else (),
                        "elements": set().union(*(type_words.get(t) or analyze(t) for t in elements)) if elements else (),
                        "app": name_tok,
                    })
                    screens.append(s)
                a["_range"] = range(start, len(screens))
                by_platform.setdefault(a["platform"], set()).update(a["_range"])
                apps.append(a)
        corpus.finalize()
        app_corpus.finalize()
        self.screens = screens
        self.screen_app = [s["app_id"] for s in screens]
        self.screen_by_file = {s["file"]: s for s in screens}
        self.app_corpus, self.screen_corpus = app_corpus, corpus
        self.screens_by_platform = by_platform
        self.type_counts = dict(sorted(type_counts.items(), key=lambda kv: -kv[1]))

        # App names that can be recognised inside a query ("spotify onboarding").
        # A name is only used that way when it rarely appears in other apps'
        # captions, so "Open" or "Shop" stay ordinary words.
        by_name = {}
        for a in apps:
            by_name.setdefault(tuple(words(a["name"])), []).append(a)
        # Brand names other apps mention ("Share to Instagram") are still used:
        # they show up capitalised mid-sentence, unlike "plain" or "open".
        self.query_app_names = {}
        for key, group in by_name.items():
            if not key or (len(key) == 1 and len(key[0]) < 3):
                continue
            tok = phrase_tokens(" ".join(key))
            own = set().union(*(a["_range"] for a in group))
            post = [set(corpus.post["caption"].get(t, ())) for t in tok]
            foreign = set.intersection(*post) - own if post else set()
            if len(foreign) > 25:
                name = group[0]["name"]
                pat = re.compile(r"(?<![.!?]\s)(?<!^)\b" + r"\W+".join(map(re.escape, name.split())) + r"\b", re.I)
                found = capital = 0
                for i in list(foreign)[:400]:
                    for m in pat.finditer(screens[i].get("caption") or ""):
                        found += 1
                        capital += m.group(0)[0].isupper()
                if not found or capital / found < 0.9 or len(foreign) > 200:
                    continue
            self.query_app_names[key] = group
        self.query_app_maxlen = max((len(k) for k in self.query_app_names), default=1)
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
        out = {"app": s["app"], "app_id": s["app_id"], "platform": s["platform"], "position": s["position"], "caption": s.get("caption"), "path": s["file"]}
        if s.get("types"):
            out["types"] = s["types"]
        return out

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

    # -- query understanding for screens

    def read_screen_query(self, query, args):
        """Split a screen query into app filter, platform filter and slots."""
        self.apps
        ws = words(query)
        notes, interpreted = [], {}
        apps = None
        platform = args.get("platform")
        if "app" in args:
            apps = self.find_apps(args["app"], platform)
            if not apps:
                raise ToolError(f"No app matches {args['app']!r}{' on ' + platform if platform else ''}. Use list_apps to find one.")
        else:
            # app names inside the query
            i, kept = 0, []
            while i < len(ws):
                for n in range(min(self.query_app_maxlen, len(ws) - i), 0, -1):
                    key = tuple(ws[i : i + n])
                    if key in self.query_app_names:
                        apps = (apps or []) + self.query_app_names[key]
                        i += n
                        break
                else:
                    kept.append(ws[i])
                    i += 1
            ws = kept
        if not platform:
            hits = [PLATFORM_WORDS[w] for w in ws if w in PLATFORM_WORDS]
            if len(set(hits)) == 1 and len(ws) > len(hits):
                platform = hits[0]
                interpreted["platform"] = platform
                ws = [w for w in ws if w not in PLATFORM_WORDS]
        if platform and apps:
            apps = [a for a in apps if a["platform"] == platform] or apps
        if apps and "app" not in args:
            interpreted["apps"] = sorted({f"{a['name']} ({a['platform']})" for a in apps})
        ws = [w for w in ws if w not in SCREEN_FILLER] or ws
        slots = build_slots(ws, self.screen_corpus, notes)
        allowed = None
        if apps:
            allowed = set().union(*(a["_range"] for a in apps))
        elif platform:
            allowed = self.screens_by_platform.get(platform, set())
        if slots:
            interpreted["terms"] = [s["label"] for s in slots if s["required"]]
            syn = {s["label"]: s["synonyms"][:4] for s in slots if s.get("synonyms")}
            if syn:
                interpreted["also_matching"] = syn
        return slots, allowed, interpreted, notes, bool(apps)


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
        elif typ == "object":
            if isinstance(v, str):
                try:
                    v = json.loads(v)
                except ValueError:
                    pass
            if not isinstance(v, dict):
                raise ToolError(f"{key} must be a JSON object")
            if len(dumps(v)) > 4 * MAX_STRING:
                raise ToolError(f"{key} is too long")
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

    query = args.get("query", "")
    slots = build_slots(words(query), cat.design_corpus, notes)
    interpreted = None
    if any(s["required"] for s in slots):
        ranked, cov, best_cov = cat.design_corpus.score(slots, allowed)
        qn = norm(query)
        ranked.sort(key=lambda x: (-(x[0] + (50 if designs[x[1]]["_title_norm"] == qn else 0)), -cov[x[1]], designs[x[1]].get("published") or "", x[1]))
        ids = [i for _, i in ranked]
        if ranked and best_cov < 0.999:
            notes.append("No design matched every word of the query; these match most of them.")
        missing = [s["label"] for s in slots if s.get("missing")]
        if missing:
            notes.append(f"Nothing in the catalogue matches: {missing}")
        interpreted = {"terms": [s["label"] for s in slots if s["required"]]}
        syn = {s["label"]: s["synonyms"][:4] for s in slots if s.get("synonyms")}
        if syn:
            interpreted["also_matching"] = syn
    else:
        ids = sorted(allowed) if allowed is not None else range(len(designs))  # file order: newest first
    ranked_items = [designs[i] for i in ids]
    page, meta = _page(ranked_items, args)
    out = {**meta, "results": [cat.design_summary(d) for d in page]}
    if interpreted:
        out["interpreted"] = interpreted
    if notes:
        out["notes"] = notes
    if not ranked_items:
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


_RANK_CACHE = {}
_RANK_LOCK = threading.Lock()


def _rank_screens(cat, args):
    """Ranked screens for a query as aligned arrays (ids, scores, coverage),
    cached in compact form so paging and repeats are instant."""
    key = (id(cat), args.get("query", ""), args.get("app"), args.get("platform"))
    with _RANK_LOCK:
        hit = _RANK_CACHE.get(key)
    if hit is None:
        ranked, cov, interpreted, notes, app_scoped = _rank_screens_uncached(cat, args)
        ids = array("i", [i for _, i in ranked])
        hit = (ids, array("d", [sc for sc, _ in ranked]), array("d", [cov[i] for i in ids]), interpreted, notes, app_scoped)
        with _RANK_LOCK:
            if len(_RANK_CACHE) >= 12:
                _RANK_CACHE.pop(next(iter(_RANK_CACHE)))
            _RANK_CACHE[key] = hit
    ids, scores, covs, interpreted, notes, app_scoped = hit
    return ids, scores, covs, dict(interpreted), list(notes), app_scoped


def _rank_screens_uncached(cat, args):
    slots, allowed, interpreted, notes, app_scoped = cat.read_screen_query(args.get("query", ""), args)
    if not any(s["required"] for s in slots):
        raise ToolError("query must contain words that describe the screen, e.g. 'checkout with apple pay'.")
    ranked, cov, best_cov = cat.screen_corpus.score(slots, allowed)
    if not ranked and allowed is not None and interpreted.get("apps") and "app" not in args:
        notes.append(f"No screens in {interpreted['apps']} match; searched every app instead.")
        interpreted.pop("apps")
        ranked, cov, best_cov = cat.screen_corpus.score(slots, cat.screens_by_platform.get(interpreted.get("platform")) if interpreted.get("platform") else None)
        app_scoped = False
    if ranked and best_cov < 0.999:
        notes.append("No screen matched every word of the query; these match most of them.")
    missing = [s["label"] for s in slots if s.get("missing")]
    if missing:
        notes.append(f"Nothing in the catalogue matches: {missing}")
    return ranked, cov, interpreted, notes, app_scoped


def tool_search_screens(cat, args):
    screens = cat.screens if cat.apps else []
    ids, _, _, interpreted, notes, app_scoped = _rank_screens(cat, args)
    ids = list(ids)
    cap = 1 if args["one_per_app"] else (0 if app_scoped else args["max_per_app"])
    if args["one_per_app"]:
        seen, uniq = set(), []
        for i in ids:
            if screens[i]["app_id"] not in seen:
                seen.add(screens[i]["app_id"])
                uniq.append(i)
        ids = uniq
    else:
        ids = diversify(ids, cat.screen_app, cap, args["offset"] + args["limit"])
    page, meta = _page(ids, args)
    out = {**meta, "interpreted": interpreted, "results": [cat.screen_summary(screens[i]) for i in page]}
    if notes:
        out["notes"] = notes
    return out


FLOW_CONTINUITY = 0.1  # adjacent-screen similarity that keeps a flow going
FLOW_MAX = 40


def _content(s):
    c = s.get("_content")
    if c is None:
        c = s["_content"] = frozenset(stem(w) for w in words(s.get("caption")) if w not in STOP and w not in SCREEN_FILLER)
    return c


def _continuity(a, b):
    """How much screen b looks like it continues screen a's flow: shared screen
    types and shared caption words. Inside real flows this averages about 0.3,
    across flow boundaries about 0.1."""
    ta, tb = set(a.get("types") or ()), set(b.get("types") or ())
    ca, cb = _content(a), _content(b)
    jt = len(ta & tb) / len(ta | tb) if ta | tb else 0.0
    jc = len(ca & cb) / len(ca | cb) if ca | cb else 0.0
    return 0.5 * jt + 0.5 * jc


# A matching success screen ("subscription canceled") ends a flow.
FLOW_END_TYPES = {"Acknowledgement and Success"}


def _grow_flow(screens, seed, lo, hi, rel):
    """Extend from the seed screen while the next screens continue it (similar
    screen, or one that matches the query). Skips a single odd screen only
    when the one after it matches the query, and stops after a matching
    success screen."""
    def joins(cur, nxt):
        return nxt in rel or _continuity(screens[cur], screens[nxt]) >= FLOW_CONTINUITY

    end = seed
    while end + 1 < hi and end - seed < FLOW_MAX - 1:
        if end in rel and end + 1 not in rel and FLOW_END_TYPES.intersection(screens[end].get("types") or ()):
            break
        if joins(end, end + 1):
            end += 1
        elif end + 2 < hi and end + 2 in rel and end + 2 - seed < FLOW_MAX:
            end += 2
        else:
            break
    start = seed
    while start - 1 >= lo and seed - start < 5 and joins(start - 1, start) and (start - 1 in rel or _continuity(screens[start - 1], screens[start]) >= 2 * FLOW_CONTINUITY):
        start -= 1
    return start, end


def tool_search_flows(cat, args):
    screens = cat.screens if cat.apps else []
    ids, scores, covs, interpreted, notes, _ = _rank_screens(cat, args)
    if not ids:
        return {"total": 0, "interpreted": interpreted, "flows": [], "notes": notes + ["No screens match; try other words."]}
    app_of = {}
    for a in cat.apps:
        app_of[a["id"]] = a
    top = scores[0]
    rel = {i: sc for i, sc, cv in zip(ids, scores, covs) if sc >= 0.35 * top and cv >= 0.5}
    # seeds: the best screens, a few per app
    seeds, per_app_seeds = [], {}
    for i, sc in zip(ids, scores):
        a = screens[i]["app_id"]
        if per_app_seeds.get(a, 0) >= 3 * args["max_per_app"]:
            continue
        per_app_seeds[a] = per_app_seeds.get(a, 0) + 1
        seeds.append((sc, i))
        if len(seeds) >= 60:
            break
    flows, taken = [], {}
    for sc, i in seeds:
        a = screens[i]["app_id"]
        if any(lo <= i <= hi for lo, hi in taken.get(a, [])):
            continue  # already inside a flow we found
        rng = app_of[a]["_range"]
        lo, hi = _grow_flow(screens, i, rng.start, rng.stop, rel)
        if hi - lo + 1 < args["min_screens"]:
            continue
        taken.setdefault(a, []).append((lo, hi))
        score = sc + 0.5 * sum(rel.get(k, 0.0) for k in range(lo, hi + 1) if k != i)
        flows.append((score, lo, hi, i))
    flows.sort(key=lambda f: -f[0])
    per_app, picked = {}, []
    for f in flows:
        a = screens[f[1]]["app_id"]
        if per_app.get(a, 0) >= args["max_per_app"]:
            continue
        per_app[a] = per_app.get(a, 0) + 1
        picked.append(f)
    page, meta = _page(picked, args)
    out_flows = []
    for score, lo, hi, seed in page:
        span = list(range(lo, hi + 1))
        first = screens[lo]
        types = {}
        for i in span:
            for t in screens[i].get("types") or []:
                types[t] = types.get(t, 0) + 1
        step = max(1, len(span) // 4)
        out_flows.append({
            "app": first["app"], "app_id": first["app_id"], "platform": first["platform"],
            "positions": f"{first['position']}–{screens[hi]['position']}",
            "length": len(span),
            "best_match": screens[seed]["position"],
            "screen_types": sorted(types, key=lambda t: -types[t])[:3],
            "preview": [screens[i]["file"] for i in span[::step][:4]],
            "screens": [{"position": screens[i]["position"], "caption": screens[i].get("caption"), "path": screens[i]["file"], "match": i in rel} for i in span],
        })
    out = {**meta, "interpreted": interpreted, "flows": out_flows}
    if notes:
        out["notes"] = notes
    return out


def tool_list_apps(cat, args):
    apps = cat.apps
    ids = list(range(len(apps)))
    notes = []
    slots = build_slots(words(args.get("query", "")), cat.app_corpus, notes)
    if any(s["required"] for s in slots):
        ranked, _, _ = cat.app_corpus.score(slots)
        ids = [i for _, i in ranked]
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
    items = []
    for s in page:
        item = {"position": s["position"], "caption": s.get("caption"), "path": s["file"]}
        if s.get("types"):
            item["types"] = s["types"]
        items.append(item)
    return {**cat.app_summary(a), "screens": {**meta, "items": items}}


def tool_list_filters(cat, args):
    cat.designs, cat.apps
    tags = cat.tag_counts
    q = args.get("tag_query", "").lower()
    if q:
        tags = {t: n for t, n in tags.items() if q in t.lower()}
    return {
        "sections": cat.sections,
        "types": ["image", "video"],
        "app_platforms": ["web", "mobile"],
        "tags": tags,
        "screen_types": cat.type_counts,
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


# ---------------------------------------------------------------- boards

BOARD_TOOLS = ["search_screens", "search_flows", "get_app", "search_designs", "similar_designs"]
MAX_BOARD_IMAGES = 200

BOARD_CSS = """
:root{--b-bg:#fff;--b-fg:#111;--b-muted:#6b6b6b;--b-border:#e3e3e3;--b-card:#f6f6f6;--b-accent:#2f6fed}
@media (prefers-color-scheme:dark){:root{--b-bg:#111;--b-fg:#eee;--b-muted:#9a9a9a;--b-border:#2c2c2c;--b-card:#1b1b1b;--b-accent:#6d9bff}}
*{box-sizing:border-box}
@media (min-width:900px){body{padding:24px 32px}}
body{margin:0;background:var(--background,var(--b-bg));color:var(--foreground,var(--b-fg));font:14px/1.4 var(--font-sans,system-ui,-apple-system,sans-serif)}
a{color:inherit}
h1{margin:0;font-size:18px} h2{margin:0;font-size:15px}
.sub,.meta,.credit,figcaption,footer{color:var(--muted-foreground,var(--b-muted))}
.sub{margin:4px 0 18px;font-size:12px}
.shot{border:1px solid var(--border,var(--b-border));border-radius:var(--radius,8px);overflow:hidden;background:var(--card,var(--b-card));display:flex;align-items:center;justify-content:center;position:relative}
.shot img{max-width:100%;max-height:100%;display:block;cursor:zoom-in}
.hit .shot{border-color:var(--primary,var(--b-accent));box-shadow:0 0 0 1px var(--primary,var(--b-accent))}
.flow{margin:0 0 22px} .flow header{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 10px;margin:0 0 8px}
.flow header .meta{font-size:12px}
.strip{display:flex;gap:10px;overflow-x:auto;padding-bottom:6px}
.step{margin:0;flex:0 0 140px} .web .step{flex-basis:270px}
.step .shot{height:270px} .web .step .shot{height:170px}
.step figcaption{font-size:11px;margin-top:5px} .step figcaption b{color:var(--foreground,var(--b-fg))}
.grid{display:grid;gap:16px;grid-auto-flow:row dense;grid-template-columns:repeat(auto-fill,minmax(190px,1fr))}
.grid.designs{grid-template-columns:repeat(auto-fill,minmax(260px,1fr))}
.card{margin:0;min-width:0} .card.web{grid-column:span 2}
.card .shot{height:340px} .designs .card .shot,.card.design .shot{height:210px}
.card figcaption{margin-top:6px;font-size:12px}
.card .title{color:var(--foreground,var(--b-fg));font-weight:600;font-size:13px}
.card p{margin:3px 0 0}
.chips{display:flex;flex-wrap:wrap;gap:4px;margin-top:5px}
.chip{font-size:10.5px;padding:1px 6px;border-radius:999px;border:1px solid var(--border,var(--b-border))}
.badge{position:absolute;top:6px;left:6px;font-size:11px;padding:1px 7px;border-radius:999px;background:rgba(0,0,0,.65);color:#fff}
footer{margin-top:24px;font-size:11px}
#zoom{position:fixed;inset:0;background:rgba(0,0,0,.85);display:none;align-items:center;justify-content:center;cursor:zoom-out;padding:20px}
#zoom img{max-width:100%;max-height:100%}
"""

BOARD_JS = """
document.addEventListener('click',function(e){var z=document.getElementById('zoom');
if(e.target.closest('#zoom')){z.style.display='none';return}
if(e.target.matches('.shot img')){z.firstChild.src=e.target.src;z.style.display='flex'}});
"""


def boards_dir(cat):
    return Path(os.environ.get("UI_CATALOGUE_BOARDS") or (cat.src.cache / "boards")).expanduser()


def _esc(text):
    return html.escape(str(text or ""), quote=True)


def _safe_href(url):
    return url if isinstance(url, str) and re.match(r"^(https?|file)://", url) else None


def _media_href(cat, rel):
    """A link to a media file: the local copy if there is one, else GitHub."""
    local = cat.src.local_path(rel)
    return Path(local).as_uri() if local else cat.src.url(rel)


def _board_ref_item(cat, ref):
    """A hand-picked screen path or design id/path -> a board item."""
    label, rel = _resolve_ref(cat, ref)
    s = cat.screen_by_file.get(rel)
    if s:
        return {"kind": "screen", "path": rel, "title": s["app"], "text": s.get("caption"), "platform": s["platform"],
                "position": s["position"], "chips": s.get("types") or []}
    d = cat.design_by_id.get(label.get("id") or "")
    if not d:
        raise ToolError(f"Not in the catalogue: {ref!r}")
    creator = d.get("creator") or {}
    return {"kind": "design", "path": rel, "ref": d["id"], "title": d.get("title"), "text": d.get("description"),
            "chips": (d.get("tags") or [])[:4], "credit": creator.get("name"), "link": d.get("source_url") or creator.get("url"),
            "video": d.get("type") == "video"}


def _board_view(cat, args):
    """Run the search (or resolve the picked items) into the gallery's item model."""
    if ("tool" in args) == ("items" in args):
        raise ToolError("Give either tool (plus its args) or items, not both.")
    if "items" in args:
        cat.designs, cat.apps
        items, bad = [], []
        for r in args["items"]:
            try:
                items.append(_board_ref_item(cat, r))
            except ToolError:
                bad.append(r)
        if not items:
            raise ToolError(f"None of the items are design ids or catalogue media paths: {bad[:5]}")
        return {"view": "picked", "items": items, "notes": [f"Skipped unknown items: {bad[:10]}"] if bad else []}, "Picked references", None
    name = args["tool"]
    inner = validate(TOOLS_BY_NAME[name], args.get("args") or {})
    result = HANDLERS[name](cat, inner)
    if isinstance(result, tuple):
        result = result[0]
    view = ui_payload(cat, name, inner, result)
    if view["view"] == "message":
        raise ToolError(view.get("text") or f"{name} returned nothing to show.")
    q = inner.get("query")
    if name == "get_app":
        title = view["title"]
    elif name == "similar_designs":
        title = f"Like “{(result.get('like') or {}).get('title')}”"
    else:
        title = q[:1].upper() + q[1:] if q else "Designs"
    terms = (view.get("interpreted") or {}).get("terms")
    sub = [name.replace("_", " ")]
    if q:
        sub.append(f"query “{q}”" + (f" read as {', '.join(terms)}" if terms and [t.lower() for t in terms] != [q.lower()] else ""))
    return view, title, " · ".join(sub)


def _render_board(cat, view, title, subtitle, images):
    def img(path, alt):
        src = images.get(path)
        return f'<img src="{_esc(src)}" alt="{_esc(alt)}" loading="lazy">' if src else ""

    def chips(cs):
        return f'<div class="chips">{"".join(f"<span class=chip>{_esc(c)}</span>" for c in cs)}</div>' if cs else ""

    def screen_card(it):
        cls = f"card {it.get('platform') or ''}{' hit' if it.get('match') else ''}"
        return (f'<figure class="{cls}"><div class="shot">{img(it["path"], it.get("text"))}</div><figcaption>'
                f'<div class="title">{_esc(it.get("title"))}</div><div class="meta">{_esc(it.get("platform"))} · screen {_esc(it.get("position"))}</div>'
                f'<p>{_esc(it.get("text"))}</p>{chips(it.get("chips"))}</figcaption></figure>')

    def design_card(it):
        d = cat.design_by_id.get(it.get("ref") or "")
        link = _safe_href(it.get("link"))
        credit = it.get("credit")
        credit_html = (f'<a href="{_esc(link)}" target="_blank" rel="noopener">{_esc(credit or "source")}</a>' if link else _esc(credit)) if (credit or link) else ""
        video = ""
        if it.get("video") and d:
            vurl = _safe_href(_media_href(cat, (d.get("media") or {}).get("file")))
            video = f' · <a href="{_esc(vurl)}" target="_blank" rel="noopener">watch video</a>' if vurl else ""
        badge = '<span class="badge">▶ video</span>' if it.get("video") else ""
        return (f'<figure class="card design"><div class="shot">{badge}{img(it["path"], it.get("title"))}</div><figcaption>'
                f'<div class="title">{_esc(it.get("title"))}</div><div class="credit">{"by " + credit_html if credit_html else ""}{video}</div>'
                f'{chips(it.get("chips"))}</figcaption></figure>')

    def card(it):
        return design_card(it) if it.get("kind") == "design" else screen_card(it)

    kind = view["view"]
    if kind == "flows":
        parts = []
        for f in view["flows"]:
            steps = "".join(
                f'<figure class="step{" hit" if s.get("match") else ""}"><div class="shot">{img(s["path"], s.get("text"))}</div>'
                f'<figcaption><b>{n}</b> {_esc(s.get("text"))}</figcaption></figure>'
                for n, s in enumerate(f["items"], 1))
            platform = f["items"][0].get("platform") if f["items"] else ""
            parts.append(f'<section class="flow"><header><h2>{_esc(f["title"])}</h2><span class="meta">{_esc(f["subtitle"])}'
                         f'{" · " + _esc(", ".join(f["chips"])) if f.get("chips") else ""}</span></header>'
                         f'<div class="strip {_esc(platform)}">{steps}</div></section>')
        body = "".join(parts)
        if any(s.get("match") for f in view["flows"] for s in f["items"]):
            body += '<p class="sub">Outlined steps matched the query.</p>'
    else:
        items = view["items"]
        for it in items:
            it.setdefault("kind", "design" if kind == "designs" else "screen")
        grid_cls = "grid designs" if kind == "designs" else "grid"
        body = f'<div class="{grid_cls}">{"".join(card(it) for it in items)}</div>'

    apps = sorted({it.get("title") for it in (view.get("items") or []) if it.get("kind") == "screen"} |
                  {f["title"].split(" · ")[0] for f in view.get("flows") or []})
    owners = []
    if apps:
        owners.append(f"App screens belong to the companies that make {', '.join(apps)}.")
    if kind in ("designs", "picked") and any(it.get("kind") == "design" for it in view.get("items") or []):
        owners.append("Designs belong to the creators credited on each card.")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_esc(title)}</title><style>{BOARD_CSS}</style></head><body>
<h1>{_esc(title)}</h1><p class="sub">{_esc(subtitle or "")}</p>
{body}
<footer>{_esc(" ".join(owners))} Made with UI Catalogue.</footer>
<div id="zoom"><img alt=""></div><script>{BOARD_JS}</script>
</body></html>
"""


def tool_make_board(cat, args):
    view, title, subtitle = _board_view(cat, args)
    title = args.get("title") or title
    paths = [s["path"] for f in view.get("flows") or [] for s in f["items"]] + [it["path"] for it in view.get("items") or []]
    paths = [p for p in dict.fromkeys(paths) if p]
    if not paths:
        raise ToolError("Nothing to put on the board: the search returned no results.")
    notes = list(view.get("notes") or []) if view["view"] == "picked" else []
    if len(paths) > MAX_BOARD_IMAGES:
        notes.append(f"Only the first {MAX_BOARD_IMAGES} of {len(paths)} images were embedded; ask for fewer results.")
    futures = {p: IO_POOL.submit(load_image, cat, p) for p in paths[:MAX_BOARD_IMAGES]}
    images, failed = {}, 0
    for p, fut in futures.items():
        try:
            im = fut.result()
            images[p] = f"data:{im['mimeType']};base64,{im['data']}"
        except ToolError:
            failed += 1
    if failed:
        notes.append(f"{failed} image(s) could not be loaded and are left blank.")
    page = _render_board(cat, view, title, subtitle, images)
    out_dir = boards_dir(cat)
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:48] or "board"
    stamp = time.strftime("%Y%m%d-%H%M%S")
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        for n in range(1, 1000):
            path = out_dir / f"{stamp}-{slug}{'' if n == 1 else f'-{n}'}.html"
            try:
                with open(path, "x", encoding="utf-8") as fh:  # never overwrite an earlier board
                    fh.write(page)
                break
            except FileExistsError:
                continue
    except OSError as e:
        raise ToolError(f"Could not write the board to {out_dir}: {e}")
    count = sum(len(f["items"]) for f in view.get("flows") or []) or len(view.get("items") or [])
    out = {
        "path": str(path),
        "url": path.as_uri(),
        "title": title,
        "items": count,
        "flows": len(view["flows"]) if view.get("flows") else None,
        "size_kb": round(len(page.encode("utf-8")) / 1024),
        "show": "Give the user this file. If your app can render an HTML file in the chat, show it there; otherwise they can open it in any browser. It needs no network: images are embedded.",
    }
    if notes:
        out["notes"] = notes
    return {k: v for k, v in out.items() if v is not None}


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
        "description": "Search 5,627 designs (sites, UI elements, motion, graphics, ads, app shots) by free text over titles, tags, categories, creators and descriptions, with optional filters. Understands UI synonyms (popup/modal/dialog, nav/menu…). Returns ids, descriptions, tags, credits and a preview path; pass ids to view_images to see them. Examples: query='pricing table', tags=['Dark mode']; section='UI Elements', category='Buttons'; query='onboarding', type='video'.",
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
        "description": "Search 66,846 screens from 192 real web and mobile apps by what the screen shows. Write it the way you'd describe the screen: 'paywall with annual and monthly plans', '2fa code entry', 'spotify onboarding', 'empty inbox on ios'. Matches captions, screen types (Login, Checkout, Subscription and Paywall…), UI elements and UI synonyms; app names and platform words in the query filter by app and platform. Shows at most 2 screens per app unless you ask for one app. 'interpreted' shows how the query was read. Pass result paths to view_images.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": _str("What the screen shows."),
                "app": _str("App name, slug or id to search within (or just name the app in the query)."),
                "platform": _str("Platform.", enum=["web", "mobile"]),
                "max_per_app": _int("Most screens per app in the results (0 for no limit).", 2, 0, 50),
                "one_per_app": {"type": "boolean", "default": False, "description": "Only the best screen per app, for comparing how different apps solve the same screen."},
                **_paging(15),
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "search_flows",
        "title": "Search flows",
        "description": "Find whole user flows: runs of consecutive screens in an app that match the query, in order, e.g. 'onboarding', 'checkout with apple pay', 'cancel subscription', 'duolingo signup', 'reset password on web'. Each flow lists every screen with its caption and whether it matched, plus 4 preview paths to pass to view_images.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": _str("The flow, e.g. 'onboarding', 'adding a payment method'."),
                "app": _str("App name, slug or id (or name the app in the query)."),
                "platform": _str("Platform.", enum=["web", "mobile"]),
                "min_screens": _int("Shortest flow to return.", 3, 2, 50),
                "max_per_app": _int("Most flows per app.", 1, 1, 10),
                **_paging(5, 20),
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
        "description": "One app's screens in app order with captions and screen types, which shows its flows end to end (onboarding, checkout, settings…). Page through with offset. Pass paths to view_images.",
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
        "description": f"Return up to {MAX_IMAGES} images so you can look at them: design ids/slugs (videos give their poster frame) and/or media paths from search_screens, search_flows, get_app or get_design. Each image comes with its credit.",
        "inputSchema": {
            "type": "object",
            "properties": {"items": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": MAX_IMAGES, "description": "Design ids/slugs or 'media/...' paths."}},
            "required": ["items"],
            "additionalProperties": False,
        },
    },
    {
        "name": "make_board",
        "title": "Make a board",
        "description": "Lay out references as a self-contained HTML board the user can look at: flows as numbered strips with matching steps outlined, screens and designs as a grid with captions, screen types and credits. Images are embedded, so the file works offline. Either re-run a search (tool + the same args you used, so the board shows exactly those results) or pass items you picked across searches. Returns the file path: show it in chat if your app renders HTML files, otherwise give the user the path to open in a browser. Examples: tool='search_flows', args={'query': 'cancel subscription', 'limit': 3}; items=['media/apps/…/0012.webp', '01M8HBZ6…'], title='Paywall shortlist'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool": _str("Search to lay out.", enum=BOARD_TOOLS),
                "args": {"type": "object", "description": "Arguments for that tool, as you would pass them to it (query, app, platform, limit…)."},
                "items": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 60, "description": "Instead of a search: design ids/slugs or 'media/...' paths, in the order to show them."},
                "title": _str("Board title. Defaults to the query."),
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "list_filters",
        "title": "List filters",
        "description": "Sections and categories with counts, every design tag with its count (colors, theme, platform, layout, components, motion, industry), app platforms, and the screen types app screens are labelled with. Use it to pick exact filter values.",
        "inputSchema": {
            "type": "object",
            "properties": {"tag_query": _str("Only tags containing this text.")},
            "additionalProperties": False,
        },
    },
]

for t in TOOLS:
    t["annotations"] = {"readOnlyHint": True, "openWorldHint": False}
# make_board writes a new file each call (never overwrites one)
TOOLS[-2]["annotations"] = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False}

TOOLS_BY_NAME = {t["name"]: t for t in TOOLS}

HANDLERS = {
    "search_designs": tool_search_designs,
    "get_design": tool_get_design,
    "similar_designs": tool_similar_designs,
    "search_screens": tool_search_screens,
    "search_flows": tool_search_flows,
    "list_apps": tool_list_apps,
    "get_app": tool_get_app,
    "view_images": tool_view_images,
    "make_board": tool_make_board,
    "list_filters": tool_list_filters,
}


def call_tool(cat, name, args, ui=False):
    handler = HANDLERS.get(name)
    if not handler:
        return {"content": [{"type": "text", "text": f"Unknown tool: {name}. Available: {', '.join(HANDLERS)}"}], "isError": True}
    try:
        clean = validate(TOOLS_BY_NAME[name], args)
        result = handler(cat, clean)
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
    out = {"content": [{"type": "text", "text": dumps(result)}] + images}
    if ui and name in UI_TOOLS:
        try:
            out["structuredContent"] = ui_payload(cat, name, clean, result)
        except Exception as e:
            log(f"gallery payload for {name} failed: {e!r}")
    return out


# ---------------------------------------------------------------- gallery (MCP Apps)

GALLERY_URI = "ui://ui-catalogue/gallery.html"
GALLERY_MIME = "text/html;profile=mcp-app"
UI_EXTENSION = "io.modelcontextprotocol/ui"
UI_TOOLS = {"search_screens", "search_flows", "search_designs", "similar_designs", "get_app"}


def ui_payload(cat, name, args, result):
    """What the gallery view needs: image URLs and short labels. Hosts give it
    to the view only; the model reads the text content as usual."""
    url = cat.src.url

    def screen_item(s, extra=None):
        item = {"img": url(s["path"]), "ref": s["path"], "path": s["path"], "title": s.get("app"), "text": s.get("caption"),
                "platform": s.get("platform"), "position": s.get("position"), "chips": s.get("types") or []}
        if extra:
            item.update(extra)
        return item

    def design_item(d):
        creator = d.get("creator") or {}
        return {"img": url(d.get("preview")), "ref": d["id"], "path": d.get("preview"), "kind": "design", "title": d.get("title"), "text": d.get("description"),
                "chips": (d.get("tags") or [])[:4], "credit": creator.get("name"), "link": d.get("source_url") or creator.get("url"),
                "video": d.get("type") == "video", "section": d.get("section")}

    base = {"tool": name, "args": {k: v for k, v in args.items() if k not in ("offset",)}, "query": args.get("query"),
            "interpreted": result.get("interpreted"), "notes": result.get("notes"),
            "total": result.get("total"), "next_offset": result.get("next_offset")}
    if name == "search_screens":
        return {**base, "view": "screens", "items": [screen_item(s) for s in result["results"]]}
    if name in ("search_designs", "similar_designs"):
        return {**base, "view": "designs", "like": result.get("like"), "items": [design_item(d) for d in result["results"]]}
    if name == "search_flows":
        return {**base, "view": "flows", "flows": [
            {"title": f"{f['app']} · {f['platform']}", "subtitle": f"Screens {f['positions']} · {f['length']} steps", "chips": f.get("screen_types") or [],
             "items": [screen_item({**sc, "app": f["app"], "platform": f["platform"]}, {"match": sc["match"]}) for sc in f["screens"]]}
            for f in result["flows"]]}
    if name == "get_app":
        if result.get("ambiguous"):
            return {**base, "view": "message", "text": result.get("hint"), "items": []}
        sc = result["screens"]
        return {**base, "view": "app", "title": f"{result['name']} · {result['platform']}", "total": sc["total"], "next_offset": sc["next_offset"],
                "items": [screen_item({**it, "app": result["name"], "platform": result["platform"]}) for it in sc["items"]]}
    return {**base, "view": "message", "items": []}


# ---------------------------------------------------------------- JSON-RPC

class Server:
    def __init__(self, workers=4):
        self.cat = Catalogue(Source())
        self.out_lock = threading.Lock()
        # tools/call runs here, so a slow call (say, images over the network)
        # doesn't hold up pings or other calls.
        self.pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tool")
        # MCP Apps: on when the client says it can show HTML views (or forced on)
        self.ui = os.environ.get("UI_CATALOGUE_UI") == "1"
        self._gallery = None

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
                ext = ((params.get("capabilities") or {}).get("extensions") or {}).get(UI_EXTENSION) or {}
                if GALLERY_MIME in (ext.get("mimeTypes") or []):
                    self.ui = True
                # Load the indexes in the background so the first call is fast.
                threading.Thread(target=self._warm, daemon=True).start()
                caps = {"tools": {"listChanged": False}}
                if self.ui:
                    caps["resources"] = {}
                    caps["extensions"] = {UI_EXTENSION: {}}
                result = {
                    "protocolVersion": version,
                    "capabilities": caps,
                    "serverInfo": {"name": SERVER_NAME, "title": "UI Catalogue", "version": SERVER_VERSION},
                    "instructions": INSTRUCTIONS,
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": self.tool_list()}
            elif method == "resources/list" and self.ui:
                result = {"resources": [{"uri": GALLERY_URI, "name": "gallery", "title": "UI Catalogue gallery",
                                         "description": "Interactive gallery for search results", "mimeType": GALLERY_MIME}]}
            elif method == "resources/read" and self.ui:
                if params.get("uri") != GALLERY_URI:
                    return self.error(mid, -32002, f"Resource not found: {params.get('uri')}")
                result = {"contents": [{"uri": GALLERY_URI, "mimeType": GALLERY_MIME, "text": self.gallery_html(),
                                        "_meta": {"ui": {"csp": {"resourceDomains": ["https://raw.githubusercontent.com"]}, "prefersBorder": False}}}]}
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

    def tool_list(self):
        if not self.ui:
            return TOOLS
        out = []
        for t in TOOLS:
            if t["name"] in UI_TOOLS:
                t = {**t, "_meta": {"ui": {"resourceUri": GALLERY_URI}, "ui/resourceUri": GALLERY_URI}}
            out.append(t)
        return out

    def gallery_html(self):
        if self._gallery is None:
            local = Path(__file__).resolve().parent / "gallery.html"
            if local.is_file():
                self._gallery = local.read_text(encoding="utf-8")
            else:
                p = self.cat.src.data_file("mcp/gallery.html")
                self._gallery = Path(p).read_text(encoding="utf-8")
        return self._gallery

    def _tools_call(self, mid, params):
        try:
            result = call_tool(self.cat, params.get("name"), params.get("arguments"), ui=self.ui)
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
