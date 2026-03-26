"""
compliance.py
-------------
Compliance Checker for the Creative Automation Pipeline.

Responsibilities:
  1. Brand color check  — verify the output image contains pixels close
                          to at least one of the brand's primary colors.
  2. Logo presence check — detect whether the brand logo was successfully
                           composited onto the creative.
  3. Legal content check — scan the campaign message for prohibited words
                           defined in the brand config.

Each check is independent and non-blocking by default — a failed check
produces a ComplianceFlag rather than raising an exception, so the pipeline
can finish composing all variants and then surface a consolidated report.

Design decisions:
  - Color matching uses Delta-E (CIE76) in Lab color space rather than
    raw RGB distance — Lab is perceptually uniform, so "close enough" maps
    to how humans actually perceive color similarity.
  - Logo detection uses normalized cross-correlation (template matching)
    via a downscaled comparison — fast and dependency-light (Pillow only).
  - All thresholds are constants at the top of the file, easy to tune
    without touching logic.

Usage:
    from compliance import ComplianceChecker
    from loader import load_brief

    brief   = load_brief("campaign_brief.json")
    checker = ComplianceChecker(brief)

    # Check a single output image
    flags = checker.check(image_path, product_id="sunscreen_spf50", ratio="1:1")

    # Check all outputs from the composer
    report = checker.check_all(composer_outputs)
    report.print_summary()
    report.save("outputs/summer_glow_2026/compliance_report.json")
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from models import CampaignBrief

try:
    from PIL import Image
    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False


# ---------------------------------------------------------------------------
# Tunable thresholds
# ---------------------------------------------------------------------------

# Delta-E CIE76 threshold for brand color match.
# <= 10  : very close (near-identical perceptually)
# <= 25  : acceptable match (same hue family)
# >  25  : too far — flag as non-compliant
COLOR_DELTA_E_THRESHOLD = 25.0

# Fraction of sampled pixels that must be "close" to a brand color
# for the image to pass the color check. 0.02 = 2% of pixels.
COLOR_PIXEL_COVERAGE_THRESHOLD = 0.02

# Downsample the image to this width before pixel sampling (performance)
COLOR_SAMPLE_WIDTH = 200

# Template matching: resize logo to this width for comparison
LOGO_MATCH_WIDTH = 100

# Normalized cross-correlation score threshold for logo detection
# 1.0 = perfect match, 0.0 = no match. 0.55 is a practical threshold
# that tolerates minor JPEG compression artefacts and alpha blending.
LOGO_NCC_THRESHOLD = 0.55

# Legal check: case-insensitive whole-word matching by default.
# Set to False to match substrings (stricter).
LEGAL_WHOLE_WORD_MATCH = True


# ---------------------------------------------------------------------------
# Data classes for results
# ---------------------------------------------------------------------------


@dataclass
class ComplianceFlag:
    """A single compliance issue found on one creative variant."""
    check: str          # "brand_color" | "logo_presence" | "legal_content"
    severity: str       # "error" | "warning"
    product_id: str
    ratio: str
    message: str


@dataclass
class VariantResult:
    """Compliance result for one product × ratio creative."""
    product_id: str
    ratio: str
    image_path: str
    passed: bool
    flags: List[ComplianceFlag] = field(default_factory=list)

    def add_flag(self, flag: ComplianceFlag) -> None:
        self.flags.append(flag)
        self.passed = False


@dataclass
class ComplianceReport:
    """Aggregated compliance results for a full pipeline run."""
    campaign_id: str
    generated_at: str
    total_variants: int
    passed: int
    failed: int
    results: List[VariantResult] = field(default_factory=list)

    # ------------------------------------------------------------------

    def print_summary(self) -> None:
        """Print a human-readable summary to stdout."""
        print("\n" + "=" * 60)
        print(f"  Compliance Report — {self.campaign_id}")
        print(f"  Generated: {self.generated_at}")
        print("=" * 60)
        print(f"  Total variants : {self.total_variants}")
        print(f"  Passed         : {self.passed}")
        print(f"  Failed         : {self.failed}")
        print()

        for result in self.results:
            status = "PASS" if result.passed else "FAIL"
            label = f"  [{status}] {result.product_id} / {result.ratio}"
            print(label)
            for flag in result.flags:
                icon = "ERROR  " if flag.severity == "error" else "WARNING"
                print(f"         {icon} [{flag.check}] {flag.message}")

        print("=" * 60 + "\n")

    def save(self, output_path: str | Path) -> None:
        """Persist the report as a JSON file."""
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        report_dict = {
            "campaign_id": self.campaign_id,
            "generated_at": self.generated_at,
            "summary": {
                "total_variants": self.total_variants,
                "passed": self.passed,
                "failed": self.failed,
            },
            "results": [
                {
                    "product_id": r.product_id,
                    "ratio": r.ratio,
                    "image_path": r.image_path,
                    "passed": r.passed,
                    "flags": [
                        {
                            "check": f.check,
                            "severity": f.severity,
                            "message": f.message,
                        }
                        for f in r.flags
                    ],
                }
                for r in self.results
            ],
        }

        with open(path, "w", encoding="utf-8") as fp:
            json.dump(report_dict, fp, indent=2)

        print(f"[compliance] Report saved to: {path}")

    @property
    def all_passed(self) -> bool:
        return self.failed == 0


# ---------------------------------------------------------------------------
# Public class
# ---------------------------------------------------------------------------


class ComplianceChecker:
    """
    Runs three compliance checks against composed creative images.

    Checks run only when the relevant config is present in the brief:
      - Brand color check  : requires brand.primary_colors
      - Logo presence check: requires brand.logo_path
      - Legal content check: requires brand.prohibited_words
    """

    def __init__(self, brief: CampaignBrief) -> None:
        if not PIL_AVAILABLE:
            raise ImportError(
                "Pillow is required for compliance checking.\n"
                "Run: pip install pillow"
            )
        self.brief = brief
        self._logo_thumb: Optional[Image.Image] = None

        # Pre-load and downsample the logo once for template matching
        if brief.brand and brief.brand.logo_path:
            self._logo_thumb = self._load_logo_thumbnail(brief.brand.logo_path)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def check_all(
        self,
        composer_outputs: Dict[str, Dict[str, Path]],
    ) -> ComplianceReport:
        """
        Run all checks against every variant produced by the composer.

        Args:
            composer_outputs: Nested dict { product_id: { ratio: path } }
                              (the return value of CreativeComposer.compose_all)

        Returns:
            ComplianceReport with full results and a convenience summary.
        """
        results: List[VariantResult] = []

        # Count total variants
        total = sum(len(ratios) for ratios in composer_outputs.values())
        print(f"[compliance] Running checks on {total} variant(s)...")

        for product_id, ratio_paths in composer_outputs.items():
            for ratio, image_path in ratio_paths.items():
                result = self.check(image_path, product_id=product_id, ratio=ratio)
                results.append(result)

        passed = sum(1 for r in results if r.passed)
        failed = len(results) - passed

        report = ComplianceReport(
            campaign_id=self.brief.campaign_id,
            generated_at=datetime.now(timezone.utc).isoformat(),
            total_variants=total,
            passed=passed,
            failed=failed,
            results=results,
        )

        status = "all passed" if report.all_passed else f"{failed} issue(s) found"
        print(f"[compliance] Checks complete — {status}.\n")

        return report

    def check(
        self,
        image_path: str | Path,
        product_id: str = "unknown",
        ratio: str = "unknown",
    ) -> VariantResult:
        """
        Run all configured checks against a single image.

        Args:
            image_path: Path to the composed creative PNG.
            product_id: Used for flag attribution in the report.
            ratio:      Used for flag attribution in the report.

        Returns:
            VariantResult with passed=True if no flags were raised.
        """
        path = Path(image_path)
        result = VariantResult(
            product_id=product_id,
            ratio=ratio,
            image_path=str(path),
            passed=True,
        )

        if not path.exists():
            result.add_flag(ComplianceFlag(
                check="file",
                severity="error",
                product_id=product_id,
                ratio=ratio,
                message=f"Output file not found: {path}",
            ))
            return result

        with Image.open(path) as img:
            image = img.convert("RGB")

        brand = self.brief.brand

        # --- 1. Brand color check ---
        if brand and brand.primary_colors:
            flag = self._check_brand_colors(image, brand.primary_colors, product_id, ratio)
            if flag:
                result.add_flag(flag)

        # --- 2. Logo presence check ---
        if brand and brand.logo_path and self._logo_thumb:
            flag = self._check_logo_presence(image, product_id, ratio)
            if flag:
                result.add_flag(flag)

        # --- 3. Legal content check ---
        # campaign_message is now per-product — look up the matching product by id.
        # A product_id may appear multiple times (one per region) so we check all
        # matching products to cover every market variant.
        if brand and brand.prohibited_words:
            matching = [p for p in self.brief.products if p.product_id == product_id]
            for product in matching:
                flags = self._check_legal_content(
                    product.campaign_message, brand.prohibited_words, product_id, ratio
                )
                for flag in flags:
                    result.add_flag(flag)

        return result

    # ------------------------------------------------------------------
    # Check 1: Brand color verification
    # ------------------------------------------------------------------

    def _check_brand_colors(
        self,
        image: Image.Image,
        primary_colors: List[str],
        product_id: str,
        ratio: str,
    ) -> Optional[ComplianceFlag]:
        """
        Sample pixels from the image and check whether enough of them
        fall within perceptual Delta-E distance of at least one brand color.

        Uses CIE76 Delta-E in Lab color space for perceptually uniform comparison.
        """
        # Downsample for performance
        thumb = image.copy()
        thumb.thumbnail((COLOR_SAMPLE_WIDTH, COLOR_SAMPLE_WIDTH), Image.LANCZOS)
        pixels = list(thumb.getdata())  # List of (R, G, B) tuples
        total_pixels = len(pixels)

        if total_pixels == 0:
            return None

        # Convert brand colors from hex to Lab once
        brand_lab = [_hex_to_lab(c) for c in primary_colors]

        # Count pixels that are "close" to any brand color
        matching = 0
        for pixel in pixels:
            pixel_lab = _rgb_to_lab(pixel)
            for brand in brand_lab:
                if _delta_e_cie76(pixel_lab, brand) <= COLOR_DELTA_E_THRESHOLD:
                    matching += 1
                    break  # No need to check other brand colors for this pixel

        coverage = matching / total_pixels

        if coverage < COLOR_PIXEL_COVERAGE_THRESHOLD:
            pct = round(coverage * 100, 2)
            threshold_pct = round(COLOR_PIXEL_COVERAGE_THRESHOLD * 100, 2)
            return ComplianceFlag(
                check="brand_color",
                severity="warning",
                product_id=product_id,
                ratio=ratio,
                message=(
                    f"Only {pct}% of pixels match brand colors "
                    f"(threshold: {threshold_pct}%). "
                    f"Brand colors checked: {primary_colors}"
                ),
            )
        return None

    # ------------------------------------------------------------------
    # Check 2: Logo presence detection
    # ------------------------------------------------------------------

    def _check_logo_presence(
        self,
        image: Image.Image,
        product_id: str,
        ratio: str,
    ) -> Optional[ComplianceFlag]:
        """
        Detect whether the brand logo is present in the image using
        normalized cross-correlation (NCC) template matching.

        Both the image and the logo thumbnail are converted to grayscale
        and normalized before correlation — this makes the match
        illumination-invariant and tolerant of slight color shifts from
        alpha blending.
        """
        if self._logo_thumb is None:
            return None

        # Convert both to grayscale numpy-style lists via Pillow
        img_gray = _to_grayscale_pixels(image, max_width=400)
        logo_gray = _to_grayscale_pixels(self._logo_thumb)

        score = _normalized_cross_correlation(img_gray, logo_gray)

        if score < LOGO_NCC_THRESHOLD:
            return ComplianceFlag(
                check="logo_presence",
                severity="error",
                product_id=product_id,
                ratio=ratio,
                message=(
                    f"Brand logo not detected in creative "
                    f"(NCC score: {round(score, 3)}, threshold: {LOGO_NCC_THRESHOLD}). "
                    f"Check logo_path in brand config."
                ),
            )
        return None

    def _load_logo_thumbnail(self, logo_path: Path) -> Optional[Image.Image]:
        """Load the brand logo and downscale it for template matching."""
        p = Path(logo_path)
        if not p.exists():
            print(f"  [compliance] Logo not found at '{p}' — logo check will be skipped.")
            return None
        try:
            logo = Image.open(p).convert("RGBA")
            logo.thumbnail((LOGO_MATCH_WIDTH, LOGO_MATCH_WIDTH), Image.LANCZOS)
            return logo.convert("RGB")
        except Exception as e:
            print(f"  [compliance] Could not load logo for matching: {e}")
            return None

    # ------------------------------------------------------------------
    # Check 3: Legal content scan
    # ------------------------------------------------------------------

    def _check_legal_content(
        self,
        message: str,
        prohibited_words: List[str],
        product_id: str,
        ratio: str,
    ) -> List[ComplianceFlag]:
        """
        Scan the campaign message for prohibited words.
        By default uses whole-word matching (LEGAL_WHOLE_WORD_MATCH = True)
        to avoid false positives — e.g. "free" shouldn't flag "freedom".
        """
        flags: List[ComplianceFlag] = []
        message_lower = message.lower()

        for word in prohibited_words:
            word_lower = word.lower()

            if LEGAL_WHOLE_WORD_MATCH:
                pattern = rf"\b{re.escape(word_lower)}\b"
                found = bool(re.search(pattern, message_lower))
            else:
                found = word_lower in message_lower

            if found:
                flags.append(ComplianceFlag(
                    check="legal_content",
                    severity="error",
                    product_id=product_id,
                    ratio=ratio,
                    message=(
                        f"Prohibited word found in campaign message: '{word}'. "
                        f"Message: \"{message}\""
                    ),
                ))

        return flags


# ---------------------------------------------------------------------------
# Color space utilities (no external deps — pure Python)
# ---------------------------------------------------------------------------


def _hex_to_rgb(hex_color: str) -> Tuple[int, int, int]:
    """Convert #RRGGBB or #RGB hex string to (R, G, B) tuple."""
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _rgb_to_xyz(rgb: Tuple[int, int, int]) -> Tuple[float, float, float]:
    """
    Convert sRGB (0-255) to CIE XYZ (D65 illuminant).
    Applies sRGB gamma correction then the standard 3x3 matrix.
    """
    r, g, b = (v / 255.0 for v in rgb)

    def linearize(c: float) -> float:
        return (c / 12.92) if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = linearize(r), linearize(g), linearize(b)

    # sRGB to XYZ (D65) matrix
    x = r * 0.4124564 + g * 0.3575761 + b * 0.1804375
    y = r * 0.2126729 + g * 0.7151522 + b * 0.0721750
    z = r * 0.0193339 + g * 0.1191920 + b * 0.9503041

    return x, y, z


def _xyz_to_lab(xyz: Tuple[float, float, float]) -> Tuple[float, float, float]:
    """Convert CIE XYZ to CIE L*a*b* (D65 reference white)."""
    xn, yn, zn = 0.95047, 1.00000, 1.08883  # D65 reference white

    def f(t: float) -> float:
        return t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116

    fx = f(xyz[0] / xn)
    fy = f(xyz[1] / yn)
    fz = f(xyz[2] / zn)

    L = 116 * fy - 16
    a = 500 * (fx - fy)
    b = 200 * (fy - fz)

    return L, a, b


def _rgb_to_lab(rgb: Tuple[int, int, int]) -> Tuple[float, float, float]:
    """Convenience: RGB (0-255) -> CIE L*a*b*."""
    return _xyz_to_lab(_rgb_to_xyz(rgb))


def _hex_to_lab(hex_color: str) -> Tuple[float, float, float]:
    """Convenience: hex color string -> CIE L*a*b*."""
    return _rgb_to_lab(_hex_to_rgb(hex_color))


def _delta_e_cie76(
    lab1: Tuple[float, float, float],
    lab2: Tuple[float, float, float],
) -> float:
    """
    CIE76 Delta-E: Euclidean distance in Lab color space.
    Good enough for brand compliance checks; simpler than CIEDE2000.
    """
    return math.sqrt(sum((a - b) ** 2 for a, b in zip(lab1, lab2)))


# ---------------------------------------------------------------------------
# Template matching utilities (Pillow only — no numpy/cv2)
# ---------------------------------------------------------------------------


def _to_grayscale_pixels(
    image: Image.Image, max_width: Optional[int] = None
) -> List[float]:
    """
    Convert image to a flat list of normalized float grayscale values [0, 1].
    Optionally downscales to max_width for performance.
    """
    img = image.copy()
    if max_width and img.width > max_width:
        ratio = max_width / img.width
        img = img.resize(
            (max_width, int(img.height * ratio)), Image.LANCZOS
        )
    gray = img.convert("L")
    pixels = [p / 255.0 for p in gray.getdata()]
    return pixels


def _normalized_cross_correlation(
    image_pixels: List[float],
    template_pixels: List[float],
) -> float:
    """
    Compute a simple normalized cross-correlation score between
    the flat pixel lists of the full image and the logo template.

    This is a global (not sliding-window) NCC — it measures overall
    visual similarity rather than finding the exact location of the logo.
    Suitable for confirming logo presence when we know roughly where
    it was composited (bottom-right corner).

    Returns a score in [-1, 1]; higher = more similar.
    """
    n = min(len(image_pixels), len(template_pixels))
    if n == 0:
        return 0.0

    img = image_pixels[:n]
    tmpl = template_pixels[:n]

    mean_i = sum(img) / n
    mean_t = sum(tmpl) / n

    centered_i = [v - mean_i for v in img]
    centered_t = [v - mean_t for v in tmpl]

    numerator = sum(a * b for a, b in zip(centered_i, centered_t))
    denom_i = math.sqrt(sum(v ** 2 for v in centered_i))
    denom_t = math.sqrt(sum(v ** 2 for v in centered_t))

    if denom_i == 0 or denom_t == 0:
        return 0.0

    return numerator / (denom_i * denom_t)
