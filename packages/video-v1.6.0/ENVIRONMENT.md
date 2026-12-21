# Runtime environment contract

This contract applies to the maintained `video-v1.6.0` source tree; read its
`VERSION` for the actual package version. The indexed 1.5.4/1.5.5 experiments
have separate environment contracts. For a first local run, see the repository
[quickstart](https://github.com/starfishwrx/video-editing-automation/blob/main/docs/quickstart.md).

## Python dependencies

Use **uv** only (`uv sync` / `uv add` / `uv run`). Do not use `pip install`
against the system interpreter for this package or its deployment host.

- Package project: `packages/video-v1.6.0/pyproject.toml`
- Host project: the `pyproject.toml` under the configured `JY_PIPE_ROOT`
- Helper: `scripts/uv_sync.ps1` (package)

Python must be **>=3.11,<3.13**, as declared in `pyproject.toml`.

## Shipped audio lookup resources

`jianying-editor/resources/catalogs/` is versioned and included in source ZIPs:
official voice display names/IDs/tags, historical voice aliases, and BGM
IDs/titles/durations/categories. A clean clone needs no manually copied `data/`
directory. Voice and BGM lookup use these package-local files, never an installed
skill's private cache. See that directory's `README.md` for the field whitelist.

Default `env`, `build` and `recover --stage preflight` check required tables
before paid stages. `runtime_catalogs` reports paths and entry counts; missing,
unreadable or invalid tables return `ENV_ERROR` with `RUNTIME_CATALOG_*` reasons.
Existence/version is rechecked after a cached lookup, so repairing or removing a
table takes effect without restarting. An explicit local `bgm.path` does not
require the cloud music index; automatic BGM and ID/title selection do.

These tables contain no signed URLs, audio, credentials or machine paths.
The packaged CloudManager indexes the same BGM table, reuses complete local
audio caches before contacting a service, and resolves a fresh URL by ID on a
cache miss or explicit forced refresh. Private `data/`, `.cache/`, logs, task reports and downloaded media
tools stay outside source packages. TTS login/authentication, service availability,
authorized native backend and fonts remain external prerequisites; successful
offline lookup does not establish cloud-service availability.

## Default native draft production

Set `JY_BACKGROUND_DRAFTS_ONLY=1` to select the compatibility writer. An explicit `headless` request then fails at preflight and at draft writing. Leave the flag unset for normal backend selection.

`draft_backend` / `JY_DRAFT_BACKEND` defaults to `headless`. Install the separately
reviewed Jianying Headless backend with its `production_library` API and keep
`JIANYING_HEADLESS_ROOT` pointing to that installation. `JIANYING_INSTALL_DIR`
selects the locally installed, fingerprint-matched Windows native runtime;
`JY_HEADLESS_FONT` selects a static TTF/OTF. `fonttools==4.60.2` is locked in uv.
`FFMPEG_BIN` and `FFPROBE_BIN`, the skill-local tools, and PATH use the same
discovery for the engine and native backend. The native check makes the chosen
tools visible by command name, verifies that they run, and rejects invalid or
conflicting paths. Run `python -m tools.headless_runtime check` before activation.
The CLI `run.py env` combines base toolchain facts with this same writer check
and returns a nonzero exit code when not ready. Use `env --input manifest.json`
for task-specific backend/font settings, or explicit `env --profile base` for
the base toolchain only. Production checks report missing vision settings and
credential presence but do not authenticate credentials or contact the service.
The backend is a separate licensed dependency and is not redistributed in this
package. Use an authorized backend build providing `headless-production-library/v1`
and its source-pinned entrypoint; an unextended checkout is rejected before paid work.

The native runtime also requires Jianying's default local draft directory and
home index to have been initialized by the application under the same Windows
account that will run the pipeline. On a new machine/account, launch Jianying
and complete first-run setup, then rerun the production `env` check before paid
work. `HEADLESS_HOST_NOT_INITIALIZED` names this specific failure and retains
the native cause. Do not create, copy, or overwrite `root_meta_info.json` by hand.
An independent draft output directory alone does not satisfy this host check;
the pipeline still keeps its drafts outside the home index.

The private `JY_DRAFTS_ROOT` / `JY_PROJECTS_ROOT` library is outside the live
Jianying home index. Creating new drafts does not require closing or controlling
the editor. Old drafts are never overwritten; unsupported input/effects stop
explicitly. `draft_backend=legacy` is an explicit historical recovery option;
there is no automatic writer fallback.

An empty BGM value (`null`, whitespace, empty object or missing field) selects
music automatically using the final duration and script. Explicit path, catalog
ID and exact title remain authoritative. Final music is -28 LUFS with baked
0.4s/0.2s fades by default. A missing/too-short track blocks creation; it cannot
become a silent successful draft. Normal voice confirmation does not ask for a
BGM audition. Choice/title/actual audio hash are retained with the draft and the
normal successful table write fills `BGM名称`.
`LARK_ACTOR=bot|user` selects the already authorized CLI identity for table writes
(default `bot`). Use the same identity verified by a read-only record query;
per-task table/base identifiers take precedence over host defaults.

## Independent review for planned cuts

The queue template sets `JY_VISION_TRANSPORT=qwen` and `JY_QWEN_MODEL=qwen3.8-flash`. Supply `JY_QWEN_BASE_URL` and `JY_QWEN_API_KEY` privately. These settings are required for independent final-cut review. A missing plan or missing review configuration blocks the job. See [cut plans](doubao-jianying-orchestrator/references/edit_plan.md).

## Diagnostic vision client defaults

The exact default model is **GLM-5.3-Flash**, API ID `glm-5.3-flash`.
GLM-5.3 and ChatGLM3 are different models. The implementation sends contact-sheet
image bytes to Volcengine Ark; full video files are not sent by this transport.
See [model and image-call details](https://github.com/starfishwrx/video-editing-automation/blob/main/docs/model-and-vision.md).

| Variable | Default / precedence | Purpose |
| --- | --- | --- |
| `JY_SELECTION_MODE` | `ai_editor`; manifest `selection_mode` wins | `ai_editor`, `rule_then_ai` (rule recall plus pixel-reviewed gaps), or explicit `legacy` |
| `JY_CONCURRENCY_POLICY_FILE` | Explicit JSON is authoritative | One host/account policy for every entry; see `examples/concurrency-policy.json` |
| `JY_VISION_TRANSPORT` | `volc_glm` | GLM direct HTTP: `volc_glm` / `glm` / `volc`; Qwen direct HTTP: `qwen` / `qwen_compatible`. Removed and unknown values are rejected |
| `JY_VISION_MODEL` | `glm-5.3-flash` | Exact Ark model ID; the Qwen transport uses `JY_QWEN_MODEL` instead |
| `ARK_API_KEY` | Required for direct calls | First credential source; process environment only |
| `JY_VOLC_API_KEY` | Used only if `ARK_API_KEY` is empty | Alternative Ark credential; process environment only |
| `JY_VOLC_BASE_URL` | `https://ark.cn-beijing.volces.com/api/plan/v3` | Base URL; code appends `/chat/completions` |
| `JY_QWEN_BASE_URL`, `JY_QWEN_MODEL`, `JY_QWEN_API_KEY` | No default | Explicit Qwen-compatible endpoint, model, and process-only credential |
| `JY_AI_EDITOR_QWEN` | Unset | Set to `1` to route AI editor planning and review to `JY_VISION_TEXT_BASE_URL`, `JY_VISION_TEXT_MODEL`, and `JY_VISION_TEXT_API_KEY` while retaining the selected material-analysis transport |
| `JY_VISION_TEXT_DISABLE` | Unset | Set to `1` to keep high-resolution text reads on the selected material-analysis transport |
| `JY_REUSE_VISION_TRANSPORT`, `JY_REUSE_VISION_MODEL` | Unset | Explicit prior observation identity for compatible Qwen runs; reused observations retain their original provenance |
| `JY_VISION_BATCH_WORKERS` | `20` for direct Ark | Per-task API workers for material understanding and final QC |
| `JY_VISION_SLOTS` | `20` by default | Cross-process vision slots; AI editor also shares these slots |
| `JY_VISION_TEXT_WORKERS` | Same as batch workers; capped by batch workers | Concurrent text-review requests; both independent reads remain required |
| `JY_VISION_PREP_WORKERS` | `2` | Per-process media preparation workers; independent of API workers |
| `JY_VISION_PREP_SLOTS` | `2` | Shared cross-process slots for visual frame preparation, sheets and QC media work |
| `JY_SOURCE_PREP_SLOTS` | `8` | Host-wide concurrent source probes, cuts and representative frames. An explicitly set `prep_slots` also caps cold sources when `source_prep_slots` is omitted. To raise the cold limit above the default, set `source_prep_slots` in the concurrency policy JSON. |
| `JY_VISION_PREP_TIMEOUT` | `600` seconds | Media slot wait; timeout fails without starting an unbounded preparation |
| `JY_VISION_TIMEOUT` | `360` seconds maximum under default policy | Cancellable total HTTP deadline, bounded by remaining stage/task time |
| `JY_AI_EDITOR_TIMEOUT_S` | `JY_VISION_TIMEOUT`, otherwise `360` | Can tighten the policy's request deadline |
| `JY_POST_QC_STAGE_TIMEOUT_S` | `900` seconds | Separate QC stage budget; parent reserves another 30 seconds for cleanup |
| `JY_STAGE_DEADLINE_TS`, `JY_TASK_DEADLINE_TS` | Inherited epoch deadlines | Requests can use only the remaining stage/task budget |
| `JY_VISION_MAX_TOKENS` | `16384` | Initial completion cap; token semantics depend on the actual endpoint |
| `JY_VISION_LENGTH_RETRY_VERIFIED` | off | Set `1` only after this endpoint is verified to support a 16384→32768 length retry |
| `JY_VISION_CACHE_DIR` | Queue `work/.cache`; otherwise persistent user cache | Shared visual observations and completed text verification across tasks |
| `JY_VISION_CACHE_WAIT_TIMEOUT` | `7200` seconds | Wait for another task recognizing the same product; timeout never starts duplicate calls |
| `JY_VISION_RECHECK` | `reuse` | `reuse`, `vision` or `off`; explicit recheck policy |

Thinking request fields are fixed by the direct adapters: GLM sends
`reasoning_effort=low`, and Qwen sends `enable_thinking=false`. There is no
separate environment switch for thinking mode.

For `rule_then_ai`, the optional manifest field `ai_refill_max_sentences` limits
automatic gap review (`0` or omitted means unlimited); explicit refill indices
are not truncated. When capped, functional claims are reviewed before general
display and promotion sentences. Unreviewed or partially supported claims remain preview-only.
The optional `max_absorb_demo_speed` still constrains ordinary AI-selected windows.
A reviewed hygiene absorption experiment may accelerate every stage without a preset speed ceiling.
It requires the same demonstration to show pouring, absorption, then tissue contact, lift and
a readable result. Both writers bind this permission to the confirmed source and target windows.
The native backend must support the per-cut `authorized_experiment_phase_speedup` plan field for
rates above 8x. Independent QC checks the actual cut speed, output frames and stage sequence.

New queue tasks MUST freeze `source_reuse_policy=strict-v1`: `max_source_reuse`
limits uses of the same source in one output video, with a queue default of 2
when omitted. A task MAY explicitly override this default with any positive
integer, including a value greater than 2. A validated continuous group MUST
count once for each source it actually uses; preview-only missing-footage
placeholders do not consume source uses. Once strict-v1 applies, actual uses
MUST respect the frozen effective limit; when no eligible alternative exists,
the task MUST be blocked rather than silently exceed it. Legacy frozen runs
MUST retain their previous recovery behavior. This is output-footage reuse,
not the reuse of cached visual observations or a model-call budget.

New queue tasks forward `shot_notes` or the configured remark field, defaulting
to `shot_notes_index_basis=original_sentence`; the task MAY explicitly select
the existing `original_sentence`, `segment` or `split` basis. Natural-sentence
numbering MUST map to verified spoken segments; fragment notes use the text.
The original notes and chosen basis MUST be frozen on retry. Unversioned raw
manifests MUST retain split-segment numbering, while explicitly supplied
segments keep their existing contract. Ambiguous sentence/audio mappings MUST
be blocked instead of moved; individual unmatched notes retain their reported
unmatched status. Free-text notes MUST NOT become hard visual requirements.
Detailed scope and keyword definitions are in the
[AI-editor contract](docs/AI_EDITOR.md#新队列与ai编辑的规则边界) and
[requirement levels](doubao-jianying-orchestrator/references/requirement_levels.md).
An explicitly enabled `retain_related_on_unmet_scene` keeps a relevant, already
observed shot in preview when a complete group cannot fit; the scene remains
unresolved and cannot be represented as complete evidence.

Qwen visual and phase caches bind the model and endpoint; phase keys also bind
the described actions. Explicitly reused observations from the older configured
backend retain their original identity and are never relabelled as Qwen results.

Media preparation and API calls run in separate stages: finish all frames and
contact sheets, then start the API pool. Text review and final QC follow the
same preparation/call separation. Completed API results are validated and
checkpointed without waiting for the slowest batch. Text review starts after
the material-understanding stage, so the two pools do not add their limits.
The starting policy is four build tasks, two media workers/slots, twenty API
workers per task and twenty account API slots. Explicit policy values override
child-process environment values; without a policy, legacy environment values
can only tighten the defaults. Never use a slot wait timeout to bypass admission.
Account capacity must be confirmed before calibrating 20→40→80. Per-task capacity
does not establish account capacity. All entry points must use the same policy
file and slot directory; do not edit that policy while its dispatcher is active.

`vision_progress.json` distinguishes `frame_prepare`, `sheet_prepare`, `vision`,
`text_prepare` and text calls, with preparation and completed-request counts.
`shot_candidates.json.vision_analysis` records stage wall times (API stages
include validation/checkpoint I/O). Source-code hashes are not collected at runtime.
Request `.call.json` checkpoints record attempts, typed errors, HTTP status,
request ID, finish reason, usage, elapsed time and slot wait. They contain no
credentials or reasoning text. They track client calls, not provider-side work;
offline tests do not prove a production speedup.

Visual and verified-text observations are shared by product and source window,
not by task ID, script, draft name or shot numbering. The cache key checks the
source path/size/mtime, product identity (including SKU when supplied), model,
analysis rules and sampling/quality protocol. Matching completed observations
skip both image understanding and text reads. Explicitly rejected observations
are also reusable, but stay outside the matching pool. Visual success is saved
independently of OCR completion. Missing/failed text verification triggers only
the two text reads, never another visual call; it cannot certify a usable shot.
The shared media cache precedes scene detection and reuses unchanged per-source
windows, frames and sheets. Candidate 8/16-frame media is shared; purpose-specific
verdicts reuse only identical inputs.

The HTTP adapter is the only retry owner: at most two actual attempts per logical
input, persisted across stage recovery. 429/recoverable 5xx honor Retry-After;
network/empty/invalid JSON may consume the one remaining retry. Refusal, auth,
balance and deterministic parameter errors stop. Only final `message.content`
is validated; thinking/refusal cannot supply an answer. Connection cleanup
completes before releasing the account slot. Cleanup failure stops auto retry.

Concurrent tasks for the same product coordinate through a file lock before
reading and filling the cache. Only the first cold task recognizes the material;
waiting tasks reload its saved results. Different products can still proceed
independently. Matching entries from old per-task `.cache/material_vision.json`
files in the same queue work root are imported without another model call.
`vision_analysis` reports `text_cache_hits`, `rejected_cache_hits` and cache wait
time. Source changes or incompatible observation protocols require fresh results.
Task-specific selection and independent final-cut QC still use each task's inputs.

Generic configuration is read from the **process environment**. There is no
generic `.env` auto-loader. Copy `examples/config.example.ps1` to the ignored
`work/config.local.ps1` and dot-source it in PowerShell; it preserves credentials
already supplied to the process. Keep real media, prompts, responses and caches
private. A local `env` report does not authenticate an Ark credential.

All selection modes (`ai_editor`, `rule_then_ai`, and `legacy`) use only the
GLM or Qwen direct HTTP routes above. Codex CLI, Anthropic, and CCSwitch runtime
calls have been removed. Removed transport names and unknown values fail
explicitly; no service is selected as a silent fallback. High-resolution text
verification and `JY_AI_EDITOR_QWEN` remain supported.

Observation and phase-cache keys keep the fixed historical compatibility field
`profile="volc"`; it is not configurable and is not read from environment or CLI
options. Existing identity-matching observations remain reusable without a
whole-library refresh. Model, endpoint, source and protocol identity checks
still apply. The explicit observation-import command has no profile option.

## Local media and draft paths

- `FFMPEG_BIN` / `FFPROBE_BIN`: optional full executable paths. Otherwise the
  environment finder checks skill `bin/`, Jianying's bundled tools and PATH.
  On Windows, `run.py setup-ffmpeg` can prepare local portable executables.
- `JY_JIANYING_INSTALL_ROOT`: optional installed Jianying path used by the
  environment finder; separate from the source package root.
- `JY_SKILL_ROOT`: package root containing sibling `doubao-jianying-orchestrator`
  and `jianying-editor` directories.
- `JY_DRAFTS_ROOT` / `JY_PROJECTS_ROOT`: draft-library roots used by the engine.
  The deployment worker also uses `JY_DRAFT_ROOT`; set all three to the same
  isolated draft library when preparing a local preview or production launcher.

## Production integrations

The historical JyPoll/JyRun chain is retired. `jy_poll.ps1` and
`run_task.template.ps1` are fail-fast compatibility stubs; they do not read
credentials, create work directories, mount NAS, invoke a worker or send
notifications. The Windows full-pipeline entrypoint is
`scripts/run_pipeline.ps1`, backed by `tools/workflow/scheduled.py`. Each run
processes the configured local `batch_queue.json` through the existing dispatcher:
material understanding, selection, TTS, draft writing, independent visual QC,
Windows checks and eligible delivery. It does not fetch business tasks through
an Agent or revive the old polling chain. Unknown or preview build modes never
become formal delivery automatically.

Use the existing `examples/config.example.ps1` template and its private copy
`work/config.local.ps1`; the default `-ConfigPath` is `config.local.ps1` under
`-WorkRoot`. Configuration reads the existing `JY_WORK_ROOT`, `JY_DRAFT_ROOT` and
other process environment variables. Explicit `-PythonPath`, `-WorkRoot`,
`-DraftRoot` and `-QueuePath` parameters win over configuration. The default
Python executable is the package `.venv/Scripts/python.exe`; deployments should
set it explicitly. Keep credentials in process/local configuration.

```powershell
powershell -NoProfile -File scripts/run_pipeline.ps1 -WorkRoot work -ConfigPath work/config.local.ps1 -DryRun
powershell -NoProfile -File scripts/run_pipeline.ps1 -WorkRoot work -ConfigPath work/config.local.ps1
```

The first command checks/plans the configured queue without running production
stages. The normal run uses a cross-process lock and saves its run record under
`<work-root>/pipeline_runs/` and current state in `<work-root>/pipeline_state.json`. Windows Task Scheduler can invoke this same complete
pipeline; `scripts/install_pipeline_task.ps1` provides explicit registration with
`-TaskName` and `-IntervalMinutes`. Source updates do not register, modify or
start host scheduled tasks and do not replace existing generated scripts.

Captions use the original TTS sentence text and measured final audio durations.
Tempo, edge trimming and loudness processing finish before caption timing is
read. A sentence spanning several video shots gets one continuous subtitle cue.
No ASR service, speech-recognition model, model download or ASR dependency group
is required. Missing or unreadable narration audio remains an explicit error.

`JY_MEETING_OPTIONAL_FIELDS_JSON` optionally maps **existing** Feishu fields to
`voice_tempo`, `modified_reference_links` and `modified_reference_attachments`.
See [the placeholder mapping](examples/meeting_optional_fields.example.json).
Fill each exact field name and field id from the table metadata; no columns are
created. Unconfigured references remain unknown. Invalid supplied mappings or
tempo must be corrected before dispatch. Keep the configured JSON private.

The release has no embedded credentials or host paths. A deployment may set:

| Variable | Purpose |
| --- | --- |
| `JY_PIPE_ROOT` | package code root; fixed by the pipeline launcher |
| `JY_WORK_ROOT` | task work directory |
| `JY_SKILL_ROOT` | editor/package lookup root for standalone CLI |
| `JY_ORCHESTRATOR_ROOT` | worker orchestrator source directory; fixed by the pipeline launcher |
| `JY_DRAFT_ROOT` | local Jianying drafts root |
| `JY_NAS_SHARE` | NAS share used by the distributor |
| `JY_NAS_USER` | NAS account name for opening a new SMB session. An existing Windows session can access the configured UNC delivery folder with both credential fields empty. |
| `NAS_PASSWORD` | Password for a new SMB session, supplied through the process environment. |
| `JY_NAS_DISTRIBUTION_ROOT` | grouped distribution parent root |
| `JY_PRODUCT_IDENTITY_FILE` | Operator-owned JSON map of confirmed single-SKU source directories, with optional record exceptions; not packaged |
| `JY_MATERIAL_INDEX_FILE` | Optional reviewed material-index cache; when set, only approved same-SKU sources may enter the contract |
| `LARK_BASE_TOKEN` | Feishu base token, process environment only |
| `LARK_TABLE_ID` | Feishu table id |

Missing credentials or deployment roots must stop the queue and yield a
bounded failure; do not add fallbacks containing real host values.

`JY_PRODUCT_IDENTITY_FILE` can bind one confirmed single-SKU source directory
for all tasks using it; `records` may override an exception:

```json
{"sources":{"<exact-UNC-from-table>":{"product":"<table-product>","category":"<category>","sku":"<sku>","material_dir":"<exact-UNC-from-table>","human_confirmed":true}},"records":{}}
```

The map stays on the production host. Missing or changed identity prevents
dispatch without writing a business failure to Feishu. Final acceptance uses the
current Windows draft, explicit formal build provenance, independent visual PASS
and complete package/input/runtime checks. A matching directory or file hash is
not a substitute for visual QC. Failed or incomplete checks remain blocked and
preserve their evidence for targeted recovery on the next full-pipeline run.

正式入口默认以安装目录 work/.cache 共享素材。JY_VISION_CACHE_DIR 可指定其他本地缓存目录，JY_MATERIAL_EVIDENCE_DB 指定 SQLite 文件，off 可关闭证据库。用 python -m orchestrator.vision.evidence_import --help 查看历史资料导入方式。

On the Qwen route, set `JY_OCR_MODEL` to change the high-resolution packaging text reader on the configured endpoint. Its version affects text backfill independently of scene and visual observations.
