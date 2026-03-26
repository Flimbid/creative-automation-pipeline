"""
server.py
---------
Flask web server connecting the UI to the pipeline.

Everything is written directly to subfolders of the project root —
no temp directories, no copying, no surprises.

Folder layout (all relative to where server.py lives):
  assets/uploads/   — hero images uploaded from the UI
  assets/brand/     — logo and font uploads
  assets/cache/     — GenAI image cache (keyed by content hash)
  outputs/          — final composed creatives + reports

Run:
    python server.py

Then open:
    http://localhost:5000
"""

from __future__ import annotations

import json
import traceback
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
from dotenv import load_dotenv

load_dotenv()

# ---------------------------------------------------------------------------
# All paths are absolute and anchored to where THIS file lives.
# This works no matter which directory you launch `python server.py` from.
# ---------------------------------------------------------------------------
ROOT        = Path(__file__).parent.resolve()
UPLOADS_DIR = ROOT / "assets" / "uploads"
BRAND_DIR   = ROOT / "assets" / "brand"
CACHE_DIR   = ROOT / "assets" / "cache"
OUTPUTS_DIR = ROOT / "outputs"

# Create all folders up front so nothing can fail mid-run
for _dir in (UPLOADS_DIR, BRAND_DIR, CACHE_DIR, OUTPUTS_DIR):
    _dir.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Pipeline modules (imported after load_dotenv so env vars are available)
# ---------------------------------------------------------------------------
from loader     import load_brief
from resolver   import AssetResolver
from composer   import CreativeComposer
from compliance import ComplianceChecker
from logger     import RunReport

# ---------------------------------------------------------------------------
app = Flask(__name__, static_folder=str(ROOT), static_url_path="")
CORS(app)
# ---------------------------------------------------------------------------


@app.route("/")
def index():
    return send_from_directory(str(ROOT), "index.html")


@app.route("/api/status")
def status():
    return jsonify({"status": "ok"})


@app.route("/api/debug")
def debug():
    """Visit http://localhost:5000/api/debug to see all output files."""
    campaigns = []
    if OUTPUTS_DIR.exists():
        for campaign_dir in sorted(OUTPUTS_DIR.iterdir()):
            if not campaign_dir.is_dir():
                continue
            files = [
                {"path": str(f), "size_kb": round(f.stat().st_size / 1024, 1)}
                for f in sorted(campaign_dir.rglob("*")) if f.is_file()
            ]
            campaigns.append({"campaign": campaign_dir.name, "files": files})

    return jsonify({
        "root":        str(ROOT),
        "outputs_dir": str(OUTPUTS_DIR),
        "campaigns":   campaigns,
        "total_files": sum(len(c["files"]) for c in campaigns),
    })


@app.route("/outputs/<path:filename>")
def serve_output(filename):
    """Serve generated files so Open links in the UI work."""
    return send_from_directory(str(OUTPUTS_DIR), filename)


# ---------------------------------------------------------------------------
# Main pipeline endpoint
# ---------------------------------------------------------------------------

@app.route("/api/run", methods=["POST"])
def run_pipeline():
    """
    Accepts multipart/form-data:
      brief_json  — campaign brief as a JSON string
      <product_id> — hero image file per product (optional)
      logo        — brand logo PNG (optional)
      font        — brand font file (optional)
      dry_run     — "true" | "false"
      backend     — "openai" | "stability"
    """

    # 1. Parse brief
    raw = request.form.get("brief_json", "")
    if not raw:
        return jsonify({"success": False, "error": "brief_json is missing."}), 400

    try:
        brief_data = json.loads(raw)
    except json.JSONDecodeError as e:
        return jsonify({"success": False, "error": f"Invalid JSON: {e}"}), 400

    campaign_id = brief_data.get("campaign_id", "campaign")

    try:

        # 2. Save uploaded hero images directly to assets/uploads/
        for product in brief_data.get("products", []):
            pid  = product.get("product_id", "")
            file = request.files.get(pid)
            if file and file.filename:
                dest = UPLOADS_DIR / file.filename
                file.save(dest)
                product["asset_path"] = str(dest)
                print(f"[server] Saved hero image: {dest}")
            else:
                product["asset_path"] = None

        # 3. Save logo / font directly to assets/brand/
        logo_file = request.files.get("logo")
        if logo_file and logo_file.filename:
            logo_dest = BRAND_DIR / logo_file.filename
            logo_file.save(logo_dest)
            brief_data.setdefault("brand", {})["logo_path"] = str(logo_dest)
            print(f"[server] Saved logo: {logo_dest}")

        font_file = request.files.get("font")
        if font_file and font_file.filename:
            font_dest = BRAND_DIR / font_file.filename
            font_file.save(font_dest)
            if brief_data.get("brand"):
                brief_data["brand"]["font_path"] = str(font_dest)
            print(f"[server] Saved font: {font_dest}")

        # 4. Set output_dir to outputs/<campaign_id>/ — absolute path
        output_dir = OUTPUTS_DIR / campaign_id
        output_dir.mkdir(parents=True, exist_ok=True)
        brief_data["output_dir"] = str(output_dir)
        print(f"[server] Output dir: {output_dir}")

        # 5. Write brief to outputs/<campaign_id>/brief.json and validate
        brief_file = output_dir / "brief.json"
        brief_file.write_text(json.dumps(brief_data, indent=2), encoding="utf-8")
        brief = load_brief(brief_file)

        # 6. Run pipeline stages
        dry_run = request.form.get("dry_run", "false").lower() == "true"
        backend = request.form.get("backend", "openai")
        report  = RunReport(campaign_id=campaign_id)

        # Stage 2 — Resolve assets
        resolver = AssetResolver(
            brief=brief,
            cache_dir=CACHE_DIR,
            backend=backend,
            dry_run=dry_run,
        )
        resolved_assets = resolver.resolve_all()

        for product in brief.products:
            report.record_asset(
                product_id   = product.product_id,
                product_name = product.product_name,
                generated    = product.asset_path is None,
                source_path  = resolved_assets.get(product.product_id, ""),
            )

        # Stage 3 — Compose creatives
        composer         = CreativeComposer(brief=brief)
        composer_outputs = composer.compose_all(resolved_assets)

        for product_id, ratio_paths in composer_outputs.items():
            for ratio, out_path in ratio_paths.items():
                report.record_variant(
                    product_id  = product_id,
                    ratio       = ratio,
                    output_path = out_path,
                )

        # Stage 4 — Compliance
        compliance_report = None
        if brief.brand:
            checker           = ComplianceChecker(brief=brief)
            compliance_report = checker.check_all(composer_outputs)
            compliance_report.save(output_dir / "compliance_report.json")

        # Stage 5 — Save run report
        report.finish(compliance_report=compliance_report)
        report.save(output_dir / "run_report.json")

        # 7. Log every output file to the terminal
        print(f"[server] Files written:")
        for f in sorted(output_dir.rglob("*")):
            if f.is_file():
                print(f"  {f}")

        # 8. Build response payload
        outputs_payload = {}
        for product_id, ratio_paths in composer_outputs.items():
            outputs_payload[product_id] = {}
            for ratio, out_path in ratio_paths.items():
                p       = Path(out_path)
                size_kb = round(p.stat().st_size / 1024, 1) if p.exists() else 0
                rel_url = p.relative_to(ROOT).as_posix()
                outputs_payload[product_id][ratio] = {
                    "path":    str(p),
                    "url":     f"/{rel_url}",
                    "size_kb": size_kb,
                }

        compliance_payload = None
        if compliance_report:
            compliance_payload = {
                "total":  compliance_report.total_variants,
                "passed": compliance_report.passed,
                "failed": compliance_report.failed,
                "flags": [
                    {
                        "check":      fl.check,
                        "severity":   fl.severity,
                        "product_id": fl.product_id,
                        "ratio":      fl.ratio,
                        "message":    fl.message,
                    }
                    for result in compliance_report.results
                    for fl in result.flags
                ],
            }

        return jsonify({
            "success": True,
            "run_report": {
                "campaign_id":      campaign_id,
                "duration_s":       report.duration_s,
                "assets_generated": report.assets_generated,
                "assets_reused":    report.assets_reused,
                "total_variants":   report.total_variants,
                "run_report_url":   f"/outputs/{campaign_id}/run_report.json",
                "compliance_url":   f"/outputs/{campaign_id}/compliance_report.json" if brief.brand else None,
            },
            "compliance": compliance_payload,
            "outputs":    outputs_payload,
            "error":      None,
        })

    except SystemExit:
        return jsonify({
            "success": False,
            "error": "Brief validation failed — check all required fields.",
        }), 422

    except Exception as e:
        traceback.print_exc()
        return jsonify({"success": False, "error": str(e)}), 500


# ---------------------------------------------------------------------------
if __name__ == "__main__":
    print("\n  Creative Automation Pipeline")
    print("  ─────────────────────────────────────────────")
    print(f"  Project  →  {ROOT}")
    print(f"  Outputs  →  {OUTPUTS_DIR}")
    print(f"  UI       →  http://localhost:5000")
    print(f"  Debug    →  http://localhost:5000/api/debug")
    print()
    app.run(debug=True, port=5000)
