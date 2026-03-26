"""
logger.py
---------
Logger and Run Report writer for the Creative Automation Pipeline.

Responsibilities:
  1. Provide a structured, coloured console logger used by all pipeline stages.
  2. Collect per-run statistics (assets generated vs reused, variants produced,
     compliance flags, timing) into a RunReport.
  3. Save the RunReport as a JSON file inside the campaign output folder.
  4. Optionally print a rich summary table to stdout at the end of a run.

Design decisions:
  - Uses Python's stdlib `logging` module — no third-party dependency.
  - ANSI colour codes are applied only when stdout is a real TTY (i.e. not
    when piped to a file or CI log), so output is always clean.
  - The RunReport is a plain dataclass serialised to JSON — easy to ingest
    by downstream dashboards or CI gates without extra dependencies.

Usage:
    # 1. Get the shared logger (call once at pipeline startup)
    from logger import get_logger, RunReport

    log = get_logger()
    log.info("Pipeline starting...")

    # 2. Build up the report as stages complete
    report = RunReport(campaign_id="summer_glow_2026")
    report.record_asset(product_id="sunscreen_spf50", generated=True)
    report.record_asset(product_id="face_serum",      generated=False)
    report.record_variant(product_id="sunscreen_spf50", ratio="1:1",
                          output_path="outputs/.../file.png")
    report.finish(compliance_report=compliance_report_instance)

    # 3. Save and print
    report.save("outputs/summer_glow_2026/run_report.json")
    report.print_summary()
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional

if TYPE_CHECKING:
    from compliance import ComplianceReport


# ---------------------------------------------------------------------------
# ANSI colour helpers
# ---------------------------------------------------------------------------

_USE_COLOR = sys.stdout.isatty() and os.name != "nt"


def _c(code: str, text: str) -> str:
    """Wrap text in an ANSI escape code if the terminal supports it."""
    return f"\033[{code}m{text}\033[0m" if _USE_COLOR else text


def _green(t: str)  -> str: return _c("32", t)
def _yellow(t: str) -> str: return _c("33", t)
def _red(t: str)    -> str: return _c("31", t)
def _cyan(t: str)   -> str: return _c("36", t)
def _bold(t: str)   -> str: return _c("1",  t)
def _dim(t: str)    -> str: return _c("2",  t)


# ---------------------------------------------------------------------------
# Logging setup
# ---------------------------------------------------------------------------

_LOGGER_NAME = "creative_pipeline"
_LOG_FORMAT   = "%(asctime)s  %(levelname)-8s  %(message)s"
_DATE_FORMAT  = "%H:%M:%S"


class _ColorFormatter(logging.Formatter):
    """Apply colour to log level labels when running in a TTY."""

    LEVEL_COLORS = {
        logging.DEBUG:    _dim,
        logging.INFO:     _green,
        logging.WARNING:  _yellow,
        logging.ERROR:    _red,
        logging.CRITICAL: _red,
    }

    def format(self, record: logging.LogRecord) -> str:
        colour_fn = self.LEVEL_COLORS.get(record.levelno, lambda x: x)
        record.levelname = colour_fn(f"{record.levelname:<8}")
        return super().format(record)


def get_logger(level: int = logging.INFO) -> logging.Logger:
    """
    Return (or create) the shared pipeline logger.

    Calling this multiple times is safe — the handler is only added once.
    Pass level=logging.DEBUG to see verbose stage-by-stage messages.
    """
    logger = logging.getLogger(_LOGGER_NAME)

    if logger.handlers:
        return logger  # Already configured

    logger.setLevel(level)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        _ColorFormatter(fmt=_LOG_FORMAT, datefmt=_DATE_FORMAT)
    )
    logger.addHandler(handler)
    logger.propagate = False

    return logger


# ---------------------------------------------------------------------------
# Run report data structures
# ---------------------------------------------------------------------------


@dataclass
class AssetRecord:
    """Records how a single product's hero image was obtained."""
    product_id:   str
    product_name: str
    generated:    bool           # True = API called, False = reused from cache/disk
    source_path:  str            # Final resolved path
    duration_s:   float = 0.0   # Time taken for resolution (seconds)


@dataclass
class VariantRecord:
    """Records a single composed creative variant."""
    product_id:  str
    ratio:       str
    output_path: str
    file_size_kb: float = 0.0


@dataclass
class RunReport:
    """
    Full report for one pipeline execution.

    Build it up incrementally as stages complete, then call
    finish() to compute totals, and save() to persist to disk.
    """
    campaign_id:   str
    started_at:    str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    finished_at:   Optional[str] = None
    duration_s:    float = 0.0

    assets:   List[AssetRecord]   = field(default_factory=list)
    variants: List[VariantRecord] = field(default_factory=list)

    # Compliance summary (populated by finish())
    compliance_total:   int = 0
    compliance_passed:  int = 0
    compliance_failed:  int = 0
    compliance_flags:   List[Dict] = field(default_factory=list)

    # Internal start timestamp for duration calculation
    _start_time: float = field(default_factory=time.monotonic, repr=False)

    # ------------------------------------------------------------------
    # Incremental recording
    # ------------------------------------------------------------------

    def record_asset(
        self,
        product_id: str,
        product_name: str,
        generated: bool,
        source_path: str | Path,
        duration_s: float = 0.0,
    ) -> None:
        """Record the outcome of the asset resolution stage for one product."""
        self.assets.append(AssetRecord(
            product_id=product_id,
            product_name=product_name,
            generated=generated,
            source_path=str(source_path),
            duration_s=round(duration_s, 3),
        ))

    def record_variant(
        self,
        product_id: str,
        ratio: str,
        output_path: str | Path,
    ) -> None:
        """Record a successfully composed creative variant."""
        path = Path(output_path)
        size_kb = round(path.stat().st_size / 1024, 1) if path.exists() else 0.0
        self.variants.append(VariantRecord(
            product_id=product_id,
            ratio=ratio,
            output_path=str(path),
            file_size_kb=size_kb,
        ))

    def finish(self, compliance_report: Optional["ComplianceReport"] = None) -> None:
        """
        Finalise the report — record end time and attach compliance summary.
        Call this once all stages have completed.
        """
        self.finished_at = datetime.now(timezone.utc).isoformat()
        self.duration_s  = round(time.monotonic() - self._start_time, 2)

        if compliance_report:
            self.compliance_total  = compliance_report.total_variants
            self.compliance_passed = compliance_report.passed
            self.compliance_failed = compliance_report.failed
            self.compliance_flags  = [
                {
                    "product_id": f.product_id,
                    "ratio":      f.ratio,
                    "check":      f.check,
                    "severity":   f.severity,
                    "message":    f.message,
                }
                for result in compliance_report.results
                for f in result.flags
            ]

    # ------------------------------------------------------------------
    # Computed properties
    # ------------------------------------------------------------------

    @property
    def assets_generated(self) -> int:
        return sum(1 for a in self.assets if a.generated)

    @property
    def assets_reused(self) -> int:
        return sum(1 for a in self.assets if not a.generated)

    @property
    def total_variants(self) -> int:
        return len(self.variants)

    # ------------------------------------------------------------------
    # Output
    # ------------------------------------------------------------------

    def print_summary(self) -> None:
        """Print a formatted run summary to stdout."""
        w = 62  # box width

        def row(label: str, value: str, color_fn=None) -> str:
            val = color_fn(value) if color_fn else value
            padding = w - len(label) - len(value) - 4
            return f"  {label}{' ' * max(padding, 1)}{val}"

        print()
        print(_bold("  " + "─" * w))
        print(_bold(f"  {'Creative Automation Pipeline — Run Summary':^{w}}"))
        print(_bold("  " + "─" * w))

        print(row("Campaign",       self.campaign_id,          _cyan))
        print(row("Started",        self.started_at or "—"))
        print(row("Duration",       f"{self.duration_s}s"))
        print()
        print(row("Assets generated (API)", str(self.assets_generated),
                  _yellow if self.assets_generated > 0 else None))
        print(row("Assets reused (cache/disk)", str(self.assets_reused), _green))
        print(row("Variants composed", str(self.total_variants), _cyan))
        print()

        if self.compliance_total > 0:
            print(row("Compliance — passed",
                      f"{self.compliance_passed}/{self.compliance_total}",
                      _green if self.compliance_failed == 0 else _yellow))
            if self.compliance_failed > 0:
                print(row("Compliance — failed", str(self.compliance_failed), _red))

        print(_bold("  " + "─" * w))
        print()

        # Per-product breakdown
        if self.assets:
            print(_bold("  Assets"))
            for a in self.assets:
                method = _yellow("generated") if a.generated else _green("reused   ")
                print(f"    {method}  {a.product_id:<30} {_dim(a.source_path)}")
            print()

        if self.variants:
            print(_bold("  Variants"))
            for v in self.variants:
                ratio_label = v.ratio.replace(":", "x")
                print(
                    f"    {v.product_id:<30} {ratio_label:<8} "
                    f"{v.file_size_kb:>7.1f} KB  {_dim(v.output_path)}"
                )
            print()

        if self.compliance_flags:
            print(_bold("  Compliance flags"))
            for f in self.compliance_flags:
                icon = _red("ERROR  ") if f["severity"] == "error" else _yellow("WARNING")
                print(f"    {icon} [{f['check']}] {f['product_id']} / {f['ratio']}")
                print(f"           {_dim(f['message'])}")
            print()

        print(_bold("  " + "─" * w))
        print()

    def save(self, output_path: str | Path) -> None:
        """Persist the full run report as a JSON file."""
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)

        report_dict = {
            "campaign_id":  self.campaign_id,
            "started_at":   self.started_at,
            "finished_at":  self.finished_at,
            "duration_s":   self.duration_s,
            "assets": {
                "total":     len(self.assets),
                "generated": self.assets_generated,
                "reused":    self.assets_reused,
                "detail": [
                    {
                        "product_id":   a.product_id,
                        "product_name": a.product_name,
                        "generated":    a.generated,
                        "source_path":  a.source_path,
                        "duration_s":   a.duration_s,
                    }
                    for a in self.assets
                ],
            },
            "variants": {
                "total": self.total_variants,
                "detail": [
                    {
                        "product_id":   v.product_id,
                        "ratio":        v.ratio,
                        "output_path":  v.output_path,
                        "file_size_kb": v.file_size_kb,
                    }
                    for v in self.variants
                ],
            },
            "compliance": {
                "total":   self.compliance_total,
                "passed":  self.compliance_passed,
                "failed":  self.compliance_failed,
                "flags":   self.compliance_flags,
            },
        }

        with open(path, "w", encoding="utf-8") as fp:
            json.dump(report_dict, fp, indent=2)

        log = get_logger()
        log.info(f"Run report saved → {path}")
