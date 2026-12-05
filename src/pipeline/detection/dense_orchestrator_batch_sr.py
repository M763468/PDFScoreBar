"""Verified dense-route production orchestrator with dedicated batch SR."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any, Dict, List

from .dense_orchestrator import DetectorOrchestrator as BaseDetectorOrchestrator
from .maintained_profile_hybrid import BatchSRVerifiedProfileHybridDetector


class DetectorOrchestrator(BaseDetectorOrchestrator):
    """Keep the accepted dense route unchanged except for current-x4 SR scheduling."""

    def __init__(
        self,
        *,
        on_sr_completed: Callable[[], None] | None = None,
        on_source_page_completed: Callable[[int, int], None] | None = None,
        **kwargs: Any,
    ):
        super().__init__(**kwargs)
        self.on_sr_completed = on_sr_completed
        self.on_source_page_completed = on_source_page_completed

    def _run_hybrid_detection(self) -> Dict[str, Any]:
        detector_cls = BatchSRVerifiedProfileHybridDetector
        detector = detector_cls(
            det_cfg=self.det_cfg,
            images=self.images,
            run_id=self.run_id,
            project_root=Path(__file__).resolve().parents[3],
            dry_run=self.dry_run,
            skip_existing=self.skip_existing,
            in_memory_images=self.in_memory_images,
            profile_name=str(self.homr_profile),
            on_sr_completed=self.on_sr_completed,
            on_source_page_completed=self.on_source_page_completed,
        )
        return detector.run()


def run_detection_step(
    config: Dict[str, Any],
    images: List[Path],
    page_ids: List[str],
    run_id: str,
    run_dir: Path,
    *,
    dry_run: bool,
    in_memory_images: Dict[str, Any] | None = None,
    on_sr_completed: Callable[[], None] | None = None,
    on_source_page_completed: Callable[[int, int], None] | None = None,
) -> Dict[str, Any]:
    """Run the verified dense production detector with a dedicated all-pages SR phase."""
    if len(images) != len(page_ids):
        raise ValueError("images/page_ids length mismatch")
    orchestrator = DetectorOrchestrator(
        config=config,
        images=images,
        run_id=run_id,
        run_dir=run_dir,
        dry_run=dry_run,
        in_memory_images=in_memory_images,
        on_sr_completed=on_sr_completed,
        on_source_page_completed=on_source_page_completed,
    )
    return orchestrator.run_detection()
