"""Saved services (docs/CREATE_A_SERVICE_PLAN.md, section 3): a pipeline plus the form that runs it, versioned in
the user's workspace.

A service is a workspace folder, by default /<user>/home/services/<id>/:
    service.json            the current version
    versions/v0001.json     every saved version, never rewritten

    save(cat, ws, body, user)     body {service: {...}, folder?, base_version?}  -> {ok, path, version, service, ...}
    restore(cat, ws, body, user)  body {path, version, base_version}            -> same, as a new version
    check(cat, svc)               -> {ok, errors, warnings, issues, resources}    (without saving)

Writes go through here so that validation and version numbering happen in one place. Concurrent saves are
caught twice: `base_version` must name the current version (409 otherwise), and a version file is created
without overwrite, so two saves can never take the same number.
"""
import copy
import datetime
import json
import re
import urllib.error
import urllib.request

from .gowe_backend import WORKSPACE_URL

SCHEMA = "modpipe/service/v1"
ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
FOLDER_RE = re.compile(r"^/[^/\x00-\x1f]+(/[A-Za-z0-9 _.@()+,-]+)+$")
OPTION_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_-]{0,63})\.params\.([A-Za-z0-9_]+)$")
SERVICE_KEYS = {"schema", "id", "label", "description", "version", "owner", "created", "updated", "chat_session_id",
                "form", "modules", "pipeline", "folder"}
MAX_VERSIONS = 9999


class ServiceError(Exception):
    def __init__(self, status, msg, extra=None):
        super().__init__(msg)
        self.status, self.msg, self.extra = status, msg, extra or {}


# ------------------------------------------------------------------ workspace

class Workspace:
    """The few Workspace calls a service needs, made as the user."""

    def __init__(self, token, url=None):
        self.token, self.url = token, url or WORKSPACE_URL

    def _call(self, method, params):
        body = json.dumps({"method": "Workspace." + method, "params": [params], "version": "1.1", "id": "1"}).encode()
        req = urllib.request.Request(self.url, data=body, headers={"Authorization": self.token,
                                                                   "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)["result"]
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read().decode(errors="replace")).get("error", {}).get("message", "")
            except (ValueError, AttributeError):
                msg = ""
            msg = msg.replace("_ERROR_", "").strip()
            low = msg.lower()
            if "not found" in low or "does not exist" in low:
                raise FileNotFoundError(msg)
            if "overwrite flag is not set" in low:
                raise FileExistsError(msg)
            if "permission" in low or "access" in low:
                raise PermissionError(msg)
            raise ServiceError(502, f"Workspace.{method}: {msg[:300] or e.reason}")
        except (urllib.error.URLError, OSError) as e:
            raise ServiceError(502, f"workspace unreachable: {getattr(e, 'reason', e)}")

    def get_json(self, path):
        """The parsed object at path, or None if there is none."""
        try:
            res = self._call("get", {"objects": [path]})
        except FileNotFoundError:
            return None
        if not res or not res[0] or not res[0][0]:          # result: [[ [meta, data] ]]
            return None
        try:
            return json.loads(res[0][0][1])
        except (ValueError, TypeError):
            raise ServiceError(409, f"{path} is not a JSON file")

    def put_json(self, path, obj, meta=None, overwrite=False):
        """Create (parents included) or, with overwrite, replace a JSON object. FileExistsError if it exists."""
        self._call("create", {"objects": [[path, "json", meta or {}, json.dumps(obj, indent=1)]],
                              "overwrite": 1 if overwrite else 0})


# ------------------------------------------------------------------ the service document

def slug(label):
    s = re.sub(r"[^a-z0-9]+", "_", str(label or "").lower()).strip("_")
    if not s or not s[0].isalpha():
        s = "service_" + s
    return s[:64].rstrip("_")


def strip_sources(pipeline):
    """A pipeline as a service stores it: input sources removed (the form supplies them), bundled references kept."""
    p = copy.deepcopy(pipeline)
    for d in (p.get("inputs") or {}).values():
        if isinstance(d, dict):
            src = d.get("source") or {}
            d["source"] = {"database_file": src["database_file"]} if isinstance(src, dict) and "database_file" in src else {}
    return p


def _param_value(cat, pipeline, key):
    m = OPTION_RE.match(key)
    step = (pipeline.get("steps") or {}).get(m.group(1)) or {}
    if m.group(2) in (step.get("params") or {}):
        return step["params"][m.group(2)]
    mod = cat.mods.get(step.get("module"))
    return ((mod.params if mod else {}).get(m.group(2)) or {}).get("default")


def default_form(cat, pipeline):
    """Every pipeline input; the ui.expose list (a template's), else the parameters without a default; the
    template's optional steps."""
    ui = pipeline.get("ui") or {}
    keys = list(ui.get("expose") or [])
    if not keys:
        for sid, st in (pipeline.get("steps") or {}).items():
            mod = cat.mods.get(st.get("module"))
            for pid, spec in (mod.params if mod else {}).items():
                if "default" not in spec and pid not in (st.get("params") or {}):
                    keys.append(f"{sid}.params.{pid}")
    options = []
    for k in keys:
        m = OPTION_RE.match(k)
        if not m:
            continue
        step = (pipeline.get("steps") or {}).get(m.group(1)) or {}
        spec = cat.param_spec(step.get("module"), m.group(2))
        options.append({"key": k, "label": spec.get("label") or m.group(2), "default": _param_value(cat, pipeline, k)})
    return {
        "inputs": [{"input": n, "label": (d or {}).get("label") or n.replace("_", " "), "help": ""}
                   for n, d in (pipeline.get("inputs") or {}).items()],
        "options": options,
        "optional_steps": [{"step": s, "label": (v or {}).get("label") or s, "default": (v or {}).get("default", True)}
                           for s, v in (ui.get("optional") or {}).items()]}


def _text(v, name, maxlen, errors, required=False):
    if v is None or v == "":
        if required:
            errors.append(f"{name} is required")
        return ""
    if not isinstance(v, str) or len(v) > maxlen or re.search(r"[\x00-\x08\x0b-\x1f]", v):
        errors.append(f"{name} must be text of at most {maxlen} characters")
        return ""
    return v.strip()


def check(cat, svc):
    """Validate a service document (the service-level fields, the form, the pipeline without input sources)."""
    errors, warnings, issues = [], [], []
    if not isinstance(svc, dict):
        return {"ok": False, "errors": ["service must be an object"], "warnings": [], "issues": []}
    for k in set(svc) - SERVICE_KEYS:
        warnings.append(f"unknown key {k!r} ignored")
    _text(svc.get("label"), "label", 100, errors, required=True)
    _text(svc.get("description"), "description", 2000, errors)
    if svc.get("id") is not None and not ID_RE.match(str(svc["id"])):
        errors.append("id must match [a-z][a-z0-9_]* (max 64)")
    if svc.get("chat_session_id") is not None and not re.match(r"^[A-Za-z0-9_.:-]{1,128}$", str(svc["chat_session_id"])):
        errors.append("chat_session_id: letters, digits and _ . : - only")
    p = svc.get("pipeline")
    if not isinstance(p, dict):
        return {"ok": False, "errors": errors + ["pipeline must be an object"], "warnings": warnings, "issues": []}
    res = cat.check(strip_sources(p))
    for it in res["issues"]:
        if it["severity"] == "error" and it["where"].startswith("inputs.") and it["msg"] == "needs a source object":
            continue                                    # the form supplies it
        issues.append(it)
        (errors if it["severity"] == "error" else warnings).append(f"{it['where']}: {it['msg']}")

    form = svc.get("form")
    if form is not None:
        if not isinstance(form, dict):
            errors.append("form must be an object")
        else:
            pin = p.get("inputs") or {}
            steps = p.get("steps") or {}
            for i, f in enumerate(form.get("inputs") or []):
                if not isinstance(f, dict) or f.get("input") not in pin:
                    errors.append(f"form.inputs[{i}]: no pipeline input {(f or {}).get('input')!r}")
                else:
                    _text(f.get("label"), f"form.inputs[{i}].label", 100, errors)
                    _text(f.get("help"), f"form.inputs[{i}].help", 1000, errors)
            listed = {f.get("input") for f in form.get("inputs") or [] if isinstance(f, dict)}
            for n, d in pin.items():
                if n not in listed and not ((d or {}).get("source") or {}).get("database_file"):
                    errors.append(f"form.inputs: pipeline input {n!r} must be on the form (it has no fixed source)")
            seen = set()
            for i, o in enumerate(form.get("options") or []):
                m = OPTION_RE.match(str((o or {}).get("key") or "")) if isinstance(o, dict) else None
                if not m:
                    errors.append(f"form.options[{i}]: key must be <step>.params.<param>")
                    continue
                st = steps.get(m.group(1))
                mod = cat.mods.get((st or {}).get("module"))
                if not st or not mod or m.group(2) not in mod.params:
                    errors.append(f"form.options[{i}]: no parameter {o['key']!r} in the pipeline")
                elif o["key"] in seen:
                    errors.append(f"form.options[{i}]: {o['key']!r} is listed twice")
                seen.add(o["key"])
                _text(o.get("label"), f"form.options[{i}].label", 100, errors)
            for i, o in enumerate(form.get("optional_steps") or []):
                if not isinstance(o, dict) or o.get("step") not in steps:
                    errors.append(f"form.optional_steps[{i}]: no step {(o or {}).get('step')!r}")
    return {"ok": not errors, "errors": errors, "warnings": warnings, "issues": issues, "resources": res.get("resources")}


def _pins(cat, pipeline):
    out = {}
    for st in (pipeline.get("steps") or {}).values():
        mod = cat.mods.get(st.get("module"))
        if mod:
            out[mod.id] = {"descriptor": str(mod.version), "tool": str((mod.d.get("tool") or {}).get("version") or "")}
    return out


def _folder(body, svc, user):
    folder = body.get("folder") or svc.get("folder")
    if folder is None:
        return f"/{user}/home/services/{svc['id']}"
    if not isinstance(folder, str) or not FOLDER_RE.match(folder.rstrip("/")) or "/../" in folder + "/" \
            or "/./" in folder + "/":
        raise ServiceError(400, "folder must be an absolute workspace path (letters, digits, space and _ . @ ( ) + , -)")
    return folder.rstrip("/")


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def save(cat, ws, body, user):
    if not isinstance(body, dict) or not isinstance(body.get("service"), dict):
        raise ServiceError(400, "body must be {service: {...}, folder?, base_version?}")
    svc = {k: v for k, v in body["service"].items() if k in SERVICE_KEYS}
    svc.setdefault("id", slug(svc.get("label")))
    if isinstance(svc.get("pipeline"), dict) and svc.get("form") is None:
        svc["form"] = default_form(cat, svc["pipeline"])
    res = check(cat, svc)
    if not res["ok"]:
        raise ServiceError(400, "service is invalid", {"errors": res["errors"], "warnings": res["warnings"],
                                                       "issues": res["issues"]})
    folder = _folder(body, svc, user)
    return _write(cat, ws, folder, svc, body.get("base_version"), user, res)


def _write(cat, ws, folder, svc, base_version, user, res):
    try:
        cur = ws.get_json(folder + "/service.json")
    except PermissionError:
        raise ServiceError(403, f"no access to {folder}")
    cur_v = int((cur or {}).get("version") or 0)
    if cur and cur.get("schema") != SCHEMA:
        raise ServiceError(409, f"{folder}/service.json is not a modpipe service")
    if base_version is None and cur:
        raise ServiceError(409, f"{folder} already holds a service (version {cur_v}); pass base_version to save a new version",
                           {"current_version": cur_v})
    if base_version is not None and base_version != cur_v:
        raise ServiceError(409, f"the service was saved elsewhere: it is at version {cur_v}, not {base_version}",
                           {"current_version": cur_v})
    v = cur_v + 1
    if v > MAX_VERSIONS:
        raise ServiceError(409, "too many versions")
    now = _now()
    doc = {"schema": SCHEMA, "id": svc["id"], "label": svc["label"].strip(),
           "description": (svc.get("description") or "").strip(), "version": v,
           "owner": (cur or {}).get("owner") or user, "created": (cur or {}).get("created") or now, "updated": now,
           "updated_by": user, "chat_session_id": svc.get("chat_session_id") or (cur or {}).get("chat_session_id"),
           "form": svc["form"], "modules": _pins(cat, svc["pipeline"]), "pipeline": strip_sources(svc["pipeline"])}
    meta = {"modpipe_service": SCHEMA, "id": doc["id"], "label": doc["label"][:100], "version": str(v)}
    try:
        ws.put_json(f"{folder}/versions/v{v:04d}.json", doc, meta)
    except FileExistsError:
        raise ServiceError(409, f"version {v} was saved elsewhere at the same time; reload and save again",
                           {"current_version": v})
    except PermissionError:
        raise ServiceError(403, f"no write access to {folder}")
    ws.put_json(folder + "/service.json", doc, meta, overwrite=True)
    return {"ok": True, "path": folder, "version": v, "service": doc, "warnings": res["warnings"],
            "resources": res.get("resources")}


def restore(cat, ws, body, user):
    """Make an old version current again, as a new version."""
    if not isinstance(body, dict):
        raise ServiceError(400, "body must be {path, version, base_version}")
    folder = _folder({"folder": body.get("path")}, {}, user) if body.get("path") else None
    v = body.get("version")
    if not folder or not isinstance(v, int) or not 1 <= v <= MAX_VERSIONS:
        raise ServiceError(400, "path and version (an integer) are required")
    old = ws.get_json(f"{folder}/versions/v{v:04d}.json")
    if not old or old.get("schema") != SCHEMA:
        raise ServiceError(404, f"{folder} has no version {v}")
    svc = {k: old.get(k) for k in ("id", "label", "description", "chat_session_id", "form", "pipeline")}
    res = check(cat, svc)
    if not res["ok"]:
        raise ServiceError(409, f"version {v} no longer validates (modules changed?)", {"errors": res["errors"]})
    out = _write(cat, ws, folder, svc, body.get("base_version"), user, res)
    out["restored_from"] = v
    return out
