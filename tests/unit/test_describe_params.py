"""tools/describe_params.py apply: adds description/enum_help to flow and block parameters, changes nothing else."""
import os
import shutil
import sys
import tempfile
import unittest

import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(REPO, "tools"))
import describe_params as dp  # noqa: E402

MOD = """schema: modpipe/module/v1
id: demo
version: 1
parameters:
  - {id: flow_p, type: bool, default: false, label: "A flag"}
  - id: block_p
    type: enum
    enum: [default, fast]
    default: default
    label: "Mode"
  - {id: done, type: int, default: 1, description: "already described"}
  - {id: two_lines, type: enum, enum: ["no", "yes"], default: "no",
     label: "Spans two lines"}
resources: {cpu: 1}
"""


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old = dp.MODULES
        dp.MODULES = self.tmp
        with open(os.path.join(self.tmp, "demo.yaml"), "w") as f:
            f.write(MOD)

    def tearDown(self):
        dp.MODULES = self.old
        shutil.rmtree(self.tmp)

    def test_apply(self):
        changed, did = dp.apply_module("demo", {
            "flow_p": {"description": 'Turns "x" on: a, b {c}'},
            "block_p": {"description": "Speed vs accuracy.", "enum_help": {"default": "Normal.", "fast": "Faster.", "bogus": "x"}},
            "done": {"description": "should not replace"},
            "two_lines": {"description": "Wrapped.", "enum_help": {"no": "Off.", "yes": "On."}},
            "gone": {"description": "no such parameter"}})
        self.assertTrue(did)
        d = yaml.safe_load(open(os.path.join(self.tmp, "demo.yaml")))
        p = {x["id"]: x for x in d["parameters"]}
        self.assertEqual(p["flow_p"]["description"], 'Turns "x" on: a, b {c}')
        self.assertEqual(p["block_p"]["enum_help"], {"default": "Normal.", "fast": "Faster."})
        self.assertEqual(p["done"]["description"], "already described")
        self.assertEqual(d["resources"], {"cpu": 1})
        self.assertEqual(p["two_lines"]["enum_help"], {"no": "Off.", "yes": "On."})   # keys stay strings
        self.assertEqual(p["two_lines"]["description"], "Wrapped.")
        self.assertTrue(any("gone" in c for c in changed))
        self.assertEqual(dp.todo(d), [])

    def test_todo_and_clean(self):
        d = yaml.safe_load(MOD)
        self.assertEqual([p["id"] for p in dp.todo(d)], ["flow_p", "block_p", "two_lines"])
        e, probs = dp._clean(d["parameters"][1], {"description": "x", "enum_help": {"default": "y"}, "uncertain": True})
        self.assertEqual(e["review"], "uncertain")
        self.assertTrue(any("fast" in x for x in probs))


if __name__ == "__main__":
    unittest.main()
