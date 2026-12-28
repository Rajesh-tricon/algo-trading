"""Local one-page setup form for the Upstox access token."""

import csv
import html
import hmac
import json
import math
import os
import secrets
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(ROOT, ".env")
CONSOLE_LOG_FILE = os.path.join(ROOT, "options_scheduler.log")
SIGNAL_LOG_FILE = os.path.join(ROOT, "option_signals.csv")
IST = ZoneInfo("Asia/Kolkata")
TOKEN_NAME = "UPSTOX_ACCESS_TOKEN"
HOST = "127.0.0.1"
PORT = 8765
MAX_BODY_BYTES = 8192


def daily_pnl():
    """Sum today's realized gross P&L from exit records, separately by mode."""
    today = datetime.now(IST).date()
    groups = {mode: {"gross_pnl": 0.0, "wins": 0, "losses": 0, "flat": 0, "unpriced": 0}
              for mode in ("live", "paper")}
    exits = {"LIVE_STOP_EXIT_FILLED": "live", "LIVE_EOD_EXIT_FILLED": "live",
             "PAPER_TRAILING_STOP_EXIT": "paper", "PAPER_STOP_LOSS_EXIT": "paper",
             "PAPER_EOD_EXIT": "paper"}
    result = {"date": today.isoformat(), "groups": groups, "error": None}
    try:
        with open(SIGNAL_LOG_FILE, newline="", encoding="utf-8") as handle:
            for row in csv.DictReader(handle):
                mode = exits.get(row.get("event"))
                if not mode:
                    continue
                try:
                    stamp = datetime.fromisoformat(row.get("timestamp") or "")
                except ValueError:
                    continue
                day = (stamp.astimezone(IST) if stamp.tzinfo else stamp.replace(tzinfo=IST)).date()
                if day != today:
                    continue
                group = groups[mode]
                try:
                    pnl = float(row.get("gross_pnl") or "")
                    if not math.isfinite(pnl):
                        raise ValueError
                except ValueError:
                    group["unpriced"] += 1
                    continue
                group["gross_pnl"] += pnl
                group["wins" if pnl > 0 else "losses" if pnl < 0 else "flat"] += 1
    except FileNotFoundError:
        pass
    except (OSError, csv.Error, UnicodeError) as exc:
        result["error"] = f"Could not read trade records: {exc}"
    for group in groups.values():
        group["gross_pnl"] = round(group["gross_pnl"], 2)
    return result


def scheduler_log_tail(max_bytes=64 * 1024, max_lines=300):
    if not os.path.isfile(CONSOLE_LOG_FILE):
        return "Scheduler log not found yet. Start or restart options_scheduler.py to capture its console output."
    try:
        with open(CONSOLE_LOG_FILE, "rb") as handle:
            file_day = datetime.fromtimestamp(os.fstat(handle.fileno()).st_mtime, IST).date()
            if file_day != datetime.now(IST).date():
                return "No scheduler logs for today yet."
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - max_bytes))
            content = handle.read().decode("utf-8", errors="replace")
        return "\n".join(content.splitlines()[-max_lines:]) or "Scheduler log is empty."
    except OSError as exc:
        return f"Could not read scheduler log: {exc}"


def token_is_saved():
    if not os.path.isfile(ENV_FILE):
        return False
    try:
        with open(ENV_FILE, encoding="utf-8") as handle:
            for line in handle:
                if "=" in line and not line.lstrip().startswith("#"):
                    name, value = line.split("=", 1)
                    if name.strip() == TOKEN_NAME and value.strip().strip("\"'"):
                        return True
    except OSError:
        return False
    return False


def save_token(token):
    token = token.strip()
    if not token or "\n" in token or "\r" in token or len(token) > 5000:
        raise ValueError("Enter a valid access token.")

    existing_lines = []
    if os.path.isfile(ENV_FILE):
        with open(ENV_FILE, encoding="utf-8") as handle:
            existing_lines = handle.readlines()

    output_lines = []
    token_written = False
    for line in existing_lines:
        if "=" in line and not line.lstrip().startswith("#"):
            name = line.split("=", 1)[0].strip()
            if name == TOKEN_NAME:
                if not token_written:
                    output_lines.append(f"{TOKEN_NAME}={token}\n")
                    token_written = True
                continue
        output_lines.append(line if line.endswith("\n") else line + "\n")
    if not token_written:
        output_lines.append(f"{TOKEN_NAME}={token}\n")

    temporary = ENV_FILE + ".tmp"
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.writelines(output_lines)
        os.chmod(temporary, 0o600)
        os.replace(temporary, ENV_FILE)
        os.chmod(ENV_FILE, 0o600)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


class TokenSetupHandler(BaseHTTPRequestHandler):
    server_version = "LocalTokenSetup/1.0"

    def log_message(self, _format, *_args):
        # Never log request bodies or token-related form data.
        return

    def send_html(self, status, content):
        data = content.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(data)

    def render_page(self, notice=""):
        saved = token_is_saved()
        status = "An access token is saved in the local .env file." if saved else "No access token is saved in the local .env file."
        notice_html = f'<p class="notice">{html.escape(notice)}</p>' if notice else ""
        saved_attr = "true" if saved else "false"
        return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Upstox scheduler console</title>
  <style>
    :root {{ color-scheme: light; font-family: system-ui, -apple-system, sans-serif; }}
    body {{ margin: 0; min-height: 100vh; display: grid; place-items: center; background: #f3f5f8; color: #18212b; }}
    main {{ width: min(100% - 32px, 1100px); box-sizing: border-box; background: #fff; padding: 32px; border-radius: 14px; box-shadow: 0 12px 40px #172b4d18; }}
    h1 {{ margin: 0 0 8px; font-size: 1.55rem; }}
    p {{ line-height: 1.5; }}
    .status {{ padding: 12px 14px; border-radius: 8px; background: #eef4f8; }}
    label {{ display: block; margin: 24px 0 8px; font-weight: 650; }}
    input {{ width: 100%; box-sizing: border-box; padding: 12px; border: 1px solid #9aa8b5; border-radius: 7px; font: inherit; }}
    button {{ margin-top: 16px; width: 100%; padding: 12px; border: 0; border-radius: 7px; background: #1266d4; color: white; font: inherit; font-weight: 650; cursor: pointer; }}
    button:hover {{ background: #0d54b4; }}
    .notice {{ color: #135c2e; font-weight: 600; }}
    .hint {{ color: #586674; font-size: .92rem; }}
    .pnl-section {{ margin-top: 32px; }}
    .pnl-section h2 {{ margin-bottom: 6px; font-size: 1.2rem; }}
    .pnl-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; }}
    .pnl-card {{ padding: 16px; border: 1px solid #d9e1e8; border-radius: 10px; background: #f8fafc; }}
    .pnl-value {{ display: block; margin: 6px 0; font-size: 1.65rem; font-weight: 700; }}
    .positive {{ color: #137333; }}
    .negative {{ color: #b3261e; }}
    .logs-heading {{ margin-top: 32px; display: flex; justify-content: space-between; align-items: baseline; gap: 12px; }}
    .logs-heading h2 {{ margin: 0; font-size: 1.2rem; }}
    #log-status {{ color: #586674; font-size: .85rem; }}
    #scheduler-log {{ box-sizing: border-box; min-height: 320px; max-height: 55vh; overflow-y: scroll; overflow-x: auto; scrollbar-width: thin; scrollbar-color: #718096 #1b2632; margin: 10px 0 0; padding: 16px; border-radius: 8px; background: #111820; color: #d8e2ec; font: 12px/1.55 ui-monospace, SFMono-Regular, Menlo, monospace; white-space: pre-wrap; overflow-wrap: anywhere; }}
    #scheduler-log::-webkit-scrollbar {{ width: 12px; height: 12px; }}
    #scheduler-log::-webkit-scrollbar-track {{ background: #1b2632; border-radius: 8px; }}
    #scheduler-log::-webkit-scrollbar-thumb {{ background: #718096; border: 3px solid #1b2632; border-radius: 8px; }}
    @media (max-width: 600px) {{ main {{ padding: 22px; }} #scheduler-log {{ font-size: 11px; }} }}
  </style>
</head>
<body>
  <main>
    <h1>Upstox access token</h1>
    <p class="status" data-saved="{saved_attr}">{html.escape(status)}</p>
    {notice_html}
    <p>Save the token used by the local trading scripts. The token is not shown again after saving.</p>
    <form action="/save" method="post" autocomplete="off">
      <input type="hidden" name="csrf" value="{html.escape(self.server.csrf_token)}">
      <label for="token">UPSTOX_ACCESS_TOKEN</label>
      <input id="token" name="token" type="password" required maxlength="5000" autocomplete="new-password" spellcheck="false">
      <button type="submit">Save token</button>
    </form>
    <p class="hint">The value is stored in this project’s .env file with owner-only file permissions. A running scheduler picks up the new token on its next Upstox API request.</p>
    <section class="pnl-section" aria-labelledby="pnl-title">
      <h2 id="pnl-title">Today's profit and loss</h2>
      <p class="hint" id="pnl-status">Loading closed trade results…</p>
      <div class="pnl-grid">
        <div class="pnl-card"><strong>Live trades</strong><span class="pnl-value" id="live-pnl">—</span><span class="hint" id="live-count"></span></div>
        <div class="pnl-card"><strong>Paper trades</strong><span class="pnl-value" id="paper-pnl">—</span><span class="hint" id="paper-count"></span></div>
      </div>
    </section>
    <section aria-labelledby="logs-title">
      <div class="logs-heading"><h2 id="logs-title">Options scheduler console</h2><span id="log-status">Connecting…</span></div>
      <pre id="scheduler-log" aria-live="polite">Loading scheduler log…</pre>
    </section>
  </main>
  <script>
    const logView = document.getElementById('scheduler-log');
    const logStatus = document.getElementById('log-status');
    async function refreshSchedulerLog() {{
      try {{
        const response = await fetch('/logs', {{cache: 'no-store'}});
        if (!response.ok) throw new Error(`HTTP ${{response.status}}`);
        const text = await response.text();
        const nearBottom = logView.scrollHeight - logView.scrollTop - logView.clientHeight < 48;
        logView.textContent = text;
        if (nearBottom) logView.scrollTop = logView.scrollHeight;
        logStatus.textContent = `Refreshing every 3 seconds · ${{new Date().toLocaleTimeString()}}`;
      }} catch (error) {{
        logStatus.textContent = `Could not refresh logs: ${{error.message}}`;
      }}
    }}
    refreshSchedulerLog();
    setInterval(refreshSchedulerLog, 3000);
    const rupees = new Intl.NumberFormat('en-IN', {{style: 'currency', currency: 'INR', signDisplay: 'exceptZero'}});
    async function refreshPnl() {{
      const status = document.getElementById('pnl-status');
      try {{
        const response = await fetch('/pnl', {{cache: 'no-store'}});
        if (!response.ok) throw new Error(`HTTP ${{response.status}}`);
        const data = await response.json();
        if (data.error) throw new Error(data.error);
        for (const mode of ['live', 'paper']) {{
          const group = data.groups[mode];
          const value = document.getElementById(`${{mode}}-pnl`);
          value.textContent = rupees.format(group.gross_pnl);
          value.className = 'pnl-value ' + (group.gross_pnl > 0 ? 'positive' : group.gross_pnl < 0 ? 'negative' : '');
          document.getElementById(`${{mode}}-count`).textContent =
            `${{group.wins}} winning · ${{group.losses}} losing · ${{group.flat}} flat exit records` +
            (group.unpriced ? ` · ${{group.unpriced}} without P&L` : '');
        }}
        status.textContent = `${{data.date}} IST · Realized gross P&L from scheduler exit records, before charges. Refreshes every 15 seconds.`;
      }} catch (error) {{
        status.textContent = `Could not update P&L: ${{error.message}}`;
      }}
    }}
    refreshPnl();
    setInterval(refreshPnl, 15000);
  </script>
</body>
</html>"""

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/pnl":
            data = json.dumps(daily_pnl()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)
            return
        if parsed.path == "/logs":
            data = scheduler_log_tail().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(data)
            return
        if parsed.path != "/":
            self.send_html(404, "<!doctype html><title>Not found</title>")
            return
        params = parse_qs(parsed.query)
        notice = "Token saved. A running scheduler will use it on its next Upstox API request." if params.get("saved") == ["1"] else ""
        self.send_html(200, self.render_page(notice))

    def do_POST(self):
        if urlparse(self.path).path != "/save":
            self.send_html(404, "<!doctype html><title>Not found</title>")
            return
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            content_length = 0
        if content_length <= 0 or content_length > MAX_BODY_BYTES:
            self.send_html(400, self.render_page("The submitted form was invalid."))
            return
        try:
            fields = parse_qs(self.rfile.read(content_length).decode("utf-8", errors="replace"),
                              max_num_fields=4)
        except ValueError:
            self.send_html(400, self.render_page("The submitted form was invalid."))
            return
        csrf = fields.get("csrf", [""])[0]
        token = fields.get("token", [""])[0]
        if not hmac.compare_digest(csrf, self.server.csrf_token):
            self.send_html(403, self.render_page("The form expired. Reload the page and try again."))
            return
        try:
            save_token(token)
        except (OSError, ValueError):
            self.send_html(400, self.render_page("Could not save the token. Check the token and local file permissions."))
            return
        self.send_response(303)
        self.send_header("Location", "/?saved=1")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()


def main():
    if os.path.isfile(ENV_FILE):
        os.chmod(ENV_FILE, 0o600)
    server = ThreadingHTTPServer((HOST, PORT), TokenSetupHandler)
    server.csrf_token = secrets.token_urlsafe(32)
    print(f"Token setup page listening at http://{HOST}:{PORT}")
    print("Only this computer can connect. Press Ctrl-C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Stopping token setup page.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
