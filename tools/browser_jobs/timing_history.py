"""Best-effort, local-only measurements for comparable completed PDF jobs."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path

from src.pipeline.engine_input_safety import ValidatedPdfMetadata
from tools.review_correction.history import atomic_bytes, encoded, package_path

SCHEMA = 1
FILENAME = "timing-history.json"
MAX_RECORDS = 50
MAX_BYTES = 64 * 1024
DIGEST = re.compile(r"[0-9a-f]{64}")
logger = logging.getLogger(__name__)


def runtime_identity() -> str | None:
    """Identify the actual single-GPU distribution; unknown runtimes abstain."""
    source = os.environ.get("PDFSCORE_HOST_SOURCE_COMMIT")
    build = os.environ.get("PDFSCORE_DOCKER_IMAGE_ID") or os.environ.get(
        "PDFSCORE_ESTIMATE_RUNTIME"
    )
    if not source or not build:
        return None
    try:
        gpu = [
            line.strip()
            for line in subprocess.check_output(
                ["nvidia-smi", "--query-gpu=uuid,driver_version", "--format=csv,noheader"],
                stdin=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3,
            ).splitlines()
            if line.strip()
        ]
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    if len(gpu) != 1 or not re.fullmatch(r"GPU-[a-fA-F0-9-]+, [0-9.]+", gpu[0]):
        return None
    fields = [os.name, source, build, gpu[0]]
    fields.extend(
        os.environ.get(key, "")
        for key in (
            "CUDA_VISIBLE_DEVICES",
            "PDFSCORE_SR_COMPILER_CACHE",
            "TORCHINDUCTOR_CACHE_DIR",
            "TRITON_CACHE_DIR",
        )
    )
    return hashlib.sha256(encoded(fields)).hexdigest()


@dataclass(frozen=True)
class Workload:
    source: str
    config: str
    pages: int
    pixels: int
    max_page_pixels: int

    @classmethod
    def validated(cls, meta: ValidatedPdfMetadata, config: str) -> Workload:
        return cls(
            meta.sha256,
            config,
            len(meta.pages),
            meta.total_render_pixels,
            max(page.render_pixels for page in meta.pages),
        )

    def distance(self, other: Workload) -> float:
        if self.config != other.config:
            return math.inf
        return max(
            max(left, right) / min(left, right)
            for left, right in zip(
                (self.pages, self.pixels / self.pages, self.max_page_pixels),
                (other.pages, other.pixels / other.pages, other.max_page_pixels),
            )
        )


@dataclass(frozen=True)
class TimingRecord:
    workload: Workload
    session_first: bool
    durations: tuple[float, ...]


class TimingHistory:
    def __init__(self, directory: Path, runtime: str | None, stage_count: int):
        self.directory = directory
        self.runtime = runtime
        self.stage_count = stage_count
        self.records = self._load() if runtime else []

    def _load(self) -> list[TimingRecord]:
        try:
            path = package_path(self.directory, FILENAME)
            if not path.is_file():
                return []
            with path.open("rb") as stream:
                raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES:
                raise ValueError("Oversized timing history")
            data = json.loads(raw)
            if (
                type(data["schema"]) is not int
                or data["schema"] != SCHEMA
                or data["runtime"] != self.runtime
            ):
                return []
            if not isinstance(data["records"], list) or len(data["records"]) > MAX_RECORDS:
                raise ValueError("Invalid timing history")
            return [self._decode(item) for item in data["records"]]
        except (OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
            logger.warning("Could not load local timing history; estimates will relearn.")
            return []

    def _decode(self, item: dict) -> TimingRecord:
        workload = Workload(**item["workload"])
        phase = item["session_first"]
        times = item["durations"]
        if not (
            DIGEST.fullmatch(workload.source)
            and DIGEST.fullmatch(workload.config)
            and all(
                type(n) is int and 0 < n <= 1_000_000_000
                for n in (
                    workload.pages,
                    workload.pixels,
                    workload.max_page_pixels,
                )
            )
            and workload.max_page_pixels <= workload.pixels
            and type(phase) is bool
            and isinstance(times, list)
            and len(times) == self.stage_count
            and all(type(t) in (int, float) and math.isfinite(t) and 0 <= t <= 86400 for t in times)
            and sum(times) > 0
        ):
            raise ValueError("Invalid timing record")
        return TimingRecord(workload, phase, tuple(times))

    def references(self, workload: Workload) -> tuple[tuple[tuple[float, ...], ...], bool]:
        # Prefer the newest comparable observation per score. Use distinct scores
        # even if a user submits the same PDF with different page selections.
        seen = {workload.source}
        matches = []
        for record in reversed(self.records):
            source = record.workload.source
            distance = workload.distance(record.workload)
            if source not in seen and distance <= 1.5:
                matches.append((distance, record))
                seen.add(source)
        matches.sort(key=lambda match: match[0])
        closest = [record for _, record in matches[:3]]
        samples = tuple(record.durations for record in closest)
        includes_startup = {record.session_first for record in closest} == {True, False}
        return samples, includes_startup

    def add(self, record: TimingRecord) -> None:
        if self.runtime is None:
            return
        try:
            self._decode({**asdict(record), "durations": list(record.durations)})
            self.records = [*self.records, record][-MAX_RECORDS:]
            path = package_path(self.directory, FILENAME)
            atomic_bytes(
                path,
                encoded(
                    {
                        "schema": SCHEMA,
                        "runtime": self.runtime,
                        "records": [asdict(r) for r in self.records],
                    }
                ),
            )
        except (OSError, ValueError, TypeError, OverflowError):
            logger.warning("Could not save local timing history; job completion is unaffected.")
