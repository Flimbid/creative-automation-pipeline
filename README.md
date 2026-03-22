# Creative Automation Pipeline

A Python proof-of-concept that automates the generation of localised social ad
creatives from a campaign brief. Given a brief (JSON or YAML), the pipeline
resolves hero images, resizes them into three standard aspect ratios, overlays
the campaign message, runs brand and legal compliance checks, and saves every
variant to a structured output folder.

---

## Quick start

```bash
# 1 — Clone and enter the repo
git clone https://github.com/your-username/creative-automation-pipeline.git
cd creative-automation-pipeline

# 2 — Create a virtual environment
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

# 3 — Install dependencies
pip install -r requirements.txt

# 4 — Set your OpenAI API key
export OPENAI_API_KEY=sk-...     # Windows: set OPENAI_API_KEY=sk-...

# 5 — Run the pipeline
python main.py campaign_brief.json
```

A dry run (no API calls, placeholder images) needs no API key:

```bash
python main.py campaign_brief.json --dry-run
```

---

## Requirements

```
pillow>=10.0.0
pydantic>=2.0.0
pyyaml>=6.0
openai>=1.0.0        # only needed for OpenAI backend
requests>=2.28.0     # only needed for Stability AI backend
```

Install all at once:

```bash
pip install -r requirements.txt
```

---

## CLI reference

```
python main.py BRIEF_FILE [options]

Arguments:
  BRIEF_FILE              Path to campaign brief (.json or .yaml)

Options:
  --dry-run               Skip GenAI API calls; create placeholder images
  --backend               openai (default) | stability
  --skip-compliance       Skip compliance checks
  --log-level             debug | info (default) | warning | error
  --output-dir DIR        Override output directory from the brief
```

### Examples

```bash
# Standard run
python main.py campaign_brief.json

# Use Stability AI backend
export STABILITY_API_KEY=sk-...
python main.py campaign_brief.json --backend stability

# Development / CI — no API key needed
python main.py campaign_brief.json --dry-run

# Verbose output
python main.py campaign_brief.json --log-level debug

# Validate brief only (no pipeline execution)
python loader.py campaign_brief.json
```

---

## Campaign brief format

The brief is the single input to the pipeline. It can be JSON or YAML.

### Minimum valid brief

```json
{
  "campaign_id":   "summer_glow_2026",
  "campaign_name": "Summer Glow Campaign",
  "products": [
    {
      "product_id":       "sunscreen_spf50",
      "product_name":     "SunGuard SPF 50",
      "description":      "Sunscreen bottle on a sunny beach, golden hour lighting",
      "region":           "NL",
      "language":         "nl",
      "audience":         "Women aged 25-40, health-conscious, Netherlands",
      "campaign_message": "Voel de gloed deze zomer",
      "asset_path":       null
    },
    {
      "product_id":       "face_serum",
      "product_name":     "Glow Boost Serum",
      "description":      "Vitamin C serum on white marble, minimalist studio",
      "region":           "UK",
      "language":         "en",
      "audience":         "Skincare enthusiasts aged 28-45, United Kingdom",
      "campaign_message": "Your glow, amplified",
      "asset_path":       "assets/existing/face_serum_hero.png"
    }
  ],
  "aspect_ratios": ["1:1", "9:16", "16:9"]
}
```

### Full brief with brand compliance config

```json
{
  "campaign_id":   "summer_glow_2026",
  "campaign_name": "Summer Glow Campaign",
  "brand": {
    "primary_colors":   ["#FF6B35", "#FFFFFF", "#1A1A2E"],
    "logo_path":        "assets/brand/logo.png",
    "font_path":        "assets/brand/BrandFont-Bold.ttf",
    "prohibited_words": ["guaranteed", "cure", "free", "#1"]
  },
  "products": [
    {
      "product_id":       "sunscreen_spf50",
      "product_name":     "SunGuard SPF 50",
      "description":      "Lightweight sunscreen bottle on a sunny beach, golden hour lighting, clean product shot",
      "region":           "NL",
      "language":         "nl",
      "audience":         "Women aged 25-40, health-conscious, Netherlands",
      "campaign_message": "Voel de gloed deze zomer",
      "asset_path":       null
    },
    {
      "product_id":       "sunscreen_spf50",
      "product_name":     "SunGuard SPF 50",
      "description":      "Lightweight sunscreen bottle on a sunny beach, golden hour lighting, clean product shot",
      "region":           "UK",
      "language":         "en",
      "audience":         "Women aged 25-40, health-conscious, United Kingdom",
      "campaign_message": "Feel the glow this summer",
      "asset_path":       null
    },
    {
      "product_id":       "face_serum",
      "product_name":     "Glow Boost Serum",
      "description":      "Premium vitamin C serum on white marble, minimalist studio lighting",
      "region":           "US",
      "language":         "en",
      "audience":         "Skincare enthusiasts aged 28-45, United States",
      "campaign_message": "Your glow, amplified",
      "asset_path":       "assets/existing/face_serum_hero.png"
    }
  ],
  "aspect_ratios": ["1:1", "9:16", "16:9"],
  "output_dir":    null
}
```

### Field reference

| Field | Type | Required | Description |
|---|---|---|---|
| `campaign_id` | string | yes | Slug — becomes the top-level output folder name |
| `campaign_name` | string | yes | Human-readable title for logs |
| `brand` | object | no | Brand compliance config (enables bonus checks) |
| `products` | array | yes | Minimum 2 products (each carries its own targeting) |
| `aspect_ratios` | array | no | Minimum 3 ratios (default: `["1:1","9:16","16:9"]`) |
| `output_dir` | string | no | Override default `./outputs/{campaign_id}` |

**Product fields:**

| Field | Type | Required | Description |
|---|---|---|---|
| `product_id` | string | yes | Slug, e.g. `sunscreen_spf50` |
| `product_name` | string | yes | Display name used in image prompt |
| `description` | string | yes | Visual prompt — include setting, lighting, mood |
| `region` | string | yes | Target market code, e.g. `NL`, `UK`, `US` |
| `language` | string | no | BCP-47 locale for text overlay (default: `en`) |
| `audience` | string | yes | Audience description passed into the image prompt |
| `campaign_message` | string | yes | Text overlaid on every creative for this product (max 120 chars) |
| `asset_path` | string | no | Path to existing hero image; `null` triggers generation |

The same `product_id` can appear multiple times with different `region` values. For example, `sunscreen_spf50` for `NL` and `sunscreen_spf50` for `UK` are both valid in the same brief — they produce separate output folders and carry different messages and audiences.

---

## Output structure

```
outputs/
└── summer_glow_2026/
    ├── sunscreen_spf50/
    │   ├── nl/
    │   │   ├── 1x1/   └── summer_glow_2026_sunscreen_spf50_nl_1x1.png
    │   │   ├── 9x16/  └── summer_glow_2026_sunscreen_spf50_nl_9x16.png
    │   │   └── 16x9/  └── summer_glow_2026_sunscreen_spf50_nl_16x9.png
    │   └── uk/
    │       ├── 1x1/   └── summer_glow_2026_sunscreen_spf50_uk_1x1.png
    │       ├── 9x16/  └── summer_glow_2026_sunscreen_spf50_uk_9x16.png
    │       └── 16x9/  └── summer_glow_2026_sunscreen_spf50_uk_16x9.png
    ├── face_serum/
    │   └── us/
    │       ├── 1x1/   └── summer_glow_2026_face_serum_us_1x1.png
    │       ├── 9x16/  └── summer_glow_2026_face_serum_us_9x16.png
    │       └── 16x9/  └── summer_glow_2026_face_serum_us_16x9.png
    ├── compliance_report.json
    └── run_report.json
```

---

## Project structure

```
creative-automation-pipeline/
├── main.py            # CLI entry point — orchestrates all stages
├── models.py          # Pydantic v2 schema for campaign brief
├── loader.py          # Brief loader — JSON/YAML parsing + validation
├── resolver.py        # Asset resolver — cache + GenAI image generation
├── composer.py        # Creative composer — resize, crop, text overlay, logo
├── compliance.py      # Compliance checker — brand color, logo, legal
├── logger.py          # Structured logger + RunReport writer
├── campaign_brief.json         # Example brief
├── requirements.txt
├── assets/
│   ├── brand/         # logo.png, font files
│   ├── existing/      # Pre-supplied hero images
│   └── cache/         # Auto-generated image cache (gitignored)
└── outputs/           # Pipeline outputs (gitignored)
```

---

## Architecture and key design decisions

### 1. Brief as single source of truth
The campaign brief is the only input to the pipeline. All configuration —
products (each with their own region, language, audience, and message), ratios,
brand config, and prohibited words — lives in one file. This makes briefs
versionable in Git and auditable by non-technical stakeholders.

### 2. Content-addressed asset cache
The asset resolver builds a cache key from
`hash(campaign_id + product_id + description)`. This means:
- Re-running the pipeline with the same brief skips all API calls (free).
- Changing the image description automatically busts the cache (correct).
- Two campaigns can share the same product without cache collisions (safe).

### 3. Generate square, derive all ratios
The resolver always generates a single 1024×1024 image per product.
The composer then smart-crops (cover strategy, centre anchor) this into
every required aspect ratio. This is ~3× cheaper than calling the
image API once per ratio.

### 4. Perceptual color matching (Delta-E, not RGB distance)
The brand color compliance check converts both the image pixels and the
brand palette to CIE Lab color space before comparing. Lab is perceptually
uniform — equal numerical distances correspond to equal visual differences.
This avoids false failures caused by the image generation model rendering
a brand color at slightly different brightness or saturation.

### 5. Non-blocking compliance checks
Failed compliance checks produce `ComplianceFlag` objects, not exceptions.
The pipeline always completes all variants before surfacing a consolidated
report. This avoids wasting a partial run when one variant has a minor issue.
The process exits with code 1 if any compliance errors are found, making
it compatible with CI gates.

### 6. Zero mandatory dependencies for compliance
The color math, logo template matching, and legal scan are all implemented
in pure Python (stdlib `math`, `re`) plus Pillow — no NumPy, no OpenCV.
This keeps the install footprint small and the pipeline runnable in
restricted environments.

---

## Environment variables

| Variable | Default | Description |
|---|---|---|
| `OPENAI_API_KEY` | — | Required for OpenAI backend |
| `STABILITY_API_KEY` | — | Required for Stability AI backend |
| `GENAI_BACKEND` | `openai` | Backend to use (`openai` or `stability`) |

---

## Assumptions and limitations

- **Image generation quality** depends heavily on the `description` field in each product. Detailed prompts (setting, lighting, mood, framing) produce noticeably better results than short ones.
- **Smart crop anchors on the centre** of the hero image. If the product subject is off-centre in the generated image, some variants may crop it out. A future improvement would be saliency-based cropping.
- **Logo template matching** uses a global NCC score, not a sliding-window search. It confirms the logo was composited but cannot locate exactly where it appears. This is fast and dependency-free but less precise than OpenCV `matchTemplate`.
- **DALL-E 3 rate limits** — the free tier allows ~5 images/minute. The resolver includes a single automatic retry on `RateLimitError`. For campaigns with many products, running with `--dry-run` first is recommended to validate the full pipeline before spending API credits.
- **Localisation** of the campaign message overlay is not implemented in the MVP — the message is rendered as provided in the brief. Translation can be added by integrating the OpenAI Chat API or DeepL before the compose step.
- **Output images are RGB PNG** regardless of source format. CMYK sources are not supported.
