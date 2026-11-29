"""Saved services (lib/modpipe/services.py and the /api/services routes), against an in-memory workspace."""
import copy
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(REPO, "lib"))
sys.path.insert(0, os.path.dirname(__file__))

from modpipe import services  # noqa: E402
import signed_tokens  # noqa: E402

ALICE, BOB = "alice@patricbrc.org", "bob@patricbrc.org"


class FakeWorkspace:
    """Workspace semantics that matter here: parents auto-created, no overwrite without the flag, per-user homes."""
    store = {}

    def __init__(self, user):
        self.user = user

    def _mine(self, path):
        if not path.startswith(f"/{self.user}/"):
            raise PermissionError(path)

    def get_json(self, path):
        self._mine(path)
        v = self.store.get(path)
        return copy.deepcopy(v) if v is not None else None

    def put_json(self, path, obj, meta=None, overwrite=False):
        self._mine(path)
        if path in self.store and not overwrite:
            raise FileExistsError(path)
        self.store[path] = json.loads(json.dumps(obj))


def tree_pipeline():
    from modpipe.api import Catalog
    return Catalog().template_pipeline("align_and_tree")["pipeline"]


class ServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from modpipe.api import Catalog
        cls.cat = Catalog()

    def setUp(self):
        FakeWorkspace.store = {}
        self.ws = FakeWorkspace(ALICE)

    def svc(self, **kw):
        return {"label": "Quick protein tree", "description": "MAFFT then FastTree", "pipeline": tree_pipeline(), **kw}

    def test_default_form_from_template(self):
        f = services.default_form(self.cat, tree_pipeline())
        self.assertEqual([i["input"] for i in f["inputs"]], ["proteins"])
        self.assertEqual([o["key"] for o in f["options"]], ["align.params.strategy", "tree.params.model", "tree.params.gamma"])
        self.assertEqual(f["options"][0]["default"], "linsi")           # the pipeline's value, not the module default

    def test_save_versions_and_conflicts(self):
        r = services.save(self.cat, self.ws, {"service": self.svc()}, ALICE)
        folder = f"/{ALICE}/home/services/quick_protein_tree"
        self.assertEqual((r["path"], r["version"]), (folder, 1))
        doc = FakeWorkspace.store[folder + "/service.json"]
        self.assertEqual(doc["schema"], services.SCHEMA)
        self.assertEqual(doc["owner"], ALICE)
        self.assertEqual(doc["modules"]["mafft"]["tool"], "7.526")
        self.assertEqual(doc, FakeWorkspace.store[folder + "/versions/v0001.json"])
        # no base_version on an existing service, or a stale one -> 409
        for bv in (None, 0, 5):
            with self.assertRaises(services.ServiceError) as cm:
                services.save(self.cat, self.ws, {"service": self.svc(), "base_version": bv}, ALICE)
            self.assertEqual(cm.exception.status, 409)
            self.assertEqual(cm.exception.extra["current_version"], 1)
        r = services.save(self.cat, self.ws, {"service": self.svc(label="Quick protein tree", id="quick_protein_tree",
                                                                  description="v2"), "base_version": 1}, ALICE)
        self.assertEqual(r["version"], 2)
        self.assertEqual(FakeWorkspace.store[folder + "/service.json"]["description"], "v2")
        self.assertEqual(FakeWorkspace.store[folder + "/versions/v0001.json"]["description"], "MAFFT then FastTree")
        self.assertEqual(FakeWorkspace.store[folder + "/service.json"]["created"], doc["created"])

    def test_racing_save_cannot_reuse_a_version(self):
        services.save(self.cat, self.ws, {"service": self.svc()}, ALICE)
        folder = f"/{ALICE}/home/services/quick_protein_tree"
        FakeWorkspace.store[folder + "/versions/v0002.json"] = {"other": "writer"}   # someone took v2 first
        with self.assertRaises(services.ServiceError) as cm:
            services.save(self.cat, self.ws, {"service": self.svc(), "base_version": 1}, ALICE)
        self.assertEqual(cm.exception.status, 409)
        self.assertEqual(FakeWorkspace.store[folder + "/service.json"]["version"], 1)

    def test_sources_stripped_except_bundled_references(self):
        p = tree_pipeline()
        p["inputs"]["proteins"]["source"] = {"feature_ids": ["fig|1206109.14.peg.1"]}
        r = services.save(self.cat, self.ws, {"service": self.svc(pipeline=p)}, ALICE)
        self.assertEqual(r["service"]["pipeline"]["inputs"]["proteins"]["source"], {})

    def test_invalid_services(self):
        bad = [
            ({"label": ""}, "label is required"),
            ({"id": "Bad Id"}, "id must match"),
            ({"form": {"inputs": [], "options": []}}, "must be on the form"),
            ({"form": {"inputs": [{"input": "proteins"}], "options": [{"key": "align.params.nope"}]}}, "no parameter"),
            ({"form": {"inputs": [{"input": "proteins"}], "options": [{"key": "rm -rf"}]}}, "<step>.params.<param>"),
            ({"form": {"inputs": [{"input": "proteins"}], "optional_steps": [{"step": "ghost"}]}}, "no step"),
        ]
        for kw, msg in bad:
            with self.assertRaises(services.ServiceError, msg=msg) as cm:
                services.save(self.cat, self.ws, {"service": self.svc(**kw)}, ALICE)
            self.assertEqual(cm.exception.status, 400)
            self.assertTrue(any(msg in e for e in cm.exception.extra["errors"]), (msg, cm.exception.extra["errors"]))
        p = tree_pipeline()
        p["steps"]["tree"]["in"]["alignment"] = "align.nothing"
        with self.assertRaises(services.ServiceError):
            services.save(self.cat, self.ws, {"service": self.svc(pipeline=p)}, ALICE)

    def test_folder_rules(self):
        for f in ("relative/path", f"/{ALICE}/home/../x", f"/{ALICE}/home/a;b", "/"):
            with self.assertRaises(services.ServiceError, msg=f) as cm:
                services.save(self.cat, self.ws, {"service": self.svc(), "folder": f}, ALICE)
            self.assertEqual(cm.exception.status, 400, f)
        with self.assertRaises(services.ServiceError) as cm:                    # bob's home: the workspace says no
            services.save(self.cat, self.ws, {"service": self.svc(), "folder": f"/{BOB}/home/services/x"}, ALICE)
        self.assertEqual(cm.exception.status, 403)
        r = services.save(self.cat, self.ws, {"service": self.svc(), "folder": f"/{ALICE}/home/My Services/tree"}, ALICE)
        self.assertEqual(r["path"], f"/{ALICE}/home/My Services/tree")

    def test_restore(self):
        services.save(self.cat, self.ws, {"service": self.svc()}, ALICE)
        folder = f"/{ALICE}/home/services/quick_protein_tree"
        services.save(self.cat, self.ws, {"service": self.svc(description="changed"), "base_version": 1}, ALICE)
        r = services.restore(self.cat, self.ws, {"path": folder, "version": 1, "base_version": 2}, ALICE)
        self.assertEqual((r["version"], r["restored_from"]), (3, 1))
        self.assertEqual(FakeWorkspace.store[folder + "/service.json"]["description"], "MAFFT then FastTree")
        with self.assertRaises(services.ServiceError) as cm:
            services.restore(self.cat, self.ws, {"path": folder, "version": 9, "base_version": 3}, ALICE)
        self.assertEqual(cm.exception.status, 404)


class ServiceApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.old = os.environ.get("MODPIPE_UI_STATE")
        os.environ["MODPIPE_UI_STATE"] = cls.tmp
        import importlib
        import modpipe.api as api
        importlib.reload(api)
        api.WORKSPACE = lambda tok: FakeWorkspace(services_user(tok))
        cls.httpd = api.ThreadingHTTPServer(("127.0.0.1", 0), api.make_handler(api.Catalog(), {"http://localhost:3000"}))
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        if cls.old is None:
            os.environ.pop("MODPIPE_UI_STATE", None)
        else:
            os.environ["MODPIPE_UI_STATE"] = cls.old
        shutil.rmtree(cls.tmp)

    def call(self, path, body, token=None):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method="POST", data=json.dumps(body).encode())
        req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("Authorization", token)
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read())

    def test_check_save_restore(self):
        FakeWorkspace.store = {}
        svc = {"label": "Quick protein tree", "pipeline": tree_pipeline()}
        st, r = self.call("/api/services/check", {"service": svc})
        self.assertEqual(st, 200)
        self.assertTrue(r["ok"], r["errors"])
        self.assertEqual(r["form"]["inputs"][0]["input"], "proteins")
        st, r = self.call("/api/services", {"service": svc})
        self.assertEqual(st, 401)
        tok = signed_tokens.token(ALICE)
        st, r = self.call("/api/services", {"service": svc}, tok)
        self.assertEqual((st, r["version"]), (200, 1), r)
        st, r = self.call("/api/services", {"service": svc}, tok)
        self.assertEqual((st, r["current_version"]), (409, 1))
        st, r = self.call("/api/services", {"service": svc, "base_version": 1}, tok)
        self.assertEqual((st, r["version"]), (200, 2))
        st, r = self.call("/api/services/restore", {"path": r["path"], "version": 1, "base_version": 2}, tok)
        self.assertEqual((st, r["version"], r["restored_from"]), (200, 3, 1))
        st, r = self.call("/api/services", {"service": {"label": ""}}, tok)
        self.assertEqual(st, 400)
        self.assertIn("errors", r)


def services_user(tok):
    from modpipe import auth
    return auth.verify(tok)


if __name__ == "__main__":
    unittest.main()
