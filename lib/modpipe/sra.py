"""SRA run layout (paired-end or single-end) from NCBI, so a pipeline input given SRA runs gets the right reads type
before it is checked and compiled.

    layouts(["SRR2838702", "ERR000001"]) -> {"SRR2838702": "paired", "ERR000001": "single"}   (None: unknown)

Same source as BV-BRC's p3-sra --metaonly (sra_import/lib/sra_tools.py): the E-utilities `efetch db=sra
rettype=docset` record. The layout is taken from the run's read statistics, not the LIBRARY_LAYOUT field, which is
sometimes wrong (SRR6382381 says SINGLE but has two reads per spot; ERR000001 says PAIRED but its second read is
empty): reads with a nonzero count are counted, leaving out those the spot descriptor marks "Technical Read"
(e.g. 454 adapters and linkers). Two such reads -> paired, one -> single; otherwise LIBRARY_LAYOUT decides.

Answers are cached for the life of the process; one request asks for up to 100 runs. Network problems give None
(callers then keep the input's declared type, as before); BV-BRC's staging checks the downloaded files again.
"""
import threading
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

EFETCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
_cache = {}
_lock = threading.Lock()
_last = [0.0]                    # NCBI allows 3 requests/s without an API key


def _fetch(ids, timeout):
    q = urllib.parse.urlencode({"db": "sra", "rettype": "docset", "id": ",".join(ids)})
    with _lock:
        wait = 0.34 - (time.time() - _last[0])
        if wait > 0:
            time.sleep(wait)
        _last[0] = time.time()
    req = urllib.request.Request(f"{EFETCH}?{q}", headers={"User-Agent": "modpipe-api"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse(xml_bytes):
    """{run accession: 'paired' | 'single' | None} from an efetch docset record."""
    out = {}
    root = ET.fromstring(xml_bytes)
    for pkg in root.iter("EXPERIMENT_PACKAGE"):
        technical = set()
        for spec in pkg.iter("READ_SPEC"):
            if (spec.findtext("READ_CLASS") or "").strip().lower().startswith("technical"):
                technical.add((spec.findtext("READ_INDEX") or "").strip())
        lay = pkg.find(".//LIBRARY_LAYOUT")
        declared = None
        if lay is not None and len(lay):
            declared = {"PAIRED": "paired", "SINGLE": "single"}.get(lay[0].tag.upper())
        for run in pkg.iter("RUN"):
            acc = run.get("accession")
            if not acc:
                continue
            stats = run.find("Statistics")
            n = None
            if stats is not None and len(stats):
                n = sum(1 for rd in stats.findall("Read")
                        if int(rd.get("count") or 0) > 0 and (rd.get("index") or "") not in technical)
            out[acc] = "paired" if n == 2 else "single" if n == 1 else declared
    return out


def layouts(accessions, timeout=15, fetch=None):
    """{accession: 'paired' | 'single' | None}. `fetch(ids, timeout) -> xml bytes` can be swapped in tests."""
    accs = [a for a in dict.fromkeys(str(a).strip() for a in accessions) if a]
    with _lock:
        todo = [a for a in accs if a not in _cache]
    for i in range(0, len(todo), 100):
        chunk = todo[i:i + 100]
        try:
            got = parse((fetch or _fetch)(chunk, timeout))
        except Exception:                       # network, HTTP 429, bad XML: unknown, not cached (ask again later)
            continue
        with _lock:
            for a in chunk:
                _cache[a] = got.get(a)
    with _lock:
        return {a: _cache.get(a) for a in accs}
