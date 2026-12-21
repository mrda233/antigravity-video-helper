# -*- coding: utf-8 -*-
"""Zero-dependency UI bundler for antigravity-video-helper.

Bundles:
  - Verified inline @modelcontextprotocol/ext-apps SDK (cached in ui/src/ext_apps_sdk.js,
    auto-extracted from sibling antigravity-dev-helper/ui/handoff_app.html if absent)
  - ui/src/app.js
  - ui/src/template.html
into a single zero-CDN HTML file: ui/video_app.html.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from core.models import atomic_write_text  # noqa: E402

TEMPLATE_PATH = PLUGIN_ROOT / "ui" / "src" / "template.html"
APP_JS_PATH = PLUGIN_ROOT / "ui" / "src" / "app.js"
SDK_CACHE_PATH = PLUGIN_ROOT / "ui" / "src" / "ext_apps_sdk.js"
OUTPUT_HTML_PATH = PLUGIN_ROOT / "ui" / "video_app.html"
REF_HANDOFF_HTML = PLUGIN_ROOT.parent / "antigravity-dev-helper" / "ui" / "handoff_app.html"

SDK_END_MARKER = "const applyHostStyleVariables = O$;"


def load_or_extract_sdk() -> str:
    if SDK_CACHE_PATH.is_file():
        return SDK_CACHE_PATH.read_text(encoding="utf-8")

    if not REF_HANDOFF_HTML.is_file():
        raise FileNotFoundError(
            f"Neither {SDK_CACHE_PATH} nor reference {REF_HANDOFF_HTML} found to extract inline MCP App SDK."
        )

    ref_html = REF_HANDOFF_HTML.read_text(encoding="utf-8")
    start_tag = '<script type="module">'
    s_idx = ref_html.find(start_tag)
    if s_idx < 0:
        raise RuntimeError("Could not locate <script type=\"module\"> in reference handoff_app.html")
    body_start = s_idx + len(start_tag)
    e_idx = ref_html.find(SDK_END_MARKER, body_start)
    if e_idx < 0:
        raise RuntimeError(f"Could not locate SDK end marker {SDK_END_MARKER!r} in reference handoff_app.html")

    sdk_code = ref_html[body_start : e_idx + len(SDK_END_MARKER)].strip() + "\n"
    atomic_write_text(SDK_CACHE_PATH, sdk_code, encoding="utf-8")
    return sdk_code


def build_ui() -> Path:
    template = TEMPLATE_PATH.read_text(encoding="utf-8")
    if "<!--INLINE_APP_SCRIPT-->" not in template:
        raise RuntimeError("Missing <!--INLINE_APP_SCRIPT--> placeholder in template.html")

    sdk_js = load_or_extract_sdk()
    app_js = APP_JS_PATH.read_text(encoding="utf-8")
    # Strip any ES module import of ext-apps if present
    app_js = re.sub(
        r'^\s*import\s*\{[^}]*\}\s*from\s*["\']@modelcontextprotocol/ext-apps["\'];?\s*',
        "",
        app_js,
        flags=re.MULTILINE,
    )

    combined_script = f'<script type="module">\n{sdk_js}\n{app_js}\n</script>'
    final_html = template.replace("<!--INLINE_APP_SCRIPT-->", combined_script, 1)

    # Guard against accidental external CDN tags
    if re.search(r"<(?:script|link)[^>]+https?://", final_html, re.IGNORECASE):
        raise RuntimeError("External CDN <script>/<link> detected in bundled HTML!")

    atomic_write_text(OUTPUT_HTML_PATH, final_html, encoding="utf-8")
    size_kb = OUTPUT_HTML_PATH.stat().st_size / 1024.0
    print(f"[build_ui] Built {OUTPUT_HTML_PATH} ({OUTPUT_HTML_PATH.stat().st_size} bytes / {size_kb:.1f} KB)")
    return OUTPUT_HTML_PATH


if __name__ == "__main__":
    build_ui()
