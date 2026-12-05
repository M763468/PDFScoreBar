"""Thin local command adapter for the existing v1 PDF engine."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import uuid
from dataclasses import replace
from pathlib import Path

from src.pipeline.engine_contract import JobRequest, JobResult, JobStatus, OutputProfile
from src.pipeline.engine_executor import PipelineJobExecutor, record_publication_failure
from tools.review_correction.history import atomic_bytes


def _references_to(value, root: str) -> list[str]:
    """Strings that still mention ``root`` after relocation (embedded or unrelocated)."""
    if isinstance(value, dict):
        return [item for child in value.values() for item in _references_to(child, root)]
    if isinstance(value, list):
        return [item for child in value for item in _references_to(child, root)]
    if isinstance(value, str) and root in value:
        return [value]
    return []


def prepare_local_review(package: Path) -> str:
    """Bind a local user review to retained artifacts, preserving engine originals."""
    package = package.resolve()
    handoff = package / "review/manual_correction_input.json"
    payload = json.loads(handoff.read_text(encoding="utf-8"))
    job_id = payload["source_job_id"]
    if not isinstance(job_id, str) or Path(job_id).name != job_id or job_id in {".", ".."}:
        raise ValueError("Invalid source job identity")
    retained = package / ".engine-retained"
    original = retained / "runs" / job_id / "manifest.json"
    if not original.resolve().is_relative_to(package) or not original.is_file():
        raise ValueError("Local review requires its retained engine manifest")
    raw = original.read_bytes()
    source = json.loads(raw)
    old_run = Path(source["run_dir"])
    if (
        not old_run.is_absolute()
        or old_run.name != job_id
        or old_run.parent.name != "runs"
        or old_run.parent.parent.name != ".engine-work"
    ):
        raise ValueError("Unexpected retained engine work path")
    old_root = str(old_run.parent.parent)

    # Rewrite only absolute paths rooted at the former work directory. Every
    # numerical/config value and the original retained manifest remain intact.
    # Both separators are accepted because a Windows-native engine writes "\".
    separators = ("/", "\\")
    relocated: list[str] = []

    def relocate(value):
        if isinstance(value, dict):
            return {key: relocate(item) for key, item in value.items()}
        if isinstance(value, list):
            return [relocate(item) for item in value]
        if isinstance(value, str) and (
            value == old_root or any(value.startswith(old_root + sep) for sep in separators)
        ):
            rest = value[len(old_root) :].lstrip("/\\")
            target = retained.joinpath(*[part for part in re.split(r"[\\/]", rest) if part])
            relocated.append(str(target))
            return str(target)
        return value

    local = original.with_name("local_manifest.json")
    normalized = relocate(source)
    leftover = _references_to(normalized, old_root)
    relocated_run = retained / "runs" / job_id
    if not relocated or str(relocated_run) not in relocated or not relocated_run.is_dir():
        raise ValueError(
            f"Local review relocation is incomplete: relocated {len(relocated)} paths; "
            f"retained run present={relocated_run.is_dir()}"
        )
    if leftover:
        raise ValueError(
            f"Local review relocation left {len(leftover)} references to the former work root"
        )
    missing = [path for path in relocated if not Path(path).exists()]
    normalized["local_distribution_relocation"] = {
        "relocated_path_count": len(relocated),
        "missing_relocated_path_count": len(missing),
    }
    normalized["local_distribution_source"] = {
        "original_manifest_sha256": hashlib.sha256(raw).hexdigest(),
        "original_manifest": "manifest.json",
        "source_job_id": job_id,
    }
    # These files are written with LF on every platform, so a review prepared on Windows
    # has the same bytes (and digests) as on Linux (#535).
    local.write_text(json.dumps(normalized, indent=2) + "\n", encoding="utf-8", newline="\n")
    payload["source_manifest"] = "../" + local.relative_to(package).as_posix()
    if not (isinstance(payload.get("output_name"), str) and payload["output_name"].strip()):
        final_dir = package / "final"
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
    handoff.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )
    sha = hashlib.sha256(handoff.read_bytes()).hexdigest()
    result_path = package / "result.json"
    if result_path.is_file():
        result = json.loads(result_path.read_text(encoding="utf-8"))
        for artifact in result["artifacts"]:
            if artifact["reference"] == "review/manual_correction_input.json":
                artifact["sha256"] = sha
        result_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    return sha


def _windows_job_id() -> str:
    """Shorter job id for Windows: the id appears several times in internal paths, and
    MAX_PATH (260) applies to OpenCV/ONNX Runtime even when Python itself is long-path
    aware. 48 random bits keep collisions negligible for local per-user output roots."""
    return f"job-{uuid.uuid4().hex[:12]}"


def run_local_job(
    pdf: Path,
    output_root: Path,
    pages: list[int] | None = None,
    *,
    output_name: str | None = None,
    job_id_factory=None,
    on_progress=None,
    on_input_validated=None,
    executor_factory=None,
) -> JobResult:
    """Run one v1 job and publish its prepared local review once."""
    if job_id_factory is None and os.name == "nt":
        job_id_factory = _windows_job_id
    pdf = pdf.absolute()
    output_root = output_root.resolve()
    factory = executor_factory or PipelineJobExecutor
    executor = factory(
        input_root=pdf.parent,
        artifact_root=output_root,
        source_commit=os.environ.get("PDFSCORE_HOST_SOURCE_COMMIT"),
        **({"job_id_factory": job_id_factory} if job_id_factory is not None else {}),
        **({"on_input_validated": on_input_validated} if on_input_validated is not None else {}),
    )
    overrides: dict[str, object] = {}
    if pages:
        overrides["pages"] = pages
    if isinstance(output_name, str) and output_name.strip():
        overrides["output_name"] = output_name
    result = executor(
        JobRequest(
            input={"kind": "local_path", "reference": pdf.name},
            output_profile=OutputProfile.REVIEW,
            config_overrides=overrides,
        ),
        on_progress=on_progress,
    )
    output = output_root / result.job_id
    if output.is_symlink() or output.resolve().parent != output_root:
        raise ValueError("Job result directory must stay inside the output root")
    ready = result.status in {JobStatus.SUCCEEDED, JobStatus.REVIEW_REQUIRED}
    try:
        if ready:
            sha = prepare_local_review(output)
            result = replace(
                result,
                artifacts=tuple(
                    replace(artifact, sha256=sha)
                    if artifact.reference == "review/manual_correction_input.json"
                    else artifact
                    for artifact in result.artifacts
                ),
            )
        output.mkdir(parents=True, exist_ok=True)
        atomic_bytes(output / "result.json", (result.to_json() + "\n").encode("utf-8"))
    except Exception as exc:
        # A failed attempt already has the engine's own record; keep that one.
        if ready:
            record_publication_failure(output, job_id=result.job_id, exc=exc)
        raise
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pdf", type=Path, nargs="?")
    parser.add_argument("--prepare-review", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--pages", type=int, nargs="+")
    args = parser.parse_args()
    if args.prepare_review:
        prepare_local_review(args.prepare_review)
        return 0
    if args.pdf is None or args.output is None:
        parser.error("pdf and --output are required for a PDF job")
    result = run_local_job(args.pdf.resolve(), args.output, args.pages)
    print(result.to_json(include_debug_context=True))
    return 0 if result.status in {JobStatus.SUCCEEDED, JobStatus.REVIEW_REQUIRED} else 1


if __name__ == "__main__":
    raise SystemExit(main())
