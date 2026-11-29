# Handoff: Copilot "service builder" mode and modpipe tools

> Written 2026-11-20 for a work session in `~/bvbrc-dev/Copilot/Agents`. It is self-contained: you don't need the
> ModularService repo open to plan the work, only to test against its API. Nothing here is built yet, on either
> side. The whole feature is described in `~/bvbrc-dev/ModularService/docs/CREATE_A_SERVICE_PLAN.md`.

## 1. What is being asked

BV-BRC is getting a **Create a Service** page. A user describes an analysis in a chat, and the Copilot assembles it
from tool-level modules (fastp, SPAdes, MAFFT, FastTree, ... about 50 today) into a **service**: a pipeline plus a
form definition. The page shows the chat on the left and a graph editor on the right, both working on the same
**draft**. The user saves the draft as a service and later runs it from a generated form. The chat never runs jobs.

The Copilot needs two things:

1. **A service-builder mode.** A chat request from that page carries a mode key. The server, not the browser,
   chooses the system prompt and the tools for that mode.
2. **modpipe tools** that read the module catalog and edit the draft through the modpipe API.

The chat is otherwise an ordinary saved Copilot chat: same streaming, same session storage, same widgets.

## 2. Background you need

- **ModularService** (`~/bvbrc-dev/ModularService`, github `cucinellclark/modular_service`) is a catalog of typed
  tool modules and an engine that validates pipelines of them and runs them through GoWe (one job per step).
- A **pipeline** is JSON: `inputs` (typed, e.g. `sequences.protein`, `reads.paired`), `steps` (each a `module`
  with `in` wiring such as `"alignment": "align.alignment"` or `"sequences": "$inputs.proteins"`, and `params`),
  and `outputs`. Types decide what may connect to what. The engine inserts converters where it can.
- The **modpipe API** (`bin/modpipe serve`, `lib/modpipe/api.py`) is a small HTTP service. On the dev setup it
  listens on `ash:12003` (`bin/modpipe serve --host 0.0.0.0 --port 12003`; moved from 12005 on 2026-11-29,
  because 12005 on ash is occupied by something else that answers with a BV-BRC website page). Requests carry the
  user's BV-BRC token in `Authorization`. The Copilot work still runs its own instance on a spare port (section 9).
- This is **not** the Copilot's existing workflow planning (the planning agent's `create_plan`, GoWe submission
  from plan steps), which chains whole BV-BRC services. The two stay separate for now.

## 3. The contract with the modpipe API

Exists today:

| call | returns |
|---|---|
| `GET /api/catalog` | every module (id, label, description, category, inputs, outputs, params with types and defaults), the type tree, the converters, and a catalog `version` hash |
| `GET /api/templates`, `GET /api/templates/<name>` | the curated starting pipelines |
| `POST /api/validate` | errors and warnings located by step and port, the pipeline with converters inserted, a resource estimate |

Will be added on the ModularService side (plan phases 0, 1 and 3) before the tools can be finished:

| call | purpose |
|---|---|
| `GET /api/drafts/<id>` | the draft: `pipeline`, `form`, `rev`, the current check result, and `changes`: what the **user** changed by hand since the assistant's last edit |
| `POST /api/drafts/<id>/ops` | apply a list of edit operations as one revision. Body `{base_rev, ops, actor: "assistant"}`. Returns the new `rev` and the check result. 409 if `base_rev` is stale |
| `POST /api/services` | save the draft as a service version in the user's workspace. Returns the path and version |

Edit operations (final names are settled in phase 3; plan for this set): `add_step`, `remove_step`, `rename_step`,
`set_param`, `connect`, `disconnect`, `add_input`, `remove_input`, `set_output`, `remove_output`, `set_meta` (name,
description), `set_form` (which inputs and parameters the service form shows, with labels and defaults),
`load_template`.

Rules the API enforces, so the tools don't have to: only catalog modules, type-checked connections, pattern-checked
parameter values, and the user's token owning the draft.

## 4. The tools

Names are suggestions. Keep the `modpipe_` prefix: the website watches for finished tool calls with that prefix to
know when to reload the draft (section 6).

| tool | what it does | notes |
|---|---|---|
| `modpipe_search_modules` | find modules by text, category, or by a type they consume or produce | Return compact rows. The whole catalog is too large to hand over on every call |
| `modpipe_describe_modules` | full ports and parameters for the named modules | |
| `modpipe_next_modules` | modules that can consume a given step output | The catalog has what is needed to compute this |
| `modpipe_list_templates`, `modpipe_get_template` | the curated starting points | |
| `modpipe_get_draft` | the current draft, its check result, and the user's manual changes since the last assistant edit | Call at the start of each turn |
| `modpipe_edit_draft` | apply edit operations | The result includes the check, so the model can fix its own errors in the same turn |
| ~~`modpipe_save_service`~~ | save the draft as a service | **Dropped for the first version (decided 2026-11-20).** The chat never saves; it tells the user to press Save on the page. Reason: section 9, finding 2 |

All of them act as the signed-in user, with the user's token forwarded to the modpipe API. The draft ID comes from
the request context (section 5). The model should not have to carry it, and must not be able to pass another one.

## 5. The mode

- The website sends `mode: "service_builder"` and `mode_context: { draft_id }` with each chat request from the
  Create a Service page. Today the request already accepts a free `system_prompt`; the mode must not rely on that,
  because the browser controls it. (In the current code that field only reaches agents as the page context
  section of their prompt; it never replaces an agent's system prompt.)
- For that mode the server uses the service-builder prompt and offers the modpipe tools. Whether the usual tools
  stay available is your call. Workspace browsing is useful (the user may point at example data), and tools that
  submit jobs should be off.
- The session is tagged with the mode. The page lists only service-builder sessions, and reopening one must come
  back in the same mode. The general chat lists these sessions too, with a mark; clicking one there opens the
  Create a Service page with that chat and its draft (decided 2026-11-20; the mark is built with plan phase 5).
- Prompt content, in outline:
  - the goal is a saved, reusable service, not a one-off run, and the chat cannot run jobs;
  - read the draft first and respect the user's manual edits;
  - look modules up and never name one from memory;
  - make edits through the tool and read the check result;
  - choose a small, sensible set of form options and say which ones;
  - explain what was built in plain terms;
  - tell the user to press Save (the chat has no save tool);
  - decline requests that are not about building a service, and point to the normal Copilot chat.

How this maps onto the Copilot's design (a new agent in `bvbrc-agents`, a tool module in `bvbrc-mcp`, routing in
the API gateway) is for your session to decide. This document only fixes the behaviour at the edges.

## 6. What the website relies on

- The request fields in section 5.
- A stream event for each finished tool call, with the tool name. On a `modpipe_` tool the page reloads the draft
  and shows the change. **Corrected 2026-11-20: this is the `progress` event, not `tool_executed`.**
  `tool_executed` is sent once per agent run, after the whole agent has finished, and names the agent
  (`<agent>_chat`), not the tool. Each tool call is reported as a `progress` step that carries `tool` (the tool
  name) and `step_id`; the same `step_id` is sent again when the call finishes. The page should reload on a
  finished step whose `tool` starts with `modpipe_`. The gateway forwards the `tool` field
  (`PROGRESS_STEP_FIELDS` in `services/orchestratorClient.js`); the exact "finished" field still has to be read
  off a live stream.
- Sessions that can be listed by mode, and a `mode` field on every session in the list (for the mark in the
  general chat list).
- Nothing else. The link between a chat and its service is kept by the modpipe API (the draft records the chat
  session ID), so no Copilot database change is needed for it.

## 7. Open points for your session

1. **Where the tools live** and which agent runs them.
2. **Network path** from the tool process to the modpipe API, and its URL as configuration.
3. **Token forwarding** to the modpipe API. It will verify tokens with BV-BRC (planned, not done yet).
4. **Catalog size.** Decide what goes into the prompt (categories, the type vocabulary) and what is fetched by
   tools. The catalog `version` hash supports caching.
5. **Turn budget.** Building a five-step pipeline takes several lookups and edits. Check the loop limits and
   timeouts for this mode.
6. **Testing before the drafts API exists.** `GET /api/catalog`, the templates and `POST /api/validate` work today,
   so the read tools and a validate-only loop can be built first. Start the API with `bin/modpipe serve --port
   <port>` from the ModularService checkout (see its `docs/UI.md`).

## 8. Acceptance checks

- "Build a service that trims paired reads, assembles them and reports assembly quality" yields a draft that
  passes the check, uses only catalog modules, and exposes a few sensible options.
- After the user deletes a step by hand, the next turn acknowledges it and does not put the step back.
- A request the catalog can't satisfy gets a plain "there is no module for that", not an invented one.
- "Run it" is declined with a pointer to saving and using the service's form.
- A forged or missing token gets no draft access.

## 9. Review from the Copilot session (2026-11-20)

Reviewed against the code in `~/bvbrc-dev/Copilot/Agents`. Nothing is built or branched yet.

### Findings

1. **Reload signal.** Section 6 named the wrong event. Corrected there: use `progress` steps, not `tool_executed`.
2. **Save tool.** "Only on the user's explicit request" leaves the approval to the model. The Copilot removed that
   pattern: side effects go through the execution-mode gate and a Yes / No question. Either the save tool is
   dropped for the first version (the page has a Save button, and the first save asks for a name and folder
   anyway), or it sits behind the Yes / No card. `modpipe_edit_draft` needs no gate: its edits are visible on the
   page at once and can be undone.
3. **Tool set.** Today every agent gets all 32 tool schemas. The builder needs a restricted set (the modpipe
   tools, workspace reading, `ask_clarification`) with no job, group or plan tools, and its calls must not hand
   the turn to the service agent. The other six agents should not get the modpipe schemas, so that the feature
   does nothing until a request carries the mode. This needs a per-agent tool subset enforced in `execute_tool`,
   which does not exist yet.
4. **Nothing to test against yet.** The modpipe API is not running (section 2). The drafts API, the edit
   operations and token verification (plan phases 0 and 3) are not built, and the operation names are not final.
5. **Token.** The modpipe API still trusts the token as given. Until phase 0 is done, a Copilot that forwards
   tokens to it is only acceptable on the dev setup.

### Proposed mapping onto the Copilot

| piece | proposal |
|---|---|
| Agent | A seventh agent, `service_builder`, in `bvbrc-agents`, on the shared loop |
| Mode | The gateway stores `mode` on the chat session when it is created. Later turns read it from MongoDB (as with the execution mode), so a reopened chat stays in its mode and a request cannot switch it. The gateway pins the agent, so the router is skipped |
| Tools | `bvbrc_mcp/tools/modpipe.py` in the `bvbrc-mcp` package. Not offered to external MCP clients, because the draft ID exists only in a chat request |
| Draft ID | From `mode_context` into the agent's config. Never a tool argument |
| API address | `modpipe_url`, a server setting like `gowe_url`. Never taken from the request, because the user's token is sent there. Unset means the tools answer "not configured" |
| Session list | `get-all-sessions` takes a mode filter |
| Catalog | A short digest in the prompt (categories, the type vocabulary). Modules come from the tools, as compact rows. Cached by the catalog `version` |
| Turn budget | A five-step build is about 8 to 10 model calls. That may come close to the 300 s limit per agent run. Measure before raising the limit |
| Bookkeeping | Labels for the new tools in `shared/progress.py`, result size limits, the tool-count test, AGENTS.md |

### Decisions (Clark, 2026-11-20)

| topic | decision |
|---|---|
| Save tool | **None in the first version.** The chat tells the user to press Save on the page |
| Build order | **Build now.** The mode, the agent and the read tools are built against the real catalog, templates and validate calls. `modpipe_get_draft` and `modpipe_edit_draft` are built against a small fake drafts server written to the contract in section 3, and adjusted when phase 3 lands |
| Branches | A **`service-builder` branch** in `bvbrc-agents`, `bvbrc-mcp`, `BV-BRC-Copilot-API` and the top-level Agents repo, checked out as **separate worktrees** under `~/bvbrc-dev/Copilot/service-builder/`. The dev checkouts stay on their branches. Merged later, after more testing |
| Website | **Backend only.** This work stops at the gateway and is tested with direct requests. The chat widgets send `mode` / `mode_context` in plan phase 5 |
| General chat list | Service-builder chats are **shown with a mark**. Clicking one opens the **Create a Service page** with that chat and its draft. The mark is built with phase 5; this work only makes the session list return each chat's `mode`. Until then such chats appear unmarked, and they exist only on test setups |
| Off-topic requests | **Declined**, with a pointer to the normal Copilot chat. The builder has the modpipe tools, workspace reading and the questions card, and nothing else |
| Test services | The Copilot session starts its own modpipe API, orchestrator and gateway from the worktrees on spare ports, with a separate Redis db and MongoDB database, and reports the ports and how to stop them. The dev and public services are not touched |
| Token | **Build now, gap recorded.** The tools forward the user's token to the configured `modpipe_url`. **Merging to alpha or production waits for token verification in the modpipe API (plan phase 0)** |

### Still to settle while building

- Which field of a `progress` step marks a tool call as finished (read off a live stream), for section 6.
- Whether a five-step build fits the 300 s limit per agent run on the current model.
- The final edit-operation names (phase 3).
- What the modpipe API should check besides the token owning the draft. Proposal: the tools also send the chat
  session ID, and the API refuses a draft that belongs to another chat session.
