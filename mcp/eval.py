#!/usr/bin/env python3
"""Search quality eval: realistic queries, each with a rule for what counts as
a relevant result. Scores precision in the top 5 (P@5), whether the first
result is relevant (hit@1), and how often a query falls back to partial matches.

    python3 mcp/eval.py                  # score the server next to this file
    python3 mcp/eval.py --server PATH    # score another copy (e.g. an older version)
    python3 mcp/eval.py --verbose        # show each query's top results
    python3 mcp/eval.py --json out.json  # write the scores
    python3 mcp/eval.py --flows          # also score search_flows against real flows
    python3 mcp/eval.py --flows --baseline 8cafbdf --chart mcp/eval.svg
                                         # compare with an older version (git ref
                                         # or path) and draw the before/after chart

Queries are written the way people and agents ask: short keywords, full
sentences, words that differ from the captions ("2fa" vs "verification
code"), and app names inside the query. Every third query is held out: it
was written with the rest but not used while tuning search, so its score
shows how well improvements carry over to queries nobody tuned for.
"""

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def rx(*patterns):
    """All patterns must match (case-insensitive)."""
    cs = [re.compile(p, re.I) for p in patterns]
    return lambda text: all(c.search(text) for c in cs)


# (kind, query, judge, extra) -- judge gets the text of one result
#   screens: caption; designs: title + description + section + category + tags
# extra: {"app": name} requires that app; {"section": s} / {"tags": [...]} for designs
SCREENS = [
    ("keyword", "sign in screen", rx(r"sign.?in|log.?in", r"email|password|phone|google|apple|continue|field|form|username")),
    ("keyword", "log in with google", rx(r"google", r"log.?in|sign.?in|sign.?up|continue")),
    ("natural", "how does spotify onboard new users", rx(r"onboard|welcome|sign.?up|get started|create|choose|pick|artist|intro|account|log.?in|name|gender|birth"), {"app": "Spotify"}),
    ("synonym", "2fa code entry", rx(r"verif|two.?factor|2fa|otp|one.?time|authenticat|security code|passcode", r"code|digit|otp|pin")),
    ("natural", "enter the six digit verification code", rx(r"verif|otp|code|passcode", r"code|digit|otp")),
    ("synonym", "otp", rx(r"otp|one.?time|verification code|security code|passcode|sms code")),
    ("synonym", "shopping cart", rx(r"\bcart|\bbag\b|basket")),
    ("natural", "basket with items and a checkout button", rx(r"\bcart|\bbag\b|basket", r"checkout|check out")),
    ("synonym", "user preferences page", rx(r"setting|preference")),
    ("natural", "app settings screen with toggles", rx(r"setting|preference", r"toggle|switch")),
    ("natural", "a screen where the user picks a subscription plan", rx(r"plan|subscri|paywall|pricing|premium|upgrade|membership|tier", r"plan|monthly|annual|yearly|tier|price|trial")),
    ("keyword", "paywall", rx(r"paywall|subscri|upgrade|premium|plan|trial|pro\b|plus\b")),
    ("keyword", "free trial offer", rx(r"trial")),
    ("keyword", "delete account confirmation", rx(r"delet|remov|clos", r"account")),
    ("keyword", "no results found", rx(r"no results|no match|nothing|empty|not find|couldn|no \w+ found")),
    ("keyword", "empty state", rx(r"empty|no \w+ yet|nothing|zero|not .*any|blank")),
    ("synonym", "pull to refresh", rx(r"refresh|reload|loading|updat")),
    ("keyword", "streak", rx(r"streak")),
    ("natural", "dark mode toggle in settings", rx(r"dark|theme|appearance", r"setting|toggle|appearance|theme|mode")),
    ("keyword", "onboarding carousel", rx(r"onboard|intro|welcome|tour|feature", r"carousel|slide|pag|swipe|dot")),
    ("natural", "asking the user to allow push notifications", rx(r"notification|push|alert", r"permission|allow|enable|turn on|prompt|access|stay|reminder")),
    ("keyword", "location permission", rx(r"location", r"permission|allow|enable|access|share|turn on|prompt")),
    ("natural", "order confirmation after checkout", rx(r"order|purchase|payment|booking|checkout", r"confirm|success|placed|thank|complete|received")),
    ("keyword", "add credit card", rx(r"card", r"add|enter|payment|number|details")),
    ("keyword", "apple pay checkout", rx(r"apple pay")),
    ("natural", "search screen showing recent searches", rx(r"search", r"recent|history|previous|suggest")),
    ("keyword", "filter and sort products", rx(r"filter|sort")),
    ("natural", "user profile with stats", rx(r"profile", r"stat|count|follower|progress|streak|activity|level|xp|point|achievement")),
    ("natural", "chat conversation with an ai assistant", rx(r"chat|conversation|assistant|message|prompt|reply|response", r"\bai\b|assistant|bot|model|claude|chatgpt|gpt|response|coach")),
    ("natural", "map showing ride options", rx(r"map|route|ride|trip", r"ride|driver|trip|route|option|vehicle|car|pickup")),
    ("app", "booking a ride on uber", rx(r"ride|trip|pickup|pick.?up|destination|driver|uberx|vehicle|book|request|where to|route"), {"app": "Uber"}),
    ("app", "airbnb listing details", rx(r"listing|stay|home|room|property|detail|photo|amenit|host|apartment|house|villa|cabin|rental"), {"app": "Airbnb"}),
    ("app", "duolingo lesson", rx(r"lesson|exercise|question|quiz|translat|answer|practice|sentence|word|unit|challenge"), {"app": "Duolingo"}),
    ("app", "revolut send money", rx(r"send|transfer|pay|recipient|beneficiar"), {"app": "Revolut"}),
    ("natural", "error message when a payment fails", rx(r"error|fail|declin|unsuccessful|went wrong|couldn|unable|invalid|problem", r"pay|card|transaction|purchase|order|billing|checkout")),
    ("keyword", "forgot password", rx(r"forgot|reset|recover", r"password")),
    ("keyword", "invite friends", rx(r"invite|refer|share")),
    ("natural", "prompt asking the user to rate the app", rx(r"rate|rating|review|feedback|enjoy", r"app|star|prompt|dialog|modal|experience|sheet")),
    ("keyword", "calendar date picker", rx(r"date|calendar|day", r"pick|select|calendar|choose")),
    ("keyword", "dashboard with charts", rx(r"dashboard|overview|analytics|home|report|insight|summary|portfolio", r"chart|graph|trend|plot")),
    ("keyword", "kanban board", rx(r"kanban|board", r"column|card|task|board|issue|status")),
    ("synonym", "two factor authentication setup", rx(r"two.?factor|2fa|authenticat|security|verif|passkey|otp")),
    ("keyword", "language selection", rx(r"language")),
    ("natural", "summary after finishing a workout", rx(r"workout|run|exercise|activity|training|session|walk|hike|ride", r"summary|stat|result|complete|recap|detail|finish|done|congrat")),
    ("keyword", "sleep tracking", rx(r"sleep")),
    ("synonym", "logout", rx(r"log.?out|sign.?out")),
]

DESIGNS = [
    ("keyword", "glassmorphism card", rx(r"glass|frosted")),
    ("natural", "landing page for an ai startup with a dark hero", rx(r"\bai\b|artificial|machine learning|llm|agent", r"dark|black"), {"section": "Sites"}),
    ("natural", "animated pricing toggle between monthly and yearly", rx(r"pric|plan|subscri", r"toggle|switch|monthly|yearly|annual|billing")),
    ("keyword", "nav", rx(r"nav|menu")),
    ("keyword", "cta button hover", rx(r"button|cta", r"hover|interact|animat|micro")),
    ("keyword", "sign up form", rx(r"sign.?up|register|signup|create account|join|waitlist")),
    ("keyword", "bento grid portfolio", rx(r"bento|grid", r"portfolio")),
    ("keyword", "dark mode fintech dashboard", rx(r"fintech|financ|bank|crypto|payment|money|invest|trading|wallet", r"dashboard|analytics|overview", r"dark")),
    ("natural", "3d hero for a saas website", rx(r"3d", r"saas|software|platform|product|startup|tech|app")),
    ("keyword", "testimonials section", rx(r"testimonial|review|quote|customer")),
    ("keyword", "pricing page", rx(r"pric|plan")),
    ("keyword", "footer", rx(r"footer")),
    ("keyword", "loading animation", rx(r"load|loader|progress|spinner|skeleton")),
    ("keyword", "scroll animation", rx(r"scroll")),
    ("keyword", "logo animation", rx(r"logo", r"animat|motion|reveal|morph")),
    ("natural", "minimal black and white portfolio site", rx(r"portfolio", r"minimal|black|white|monochrom|clean")),
    ("synonym", "toast notification", rx(r"toast|notification|snackbar|alert|banner")),
    ("keyword", "file upload interaction", rx(r"upload|drop")),
    ("natural", "onboarding flow on mobile", rx(r"onboard|welcome|get started|sign.?up|intro", r"ios|android|mobile|app|phone")),
    ("synonym", "ecommerce product page", rx(r"product|shop|store|commerce|retail|fashion|cart")),
    ("synonym", "popup dialog", rx(r"modal|dialog|popup|pop-up|overlay|sheet")),
    ("natural", "instagram ad for a skincare brand", rx(r"skin|beauty|cosmetic|serum|cream|care|glow|lotion"), {"section": "Ads"}),
    ("synonym", "bottom tab bar on ios", rx(r"tab bar|tabbar|bottom nav|dock|navigation bar|tab")),
    ("keyword", "data table with filters", rx(r"table|grid|list", r"filter|sort|search|data")),
    ("natural", "chatbot interface", rx(r"chat|bot|assistant|\bai\b", r"chat|message|conversation|prompt|input")),
]


def load_server(path):
    spec = importlib.util.spec_from_file_location("server_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(Path(path).parent))
    spec.loader.exec_module(mod)
    return mod


def run(server_path, verbose=False):
    srv = load_server(server_path)
    cat = srv.Catalogue(srv.Source())
    cat.designs, cat.apps
    rows = []
    cases = [("screens", c) for c in SCREENS] + [("designs", c) for c in DESIGNS]
    for n, (tool, case) in enumerate(cases):
        kind, query, judge = case[:3]
        extra = case[3] if len(case) > 3 else {}
        name = "search_screens" if tool == "screens" else "search_designs"
        r = srv.call_tool(cat, name, {"query": query, "limit": 5})
        out = json.loads(r["content"][0]["text"]) if not r.get("isError") else {"results": []}
        res = out.get("results", [])[:5]
        rel = []
        for x in res:
            if tool == "screens":
                ok = judge(x.get("caption") or "") and ("app" not in extra or x["app"] == extra["app"])
            else:
                text = " ".join([x.get("title") or "", x.get("description") or "", x.get("section") or "", x.get("category") or "", " ".join(x.get("tags") or [])])
                ok = judge(text) and ("section" not in extra or x.get("section") == extra["section"])
            rel.append(ok)
        apps = {x.get("app") for x in res} if tool == "screens" else set()
        row = {
            "tool": tool, "kind": kind, "query": query, "holdout": n % 3 == 2,
            "p5": sum(rel) / 5, "hit1": bool(rel and rel[0]), "returned": len(res),
            "partial": bool(out.get("notes") and any("some of them" in s for s in out["notes"])),
            "distinct_apps": len(apps),
        }
        rows.append(row)
        if verbose:
            flag = "H" if row["holdout"] else " "
            print(f"{flag} {row['p5']:.1f} {'✓' if row['hit1'] else '✗'} [{tool}/{kind}] {query}")
            for x, ok in zip(res, rel):
                label = f"{x['app']} | {x['caption']}" if tool == "screens" else f"{x['title']} | {x.get('section')}/{x.get('category')}"
                print(f"      {'+' if ok else '-'} {label[:130]}")
    return rows


def flow_core(positions):
    """The longest contiguous run: real flows start from a shared entry screen
    (Home, Settings…) and then run in order."""
    ps = sorted(set(positions))
    best, cur = [ps[0]], [ps[0]]
    for p in ps[1:]:
        cur = cur + [p] if p == cur[-1] + 1 else [p]
        if len(cur) > len(best):
            best = cur
    return set(best)


def run_flows(server_path, verbose=False, window=8):
    """Score search_flows against the real flows of one app (mcp/eval_flows.json):
    for each flow name, does the top flow returned cover the real screens?
    Compared with what an agent could do without it: take the best matching
    screen from search_screens and read the next `window` screens."""
    truth = json.loads((HERE / "eval_flows.json").read_text())
    srv = load_server(server_path)
    cat = srv.Catalogue(srv.Source())
    cat.apps
    has_flows = "search_flows" in srv.HANDLERS
    rows = []
    for fl in truth["flows"]:
        core = flow_core(fl["positions"])
        if len(core) < 3:
            continue
        args = {"query": fl["name"], "app": truth["app"], "platform": truth["platform"]}
        pred = set()
        if has_flows:
            r = srv.call_tool(cat, "search_flows", {**args, "limit": 1})
            out = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
            if out.get("flows"):
                pred = {s["position"] for s in out["flows"][0]["screens"]}
        r = srv.call_tool(cat, "search_screens", {**args, "limit": 1})
        out = json.loads(r["content"][0]["text"]) if not r.get("isError") else {}
        naive = set()
        if out.get("results"):
            p0 = out["results"][0]["position"]
            naive = set(range(p0, p0 + window))
        jac = lambda a: len(a & core) / len(a | core) if a else 0.0
        rows.append({"flow": fl["name"], "core": sorted(core), "pred": sorted(pred), "jaccard": jac(pred), "naive_jaccard": jac(naive),
                     "recall": len(pred & core) / len(core), "precision": len(pred & core) / len(pred) if pred else 0.0})
        if verbose:
            print(f"  {jac(pred):.2f} (naive {jac(naive):.2f})  {fl['name']}: real {min(core)}-{max(core)}, found {min(pred) if pred else '-'}-{max(pred) if pred else '-'}")
    n = len(rows)
    summary = {
        "n": n, "app": f"{truth['app']} ({truth['platform']})",
        "jaccard": sum(r["jaccard"] for r in rows) / n, "naive_jaccard": sum(r["naive_jaccard"] for r in rows) / n,
        "found": sum(r["jaccard"] >= 0.5 for r in rows) / n, "naive_found": sum(r["naive_jaccard"] >= 0.5 for r in rows) / n,
        "recall": sum(r["recall"] for r in rows) / n, "precision": sum(r["precision"] for r in rows) / n,
    }
    return rows, summary


def summarize(rows):
    def agg(rs):
        if not rs:
            return None
        return {
            "n": len(rs),
            "p5": sum(r["p5"] for r in rs) / len(rs),
            "hit1": sum(r["hit1"] for r in rs) / len(rs),
            "partial": sum(r["partial"] for r in rs) / len(rs),
            "zero_relevant": sum(r["p5"] == 0 for r in rs) / len(rs),
        }

    groups = {"all": rows, "dev": [r for r in rows if not r["holdout"]], "holdout": [r for r in rows if r["holdout"]]}
    for tool in ("screens", "designs"):
        groups[tool] = [r for r in rows if r["tool"] == tool]
    for kind in ("keyword", "natural", "synonym", "app"):
        groups[kind] = [r for r in rows if r["kind"] == kind]
    scr = [r for r in rows if r["tool"] == "screens"]
    out = {k: agg(v) for k, v in groups.items() if v}
    out["screens"]["avg_distinct_apps_top5"] = sum(r["distinct_apps"] for r in scr) / len(scr)
    return out


def baseline_server(ref):
    """A path to the server at `ref`: a file path, or a git ref of this repo.
    A git ref is written to a temp file and pointed at this checkout's data."""
    if Path(ref).is_file():
        return str(Path(ref).resolve())
    root = HERE.parent
    code = subprocess.run(["git", "-C", str(root), "show", f"{ref}:mcp/server.py"], check=True, capture_output=True, text=True).stdout
    d = Path(tempfile.mkdtemp(prefix="ui-catalogue-eval-"))
    (d / "server.py").write_text(code)
    os.environ["UI_CATALOGUE_DIR"] = str(root)
    return str(d / "server.py")


def chart_svg(before, after, flows, title_before, title_after):
    """Dumbbell chart, before -> after, as a standalone SVG that follows the
    viewer's light or dark mode (GitHub renders it that way in <img>)."""
    esc = lambda t: str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    A = [("All queries", "all"), ("Keywords", "keyword"), ("Full sentences", "natural"),
         ("Different words (2fa, sign in)", "synonym"), ("App name in the query", "app"), ("Held-out set*", "holdout")]
    rows_a = [(f"{lab} ({after[k]['n']})", before[k]["p5"], after[k]["p5"]) for lab, k in A if k in before and k in after]
    rows_b = []
    if flows:
        fs = flows
        rows_b = [("Overlap with the real flow", fs["naive_jaccard"], fs["jaccard"]), ("Flows found (overlap ≥ 50%)", fs["naive_found"], fs["found"])]
    W, L, R, RH = 680, 236, 568, 30
    x = lambda v: L + (R - L) * v
    out, y = [], 0
    out.append(f'<text class="t1" x="16" y="{y + 26}">Search quality, before and after</text>')
    out.append(f'<text class="t2" x="16" y="{y + 46}">{esc(title_before)} → {esc(title_after)}, scored on the same queries and judges</text>')
    y += 66
    lx = 16
    for cls, lab in (("b", title_before), ("a", title_after)):
        out.append(f'<circle class="{cls}" cx="{lx + 6}" cy="{y}" r="6"/><text class="t2" x="{lx + 18}" y="{y + 4}">{esc(lab)}</text>')
        lx += 30 + 7.2 * len(lab)
    y += 22

    def panel(head, rows, y):
        out.append(f'<text class="h" x="16" y="{y + 14}">{esc(head)}</text>')
        y += 24
        top = y
        for lab, b, a in rows:
            cy = y + RH / 2
            out.append(f'<text class="t" x="16" y="{cy + 4}">{esc(lab)}</text>')
            out.append(f'<line class="c" x1="{x(min(a, b)):.1f}" y1="{cy}" x2="{x(max(a, b)):.1f}" y2="{cy}"/>')
            out.append(f'<circle class="b" cx="{x(b):.1f}" cy="{cy}" r="6"/><circle class="a" cx="{x(a):.1f}" cy="{cy}" r="6"/>')
            lo, hi = ((b, "s"), (a, "v")) if b <= a else ((a, "v"), (b, "s"))
            if abs(a - b) < 0.06:  # dots close together: both labels on the right
                out.append(f'<text class="{hi[1]}" x="{x(max(a, b)) + 11:.1f}" y="{cy + 4}">{a:.0%} <tspan class="s">(was {b:.0%})</tspan></text>')
            else:
                out.append(f'<text class="{lo[1]}" text-anchor="end" x="{x(lo[0]) - 11:.1f}" y="{cy + 4}">{lo[0]:.0%}</text>')
                out.append(f'<text class="{hi[1]}" x="{x(hi[0]) + 11:.1f}" y="{cy + 4}">{hi[0]:.0%}</text>')
            y += RH
        for g in (0, 0.25, 0.5, 0.75, 1):
            out.insert(0, f'<line class="g" x1="{x(g):.1f}" y1="{top}" x2="{x(g):.1f}" y2="{y}"/>')
        return y

    y = panel("Precision of the top 5 results (P@5), by kind of query", rows_a, y)
    if rows_b:
        y = panel(f"Flows: {flows['n']} real flows of {flows['app']}, best result (before: top screen + next 8)", rows_b, y + 12)
    for g in (0, 0.25, 0.5, 0.75, 1):
        out.append(f'<text class="s" text-anchor="middle" x="{x(g):.1f}" y="{y + 16}">{g:.0%}</text>')
    y += 34
    out.append(f'<text class="s" x="16" y="{y}">Each query has a relevance rule (mcp/eval.py). *Seen twice while tuning. Flow truth: one app.</text>')
    H = y + 14
    style = """
  .t1{font:600 16px system-ui,-apple-system,sans-serif;fill:#191919}
  .t2,.t{font:13px system-ui,-apple-system,sans-serif;fill:#191919}
  .h{font:600 13px system-ui,-apple-system,sans-serif;fill:#191919}
  .v{font:600 12px system-ui,-apple-system,sans-serif;fill:#191919}
  .s{font:12px system-ui,-apple-system,sans-serif;fill:#666666}
  .g{stroke:#e5e5e5;stroke-width:1}
  .c{stroke:#a3a3a3;stroke-width:2}
  .b{fill:#84b9f3;stroke:#ffffff;stroke-width:2}
  .a{fill:#1b64be;stroke:#ffffff;stroke-width:2}
  @media (prefers-color-scheme: dark){
    .t1,.t2,.t,.h,.v{fill:#efefef} .s{fill:#9c9c9c} .g{stroke:#333333} .c{stroke:#6b6b6b}
    .b{fill:#1757ac;stroke:#0d1117} .a{fill:#6aabf1;stroke:#0d1117}
  }"""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" role="img" '
            f'aria-label="Search quality before and after">\n<style>{style}\n</style>\n' + "\n".join(out) + "\n</svg>\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default=str(HERE / "server.py"))
    ap.add_argument("--verbose", "-v", action="store_true")
    ap.add_argument("--json")
    ap.add_argument("--flows", action="store_true", help="also score search_flows against real flows")
    ap.add_argument("--baseline", help="git ref or server.py path to compare against")
    ap.add_argument("--chart", help="write a before/after SVG chart here (needs --baseline)")
    a = ap.parse_args()
    if a.chart and not a.baseline:
        ap.error("--chart needs --baseline")
    rows = run(a.server, a.verbose)
    s = summarize(rows)
    print(f"\n{'group':10s} {'n':>3s} {'P@5':>6s} {'hit@1':>6s} {'none relevant':>14s} {'partial':>8s}")
    for k, v in s.items():
        print(f"{k:10s} {v['n']:3d} {v['p5']:6.1%} {v['hit1']:6.1%} {v['zero_relevant']:14.1%} {v['partial']:8.1%}")
    print(f"screens: {s['screens']['avg_distinct_apps_top5']:.1f} distinct apps in the top 5 on average")
    out = {"summary": s, "rows": rows}
    if a.flows:
        frows, fs = run_flows(a.server, a.verbose)
        print(f"\nflows ({fs['n']} real flows of {fs['app']}, 3+ screens):")
        print(f"  search_flows: overlap (Jaccard) {fs['jaccard']:.0%}, found (Jaccard >= 0.5) {fs['found']:.0%}, recall {fs['recall']:.0%}, precision {fs['precision']:.0%}")
        print(f"  best screen + next 8: overlap {fs['naive_jaccard']:.0%}, found {fs['naive_found']:.0%}")
        out["flows"] = {"summary": fs, "rows": frows}
    if a.baseline:
        base = baseline_server(a.baseline)
        bs = summarize(run(base))
        print(f"\nbaseline {a.baseline}:")
        print(f"{'group':10s} {'P@5 before':>11s} {'after':>7s} {'hit@1 before':>13s} {'after':>7s}")
        for k, v in s.items():
            if k in bs:
                print(f"{k:10s} {bs[k]['p5']:11.1%} {v['p5']:7.1%} {bs[k]['hit1']:13.1%} {v['hit1']:7.1%}")
        out["baseline"] = {"ref": a.baseline, "summary": bs}
        if a.chart:
            Path(a.chart).write_text(chart_svg(bs, s, out.get("flows", {}).get("summary"), f"Before ({a.baseline})", "After (this version)"))
            print(f"chart written to {a.chart}")
    if a.json:
        Path(a.json).write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
