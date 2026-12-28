#!/usr/bin/env bash
set -euo pipefail
# Needs bubblewrap >= 0.8.0 (--disable-userns, --size); Ubuntu 24.04 ships 0.9.0, 22.x only 0.6.
bwrap --unshare-all --unshare-user --disable-userns --ro-bind / / --size 1048576 --tmpfs /tmp /bin/true 2>/dev/null \
  || { echo "Install bubblewrap >= 0.8.0 with --disable-userns support before deploying" >&2; exit 1; }
APP=/opt/zap-kite-mcp-prod
export UV_PYTHON_INSTALL_DIR=/var/lib/zapkiteprod/python
UNIT=zap-kite-mcp-prod
PORT=$(grep '^ZAP_KITE_MCP_PORT=' "$APP/.env" | cut -d= -f2 || true)
PORT=${PORT:-8019}

git -C "$APP" fetch --quiet origin
git -C "$APP" checkout --quiet -B prod origin/prod
chown -R zapkiteprod:zapkiteprod "$APP"
sudo -u zapkiteprod -H bash -c "export UV_PYTHON_INSTALL_DIR=$UV_PYTHON_INSTALL_DIR; cd $APP/mcp && ~/.local/bin/uv sync --no-dev --frozen"
sudo -u zapkiteprod -H "$APP/mcp/.venv/bin/python" - <<'PYCONFIG'
from dotenv import load_dotenv
import os
import re
from urllib.parse import parse_qs, urlparse
from zap_kite_mcp.config import load_settings
load_dotenv("/opt/zap-kite-mcp-prod/.env", override=True)
settings = load_settings()
for key in ("ZAP_KITE_MCP_PUBLIC_URL", "ZAP_KITE_MCP_APP_URL", "RESEND_API_KEY", "EMAIL_FROM"):
    if not os.environ.get(key, "").strip():
        raise SystemExit(f"Missing production setting: {key}")
if not settings.public_url.startswith("https://") or not settings.app_url.startswith("https://"):
    raise SystemExit("Production public URLs must use HTTPS")
if settings.muse_url not in ("", "https://mcp-server.slash.markets"):
    raise SystemExit("Production ZAP_KITE_MCP_MUSE_URL must be https://mcp-server.slash.markets")
if settings.claude_url not in ("", "https://mcp-claude.slash.markets"):
    raise SystemExit("Production ZAP_KITE_MCP_CLAUDE_URL must be https://mcp-claude.slash.markets")
REVIEWER_LOGIN_EMAIL = "mcp-review@theaicompany.org"
if settings.dev_login_email or settings.dev_login_code:
    if settings.dev_login_email != REVIEWER_LOGIN_EMAIL or not settings.dev_login_code:
        raise SystemExit(
            f"A fixed login code in production is allowed only for {REVIEWER_LOGIN_EMAIL}"
        )
if settings.muse_test_email or settings.muse_test_code:
    if not re.fullmatch(r"mcp-review\d+@theaicompany\.org", settings.muse_test_email):
        raise SystemExit("MUSE_TEST_EMAIL must be a reviewer address (mcp-review<number>@theaicompany.org)")
    if not re.fullmatch(r"\d{6}", settings.muse_test_code):
        raise SystemExit("MUSE_TEST_CODE must be 6 digits")
    if settings.muse_test_code == settings.dev_login_code:
        raise SystemExit("The two test accounts must have different codes")
if settings.host != "127.0.0.1":
    raise SystemExit("Production MCP must bind to loopback behind nginx")
options = parse_qs(urlparse(settings.database_url).query).get("options", [])
if options != ["-csearch_path=prod"]:
    raise SystemExit("Production DATABASE_URL must select only the prod schema")
print("Production configuration validated")
PYCONFIG
install -m 644 "$APP/deploy/$UNIT.service" "/etc/systemd/system/$UNIT.service"
install -m 644 "$APP"/deploy/zap-kite-test-account.{service,timer} /etc/systemd/system/
systemctl daemon-reload
systemctl enable "$UNIT"
systemctl restart "$UNIT"
READY=false
for attempt in {1..30}; do
  if curl -fsS --max-time 2 "http://127.0.0.1:$PORT/health" 2>/dev/null; then
    READY=true
    break
  fi
  sleep 1
done
if [ "$READY" != true ]; then
  systemctl status "$UNIT" --no-pager
  echo "MCP did not become healthy within the startup window" >&2
  exit 1
fi
systemctl is-active "$UNIT"
systemctl enable --now zap-kite-test-account.timer
echo
git -C "$APP" log -1 --format='deployed %h %s'
