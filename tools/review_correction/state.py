"""User-facing correction state derived from package and result content identities."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from src.common.file_lock import lock_exclusive_nonblocking, open_lock_file
from tools.review_correction.history import (
    IDENTITY_VERSION,
    canonical_manifest_identity,
    identity_matches,
    identity_record_version,
    now,
    package_path,
    retained_source_manifests,
    semantic_identity_digest,
)

SCHEMA_VERSION = 1
LOGGER = logging.getLogger(__name__)
STATE_FILENAME = ".correction_state.json"
# Handoff fields that name outputs without affecting what is computed from the review.
HANDOFF_OUTPUT_METADATA = frozenset({"output_name"})
CORRECTION_TYPES = (
    "mmr_measure_span",
    "measure_construction",
    "barline_construction",
    "movement_boundary",
)
LABELS = {
    "none": "No unrecorded edit",
    "pending": "Edit not recorded",
    "not_recorded": "No correction recorded",
    "recorded": "Correction recorded",
    "not_applied": "No corrected result yet",
    "current": "Corrected result is current",
    "stale": "Recorded corrections changed since this result",
    "applying": "Generating corrected result",
    "error": "Needs attention",
    "mixed": "Review has different correction states",
    "package_mixed": "Review has different correction states",
}


def _digest(value: Any) -> str:
    data = (
        value
        if isinstance(value, bytes)
        else json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    )
    return hashlib.sha256(data).hexdigest()


def _file_identity(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _semantic_handoff_identity(data: bytes | None) -> str | None:
    """Digest parsed handoff content without output metadata (identity v2).

    Content that is not a JSON object stays distinct through its exact bytes.
    """
    if data is None:
        return None
    try:
        payload = json.loads(data)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return _digest({"unparsed_handoff_sha256": hashlib.sha256(data).hexdigest()})
    return _digest({k: v for k, v in payload.items() if k not in HANDOFF_OUTPUT_METADATA})


class CorrectionState:
    """Track page/type edits and successful result provenance for one review package."""

    def __init__(self, root: Path, pages: list[dict], handoff_path: Path):
        self.root = root.resolve()
        self.pages = pages
        self.handoff_path = handoff_path.resolve()
        self.source_paths = {
            rel: (self.root / rel).resolve()
            for page in pages
            for field in (
                "image",
                "display_image",
                "numbering",
                "mmr",
                "barlines",
                "movement_boundary_evidence",
            )
            if (rel := page.get(field))
        }
        self.pending: dict[tuple[str, str], str] = {}
        self.record_errors: dict[tuple[str, str], str] = {}
        self.apply_error: str | None = None
        self.applying = False
        self.metadata_path = self.root / "corrections" / STATE_FILENAME
        if (self.root / "corrections").is_symlink():
            raise ValueError("Corrections directory must not be a symlink")
        if self.metadata_path.is_symlink():
            raise ValueError("Correction state metadata must not be a symlink")
        self._metadata = self._read_metadata()
        self._own_apply = False
        self._unpersisted_error = False
        self._sync_application()

    def _read_metadata(self) -> dict:
        path = self.metadata_path
        if not path.exists():
            return {"schema_version": SCHEMA_VERSION, "last_successful_result": None}
        if path.is_symlink() or not path.is_file():
            raise ValueError("Correction state metadata is not a regular file")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("Correction state metadata is invalid") from exc
        if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("Unsupported correction state metadata")
        if not isinstance(data.get("last_successful_result"), (dict, type(None))):
            raise ValueError("Invalid last successful result metadata")
        if data.get("last_successful_result") is not None:
            identity_record_version(data["last_successful_result"])
        if not isinstance(data.get("last_application"), (dict, type(None))):
            raise ValueError("Invalid application state metadata")
        return data

    def _sync_application(self):
        if self._own_apply or self._unpersisted_error:
            return
        self._metadata = self._read_metadata()
        last = self._metadata.get("last_application") or {}
        self.applying = False
        if last.get("status") == "running":
            # Hold the process lock while recovering. A separate server may
            # finish or start an application between the first read and lock.
            path = package_path(self.root, "application_runs/.apply.lock")
            path.parent.mkdir(exist_ok=True)
            descriptor = open_lock_file(path)
            with os.fdopen(descriptor, "r+") as stream:
                try:
                    lock_exclusive_nonblocking(stream)
                except BlockingIOError:
                    self.applying = True
                else:
                    self._metadata = self._read_metadata()
                    last = self._metadata.get("last_application") or {}
                    if last.get("status") == "running":
                        last = {
                            **last,
                            "status": "interrupted",
                            "error": "Previous PDF generation was interrupted",
                            "finished_at": now(),
                        }
                        self._metadata["last_application"] = last
                        try:
                            self._safe_write_metadata()
                        except Exception:
                            self._unpersisted_error = True
        self.apply_error = (
            last.get("error") if last.get("status") in {"failed", "interrupted"} else None
        )

    def _safe_write_metadata(self) -> None:
        path = self.metadata_path
        directory = path.parent
        if directory.is_symlink():
            raise ValueError("Corrections directory must not be a symlink")
        directory.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            raise ValueError("Correction state metadata must not be a symlink")
        fd, temporary = tempfile.mkstemp(prefix=".correction_state.", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self._metadata, stream, indent=2, ensure_ascii=False, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def _paths_for(self, page: dict, kind: str) -> list[Path]:
        rels = []
        rel = page.get("manual_outputs", {}).get(kind)
        if rel:
            rels.append(rel)
        if kind == "movement_boundary" and page.get("movement_boundary_resolved_output"):
            rels.append(page["movement_boundary_resolved_output"])
        corrections_root = self.root / "corrections"
        if corrections_root.is_symlink():
            raise ValueError("Corrections directory must not be a symlink")
        paths = []
        for rel in rels:
            raw_path = self.root / rel
            path = raw_path.resolve()
            if (
                raw_path.is_symlink()
                or path == corrections_root
                or corrections_root.resolve() not in path.parents
            ):
                raise ValueError("Correction output escapes review/corrections")
            paths.append(path)
        return paths

    def _path_for(self, page: dict, kind: str) -> Path | None:
        paths = self._paths_for(page, kind)
        return paths[0] if paths else None

    def _content_items(self, path: Path | None, kind: str) -> tuple[bool, list]:
        if path is None or not path.exists():
            return False, []
        if path.is_symlink() or not path.is_file():
            raise ValueError("Correction file is not a regular file")
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("correction_type") != kind:
            raise ValueError("Existing correction type does not match")
        items = value.get("items", [])
        if not isinstance(items, list):
            raise ValueError("Existing correction items must be a list")
        return True, items

    def _source_identity(self, rel: str) -> str | None:
        path = self.root / rel
        if path.resolve() != self.source_paths[rel] or self.root not in path.resolve().parents:
            raise ValueError("Declared source artifact changed its package path")
        return _file_identity(path)

    def capture_identity(self, version: int = IDENTITY_VERSION) -> dict:
        return self.capture_identities()[version]

    def capture_identities(self) -> dict[int, dict]:
        """Current identity under each rule stored records may use.

        Version 1 hashes the whole handoff file and must stay byte-for-byte reproducible for
        existing records. Version 2 excludes output metadata from the handoff. Version 3
        (#543) additionally hashes the source manifest without the job's absolute location
        (`canonical_manifest_identity`), so moving a job does not change it. The source and
        correction inputs are otherwise the same under every version.
        """
        return self._identities()[0]

    def relocated_identities(self):
        """v1/v2 identities of this package under each relocation-equivalent manifest.

        v1/v2 records hashed the source manifest's exact bytes, which a job move rewrites.
        A checkpoint retains the exact manifest bytes it was saved with. Each one whose
        location-independent identity equals the current manifest's differs only in the
        job location, so substituting its digest reproduces what v1/v2 would have recorded
        for the current, otherwise unchanged inputs. A record still has to match the whole
        identity; nothing is rewritten.
        """
        _, manifest = self._identities()
        if manifest is None:
            return
        current, canonical = manifest
        for data in retained_source_manifests(self.root / "history"):
            sha = hashlib.sha256(data).hexdigest()
            if sha != current and canonical_manifest_identity(data) == canonical:
                yield self._identities(manifest_sha256=sha)[0]

    def _identities(self, manifest_sha256: str | None = None):
        source_files: dict[str, str | None] = {}
        for page in self.pages:
            for field in (
                "image",
                "display_image",
                "numbering",
                "mmr",
                "barlines",
                "movement_boundary_evidence",
            ):
                rel = page.get(field)
                if rel:
                    source_files[rel] = self._source_identity(rel)
        if self.handoff_path.is_symlink():
            raise ValueError("Review handoff must not be a symlink")
        handoff_bytes = self.handoff_path.read_bytes() if self.handoff_path.is_file() else None
        try:
            handoff_data = json.loads(handoff_bytes)
        except (TypeError, ValueError):
            handoff_data = {}
        if not isinstance(handoff_data, dict):
            handoff_data = {}
        from src.pipeline.review.apply_corrections import _resolve_source_manifest_path

        manifest_path = _resolve_source_manifest_path(handoff_data, self.root)
        manifest = None
        if manifest_path.is_file():
            manifest_bytes = manifest_path.read_bytes()
            manifest = (
                hashlib.sha256(manifest_bytes).hexdigest(),
                canonical_manifest_identity(manifest_bytes),
            )
            source_files["source_manifest"] = manifest_sha256 or manifest[0]
        if handoff_data.get("resume"):
            source_files["resume_input_pdf"] = _file_identity(
                package_path(self.root, handoff_data["resume"]["input_pdf"])
            )
        if handoff_data.get("resume", {}).get("background_pdf"):
            source_files["resume_background_pdf"] = _file_identity(
                package_path(self.root, handoff_data["resume"]["background_pdf"])
            )
        correction_files: dict[str, Any] = {}
        for page in self.pages:
            page_id = str(page.get("page", page.get("name", page.get("page_id", ""))))
            for kind in CORRECTION_TYPES:
                paths = self._paths_for(page, kind)
                if not paths:
                    continue
                correction_files[f"{page_id}:{kind}"] = {
                    "files": [
                        {
                            "exists": path.exists(),
                            "content": _digest(json.loads(path.read_text(encoding="utf-8")))
                            if path.is_file()
                            else None,
                        }
                        for path in paths
                    ],
                }
        corrections = _digest(correction_files)
        source_v1 = _digest(
            {
                **source_files,
                self.handoff_path.name: None
                if handoff_bytes is None
                else hashlib.sha256(handoff_bytes).hexdigest(),
            }
        )
        semantic_handoff = _semantic_handoff_identity(handoff_bytes)
        source_v2 = _digest(
            {**source_files, "identity_version": 2, "semantic_handoff": semantic_handoff}
        )
        identities = {
            1: {
                "source_identity": source_v1,
                "corrections_identity": corrections,
                "identity": _digest({"source": source_v1, "corrections": corrections}),
            },
            2: {
                "identity_version": 2,
                "source_identity": source_v2,
                "corrections_identity": corrections,
                "identity": semantic_identity_digest(source_v2, corrections, 2),
            },
        }
        if manifest is not None:
            source_files["source_manifest"] = {"canonical": manifest[1]}
        source_v3 = _digest(
            {**source_files, "identity_version": 3, "semantic_handoff": semantic_handoff}
        )
        identities[3] = {
            "identity_version": 3,
            "source_identity": source_v3,
            "corrections_identity": corrections,
            "identity": semantic_identity_digest(source_v3, corrections, 3),
        }
        return identities, manifest

    def set_pending(self, page: object, kind: object, items: list) -> None:
        key = self._key(page, kind)
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError("Correction items must be objects")
        self.pending[key] = _digest(items)

    def clear_pending(self, page: object, kind: object) -> None:
        self.pending.pop(self._key(page, kind), None)

    def _key(self, page: object, kind: object) -> tuple[str, str]:
        key = (str(page), str(kind))
        if key[1] not in CORRECTION_TYPES or not any(
            self._path_for(config, key[1]) is not None
            and str(config.get("page", config.get("name", config.get("page_id", "")))) == key[0]
            for config in self.pages
        ):
            raise ValueError("Unknown page or correction type")
        return key

    def note_record_error(self, page: object, kind: object, error: str) -> None:
        self.record_errors[self._key(page, kind)] = str(error)[:500]

    def note_record_success(self, page: object, kind: object) -> None:
        key = self._key(page, kind)
        self.pending.pop(key, None)
        self.record_errors.pop(key, None)

    def begin_apply(self) -> dict:
        identity = self.capture_identity()
        snap = self.snapshot()
        if (
            self.applying
            or self.record_errors
            or any(state["edit_status"] == "pending" for state in snap["states"])
        ):
            raise ValueError("Resolve pending edits or errors before generating a corrected result")
        previous = self._metadata.get("last_application")
        self._metadata["last_application"] = {
            "status": "running",
            "identity": identity,
            "started_at": now(),
        }
        try:
            self._safe_write_metadata()
        except Exception:
            self._metadata["last_application"] = previous
            raise
        self._own_apply = True
        self._unpersisted_error = False
        self.applying = True
        self.apply_error = None
        return identity

    def finish_apply(
        self,
        identity: dict,
        *,
        corrected_run: str | None = None,
        final_pdf: str | None = None,
        final_pdf_sha256: str | None = None,
        result_identity: str | None = None,
    ) -> dict:
        current = self.capture_identity()
        if any(
            current.get(key) != identity.get(key)
            for key in ("source_identity", "corrections_identity")
        ):
            self.fail_apply("Review inputs changed while corrected result was generated")
            raise ValueError(self.apply_error)
        # Absolute paths stay as provenance of where the result was generated; runtime
        # lookups use the package-relative form, which survives a job move (#543).
        locations = {
            f"{key}_package_path": self._package_relative(value)
            for key, value in (
                ("corrected_run", corrected_run),
                ("final_pdf", final_pdf),
                ("number_layer_sidecar", identity.get("number_layer_sidecar")),
            )
            if value is not None and self._package_relative(value) is not None
        }
        result = {
            **identity,
            **locations,
            "result_identity": result_identity
            or _digest(
                {
                    "run": locations.get("corrected_run_package_path", corrected_run),
                    "final_pdf_sha256": final_pdf_sha256,
                    "consumed": identity["identity"],
                }
            ),
            "corrected_run": corrected_run,
            "final_pdf": final_pdf,
            "final_pdf_sha256": final_pdf_sha256,
        }
        previous = self._metadata.get("last_successful_result")
        previous_application = self._metadata.get("last_application")
        self._metadata["last_successful_result"] = result
        self._metadata["last_application"] = {
            **(previous_application or {}),
            "status": "succeeded",
            "finished_at": now(),
            "result_identity": result["result_identity"],
        }
        try:
            self._safe_write_metadata()
        except Exception:
            LOGGER.exception("Could not record corrected result identity")
            self._metadata["last_successful_result"] = previous
            self._metadata["last_application"] = previous_application
            self.fail_apply("Could not record corrected result identity")
            raise
        self.applying = False
        self._own_apply = False
        self.apply_error = None
        return result

    def _package_relative(self, value: str) -> str | None:
        """A result path inside this package as a package-relative path, else None."""
        path = Path(value)
        if not path.is_absolute() or not path.is_relative_to(self.root):
            return None
        relative = path.relative_to(self.root).as_posix()
        try:
            if package_path(self.root, relative).resolve() != path.resolve():
                return None
        except ValueError:
            return None
        return relative

    def fail_apply(self, error: str) -> None:
        self.applying = False
        self._own_apply = False
        self.apply_error = str(error)[:500]
        self._metadata["last_application"] = {
            **(self._metadata.get("last_application") or {}),
            "status": "failed",
            "error": self.apply_error,
            "finished_at": now(),
        }
        try:
            self._safe_write_metadata()
            self._unpersisted_error = False
        except Exception:
            self._unpersisted_error = True

    def snapshot(self) -> dict:
        self._sync_application()
        identities = self.capture_identities()
        current = identities[IDENTITY_VERSION]
        last = self._metadata.get("last_successful_result")
        matched = bool(last and identity_matches(last, identities, self.relocated_identities()))
        states = []
        counts = {
            "pending": 0,
            "recorded": 0,
            "not_recorded": 0,
            "current": 0,
            "stale": 0,
            "not_applied": 0,
            "applying": 0,
            "error": 0,
        }
        for page_config in self.pages:
            page_id = str(
                page_config.get("page", page_config.get("name", page_config.get("page_id", "")))
            )
            for kind in CORRECTION_TYPES:
                path = self._path_for(page_config, kind)
                if path is None:
                    continue
                _, items = self._content_items(path, kind)
                key = (page_id, kind)
                page_items = [item for item in items if str(item.get("page")) == page_id]
                pending = self.pending.get(key) is not None and self.pending[key] != _digest(
                    page_items
                )
                recording_status = "recorded" if page_items else "not_recorded"
                record_error = self.record_errors.get(key)
                application = (
                    "applying"
                    if self.applying
                    else "error"
                    if self.apply_error
                    else "current"
                    if matched
                    else "stale"
                    if last
                    else "not_applied"
                )
                state = {
                    "page": page_id,
                    "page_id": str(page_config.get("name", page_config.get("page_id", page_id))),
                    "correction_type": kind,
                    "edit_status": "pending" if pending else "none",
                    "recording_status": recording_status,
                    "application_status": application,
                    "source_identity": current["source_identity"],
                    "recorded_identity": _digest(page_items) if page_items else None,
                    "applied_identity": last.get("identity") if last else None,
                }
                if record_error:
                    state["recording_error"] = record_error
                if record_error or self.apply_error:
                    state["error"] = record_error or self.apply_error
                states.append(state)
                counts[recording_status] += 1
                counts["pending"] += int(pending)
                if application != "error":
                    counts[application] += 1
                if record_error or self.apply_error:
                    counts["error"] += 1
        statuses = {state["application_status"] for state in states}
        packages = {state["recording_status"] for state in states}
        package_status = (
            "error"
            if self.apply_error or self.record_errors
            else "mixed"
            if len(packages) > 1 or len(statuses) > 1
            else "pending"
            if counts["pending"]
            else next(iter(statuses), "not_applied")
        )
        return {
            "schema_version": SCHEMA_VERSION,
            "package": {
                "status": package_status,
                "counts": counts,
                "current_result": last if matched else None,
                "last_successful_result": last,
                "current_identity": current,
                "last_application": self._metadata.get("last_application"),
            },
            "states": states,
            "labels": LABELS,
        }
