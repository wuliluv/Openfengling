#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""内置登录·可行性原型 —— 在 App 自己的 webview 里登录 Suno，验证能否抓到 token。

目的：确认「干掉 Chrome 扩展、把登录做进 App 内」这条路走得通。
跑法：  ./.venv/bin/python engine/login_probe.py
然后在弹出的窗口里【正常登录你的 Suno 账号】（你平时怎么登就怎么登）。
终端会实时打印探测结果；一旦抓到 token 就写进 TOKEN_FILE，之后可直接去 App 上传测试。
"""
import os
import time
import json
import threading
from pathlib import Path

import webview

APP_NAME = "风聆Studio"
DATA_ROOT = Path.home() / "Library" / "Application Support" / APP_NAME
TOKEN_FILE = Path(
    os.environ.get("SUNO_TOKEN_FILE") or DATA_ROOT / "evidence/network/current_browser_token.json"
).expanduser()

# 让页面异步吐 Clerk token：kick 一次 → 下一拍读 window.__probeTok
KICK_JS = r"""
(function(){
  var seq = (Number(window.__probeSeq) || 0) + 1;
  window.__probeSeq = seq;
  window.__probeTok = '';
  try{
    if (window.Clerk && window.Clerk.session && window.Clerk.session.getToken){
      window.__probeState = 'pending';
      window.Clerk.session.getToken()
        .then(function(t){
          if (window.__probeSeq === seq) {
            window.__probeTok = t || '';
            window.__probeState = 'done';
          }
        })
        .catch(function(e){
          if (window.__probeSeq === seq) {
            window.__probeTok = '';
            window.__probeState = 'err:' + String(e);
          }
        });
    } else {
      window.__probeState = 'no-clerk';
    }
  } catch(e){ window.__probeState = 'exc:' + String(e); }
  return seq;
})()
"""

_done = {"ok": False}


def write_token(tok: str, source: str) -> None:
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "token": tok,
        "tokenSource": source,
        "receivedAt": int(time.time() * 1000),
        "ts": int(time.time() * 1000),
    }
    TOKEN_FILE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(TOKEN_FILE, 0o600)
    except Exception:
        pass


def read_cookie_session(window) -> str:
    """从 WKWebView cookie 仓抓 __session（能读到 HttpOnly，document.cookie 读不到的）。"""
    try:
        cookies = window.get_cookies() or []
    except Exception:
        return ""
    for c in cookies:
        try:
            for name in c:  # SimpleCookie 可迭代出 morsel 名
                if name == "__session" or name.startswith("__session"):
                    val = c[name].value
                    if val:
                        return val
        except Exception:
            continue
    return ""


def worker(window):
    print("=" * 56)
    print("窗口已开。请在窗口里【登录你的 Suno 账号】。")
    print("（平时用 Google 就点 Google，用邮箱就用邮箱——就是想验这个能不能登进去）")
    print("=" * 56)
    time.sleep(6)  # 等页面加载
    for i in range(900):  # ~最多 30 分钟
        state = "?"
        tok = ""
        try:
            state = window.evaluate_js(KICK_JS)
        except Exception as e:
            state = "kickerr:" + str(e)
        time.sleep(1.4)
        try:
            tok = window.evaluate_js("window.__probeTok || ''") or ""
        except Exception as e:
            tok = ""
            state = state + " / readerr:" + str(e)
        cookie_tok = read_cookie_session(window)

        if tok and len(str(tok)) > 80:
            print(f"\n✅✅ 抓到 Clerk 实时 token！长度 {len(tok)}，source=clerk")
            write_token(str(tok), "in-app-webview-clerk")
            _done["ok"] = True
            break
        if cookie_tok and len(str(cookie_tok)) > 80:
            print(f"\n✅ 抓到 __session cookie！长度 {len(cookie_tok)}（cookie 兜底路径也通）")
            write_token(str(cookie_tok), "in-app-webview-cookie")
            _done["ok"] = True
            break
        print(f"[{i:>3}] 还没抓到 · clerk={state} · clerkTokLen={len(str(tok))} · cookieLen={len(str(cookie_tok))} —— 请在窗口里完成登录")
        time.sleep(2.0)

    if _done["ok"]:
        print("\n" + "=" * 56)
        print(f"👉 已写入 {TOKEN_FILE}")
        print("👉 现在直接打开风聆Studio、拖一首歌上传，就能验证「不用扩展也能传」。")
        print("=" * 56)
    else:
        print("\n⚠️ 30 分钟内没抓到 token。把上面几行 clerk=... 的日志发我，我判断卡在哪。")


def main():
    window = webview.create_window(
        "内置登录原型 · 登录 Suno",
        "https://suno.com/",
        width=1120,
        height=820,
    )
    webview.start(worker, window)


if __name__ == "__main__":
    main()
