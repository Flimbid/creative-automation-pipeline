"""
loader.py
---------
Loads and validates a campaign brief from a JSON or YAML file.
Returns a fully validated CampaignBrief instance or raises a clear error.

Usage:
    from loader import load_brief
    brief = load_brief("campaign_brief.json")
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict

from pydantic import ValidationError

from models import CampaignBrief

# Optional YAML support — gracefully degrade if pyyaml isn't installed
try:
    import yaml

    YAML_AVAILABLE = True
except ImportError:
    YAML_AVAILABLE = False


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def load_brief(path: str | Path) -> CampaignBrief:
    """
    Load and validate a campaign brief from a JSON or YAML file.

    Args:
        path: Path to the brief file. Extension must be .json, .yaml, or .yml.

    Returns:
        A fully validated CampaignBrief instance.

    Raises:
        FileNotFoundError: If the brief file doesn't exist.
        ValueError: If the file format is unsupported.
        SystemExit: If validation fails — prints a human-friendly error summary.
    """
    brief_path = Path(path)
    _check_file_exists(brief_path)

    raw_data = _parse_file(brief_path)
    return _validate(raw_data, brief_path)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _check_file_exists(path: Path) -> None:
    if not path.exists():
        raise FileNotFoundError(
            f"Campaign brief not found: '{path}'\n"
            "Check the file path and try again."
        )


def _parse_file(path: Path) -> Dict[str, Any]:
    """Parse the file into a raw dict based on its extension."""
    suffix = path.suffix.lower()

    if suffix == ".json":
        return _load_json(path)
    elif suffix in (".yaml", ".yml"):
        return _load_yaml(path)
    else:
        raise ValueError(
            f"Unsupported file format: '{suffix}'. "
            "Campaign briefs must be .json, .yaml, or .yml"
        )


def _load_json(path: Path) -> Dict[str, Any]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except json.JSONDecodeError as e:
        sys.exit(
            f"[loader] JSON parse error in '{path}':\n"
            f"  Line {e.lineno}, column {e.colno}: {e.msg}\n"
            "Fix the JSON syntax and try again."
        )


def _load_yaml(path: Path) -> Dict[str, Any]:
    if not YAML_AVAILABLE:
        sys.exit(
            "[loader] YAML support requires pyyaml.\n"
            "Install it with:  pip install pyyaml\n"
            "Or convert your brief to JSON format."
        )
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f)
        if not isinstance(data, dict):
            sys.exit(
                f"[loader] Expected a YAML mapping at the top level of '{path}', "
                f"but got {type(data).__name__}."
            )
        return data
    except yaml.YAMLError as e:
        sys.exit(f"[loader] YAML parse error in '{path}':\n  {e}")


def _validate(data: Dict[str, Any], path: Path) -> CampaignBrief:
    """
    Run Pydantic validation and produce a clean, readable error summary
    if validation fails — so the user knows exactly what to fix.
    """
    try:
        brief = CampaignBrief.model_validate(data)
        return brief
    except ValidationError as e:
        _print_validation_errors(e, path)
        sys.exit(1)


def _print_validation_errors(error: ValidationError, path: Path) -> None:
    """Format Pydantic validation errors into a readable console output."""
    errors = error.errors(include_url=False)
    print(f"\n[loader] Campaign brief validation failed: '{path}'")
    print(f"  Found {len(errors)} error(s):\n")

    for i, err in enumerate(errors, start=1):
        # Build a dotted field path, e.g. "products.0.product_id"
        loc = " -> ".join(str(part) for part in err["loc"]) if err["loc"] else "root"
        msg = err["msg"]
        print(f"  {i}. Field: {loc}")
        print(f"     {msg}\n")

    print("Fix the above fields in your brief file and re-run.")


# ---------------------------------------------------------------------------
# CLI convenience — run this file directly to validate a brief
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Usage:  python loader.py <path/to/campaign_brief.json>")
        sys.exit(1)

    brief = load_brief(sys.argv[1])

    print(f"\n[loader] Brief validated successfully.")
    print(f"  Campaign  : {brief.campaign_name} ({brief.campaign_id})")
    print(f"  Products  : {len(brief.products)}")
    for p in brief.products:
        status = f"asset exists -> {p.asset_path}" if p.asset_path else "needs generation"
        print(f"    - {p.product_name} ({p.product_id}) | {p.region} | {p.language} | [{status}]")
        print(f"      audience: {p.audience}")
        print(f"      message : {p.campaign_message}")
    print(f"  Ratios    : {', '.join(brief.aspect_ratios)}")
    print(f"  Output dir: {brief.resolved_output_dir}")
    if brief.products_needing_generation():
        print(
            f"\n  {len(brief.products_needing_generation())} product(s) will call the GenAI image API."
        )
    if brief.products_with_existing_assets():
        print(
            f"  {len(brief.products_with_existing_assets())} product(s) will reuse existing assets."
        )
