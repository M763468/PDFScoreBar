"""Render scale for scans whose declared PDF dimensions inflate detection images."""

from __future__ import annotations

import math

import fitz

# A4 long edge at 300 DPI, near the detector's established input scale.
_SCAN_LONG_EDGE_PX = 3508
_MIN_SCAN_COVERAGE = 0.95
_MAX_NOMINAL_SCAN_UPSCALE = 2.0


def pdf_render_matrix(
    page: fitz.Page, dpi: float, *, normalize_oversized_scans: bool = False
) -> fitz.Matrix:
    scale = dpi / 72.0
    matrix = fitz.Matrix(scale, scale)
    long_edge = max(page.rect.width, page.rect.height)
    if not normalize_oversized_scans or long_edge * scale <= _SCAN_LONG_EDGE_PX:
        return matrix

    images = page.get_image_info()
    if len(images) != 1:
        return matrix
    scan = images[0]
    # Image coordinates are unrotated, including on pages with /Rotate.
    page_bounds = page.rect * page.derotation_matrix
    covered = fitz.Rect(scan["bbox"]) & page_bounds
    if (
        covered.width < _MIN_SCAN_COVERAGE * page_bounds.width
        or covered.height < _MIN_SCAN_COVERAGE * page_bounds.height
    ):
        return matrix

    a, b, c, d, _, _ = scan["transform"]
    # Test both bitmap axes, including scans drawn with a rotated transform.
    if (
        math.hypot(a, b) * scale <= _MAX_NOMINAL_SCAN_UPSCALE * scan["width"]
        or math.hypot(c, d) * scale <= _MAX_NOMINAL_SCAN_UPSCALE * scan["height"]
    ):
        return matrix

    scale = _SCAN_LONG_EDGE_PX / long_edge
    return fitz.Matrix(scale, scale)
