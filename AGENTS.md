# AGENTS.md — PDFScoreBar

Repository-specific guidance for AI agents and human-assisted development. Keep it limited to
durable rules. Task plans, branch or container state, run tags, and handoff notes do not belong here.

## Start here

- Treat the latest user instruction as the active scope. If your local CLI configuration loads a
  shared operating contract, follow it as well; when rules conflict, the stricter one applies.
- Verify changing facts in the current Issue/PR, source, tests, and Git state (`git log -5`), not in
  an older chat, handoff, generated graph, or historical document.
- When sources disagree, prefer current source/tests and the latest authoritative record for the same
  target. Preserve superseded results as history; do not average them with corrected results.
- Read only what the task needs: this file, the active Issue/PR, then the focused docs listed in
  [Code Map & Docs](#code-map--docs). Use older Issues and history documents only when they explain a
  contract, regression guard, accepted result, or design lineage for the task.

## Purpose & Scope

- Purpose: add measure numbers to PDF scores, and provide a browser application to review detections,
  record corrections, and generate a corrected final PDF. The supported runtime is Linux with an
  NVIDIA GPU and Docker.
- Out of scope: service and control-plane concerns such as an HTTP API, queue, database,
  authentication, or billing. `docs/architecture/FUTURE_SERVICE_ARCHITECTURE.md` is a roadmap, not
  current behavior.
- Carry authorized implementation, validation, or PR creation through without repeated confirmation.
  Keep investigation-only requests read-only. Do not expand the requested task; report unrelated
  improvements separately.

## Invariants

### Branches and approval

- Use a topic branch from `develop` for normal work, documentation included, and open the PR to
  `develop`. Read `docs/dev/BRANCH_POLICY.md` before creating or changing branches or PRs. Never merge
  to `develop` or `main` automatically.
- `main` is a sealed distribution, not a working branch. It holds only the files selected by
  `docs/MINIMAL_MAINLINE_SURFACE.json`, the license overlay, and generated provenance. Target it only
  for release, hotfix, or promotion work that an Issue explicitly requires; promotions use a candidate
  built by `tools/release_candidate.py`. Any extra file, this one included, fails
  `tools/materialize_distribution.py check`.
- The formal license material lives only on `main`. Do not copy it to `develop`.
- Ask before a destructive or irreversible operation that the task does not already imply, such as
  deleting user data, force-updating shared history, removing retained datasets or models, or merging.
- This repository is public. Keep secrets, tokens, private score data, and personal information out of
  git, Issues, and PRs.

### Evaluation and experiments

For performance, detector, evaluation, model/runtime, or replacement investigations:

- The user/Issue acceptance criteria, primary metrics, target dataset, and required regression gates
  are the evaluation contract for that run.
- Do not redefine success after seeing results. Switching the primary metric, narrowing the dataset,
  excluding failing cases, changing tolerance/seed/filter/config, or adding a compensating threshold
  change creates a new experiment and does not erase the original result.
- Report every required gate and any regression, even when another metric improves. Never describe
  accuracy or quality as preserved unless the agreed regression gates pass.
- Compare candidates on equivalent inputs before making causal performance claims.
- Record source/candidate commit, runtime/model identity, fixed inputs/config, command, and retained
  log/artifact path. Silent fallback or unknown runtime provenance is invalid evidence.
- Keep production behavior unchanged until the candidate passes the required correctness gate, and do
  not compensate for a component change by silently retuning unrelated thresholds.
- Reuse retained outputs that are still valid for corrected rescoring; do not rerun expensive
  inference solely because an evaluation harness was wrong.
- When geometry or grouping changes, validate the semantic downstream contract. Raw count or byte
  equality alone may be insufficient.
- Prefer `unit_size` or another documented resolution-normalized unit for new geometric thresholds
  unless the relevant contract requires pixel coordinates.
- If the contract itself must change, state the change and reason, keep the result under the old
  contract visible, and obtain user/Issue approval before using the new one as the pass/fail criterion.

## Environment & Verification

- Read `docs/dev/ENVIRONMENTS.md` before running Docker, GPU, models, datasets, or the full pipeline.
  Unrelated docs or static edits do not need it. For environment-sensitive checks, follow the preflight
  in `docs/dev/LOCAL_VALIDATION.md`.
- Run repository pytest in the Docker environment from `docs/dev/LOCAL_VALIDATION.md#python-and-pytest`:
  the persistent pytest container, or a disposable container from the pytest validation image for
  Git-dependent suites. Do not assume host Python or a local `.venv*` matches CI, and do not build an
  ad-hoc environment while that route is available.
- Choose checks with `docs/dev/VALIDATION_POLICY.md`. Run the smallest checks that establish the
  contract, and add smoke or full evaluation only when the change category requires it. Do not impose
  universal format, lint, GPU, or full-evaluation gates.
- Focused tests, lint, and formatting need no approval. Costly evaluations, destructive operations, and
  external writes keep their existing boundaries.
- Prefer maintained Makefile targets (`make help`) and existing scripts, but check current source/help
  before assuming a target, container name, interpreter path, or mount.
- Add or update tests when behavior changes. Never edit a test just to make it pass. For docs-only or
  metadata-only work, state why runtime tests do not apply.
- After a check passes, do not repeat or broaden it without new evidence of a problem.
- If GPU, Docker, dataset, model, sandbox, or network constraints block a check, report the attempt and
  the exact reason and remaining work. A blocked check is not a pass.
- Before reporting completion, review the resulting diff and use the evidence format in
  `docs/dev/VALIDATION_POLICY.md`: separate passed, failed, blocked, and not run, and name the tested
  commit and command. Keep historical results separate.

## Code Map & Docs

- `src/pipeline/`: PDF jobs, detection, corrections, final output, engine contract.
  `src/measure_numbering/`: grouping, MMR/OCR, numbering, overlay. `src/homr_runtime/`: pinned HOMR
  inference. `src/common/`: shared geometry and model artifacts.
- `tools/browser_jobs/` and `tools/review_correction/`: user job launcher and correction application.
  `tools/gt_relabel_gui/` is the separate developer GT tool. `tools/issue*/` is retained
  experiment and reproduction code.
- `configs/dense_full_pipeline.yaml`: production config. `configs/smoke_test.yaml`: accuracy smoke.
- `docs/README.md`: documentation guide. Contracts are in `docs/contracts/`, procedures in `docs/dev/`,
  and the current design is `docs/architecture/PIPELINE_ARCHITECTURE.md`.
- `docs/HISTORY_INDEX.md`: navigation to older evidence only. Do not treat it,
  `docs/ai-workflow/LESSONS.md`, old Issue notes, or Graphify output as current state without checking
  source and tests.

## Repo-Specific Rules

- **Worktrees**: create Issue worktrees at `<manager-checkout>/.worktrees/issue<N>`; add a purpose
  suffix only for simultaneous work on one Issue. The mount contract is in
  `docs/dev/LOCAL_VALIDATION.md`.
- **Issues and PRs**: follow `.github/pull_request_template.md` and `.github/ISSUE_TEMPLATE/`. Do not
  invent an Issue solely for workflow; use `N/A` for Related Issue. Remove temporary body files.
- **Generated data**: keep large datasets, models, caches, and evaluation output out of git unless a
  retention policy says otherwise. Put Issue-scoped logs and artifacts only under
  `logs/issue<N>/<category-or-purpose>/<run-or-artifact>/`, not in sibling roots such as
  `logs/issue<N>_foo`; this takes precedence over the category roots in `logs/README.md`. Do not
  rewrite or move old evidence solely for cleanup.
- **Records**: when behavior or a decision changes, update the relevant contract or `docs/dev/` guide.
  Keep accepted experiment history in the repository or the authoritative Issue/PR, and keep transient
  plans out of general documentation.
- **Skills and other agents**: `.agents/skills/`, Graphify, and cross-model consultation are optional.
  Handle routine inspection, editing, testing, and summaries directly. Use a skill only when its
  description clearly matches and it adds a repository-specific procedure. Do not preload skills,
  duplicate these rules in them, delegate by default, install or rebuild Graphify for a code question,
  or create consultation logs or lessons solely to satisfy a workflow.
- **Completion report**: for non-trivial work, state what changed and why, validation and results,
  skipped checks and reasons, experiment provenance when relevant, remaining risks or decisions, and
  external actions taken.
