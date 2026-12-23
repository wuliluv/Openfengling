"""Small, allowlisted support marks. Display only; never an identity proof.

The owner explicitly approved these neutral marks for screenshot triage.
No endpoint, account, fingerprint or authorization decision is exposed/changed.
"""
from __future__ import annotations

import re
import channel_config


def marker() -> str:
    return {
        "f65b387a901b4e709ec6ad247c03e7aa": "",
        "90231ec73f4d487991ea45ad6fe4a2c6": "·",
    }.get(channel_config.INSTALL_FAMILY, "")


def title(text: str) -> str:
    mark = marker()
    suffix = " " + mark
    return text if not mark or text.endswith(suffix) else text + suffix


def dialog(script: str, arguments: tuple) -> tuple[str, tuple]:
    """Decorate our AppleScript titles, not buttons, return values or clipboard."""
    if not marker():
        return script, arguments
    script = re.sub(r'with title "([^"\n]*)"', lambda m: 'with title "' + title(m[1]) + '"', script)
    if 'display alert (item 1 of argv)' in script and arguments:
        arguments = (title(str(arguments[0])), *arguments[1:])
    return script, arguments


def decorate_html(page: str) -> str:
    mark = marker()
    if not mark or 'id="fl-support-mark-style"' in page:
        return page
    # Fixed mark covers every product tab/overlay, while card marks survive a
    # cropped activation/error screenshot. No API calls or mutable UI state.
    style = '''<style id="fl-support-mark-style">
.fl-support-mark{position:fixed;right:12px;bottom:9px;z-index:2147483647;pointer-events:none;user-select:none;font:500 14px/16px -apple-system,sans-serif;color:#727588}
.brand::after,.lic-brand::after,.card h1::after,.lic-error:not(:empty)::after,.errbox:not(:empty)::after,#status:not(:empty)::after,#rateLimitCard::after,#localBackendOffline::after,.faq-head-copy h2::after,.download-job::after{content:"__MARK__";display:inline-block;font:500 14px/16px -apple-system,sans-serif;color:#727588;margin-left:6px;vertical-align:middle}
</style>'''.replace('__MARK__', mark)
    # JS alert/confirm belongs to this local product page only. Keep native
    # behavior, arguments and return values; never patch the external Suno page.
    script = '''<script id="fl-support-mark-dialogs">(()=>{const mark="__MARK__";for(const key of ['alert','confirm']){const original=window[key];window[key]=function(message){return original.call(window,String(message)+'\\n\\n'+mark);};}})();</script>'''.replace('__MARK__', mark)
    page = page.replace('</head>', style + script + '</head>', 1)
    return page.replace('<body>', '<body><span class="fl-support-mark" aria-hidden="true">' + mark + '</span>', 1)
