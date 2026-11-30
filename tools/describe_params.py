#!/usr/bin/env python3
"""Draft parameter descriptions with an LLM, review them, then write them into modules/*.yaml.

The forms show a parameter's `description` and, for an enum, `enum_help` ({choice: what it does}) under its (i)
button (docs/ADDING_A_MODULE.md 4c). Most parameters have neither. This script asks a model served with an
OpenAI-compatible API (default: Qwen3.6-35B-A3B on mango:8004, vLLM) to draft them from what we know about each tool:

  - the module descriptor (its command template shows which flag each parameter becomes)
  - reference/tools/<tool>/help.txt         (the tool's own --help, harvested in the container)
  - reference/tools/<tool>/nfcore/*/meta.yml (nf-core's description of the tool)
  - reference/tools/<tool>/bvbrc_invocations.md (how BV-BRC services call it; trimmed)
  - app_specs/<app>.json                     (for service modules: the BV-BRC app's parameter list)

Two steps, so nothing reaches a module unreviewed:

  tools/describe_params.py draft [--modules a,b] [--force] [--workers 4]
      -> reference/param_descriptions/<module>.json  (one file per module: the proposal, the sources used, and a
         `review` field per parameter: "uncertain" if the model said so, or "" ). Edit these files freely.
  tools/describe_params.py apply [--modules a,b] [--include-uncertain] [--dry-run]
      -> adds description / enum_help to the parameters in modules/<module>.yaml (only parameters that still
         have none, unless --force), editing just those lines, then re-reads the file to check it and runs the
         module lint. Commit after a look at `git diff modules/`.
  tools/describe_params.py status
      -> how many parameters have descriptions, and which drafts are waiting.

Options: --url (default http://mango:8004/v1), --model (default Qwen3.6-35B-A3B), --think (let Qwen reason first;
slower, sometimes better), --timeout. Standard library only (plus PyYAML, as the rest of modpipe).
"""
import argparse
import concurrent.futures as cf
import glob
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

import yaml

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(REPO, "lib"))
MODULES = os.path.join(REPO, "modules")
TOOLS = os.path.join(REPO, "reference", "tools")
OUT = os.path.join(REPO, "reference", "param_descriptions")
DEFAULT_URL = os.environ.get("DESCRIBE_LLM_URL", "http://mango:8004/v1")
DEFAULT_MODEL = os.environ.get("DESCRIBE_LLM_MODEL", "Qwen3.6-35B-A3B")
LIMITS = {"help": 40000, "nfcore": 8000, "invocations": 6000, "app_spec": 20000}
MAX_DESC = 400
MAX_CHOICE = 250

SYSTEM = """You write the help text for parameters of bioinformatics tools in a web form used by biologists \
(BV-BRC). For each parameter you are given, write:
- "description": one or two plain sentences (max 300 characters) saying what the parameter controls and when \
someone would change it. Mention the tool's command-line flag it sets, in parentheses, if the module's command \
template shows one. No marketing words, no "This parameter".
- "enum_help" (only for enum parameters): for EVERY listed choice, one short sentence (max 200 characters) saying \
what that choice does. For a choice named "default", say what the tool does when the option is not given.
- "uncertain": true if the sources do not clearly say what the parameter or a choice does (then still give your \
best, careful guess), else false.
Base everything on the sources provided: the module descriptor (its command template shows exactly how each \
parameter is passed to the tool) and the tool's own help. Do not invent numbers or behaviour the sources don't \
support. Answer with one JSON object only: {"<parameter id>": {"description": "...", "enum_help": {...}, \
"uncertain": false}, ...} covering exactly the parameters asked for."""


# ------------------------------------------------------------------ sources

def _read(path, limit):
    try:
        with open(path, errors="replace") as f:
            txt = f.read()
    except OSError:
        return None
    return txt if len(txt) <= limit else txt[:limit] + f"\n[... truncated, {len(txt) - limit} more characters]"


def _help_ok(txt):
    return txt and "Traceback (most recent call last)" not in txt and len(txt.strip()) > 80


def module_files(names=None):
    files = sorted(glob.glob(os.path.join(MODULES, "*.yaml")))
    if names:
        want = set(names)
        files = [f for f in files if os.path.basename(f)[:-5] in want]
        missing = want - {os.path.basename(f)[:-5] for f in files}
        if missing:
            sys.exit(f"unknown modules: {', '.join(sorted(missing))}")
    return files


def sources(mod):
    """[(label, text)] of what we know about the module's tool, and notes about what is missing."""
    out, notes = [], []
    tool = ((mod.get("tool") or {}).get("id") or "").strip()
    tdir = os.path.join(TOOLS, tool) if tool else None
    if tdir and os.path.isdir(tdir):
        h = _read(os.path.join(tdir, "help.txt"), LIMITS["help"])
        if _help_ok(h):
            out.append((f"{tool} --help", h))
        else:
            notes.append(f"no usable help for {tool} (reference/tools/{tool}/help.txt missing or a crash)")
        for meta in sorted(glob.glob(os.path.join(tdir, "nfcore", "*", "meta.yml")))[:2]:
            out.append((f"nf-core {os.path.basename(os.path.dirname(meta))} meta.yml", _read(meta, LIMITS["nfcore"])))
        inv = _read(os.path.join(tdir, "bvbrc_invocations.md"), LIMITS["invocations"])
        if inv:
            out.append((f"how BV-BRC services call {tool}", inv))
    elif tool:
        notes.append(f"no reference/tools/{tool}/")
    app = (mod.get("service") or {}).get("app")
    if app:
        for f in glob.glob(os.path.join(REPO, "app_specs", f"{app}.json")) + glob.glob(os.path.join(REPO, "app_specs", f"App-{app}.json")):
            out.append((f"BV-BRC app spec {os.path.basename(f)}", _read(f, LIMITS["app_spec"])))
            break
        else:
            notes.append(f"no app_specs/{app}.json")
    if not out:
        notes.append("no tool sources: drafted from the module descriptor alone")
    return out, notes


def todo(mod, force=False):
    """The parameters that need text: no description, or an enum without help for every choice."""
    rows = []
    for p in mod.get("parameters") or []:
        need_desc = force or not p.get("description")
        need_enum = p.get("type") == "enum" and (force or set(map(str, p.get("enum") or [])) - set(map(str, p.get("enum_help") or {})))
        if need_desc or need_enum:
            rows.append(p)
    return rows


# ------------------------------------------------------------------ the model

def chat(args, messages):
    body = {"model": args.model, "messages": messages, "temperature": 0.2, "max_tokens": 8000,
            "response_format": {"type": "json_object"}}
    if not args.think:
        body["chat_template_kwargs"] = {"enable_thinking": False}
    req = urllib.request.Request(args.url.rstrip("/") + "/chat/completions", data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    last = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=args.timeout) as r:
                res = json.load(r)
            txt = res["choices"][0]["message"]["content"] or ""
            txt = re.sub(r"(?s)^.*</think>", "", txt).strip()          # in case reasoning leaks into content
            m = re.search(r"(?s)\{.*\}", txt)
            return json.loads(m.group(0) if m else txt), res.get("usage") or {}
        except (urllib.error.URLError, OSError, ValueError, KeyError) as e:
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"model call failed: {last}")


def _clean(p, ans):
    """Validate one parameter's answer; returns (entry, problems)."""
    probs = []
    if not isinstance(ans, dict):
        return None, ["no answer"]
    desc = ans.get("description")
    if not isinstance(desc, str) or not desc.strip():
        probs.append("no description")
        desc = None
    else:
        desc = " ".join(desc.split())
        if len(desc) > MAX_DESC:
            probs.append(f"description over {MAX_DESC} characters (kept; shorten it)")
    entry = {"description": desc}
    if p.get("type") == "enum":
        choices = [str(x) for x in p.get("enum") or []]
        eh = ans.get("enum_help") if isinstance(ans.get("enum_help"), dict) else {}
        clean = {}
        for c in choices:
            v = eh.get(c, eh.get(c.lower()))
            if isinstance(v, str) and v.strip():
                clean[c] = " ".join(v.split())
                if len(clean[c]) > MAX_CHOICE:
                    probs.append(f"enum_help.{c} over {MAX_CHOICE} characters")
            else:
                probs.append(f"no text for choice {c!r}")
        extra = set(eh) - set(choices) - {c.lower() for c in choices}
        if extra:
            probs.append(f"ignored unknown choices {sorted(extra)}")
        entry["enum_help"] = clean
    entry["review"] = "uncertain" if ans.get("uncertain") else ""
    return entry, probs


def draft_one(args, path):
    mid = os.path.basename(path)[:-5]
    with open(path) as f:
        raw = f.read()
    mod = yaml.safe_load(raw)
    params = todo(mod, args.force)
    if not params:
        return mid, "nothing to describe", None
    srcs, notes = sources(mod)
    ask = [{k: p.get(k) for k in ("id", "type", "label", "default", "enum", "min", "max", "pattern", "description", "db_type")
            if p.get(k) is not None} for p in params]
    user = (f"Module descriptor modules/{mid}.yaml:\n```yaml\n{raw}\n```\n\n" +
            "".join(f"Source: {label}\n```\n{text}\n```\n\n" for label, text in srcs) +
            "Describe these parameters (JSON object keyed by parameter id):\n" + json.dumps(ask, indent=1))
    t0 = time.time()
    ans, usage = chat(args, [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}])
    out = {"module": mid, "model": args.model, "drafted": time.strftime("%Y-%m-%dT%H:%M:%S"),
           "sources": [label for label, _ in srcs], "notes": notes, "parameters": {}}
    problems = []
    for p in params:
        entry, probs = _clean(p, ans.get(p["id"]) if isinstance(ans, dict) else None)
        if entry is None:
            problems.append(f"{p['id']}: {', '.join(probs)}")
            continue
        if probs:
            entry["problems"] = probs
            entry["review"] = entry["review"] or "check"
            problems += [f"{p['id']}: {x}" for x in probs]
        out["parameters"][p["id"]] = entry
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, f"{mid}.json"), "w") as f:
        json.dump(out, f, indent=1, ensure_ascii=False)
        f.write("\n")
    unsure = sum(1 for e in out["parameters"].values() if e.get("review"))
    msg = (f"{len(out['parameters'])}/{len(params)} drafted, {unsure} to review, {time.time() - t0:.0f}s, "
           f"{usage.get('prompt_tokens', '?')}+{usage.get('completion_tokens', '?')} tokens" +
           (f"; notes: {'; '.join(notes)}" if notes else ""))
    return mid, msg, problems


def cmd_draft(args):
    files = [f for f in module_files(args.modules) if todo(yaml.safe_load(open(f)), args.force)]
    if not args.force:
        files = [f for f in files if args.redo or not os.path.exists(os.path.join(OUT, os.path.basename(f)[:-5] + ".json"))]
    print(f"[describe] {len(files)} modules to draft with {args.model} at {args.url} ({args.workers} at a time)", flush=True)
    failed = 0
    with cf.ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(draft_one, args, f): f for f in files}
        for fu in cf.as_completed(futs):
            mid = os.path.basename(futs[fu])[:-5]
            try:
                mid, msg, problems = fu.result()
                print(f"[describe] {mid}: {msg}", flush=True)
                for pr in problems or []:
                    print(f"           ! {pr}", flush=True)
            except Exception as e:                       # one module failing doesn't stop the rest
                failed += 1
                print(f"[describe] {mid}: FAILED {e}", flush=True)
    print(f"[describe] drafts in {os.path.relpath(OUT, REPO)}/ ; review them, then: tools/describe_params.py apply", flush=True)
    return 1 if failed else 0


# ------------------------------------------------------------------ writing into the module files

def _q(s):
    return json.dumps(s, ensure_ascii=False)        # a JSON string is a valid YAML double-quoted scalar


def _flow_map(d):
    return "{" + ", ".join(f"{_q(k)}: {_q(v)}" for k, v in d.items()) + "}"   # keys quoted: no/yes stay strings


def _param_lines(lines, pid):
    """(start, end, style) of parameter `pid` in the parameters: section: style 'flow' (one `- {id: ...}` line)
    or 'block' (`- id: ...` and its indented keys)."""
    try:
        sec = next(i for i, l in enumerate(lines) if re.match(r"^parameters:\s*$", l))
    except StopIteration:
        return None
    i = sec + 1
    while i < len(lines) and (not lines[i].strip() or lines[i].startswith((" ", "\t", "-"))):
        l = lines[i]
        m = re.match(r"^(\s*)- \{\s*id:\s*([A-Za-z0-9_]+)\s*[,}]", l)
        if m and m.group(2) == pid:
            j, depth = i, 0                       # a flow entry may span lines: up to where its braces balance
            while j < len(lines):
                depth += lines[j].count("{") - lines[j].count("}")
                j += 1
                if depth <= 0:
                    break
            return i, j, "flow", m.group(1)
        m = re.match(r"^(\s*)- id:\s*([A-Za-z0-9_]+)\s*$", l)
        if m and m.group(2) == pid:
            ind = len(m.group(1)) + 2
            j = i + 1
            while j < len(lines) and lines[j].strip() and len(lines[j]) - len(lines[j].lstrip()) >= ind \
                    and not lines[j].lstrip().startswith("- "):
                j += 1
            return i, j, "block", " " * ind
        i += 1
    return None


def apply_module(mid, entries, force=False, dry=False):
    path = os.path.join(MODULES, f"{mid}.yaml")
    with open(path) as f:
        text = f.read()
    mod = yaml.safe_load(text)
    params = {p["id"]: p for p in mod.get("parameters") or []}
    lines = text.split("\n")
    changed = []
    for pid, e in entries.items():
        p = params.get(pid)
        if not p:
            changed.append(f"{pid}: not in the module any more, skipped")
            continue
        add = {}
        if e.get("description") and (force or not p.get("description")):
            add["description"] = e["description"]
        eh = {c: t for c, t in (e.get("enum_help") or {}).items() if c in map(str, p.get("enum") or [])}
        if p.get("type") == "enum" and eh and (force or not p.get("enum_help")):
            add["enum_help"] = eh
        if not add:
            continue
        loc = _param_lines(lines, pid)
        if not loc:
            changed.append(f"{pid}: could not find it in the file, skipped")
            continue
        s, end, style, ind = loc
        if style == "flow":
            s = end - 1                                         # the entry's last line holds its closing brace
            body = lines[s].rstrip()
            if not body.endswith("}"):
                changed.append(f"{pid}: could not find the end of its entry, skipped (edit by hand)")
                continue
            for k in add:                                       # replace existing keys when forcing
                body = re.sub(r",\s*" + k + r":\s*(\"(?:[^\"\\]|\\.)*\"|\{[^}]*\}|[^,}]*)", "", body)
            extra = "".join(f", {k}: {_q(v) if k == 'description' else _flow_map(v)}" for k, v in add.items())
            lines[s] = body[:-1].rstrip() + extra + "}"
        else:
            block = [l for l in lines[s:end] if not re.match(r"^\s*(description|enum_help):", l)] if force else lines[s:end]
            if force:                                           # drop old enum_help children too
                block = [l for i, l in enumerate(block) if not (i and l.startswith(ind + "  ") and
                                                                 any(b.strip().startswith("enum_help:") for b in lines[s:end]))]
            new = [f"{ind}description: {_q(add['description'])}"] if "description" in add else []
            if "enum_help" in add:
                new.append(f"{ind}enum_help:")
                new += [f"{ind}  {_q(c)}: {_q(t)}" for c, t in add["enum_help"].items()]
            lines[s:end] = block + new
        changed.append(f"{pid}: + {', '.join(add)}")
    new_text = "\n".join(lines)
    if new_text == text:
        return changed, False
    check = yaml.safe_load(new_text)                            # the edit must keep the file meaning everything else
    old_p = {p["id"]: p for p in mod.get("parameters") or []}
    for p in check.get("parameters") or []:
        base = {k: v for k, v in old_p[p["id"]].items() if k not in ("description", "enum_help")}
        if {k: v for k, v in p.items() if k not in ("description", "enum_help")} != base:
            raise RuntimeError(f"{mid}: edit changed {p['id']} beyond description/enum_help; not written")
    if {k: v for k, v in check.items() if k != "parameters"} != {k: v for k, v in mod.items() if k != "parameters"}:
        raise RuntimeError(f"{mid}: edit changed more than parameters; not written")
    if not dry:
        with open(path, "w") as f:
            f.write(new_text)
    return changed, True


def cmd_apply(args):
    drafts = sorted(glob.glob(os.path.join(OUT, "*.json")))
    if args.modules:
        drafts = [d for d in drafts if os.path.basename(d)[:-5] in set(args.modules)]
    written = []
    for d in drafts:
        with open(d) as f:
            dr = json.load(f)
        entries = {pid: e for pid, e in (dr.get("parameters") or {}).items()
                   if args.include_uncertain or not e.get("review")}
        held = len(dr.get("parameters") or {}) - len(entries)
        try:
            changed, did = apply_module(dr["module"], entries, args.force, args.dry_run)
        except RuntimeError as e:
            print(f"[apply] {e}")
            continue
        if did:
            written.append(dr["module"])
        if changed or held:
            print(f"[apply] {dr['module']}: " + "; ".join(changed) +
                  (f"; {held} held back for review (--include-uncertain to write them)" if held else ""))
    if written and not args.dry_run:
        import subprocess
        r = subprocess.run([os.path.join(REPO, "bin", "modpipe"), "lint", "--quiet"] + written, cwd=REPO,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        fails = [l for l in r.stdout.splitlines() if l.startswith("[FAIL]") or l.startswith("ERROR")]
        print(f"[apply] wrote {len(written)} modules; lint: " + ("ok" if r.returncode == 0 else "FAILED") +
              "".join("\n  " + l for l in fails) + "\n[apply] review: git diff modules/")
        return r.returncode
    elif args.dry_run:
        print(f"[apply] dry run: {len(written)} modules would change")
    return 0


def cmd_status(args):
    tot = have = enums = enum_ok = 0
    for f in module_files(args.modules):
        for p in yaml.safe_load(open(f)).get("parameters") or []:
            tot += 1
            have += bool(p.get("description"))
            if p.get("type") == "enum":
                enums += 1
                enum_ok += not (set(map(str, p.get("enum") or [])) - set(map(str, p.get("enum_help") or {})))
    drafts = glob.glob(os.path.join(OUT, "*.json"))
    pend = sum(len(json.load(open(d)).get("parameters") or {}) for d in drafts)
    unsure = sum(1 for d in drafts for e in (json.load(open(d)).get("parameters") or {}).values() if e.get("review"))
    print(f"parameters with a description: {have}/{tot}; enums with help for every choice: {enum_ok}/{enums}")
    print(f"drafts: {len(drafts)} modules, {pend} parameters ({unsure} marked for review) in {os.path.relpath(OUT, REPO)}/")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("draft", "apply", "status"):
        s = sub.add_parser(name)
        s.add_argument("--modules", type=lambda v: [x for x in v.split(",") if x], help="comma-separated module ids")
        if name != "status":
            s.add_argument("--force", action="store_true", help="also redo parameters that already have text")
        if name == "draft":
            s.add_argument("--redo", action="store_true", help="draft again modules that already have a draft file")
            s.add_argument("--url", default=DEFAULT_URL)
            s.add_argument("--model", default=DEFAULT_MODEL)
            s.add_argument("--workers", type=int, default=4)
            s.add_argument("--timeout", type=int, default=600)
            s.add_argument("--think", action="store_true", help="let the model reason before answering")
        if name == "apply":
            s.add_argument("--include-uncertain", action="store_true", help="also write entries marked for review")
            s.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    return {"draft": cmd_draft, "apply": cmd_apply, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
