"""
main.py
-------
CLI entry point for the Creative Automation Pipeline.

Wires all stages together in order:
  1. Load + validate campaign brief       (loader.py / models.py)
  2. Resolve hero images                  (resolver.py)
  3. Compose creatives for all ratios     (composer.py)
  4. Run compliance checks                (compliance.py)
  5. Save run report                      (logger.py)

Usage:
    python main.py campaign_brief.json
    python main.py campaign_brief.yaml --dry-run
    python main.py campaign_brief.json --backend stability --log-level debug

Options:
    --dry-run          Skip GenAI API calls; use placeholder images instead.
    --backend          GenAI backend to use: "openai" (default) or "stability".
    --skip-compliance  Skip compliance checks (faster for development).
    --log-level        Logging verbosity: debug | info (default) | warning | error.
    --output-dir       Override the output directory from the brief.
"""




from __future__ import annotations

from dotenv import load_dotenv
load_dotenv()  # loads .env into os.environ before anything else runs

import argparse
import logging
import sys
import time
from pathlib import Path
from loader import load_brief
from resolver import AssetResolver
from composer import CreativeComposer
from compliance import ComplianceChecker
from logger import RunReport, get_logger


# ---------------------------------------------------------------------------
# CLI argument parsing
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="main.py",
        description="Creative Automation Pipeline — generate social ad creatives from a campaign brief.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python main.py campaign_brief.json
  python main.py campaign_brief.yaml --dry-run
  python main.py campaign_brief.json --backend stability
  python main.py campaign_brief.json --skip-compliance --log-level debug
        """,
    )
    parser.add_argument(
        "brief",
        metavar="BRIEF_FILE",
        help="Path to campaign brief (.json or .yaml)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Skip GenAI API calls and use placeholder images (for testing).",
    )
    parser.add_argument(
        "--backend",
        choices=["openai", "stability"],
        default=None,
        help="GenAI image backend. Overrides GENAI_BACKEND env var. Default: openai.",
    )
    parser.add_argument(
        "--skip-compliance",
        action="store_true",
        default=False,
        help="Skip compliance checks.",
    )
    parser.add_argument(
        "--log-level",
        choices=["debug", "info", "warning", "error"],
        default="info",
        help="Console log verbosity (default: info).",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        metavar="DIR",
        help="Override the output directory specified in the brief.",
    )
    return parser


# ---------------------------------------------------------------------------
# Pipeline orchestrator
# ---------------------------------------------------------------------------


def run_pipeline(args: argparse.Namespace) -> int:
    """
    Execute the full pipeline. Returns 0 on success, 1 on failure.
    Each stage is wrapped in a try/except so failures produce clear messages
    rather than raw tracebacks.
    """
    log_level = getattr(logging, args.log_level.upper(), logging.INFO)
    log = get_logger(level=log_level)

    log.info("=" * 55)
    log.info("  Creative Automation Pipeline")
    log.info("=" * 55)

    # ----------------------------------------------------------------
    # Stage 1 — Load and validate brief
    # ----------------------------------------------------------------
    log.info("Stage 1/5 — Loading campaign brief...")
    try:
        brief = load_brief(args.brief)
    except FileNotFoundError as e:
        log.error(str(e))
        return 1

    # Override output dir if passed via CLI
    if args.output_dir:
        from pathlib import PurePosixPath
        brief.output_dir = Path(args.output_dir)  # type: ignore[assignment]

    log.info(f"  Brief loaded: {brief.campaign_name} ({brief.campaign_id})")
    log.info(f"  Products    : {len(brief.products)}")
    log.info(f"  Ratios      : {', '.join(brief.aspect_ratios)}")
    log.info(f"  Output dir  : {brief.resolved_output_dir}")

    # Initialise run report
    report = RunReport(campaign_id=brief.campaign_id)

    # ----------------------------------------------------------------
    # Stage 2 — Resolve hero images
    # ----------------------------------------------------------------
    log.info("Stage 2/5 — Resolving hero images...")
    try:
        resolver = AssetResolver(
            brief=brief,
            backend=args.backend,
            dry_run=args.dry_run,
        )
        t0 = time.monotonic()
        resolved_assets = resolver.resolve_all()
        resolve_duration = time.monotonic() - t0
    except (ImportError, EnvironmentError, ValueError) as e:
        log.error(f"Asset resolution failed: {e}")
        return 1
    except Exception as e:
        log.error(f"Unexpected error during asset resolution: {e}")
        log.debug("", exc_info=True)
        return 1

    # Record asset outcomes in the report
    per_product_time = resolve_duration / max(len(brief.products), 1)
    for product in brief.products:
        generated = product.asset_path is None or not Path(str(product.asset_path)).exists()
        report.record_asset(
            product_id=product.product_id,
            product_name=product.product_name,
            generated=generated,
            source_path=resolved_assets.get(product.product_id, "unknown"),
            duration_s=per_product_time,
        )

    log.info(
        f"  {report.assets_generated} generated via API, "
        f"{report.assets_reused} reused from cache/disk."
    )

    # ----------------------------------------------------------------
    # Stage 3 — Compose creatives
    # ----------------------------------------------------------------
    log.info("Stage 3/5 — Composing creatives...")
    try:
        composer = CreativeComposer(brief=brief)
        composer_outputs = composer.compose_all(resolved_assets)
    except ImportError as e:
        log.error(str(e))
        return 1
    except Exception as e:
        log.error(f"Composition failed: {e}")
        log.debug("", exc_info=True)
        return 1

    # Record variants in the report
    for product_id, ratio_paths in composer_outputs.items():
        for ratio, output_path in ratio_paths.items():
            report.record_variant(
                product_id=product_id,
                ratio=ratio,
                output_path=output_path,
            )

    log.info(f"  {report.total_variants} variant(s) written to {brief.resolved_output_dir}")

    # ----------------------------------------------------------------
    # Stage 4 — Compliance checks
    # ----------------------------------------------------------------
    compliance_report = None

    if args.skip_compliance:
        log.info("Stage 4/5 — Compliance checks skipped (--skip-compliance).")
    elif not brief.brand:
        log.info("Stage 4/5 — Compliance checks skipped (no brand config in brief).")
    else:
        log.info("Stage 4/5 — Running compliance checks...")
        try:
            checker = ComplianceChecker(brief=brief)
            compliance_report = checker.check_all(composer_outputs)
            compliance_report.print_summary()

            # Save compliance report alongside outputs
            compliance_path = brief.resolved_output_dir / "compliance_report.json"
            compliance_report.save(compliance_path)

        except ImportError as e:
            log.error(str(e))
            return 1
        except Exception as e:
            log.error(f"Compliance check failed: {e}")
            log.debug("", exc_info=True)
            # Non-fatal — continue to report stage

    # ----------------------------------------------------------------
    # Stage 5 — Finalise and save run report
    # ----------------------------------------------------------------
    log.info("Stage 5/5 — Saving run report...")
    report.finish(compliance_report=compliance_report)

    report_path = brief.resolved_output_dir / "run_report.json"
    try:
        report.save(report_path)
    except Exception as e:
        log.warning(f"Could not save run report: {e}")

    # Final summary to console
    report.print_summary()

    # ----------------------------------------------------------------
    # Exit code — non-zero if compliance errors were found
    # ----------------------------------------------------------------
    if compliance_report and compliance_report.failed > 0:
        log.warning(
            f"Pipeline completed with {compliance_report.failed} compliance issue(s). "
            "Review compliance_report.json for details."
        )
        return 1

    log.info("Pipeline completed successfully.")
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    parser = _build_parser()
    args = parser.parse_args()
    sys.exit(run_pipeline(args))


if __name__ == "__main__":
    main()
