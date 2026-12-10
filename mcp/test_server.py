#!/usr/bin/env python3
"""End-to-end tests: start the server over stdio and talk MCP to it.

    python3 mcp/test_server.py
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SERVER = Path(__file__).resolve().parent / "server.py"
BOARDS = tempfile.TemporaryDirectory(prefix="ui-catalogue-boards-")


class MCPClient:
    def __init__(self):
        env = {k: v for k, v in os.environ.items() if k != "UI_CATALOGUE_UI"}
        env["UI_CATALOGUE_BOARDS"] = BOARDS.name
        self.proc = subprocess.Popen([sys.executable, str(SERVER)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env)
        self.next_id = 0

    def request(self, method, params=None):
        self.next_id += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        msg = json.loads(self.proc.stdout.readline())
        assert msg["id"] == self.next_id, msg
        return msg

    def notify(self, method):
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method}) + "\n")
        self.proc.stdin.flush()

    def call(self, name, **arguments):
        return self.request("tools/call", {"name": name, "arguments": arguments})["result"]

    def call_json(self, name, **arguments):
        result = self.call(name, **arguments)
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = MCPClient()
        init = cls.c.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "test", "version": "0"}})
        cls.init = init["result"]
        cls.c.notify("notifications/initialized")

    @classmethod
    def tearDownClass(cls):
        cls.c.close()

    def test_initialize(self):
        self.assertEqual(self.init["protocolVersion"], "2025-06-18")
        self.assertIn("tools", self.init["capabilities"])
        self.assertIn("Attribution", self.init["instructions"])

    def test_tools_list(self):
        names = {t["name"] for t in self.c.request("tools/list")["result"]["tools"]}
        self.assertEqual(names, {"search_designs", "get_design", "similar_designs", "search_screens", "search_flows", "list_apps", "get_app", "view_images", "make_board", "list_filters"})

    def test_unknown_method(self):
        self.assertEqual(self.c.request("resources/list")["error"]["code"], -32601)

    def test_search_designs_with_filters(self):
        r = self.c.call_json("search_designs", query="dashboard", tags=["dark mode", "Fintech"], limit=5)
        self.assertGreater(r["total"], 0)
        for d in r["results"]:
            self.assertIn("Dark mode", d["tags"])
            self.assertIn("Fintech", d["tags"])
        self.assertTrue(r["results"][0]["preview"].startswith("media/designs/"))

    def test_search_designs_category_only(self):
        r = self.c.call_json("search_designs", section="UI Elements", category="Buttons", limit=3)
        self.assertGreater(r["total"], 3)
        self.assertEqual(r["next_offset"], 3)
        self.assertTrue(all(d["category"] == "Buttons" for d in r["results"]))

    def test_unknown_tag_is_reported(self):
        r = self.c.call_json("search_designs", query="pricing", tags=["Not a real tag"])
        self.assertIn("notes", r)

    def test_get_and_similar_design(self):
        first = self.c.call_json("search_designs", query="pricing", limit=1)["results"][0]
        got = self.c.call("get_design", id=first["id"])
        self.assertEqual(got["content"][1]["type"], "image")
        record = json.loads(got["content"][0]["text"])
        self.assertEqual(record["id"], first["id"])
        self.assertIn("url", record["media"]["file"])
        sim = self.c.call_json("similar_designs", id=first["id"], limit=5)
        self.assertEqual(len(sim["results"]), 5)
        self.assertNotIn(first["id"], [d["id"] for d in sim["results"]])

    def test_get_design_missing(self):
        r = self.c.call("get_design", id="nope")
        self.assertTrue(r["isError"])

    def test_search_screens(self):
        r = self.c.call_json("search_screens", query="checkout", platform="mobile", one_per_app=True, limit=10)
        self.assertGreater(r["total"], 1)
        apps = [s["app_id"] for s in r["results"]]
        self.assertEqual(len(apps), len(set(apps)))
        self.assertIn("checkout", r["results"][0]["caption"].lower())

    def test_apps(self):
        apps = self.c.call_json("list_apps", query="duolingo")["results"]
        self.assertTrue(any(a["name"] == "Duolingo" for a in apps))
        app = self.c.call_json("get_app", app=apps[0]["id"], limit=5)
        self.assertEqual([s["position"] for s in app["screens"]["items"]], [1, 2, 3, 4, 5])

    def test_view_images(self):
        d = self.c.call_json("search_designs", type="video", limit=1)["results"][0]
        s = self.c.call_json("search_screens", query="login", limit=1)["results"][0]
        r = self.c.call("view_images", items=[d["id"], s["path"], "media/../etc/passwd"])
        kinds = [c["type"] for c in r["content"]]
        self.assertEqual(kinds, ["text", "image", "text", "image", "text"])
        self.assertIn("video_url", json.loads(r["content"][0]["text"]))
        self.assertIn("caption", json.loads(r["content"][2]["text"]))
        self.assertIn("error", json.loads(r["content"][4]["text"]))

    def test_app_name_in_query(self):
        r = self.c.call_json("search_screens", query="spotify onboarding", limit=10)
        self.assertTrue(r["interpreted"]["apps"])
        self.assertTrue(all(x["app"] == "Spotify" for x in r["results"]))

    def test_synonyms(self):
        r = self.c.call_json("search_screens", query="2fa code entry", limit=5)
        self.assertIn("otp", r["interpreted"]["also_matching"]["2fa"])
        self.assertTrue(all(re.search(r"code|verif|otp|two-factor", x["caption"], re.I) for x in r["results"]))

    def test_phrases_dont_leak(self):
        # "pull to refresh" must not match pull requests
        r = self.c.call_json("search_screens", query="pull to refresh", limit=10)
        self.assertFalse(any("pull request" in x["caption"].lower() for x in r["results"]))

    def test_at_most_two_per_app(self):
        r = self.c.call_json("search_screens", query="settings", limit=20)
        counts = {}
        for x in r["results"]:
            counts[x["app_id"]] = counts.get(x["app_id"], 0) + 1
        self.assertLessEqual(max(counts.values()), 2)

    def test_search_flows(self):
        r = self.c.call_json("search_flows", query="reset password", limit=3)
        self.assertEqual(len(r["flows"]), 3)
        for f in r["flows"]:
            pos = [s["position"] for s in f["screens"]]
            self.assertEqual(pos, list(range(pos[0], pos[0] + len(pos))))
            self.assertGreaterEqual(len(pos), 3)
            self.assertTrue(any(s["match"] for s in f["screens"]))
        self.assertEqual(len({f["app_id"] for f in r["flows"]}), 3)

    def test_make_board_from_flows(self):
        r = self.c.call_json("make_board", tool="search_flows", args={"query": "cancel subscription", "limit": 2})
        path = Path(r["path"])
        self.assertEqual(os.path.realpath(path.parent), os.path.realpath(BOARDS.name))
        page = path.read_text()
        self.assertEqual(r["flows"], 2)
        self.assertEqual(page.count('class="flow"'), 2)
        self.assertEqual(page.count('<img src="'), r["items"])
        self.assertEqual(page.count("data:image/"), r["items"])  # embedded, so it works offline
        self.assertIn("App screens belong to", page)

    def test_make_board_from_items(self):
        shot = self.c.call_json("search_screens", query="paywall", limit=1)["results"][0]["path"]
        design = self.c.call_json("search_designs", query="pricing", limit=1)["results"][0]
        r = self.c.call_json("make_board", items=[shot, design["id"], "nope"], title="My <picks>")
        page = Path(r["path"]).read_text()
        self.assertEqual(r["items"], 2)
        self.assertIn("nope", r["notes"][0])
        self.assertIn("My &lt;picks&gt;", page)
        self.assertNotIn("My <picks>", page)
        self.assertIn(design["creator"]["name"], page)
        again = self.c.call_json("make_board", items=[shot], title="My <picks>")
        self.assertNotEqual(again["path"], r["path"])  # never overwrites

    def test_make_board_errors(self):
        for args in ({}, {"tool": "search_screens", "args": {"query": "x"}, "items": ["y"]}, {"tool": "search_screens", "args": {}},
                     {"tool": "view_images", "args": {}}, {"items": ["nope"]}, {"tool": "search_screens", "args": "not json"}):
            r = self.c.call("make_board", **args)
            self.assertTrue(r.get("isError"), args)
            self.assertNotIn("internal error", r["content"][0]["text"])

    def test_no_gallery_without_ui_extension(self):
        tools = self.c.request("tools/list")["result"]["tools"]
        self.assertFalse(any("_meta" in t for t in tools))
        r = self.c.call("search_screens", query="checkout")
        self.assertNotIn("structuredContent", r)

    def test_list_filters(self):
        r = self.c.call_json("list_filters", tag_query="mode")
        self.assertIn("Dark mode", r["tags"])
        self.assertIn("UI Elements", r["sections"])


class GalleryTest(unittest.TestCase):
    """A client that advertises MCP Apps gets the gallery view."""

    @classmethod
    def setUpClass(cls):
        cls.c = MCPClient()
        cls.init = cls.c.request("initialize", {
            "protocolVersion": "2025-11-25",
            "capabilities": {"extensions": {"io.modelcontextprotocol/ui": {"mimeTypes": ["text/html;profile=mcp-app"]}}},
            "clientInfo": {"name": "test", "version": "0"},
        })["result"]
        cls.c.notify("notifications/initialized")

    @classmethod
    def tearDownClass(cls):
        cls.c.close()

    def test_negotiation(self):
        self.assertIn("io.modelcontextprotocol/ui", self.init["capabilities"]["extensions"])
        self.assertIn("resources", self.init["capabilities"])

    def test_tools_point_at_the_view(self):
        tools = {t["name"]: t for t in self.c.request("tools/list")["result"]["tools"]}
        uri = tools["search_screens"]["_meta"]["ui"]["resourceUri"]
        self.assertTrue(uri.startswith("ui://"))
        self.assertNotIn("_meta", tools["view_images"])
        listed = [r["uri"] for r in self.c.request("resources/list")["result"]["resources"]]
        self.assertIn(uri, listed)
        res = self.c.request("resources/read", {"uri": uri})["result"]["contents"][0]
        self.assertEqual(res["mimeType"], "text/html;profile=mcp-app")
        self.assertIn("ui/initialize", res["text"])
        self.assertIn("https://raw.githubusercontent.com", res["_meta"]["ui"]["csp"]["resourceDomains"])

    def test_structured_content(self):
        r = self.c.call("search_flows", query="onboarding", limit=2)
        sc = r["structuredContent"]
        self.assertEqual(sc["view"], "flows")
        self.assertTrue(sc["flows"][0]["items"][0]["img"].startswith("https://"))
        r = self.c.call("search_designs", query="pricing", limit=3)
        self.assertEqual(r["structuredContent"]["view"], "designs")
        self.assertTrue(json.loads(r["content"][0]["text"])["results"])  # text stays for the model

    def test_unknown_resource(self):
        self.assertEqual(self.c.request("resources/read", {"uri": "ui://nope"})["error"]["code"], -32002)


if __name__ == "__main__":
    unittest.main(verbosity=2)
