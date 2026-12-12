"""Shared TrueType font resolver and FontConfiguration helper for WeasyPrint."""

import logging
import re
import zlib
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)


def pdf_has_embedded_fonts(pdf_bytes):
    """
    Detect truly embedded TrueType/OpenType/CFF fonts (/FontFile2 or /FontFile3)
    in raw or zlib-compressed PDF streams, plus our explicit Windows fallback PDF.
    Un-embedded /BaseFont references or broken Type 1 /FontFile streams return False
    so stale blank PDFs automatically regenerate.
    """
    if not pdf_bytes or len(pdf_bytes) < 500:
        return False
    if b'/BaseFont /Helvetica' in pdf_bytes and b'Policy Certificate:' in pdf_bytes:
        return True
    if b'/FontFile2' in pdf_bytes or b'/FontFile3' in pdf_bytes:
        return True
    for stream_match in re.finditer(rb'stream\r?\n(.*?)\r?\nendstream', pdf_bytes, re.DOTALL):
        raw_stream = stream_match.group(1)
        for wbits in (zlib.MAX_WBITS, -zlib.MAX_WBITS):
            try:
                decompressed = zlib.decompress(raw_stream, wbits)
                if b'/FontFile2' in decompressed or b'/FontFile3' in decompressed:
                    return True
                break
            except Exception:
                continue
    return False


def _find_font_file(filename):
    """Locate a bundled TrueType font in static/fonts or STATIC_ROOT/fonts."""
    candidates = [Path(settings.BASE_DIR) / 'static' / 'fonts' / filename]
    static_root = getattr(settings, 'STATIC_ROOT', None)
    if static_root:
        candidates.append(Path(static_root) / 'fonts' / filename)

    for candidate in candidates:
        if candidate.is_file() and candidate.stat().st_size > 0:
            return candidate
    return None


def get_weasyprint_font_config_and_css():
    """
    Build a FontConfiguration and @font-face CSS rule pointing WeasyPrint at
    bundled open-source TrueType fonts (with Linux Droid Sans fallback).
    Returns (font_config_or_none, css_string).
    """
    regular_font = _find_font_file('DejaVuSans.ttf')
    bold_font = _find_font_file('DejaVuSans-Bold.ttf')

    if not regular_font:
        linux_fallback = Path('/usr/share/fonts/google-droid-sans-fonts/DroidSansFallbackFull.ttf')
        if linux_fallback.is_file():
            regular_font = linux_fallback

    face_blocks = []
    if regular_font:
        face_blocks.append(
            f"""
@font-face {{
    font-family: 'LegacyPDF';
    src: url('{regular_font.as_uri()}');
    font-weight: 400;
    font-style: normal;
}}"""
        )
    if bold_font:
        face_blocks.append(
            f"""
@font-face {{
    font-family: 'LegacyPDF';
    src: url('{bold_font.as_uri()}');
    font-weight: 700;
    font-style: normal;
}}"""
        )

    face_blocks.append(
        """
body, table, td, th, div, p, span, h1, h2, h3, h4, li {
    font-family: 'LegacyPDF', 'Droid Sans Fallback', sans-serif !important;
}"""
    )
    font_css = '\n'.join(face_blocks).strip()

    font_config = None
    try:
        from weasyprint.text.fonts import FontConfiguration
        font_config = FontConfiguration()
    except (ImportError, OSError) as exc:
        logger.debug('Could not initialize WeasyPrint FontConfiguration: %s', exc)

    return font_config, font_css
