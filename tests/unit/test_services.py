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


class RunTests(unittest.TestCase):
    """Running a saved version from its form: what the form may change, version pinning, hidden services."""

    @classmethod
    def setUpClass(cls):
        from modpipe.api import Catalog
        cls.cat = Catalog()

    def setUp(self):
        FakeWorkspace.store = {}
        self.ws = FakeWorkspace(ALICE)
        p = Catalog_template("sars2_wastewater")
        r = services.save(self.cat, self.ws, {"service": {"label": "Wastewater", "pipeline": p}}, ALICE)
        self.folder, self.doc = r["path"], r["service"]
        self.inputs = {n: {"fixture": "x"} for n in p["inputs"] if n != "reference"}

    def body(self, **kw):
        return {"service": {"path": self.folder, "version": 1}, "inputs": self.inputs, **kw}

    def test_form_values_fill_the_saved_version(self):
        opt = self.doc["form"]["options"][0]["key"]
        sid, _, pid = opt.split(".")
        step_off = self.doc["form"]["optional_steps"][0]["step"]
        p, ref, warnings = services.runnable(self.cat, self.ws, self.body(options={opt: "artic_v5.3.2"}, disabled=[step_off]), ALICE)
        self.assertEqual(p["steps"][sid]["params"][pid], "artic_v5.3.2")
        self.assertEqual(p["ui"]["disabled"], [step_off])
        self.assertEqual(p["inputs"]["samples"]["source"], {"fixture": "x"})
        self.assertEqual(ref, {"path": self.folder, "version": 1, "label": "Wastewater", "id": "wastewater"})
        self.assertEqual(warnings, [])

    def test_the_form_limits_what_changes(self):
        hidden_param = next(f"{sid}.params.{pid}" for sid, st in self.doc["pipeline"]["steps"].items()
                            for pid in self.cat.mods.get(st["module"]).params
                            if f"{sid}.params.{pid}" not in {o["key"] for o in self.doc["form"]["options"]})
        fixed_step = next(s for s in self.doc["pipeline"]["steps"]
                          if s not in {o["step"] for o in self.doc["form"]["optional_steps"]})
        for kw, msg in (({"options": {hidden_param: 1}}, "not an option"),
                        ({"options": {"rm -rf /": 1}}, "not an option"),
                        ({"disabled": [fixed_step]}, "can't be switched off"),
                        ({"disabled": "all"}, "list of step ids"),
                        ({"inputs": {"nope": {"fixture": "x"}}}, "not an input")):
            with self.assertRaises(services.ServiceError, msg=msg) as cm:
                services.runnable(self.cat, self.ws, {**self.body(), **kw}, ALICE)
            self.assertEqual(cm.exception.status, 400)
            self.assertTrue(any(msg in e for e in cm.exception.extra["errors"]), cm.exception.extra)

    def test_runs_the_version_asked_for(self):
        p2 = copy.deepcopy(self.doc["pipeline"])
        p2["description"] = "second"
        services.save(self.cat, self.ws, {"service": {"label": "Wastewater", "id": "wastewater", "pipeline": p2},
                                          "base_version": 1}, ALICE)
        p, ref, _ = services.runnable(self.cat, self.ws, self.body(), ALICE)
        self.assertEqual((ref["version"], p.get("description")), (1, self.doc["pipeline"].get("description")))
        b = self.body()
        b["service"]["version"] = 2
        p, ref, _ = services.runnable(self.cat, self.ws, b, ALICE)
        self.assertEqual((ref["version"], p["description"]), (2, "second"))
        for v in (3, 0, "1", True):
            b["service"]["version"] = v
            with self.assertRaises(services.ServiceError):
                services.runnable(self.cat, self.ws, b, ALICE)

    def test_changed_module_warns(self):
        FakeWorkspace.store[self.folder + "/versions/v0001.json"]["modules"]["ivar_trim"] = {"descriptor": "0", "tool": "old"}
        mod = self.cat.mods.get("ivar_trim")
        if not mod:
            self.skipTest("no ivar_trim module")
        _, _, warnings = services.runnable(self.cat, self.ws, self.body(), ALICE)
        self.assertTrue(any("ivar_trim changed" in w for w in warnings), warnings)

    def test_preview_reports_missing_data(self):
        r = services.preview(self.cat, self.ws, {"service": {"path": self.folder, "version": 1}}, ALICE)
        self.assertFalse(r["ok"])
        self.assertTrue(any(i["where"] == "inputs.samples" for i in r["issues"]), r["issues"])
        r = services.preview(self.cat, self.ws, self.body(), ALICE)
        self.assertNotIn("pipeline", r)
        self.assertFalse(any(i["where"].startswith("inputs.samples") and i["severity"] == "error" for i in r["issues"]))

    def test_hide(self):
        r = services.hide(self.cat, self.ws, {"path": self.folder}, ALICE)
        self.assertTrue(r["hidden"])
        self.assertIn(self.folder + "/versions/v0001.json", FakeWorkspace.store)       # versions kept
        self.assertEqual(FakeWorkspace.store[self.folder + "/deleted.json"]["by"], ALICE)
        for fn, b in ((services.runnable, self.body()), (services.preview, self.body()),
                      (services.save, {"service": {"label": "Wastewater", "pipeline": self.doc["pipeline"]}, "base_version": 1})):
            with self.assertRaises(services.ServiceError, msg=fn.__name__) as cm:
                fn(self.cat, self.ws, b, ALICE)
            self.assertEqual(cm.exception.status, 409, fn.__name__)
        del FakeWorkspace.store[self.folder + "/deleted.json"]                         # restore by hand
        services.runnable(self.cat, self.ws, self.body(), ALICE)
        with self.assertRaises(services.ServiceError) as cm:
            services.hide(self.cat, self.ws, {"path": f"/{ALICE}/home/services/none"}, ALICE)
        self.assertEqual(cm.exception.status, 404)


def Catalog_template(name):
    from modpipe.api import Catalog
    return Catalog().template_pipeline(name)["pipeline"]


class ServiceApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.old = os.environ.get("MODPIPE_UI_STATE")
        cls.old_path = os.environ["PATH"]
        os.environ["MODPIPE_UI_STATE"] = os.path.join(cls.tmp, "state")
        bindir = os.path.join(cls.tmp, "bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "sbatch"), "w") as f:
            f.write("#!/bin/bash\necho 4243\n")
        with open(os.path.join(bindir, "sacct"), "w") as f:
            f.write("#!/bin/bash\necho '4243|PENDING|00:00:00|0:0|'\n")
        for x in ("sbatch", "sacct"):
            os.chmod(os.path.join(bindir, x), 0o755)
        os.environ["PATH"] = bindir + os.pathsep + os.environ["PATH"]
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
        os.environ["PATH"] = cls.old_path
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

    def test_validate_as_service_ignores_input_data(self):
        p = tree_pipeline()                                   # its input has no source
        st, plain = self.call("/api/validate", {"pipeline": p})
        st, svc = self.call("/api/validate", {"pipeline": p, "service": True})
        self.assertFalse(plain["ok"])
        self.assertTrue(svc["ok"], svc["errors"])
        p["steps"]["tree"]["in"]["alignment"] = "align.nothing"
        st, svc = self.call("/api/validate", {"pipeline": p, "service": True})
        self.assertFalse(svc["ok"])                           # real problems still count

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

    def test_submit_preview_and_delete_a_service(self):
        FakeWorkspace.store = {}
        tok = signed_tokens.token(ALICE)
        st, r = self.call("/api/services", {"service": {"label": "Quick protein tree", "pipeline": tree_pipeline()}}, tok)
        path = r["path"]
        run = {"service": {"path": path, "version": 1}, "inputs": {"proteins": {"feature_ids": ["fig|1206109.14.peg.1"]}},
               "options": {"align.params.strategy": "auto"}}
        st, r = self.call("/api/services/preview", run, tok)
        self.assertEqual(st, 200)
        self.assertTrue(r["ok"], r.get("errors"))
        self.assertEqual(r["service"]["version"], 1)
        st, r = self.call("/api/submit", {**run, "output_path": f"/{ALICE}/home/runs", "output_file": "t1"}, tok)
        self.assertEqual(st, 200, r)
        self.assertEqual(r["job"]["service"], {"path": path, "version": 1, "label": "Quick protein tree", "id": "quick_protein_tree"})
        self.assertEqual(r["job"]["name"], "Quick protein tree")
        st, r = self.call("/api/submit", {**run, "options": {"tree.params.gamma": True, "align.params.nope": 1},
                                          "output_path": f"/{ALICE}/home/runs", "output_file": "t2"}, tok)
        self.assertEqual(st, 400)
        st, r = self.call("/api/submit", {**run, "template": "align_and_tree", "output_path": "/x/home", "output_file": "t3"}, tok)
        self.assertEqual(st, 400)
        st, r = self.call("/api/services/preview", run, signed_tokens.token(BOB))      # bob can't read alice's
        self.assertEqual(st, 403)
        st, r = self.call("/api/services/delete", {"path": path}, tok)
        self.assertEqual((st, r["hidden"]), (200, True))
        st, r = self.call("/api/submit", {**run, "output_path": f"/{ALICE}/home/runs", "output_file": "t4"}, tok)
        self.assertEqual(st, 409)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/api/jobs", headers={"Authorization": tok})
        with urllib.request.urlopen(req, timeout=60) as resp:
            jobs = json.loads(resp.read())
        self.assertEqual([j["service"]["version"] for j in jobs], [1])


def services_user(tok):
    from modpipe import auth
    return auth.verify(tok)


if __name__ == "__main__":
    unittest.main()
