"""Ephemeral localhost loopback HTTP server for OAuth 2.0 + Google Picker.

Runs strictly on ``127.0.0.1`` with an OS-assigned ephemeral port, opens the
user's default system browser, waits for the single callback or picker post,
and shuts down immediately — zero background daemon overhead and zero embedded
WebEngine memory cost.
"""

from __future__ import annotations

import html
import json
import secrets
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, Optional

from .base import CloudAuthError, CloudCancelledError

_SUCCESS_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Lytrize — Connected</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: #0b1120; color: #e2e8f0; display: flex; align-items: center;
         justify-content: center; min-height: 100vh; margin: 0; }
  .card { background: #111c33; border: 1px solid #334155; border-radius: 14px;
          padding: 32px 36px; max-width: 440px; text-align: center;
          box-shadow: 0 20px 50px rgba(0,0,0,0.4); }
  h1 { margin: 0 0 10px; font-size: 20px; color: #a5b4fc; }
  p { margin: 0; font-size: 14px; color: #94a3b8; line-height: 1.5; }
</style>
</head>
<body>
  <div class="card">
    <h1>__TITLE__</h1>
    <p>__BODY__</p>
  </div>
</body>
</html>
"""


def _safe_js_json(val: Any) -> str:
    """Serialize ``val`` as JSON safe to embed inside an inline HTML ``<script>`` tag."""
    return (
        json.dumps(val)
        .replace("<", r"\u003c")
        .replace(">", r"\u003e")
        .replace("&", r"\u0026")
        .replace("\u2028", r"\u2028")
        .replace("\u2029", r"\u2029")
    )


def _render_status_page(title: str, body: str) -> bytes:
    """Render status page."""
    return (
        _SUCCESS_HTML
        .replace("__TITLE__", html.escape(title))
        .replace("__BODY__", html.escape(body))
        .encode("utf-8")
    )



def _open_system_browser(url: str) -> bool:
    """Open *url* in the OS browser without leaking PySide6's LD_LIBRARY_PATH on Linux."""
    import os as _os
    if _os.name != "posix":
        return bool(webbrowser.open(url, new=2))
    had_ld = "LD_LIBRARY_PATH" in _os.environ
    prev_ld = _os.environ.get("LD_LIBRARY_PATH")
    try:
        if _os.environ.get("LYTRIZE_ORIG_LD_LIBRARY_PATH_SET") == "1":
            orig = _os.environ.get("LYTRIZE_ORIG_LD_LIBRARY_PATH", "")
            if orig:
                _os.environ["LD_LIBRARY_PATH"] = orig
            else:
                _os.environ.pop("LD_LIBRARY_PATH", None)
        elif prev_ld and ("/opt/lytrize/venv" in prev_ld or "PySide6" in prev_ld):
            cleaned = [
                seg for seg in prev_ld.split(":")
                if seg and "/opt/lytrize/venv" not in seg and "PySide6" not in seg
            ]
            if cleaned:
                _os.environ["LD_LIBRARY_PATH"] = ":".join(cleaned)
            else:
                _os.environ.pop("LD_LIBRARY_PATH", None)
        return bool(webbrowser.open(url, new=2))
    finally:
        if had_ld and prev_ld is not None:
            _os.environ["LD_LIBRARY_PATH"] = prev_ld
        else:
            _os.environ.pop("LD_LIBRARY_PATH", None)


def run_oauth_loopback(
    build_auth_url: Callable[[str], str],
    *,
    expected_state: str,
    timeout: float = 180.0,
    cancel_event: Optional[threading.Event] = None,
    open_browser: bool = True,
) -> Dict[str, str]:
    """Run a single-use OAuth 2.0 loopback redirect flow.

    ``build_auth_url(redirect_uri)`` receives ``http://127.0.0.1:<port>/oauth/callback``
    and must return the full provider authorization URL.
    Returns ``{"code": ..., "redirect_uri": ...}``.
    """
    done = threading.Event()
    result: Dict[str, str] = {}
    error_holder: Dict[str, str] = {}
    allowed_hosts: set[str] = set()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _is_valid_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            return bool(host and host in allowed_hosts)

        def _send_security_headers(self) -> None:
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")

        def do_GET(self) -> None:  # noqa: N802
            if not self._is_valid_host():
                self.send_response(403)
                self.end_headers()
                return
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/oauth/callback":
                self.send_response(404)
                self.end_headers()
                return
            params = urllib.parse.parse_qs(parsed.query)
            err = (params.get("error") or [""])[0]
            state = (params.get("state") or [""])[0]
            code = (params.get("code") or [""])[0]

            if err:
                desc = (params.get("error_description") or [err])[0]
                error_holder["error"] = f"{err}: {desc}" if desc != err else err
                body = _render_status_page(
                    "Sign-in Cancelled",
                    f"Lytrize did not receive access ({err}). You can close this tab.",
                )
                self.send_response(200)
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(body)
                done.set()
                return

            if not code or not secrets.compare_digest(state, expected_state):
                error_holder["error"] = "OAuth state mismatch or missing authorization code."
                body = _render_status_page(
                    "Sign-in Error",
                    "Invalid OAuth callback state. Please close this tab and retry from Lytrize.",
                )
                self.send_response(400)
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(body)
                done.set()
                return

            result["code"] = code
            result["picked_file_ids"] = (params.get("picked_file_ids") or [""])[0]
            body = _render_status_page(
                "Connected to Lytrize",
                "Selection complete! You can close this tab and return to Lytrize.",
            )
            self.send_response(200)
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(body)
            done.set()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 0.5
    port = server.server_address[1]
    allowed_hosts.update({f"localhost:{port}", f"127.0.0.1:{port}"})
    redirect_uri = f"http://127.0.0.1:{port}/oauth/callback"

    serve_thread = threading.Thread(target=server.serve_forever, daemon=True)
    serve_thread.start()
    try:
        auth_url = build_auth_url(redirect_uri)
        if open_browser:
            _open_system_browser(auth_url)
        elapsed = 0.0
        step = 0.2
        while not done.is_set() and elapsed < timeout:
            if cancel_event is not None and cancel_event.is_set():
                raise CloudCancelledError("Sign-in cancelled.")
            done.wait(step)
            elapsed += step
        if not done.is_set():
            raise CloudAuthError("Sign-in timed out waiting for browser authorization.")
        if error_holder.get("error"):
            err_msg = error_holder["error"]
            if "access_denied" in err_msg.lower():
                raise CloudCancelledError("Sign-in was cancelled in the browser.")
            raise CloudAuthError(f"OAuth sign-in failed: {err_msg}")
        return {
            "code": result["code"],
            "redirect_uri": redirect_uri,
            "picked_file_ids": result.get("picked_file_ids", ""),
        }
    finally:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass


_PICKER_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Lytrize — Select Google Drive File</title>
<style>
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
         background: #0b1120; color: #e2e8f0; display: flex; align-items: center;
         justify-content: center; min-height: 100vh; margin: 0; }
  .card { background: #111c33; border: 1px solid #334155; border-radius: 14px;
          padding: 28px 32px; max-width: 460px; text-align: center;
          box-shadow: 0 20px 50px rgba(0,0,0,0.4); }
  h1 { margin: 0 0 8px; font-size: 19px; color: #a5b4fc; }
  p { margin: 0 0 16px; font-size: 14px; color: #94a3b8; line-height: 1.5; }
  button { background: #4f46e5; color: #fff; border: none; border-radius: 8px;
           padding: 10px 18px; font-weight: 600; cursor: pointer; font-size: 14px; }
  button:hover { background: #6366f1; }
</style>
<script src="https://apis.google.com/js/api.js"></script>
</head>
<body>
  <div class="card">
    <h1 id="title">Opening Google Drive Picker…</h1>
    <p id="status">Select a CSV, Excel (.xlsx/.xls), or Google Sheet to import into Lytrize.</p>
    <p style="font-size:12px;color:#64748b;margin-top:8px;">
      Seeing a Google 403 error in Brave / Firefox? Google Picker requires third-party cookies
      for <b>docs.google.com</b> — turn off Shields / Tracking Protection for <b>localhost</b>,
      then click <b>Open Picker Again</b>.
    </p>
    <div style="display:flex;gap:10px;justify-content:center;margin-top:14px;">
      <button id="retryBtn" onclick="openPicker()">Open Picker Again</button>
      <button style="background:#334155;" onclick="cancelPicker()">Cancel</button>
    </div>
  </div>
<script>
  const ACCESS_TOKEN = __ACCESS_TOKEN__;
  const API_KEY = __API_KEY__;
  const APP_ID = __APP_ID__;
  const NONCE = __NONCE__;

  function cancelPicker() {
    document.getElementById('title').textContent = 'Selection Cancelled';
    document.getElementById('status').textContent = 'You can close this tab and return to Lytrize.';
    postResult({action: 'cancel'});
  }

  function postResult(payload) {
    fetch('/picker/result', {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-Lytrize-Nonce': NONCE},
      body: JSON.stringify(payload)
    }).catch(() => {});
  }

  function pickerCallback(data) {
    if (data.action === google.picker.Action.PICKED) {
      const doc = (data.docs && data.docs[0]) || null;
      document.getElementById('title').textContent = 'File Selected!';
      document.getElementById('status').textContent =
        (doc ? doc.name : 'Dataset') + ' is loading in Lytrize. You can close this tab.';
      document.getElementById('retryBtn').style.display = 'none';
      postResult({action: 'picked', doc: doc});
    } else if (data.action === google.picker.Action.CANCEL) {
      document.getElementById('title').textContent = 'Selection Cancelled';
      document.getElementById('status').textContent = 'You can close this tab and return to Lytrize.';
      postResult({action: 'cancel'});
    }
  }

  function openPicker() {
    try {
      const docsView = new google.picker.DocsView()
        .setIncludeFolders(true)
        .setSelectFolderEnabled(false)
        .setMimeTypes(
          'text/csv,' +
          'application/vnd.ms-excel,' +
          'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,' +
          'application/vnd.google-apps.spreadsheet'
        );
      let builder = new google.picker.PickerBuilder()
        .addView(docsView)
        .enableFeature(google.picker.Feature.SUPPORT_DRIVES)
        .setOrigin(window.location.protocol + '//' + window.location.host)
        .setOAuthToken(ACCESS_TOKEN)
        .setDeveloperKey(API_KEY)
        .setCallback(pickerCallback)
        .setTitle('Select a dataset for Lytrize');
      if (APP_ID) {
        builder = builder.setAppId(APP_ID);
      }
      const picker = builder.build();
      picker.setVisible(true);
    } catch (e) {
      document.getElementById('title').textContent = 'Picker Error';
      document.getElementById('status').textContent = String(e);
      document.getElementById('retryBtn').style.display = 'inline-block';
      postResult({action: 'error', error: String(e)});
    }
  }

  window.addEventListener('load', () => {
    if (typeof gapi === 'undefined') {
      document.getElementById('title').textContent = 'Could not load Google Picker';
      document.getElementById('status').textContent = 'Check your internet connection and retry.';
      postResult({action: 'error', error: 'Google Picker JS (gapi) failed to load.'});
      return;
    }
    gapi.load('picker', {callback: openPicker});
  });
</script>
</body>
</html>
"""


def run_google_picker_loopback(
    *,
    access_token: str,
    api_key: str,
    app_id: str = "",
    timeout: float = 300.0,
    cancel_event: Optional[threading.Event] = None,
    open_browser: bool = True,
) -> Optional[Dict[str, Any]]:
    """Host Google Picker on an ephemeral localhost page and return the picked doc dict.

    Returns ``None`` if the user cancels the Picker dialog.
    """
    nonce = secrets.token_urlsafe(24)
    done = threading.Event()
    payload_holder: Dict[str, Any] = {}

    page_bytes = (
        _PICKER_HTML
        .replace("__ACCESS_TOKEN__", _safe_js_json(access_token))
        .replace("__API_KEY__", _safe_js_json(api_key))
        .replace("__APP_ID__", _safe_js_json(app_id or ""))
        .replace("__NONCE__", _safe_js_json(nonce))
        .encode("utf-8")
    )

    allowed_hosts: set[str] = set()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _is_valid_host(self) -> bool:
            host = (self.headers.get("Host") or "").strip().lower()
            return bool(host and host in allowed_hosts)

        def do_GET(self) -> None:  # noqa: N802
            if not self._is_valid_host():
                self.send_response(403)
                self.end_headers()
                return
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/picker":
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(page_bytes)

        def do_POST(self) -> None:  # noqa: N802
            if not self._is_valid_host():
                self.send_response(403)
                self.end_headers()
                return
            origin = (self.headers.get("Origin") or "").strip().lower()
            # Origin is validated when present; non-browser loopback callers remain gated by Host + X-Lytrize-Nonce.
            if origin and origin not in {f"http://{h}" for h in allowed_hosts}:
                self.send_response(403)
                self.end_headers()
                return
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != "/picker/result":
                self.send_response(404)
                self.end_headers()
                return
            if not secrets.compare_digest(self.headers.get("X-Lytrize-Nonce") or "", nonce):
                self.send_response(403)
                self.end_headers()
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            length = max(0, min(length, 256 * 1024))
            raw = self.rfile.read(length)
            try:
                payload_holder["data"] = json.loads(raw.decode("utf-8"))
            except Exception:
                payload_holder["data"] = {"action": "error", "error": "Malformed picker payload"}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"ok":true}')
            done.set()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 0.5
    port = server.server_address[1]
    allowed_hosts.update({f"localhost:{port}", f"127.0.0.1:{port}"})
    picker_url = f"http://127.0.0.1:{port}/picker"

    serve_thread = threading.Thread(target=server.serve_forever, daemon=True)
    serve_thread.start()
    try:
        if open_browser:
            _open_system_browser(picker_url)
        elapsed = 0.0
        step = 0.2
        while not done.is_set() and elapsed < timeout:
            if cancel_event is not None and cancel_event.is_set():
                raise CloudCancelledError("File selection cancelled.")
            done.wait(step)
            elapsed += step
        if not done.is_set():
            raise CloudCancelledError("Google Drive file selection timed out.")
        data = payload_holder.get("data") or {}
        action = data.get("action")
        if action == "picked" and isinstance(data.get("doc"), dict):
            return data["doc"]
        if action == "error":
            raise CloudAuthError(f"Google Picker error: {data.get('error', 'unknown error')}")
        return None
    finally:
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            pass
