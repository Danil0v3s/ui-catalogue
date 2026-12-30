#!/usr/bin/env python3
"""Stress test and integrity check for the MCP server.

    python3 mcp/stress_test.py              # everything, against the local clone
    python3 mcp/stress_test.py --quick      # smaller samples
    python3 mcp/stress_test.py --remote     # also run the protocol load in GitHub mode (network)

Sections:
  integrity  every design, screen and app is reachable, counts match data/stats.json
             and data/taxonomy.json, every referenced image exists and decodes
  recall     each design is found by searching its own title
  fuzz       random and malformed tool arguments never cause an internal error
  load       thousands of pipelined JSON-RPC requests over stdio, mixed with garbage;
             every request is answered exactly once; latency and memory are reported

Exits non-zero if anything fails.
"""

import argparse
import base64
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import server  # noqa: E402

FAILURES = []


def fail(section, msg):
    FAILURES.append(f"[{section}] {msg}")
    if len([f for f in FAILURES if f.startswith(f"[{section}]")]) <= 10:
        print(f"  FAIL {msg}")


def ok(msg):
    print(f"  ok   {msg}")


def is_image(data):
    return (data[:4] == b"RIFF" and data[8:12] == b"WEBP") or data[:8] == b"\x89PNG\r\n\x1a\n" or data[:3] == b"\xff\xd8\xff" or data[:4] == b"GIF8"


def call(cat, tool, args):
    r = server.call_tool(cat, tool, args)
    if r.get("isError") and r["content"][0]["text"].startswith("internal error"):
        raise AssertionError(r["content"][0]["text"])
    return r


def call_json(cat, tool, args):
    r = call(cat, tool, args)
    if r.get("isError"):
        raise AssertionError(r["content"][0]["text"])
    return json.loads(r["content"][0]["text"])


# ---------------------------------------------------------------- integrity

def integrity(cat, rng, image_sample):
    print("integrity")
    root = cat.src.root
    stats = json.loads((root / "data/stats.json").read_text()) if root else None
    taxonomy = json.loads((root / "data/taxonomy.json").read_text()) if root else None

    f = call_json(cat, "list_filters", {})
    if stats:
        for key, got in (("designs", f["totals"]["designs"]), ("apps", f["totals"]["apps"]), ("app_screens", f["totals"]["screens"])):
            if got != stats[key]:
                fail("integrity", f"{key}: server has {got}, stats.json says {stats[key]}")
        for sec, n in stats["sections"].items():
            if f["sections"].get(sec, {}).get("total") != n:
                fail("integrity", f"section {sec}: {f['sections'].get(sec, {}).get('total')} vs stats.json {n}")
        ok(f"totals and section counts match stats.json ({stats['designs']} designs, {stats['apps']} apps, {stats['app_screens']} screens)")
    if taxonomy:
        bad = [(s, c) for s, v in taxonomy.items() for c, n in v["categories"].items() if f["sections"].get(s, {}).get("categories", {}).get(c) != n]
        if bad:
            fail("integrity", f"{len(bad)} category counts differ from taxonomy.json, e.g. {bad[:3]}")
        else:
            ok(f"all {sum(len(v['categories']) for v in taxonomy.values())} category counts match taxonomy.json")

    # every tag filter returns exactly its count
    bad = []
    for tag, n in f["tags"].items():
        r = call_json(cat, "search_designs", {"tags": [tag], "limit": 1})
        if r["total"] != n:
            bad.append((tag, r["total"], n))
    if bad:
        fail("integrity", f"{len(bad)} tags filter to the wrong count, e.g. {bad[:3]}")
    else:
        ok(f"all {len(f['tags'])} tag filters return their listed count")

    # every category filter returns exactly its count
    bad = []
    for sec, v in f["sections"].items():
        for c, n in v["categories"].items():
            r = call_json(cat, "search_designs", {"section": sec, "category": c, "limit": 1})
            if r["total"] != n:
                bad.append((sec, c, r["total"], n))
    if bad:
        fail("integrity", f"{len(bad)} category filters return the wrong count, e.g. {bad[:3]}")
    else:
        ok("every section/category filter returns its listed count")

    # every design: get_design works, ids and slugs resolve, files exist
    missing, errors = [], 0
    for d in cat.designs:
        for ident in (d["id"], d["slug"]):
            r = call(cat, "get_design", {"id": ident, "include_image": False})
            if r.get("isError"):
                errors += 1
        m = d.get("media") or {}
        for rel in filter(None, (m.get("file"), m.get("poster"))):
            if root and not (root / rel).is_file():
                missing.append(rel)
    if errors:
        fail("integrity", f"get_design failed for {errors} ids/slugs")
    if missing:
        fail("integrity", f"{len(missing)} design files missing, e.g. {missing[:3]}")
    if not errors and not missing:
        ok(f"all {len(cat.designs)} designs resolve by id and slug, all media files present")

    # every app: paging through get_app yields every screen once, in order
    bad = []
    for a in cat.apps:
        seen, offset = [], 0
        while offset is not None:
            r = call_json(cat, "get_app", {"app": a["id"], "limit": 200, "offset": offset})
            seen += [s["position"] for s in r["screens"]["items"]]
            offset = r["screens"]["next_offset"]
        if seen != sorted(seen) or len(seen) != len(set(seen)) or len(seen) != a["screen_count"]:
            bad.append((a["name"], a["platform"], len(seen), a["screen_count"]))
    if bad:
        fail("integrity", f"{len(bad)} apps page incorrectly, e.g. {bad[:3]}")
    else:
        ok(f"all {len(cat.apps)} apps page through every screen once, in order")

    # every app name/slug resolves (possibly ambiguous across platforms, never empty)
    bad = [a["name"] for a in cat.apps if call(cat, "get_app", {"app": a["name"], "platform": a["platform"], "limit": 1}).get("isError")]
    if bad:
        fail("integrity", f"{len(bad)} app names don't resolve: {bad[:5]}")
    else:
        ok("every app resolves by name + platform")

    missing = [s["file"] for s in cat.screens if root and not (root / s["file"]).is_file()]
    if missing:
        fail("integrity", f"{len(missing)} screen files missing, e.g. {missing[:3]}")
    else:
        ok(f"all {len(cat.screens)} screen files present")

    # images decode through view_images
    refs = [d["id"] for d in cat.designs] + [s["file"] for s in cat.screens]
    sample = refs if image_sample == 0 else rng.sample(refs, min(image_sample, len(refs)))
    bad, t0 = [], time.perf_counter()
    for i in range(0, len(sample), server.MAX_IMAGES):
        chunk = sample[i : i + server.MAX_IMAGES]
        r = call(cat, "view_images", {"items": chunk})
        imgs = [c for c in r["content"] if c["type"] == "image"]
        errs = [c["text"] for c in r["content"] if c["type"] == "text" and '"error"' in c["text"]]
        bad += errs
        for c in imgs:
            if not is_image(base64.b64decode(c["data"])):
                bad.append("undecodable image")
    if bad:
        fail("integrity", f"{len(bad)} of {len(sample)} images failed, e.g. {bad[:3]}")
    else:
        ok(f"{len(sample)} images returned and decoded ({time.perf_counter() - t0:.1f}s)")


# ---------------------------------------------------------------- recall

def recall(cat, rng, sample):
    print("recall")
    designs = cat.designs if sample == 0 else rng.sample(cat.designs, min(sample, len(cat.designs)))
    top1 = top10 = 0
    misses = []
    for d in designs:
        r = call_json(cat, "search_designs", {"query": d["title"], "limit": 10})
        ids = [x["id"] for x in r["results"]]
        top1 += bool(ids) and ids[0] == d["id"]
        if d["id"] in ids:
            top10 += 1
        else:
            misses.append(d["title"])
    n = len(designs)
    print(f"  designs by own title: top-1 {top1 / n:.1%}, top-10 {top10 / n:.1%} (n={n})")
    if top10 / n < 0.95:
        fail("recall", f"only {top10 / n:.1%} of designs found in the top 10 by their own title, e.g. {misses[:3]}")

    screens = rng.sample(cat.screens, min(sample or 2000, len(cat.screens)))
    found = 0
    for s in screens:
        r = call_json(cat, "search_screens", {"query": s.get("caption") or "", "app": s["app_id"], "limit": 10})
        found += s["file"] in [x["path"] for x in r["results"]]
    print(f"  screens by own caption within their app: top-10 {found / len(screens):.1%} (n={len(screens)})")
    if found / len(screens) < 0.95:
        fail("recall", f"only {found / len(screens):.1%} of screens found by their own caption")


# ---------------------------------------------------------------- fuzz

JUNK = [None, "", " ", 0, -1, 10**12, 3.7, True, [], {}, [None], ["x"], {"a": 1}, "\x00", "💥" * 50, "a" * 5000, "../../etc/passwd",
        "media/../../etc/passwd", "media/designs/x/../../../etc/passwd.webp", "DROP TABLE", "%s%n", "Dark mode", "UI Elements", "web", "image"]


def fuzz(cat, rng, iterations):
    print("fuzz")
    tools = {t["name"]: t for t in server.TOOLS}
    internal, counts = [], {"ok": 0, "tool_error": 0}
    real_ids = [d["id"] for d in rng.sample(cat.designs, 50)]
    real_paths = [s["file"] for s in rng.sample(cat.screens, 50)]
    for i in range(iterations):
        name = rng.choice(list(tools) + ["nope"])
        props = tools.get(name, {"inputSchema": {"properties": {}}})["inputSchema"]["properties"]
        args = {}
        for p in props:
            if rng.random() < 0.6:
                args[p] = rng.choice(JUNK + real_ids + real_paths + [rng.sample(real_ids + JUNK[:8], rng.randint(0, 12))])
        if rng.random() < 0.1:
            args["unexpected"] = rng.choice(JUNK)
        if rng.random() < 0.03:
            args = rng.choice([None, [], "str", 5])
        r = server.call_tool(cat, name, args)
        text = r["content"][0].get("text", "") if r["content"] else ""
        if r.get("isError") and text.startswith("internal error"):
            internal.append((name, args, text))
        elif r.get("isError"):
            counts["tool_error"] += 1
        else:
            counts["ok"] += 1
            for c in r["content"]:
                if c["type"] == "text" and c["text"].lstrip().startswith("{"):
                    json.loads(c["text"])
    print(f"  {iterations} calls: {counts['ok']} ok, {counts['tool_error']} clean errors, {len(internal)} internal errors")
    seen = set()
    for name, args, text in internal:
        key = (name, text.split(":", 1)[1][:80])
        if key not in seen:
            seen.add(key)
            fail("fuzz", f"{name}({json.dumps(args)[:150]}) -> {text[:200]}")


# ---------------------------------------------------------------- load

def rss_kb(pid):
    try:
        return int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)]).strip())
    except Exception:
        return None


def load(requests, env=None, label="local"):
    print(f"load ({label})")
    t0 = time.perf_counter()
    proc = subprocess.Popen([sys.executable, str(HERE / "server.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env={**os.environ, **(env or {})})
    responses, sent_at, lock = {}, {}, threading.Lock()
    unexpected, nulls = [], []

    def reader():
        for line in proc.stdout:
            now = time.perf_counter()
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                unexpected.append(line[:200])
                continue
            with lock:
                if msg.get("id") is None:
                    nulls.append(msg)
                    continue
                if msg.get("id") in responses:
                    unexpected.append(f"duplicate response for id {msg.get('id')}")
                responses[msg.get("id")] = (now, msg)

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    errlines = []
    threading.Thread(target=lambda: errlines.extend(proc.stderr), daemon=True).start()

    def send(obj, raw=None):
        data = raw if raw is not None else (json.dumps(obj) + "\n").encode()
        proc.stdin.write(data)

    send({"jsonrpc": "2.0", "id": "init", "method": "initialize", "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "stress", "version": "0"}}})
    proc.stdin.flush()
    while "init" not in responses and time.perf_counter() - t0 < 600:
        time.sleep(0.005)
    print(f"  initialize answered in {(responses['init'][0] - t0) * 1000:.0f}ms (process start included)")
    send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    send({"jsonrpc": "2.0", "id": "first", "method": "tools/call", "params": {"name": "search_screens", "arguments": {"query": "checkout"}}})
    t_first = time.perf_counter()
    proc.stdin.flush()
    while "first" not in responses and time.perf_counter() - t_first < 600:
        time.sleep(0.005)
    print(f"  first search answered {(responses['first'][0] - t_first) * 1000:.0f}ms after it was sent (includes loading the indexes)")
    rss_start = rss_kb(proc.pid)

    rng = random.Random(7)
    words = "checkout login onboarding paywall settings profile dashboard pricing dark mode card hover button modal table chart map search empty state error".split()

    def random_call(mid):
        q = " ".join(rng.sample(words, rng.randint(1, 3)))
        name, args = rng.choice([
            ("search_designs", {"query": q, "limit": rng.randint(1, 50)}),
            ("search_designs", {"query": q, "tags": [rng.choice(["Dark mode", "Light mode", "Web", "iOS"])]}),
            ("search_screens", {"query": q, "one_per_app": rng.random() < 0.5}),
            ("search_flows", {"query": q, "limit": 3}),
            ("similar_designs", {"id": "01M8HBZ6EGHWA36XE804049320"}),
            ("list_apps", {"query": rng.choice(["", "bank", "food", "uber"])}),
            ("get_app", {"app": rng.choice(["Duolingo", "Airbnb", "Netflix", "Spotify"]), "platform": rng.choice(["web", "mobile"])}),
            ("list_filters", {}),
            ("view_images", {"items": ["01M8HBZ6EGHWA36XE804049320"]}),
        ])
        return {"jsonrpc": "2.0", "id": mid, "method": "tools/call", "params": {"name": name, "arguments": args}}

    def wait_for(ids, timeout):
        end = time.perf_counter() + timeout
        while time.perf_counter() < end:
            with lock:
                if all(m in responses for m in ids):
                    return True
            time.sleep(0.002)
        return False

    # 1. one request at a time: what a single call feels like
    seq = []
    for k in range(300):
        mid = f"seq{k}"
        t = time.perf_counter()
        send(random_call(mid))
        proc.stdin.flush()
        wait_for([mid], 30)
        if mid in responses:
            seq.append((responses[mid][0] - t) * 1000)
    seq.sort()
    print(f"  one at a time: p50 {statistics.median(seq):.2f}ms  p99 {seq[int(len(seq) * 0.99) - 1]:.2f}ms  max {seq[-1]:.2f}ms round trip (n={len(seq)})")

    # 2. flood: everything pipelined, with garbage mixed in, in two halves to watch memory
    expected = {}
    garbage = 0
    rss_half = None
    ping_during = None
    for i in range(requests):
        if i == requests // 2:
            proc.stdin.flush()
            wait_for(list(expected), 300)
            rss_half = rss_kb(proc.pid)
        roll = rng.random()
        if roll < 0.02:
            line = rng.choice([b"{not json\n", b"\n", b"[]\n", b"42\n", b'{"jsonrpc":"2.0"}\n', "\u00ff\u00fe garbage\n".encode()])
            send(None, raw=line)
            garbage += bool(line.strip())  # blank lines are skipped, everything else gets an error
            continue
        mid = i
        if roll < 0.05:
            msg = {"jsonrpc": "2.0", "id": mid, "method": "ping"}
        elif roll < 0.07:
            msg = {"jsonrpc": "2.0", "id": mid, "method": "does/not/exist"}
        elif roll < 0.09:
            msg = {"jsonrpc": "2.0", "id": mid, "method": "tools/list"}
        else:
            msg = random_call(mid)
        expected[mid] = msg["method"]
        sent_at[mid] = time.perf_counter()
        send(msg)
        if i % 50 == 0:
            proc.stdin.flush()
        if i == requests * 3 // 4:
            # pings skip the tool queue, so they stay fast even mid-flood
            proc.stdin.flush()
            t = time.perf_counter()
            send({"jsonrpc": "2.0", "id": "mid-ping", "method": "ping"})
            proc.stdin.flush()
            if wait_for(["mid-ping"], 10):
                ping_during = (responses["mid-ping"][0] - t) * 1000
    proc.stdin.flush()
    t_sent = time.perf_counter()
    wait_for(list(expected), 300)
    t_done = time.perf_counter()
    rss_end = rss_kb(proc.pid)

    # a ping must still be answered promptly after the flood
    send({"jsonrpc": "2.0", "id": "after", "method": "ping"})
    proc.stdin.flush()
    t_ping = time.perf_counter()
    while "after" not in responses and time.perf_counter() - t_ping < 10:
        time.sleep(0.002)

    proc.stdin.close()
    try:
        code = proc.wait(timeout=15)
    except subprocess.TimeoutExpired:
        proc.kill()
        code = "hung"
    th.join(timeout=2)

    missing = [m for m in expected if m not in responses]
    wrong = []
    for mid, method in expected.items():
        if mid not in responses:
            continue
        msg = responses[mid][1]
        if method == "does/not/exist":
            if msg.get("error", {}).get("code") != -32601:
                wrong.append((mid, msg))
        elif "result" not in msg:
            wrong.append((mid, msg))
        elif method == "tools/call" and msg["result"].get("isError"):
            wrong.append((mid, msg["result"]["content"][0]["text"][:120]))
    lat = sorted((responses[m][0] - sent_at[m]) * 1000 for m in expected if m in responses)
    n = len(expected)
    print(f"  {n} requests + {garbage} garbage lines in {t_done - t_sent + (t_sent - min(sent_at.values())):.2f}s "
          f"({n / max(t_done - min(sent_at.values()), 1e-9):.0f} req/s)")
    if lat:
        print(f"  flood latency from send (mostly queueing): p50 {statistics.median(lat):.1f}ms  p99 {lat[int(len(lat) * 0.99) - 1]:.1f}ms  max {lat[-1]:.1f}ms")
    if ping_during is not None:
        print(f"  ping sent in the middle of the flood answered in {ping_during:.1f}ms")
    else:
        fail("load", "ping in the middle of the flood got no answer within 10s")
    if rss_start and rss_half and rss_end:
        print(f"  memory: {rss_start / 1024:.0f} MB after load, {rss_half / 1024:.0f} MB halfway through the flood, {rss_end / 1024:.0f} MB at the end")
        if rss_end - rss_half > 30 * 1024:
            fail("load", f"memory grew {(rss_end - rss_half) / 1024:.0f} MB in the second half of the flood (leak?)")
    print(f"  {len(nulls)} error replies with id null for {garbage} garbage lines")
    if len(nulls) != garbage or any("error" not in m for m in nulls):
        fail("load", f"expected one error reply per garbage line, got {len(nulls)} for {garbage}")
    if missing:
        fail("load", f"{len(missing)} requests never answered, e.g. ids {missing[:5]}")
    if wrong:
        fail("load", f"{len(wrong)} wrong responses, e.g. {wrong[:3]}")
    if unexpected:
        fail("load", f"unexpected output: {unexpected[:3]}")
    if "after" not in responses:
        fail("load", "server stopped answering after the flood")
    if code != 0:
        fail("load", f"server exit status {code} on EOF; stderr tail: {[l.decode(errors='replace').strip() for l in errlines[-3:]]}")
    if not (missing or wrong or unexpected) and "after" in responses and code == 0:
        ok("every request answered exactly once with the right shape; garbage got parse errors; clean exit on EOF")


def main():
    boards = tempfile.TemporaryDirectory(prefix="ui-catalogue-boards-")  # fuzzed make_board calls write here
    os.environ["UI_CATALOGUE_BOARDS"] = boards.name
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="smaller samples")
    ap.add_argument("--remote", action="store_true", help="also load-test GitHub mode (downloads ~5 MB)")
    ap.add_argument("--only", choices=["integrity", "recall", "fuzz", "load"])
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args()
    rng = random.Random(a.seed)
    t0 = time.perf_counter()
    cat = server.Catalogue(server.Source())
    cat.designs, cat.apps
    print(f"loaded in-process in {time.perf_counter() - t0:.2f}s ({cat.src.mode})\n")
    run = lambda s: a.only in (None, s)
    if run("integrity"):
        integrity(cat, rng, image_sample=500 if a.quick else 0)
    if run("recall"):
        recall(cat, rng, sample=500 if a.quick else 0)
    if run("fuzz"):
        fuzz(cat, rng, iterations=2000 if a.quick else 20000)
    if run("load"):
        load(1000 if a.quick else 10000)
        if a.remote:
            with tempfile.TemporaryDirectory() as tmp:
                load(500, env={"UI_CATALOGUE_REMOTE": "1", "UI_CATALOGUE_CACHE": tmp}, label="remote, cold cache")
    print(f"\n{'PASS' if not FAILURES else f'FAIL ({len(FAILURES)} problems)'} in {time.perf_counter() - t0:.1f}s")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
