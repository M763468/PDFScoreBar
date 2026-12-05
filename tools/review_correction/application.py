"""Local application adapter for immutable, package-bound correction runs."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from contextlib import contextmanager
from pathlib import Path
from threading import Lock, Thread
from types import SimpleNamespace

from src.common.file_lock import lock_exclusive_nonblocking, open_lock_file
from src.pipeline.review.apply_corrections import (
    _current_barline_overrides,
    _load_movement_boundary_input,
    _manifest_pages_by_id,
    _merge_existing_override_inputs,
    _page_items,
    _read_existing_override_inputs,
    _read_user_items,
    _resolve_source_manifest_path,
    _run_retained_artifact_correction,
    apply_corrections_and_rerun,
    prepare_page_correction,
)
from src.pipeline.review.correction_targets import (
    MMR_TYPE,
    CorrectionConflictError,
    is_anchored,
    map_systems,
    measure_boxes,
)
from src.pipeline.review.manual_correction_handoff import (
    canonicalize_manual_correction_outputs,
    load_manual_correction_handoff,
    validate_manual_correction_handoff,
)
from src.pipeline.steps.manual_corrections import normalise_measure_overrides
from tools.review_correction.history import (
    identity_matches,
    now,
    recorded_package_file,
    safe_recorded_error,
)

LOGGER = logging.getLogger(__name__)


@contextmanager
def _retained_inputs(handoff_path: str | Path, *, drafts=None, require_movement=True):
    """Read-only inputs of the retained-artifact consumer for the saved corrections.

    Canonical files are written to a temporary directory, never into the package.
    ``drafts`` replaces saved measure-level items with the reviewer's current items.
    """
    handoff_path = Path(handoff_path).resolve()
    package_root = handoff_path.parent
    raw_handoff = load_manual_correction_handoff(handoff_path)
    normalized = validate_manual_correction_handoff(
        raw_handoff, handoff_path=handoff_path, mode="base_v1", require_existing_artifacts=True
    )
    manifest_path = _resolve_source_manifest_path(normalized, package_root)
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Source manifest not found: {manifest_path}")
    source_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(source_manifest, dict) or not isinstance(source_manifest.get("config"), dict):
        raise ValueError("Source manifest must contain a config object")
    source_config = source_manifest["config"]
    source_root = manifest_path.parent
    staging_paths = {
        "mmr_measure_span": [],
        "measure_construction": [],
        "barline_construction": [],
    }
    for page in normalized.get("pages", []):
        for kind in staging_paths:
            raw_path = page.get("manual_outputs", {}).get(kind)
            if raw_path:
                staging_paths[kind].append(package_root / raw_path)

    existing = _read_existing_override_inputs(
        source_config=source_config,
        config_base_dir=manifest_path.parent,
    )
    with tempfile.TemporaryDirectory(prefix="pdfscore-numbering-preview-") as temporary:
        temporary_root = Path(temporary)
        for kind, items in (drafts or {}).items():
            draft = temporary_root / "drafts" / f"{kind}.json"
            draft.parent.mkdir(exist_ok=True)
            draft.write_text(
                json.dumps({"schema_version": 1, "correction_type": kind, "items": items}),
                encoding="utf-8",
            )
            staging_paths[kind] = [draft]
        try:
            movement_input = _load_movement_boundary_input(
                normalized_handoff=normalized,
                package_root=package_root,
                source_config=source_config,
                preview_output_path=temporary_root / "movement_boundaries.json",
            )
        except (ValueError, OSError, KeyError, TypeError):
            if require_movement:
                raise
            # The structure view stays available; preview and apply report the problem.
            movement_input = ({"boundaries": []}, None, None)
        canonical_paths = canonicalize_manual_correction_outputs(
            temporary_root / "corrections",
            overwrite=True,
            staging_paths=staging_paths,
            defer_targets=True,
        )
        _merge_existing_override_inputs(
            canonical_paths=canonical_paths,
            existing_override_inputs=existing,
            staging_paths=staging_paths,
        )
        yield SimpleNamespace(
            normalized=normalized,
            package_root=package_root,
            source_manifest=source_manifest,
            source_root=source_root,
            source_config=source_config,
            staging_paths=staging_paths,
            canonical_paths=canonical_paths,
            movement_input=movement_input,
            temporary_root=temporary_root,
        )


def _prepare_saved_page(inputs, page, cache):
    page_index = int(page["page_number"]) - 1
    manifest_page = _manifest_pages_by_id(inputs.source_manifest).get(str(page["page_id"]))
    if manifest_page is None:
        raise ValueError("Page is missing from the source manifest")
    canonical = json.loads(inputs.canonical_paths["measure_overrides"].read_text(encoding="utf-8"))
    return prepare_page_correction(
        page=page,
        manifest_page=manifest_page,
        package_root=inputs.package_root,
        source_root=inputs.source_root,
        source_config=inputs.source_config,
        page_barlines=[
            item
            for item in _current_barline_overrides(inputs.staging_paths)
            if int(item.get("page", -1)) == page_index
        ],
        user_items={
            kind: _page_items(items, page_index)
            for kind, items in _read_user_items(inputs.staging_paths).items()
        },
        legacy_overrides=normalise_measure_overrides(canonical),
        movement_boundaries=inputs.movement_input[0],
        rebuild_cache=cache,
    )


def describe_page_structure(
    handoff_path: str | Path, page_index: int, items: dict | None = None, cache: dict | None = None
) -> dict:
    """Corrected measure layout of one page and where its corrections apply.

    Barline corrections are the saved ones. ``items`` may supply the reviewer's current
    measure-level items so that unsaved edits resolve against the same structure. This
    rebuilds geometry only: it runs no recognition and writes nothing to the package.
    """
    with _retained_inputs(handoff_path, drafts=items, require_movement=False) as inputs:
        page = next(
            (
                entry
                for entry in inputs.normalized["pages"]
                if int(entry["page_number"]) - 1 == page_index
            ),
            None,
        )
        if page is None:
            raise ValueError("Unknown page")
        state = _prepare_saved_page(inputs, page, cache)
        source_systems = {
            corrected: source
            for source, corrected in map_systems(
                state["source_base"], state["corrected_base"]
            ).items()
            if corrected is not None
        }
        automatic = {
            (item["system"], item["measure"]): int(item.get("skip", 0))
            for item in state["auto_without_manual"]
        }
        measures = []
        for box in measure_boxes(state["corrected_base"]):
            key = (box["system"], box["measure"])
            auto = None
            if (page_index, *key) in state["mmr_pending_keys"]:
                auto = {"state": "pending"}
            elif key in automatic:
                auto = {"state": "recognized", "skip": automatic[key]}
            measures.append(
                {
                    "system": key[0],
                    "measure": key[1],
                    "bbox": box["bbox"],
                    "source_system": source_systems.get(key[0]),
                    "auto": auto,
                }
            )
        return {
            "page": page_index,
            "structure_changed": state["barline_changed"],
            "measures": measures,
            "barlines": state["corrected_barlines"],
            "targets": state["targets"],
            "conflicts": state["conflicts"],
        }


def find_correction_conflicts(handoff_path: str | Path, cache: dict | None = None) -> list[dict]:
    """Saved corrections that need a decision before numbering can be applied."""
    conflicts: list[dict] = []
    with _retained_inputs(handoff_path) as inputs:
        changed = {
            int(item.get("page", -1)) for item in _current_barline_overrides(inputs.staging_paths)
        }
        changed.update(
            int(item.get("page", -1))
            for item in _read_user_items(inputs.staging_paths)[MMR_TYPE]
            if is_anchored(item)
        )
        for page in inputs.normalized["pages"]:
            if int(page["page_number"]) - 1 in changed:
                conflicts.extend(_prepare_saved_page(inputs, page, cache)["conflicts"])
    return conflicts


def _applied_spans(corrected_run: Path, page_id: str, page_index: int) -> dict:
    """Measure counts the corrected run applied, reviewer values after automatic ones."""
    spans = {}
    for path in (
        corrected_run / "intermediate" / page_id / "overrides_mmr.json",
        corrected_run / "review" / "applied_measure_overrides.json",
    ):
        if path.is_file():
            payload = json.loads(path.read_text(encoding="utf-8"))
            for item in normalise_measure_overrides(payload):
                if item.get("page") == page_index:
                    spans[(item.get("system"), item.get("measure"))] = 1 + int(item.get("skip", 0))
    return spans


def preview_numbering(handoff_path: str | Path) -> dict:
    """Preview saved package corrections through the production numbering consumer."""
    with _retained_inputs(handoff_path) as inputs:
        corrected_run = inputs.temporary_root / "corrected"
        corrected_run.mkdir()
        try:
            _run_retained_artifact_correction(
                normalized_handoff=inputs.normalized,
                package_root=inputs.package_root,
                source_manifest=inputs.source_manifest,
                source_root=inputs.source_root,
                source_config=inputs.source_config,
                canonical_paths=inputs.canonical_paths,
                staging_paths=inputs.staging_paths,
                new_run_dir=corrected_run,
                movement_boundary_input=inputs.movement_input,
            )
        except CorrectionConflictError as exc:
            return {
                "status": "blocked",
                "basis": "saved_review_corrections",
                "conflicts": exc.conflicts,
            }
        preview_pages = []
        for page in inputs.normalized.get("pages", []):
            page_id = str(page["page_id"])
            page_number = int(page["page_number"])
            output_path = corrected_run / "outputs" / page_id / "numbering_final.json"
            payload = json.loads(output_path.read_text(encoding="utf-8"))
            page_data = (payload.get("pages") or [payload])[0]
            spans = _applied_spans(corrected_run, page_id, page_number - 1)
            systems = []
            page_measures = []
            for system_index, system in enumerate(page_data.get("systems", [])):
                measures = system.get("measures", [])
                numbered = [
                    measure.get("number")
                    for measure in measures
                    if isinstance(measure, dict) and measure.get("number") is not None
                ]
                for measure_index, measure in enumerate(measures):
                    page_measures.append(
                        {
                            "system": system_index,
                            "measure": measure_index,
                            "bbox": measure.get("bbox"),
                            "number": measure.get("number"),
                            "span": spans.get((system_index, measure_index), 1),
                        }
                    )
                if numbered:
                    systems.append(
                        {
                            "system": system.get("index", system.get("system", system_index)),
                            "first_measure_number": numbered[0],
                            "measure_count": len(numbered),
                        }
                    )
            preview_pages.append(
                {
                    "page": page_number - 1,
                    "page_number": page["source_page_number_one_based"],
                    "page_id": page_id,
                    "systems": systems,
                    "measures": page_measures,
                }
            )
        return {
            "status": "provisional",
            "basis": "saved_review_corrections",
            "pages": preview_pages,
        }


class CorrectionApplication:
    def __init__(self, package, handoff: Path, *, publication_lock=None):
        self.package = package
        self.handoff = handoff.resolve()
        self.root = package.root / "application_runs"
        self.lock = Lock()
        self.publication_lock = publication_lock if publication_lock is not None else Lock()
        self.thread = None
        self.process_lock = None

    def _safe_root(self):
        if self.root.is_symlink() or self.root.resolve() != self.root:
            raise ValueError("Application output directory must stay in the review package")
        self.root.mkdir(exist_ok=True)

    def start(self):
        if not self.lock.acquire(blocking=False):
            raise ValueError("A corrected result is already being generated")
        apply_started = False
        attempt = None
        event = {}
        try:
            self._safe_root()
            descriptor = open_lock_file(self.root / ".apply.lock")
            self.process_lock = os.fdopen(descriptor, "r+")
            try:
                lock_exclusive_nonblocking(self.process_lock)
            except BlockingIOError as exc:
                raise ValueError(
                    "A corrected result is already being generated for this package"
                ) from exc
            with self.package.history.transaction(allow_apply=True):
                checkpoint = self.package.history.capture()
                identity = self.package.state.begin_apply()
                apply_started = True
                # A v1/v2 checkpoint reused after a job move matches only through the
                # same relocation proof that `capture()` accepted it with (#543).
                if not identity_matches(
                    self.package.history.get(checkpoint)["identity"],
                    self.package.state.capture_identities(),
                    self.package.state.relocated_identities(),
                ):
                    raise ValueError("Review changed while preparing application")
                attempt = self._allocate()
                event = {
                    "status": "running",
                    "checkpoint_id": checkpoint,
                    "identity": identity,
                    "started_at": now(),
                }
                self.package.history.application_record(attempt.name, event)
            response = self.package.state.snapshot()
            self.thread = Thread(
                target=self._run, args=(identity, checkpoint, attempt, event), daemon=True
            )
            self.thread.start()
            return response
        except Exception as exc:
            if apply_started:
                self._fail_apply(exc, attempt, event)
            if self.process_lock is not None:
                self.process_lock.close()
                self.process_lock = None
            self.lock.release()
            raise

    def _allocate(self):
        # Stable monotonic names, including failed attempts; never reuse an existing run.
        number = 1
        while True:
            attempt = self.root / f"attempt_{number:04d}"
            try:
                attempt.mkdir()
                return attempt
            except FileExistsError:
                number += 1

    def _fail_apply(self, error, attempt, event):
        LOGGER.exception("Corrected PDF generation failed", exc_info=error)
        safe_message = safe_recorded_error(
            error,
            "Could not generate the corrected PDF",
            forbidden_roots=(self.package.root, self.package.root.parent),
        )
        self.package.state.fail_apply(safe_message)
        if attempt is not None:
            try:
                self.package.history.application_record(
                    attempt.name,
                    {
                        **event,
                        "status": "failed",
                        "finished_at": now(),
                        "error": safe_message[:500],
                    },
                )
            except (OSError, ValueError):
                # The package error remains authoritative if journal storage fails.
                pass

    def _run(self, identity, checkpoint, attempt, event):
        try:
            review = attempt / "input_review"
            self.package.history.materialize(checkpoint, review)
            payload = json.loads(
                (review / "manual_correction_input.json").read_text(encoding="utf-8")
            )
            if not self.package.history.get(checkpoint).get("source_context"):
                manifest = _resolve_source_manifest_path(payload, self.package.root)
                payload["source_manifest"] = str(manifest)
            # An identical checkpoint may be reused after only the name changed, so the
            # job's current name, not the one retained with that checkpoint, decides here.
            current_handoff = json.loads(self.handoff.read_text(encoding="utf-8"))
            if "output_name" in current_handoff:
                payload["output_name"] = current_handoff["output_name"]
            else:
                payload.pop("output_name", None)
            if not (isinstance(payload.get("output_name"), str) and payload["output_name"].strip()):
                final_dir = self.package.root.parent / "final"
                if final_dir.is_dir():
                    from src.pipeline.review.final_output import (
                        _is_usable_artifact_root_name,
                        _sanitize_output_name,
                    )

                    final_pdfs = sorted(
                        path
                        for path in final_dir.glob("*_score_numbered.pdf")
                        if path.is_file() and not path.is_symlink()
                    )
                    if len(final_pdfs) == 1:
                        recovered_name = _sanitize_output_name(final_pdfs[0].name, fallback="")
                        if (
                            recovered_name
                            and _is_usable_artifact_root_name(recovered_name)
                            and recovered_name.lower() != "score"
                        ):
                            payload["output_name"] = recovered_name
            snapshot_handoff = review / "manual_correction_input.json"
            snapshot_handoff.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            if self.package.state.capture_identity() != identity:
                raise ValueError("Review inputs changed while preparing the corrected run")
            provenance = {
                **identity,
                "source_handoff": str(self.handoff),
                "snapshot_handoff": str(snapshot_handoff),
                "checkpoint_id": checkpoint,
            }
            (attempt / "consumed_inputs.json").write_text(
                json.dumps(provenance, indent=2) + "\n", encoding="utf-8"
            )
            resume = payload.get("resume")
            annotated_source = payload.get("annotated_source")
            use_number_layer = bool(resume) or (
                isinstance(annotated_source, dict)
                and annotated_source.get("has_annotations") is True
            )
            run = apply_corrections_and_rerun(
                snapshot_handoff,
                output_root=attempt,
                run_id="corrected",
                overwrite=False,
                generate_final_pdf=not use_number_layer,
            )
            layer_identity = {}
            if use_number_layer:
                from src.pipeline.review.final_output import _derive_output_name
                from src.pipeline.review.number_layer import records_from_run, write_number_layer
                from tools.review_correction.history import package_path

                if resume:
                    annotated = package_path(review, resume["input_pdf"])
                    if hashlib.sha256(annotated.read_bytes()).hexdigest() != resume["input_sha256"]:
                        raise ValueError("Annotated input changed after resume")
                    if resume.get("background_pdf"):
                        annotated = package_path(review, resume["background_pdf"])
                        if (
                            hashlib.sha256(annotated.read_bytes()).hexdigest()
                            != resume["background_sha256"]
                        ):
                            raise ValueError("Normalized annotated background changed after resume")
                else:
                    annotated = attempt / "retained" / "source.pdf"
                    expected_sha = annotated_source.get("source_sha256")
                    if (
                        annotated.is_symlink()
                        or not annotated.is_file()
                        or not isinstance(expected_sha, str)
                        or hashlib.sha256(annotated.read_bytes()).hexdigest() != expected_sha
                    ):
                        raise ValueError("Original annotated PDF provenance is missing or changed")
                final_dir = run / "final"
                final_dir.mkdir(exist_ok=True)
                output_name = _derive_output_name(
                    None, json.loads(snapshot_handoff.read_text(encoding="utf-8"))
                )
                numbered = final_dir / f"{output_name}_score_numbered.pdf"
                write_number_layer(
                    annotated, annotated, records_from_run(snapshot_handoff, run), numbered
                )
                sidecar = numbered.with_suffix(".layer.json")
                layer_identity = {
                    "number_layer_sidecar": str(sidecar.resolve()),
                    "number_layer_sidecar_sha256": hashlib.sha256(sidecar.read_bytes()).hexdigest(),
                }
                if resume:
                    layer_identity.update(
                        {
                            "resume_checkpoint_id": resume["checkpoint_id"],
                            "resume_input_sha256": resume["input_sha256"],
                            "removed_returned_number_count": (resume.get("roundtrip") or {}).get(
                                "removed_number_count", 0
                            ),
                        }
                    )
                else:
                    layer_identity["annotated_source_sha256"] = expected_sha
                summary_path = run / "review/correction_summary.json"
                report = json.loads(summary_path.read_text(encoding="utf-8"))
                report["final_pdf"] = str(numbered.resolve())
                summary_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
            summary = json.loads(
                (run / "review" / "correction_summary.json").read_text(encoding="utf-8")
            )
            final = Path(summary.get("final_pdf") or "").resolve()
            if not final.is_file() or (run / "final").resolve() not in final.parents:
                raise ValueError("The corrected final PDF was not generated")
            data = final.read_bytes()
            if not data.startswith(b"%PDF-"):
                raise ValueError("The corrected output is not a PDF")
            movement_inputs = {
                rel: hashlib.sha256((review / rel).read_bytes()).hexdigest()
                for page in self.package.pages
                if (rel := page.get("movement_boundary_resolved_output"))
                and (review / rel).is_file()
            }
            self.package.history.validate_dependencies(checkpoint)
            with self.publication_lock:
                result = self.package.state.finish_apply(
                    {
                        **identity,
                        "source_handoff": str(self.handoff),
                        "checkpoint_id": checkpoint,
                        "consumed_inputs": str(attempt / "consumed_inputs.json"),
                        "movement_review_inputs": movement_inputs,
                        **layer_identity,
                    },
                    corrected_run=str(run.resolve()),
                    final_pdf=str(final),
                    final_pdf_sha256=hashlib.sha256(data).hexdigest(),
                )
                self.package.history.application_record(
                    attempt.name,
                    {**event, "status": "succeeded", "finished_at": now(), "result": result},
                )
        except Exception as exc:
            with self.publication_lock:
                self._fail_apply(exc, attempt, event)
        finally:
            if self.process_lock is not None:
                self.process_lock.close()
                self.process_lock = None
            self.lock.release()

    def result(self):
        result = self.package.state.snapshot()["package"]["last_successful_result"]
        if not result:
            raise ValueError("No corrected final PDF has been generated")
        self._safe_root()
        # Resolved inside the current package: the job may have moved since (#543).
        final = recorded_package_file(self.package.root, result, "final_pdf")
        if final.resolve() != final or self.root not in final.parents or not final.is_file():
            raise ValueError("The corrected final PDF is unavailable")
        if hashlib.sha256(final.read_bytes()).hexdigest() != result["final_pdf_sha256"]:
            raise ValueError("The corrected final PDF changed after generation")
        if result.get("number_layer_sidecar"):
            sidecar = recorded_package_file(self.package.root, result, "number_layer_sidecar")
            if (
                sidecar.resolve() != sidecar
                or sidecar.parent != final.parent
                or hashlib.sha256(sidecar.read_bytes()).hexdigest()
                != result["number_layer_sidecar_sha256"]
            ):
                raise ValueError("The validated numbering sidecar changed")
        return final
