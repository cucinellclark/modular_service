# Plan: "Create a Service" and "My Services"

> **Status (2026-11-29): phases 0, 1 and 2 built** on branch `create-a-service` (ModularService and BV-BRC-Web).
> Phase 0: token verification (`lib/modpipe/auth.py`). Phase 1: `lib/modpipe/services.py`, `POST /api/services`
> (+ `/restore`, `/check`), the builder's service form and Save service. Phase 2 (section 6a): submit/preview of a
> saved version, hide-on-delete, the service form page (`/app/MyService`), `/app/MyServices`, `/app/ServiceRuns`,
> the My Services menu section, and the builder without Run. The pages are not browser-tested yet (the user tests).
> Decisions below were made with the user on 2026-11-19/20.
> The Copilot-side work is specified separately in [COPILOT_SERVICE_BUILDER_HANDOFF.md](COPILOT_SERVICE_BUILDER_HANDOFF.md),
> which is written to be taken into a session in `~/bvbrc-dev/Copilot/Agents`.

Goal: the Modular Pipeline workbench stops being a place where you build *and* run a pipeline. It becomes
**Create a Service**: a chat plus the builder, whose only product is a saved **service**. Each saved service gets
its own form, like any BV-BRC service, listed in a new **My Services** section of Tools & Services. Jobs are
submitted from those forms.

## 1. Decisions

| topic | decision |
|---|---|
| Page | `/app/ModularPipeline` becomes **Create a Service**, under the **AI** section of Tools & Services (next to Chat) |
| Job submission | **Removed from the page.** It builds, checks and saves. To test a service, save it and run its form |
| Layout | **Split view**: Copilot chat on the left, the builder (graph, inspector, JSON) on the right. The page opens on the chat |
| Chat | A normal saved Copilot chat in a **service-builder mode**: a server-side prompt plus **modpipe tools** that read the catalog and edit the draft |
| Edit sync | **One shared draft.** The model's edits apply at once and can be undone. The model is told what the user changed by hand since its last turn |
| Service form | A **default set of exposed inputs**, which the creator can change |
| Menu section | **My Services** in Tools & Services: the user's own services |
| Visibility | **Private for now.** Sharing is wanted but deferred (section 8) |
| Versions | **Every save is a new version.** Jobs record the version they ran. Older versions can be restored |
| Chat link | **Two-way**: the service records its chat session, and the chat's draft records the service. Edit reopens both |
| Runs | **One shared Runs page.** It will probably be merged into the BV-BRC Jobs page later, so nothing else may depend on it |
| Templates | The 17 curated templates are **starting points only**. One becomes a service when someone saves a copy |
| Tool server | The Copilot side is built in a separate session from the handoff document |

## 2. What the user sees

### Create a Service (`/app/CreateService`; `/app/ModularPipeline` redirects)

```
+----------------------+---------------------------------------------------+------------------+
| Chat            [<<] | Protein tree  v3 (unsaved changes)    [JSON] [Save service]          |
|                      +---------------------------------------------------+------------------+
| > I want a service   |                                                   | Service form     |
|   that aligns        |  (proteins)-->[ mafft ]--alignment-->[ fasttree ] | Name, description|
|   proteins and       |                                                   | Inputs           |
|   builds a tree      |                                                   |  proteins        |
|                      |                                                   | Options on form  |
| I added MAFFT and    |                                                   |  [x] strategy    |
| FastTree and exposed |                                                   |  [x] model       |
| two options. ...     |                                                   |  [ ] gamma       |
|                      +---------------------------------------------------+------------------+
| [ask...            ] | Check: 0 errors   ~8 CPU / 16 GB / 1 h                               |
+----------------------+----------------------------------------------------------------------+
```

- **Start**: the chat with a few suggested prompts, plus "Start from a template", "Blank service" and "Open one of
  my services". All three open the same split view.
- **Chat panel** (collapsible): the existing Copilot chat widgets, with the session list limited to
  service-builder chats.
- **Builder**: today's Build view without Run. The right panel shows the **Service form** when nothing is selected
  (it replaces the run setup): name, description, the inputs, and which options appear on the form with their
  labels and defaults. The step inspector gets an "On the form" switch per parameter.
- **Model edits**: the graph updates as the model's tool calls land, each as one undo step, with the changed steps
  highlighted briefly.
- **Save service**: enabled when the check passes. The first save asks for the name and the folder. Later saves
  make a new version.

### My Services (Tools & Services menu)

The header menu is server-rendered, so this section is filled in the browser after sign-in, the way the Workspaces
menu fills "Favorite Folders". It lists the most recently used services (cached in `localStorage`), then the fixed
links **All my services** and **Runs**.

- **All my services** (`/app/MyServices`): cards with name, description, step chain, version and last run.
  Actions: Open, Edit (reopens Create a Service with the service and its chat), Versions, Delete.
- **A service** (`/app/MyService?path=<service folder>`): a generated form with the usual service-page look. It
  has the input pickers, the exposed options and optional steps, the results folder and run name, the live check
  and **Submit**. This is `RunSetup.js` on its own page, reading the service file instead of a template.
- **Runs** (`/app/ServiceRuns`): today's Runs view on its own page. Submit opens it on the new run.

## 3. The service object

A service is a workspace folder: `service.json` (the current version) and `versions/v0001.json ...` (every saved
version, never rewritten).

```json
{
  "schema": "modpipe/service/v1",
  "id": "protein_tree",
  "label": "Quick protein tree",
  "description": "Aligns proteins with MAFFT and builds a tree with FastTree.",
  "version": 3,
  "owner": "user@bvbrc", "created": "...", "updated": "...",
  "chat_session_id": "...",
  "form": {
    "inputs":  [{ "input": "proteins", "label": "Protein sequences", "help": "" }],
    "options": [{ "key": "align.params.strategy", "label": "Alignment strategy", "default": "linsi" }],
    "optional_steps": []
  },
  "modules": { "mafft": { "descriptor": "1.0", "tool": "7.5" } },
  "pipeline": { "schema": "modpipe/pipeline/v1", "...": "inputs without sources, steps, outputs, ui" }
}
```

- `form.options` is the service-level version of the template `expose` list, with a label and default per entry.
  Anything not listed is fixed at the value stored in the pipeline.
- **Default exposed set**: every pipeline input; the template's `expose` list when the service started from a
  template; otherwise the parameters that have no default. The chat proposes additions, and the creator has the
  final say.
- `modules` uses the existing pin-and-warn rule (OPEN_QUESTIONS, 2026-11-03).
- **Location**: a `services` folder, by default `/<user>/home/services/<id>/`.
- **Writes go through the modpipe API** (section 4) so that validation and version numbering happen in one place,
  for both the Save button and the chat's save tool. Reads are plain workspace reads from the browser, so the menu
  and the forms don't need the modpipe API to list services.

## 4. modpipe API changes (this repo)

| change | purpose |
|---|---|
| **Verify tokens** with BV-BRC before use | Prerequisite. The API still trusts the token's `un=` field. Drafts and saves make that unacceptable |
| `POST /api/services` | Save: validate, assign the next version, write `versions/vNNNN.json` and then `service.json`. Takes `base_version` and answers 409 if someone saved in between |
| `POST /api/services/restore` | Make an old version the current one (as a new version) |
| `POST /api/drafts`, `GET /api/drafts/<id>`, `GET /api/drafts?session=<chat session>` | The shared draft: pipeline, form, revision number, check result, chat session, service path once saved |
| `PUT /api/drafts/<id>` | The browser's edits (debounced, with the base revision) |
| `POST /api/drafts/<id>/ops` | Edit operations from the chat's tools. Each call is one revision and returns the check result |
| `POST /api/submit` accepts `service: {path, version}` | The job record keeps the service and version, and `GET /api/jobs` returns them |

The draft keeps a short change log (revision, who, summary). That is how the model learns what the user changed by
hand: reading the draft returns the changes made since the model's last edit.

The draft also carries the two-way chat link without a Copilot database change. The draft stores the chat session
ID and, after a save, the service path; the service stores the chat session ID. Opening an old service-builder chat
looks up its draft by session ID.

## 5. Website changes (BV-BRC-Web, branch `modular-pipeline-ui`)

- `app/CreateService.js`: the split view. Left: the Copilot chat widgets (`CopilotApi`, `ChatSessionContainer`,
  `ChatSessionScrollBar`), as `viewer/Copilot.js` composes them, sending the service-builder mode and the draft ID.
  Right: `GraphEditor` (embedded) with a new `ServiceFormPanel` in place of `RunSetup`.
- Draft sync: the page saves edits to the draft where it calls the live check today, and reloads the draft when the
  chat stream reports a finished modpipe tool call. A reload is applied to `PipelineModel` as one undo step.
- `app/MyService.js` (generated form, reusing `RunSetup`, `SourceEditor`, `ParamEditor`), `app/MyServices.js`,
  `app/ServiceRuns.js` (wraps `RunsView`).
- Header: "Create a Service" under AI; the My Services section; the Prototype entry goes away.
- Removed from the workbench: Run, run setup, the Runs tab, the Pipelines tab (its template cards move to the start
  screen). Pipelines saved earlier in `/<user>/home/pipeline` open as drafts ("Open saved pipeline").

## 6. Build order

| phase | content | needs the Copilot work? |
|---|---|---|
| 0 | Token verification in the modpipe API. Run the modpipe UI tests on the merged `alpha` code | no |
| 1 | Service schema, `POST /api/services`, versions. Create a Service without chat: builder, Service form panel, Save | no |
| 2 | Generated service form, My Services page and menu section, Runs page, submit with service and version | no |
| 3 | Drafts API and edit operations, tested with a scripted client | no |
| 4 | Copilot: service-builder mode and modpipe tools (handoff document) | yes |
| 5 | Split view: chat embedded, draft sync, undo for model edits, Edit reopening service and chat | yes |
| 6 | Version list and restore in the UI | no |

Phases 1–2 give a usable feature with no chat, and phase 3 fixes the contract the Copilot session builds against.

## 6a. Phase 2 in detail (planned 2026-11-29)

Goal: a saved service runs from its own form, and the user's services are in the Tools & Services menu.

### API (ModularService)

| change | detail |
|---|---|
| `POST /api/submit` with `service` | Body `{service: {path, version}, inputs: {<input>: source}, options: {<step>.params.<id>: value}, disabled: [<step>], output_path, output_file}`. The server reads `versions/vNNNN.json` **as the user** (immutable, so the run is exactly that version), then fills in only what the form allows: sources for the form's inputs, values for `form.options` keys, `disabled` only among `form.optional_steps`. Anything else is a 400. Then the usual check and submission |
| `POST /api/services/preview` | The same body without the results fields. Returns the check of the merged pipeline (errors per input or option, jobs, resources) for the form's live check |
| Job records | `service: {path, version, label}` on the job; `GET /api/jobs` returns it |
| `POST /api/services/delete` `{path}` | **Hides** the service (decided 2026-11-29): writes a marker `deleted.json` `{deleted, by}` into the folder and keeps every version. Listings skip marked folders; `submit`, `preview` and `save` refuse a hidden service (409). There is no restore in the UI: deleting `deleted.json` in the workspace browser brings it back. Refuses folders without a `service.json` |
| Tests | Merge rules (an option not on the form, a step that isn't optional, an unknown input), version pinning, preview, delete, against the in-memory workspace |

### Website (BV-BRC-Web, branch `create-a-service`)

| piece | detail |
|---|---|
| `modpipe/Api.js` | The `api()` helper and the API URL, moved out of `ModularPipeline.js` so every page shares them |
| `modpipe/ServiceStore.js` | Lists services with two workspace calls: `ls` of the services folder, then one `ls` of all the service folders, which returns `service.json` with its metadata (label, version). It also keeps recently opened services in `localStorage` for the menu, and handles delete through the API |
| `app/MyService.js` (`/app/MyService?path=`) | The generated form: title, description, version; one data editor per input, using the form's label and help (`SourceEditor`); the form's options with their labels and defaults (`ParamEditor`); switches for the optional steps; results folder and run name; the live check (`/api/services/preview`); Submit, which opens the Runs page on the new run. A note appears if a newer version exists. Links: Edit, Runs |
| `app/MyServices.js` (`/app/MyServices`) | Cards: name, description, step chain, version, last run (from `/api/jobs`). Open, Edit (`/app/ModularPipeline?service=<path>`), Delete (hides it, after a confirmation). Hidden services are never shown |
| `app/ServiceRuns.js` (`/app/ServiceRuns`) | `RunsView` on its own page, showing each run's service and version. "Open in Build" becomes "Open the service" for service runs |
| Header menu | A **My Services** section in Tools & Services, shown when signed in: up to 5 recent services, then *All my services*, *Runs*, *Build a service*. It is filled on sign-in like Favorite Folders, and again when a service is saved or deleted (topic `/modpipe/services/changed`). Mobile menu as well |
| Workbench | Remove Run, the run setup and the Runs tab. The inspector's no-selection panel is the service form. `?service=<path>` opens a service. The Pipelines tab stays as the start view (it moves into the Create a Service start screen in phase 5) |

### Order
1. API: submit with service, preview, job records, delete, tests.
2. `Api.js` and `ServiceStore.js`; the form page. The first point where a service can run end to end.
3. The Runs page, then the All my services page.
4. The header menu section.
5. Workbench cleanup.

### Decided (2026-11-29)
- **Menu**: My Services replaces the "Prototype" section; the builder link moves into it as "Build a service". It
  lists the **5 most recent** services (opened or saved in this browser, else the newest saved), then *All my
  services*, *Runs*, *Build a service*.
- **Delete hides** a service and keeps all its versions; no restore in the UI (remove `deleted.json` by hand). A
  hidden service's form page says it was deleted and can't submit. Past runs keep their results and records.
- **Run is removed** from the builder: templates are run by saving them as a service first.

## 7. Open points

1. **Network path.** The Copilot's tool server must reach the modpipe API (today `ash:12003`, or through dev-5).
2. **Overlap with Copilot workflows.** Copilot plans already submit service-level workflows to GoWe. These stay
   separate for now. Later the regular chat could run a user's saved services as tools.
3. **Runs page lifetime.** Job records carry service path, version and label so that the BV-BRC Jobs page can take
   over. Until the apps are registered with the app service, GoWe runs don't appear there.
4. **Old runs.** Runs submitted from the workbench before this change have no service. The Runs page shows them
   with the pipeline name.
5. **Menu size.** The menu lists a handful of recent services; the rest are on the All my services page.

## 8. Later: sharing (deferred 2026-11-20)

Not part of this plan's phases. The intent is that a service can be shared with other users, and that My Services
also lists services shared with the user. Notes for when it is picked up:

- BV-BRC permissions appear to apply to top-level workspaces, not to a folder inside `home` (unconfirmed). If so, one
  service in `/<user>/home/services` can't be shared on its own.
- One option: a service is shared by saving it into a `services` folder of a shared workspace, and "shared with me"
  scans the workspaces shared with the user for that folder. Another: a share registry in the modpipe API.
- Editing a shared service: with write permission a save makes the next version in place; read-only users get
  "Save a copy" into their own folder.
- Nothing in phases 0-6 should assume a service's folder is under the signed-in user's home, so that sharing can be
  added without changing the service format.
