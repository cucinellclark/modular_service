"""SRA run layouts (lib/modpipe/sra.py) and how they set a short-reads input's type (pipeline.reads_type_from_source)."""
import os
import sys
import unittest

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, os.path.join(REPO, "lib"))

from modpipe import sra  # noqa: E402
from modpipe.pipeline import reads_type_from_source  # noqa: E402
from modpipe.types import TypeSystem  # noqa: E402


def pkg(layout, reads, specs=None, acc="SRR1"):
    sp = "".join(f"<READ_SPEC><READ_INDEX>{i}</READ_INDEX><READ_CLASS>{c}</READ_CLASS></READ_SPEC>"
                 for i, c in (specs or []))
    st = "".join(f'<Read index="{i}" count="{n}" average="100"/>' for i, n in enumerate(reads))
    return (f"<EXPERIMENT_PACKAGE><EXPERIMENT><DESIGN><LIBRARY_DESCRIPTOR><LIBRARY_LAYOUT><{layout}/></LIBRARY_LAYOUT>"
            f"</LIBRARY_DESCRIPTOR><SPOT_DESCRIPTOR><SPOT_DECODE_SPEC>{sp}</SPOT_DECODE_SPEC></SPOT_DESCRIPTOR></DESIGN>"
            f"</EXPERIMENT><RUN_SET><RUN accession=\"{acc}\"><Statistics nreads=\"{len(reads)}\">{st}</Statistics></RUN>"
            f"</RUN_SET></EXPERIMENT_PACKAGE>")


def doc(*pkgs):
    return ("<EXPERIMENT_PACKAGE_SET>" + "".join(pkgs) + "</EXPERIMENT_PACKAGE_SET>").encode()


class SraTests(unittest.TestCase):
    def test_parse_uses_read_counts_over_the_layout_field(self):
        got = sra.parse(doc(pkg("PAIRED", [10, 10], acc="A"),
                            pkg("SINGLE", [10, 10], acc="B"),                  # like SRR6382381
                            pkg("PAIRED", [10, 0], acc="C"),                   # like ERR000001
                            pkg("PAIRED", [10, 10, 5, 5], [(0, "Technical Read"), (1, "Application Read"),
                                                            (2, "Technical Read"), (3, "Application Read")], acc="D"),
                            pkg("SINGLE", [10, 10, 10], acc="E")))             # 3 reads: the layout field decides
        self.assertEqual(got, {"A": "paired", "B": "paired", "C": "single", "D": "paired", "E": "single"})

    def test_layouts_caches_and_survives_failures(self):
        calls = []

        def fetch(ids, timeout):
            calls.append(list(ids))
            return doc(*(pkg("SINGLE", [5], acc=a) for a in ids if a != "BAD"))
        sra._cache.clear()
        self.assertEqual(sra.layouts(["X1", "X2", "X1", "BAD"], fetch=fetch), {"X1": "single", "X2": "single", "BAD": None})
        self.assertEqual(sra.layouts(["X1"], fetch=fetch), {"X1": "single"})
        self.assertEqual(len(calls), 1)                                        # one batched request, then the cache

        def down(ids, timeout):
            raise OSError("network down")
        self.assertEqual(sra.layouts(["Y1"], fetch=down), {"Y1": None})
        self.assertNotIn("Y1", sra._cache)                                     # not cached: asked again next time

    def test_input_type_follows_sra_layout(self):
        ts = TypeSystem()
        lay = {"SRR_SE": "single", "SRR_PE": "paired", "SRR_UNK": None}

        def run(src, t="reads.short.paired"):
            p = {"inputs": {"reads": {"type": t, "source": src}}}
            p, notes = reads_type_from_source(ts, p, lambda accs: {a: lay.get(a) for a in accs})
            return p["inputs"]["reads"]["type"], notes
        self.assertEqual(run({"srr_ids": ["SRR_SE"]}), ("reads.short.single", [
            ("warning", "inputs.reads", "the SRA runs are single-end; using reads.short.single")]))
        self.assertEqual(run({"srr_ids": ["SRR_PE"]}, "reads.short.single")[0], "reads.short.paired")
        self.assertEqual(run({"srr_ids": ["SRR_UNK"]}, "reads.short.single")[0], "reads.short.single")   # unknown: as declared
        t, notes = run({"srr_ids": ["SRR_SE", "SRR_PE"]})
        self.assertEqual(notes[0][0], "error")
        self.assertIn("mixes paired-end (SRR_PE) and single-end (SRR_SE)", notes[0][2])
        t, notes = run({"paired_end_libs": [{"read1": "a", "read2": "b"}], "single_end_libs": [{"read": "c"}]})
        self.assertEqual(notes[0][0], "error")
        p = {"inputs": {"reads": {"type": "reads.short.paired", "source": {"srr_ids": ["SRR_SE"]}}}}
        self.assertEqual(reads_type_from_source(ts, p)[0]["inputs"]["reads"]["type"], "reads.short.paired")  # no lookup


if __name__ == "__main__":
    unittest.main()
