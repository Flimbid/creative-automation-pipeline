"""
resolver.py
-----------
Asset Resolver for the Creative Automation Pipeline.

Responsibilities:
  1. Check if a hero image already exists for a product (cache hit).
  2. If not, call the GenAI image API to generate one (cache miss).
  3. Save generated images to the assets cache folder.
  4. Return a resolved path for every product — guaranteed to exist
     before the Creative Composer runs.

Supported GenAI backends (set via GENAI_BACKEND env var):
  - "openai"    : DALL-E 3 via openai SDK        (default)
  - "stability" : Stable Diffusion via stability-sdk

Usage:
    from resolver import AssetResolver
    from models import CampaignBrief

    brief = load_brief("campaign_brief.json")
    resolver = AssetResolver(brief)
    resolved = resolver.resolve_all()
    # resolved -> { "sunscreen_spf50": Path("assets/cache/sunscreen_spf50.png"), ... }
"""

from __future__ import annotations

import hashlib
import io
import os
import time
from pathlib import Path
from typing import Dict, Optional

from models import CampaignBrief, Product

# ---------------------------------------------------------------------------
# Optional SDK imports — fail gracefully with clear install instructions
# ---------------------------------------------------------------------------

try:
    import openai as _openai

    OPENAI_AVAILABLE = True
except ImportError:
    OPENAI_AVAILABLE = False

try:
    import requests as _requests

    REQUESTS_AVAILABLE = True
except ImportError:
    REQUESTS_AVAILABLE = False

try:
    from PIL import Image as _PILImage

    PIL_AVAILABLE = True
except ImportError:
    PIL_AVAILABLE = False


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Resolve relative to this file so it works from any working directory
CACHE_DIR = (Path(__file__).parent / "assets" / "cache").resolve()
SUPPORTED_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}

# ---------------------------------------------------------------------------
# DALL-E configuration — override any of these via your .env file:
#
#   DALLE_MODEL    : dall-e-3 (default) — only option for DALL-E 3
#   DALLE_QUALITY  : standard (default) | hd
#                    "hd" produces sharper, more detailed images but costs
#                    2x per image. Recommended once you have a paid API key.
#   DALLE_SIZE     : 1024x1024 (default, square — composer crops to all ratios)
#                    Other paid-tier options: 1792x1024 | 1024x1792
#                    Stick with 1024x1024 unless you have a specific reason —
#                    the composer's smart-crop handles all output ratios from
#                    a single square source image.
# ---------------------------------------------------------------------------
DALLE_MODEL   = os.getenv("DALLE_MODEL",   "dall-e-3")
DALLE_QUALITY = os.getenv("DALLE_QUALITY", "standard")
DALLE_SIZE    = os.getenv("DALLE_SIZE",    "1024x1024")

# Stability AI endpoint
STABILITY_API_URL = (
    "https://api.stability.ai/v1/generation/"
    "stable-diffusion-xl-1024-v1-0/text-to-image"
)


# ---------------------------------------------------------------------------
# Public class
# ---------------------------------------------------------------------------


class AssetResolver:
    """
    Resolves hero images for every product in the campaign brief.

    Strategy:
      1. If product.asset_path is set AND file exists -> use it directly.
      2. If product.asset_path is set but file missing -> log warning, generate.
      3. If product.asset_path is None -> check the cache folder first,
         then generate if the cache has no matching entry.

    The cache key is a short hash of (campaign_id + product_id + description)
    so regeneration only triggers when the prompt actually changes.
    """

    def __init__(
        self,
        brief: CampaignBrief,
        cache_dir: Path = CACHE_DIR,
        backend: Optional[str] = None,
        dry_run: bool = False,
    ) -> None:
        """
        Args:
            brief:     Validated CampaignBrief instance.
            cache_dir: Where generated images are cached between runs.
            backend:   "openai" or "stability". Reads GENAI_BACKEND env var if None.
            dry_run:   If True, skip actual API calls (useful for testing the pipeline).
        """
        self.brief = brief
        self.cache_dir = Path(cache_dir).resolve()
        self.backend = (backend or os.getenv("GENAI_BACKEND", "openai")).lower()
        self.dry_run = dry_run

        self._validate_backend()
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def resolve_all(self) -> Dict[str, Path]:
        """
        Resolve hero images for all products in the brief.

        Returns:
            Dict mapping product_id -> resolved image Path.
            Every path in the dict is guaranteed to exist on disk.
        """
        resolved: Dict[str, Path] = {}

        existing = self.brief.products_with_existing_assets()
        to_generate = self.brief.products_needing_generation()

        print(f"\n[resolver] Resolving assets for {len(self.brief.products)} product(s)...")

        for product in existing:
            path = self._resolve_existing(product)
            if path:
                resolved[product.product_id] = path
            else:
                # Asset path was set but file is missing — fall back to generation
                print(
                    f"  [!] '{product.asset_path}' not found for "
                    f"'{product.product_id}' — will generate instead."
                )
                path = self._resolve_via_generation(product)
                resolved[product.product_id] = path

        for product in to_generate:
            path = self._resolve_via_generation(product)
            resolved[product.product_id] = path

        print(f"\n[resolver] All {len(resolved)} asset(s) resolved.\n")
        return resolved

    def resolve_one(self, product: Product) -> Path:
        """Resolve a single product. Useful for partial re-runs."""
        if product.asset_path:
            path = self._resolve_existing(product)
            if path:
                return path
        return self._resolve_via_generation(product)

    # ------------------------------------------------------------------
    # Resolution strategies
    # ------------------------------------------------------------------

    def _resolve_existing(self, product: Product) -> Optional[Path]:
        """
        Try to use the asset_path specified in the brief.
        Returns the Path if the file exists, None otherwise.
        """
        asset_path = Path(product.asset_path)  # type: ignore[arg-type]

        if asset_path.exists() and asset_path.suffix.lower() in SUPPORTED_EXTENSIONS:
            print(f"  [HIT]  '{product.product_id}' -> using existing: {asset_path}")
            return asset_path

        return None

    def _resolve_via_generation(self, product: Product) -> Path:
        """
        Check the cache first; generate via GenAI API only on a true cache miss.
        """
        cache_path = self._cache_path_for(product)

        if cache_path.exists():
            print(
                f"  [CACHE] '{product.product_id}' -> cache hit: {cache_path}"
            )
            return cache_path

        # True cache miss — call the API
        quality_label = f"{DALLE_QUALITY}" if self.backend == "openai" else ""
        print(
            f"  [GEN]  '{product.product_id}' -> generating via {self.backend} "
            f"{quality_label}..."
        )

        if self.dry_run:
            print(f"  [DRY RUN] Skipping API call. Creating placeholder image.")
            return self._create_placeholder(cache_path, product)

        image_bytes = self._generate_image(product)
        self._save_image(image_bytes, cache_path)

        print(f"         Saved to: {cache_path}")
        return cache_path

    # ------------------------------------------------------------------
    # Cache key logic
    # ------------------------------------------------------------------

    def _cache_path_for(self, product: Product) -> Path:
        """
        Build a deterministic cache filename from campaign + product + description.
        Using a hash means the cache automatically invalidates when the prompt changes.
        """
        key_string = f"{self.brief.campaign_id}:{product.product_id}:{product.description}"
        short_hash = hashlib.md5(key_string.encode()).hexdigest()[:8]
        filename = f"{product.product_id}_{short_hash}.png"
        return self.cache_dir / filename

    # ------------------------------------------------------------------
    # GenAI backends
    # ------------------------------------------------------------------

    def _generate_image(self, product: Product) -> bytes:
        """Dispatch to the appropriate backend and return raw image bytes."""
        prompt = self._build_prompt(product)

        if self.backend == "openai":
            return self._generate_openai(prompt)
        elif self.backend == "stability":
            return self._generate_stability(prompt)
        else:
            raise ValueError(f"Unknown backend: '{self.backend}'")

    def _build_prompt(self, product: Product) -> str:
        """
        Compose the final image generation prompt.
        Region and audience now come from the product itself, so each product
        can be targeted at a different market without a separate brief.
        """
        return (
            f"{product.description}. "
            f"Product: {product.product_name}. "
            f"Target audience: {product.audience}. "
            f"Region: {product.region}. "
            f"High quality commercial photography, clean background, "
            f"suitable for social media advertising."
        )

    def _generate_openai(self, prompt: str) -> bytes:
        """Generate an image via DALL-E 3 and return PNG bytes."""
        if not OPENAI_AVAILABLE:
            raise ImportError(
                "openai SDK not installed.\n"
                "Run: pip install openai"
            )

        api_key = os.getenv("OPENAI_API_KEY")
        if not api_key:
            raise EnvironmentError(
                "OPENAI_API_KEY environment variable is not set.\n"
                "Export it before running the pipeline:\n"
                "  export OPENAI_API_KEY=sk-..."
            )

        client = _openai.OpenAI(api_key=api_key)

        # Retry once on transient errors
        for attempt in range(2):
            try:
                response = client.images.generate(
                    model=DALLE_MODEL,
                    prompt=prompt,
                    size=DALLE_SIZE,
                    quality=DALLE_QUALITY,
                    response_format="b64_json",
                    n=1,
                )
                import base64
                image_data = response.data[0].b64_json
                return base64.b64decode(image_data)  # type: ignore[arg-type]

            except _openai.RateLimitError:
                if attempt == 0:
                    print("  [resolver] Rate limit hit — waiting 10s before retry...")
                    time.sleep(10)
                else:
                    raise
            except _openai.BadRequestError as e:
                raise ValueError(
                    f"DALL-E rejected the prompt. Check product description for policy violations.\n"
                    f"Details: {e}"
                ) from e

        raise RuntimeError("Image generation failed after retries.")

    def _generate_stability(self, prompt: str) -> bytes:
        """Generate an image via Stability AI and return PNG bytes."""
        if not REQUESTS_AVAILABLE:
            raise ImportError(
                "requests library not installed.\n"
                "Run: pip install requests"
            )

        api_key = os.getenv("STABILITY_API_KEY")
        if not api_key:
            raise EnvironmentError(
                "STABILITY_API_KEY environment variable is not set.\n"
                "Export it before running the pipeline:\n"
                "  export STABILITY_API_KEY=sk-..."
            )

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        payload = {
            "text_prompts": [{"text": prompt, "weight": 1.0}],
            "cfg_scale": 7,
            "height": 1024,
            "width": 1024,
            "steps": 30,
            "samples": 1,
        }

        response = _requests.post(
            STABILITY_API_URL, headers=headers, json=payload, timeout=60
        )

        if response.status_code != 200:
            raise RuntimeError(
                f"Stability AI API error {response.status_code}: {response.text}"
            )

        import base64
        artifacts = response.json().get("artifacts", [])
        if not artifacts:
            raise RuntimeError("Stability AI returned no artifacts.")

        return base64.b64decode(artifacts[0]["base64"])

    # ------------------------------------------------------------------
    # Image I/O helpers
    # ------------------------------------------------------------------

    def _save_image(self, image_bytes: bytes, path: Path) -> None:
        """Save raw image bytes to disk as PNG."""
        if not PIL_AVAILABLE:
            # Fallback: write bytes directly (works if they're already PNG)
            path.write_bytes(image_bytes)
            return

        image = _PILImage.open(io.BytesIO(image_bytes))
        # Normalise to RGB PNG regardless of source format
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGB")
        image.save(path, format="PNG", optimize=True)

    def _create_placeholder(self, path: Path, product: Product) -> Path:
        """
        Create a minimal placeholder image for dry-run / CI testing.
        Produces a solid-colored 1024x1024 PNG with the product name as text.
        """
        if not PIL_AVAILABLE:
            # If Pillow isn't available, write a tiny valid PNG (1x1 pixel)
            import base64
            tiny_png = base64.b64decode(
                "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
                "YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
            )
            path.write_bytes(tiny_png)
            return path

        from PIL import ImageDraw

        img = _PILImage.new("RGB", (1024, 1024), color=(200, 200, 210))
        draw = ImageDraw.Draw(img)
        draw.text(
            (512, 512),
            f"[Placeholder]\n{product.product_name}",
            fill=(80, 80, 100),
            anchor="mm",
        )
        img.save(path, format="PNG")
        return path

    # ------------------------------------------------------------------
    # Validation
    # ------------------------------------------------------------------

    def _validate_backend(self) -> None:
        supported = {"openai", "stability"}
        if self.backend not in supported:
            raise ValueError(
                f"Unsupported GENAI_BACKEND: '{self.backend}'. "
                f"Choose from: {supported}"
            )
