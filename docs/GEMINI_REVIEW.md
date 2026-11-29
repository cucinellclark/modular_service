# Gemini Code & Architecture Review (2026-11-29)

Independent review of the `ModularService` (`modpipe`) codebase (commit `9f8d4e5` + working tree).

**Summary:** The overall architecture, type system, module quoting discipline (all 53 modules), documentation, and unit test suite (`114 tests`, all passing via `python3 -m unittest discover -s tests/unit`) are solid. The findings below are concrete security gaps, functional bugs, and operational/architectural quirks to address.

---

## 1. Security Issues

### 1.1 Unverified tokens in the HTTP API (`lib/modpipe/api.py:421-428`)
`_auth()` only extracts `un=<user>` via regex from the `Authorization` header without verifying the token against BV-BRC. While [OPEN_QUESTIONS.md](OPEN_QUESTIONS.md) already lists token verification as a prerequisite, the impact is wider than noted:
- Any caller who can reach the API can send `Authorization: un=<victim>` to list that user's jobs (leaking local `jobs.json` metadata even in GoWe mode) and read full Slurm logs via `GET /api/jobs/<id>/log`.
- In Slurm mode, a forged token can submit arbitrary Slurm jobs up to the 32 CPU / 256 GB / 48 h caps (and inputs that don't require private workspace credentials—e.g. `srr_ids`, `fasta_data`, `database_file`, public `genome_ids`, or `fixture`—may execute compute before workspace upload fails).

**Recommendation:** Verify tokens (signature/public key or BV-BRC auth endpoint with short TTL caching) before accepting any authenticated route.

### 1.2 Auth tokens can be stranded on disk in Slurm mode (`lib/modpipe/api.py:306-316`, `tests/app/run_app.sbatch:43-45`)
`submit()` writes the raw BV-BRC token to `~/.modpipe-ui/jobs/<jid>/token` (mode `0600`) and relies on line 45 of `run_app.sbatch` to remove it after the container finishes.
- If `sbatch` fails (`api.py:315-316`), `tfile` and `jdir` are never deleted (unlike GoWe mode at `api.py:290`).
- If Slurm cancels, times out, or OOM-kills (`SIGKILL`) the job, `rm -f "$MODPIPE_TOKEN_FILE"` never runs and the token persists on disk indefinitely.

**Recommendation:** Clean up `jdir` on `sbatch` failure, and delete `$MODPIPE_TOKEN_FILE` immediately after loading it into `SINGULARITYENV_*` (before `singularity exec`) plus via a shell `trap` in `run_app.sbatch`.

### 1.3 Gaps in `lint_shell_safety` (`lib/modpipe/template.py:246-305`)
- **Patterned string parameters are skipped (`template.py:287-289`):** `lint_shell_safety` only substitutes `HOSTILE` when `not spec.get("pattern")`. Several modules have patterns that permit spaces, quotes, parentheses, globs, or braces (`multiqc.title`, `raxml_ng.model`, `iqtree2.model`, `genome_annotation.scientific_name`). All 53 current modules do pipe those through `| q`, so none are currently vulnerable, but the linter will not catch a missing `| q` on any patterned string parameter (including permissive ones like `pattern: ".*"`).
- **`_intact()` only checks `seen == 0` (`template.py:252-258`):** If a command quotes one untrusted value properly (`seen >= 1`) and mishandles another whose quotes happen to balance or were stripped, `_intact()` still returns `True`.

**Recommendation:** Inject `HOSTILE` (or a per-occurrence unique sentinel) into *all* string parameters regardless of `pattern` (unless the linter verifies the pattern is strictly shell-safe, e.g. `[A-Za-z0-9_.,:-]+`), and assert that every injected occurrence survives intact in `shlex.split()`.

### 1.4 Negative `Content-Length` bypasses the 5 MB request cap (`lib/modpipe/api.py:430-437`)
`n = int(self.headers.get("Content-Length") or 0)` does not guard against negative or non-integer values. `Content-Length: -1` passes `n > 5_000_000` and causes `self.rfile.read(-1)` to read until EOF; non-integers raise `ValueError` (HTTP 500).

**Recommendation:** Parse in a `try/except ValueError` and reject `n < 0` with HTTP 400.

---

## 2. Functional Bugs

### 2.1 Curated template `sars2_consensus.json` fails `modpipe compile` for GoWe (`lib/modpipe/compile.py:176-180`, `lib/modpipe/step.py:172-173`)
Compiling `pipelines/sars2_consensus.json` fails with:
> `steps.summary.in.reports: items of different types ['report.json', 'report.text']; ModularStep takes one type per list port (split the step, or convert first)`

Because `ModularStep` collapses all items fed to a `cardinality: many` port into one `$inputs.<port>` with a single concrete type, **`multiqc` cannot combine heterogeneous report subtypes in GoWe mode** (it works in single-job `App-ModularPipeline`, but fails in GoWe).

**Recommendation:** Allow `step.py` to emit separate `$inputs.<port>_<i>` entries (one per distinct type, passed as a list to `steps.<sid>.in.<port>`) when a `cardinality: many` port receives multiple concrete subtypes that all satisfy `port["type"]`, and relax the matching check in `compile.py:177-180`.

### 2.2 Service modules reject singular `wsid` inputs produced by the UI (`lib/modpipe/compile.py:158` vs. `lib/modpipe/api.py:93`)
For non-collection workspace inputs, `api.py:93` (`source_options`) returns `{"kind": "wsid", ...}` (singular). However, `compile.py:158` checks only plural `wsids`:
```python
files = srcd.get("wsids") if set(srcd) == {"wsids"} else None
```
Any single workspace file selected in the UI for `genome_annotation` (or any future service module) fails GoWe compilation. (`tests/unit/test_service_modules.py:36` only tested `wsids`, missing this.)

**Recommendation:** Accept `{"wsid": "..."}` as well as one-element `{"wsids": ["..."]}`.

### 2.3 Silent filename collisions when staging workspace inputs
- **`lib/modpipe/materialize.py:84-95` (`_localize`):** Downloads workspace files to `os.path.join(dest_dir, _safe(os.path.basename(path)))` and skips if `os.path.exists(dest)`. If two samples in a collection (or two `wsids`) have the same filename in different workspace folders (e.g. `/u/s1/R1.fq.gz` and `/u/s2/R1.fq.gz`), the second silently reuses the first sample's file.
- **`lib/ModularPipeline/AppCommon.pm:221-224` (`stage_inputs`):** Downloads all `wsid`/`wsids` into the same `$dir`, overwriting duplicate basenames—even though the comment at `AppCommon.pm:169-170` warns about this and `AppCommon.pm:232` fixed it for `parts` using `"$dir/$i"`.

**Recommendation:** Stage each workspace path into a per-item subdirectory (or hash-prefixed subdirectory derived from the full workspace path) in both `materialize.py` and `AppCommon.pm`.

### 2.4 Auto-decompression edge cases and unchecked prelude failure (`lib/modpipe/materialize.py:290-306`, `321-330`)
- Line 295 strips the suffix with `os.path.basename(path)[:-3]`. For `.bgz` files (which `_compression()` at line 58 recognizes as `"gzip"`), this produces `.b`; for a file without a `.gz` extension tagged `compression: gzip`, it chops 3 characters off the basename.
- Line 321 sets `set -uo pipefail` (intentionally omitting `-e` so `rc=$?` can capture `cmd.sh`'s exit code), which means any failure in `{prelude}` (`gzip -dc ... > ...` on line 330) is **silently ignored**, and `cmd.sh` runs on an empty or truncated file.

**Recommendation:** Strip `.gz`/`.bgz` cleanly (or append `.uncompressed` if neither matches), and guard each prelude line with `|| exit 1` (or enable `set -e` before `{prelude}` and `set +e` before `cmd.sh`).

### 2.5 Crash on pipelines with no declared outputs (`lib/modpipe/run.py:148`)
`Validator.validate` treats an empty `outputs` object as a warning (`pipeline.py:376-377`), not an error, yet `run.py:148` writes `outputs/manifest.json` without creating `out_dir` outside the output loop, raising `FileNotFoundError`.

**Recommendation:** Call `os.makedirs(out_dir, exist_ok=True)` before the loop in `_record()`.

### 2.6 Sub-1 GB memory allocation truncates to `0G` (`lib/ModularPipeline/AppCommon.pm:325`)
`if ($mem =~ /^(\d+)M$/i) { $mem = int($1 / 1024) . "G"; }` turns allocations under 1024 MB (e.g. `512M`) into `0G`, which causes Snakemake (`--resources mem_mb=0`) to refuse to schedule jobs whose rules request `mem_mb=1024`.

**Recommendation:** Pass `M` through directly (since `parse_memory_gb` already accepts `M`) or clamp with a minimum of `1G`.

### 2.7 Unchecked synthetic step-ID collisions and unused inputs in `compile.py` (`lib/modpipe/compile.py:123, 163-174`)
- Helper step IDs `{s}_indexed` and `{sid}_{port}_file` are not checked against existing step IDs in `steps` and will silently overwrite a user step with the same name.
- When a service module consumes `$inputs.<name>`, `compile.py` adds `{name}__file` to `wf_inputs` and `job` without removing `{name}` when nothing else references it.

### 2.8 No lint check for input/parameter/reserved-key name collisions (`lib/modpipe/registry.py:140-179`)
`ModularStep` (`step.py`) and `cwl.py` place module inputs, module parameters, and `RESERVED` (`module`, `output_path`, `output_file`, `input_types`) in a single flat namespace, but `ModuleRegistry.lint()` only checks duplicates within inputs and within outputs separately. None of the 53 current modules collide, so adding a lint error now will prevent future breakage.

---

## 3. Architectural Quirks & Operational Issues

### 3.1 Unimplemented schema features accepted by lint/validate
`adapter:` and non-container `environment:` are documented in `docs/` and validated by `registry.py:126-137`, but neither is implemented in execution. A module defining `adapter:` instead of `command:` passes `lint` and `validate`, then crashes with `KeyError: 'command'` at `materialize.py:244`. Either implement them or reject them clearly at lint/validation time until implemented.

### 3.2 Prototype API invokes a test sbatch script (`lib/modpipe/api.py:313`)
`modpipe serve --backend slurm` submits `tests/app/run_app.sbatch` directly (which hardcodes `#SBATCH --account=cli` and `#SBATCH --partition=compute`). If Slurm mode stays supported alongside GoWe, move the launcher under `deploy/`.

### 3.3 `release.sh` calls `pytest`, which isn't the repo's test runner (`deploy/gowe/release.sh:66`)
`Makefile:65` and `README.md:127` use stdlib `python3 -m unittest discover -s tests/unit`, and `pytest` is not installed in the host Python environment—so `deploy/gowe/release.sh` fails at step 1 unless `--skip-tests` is passed. Also consider using `mktemp` instead of `/tmp/modpipe-release-tests.$$`.

### 3.4 `GET /api/jobs` scales poorly with job history (`lib/modpipe/api.py:360-375`)
All users' jobs are appended forever to one `~/.modpipe-ui/jobs.json`. Every `GET /api/jobs` issues a synchronous serial GoWe HTTP request (20 s timeout each) for *every* historical job (including terminal `COMPLETED`/`FAILED`/`CANCELLED` jobs), or re-reads the entire `slurm.out` for every completed Slurm job. Cache terminal job states and/or paginate.

### 3.5 `wait-genome` indexing check edge cases (`lib/modpipe/gowe_helper.py:119-129`)
`genome_indexed()` compares total `genome_feature` rows (which include contigs, rRNAs, tRNAs, etc.) against `patric_cds`—meaning it can pass slightly early before all CDS records are indexed—and `max(want, 1)` will wait for the full 2-hour timeout on a small contig/plasmid with 0 features. Filtering `genome_feature` by `eq(feature_type,CDS)` (when `want > 0`) and returning immediately when `want == 0` avoids both issues.

### 3.6 Hardcoded dev/personal defaults
- `lib/modpipe/cwl.py:32`: `MODPIPE_NS = "https://github.com/cucinellclark/modular_service#"`
- `lib/modpipe/gowe_backend.py:21`, `deploy/gowe/release.sh:43`, `deploy/gowe/worker.sbatch:19`, `deploy/gowe/register_tools.py:27`: `GOWE_DIR` defaults to `~/bvbrc-dev/Copilot/Agents/GoWe`
- `lib/modpipe/compile.py:46`: `MODPIPE_RELEASE_BASE` defaults to `~/GoWeServer/modpipe`
- `tests/unit/test_compat_parity.py:15`: `MODPIPE_WEB_DIR` defaults to `~/bvbrc-dev/Deployment/BV-BRC-Web`

### 3.7 Minor hygiene / drift
- **Untracked `SlurmAppService/` in repo root:** Not in `.gitignore`, which trips `deploy/gowe/release.sh:61` (`git status --porcelain`).
- **Unclosed file handle (`lib/modpipe/cwl.py:38`):** `open(p).read()` emits a `ResourceWarning` during unit tests.
- **Single lint warning (`modules/mash_similar_genomes.yaml`):** `tool.id 'mash' not in reference/tools/index.json`.
- **Count drift in docs:** `README.md:26` and `deploy/gowe/release.sh:2` say "51 modules / 17 templates", while the repo now has 53 modules and 18 templates.
- **Minor `cwl.py` / `gowe_backend.py` nits:** `cwl.py:58` uses `.startswith()` instead of `ts.is_a()` for `db_type` matching in `_param_doc`; `cwl.py:44` coerces enum values to strings in `tool_for` (unlike `service_tool_for` at line 163); `gowe_backend.py:154` uses hardcoded fallback sort index `99` instead of `len(order)`.
