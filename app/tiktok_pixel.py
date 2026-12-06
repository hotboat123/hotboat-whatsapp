"""TikTok Pixel: snippet oficial + marcador en HTML.

Variable de entorno: TIKTOK_PIXEL_ID (alfanumerico, p. ej. DCA76JBC77U0JHC42N10).
Mismo patron que meta_pixel.py: el id se inyecta al servir la pagina (settings.tiktok_pixel_id).
"""
from __future__ import annotations

import os

_PLACEHOLDER = "<!--TIKTOK_PIXEL_HEAD-->"


def sanitize_pixel_id(raw: str | None) -> str:
    if not raw:
        return ""
    return "".join(c for c in raw.strip().upper() if c.isalnum())


def get_tiktok_pixel_id() -> str:
    return sanitize_pixel_id(os.environ.get("TIKTOK_PIXEL_ID", ""))


def is_tiktok_pixel_enabled() -> bool:
    return bool(get_tiktok_pixel_id())


def tiktok_pixel_head_html(pixel_id: str) -> str:
    """Base code + page() (plantilla oficial TikTok)."""
    if not pixel_id:
        return ""
    return f"""<!-- TikTok Pixel Code Start -->
<script>
!function (w, d, t) {{
w.TiktokAnalyticsObject=t;var ttq=w[t]=w[t]||[];ttq.methods=["page","track","identify","instances","debug","on","off","once","ready","alias","group","enableCookie","disableCookie","holdConsent","revokeConsent","grantConsent"],ttq.setAndDefer=function(t,e){{t[e]=function(){{t.push([e].concat(Array.prototype.slice.call(arguments,0)))}}}};for(var i=0;i<ttq.methods.length;i++)ttq.setAndDefer(ttq,ttq.methods[i]);ttq.instance=function(t){{for(
var e=ttq._i[t]||[],n=0;n<ttq.methods.length;n++)ttq.setAndDefer(e,ttq.methods[n]);return e}},ttq.load=function(e,n){{var r="https://analytics.tiktok.com/i18n/pixel/events.js",o=n&&n.partner;ttq._i=ttq._i||{{}},ttq._i[e]=[],ttq._i[e]._u=r,ttq._t=ttq._t||{{}},ttq._t[e]=+new Date,ttq._o=ttq._o||{{}},ttq._o[e]=n||{{}};n=document.createElement("script")
;n.type="text/javascript",n.async=!0,n.src=r+"?sdkid="+e+"&lib="+t;e=document.getElementsByTagName("script")[0];e.parentNode.insertBefore(n,e)}};

ttq.load('{pixel_id}');
ttq.page();
}}(window, document, 'ttq');
</script>
<!-- TikTok Pixel Code End -->"""


def apply_tiktok_pixel_placeholder(html: str, pixel_id: str) -> str:
    pid = sanitize_pixel_id(pixel_id) if pixel_id else ""
    snippet = tiktok_pixel_head_html(pid)
    if _PLACEHOLDER in html:
        return html.replace(_PLACEHOLDER, snippet, 1)
    return html


def tiktok_pixel_startup_message() -> str:
    pid = get_tiktok_pixel_id()
    if pid:
        return f"[TikTok Pixel] enabled (TIKTOK_PIXEL_ID ok, {len(pid)} chars)"
    return "[TikTok Pixel] disabled - set TIKTOK_PIXEL_ID"
