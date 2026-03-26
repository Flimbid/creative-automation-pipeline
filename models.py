"""
models.py
---------
Pydantic v2 data models for the Creative Automation Pipeline.
Defines the full campaign brief schema with validation logic.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import List, Optional

from pydantic import BaseModel, Field, field_validator, model_validator


# ---------------------------------------------------------------------------
# Sub-models
# ---------------------------------------------------------------------------


class BrandConfig(BaseModel):
    """
    Optional brand compliance configuration.
    When provided, the compliance checker uses these values to flag issues.
    """

    primary_colors: Optional[List[str]] = Field(
        default=None,
        description="List of hex color strings, e.g. ['#FF6B35', '#FFFFFF']",
    )
    logo_path: Optional[Path] = Field(
        default=None,
        description="Path to logo PNG (with transparency) to composite onto creatives",
    )
    font_path: Optional[Path] = Field(
        default=None,
        description="Path to .ttf/.otf font for campaign message overlay",
    )
    prohibited_words: Optional[List[str]] = Field(
        default=None,
        description="Words flagged by legal content check on campaign_message",
    )

    @field_validator("primary_colors", mode="before")
    @classmethod
    def validate_hex_colors(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        """Ensure every color is a valid 3- or 6-digit hex string."""
        if v is None:
            return v
        hex_pattern = re.compile(r"^#([0-9A-Fa-f]{3}|[0-9A-Fa-f]{6})$")
        for color in v:
            if not hex_pattern.match(color):
                raise ValueError(
                    f"'{color}' is not a valid hex color. "
                    "Expected format: #RGB or #RRGGBB"
                )
        return v

    @field_validator("logo_path", "font_path", mode="before")
    @classmethod
    def path_must_exist_if_provided(cls, v: Optional[str]) -> Optional[Path]:
        """Convert string to Path and warn if the file doesn't exist yet.
        We don't hard-fail here so the brief can be written before assets are placed."""
        if v is None:
            return v
        p = Path(v)
        # Non-fatal: the pipeline will log a warning at runtime if missing
        return p


class Product(BaseModel):
    """
    A single product to generate creatives for.

    Region, language, audience and campaign_message now live here rather than
    at campaign level. This allows a single campaign to run the same product
    across multiple markets with different messaging, or run different products
    to entirely different audiences — all in one brief.

    If asset_path is None, the pipeline calls the GenAI image API.
    If asset_path points to an existing file, that image is reused.
    """

    product_id: str = Field(
        description="Slug used for folder/file naming — no spaces or special chars",
        pattern=r"^[a-z0-9_\-]+$",
    )
    product_name: str = Field(
        description="Human-readable product name included in the image prompt"
    )
    description: str = Field(
        description=(
            "Visual prompt guidance for image generation. "
            "Include setting, lighting, mood, and framing details."
        )
    )
    region: str = Field(
        description="Target market code for this product, e.g. 'NL', 'UK', 'US-West'"
    )
    language: str = Field(
        default="en",
        description="BCP-47 locale code for the text overlay, e.g. 'en', 'nl', 'fr-CA'",
    )
    audience: str = Field(
        description="Audience description passed into the GenAI image prompt"
    )
    campaign_message: str = Field(
        description="Text overlaid on every creative for this product. Max 120 characters.",
        max_length=120,
    )
    asset_path: Optional[Path] = Field(
        default=None,
        description=(
            "Relative path to an existing hero image. "
            "Set to null to trigger GenAI generation."
        ),
    )

    @field_validator("product_id")
    @classmethod
    def product_id_lowercase(cls, v: str) -> str:
        return v.lower()

    @field_validator("description")
    @classmethod
    def description_not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("Product description must not be empty.")
        return v.strip()



    @field_validator("language")
    @classmethod
    def validate_language_code(cls, v: str) -> str:
        import re
        if not re.match(r"^[a-z]{2,3}(-[A-Z]{2})?$", v):
            raise ValueError(
                f"'{v}' is not a valid BCP-47 language code. "
                "Expected: 'en', 'nl', 'fr-CA'"
            )
        return v


# ---------------------------------------------------------------------------
# Root model
# ---------------------------------------------------------------------------


class CampaignBrief(BaseModel):
    """
    Root model for a campaign brief.
    Accepted as JSON or YAML — the loader handles both (see loader.py).
    """

    campaign_id: str = Field(
        description="Unique identifier — becomes the top-level output folder name",
        pattern=r"^[a-z0-9_\-]+$",
    )
    campaign_name: str = Field(description="Human-readable campaign title for logs")
    # region, language, audience and campaign_message have moved to the
    # Product model so each product can target a different market and audience.
    brand: Optional[BrandConfig] = Field(
        default=None,
        description="Brand compliance config — required for bonus compliance checks",
    )
    products: List[Product] = Field(
        description="List of products to generate creatives for. Minimum 2 required.",
        min_length=2,
    )
    aspect_ratios: List[str] = Field(
        default=["1:1", "9:16", "16:9"],
        description="Aspect ratio strings to produce. Each must match W:H format.",
    )
    output_dir: Optional[Path] = Field(
        default=None,
        description=(
            "Override the default output path. "
            "Defaults to ./outputs/{campaign_id} if not set."
        ),
    )

    # ------------------------------------------------------------------
    # Field validators
    # ------------------------------------------------------------------

    @field_validator("campaign_id")
    @classmethod
    def campaign_id_lowercase(cls, v: str) -> str:
        return v.lower()



    @field_validator("aspect_ratios", mode="before")
    @classmethod
    def validate_aspect_ratios(cls, v: List[str]) -> List[str]:
        """Ensure each entry is a valid W:H ratio string, e.g. '16:9'."""
        pattern = re.compile(r"^\d+:\d+$")
        for ratio in v:
            if not pattern.match(ratio):
                raise ValueError(
                    f"'{ratio}' is not a valid aspect ratio. "
                    "Expected format: W:H, e.g. '16:9'"
                )
        if len(v) < 3:
            raise ValueError(
                "The brief requires at least 3 aspect ratios (e.g. 1:1, 9:16, 16:9)."
            )
        return v



    # ------------------------------------------------------------------
    # Model-level validators
    # ------------------------------------------------------------------

    @model_validator(mode="after")
    def check_unique_product_region_combinations(self) -> "CampaignBrief":
        """
        The combination of (product_id, region) must be unique within a brief.

        The same product_id can appear multiple times — once per target region.
        For example, sunscreen_spf50 for NL and sunscreen_spf50 for UK is valid.
        But sunscreen_spf50 for NL appearing twice in the same brief is not,
        because their outputs would overwrite each other.
        """
        seen = set()
        for p in self.products:
            key = (p.product_id, p.region.lower())
            if key in seen:
                raise ValueError(
                    f"Duplicate (product_id, region) combination: "
                    f"'{p.product_id}' + '{p.region}'. "
                    "Each product-region pair must appear only once in a brief. "
                    "Split into separate campaigns if needed."
                )
            seen.add(key)
        return self

    @model_validator(mode="after")
    def check_messages_against_prohibited_words(self) -> "CampaignBrief":
        """
        Check each product's campaign_message against the brand prohibited words list.
        Raises ValueError so issues are caught before any API calls are made.
        """
        if self.brand and self.brand.prohibited_words:
            for product in self.products:
                message_lower = product.campaign_message.lower()
                hits = [
                    word for word in self.brand.prohibited_words
                    if word.lower() in message_lower
                ]
                if hits:
                    raise ValueError(
                        f"Product '{product.product_id}' campaign_message contains "
                        f"prohibited word(s): {hits}. Please revise before running."
                    )
        return self

    # ------------------------------------------------------------------
    # Computed helpers
    # ------------------------------------------------------------------

    @property
    def resolved_output_dir(self) -> Path:
        """
        Return the effective output directory as an ABSOLUTE path.
        Always resolving to absolute is critical when the pipeline is called
        from a web server (Flask) whose working directory differs from the
        project root — relative paths silently write to the wrong location.
        """
        if self.output_dir:
            return Path(self.output_dir).resolve()
        return (Path("outputs") / self.campaign_id).resolve()

    def products_needing_generation(self) -> List[Product]:
        """Return products where asset_path is None (GenAI generation needed)."""
        return [p for p in self.products if p.asset_path is None]

    def products_with_existing_assets(self) -> List[Product]:
        """Return products where an existing asset path was provided."""
        return [p for p in self.products if p.asset_path is not None]
