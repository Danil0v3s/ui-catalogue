"""Extracts pixlpin's screen taxonomy (screen types, UI elements, flow kinds)
from a saved app page, raw/app.html, into data/screen_taxonomy.json.

Every app screen in output/app_screens/*.json lists term ids. This file names
them, groups them, and keeps pixlpin's synonym words for each, so that
build_ai_index.py can label screens ("Login", "Subscription and Paywall",
"Switch") and search can match "paywall" to a screen whose caption never says
it. Only terms named on the saved page are included; the page names most of
the common ones.

The same page also lists that one app's real flows (Duolingo web). They are
written to mcp/eval_flows.json as ground truth for the flow search eval.

Usage: python3 scripts/build_screen_taxonomy.py
"""
import json, os, re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = lambda *a: os.path.join(ROOT, *a)


def arrays(text, key):
    """Every JSON array that follows "key": in text."""
    dec = json.JSONDecoder()
    out = []
    for m in re.finditer(r'"%s":\[' % re.escape(key), text):
        try:
            val, _ = dec.raw_decode(text, m.end() - 1)
            out.append(val)
        except json.JSONDecodeError:
            pass
    return out


html = open(P("raw/app.html"), encoding="utf-8").read().replace('\\"', '"').replace("\\\\", "\\")

taxonomy = {}
for group in ("screens", "elements", "flows"):
    # the grouped form: [{"name": "New User Experience", "terms": [{id, slug, name, count, words}]}]
    for arr in arrays(html, group):
        if arr and isinstance(arr[0], dict) and "name" in arr[0] and arr[0].get("terms") and isinstance(arr[0]["terms"][0], dict):
            taxonomy[group] = [
                {"id": t["id"], "slug": t["slug"], "name": t["name"], "group": g["name"], "words": t.get("words") or []}
                for g in arr for t in g["terms"]
            ]
            break

os.makedirs(P("data"), exist_ok=True)
with open(P("data/screen_taxonomy.json"), "w") as f:
    json.dump({"source": "pixlpin.com app page (raw/app.html)", **taxonomy}, f, ensure_ascii=False, indent=1)
    f.write("\n")
print({k: len(v) for k, v in taxonomy.items()})

# ground-truth flows of the saved app, by screen position
flows = next((a for a in arrays(html, "flows") if a and isinstance(a[0], dict) and "screenIds" in a[0]), [])
ids = {i for fl in flows for i in fl["screenIds"]}
for name in sorted(os.listdir(P("output/app_screens"))):
    d = json.load(open(P("output/app_screens", name)))
    pos = {s["id"]: s["position"] for s in d["screens"]}
    if ids and ids <= set(pos):
        out = {"app": d["name"], "platform": d["platform"], "flows": [
            {"name": fl["name"], "positions": [pos[i] for i in fl["screenIds"]]} for fl in flows]}
        with open(P("mcp/eval_flows.json"), "w") as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
            f.write("\n")
        print(f"{len(flows)} ground-truth flows for {d['name']} ({d['platform']}) -> mcp/eval_flows.json")
        break
