"""Builds the machine-readable indexes and browse pages from output/*.csv.

Writes:
  data/designs.jsonl     one design per line, clean schema
  data/apps.jsonl        one app per line, with its screens
  data/screens.jsonl     one app screen per line, labelled with screen types and
                         UI elements when data/screen_taxonomy.json names them
  data/taxonomy.json     sections -> categories -> counts
  data/tags.json         tag -> {count, ids}
  data/creators.json     creator -> {url, ids}
  data/stats.json        totals
  media/designs/<id>/meta.json, media/apps/<id>/meta.json
  tags/README.md + tags/<Tag>.md
  creators/README.md + creators/<letter>.md

Usage: python3 scripts/build_ai_index.py
"""
import csv, json, os, re, shutil
from collections import Counter, defaultdict

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = lambda *a: os.path.join(ROOT, *a)
SECTION_ORDER = ["Apps & Screenshots", "Sites", "UI Elements", "Motion", "Graphic", "Ads"]
MIN_TAG = 10
PAGE = 400

def slug(s):
    return re.sub(r"[^A-Za-z0-9]+", "-", s.replace("&", "and")).strip("-")

def local(url):
    if not url or "/media/" not in url:
        return None
    p = "media/" + url.split("/media/", 1)[1].split("?")[0]
    return p if os.path.exists(P(p)) else None

def seconds(iso):
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", iso or "")
    if not m or not any(m.groups()):
        return None
    h, mi, s = (float(x) if x else 0 for x in m.groups())
    return round(h * 3600 + mi * 60 + s, 2)

def cell(s):
    return (s or "").replace("|", "\\|").replace("\n", " ").strip()

def dump(path, obj):
    with open(P(path), "w") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
        f.write("\n")

# ---------- designs ----------
designs = []
for r in csv.DictReader(open(P("output/designs.csv"))):
    file, poster = local(r["media_url"]), local(r["thumbnail"])
    if not (file or poster):
        continue
    file = file or poster
    cat = [c.strip() for c in (r["category"] or "").split(">") if c.strip()]
    kind = "video" if file.endswith((".mp4", ".webm")) else "image"
    designs.append({
        "id": file.split("/")[2],
        "slug": r["url"].rstrip("/").split("/")[-1],
        "title": r["title"],
        "description": r["description"],
        "section": cat[0] if cat else "Other",
        "category": cat[1] if len(cat) > 1 else None,
        "type": kind,
        "creator": {"name": r["creator"] or None, "url": r["creator_url"] or None},
        "source_url": r["source"] or None,
        "pixlpin_url": r["url"],
        "tags": sorted({k.strip() for k in (r["keywords"] or "").split(",") if k.strip()}),
        "published": (r["published"] or "")[:10] or None,
        "media": {
            "file": file,
            "poster": poster if poster != file else None,
            "width": int(r["width"]) if r["width"] else None,
            "height": int(r["height"]) if r["height"] else None,
            "duration_s": seconds(r["duration"]) if kind == "video" else None,
        },
    })
designs.sort(key=lambda d: (d["published"] or "", d["id"]), reverse=True)

# ---------- apps ----------
apps = {}
for r in csv.DictReader(open(P("output/apps.csv"))):
    m = re.search(r"Screens include (.+?)\.", r["description"] or "")
    topics = [t.strip() for t in re.split(r",| and ", m.group(1))] if m else []
    apps[r["url"]] = {
        "id": None, "slug": r["url"].rstrip("/").split("/")[-1], "name": r["name"],
        "platform": "web" if " Web UI" in (r["page_title"] or "") else "mobile",
        "screen_topics": [t for t in topics if t],
        "pixlpin_url": r["url"], "screens": [],
    }
# screen types and UI elements, from pixlpin's term ids (see build_screen_taxonomy.py)
term_names = {}
if os.path.exists(P("data/screen_taxonomy.json")):
    tax = json.load(open(P("data/screen_taxonomy.json")))
    term_names = {t["id"]: (group, t["name"]) for group in ("screens", "elements") for t in tax.get(group, [])}
screen_terms = {}
for name in os.listdir(P("output/app_screens")) if os.path.isdir(P("output/app_screens")) else []:
    d = json.load(open(P("output/app_screens", name)))
    for s in d["screens"]:
        screen_terms[(d["slug"], s["position"])] = s.get("terms") or []

screens = []
for r in csv.DictReader(open(P("output/app_screens.csv"))):
    a, f = apps.get(r["app_url"]), local(r["image_url"])
    if not (a and f):
        continue
    a["id"] = a["id"] or f.split("/")[2]
    s = {"file": f, "position": int(r["position"]), "caption": r["caption"]}
    if term_names:
        named = [term_names[t] for t in screen_terms.get((a["slug"], s["position"]), []) if t in term_names]
        s["types"] = [n for g, n in named if g == "screens"]
        s["elements"] = [n for g, n in named if g == "elements"]
    a["screens"].append(s)
    screens.append({"app_id": a["id"], "app": a["name"], **s})
apps = sorted((a for a in apps.values() if a["screens"]), key=lambda a: a["name"].lower())
for a in apps:
    a["screen_count"] = len(a["screens"])

# ---------- aggregates ----------
taxonomy = defaultdict(Counter)
tags, creators = defaultdict(list), {}
for d in designs:
    taxonomy[d["section"]][d["category"] or "General"] += 1
    for t in d["tags"]:
        tags[t].append(d["id"])
    c = d["creator"]
    if c["name"]:
        e = creators.setdefault(c["name"], {"url": c["url"], "ids": []})
        e["ids"].append(d["id"])
        e["url"] = e["url"] or c["url"]
sections = [s for s in SECTION_ORDER if s in taxonomy] + sorted(set(taxonomy) - set(SECTION_ORDER))

# ---------- write data/ ----------
os.makedirs(P("data"), exist_ok=True)
with open(P("data/designs.jsonl"), "w") as f:
    for d in designs:
        f.write(json.dumps(d, ensure_ascii=False) + "\n")
with open(P("data/apps.jsonl"), "w") as f:
    for a in apps:
        f.write(json.dumps({k: a[k] for k in ("id", "slug", "name", "platform", "screen_count", "screen_topics", "pixlpin_url", "screens")}, ensure_ascii=False) + "\n")
with open(P("data/screens.jsonl"), "w") as f:
    for s in screens:
        f.write(json.dumps(s, ensure_ascii=False) + "\n")
dump("data/taxonomy.json", {s: {"total": sum(taxonomy[s].values()),
                                "categories": dict(taxonomy[s].most_common())} for s in sections})
dump("data/tags.json", {t: {"count": len(ids), "ids": ids}
                        for t, ids in sorted(tags.items(), key=lambda kv: (-len(kv[1]), kv[0]))})
dump("data/creators.json", {n: creators[n] for n in sorted(creators, key=str.lower)})
dump("data/stats.json", {
    "designs": len(designs), "videos": sum(d["type"] == "video" for d in designs),
    "images": sum(d["type"] == "image" for d in designs), "apps": len(apps), "app_screens": len(screens),
    "creators": len(creators), "tags": len(tags), "sections": {s: sum(taxonomy[s].values()) for s in sections},
})

# ---------- per-item meta.json next to the media ----------
for d in designs:
    dump(f"media/designs/{d['id']}/meta.json", d)
for a in apps:
    dump(f"media/apps/{a['id']}/meta.json", {k: a[k] for k in ("id", "slug", "name", "platform", "screen_count", "screen_topics", "pixlpin_url", "screens")})

# ---------- tags/ ----------
def design_rows(ids, up):
    by_id = {d["id"]: d for d in designs}
    out = ["| Design | Section › Category | Type | Creator | Files |", "|---|---|---|---|---|"]
    for i in ids:
        d = by_id[i]
        cr = f"[{cell(d['creator']['name'])}]({d['creator']['url']})" if d["creator"]["name"] and d["creator"]["url"] else cell(d["creator"]["name"]) or "—"
        files = f"[{d['type']}]({up}{d['media']['file']}) · [meta]({up}media/designs/{d['id']}/meta.json)"
        out.append(f"| **{cell(d['title'])}** | {cell(d['section'])} › {cell(d['category'] or 'General')} | {d['type']} | {cr} | {files} |")
    return "\n".join(out)

shutil.rmtree(P("tags"), ignore_errors=True)
os.makedirs(P("tags"))
kept = sorted((t for t in tags if len(tags[t]) >= MIN_TAG), key=lambda t: (-len(tags[t]), t.lower()))
idx = ["# Tags", "",
       f"{len(kept)} tags used on at least {MIN_TAG} designs, most used first. "
       f"All {len(tags)} tags, with design IDs, are in [data/tags.json](../data/tags.json).", "",
       "| Tag | Designs |", "|---|---:|"]
for t in kept:
    idx.append(f"| [{cell(t)}]({slug(t)}.md) | {len(tags[t])} |")
    ids = tags[t]
    chunks = [ids[i:i + PAGE] for i in range(0, len(ids), PAGE)]
    names = [slug(t)] + [f"{slug(t)}-{n}" for n in range(2, len(chunks) + 1)]
    for n, (name, chunk) in enumerate(zip(names, chunks)):
        nav = " · ".join(f"**{i + 1}**" if i == n else f"[{i + 1}]({nm}.md)" for i, nm in enumerate(names)) if len(names) > 1 else ""
        with open(P("tags", name + ".md"), "w") as f:
            f.write(f"# Tag: {t}\n\n{len(ids)} designs, newest first. [All tags](README.md)"
                    + (f"\n\nPage {nav}" if nav else "") + f"\n\n{design_rows(chunk, '../')}\n"
                    + (f"\nPage {nav}\n" if nav else ""))
open(P("tags/README.md"), "w").write("\n".join(idx) + "\n")

# ---------- creators/ ----------
shutil.rmtree(P("creators"), ignore_errors=True)
os.makedirs(P("creators"))
letters = defaultdict(list)
for n in creators:
    ch = n[:1].upper()
    letters[ch if ch.isalpha() and ch.isascii() else "0-9"].append(n)
order = sorted(letters, key=lambda k: (k == "0-9", k))
cidx = ["# Creators", "", f"{len(creators):,} credited creators. Machine-readable list: [data/creators.json](../data/creators.json).", "",
        " · ".join(f"[{k}]({k}.md) ({len(letters[k])})" for k in order), "",
        "## Most featured", "", "| Creator | Designs |", "|---|---:|"]
for n in sorted(creators, key=lambda n: -len(creators[n]["ids"]))[:50]:
    cidx.append(f"| [{cell(n)}]({creators[n]['url'] or ''}) | {len(creators[n]['ids'])} |" if creators[n]["url"] else f"| {cell(n)} | {len(creators[n]['ids'])} |")
open(P("creators/README.md"), "w").write("\n".join(cidx) + "\n")
for k in order:
    page = [f"# Creators: {k}", "", "[All creators](README.md)", ""]
    for n in sorted(letters[k], key=str.lower):
        c = creators[n]
        page += [f"## {n}" + (f" · [profile]({c['url']})" if c["url"] else ""), "", design_rows(c["ids"], "../"), ""]
    open(P("creators", k + ".md"), "w").write("\n".join(page))

print(json.dumps(json.load(open(P("data/stats.json")))))
