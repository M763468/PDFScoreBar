# User correction and GT tooling boundary

[日本語](USER_CORRECTION_BOUNDARY.ja.md)

This developer reference describes the responsibilities and persistence boundaries of the user
correction and GT tools. For normal user operation, see the [User Guide](../USER_GUIDE.md).

The supported user correction application is `tools/review_correction/server.py`. It opens one
validated `review/manual_correction_input.json` package. The handoff selects the pages, readable
artifacts, and correction outputs. Its server exposes only the manual review UI and routes needed
by that UI. It listens on `127.0.0.1`, accepts that local address as the HTTP host, and requires
same-origin JSON requests for writes. It rechecks resolved paths, including symlinks, on each file
request and write. Recorded correction outputs remain in that package's `review/corrections/` directory. Application
attempts and copied inputs are isolated under `review/application_runs/`; the corrected final PDF
stays in each attempt's `corrected/final/` directory.

Both PDF outputs omit row-start number 1, including after a movement reset. Pickup number
0 and subsequent row-start numbers are eligible for display. The final summary and annotated
PDF sidecar list intentionally suppressed row IDs separately from drawn labels.
Every numbered PDF (the initial raster, the corrected raster and the annotated-resume
number layer) derives one label scale for the score from its unchanged source page images.
Printed staff spacing is measured by looking for repeated, evenly spaced five-line runs in
overlapping horizontal strips; detected staff boxes, `unit_size` from the staff mask,
manual corrections and individual divisi voices do not set the font. A page yields a value
when at least three distinct staves are supported across strips and 60% of them agree
within 15% of their median. Spacing is converted to PDF points using the recorded visible
page geometry. A page without a value (cover, text, blank or strongly skewed scan) does not
vote. The score value is the median of the page values when at least half of the handoff
pages yield one and 60% of those agree within 15% of their median.
The font is 9pt per 5.25pt of staff spacing, the median spacing of the normally rendered
parts used for calibration, so a typical part keeps a 9pt label. Every numbered output has
an 8pt minimum: scores with staff spacing below about 4.7pt, such as small full scores,
get 8pt labels instead of proportionally smaller ones.

When agreement is insufficient, including legacy handoffs lacking the required page
geometry, the fallback is 9pt through a 1032pt long edge (rounded JIS B4); larger pages
multiply by the long edge divided by 1032pt. The final summary records the basis in
`label_size_basis` (`printed_staff_spacing` or `page_long_edge`) and
`label_staff_spacing_points`. Both bases scale the text, staff gap, ink padding, search
distances and isolated-dot area consistently. Geometry and raster coordinates keep their
existing meanings. Raster rounding and the eight-pixel minimum still apply.

The renderer first searches near the staff-relative slot. If small isolated
dots obstruct the rectangle, it can use a nearby slot where the actual glyph is entirely
on white pixels and the clearance from connected print is preserved. It then checks the left
gutter and above the staff start, with reference distances of 45pt upward and 12pt downward
from the slot. If that search is exhausted, it also checks clear space above the opening notes
within 45 reference points to the right of the staff start. This covers scans cropped to the leftmost ink.
The page bounds and clearance around score ink still apply.
If a displayed label cannot be safely placed, the attempt reports a placement error and
publishes no new numbered PDF (or layer sidecar).

`tools/gt_relabel_gui/server.py` is the separate developer entrypoint. Its `gt`, `rest`, and
`relabel` modes may edit canonical GT/evaluation data or relabel templates. Its legacy `manual`
mode and arbitrary config/root options are developer-only compatibility surfaces; they are not
the supported way to open a user correction session. GT editor behavior is unchanged here.

| Surface | Responsibility |
| --- | --- |
| `tools/review_correction/application.py` | Package-bound engine invocation, immutable recorded-input copies, collision/concurrency safeguards, and verified final PDF discovery |
| `tools/review_correction/state.py` | Page/type state and content identities for recorded corrections and successful corrected results |
| `tools/review_correction/server.py` | User application entry, HTTP route allowlist, and package-local persistence boundary |
| `tools/review_correction/index.html`, `app.js`, `strings.js` | Dedicated user review presentation and controlled copy |
| `src/pipeline/review/manual_correction_handoff.py` | Shared handoff validation and GUI page configuration |
| `src/pipeline/review/movement_boundary_review.py` | Shared review evidence and resolved-output helper |
| `tools/gt_relabel_gui/server.py` | GT/evaluation editing, relabeling, developer probe, and legacy manual compatibility entry |
| `tools/gt_relabel_gui/index_gt.html`, `app_gt.js`, `index_rest.html`, `app_rest.js`, `index.html`, `app.js` | GT/rest/relabel developer UI assets |
| `tools/gt_relabel_gui/*config*.json`, `build_*config.py`, `prepare_rebuild_eval2.py` | GT/evaluation setup data and developer config builders |

The two applications share low-level handoff/rendering concepts, but their entrypoints, route
sets, and save sinks are separate. The user server never calls the GT handler. This boundary
does not change correction payloads or detector, MMR, grouping, or canonical GT data.

### Recording responsibility

`ReviewPackage.record_correction` owns the common package-bound recording operation for every
correction type: validate the declared sink and item shape, preserve other pages in a shared file,
replace the correction file atomically, then clear that page/type's pending edit and recording
error. A failed write preserves the previous recorded content and the pending edit.

MMR/measure/barline explicit Save and movement confirmation differ only in their UI trigger.
Both call `/api/save` and the same recording operation. Movement finalization remains a separate
engine-derived input step; it does not introduce a second correction persistence model.

State summary counts are independent axes: a page/type may be both recorded and pending.
`recorded_identity` hashes the recorded page items and is `null` whenever that page/type has no
recorded correction, even if a shared file exists for another page. Error counts count each
page/type once, including failed apply combined with a recording error.

The user state adapter compares save completion with its captured page/type draft. Edits made
while a save is in flight remain pending; page navigation stops if its automatic save leaves newer
edits unsaved. Movement finalization refreshes state after the actual request settles, including
failure, rather than inferring completion from button state. These adapters are user-only and do
not change GT/developer handlers or correction payloads.

The authoritative apply engine records the exact finalized reviewed movement payload in
`corrected_pipeline_config.json`, including an explicitly empty boundary set. This consumed-input
provenance is owned by the apply integration. Real-artifact acceptance verifies that consumed
input without introducing a second movement-input interpretation.
