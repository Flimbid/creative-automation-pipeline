"""
composer.py
-----------
Creative Composer for the Creative Automation Pipeline.

Responsibilities:
  1. Take a resolved hero image for each product.
  2. Resize + smart-crop it into each required aspect ratio (1:1, 9:16, 16:9, etc.).
  3. Overlay the campaign message text with brand font, color, and positioning.
  4. Optionally composite the brand logo onto each creative.
  5. Save each variant to the structured output folder:
       outputs/{campaign_id}/{product_id}/{ratio}/filename.png

Design decisions:
  - Smart-crop anchors on the image centre — preserves the product subject
    better than a naive top-left crop for most commercial photography.
  - Text is rendered with a semi-transparent backing pill for legibility
    on any background color — no reliance on brand palette for contrast.
  - All sizes are defined as (width, height) pixel tuples in RATIO_SIZES.
    Adding a new ratio only requires one line in that dict.
  - Logo is composited last so it always sits on top of text.

Usage:
    from composer import CreativeComposer
    from loader import load_brief
    from resolver import AssetResolver

    brief  = load_brief("campaign_brief.json")
    assets = AssetResolver(brief).resolve_all()
    composer = CreativeComposer(brief)
    outputs = composer.compose_all(assets)
    # outputs -> { "sunscreen_spf50": { "1:1": Path(...), "9:16": Path(...), ... } }
"""

from __future__ import annotations

import textwrap
from pathlib import Path
from typing import Dict, Optional, Tuple

from models import CampaignBrief, Product

try:
    from PIL import Image, ImageDraw, ImageFont, ImageFilter

    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False


# ---------------------------------------------------------------------------
# Pixel dimensions for each supported aspect ratio
# Standard social ad sizes used across major platforms
# ---------------------------------------------------------------------------

RATIO_SIZES: Dict[str, Tuple[int, int]] = {
    "1:1":   (1080, 1080),   # Instagram feed, Facebook feed
    "9:16":  (1080, 1920),   # Instagram Stories / Reels, TikTok, Snapchat
    "16:9":  (1920, 1080),   # YouTube, Facebook/LinkedIn landscape
    "4:5":   (1080, 1350),   # Instagram portrait feed
    "1.91:1": (1200, 628),   # Facebook/LinkedIn link ads
}

# Text overlay layout constants
TEXT_MARGIN_RATIO   = 0.06   # Horizontal margin as fraction of image width
PILL_PADDING_X      = 28     # px padding inside the text backing pill (horizontal)
PILL_PADDING_Y      = 14     # px padding inside the text backing pill (vertical)
PILL_OPACITY        = 175    # 0-255 — semi-transparent dark backing
PILL_RADIUS_RATIO   = 0.02   # Corner radius as fraction of image width
MAX_FONT_SIZE       = 72
MIN_FONT_SIZE       = 20
LINE_SPACING_RATIO  = 1.35   # Multiplier on font size for line height
LOGO_MAX_WIDTH_RATIO = 0.25  # Logo width capped at 25% of canvas width
LOGO_MARGIN_RATIO   = 0.04   # Logo margin from edge as fraction of width
LOGO_POSITION       = "bottom-right"  # One of: top-left, top-right, bottom-left, bottom-right


# ---------------------------------------------------------------------------
# Public class
# ---------------------------------------------------------------------------


class CreativeComposer:
    """
    Produces final campaign creatives from resolved hero images.

    For each product × aspect_ratio combination:
      1. Smart-crop the hero image to the target canvas size.
      2. Render the campaign message as a text overlay with backing pill.
      3. Composite the brand logo if configured.
      4. Save to outputs/{campaign_id}/{product_id}/{ratio}/creative.png
    """

    def __init__(self, brief: CampaignBrief) -> None:
        if not PIL_AVAILABLE:
            raise ImportError(
                "Pillow is required for the Creative Composer.\n"
                "Run: pip install pillow"
            )
        self.brief = brief
        self.output_base = Path(brief.resolved_output_dir).resolve()
        self._logo: Optional[Image.Image] = None
        self._font_path: Optional[Path] = self._resolve_font_path()

        # Pre-load logo once so we don't re-open it per variant
        if brief.brand and brief.brand.logo_path:
            self._logo = self._load_logo(brief.brand.logo_path)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def compose_all(
        self, resolved_assets: Dict[str, Path]
    ) -> Dict[str, Dict[str, Path]]:
        """
        Compose creatives for all products × all aspect ratios.

        Args:
            resolved_assets: Dict of product_id -> hero image path
                             (output of AssetResolver.resolve_all())

        Returns:
            Nested dict: { product_id: { ratio_str: output_path } }
        """
        all_outputs: Dict[str, Dict[str, Path]] = {}

        total = len(resolved_assets) * len(self.brief.aspect_ratios)
        print(f"[composer] Composing {total} creative variant(s)...")

        for product in self.brief.products:
            hero_path = resolved_assets.get(product.product_id)
            if not hero_path:
                print(f"  [!] No resolved asset for '{product.product_id}' — skipping.")
                continue

            product_outputs = self._compose_product(product, hero_path)
            all_outputs[product.product_id] = product_outputs

        print(f"[composer] Done. {sum(len(v) for v in all_outputs.values())} file(s) written.\n")
        return all_outputs

    def compose_one(
        self, product: Product, hero_path: Path, ratio: str
    ) -> Path:
        """
        Compose a single creative variant. Useful for targeted re-runs.

        Args:
            product:   Product model instance.
            hero_path: Path to the resolved hero image.
            ratio:     Aspect ratio string, e.g. "1:1".

        Returns:
            Path to the saved output file.
        """
        canvas_size = self._parse_ratio(ratio)
        return self._render_variant(product, hero_path, ratio, canvas_size)

    # ------------------------------------------------------------------
    # Per-product loop
    # ------------------------------------------------------------------

    def _compose_product(
        self, product: Product, hero_path: Path
    ) -> Dict[str, Path]:
        """Iterate over all aspect ratios for one product."""
        product_outputs: Dict[str, Path] = {}

        with Image.open(hero_path) as hero:
            # Convert to RGBA once — supports both opaque and transparent sources
            hero_rgba = hero.convert("RGBA")

        for ratio in self.brief.aspect_ratios:
            canvas_size = self._parse_ratio(ratio)
            out_path = self._render_variant(
                product, hero_path, ratio, canvas_size, hero_rgba=hero_rgba
            )
            product_outputs[ratio] = out_path
            ratio_label = ratio.replace(":", "x")
            print(f"  [OK] {product.product_id} / {ratio_label} -> {out_path}")

        return product_outputs

    # ------------------------------------------------------------------
    # Core render pipeline
    # ------------------------------------------------------------------

    def _render_variant(
        self,
        product: Product,
        hero_path: Path,
        ratio: str,
        canvas_size: Tuple[int, int],
        hero_rgba: Optional[Image.Image] = None,
    ) -> Path:
        """
        Full render pipeline for one product × one aspect ratio.

        Steps:
          1. Smart-crop hero to canvas size
          2. Overlay campaign message text
          3. Composite logo
          4. Save to disk
        """
        # Step 1 — load + smart-crop
        if hero_rgba is None:
            with Image.open(hero_path) as img:
                hero_rgba = img.convert("RGBA")

        canvas = self._smart_crop(hero_rgba, canvas_size)

        # Step 2 — text overlay (message is now per-product)
        canvas = self._draw_text_overlay(canvas, product.campaign_message)

        # Step 3 — logo composite
        if self._logo:
            canvas = self._composite_logo(canvas, self._logo)

        # Step 4 — save
        out_path = self._output_path(product, ratio)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        canvas.convert("RGB").save(out_path, format="PNG", optimize=True)
        size_kb = round(out_path.stat().st_size / 1024, 1)
        print(f"[composer] Saved ({size_kb} KB): {out_path}")
        print(f"[composer] File exists check: {out_path.exists()}")

        return out_path

    # ------------------------------------------------------------------
    # Smart crop
    # ------------------------------------------------------------------

    def _smart_crop(
        self, image: Image.Image, target_size: Tuple[int, int]
    ) -> Image.Image:
        """
        Resize then centre-crop the image to exactly target_size.

        Strategy:
          - Scale up/down so the shorter dimension fills the target.
          - Crop the longer dimension symmetrically from the centre.
          This preserves the subject in the middle of the frame,
          which holds for most commercial product photography.
        """
        target_w, target_h = target_size
        src_w, src_h = image.size

        # Scale factor: fill both dimensions (cover, not contain)
        scale = max(target_w / src_w, target_h / src_h)
        scaled_w = round(src_w * scale)
        scaled_h = round(src_h * scale)

        # High-quality downscale
        resized = image.resize((scaled_w, scaled_h), Image.LANCZOS)

        # Centre crop
        left = (scaled_w - target_w) // 2
        top  = (scaled_h - target_h) // 2
        right  = left + target_w
        bottom = top  + target_h

        return resized.crop((left, top, right, bottom))

    # ------------------------------------------------------------------
    # Text overlay
    # ------------------------------------------------------------------

    def _draw_text_overlay(
        self, canvas: Image.Image, message: str
    ) -> Image.Image:
        """
        Render the campaign message near the bottom of the canvas.

        Layout:
          - Text is word-wrapped to fit within (canvas_width - 2*margin).
          - A rounded-rectangle backing pill is drawn behind the text
            at PILL_OPACITY for legibility on any background.
          - The block is anchored ~15% up from the bottom edge.
        """
        w, h = canvas.size
        draw = ImageDraw.Draw(canvas, "RGBA")

        font = self._choose_font(w)
        margin = int(w * TEXT_MARGIN_RATIO)
        max_text_width = w - 2 * margin

        # Word-wrap the message
        wrapped_lines = self._wrap_text(message, font, max_text_width)

        # Measure the full text block
        line_height = int(font.size * LINE_SPACING_RATIO)
        block_h = line_height * len(wrapped_lines)
        block_w = max(
            self._text_width(line, font) for line in wrapped_lines
        )

        # Pill bounding box — centred horizontally, anchored near bottom
        pill_w = block_w + 2 * PILL_PADDING_X
        pill_h = block_h + 2 * PILL_PADDING_Y
        pill_x = (w - pill_w) // 2
        pill_y = int(h * 0.78) - PILL_PADDING_Y
        pill_radius = int(w * PILL_RADIUS_RATIO)

        # Draw backing pill
        draw.rounded_rectangle(
            [pill_x, pill_y, pill_x + pill_w, pill_y + pill_h],
            radius=pill_radius,
            fill=(0, 0, 0, PILL_OPACITY),
        )

        # Draw each text line centred within the pill
        for i, line in enumerate(wrapped_lines):
            lw = self._text_width(line, font)
            lx = pill_x + PILL_PADDING_X + (block_w - lw) // 2
            ly = pill_y + PILL_PADDING_Y + i * line_height
            # Subtle drop shadow for extra legibility
            draw.text((lx + 2, ly + 2), line, font=font, fill=(0, 0, 0, 120))
            draw.text((lx, ly), line, font=font, fill=(255, 255, 255, 255))

        return canvas

    def _wrap_text(
        self, message: str, font: ImageFont.FreeTypeFont, max_width: int
    ) -> list[str]:
        """
        Word-wrap message to fit within max_width pixels.
        Falls back to character-level wrapping for very long single words.
        """
        words = message.split()
        lines: list[str] = []
        current = ""

        for word in words:
            test = f"{current} {word}".strip()
            if self._text_width(test, font) <= max_width:
                current = test
            else:
                if current:
                    lines.append(current)
                # If a single word is wider than max_width, force-break it
                if self._text_width(word, font) > max_width:
                    lines.extend(textwrap.wrap(word, width=20))
                    current = ""
                else:
                    current = word

        if current:
            lines.append(current)

        return lines or [message]

    def _choose_font(self, canvas_width: int) -> ImageFont.FreeTypeFont:
        """
        Pick a font size proportional to the canvas width.
        Uses the brand font if configured, otherwise falls back to a
        Pillow built-in truetype font, then to the default bitmap font.
        """
        # Target: message occupies ~70% of canvas width at chosen size
        target_size = max(
            MIN_FONT_SIZE,
            min(MAX_FONT_SIZE, int(canvas_width * 0.045)),
        )

        font_path = self._font_path

        if font_path and font_path.exists():
            try:
                return ImageFont.truetype(str(font_path), size=target_size)
            except (IOError, OSError):
                pass  # Fall through to system font

        # Try to load a common system sans-serif font
        for candidate in [
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/System/Library/Fonts/Helvetica.ttc",
            "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
        ]:
            try:
                return ImageFont.truetype(candidate, size=target_size)
            except (IOError, OSError):
                continue

        # Last resort — Pillow's built-in bitmap font (no size control)
        return ImageFont.load_default()

    @staticmethod
    def _text_width(text: str, font: ImageFont.FreeTypeFont) -> int:
        """Return the rendered pixel width of a text string."""
        bbox = font.getbbox(text)
        return bbox[2] - bbox[0]

    # ------------------------------------------------------------------
    # Logo composite
    # ------------------------------------------------------------------

    def _composite_logo(
        self, canvas: Image.Image, logo: Image.Image
    ) -> Image.Image:
        """
        Paste the brand logo onto the canvas at LOGO_POSITION.
        The logo is scaled down to at most LOGO_MAX_WIDTH_RATIO of canvas width.
        """
        cw, ch = canvas.size
        max_logo_w = int(cw * LOGO_MAX_WIDTH_RATIO)
        margin = int(cw * LOGO_MARGIN_RATIO)

        # Scale logo proportionally
        lw, lh = logo.size
        if lw > max_logo_w:
            scale = max_logo_w / lw
            lw = int(lw * scale)
            lh = int(lh * scale)
            logo = logo.resize((lw, lh), Image.LANCZOS)

        # Determine paste position
        positions = {
            "top-left":     (margin, margin),
            "top-right":    (cw - lw - margin, margin),
            "bottom-left":  (margin, ch - lh - margin),
            "bottom-right": (cw - lw - margin, ch - lh - margin),
        }
        paste_x, paste_y = positions.get(LOGO_POSITION, positions["bottom-right"])

        # Composite using logo's alpha channel as mask
        canvas.paste(logo, (paste_x, paste_y), mask=logo.split()[3])
        return canvas

    def _load_logo(self, logo_path: Path) -> Optional[Image.Image]:
        """Load and validate the brand logo. Returns None if unavailable."""
        p = Path(logo_path)
        if not p.exists():
            print(f"  [!] Logo not found at '{p}' — skipping logo composite.")
            return None
        try:
            logo = Image.open(p).convert("RGBA")
            return logo
        except Exception as e:
            print(f"  [!] Could not load logo '{p}': {e} — skipping.")
            return None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _parse_ratio(self, ratio: str) -> Tuple[int, int]:
        """
        Resolve a ratio string to pixel dimensions.
        Uses RATIO_SIZES for known ratios; computes a sensible size for unknowns.
        """
        if ratio in RATIO_SIZES:
            return RATIO_SIZES[ratio]

        # Unknown ratio — compute from a 1080px base width
        try:
            w_str, h_str = ratio.split(":")
            w_parts = float(w_str)
            h_parts = float(h_str)
            base = 1080
            return (base, round(base * h_parts / w_parts))
        except (ValueError, ZeroDivisionError):
            raise ValueError(
                f"Cannot parse aspect ratio: '{ratio}'. "
                "Expected format: 'W:H', e.g. '16:9'"
            )

    def _output_path(self, product: Product, ratio: str) -> Path:
        """
        Build the output file path for a variant.

        Structure:
          outputs/{campaign_id}/{product_id}/{region}/{ratio_slug}/
              {campaign_id}_{product_id}_{region}_{ratio_slug}.png

        Region is included in the path so that the same product running
        in NL and UK in the same campaign produces separate, clearly
        labelled output files rather than overwriting each other.
        """
        ratio_slug   = ratio.replace(":", "x")
        region_slug  = product.region.lower().replace(" ", "_")
        filename = (
            f"{self.brief.campaign_id}_{product.product_id}"
            f"_{region_slug}_{ratio_slug}.png"
        )
        full_path = (
            self.output_base
            / product.product_id
            / region_slug
            / ratio_slug
            / filename
        ).resolve()
        print(f"[composer] Writing to: {full_path}")
        return full_path

    def _resolve_font_path(self) -> Optional[Path]:
        """Extract font path from brand config if present."""
        if self.brief.brand and self.brief.brand.font_path:
            return Path(self.brief.brand.font_path)
        return None
