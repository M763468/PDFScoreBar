# PDFScoreBar user guide

[日本語](USER_GUIDE.ja.md)

## Obtain the distribution

`main` is the stable minimal distribution; `develop` is the development integration
branch. A change merged to `develop` does not appear on `main` until a separate release
promotion. In particular, this guide's updates reach `main` only after promotion. If you
already have a verified extracted distribution, use its root directory instead of cloning.

On the Linux host, install Git using your distribution's package manager or the
[Git installation instructions](https://git-scm.com/install/linux). Then open a terminal:

```bash
git clone --branch main --single-branch https://github.com/M763468/PDFScoreBar.git
cd PDFScoreBar
```

All following commands run from this distribution root on the host. The Git checkout
may be inspected with Git; extracted distributions instead include provenance metadata.
For the documentation currently on `develop`, use a development checkout deliberately;
it is not the stable distribution.

## Prepare the host

Use Linux with an NVIDIA GPU and a compatible NVIDIA driver. Install the driver using
[the NVIDIA driver instructions](https://docs.nvidia.com/datacenter/tesla/driver-installation-guide/choose-an-installation-method.html)
and your distribution's guidance. Install [Docker Engine for Linux](https://docs.docker.com/engine/install/),
start its daemon, then install and configure the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html)
for Docker. Follow the instructions appropriate to your Linux distribution and privileges;
these links do not imply that every OS or GPU combination is supported by PDFScoreBar.
Install host Python 3.12 or later using your distribution's packages or
[Python's downloads](https://www.python.org/downloads/); if `python3` points to an older
version, use the 3.12+ executable in every command below instead.

Check the host and Docker access (the last command downloads a test image if needed):

```bash
python3 --version
nvidia-smi
docker info
docker run --rm --runtime=nvidia --gpus all ubuntu nvidia-smi
```

The last command follows NVIDIA's [sample workload](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/sample-workload.html).
If host `nvidia-smi` fails, check the driver and GPU first; if it works but the container
fails, check toolkit installation, Docker runtime configuration and daemon restart. If
`docker info` cannot connect, start the daemon or resolve socket permissions using
[Docker's Linux post-install guide](https://docs.docker.com/engine/install/linux-postinstall/).
Membership in the `docker` group grants root-level privileges; understand that choice
before enabling it. The launcher invokes Docker as the current user and runs its
containers with that user's UID and GID; see [result ownership](#result-ownership).
Ensure the output filesystem has space.

These checks establish host and container access only, not PDFScoreBar compatibility.
Build requires network access and enough disk space for image layers and models; processing
also needs space for rendered pages and retained artifacts. No minimum VRAM is claimed.

## Requirements and installation

The primary installation route is Docker on Linux with an NVIDIA GPU, a working NVIDIA
Container Toolkit, host Python 3.12 or later, and sufficient disk space for CUDA/model
images and rendered PDF pages. Build needs network access; normal runs are offline.
The runtime image owns Python dependencies, maintained [HOMR](https://github.com/liebharc/homr)
models and the hash-verified barline CNN. The distribution contains the MMR checkpoint and the
first-party x4 super-resolution model (`models/sr_x4`).

From the distribution root:

```bash
python3 docker/distribution.py build
```

Use `--image YOUR_TAG` before the command to select a separate image. The launcher checks
its production asset label, immutable image ID, and runtime compatibility fingerprint.
A successful build preserves source commit and fingerprint labels in the image. An image
is the built runtime template, not the temporary container created for a command. The
default image tag is `pdfscore_pipeline_gpu`; when choosing another tag, pass the same
`--image YOUR_TAG` before each `build`, `preflight`, `run` and `review` subcommand.

No operator-supplied model is required. Since #522 the detector no longer uses the external
OMR-DLN measure detector (`YOLOv8m_Measures.pt`); do not download or mount it. Run preflight:

```bash
python3 docker/distribution.py preflight
```

Preflight
checks CUDA, the ONNX CUDA provider, required models, and pinned HOMR runtime provenance.
All required models are image-owned or tracked manifests verified by SHA-256; changing model
bytes requires a new manifest/version. Build success alone does not check the GPU;
preflight checks it but does not certify score accuracy.

## Start the browser workspace

After building the Docker image, start PDFScoreBar on the computer with the NVIDIA GPU.

```bash
python3 docker/distribution.py serve --output /absolute/path/results
```

Open `http://127.0.0.1:8010/` on that computer. If the port is occupied, pass
`--port 8011` and open the URL printed by the launcher. The workspace uses the
same runtime preflight as the CLI. It listens on loopback and is intended for
one local operator. Keep the results directory private and use a single
launcher for that directory.

1. Choose a score PDF and, optionally, enter page numbers such as `1, 2, 5`.
   Click **Start numbering**. The upload limit is 256 MiB and the engine
   checks the PDF, page selection, and render limits before processing.
   If the PDF already contains supported native annotations (`Ink`, `Circle`,
   `Square`, `Stamp`, `FreeText`, or `Highlight`), detection renders the full
   MediaBox without annotations (`annots=False`), while the initial numbered
   PDF, review canvas (`display_image`), and subsequent correction outputs
   preserve the original annotations, CropBoxes, and background. Supported
   annotated inputs must include all original pages in order, have zero page
   rotation, standard `(0, 0)` MediaBox origin, no embedded files or
   interactive links, and satisfy the annotated render limits.
   Output PDFs are named `<input_stem>_score_numbered.pdf` from the uploaded
   or input filename stem.
2. The job list shows the queue position, current and remaining steps, and elapsed
   time. Page counts apply to the current step. While recognizing a score,
   **Page analysis N of M done** counts one part of that step: further score
   detection follows even after every page is counted, and some parts of the step
   report nothing. The time since the last engine
   update can grow during a long step and cannot tell whether work is advancing.
   The first GPU run may spend extra time compiling kernels. Once similar scores
   have been processed successfully on the same runtime, the list can show
   overall progress and an estimated time range for a new score. The launcher
   keeps timing history in the results directory across restarts. If the early
   range is too wide, it can become available once the score images are prepared.
   Numbering completion makes a PDF available for review.
3. Open or download the numbered PDF. Click **Open correction GUI** for the
   same job to save edits, generate a corrected PDF, and open that result.
   The review page shows when a preview or PDF generation request is waiting.
   Another review operation can finish first. PDF generation is shown as running
   once the server reports it.
4. Return to the workspace and select the same job to continue editing.
   Use the review GUI's **Saved history / resume** panel to restore a checkpoint
   in a separate session. This requires a job covering all original pages in
   source order. Select the original PDF used for the job.
   Use the same results directory after restarting the launcher. An interrupted
   numbering job can be submitted again as a new job.

Closing the browser leaves the launcher processing in the background. Stop it
with Ctrl+C in the terminal. The results directory contains the source uploads,
numbered PDFs, review packages, and correction history. Keep it to revisit
past jobs. Prepared CLI jobs with a verified result in the same directory can
also be opened from the list. The CLI commands below remain available.

## Result ownership

On Linux, including WSL2, files that `run`, `serve` and `review` save in the output
directory belong to the user who started the launcher. That user can read, change, back
up and delete corrections, history, PDFs and diagnostic files without `sudo`. Some files
are private to their owner (mode `0600`). Start the launcher as your normal user: with
`sudo`, the results belong to root. With rootless Docker the launcher leaves the container
user unchanged, because that user already maps to yours. Windows ownership is managed by
Windows and Docker Desktop.

### Upgrade results saved by a root container

Earlier versions ran the containers as root. Their saved corrections and history are not
readable by a normal user, and the current launcher stops when it finds job files owned by
another user. Migrate each results directory once:

1. Rebuild the image with `python3 docker/distribution.py build`. An image built by an
   earlier version is rejected, because its barline model was readable only by root.
2. Stop every launcher that uses the results directory, including an earlier version.
3. Check that the path is your PDFScoreBar results directory, then change its owner:

   ```bash
   sudo chown -R "$(id -u):$(id -g)" /absolute/path/results
   ```

   Without `sudo` access, a user who can run Docker can do the same:

   ```bash
   docker run --rm --network none -v /absolute/path/results:/results ubuntu \
     chown -R "$(id -u):$(id -g)" /results
   ```

4. Back up the directory, for example with `cp -a /absolute/path/results /absolute/path/results.bak`.
5. Start the launcher with the same `--output` path. Existing jobs, corrections and history
   remain in place; their contents and layout are not converted.

If an earlier version writes to the directory again, the new files belong to root and
the ownership change must be repeated.

## Process a PDF

```bash
python3 docker/distribution.py run /absolute/path/score.pdf --output /absolute/path/results
```

Replace the PDF and output examples with absolute paths on your host. The output directory
must be writable and outside the distribution root. Optionally add `--pages 1 2` to process selected one-based PDF pages. Each job gets a new
directory under the output root. Its `final/` directory contains the numbered PDF;
`review/manual_correction_input.json` opens the correction application. `result.json`
records status, warnings, artifact hashes, and source provenance. Review-required status
means the generated result needs user attention. The command prints JSON containing
`job_id`; use that value as `JOB_ID` below. If needed, list the output root with
`ls -lt /absolute/path/results` and inspect a job with
`cat /absolute/path/results/JOB_ID/result.json`. A failure before a job is created may
have no `result.json`; read the terminal error. Do not assume the newest directory is the
right job without checking its result.

Choose an output directory outside the distribution checkout or extracted directory,
such as `/absolute/path/results`. The launcher rejects an output directory inside the
distribution before creating files or starting Docker, so subsequent review can verify
the original distribution inventory. A development checkout without
`DISTRIBUTION_PROVENANCE.json` may also use a Git-ignored directory such as `temp/results`.
Selected-page reviews show the original PDF page
numbers. A failed PDF input check also saves its job's `result.json` with the error details.

Numbered PDFs retain the source PDF's visible page size, including cropping and
rotation, independently of render DPI or image resizing. Older review packages
may lack this size information: image DPI is used when available, otherwise a
warning reports a 300-DPI assumption. Reprocess the original PDF when its exact
paper size must be recovered from such a package.

Before using the numbered PDF, open the job's review application and follow the
[rest-count inspection procedure](#check-and-correct-multi-measure-rests), even
when the job succeeded without warnings. Job success is not a completed score review.

The local adapter binds the review handoff to a relocated retained-source manifest and
records the original manifest hash. The same preparation runs when opening a retained
local job.

Keep the entire output directory: the review package, source manifest, and retained engine
artifacts support correction and inspectable provenance. The launcher mounts input read-only
at `/input` and the output root at `/results`, using stable paths across sessions.
The supported dense route uses the canonical configuration; evaluation/GT files are unnecessary.

## Review and generate a corrected PDF

```bash
python3 docker/distribution.py review --output /absolute/path/results \
  --handoff /absolute/path/results/JOB_ID/review/manual_correction_input.json
```

Replace `JOB_ID` with the printed ID and use the same output root as `run`.
Open `http://127.0.0.1:8010` in a browser on the same Linux host. Add `--port 8011` when
that port is occupied, then open `http://127.0.0.1:8011`. The application binds only to localhost and uses Linux Docker host
networking. It is intended for local use. Select English or Japanese using the language control.

Docker Desktop has no shared host network with WSL or Windows, so the launcher detects it
and instead publishes the port on host loopback only, through a relay in the container.
Run from WSL2 and open the same URL in a Windows or WSL browser. The application still binds
to container loopback and validates Host/Origin. This route has been checked on Windows with
WSL2 and an NVIDIA GPU only; Docker Engine for Linux remains the primary installation route.

Review page images and numbering. Record measure and multi-measure rest changes using Save;
confirm any supplied movement-boundary evidence and finalize it before applying.
The application shows recorded and pending edits separately. Generate the corrected PDF
through the application, wait for completion, and use its result link to open/download it.
Pending edits and errors must be resolved before applying.

### Fix a missed or extra barline

Fix barlines before setting rest counts on the affected measures.

1. Choose **Barline** (**小節線**) as the correction type. For a missed line, choose
   **Add barline**, drag along the printed line, then choose **Add change**.
   **Discard draft** or Escape clears the drawing. For an extra line, choose
   **Remove barline**, click the existing line, then choose **Add change**.
2. The change is saved at once. The blue measure boxes and green barlines are redrawn in
   the layout that numbering will use. Click an added or removed line marked on the score
   and choose **Remove recorded change**. You can also select it under **Barline changes**.
3. Switch to **Multi-measure rest** and set the printed count on the new box. A measure next
   to the changed barline shows that its rest count has not been read yet;
   **Preview numbering** reads it. Check it against the score or set it yourself.

Hold Ctrl and drag to move the score during selection or drawing. Barline IDs are
hidden by default. **Preview numbering** shows the provisional number at each row start
on the displayed page, with row-start 1 omitted as in the generated PDF.

If a measure that already has a rest-count correction is split or joined, the correction is
not applied or discarded automatically. **Corrections that need a decision**
(**確認が必要な修正**) names the page, system and measure. Choose the measure it belongs to,
remove it, or undo the barline change. Preview and PDF generation wait until every listed
correction is decided. Movement boundaries follow their system; if a barline change alters
which staves form that system, undo that change.

### Check and correct multi-measure rests

Treat automatic numbering as a draft to review before use. Compare **every printed
multi-measure-rest count on every page** with the application's measure count. An
unflagged result or a high recognition confidence does not establish a correct count.
Missed rests appear as ordinary measures with count 1; checking only detected rests
or warning-marked results will miss these errors. A boxed rehearsal number near a
rest can also be mistaken for its count.

1. Open the review application for the job as shown above. Use **Inspect all measures**
   (**全小節を確認**) in **Check multi-measure rests** (**複数小節休符を確認**).
   This selects the multi-measure-rest task and opens the current page's full measure
   list, including count-1 measures. Repeat the inspection on every page.
2. Read the original printed rest digit on the score. Zoom in or hide the overlays
   if they obscure it. Select its physical measure on the canvas or in the list;
   the selection shows the page, system, measure and original/current counts.
   Visible system/measure indices start at 1 and are locations, not musical numbers.
3. Choose **Set rest measure count** (**複数小節休符の小節数を設定**), enter the
   printed count, choose **Add change** (**修正を追加**), then **Save this page**
   (**このページを保存**). Use the same operation for a missed rest shown as 1 and a
   misread rest. If a normal measure was falsely treated as a multi-measure rest,
   choose **Do not treat as multi-measure rest** instead. Do not reset a movement
   or insert barlines merely to compensate for a rest-count error.
4. Generate and open the corrected PDF. Check the corrected rest's increment,
   subsequent row starts, and the next page start against independently counted
   score numbers. A change from an incorrect 37 to a printed 7 shifts later numbers
   by -30 until a separately specified numbering reset; checking only the edited
   box will miss downstream effects.
5. Retain the complete job and its saved changes and application attempt. A saved
   edit or successful PDF generation confirms persistence/application, not musical
   correctness. If a rest cannot be read, located or corrected reliably, leave its
   result unaccepted and report the page/location and the problem for follow-up.

This workflow depends on visual review; it does not guarantee that every error is
automatically flagged or that no rest is overlooked. Movement resets and barline
errors require their own review and corrections. Use the corrected output only
after those numbering checks also pass.

Corrections stay under the review package's `corrections/` directory. Each apply attempt
stores immutable input copies and consumed-input provenance under `application_runs/`.
Successful corrected PDFs are in each attempt's `corrected/final/` directory. Previous
successful output remains available after a failed attempt. Stop the server with Ctrl+C.

To continue a saved correction state on an annotated copy of the original PDF, open
**Saved history / resume** (**保存履歴・再開**). Save pending edits, optionally give the
checkpoint a name, and choose **Save checkpoint**. Select a saved checkpoint, choose
an annotated PDF (up to 32 MB), then choose **Resume in new session**. The original
review remains separate. Save the full resumed-session URL to reopen it after server
restart. An incomplete or unknown session URL shows an error. Above the PDF generation
controls, check the active review or session ID and whether the generated PDF will
include annotations. Saves also retain checkpoints automatically.
For jobs created before checkpoints were introduced, select an entry under **Saved
inputs from earlier versions** and choose **Import selected saved inputs**. The app
verifies the original source and recorded correction identities before making a
checkpoint. An unavailable entry includes a validation reason. Import certifies the
saved inputs; it does not certify an old PDF as a successful current result.
You can also choose a checkpoint from a resumed session and resume another annotated
copy; each new URL remains separate and uses the original review's ownership evidence.
The panel's **PDF generation history** records successful, failed and interrupted
attempts; a later success does not remove an earlier failure.

The resumed canvas shows the uploaded annotations. PDF generation recalculates numbering
from the retained recognition artifacts and adds row numbers near the staff, sized from the
printed staff spacing like the other numbered outputs (at least 8 pt). It preserves the annotated PDF's CropBoxes, original annotations and background.
If there is no safe placement, generation reports an error; it does not erase handwriting.
Keep the review package, its `history/`, `resumed_sessions/`, retained source artifacts,
and generated `.layer.json` files together. History checks external retained dependencies;
it does not create a portable archive of all recognition artifacts.

Currently supported resume inputs contain all original pages in order, have zero rotation
and unchanged MediaBoxes/background image bytes, and use native Ink, Circle, Square,
Stamp, FreeText or Highlight annotations. CropBox changes are supported.
Pages whose MediaBox exceeds 6,000 pt on a side or 16,000,000 square points, and
annotations larger than 12,000 pt on a side or 64,000,000 square points, are rejected
before rendering.
An annotation-only MobileSheets re-export of a numbered PDF can also be resumed
from the review that generated it, while its successful PDF and `.layer.json` remain
available (including the retained initial numbered PDF and sidecar when the job
started directly from an annotated PDF). The application verifies the complete page content, owned numbering streams,
background and rendering against that saved result, removes only its old numbers, and
preserves the new handwriting. Internal PDF object numbers may change. A rewritten
background, changed page content or missing provenance is rejected.

Partial/reordered pages, flattened/re-encoded backgrounds and other interactive PDF
shapes require further validation. Export a copy with the original background and
native annotations. The application does not import MSF files or infer which handwritten numbers it may delete.
A supplied 15-page MobileSheets annotation-only roundtrip has been checked; other
versions/export settings and physical printing remain unverified.

## Investigate a failed job

A failed job keeps no numbered or partial output. Its folder, `JOB_ID` below the results
directory, keeps what is needed to find the cause. For a failed job the browser job list
names the files that were saved, relative to the results directory.

| File in `JOB_ID/` | Content |
| --- | --- |
| `result.json` | Status, failure code and public message |
| `failure_record.json` | Failed step (`stage`), interrupted progress stage (`progress_stage_id`), exception type and failure code |
| `failure_logs/` | Pipeline and worker logs; `failure_logs/runs/JOB_ID/pipeline.log` ends with the error and its traceback |
| `failed-source-*` | Worker diagnostics that some detection failures also save |

Start with `stage` in `failure_record.json`, then read the end of `pipeline.log`. Worker
logs are the other `*.log` files below `failure_logs/`.

- A job rejected while the PDF is checked has no logs; its failure code and message state
  the reason.
- When a job succeeded but saving its result failed, the list shows `local_job_failed`.
  The published files are kept, and the log is at
  `JOB_ID/.engine-retained/runs/JOB_ID/pipeline.log`.
- A job shown as interrupted ended without running its cleanup. Any logs remain below
  `JOB_ID/.engine-work/`.
- Less than 1 MiB of free space after cleanup leaves no logs or failure record, so that
  the failed result can still be saved. Saving diagnostics is not guaranteed on a full disk.

Logs contain local paths and can contain the input file name. Check them before sharing.
You can delete a failed job's folder when you no longer need it.

## Troubleshooting and provenance

- Git failure: check Git installation, repository URL, network and access; retry the clone.
- Build failure: retain the build output; check network access and disk space.
- Docker permission failure: check daemon/socket access and [result ownership](#result-ownership).
- Results are not owned by the launching user, or a saved job file is not readable:
  [migrate the results directory](#upgrade-results-saved-by-a-root-container).
- Failed job: see [Investigate a failed job](#investigate-a-failed-job).
- Output rejected: choose an absolute output path outside the distribution root.
- Port occupied: choose an unused `--port` and open that port on localhost.
- Review URL does not open: on Docker Desktop, check that the port is free on both Windows and
  WSL. Other Docker setups whose host network is not shared with the browser are unsupported.
- Missing GPU/provider: verify GPU access in Docker and rerun preflight. Host GPU detection
  alone does not establish container CUDA availability.
- Missing or corrupt model: rebuild the image or restore the tracked manifest artifact. A hash
  mismatch fails rather than selecting another model.
- Runtime mismatch: build this distribution with a separate image tag, then use that tag.
- Review/apply failure: preserve the entire job directory and read the reported application
  error. A moved or partially copied package may lack its original manifest/artifacts.
- English/Japanese UI: both dictionaries are local assets; no translation service is required.

Extracted distributions include `DISTRIBUTION_PROVENANCE.json`, with source commit, dirty
status and hashes for every shipped file. The machine-readable selection is
[MINIMAL_MAINLINE_SURFACE.json](MINIMAL_MAINLINE_SURFACE.json). Image labels, preflight JSON,
job `result.json`, and correction consumed-input records provide the remaining runtime/model
and result identity. A dirty extraction is a development candidate, not an immutable release.

## Local storage capacity

This release runs locally in Docker. Provide enough free disk space for model
assets, temporary/intermediate files, retained review packages and final PDFs.
The PDF size, page and render-pixel preflight limits do not bound intermediate
storage. There is no enforced 16 GiB per-job quota, automatic cancellation on
storage growth, or guarantee that an accepted job fits the available space.

If the OS reports disk full (`ENOSPC`), the job fails with
`disk_capacity_exhausted` and attempts to remove partial work/public artifacts.
The adapter records a failed `result.json` when storage is writable after cleanup;
a still-full or unwritable filesystem can prevent that record. Free space before
retrying, and retain available [failure diagnostics](#investigate-a-failed-job). Quotas and forced
process-tree cancellation are deferred to a future public-service deployment.

## Distribution scope

The distribution uses the maintained dense PDF configuration. Standalone numbering CLI,
optional numbering overlays, probe diagnostic images and optional wide-candidate splitting
remain develop-only tools. Engine runtime provenance and debug telemetry remain available.

SR is generated by the dedicated batch process. Missing or invalid precomputed SR, corrupt
detection results, and missing required rescue seeds stop the job; they do not silently become
original-resolution images or empty detections. Valid empty predictions remain supported.
Page-local SR is an explicit develop-only mode and is not included in the distribution.
