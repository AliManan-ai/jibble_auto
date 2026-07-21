#!/usr/bin/env python3
"""
Jibble auto clock in/out daemon — fully self-contained, no cron/n8n needed.

Run this once on your server and leave it running. It loops forever and,
Monday-Friday, clocks you in at 11:00 AM and out at 8:00 PM, Pakistan
time (Asia/Karachi) — using that timezone directly, regardless of what
timezone the server itself is set to.

------------------------------------------------------------------------
ONE-TIME SETUP (do this on a machine WITH a display/browser — your own
laptop, not the headless server):

    pip install playwright
    playwright install chromium
    python3 jibble_daemon.py setup

A Chrome window opens. Log in to Jibble manually (handle any 2FA), wait
until you see the Dashboard, then go back to the terminal and press
Enter. This creates jibble_session.json next to the script.
------------------------------------------------------------------------
DEPLOY ON THE SERVER:

    scp jibble_daemon.py jibble_session.json user@server:/home/user/jibble/
    ssh user@server
    cd /home/user/jibble
    pip3 install playwright
    playwright install chromium
    # Amazon Linux may also need: sudo dnf install -y nss atk cups-libs \
    #   libdrm libxkbcommon libXcomposite libXdamage libXfixes libXrandr \
    #   mesa-libgbm pango alsa-lib

Run it in the background so it survives you logging out:

    nohup python3 jibble_daemon.py run > jibble_daemon.out 2>&1 &

(Better: use the systemd service described at the bottom of this file so
it also auto-restarts on crash and on server reboot.)
------------------------------------------------------------------------
Sessions can expire after a while — if the log starts showing repeated
failures, re-run 'setup' locally and re-upload jibble_session.json.
"""

import sys
import time
import logging
import threading
from pathlib import Path
from datetime import datetime
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

# ---------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------
SESSION_FILE = Path(__file__).parent / "jibble_session.json"
JIBBLE_URL = "https://web.jibble.io/"
TIMEZONE = ZoneInfo("Asia/Karachi")

CLOCK_IN_TIME = (11, 0)     # 11:00 AM
CLOCK_OUT_TIME = (20, 0)    # 8:00 PM
WEEKDAYS_ONLY = True        # Monday-Friday
ACTION_TIMEOUT_SECONDS = 60 # hard time limit per clock action
POLL_INTERVAL_SECONDS = 20  # how often the daemon checks the clock

CLOCK_IN_SELECTOR = "i.jibble-icon-triangle-fill"
CLOCK_OUT_SELECTOR = "i.jibble-icon-square-rounded-fill"
CONFIRM_CLOCK_OUT_MODAL = "text=Confirm Clock Out"
END_WORK_FOR_DAY_LABEL = "text=End work for the day?"
SAVE_BUTTON = "button:has-text('Save')"

LOG_FILE = Path(__file__).parent / "jibble_daemon.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_FILE), logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger("jibble")


# ---------------------------------------------------------------------
# One-time interactive login
# ---------------------------------------------------------------------
def setup_session():
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()
        page.goto(JIBBLE_URL)
        print("Log in manually in the opened window (complete any 2FA).")
        input("Once you see your Dashboard, press Enter here to save the session...")
        context.storage_state(path=str(SESSION_FILE))
        browser.close()
        print(f"Session saved to {SESSION_FILE}")


# ---------------------------------------------------------------------
# Core clock in/out logic
# ---------------------------------------------------------------------
def _do_clock(action: str):
    selector = CLOCK_IN_SELECTOR if action == "in" else CLOCK_OUT_SELECTOR

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(storage_state=str(SESSION_FILE))
        page = context.new_page()
        page.goto(JIBBLE_URL, wait_until="networkidle")
        time.sleep(2)  # let the SPA finish rendering dashboard widgets

        page.click(selector, timeout=10000)
        time.sleep(1)

        if action == "out":
            # Clock Out opens a confirmation modal - confirm it explicitly.
            page.wait_for_selector(CONFIRM_CLOCK_OUT_MODAL, timeout=5000)
            page.click(END_WORK_FOR_DAY_LABEL)  # mark as full end-of-day clock out
            page.click(SAVE_BUTTON)
            time.sleep(1)

        # refresh saved session in case Jibble rotated tokens
        context.storage_state(path=str(SESSION_FILE))
        browser.close()


def clock(action: str):
    """Runs _do_clock with a hard timeout so a stuck browser can't freeze the daemon."""
    if not SESSION_FILE.exists():
        log.error("No saved session found. Run 'python3 jibble_daemon.py setup' first.")
        return

    result = {"error": None}

    def target():
        try:
            _do_clock(action)
        except Exception as e:
            result["error"] = e

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout=ACTION_TIMEOUT_SECONDS)

    if t.is_alive():
        log.error(f"Clock {action} timed out after {ACTION_TIMEOUT_SECONDS}s.")
    elif result["error"]:
        log.error(f"Clock {action} failed: {result['error']}")
    else:
        log.info(f"Clock {action} successful.")


# ---------------------------------------------------------------------
# Always-on scheduling loop
# ---------------------------------------------------------------------
def run_daemon():
    log.info("Jibble auto clock daemon started. Timezone=%s", TIMEZONE)
    last_run = {"in": None, "out": None}  # last date each action fired, avoids double-runs

    while True:
        try:
            now = datetime.now(TIMEZONE)
            today = now.date()
            is_weekday = now.weekday() < 5  # Mon=0 ... Fri=4

            if is_weekday or not WEEKDAYS_ONLY:
                if (now.hour, now.minute) == CLOCK_IN_TIME and last_run["in"] != today:
                    log.info("Triggering clock-in.")
                    clock("in")
                    last_run["in"] = today

                if (now.hour, now.minute) == CLOCK_OUT_TIME and last_run["out"] != today:
                    log.info("Triggering clock-out.")
                    clock("out")
                    last_run["out"] = today

        except Exception as e:
            # never let the loop die - log and keep going
            log.error(f"Unexpected error in main loop: {e}")

        time.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("setup", "run"):
        print("Usage: python3 jibble_daemon.py [setup|run]")
        sys.exit(1)

    if sys.argv[1] == "setup":
        setup_session()
    else:
        run_daemon()

# ---------------------------------------------------------------------
# OPTIONAL: run as a systemd service instead of nohup (recommended)
# ---------------------------------------------------------------------
# Create /etc/systemd/system/jibble-daemon.service with:
#
#   [Unit]
#   Description=Jibble auto clock in/out daemon
#   After=network.target
#
#   [Service]
#   Type=simple
#   User=ec2-user
#   WorkingDirectory=/home/ec2-user/jibble
#   ExecStart=/usr/bin/python3 /home/ec2-user/jibble/jibble_daemon.py run
#   Restart=always
#   RestartSec=10
#
#   [Install]
#   WantedBy=multi-user.target
#
# Then:
#   sudo systemctl daemon-reload
#   sudo systemctl enable jibble-daemon
#   sudo systemctl start jibble-daemon
#   sudo systemctl status jibble-daemon      # check it's running
#   journalctl -u jibble-daemon -f           # live logs
#
# This survives reboots and auto-restarts if the script ever crashes -
# closer to "leave it and forget it" than a bare nohup process.