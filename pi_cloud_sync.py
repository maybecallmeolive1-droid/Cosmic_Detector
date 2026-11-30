#!/usr/bin/env python3
"""
pi_cloud_sync.py
=================

WHAT THIS SCRIPT DOES
----------------------
Copies (or moves) new files from a folder on the Raspberry Pi to a cloud
drive (Google Drive, Dropbox, OneDrive, etc.) using a command-line tool
called "rclone". It is meant to be triggered automatically -- by cron or
a systemd timer -- so the transfer happens whether or not anyone is
logged into the Pi's desktop, and even if the Pi has no monitor
attached at all (a very common setup for balloon/rover/sensor projects).

WHY RCLONE INSTEAD OF "DRAG AND DROP" OR A DESKTOP SYNC APP?
--------------------------------------------------------------
Google Drive/Dropbox desktop apps only run inside a graphical login
session. A "headless" Pi (SSH-only, no monitor, boots straight to a
command prompt) never starts that session, so a desktop sync app never
runs. rclone is just a command-line program: it needs no desktop, no
mouse, no window manager. It authenticates once (see SETUP below) and
after that it can be called from a script, a cron job, or a systemd
service exactly like `cp` or `rsync`. That is what makes this approach
GUI-independent.

HOW THE SCRIPT IS STRUCTURED (read top to bottom)
----------------------------------------------------
1. CONFIG           - the handful of settings you'll actually edit.
2. logging setup     - every run writes a timestamped line to a log file,
                        so if a transfer fails at 3am you can find out why.
3. rclone_is_ready()  - sanity check that rclone exists and the remote
                        (your cloud account) is configured, before we
                        try to use it.
4. list_pending_files() - looks at the watch folder and works out which
                        files still need uploading (we keep a small
                        "already uploaded" record so we never re-send a
                        file, and never skip a new one).
5. upload_file()      - calls rclone for a single file, with retries,
                        because Wi-Fi on a Pi in the field is flaky.
6. main()             - ties it together: find pending files, upload
                        each one, record success, optionally delete/move
                        the local copy once the cloud copy is confirmed.

SETUP (do this once per Pi, over SSH is fine)
------------------------------------------------
1. Install rclone:
       sudo apt update && sudo apt install -y rclone

2. Configure the cloud remote:
       rclone config
   Choose "New remote", give it a name (this script assumes "gdrive" -
   change REMOTE_NAME below if you pick something else), and select
   Google Drive/Dropbox/etc. It will ask to open a browser for login.

   If the Pi has no browser/monitor (true headless), run `rclone config`
   on your own laptop instead, authenticate there, then copy the
   resulting config file to the Pi:
       scp ~/.config/rclone/rclone.conf pi@<pi-ip>:~/.config/rclone/rclone.conf
   Now the Pi has valid, already-authenticated cloud credentials and
   never needs a browser again.

3. Test it manually once:
       rclone lsd gdrive:
   If that lists your Drive folders, the remote works.

4. Edit the CONFIG block below (folder paths, remote name, remote
   subfolder).

5. Schedule it so it runs without anyone logging in. Two common options:

   a) cron (simplest) - run `crontab -e` and add a line like:
        */10 * * * * /usr/bin/python3 /home/pi/pi_cloud_sync.py >> /home/pi/cron.log 2>&1
      This runs the script every 10 minutes, forever, from boot onward,
      with no GUI and no login required.

   b) systemd timer (more robust - retries, logs to journalctl, starts
      cleanly at boot). See the accompanying pi-cloud-sync.service and
      pi-cloud-sync.timer files / the README for the two unit files to
      drop in /etc/systemd/system/, then:
        sudo systemctl enable --now pi-cloud-sync.timer

Either way, the key point for "works irrespective of the GUI" is: cron
and systemd both run independently of any desktop session, starting as
soon as the Pi boots and the network is up.
"""

import logging
import subprocess
import sys
import time
import json
from pathlib import Path
from datetime import datetime, timezone

# ----------------------------------------------------------------------
# 1. CONFIG - the settings students will actually need to change
# ----------------------------------------------------------------------

# Folder ON THE PI where new files (photos, sensor logs, whatever the
# project produces) land before upload.
LOCAL_WATCH_DIR = Path("/home/pi/data")

# The rclone remote name you chose during `rclone config`, plus an
# optional subfolder on the cloud drive to keep things tidy.
REMOTE_NAME = "gdrive"
REMOTE_SUBFOLDER = "PiUploads"

# Where we keep a record of what has already been uploaded, so re-runs
# don't re-upload (or double-count) files. Just a small JSON file.
STATE_FILE = Path("/home/pi/.pi_cloud_sync_state.json")

# Log file - one line per run, one line per upload attempt.
LOG_FILE = Path("/home/pi/pi_cloud_sync.log")

# What to do with the local file once the cloud copy is confirmed:
#   "keep"   - leave the local file where it is (safest, uses more SD card space)
#   "delete" - remove the local file after a verified upload
DELETE_AFTER_UPLOAD = "keep"

# How many times to retry a single file before giving up on it this run
# (it will simply be tried again on the next scheduled run).
MAX_RETRIES = 3
RETRY_DELAY_SECONDS = 15

# ----------------------------------------------------------------------
# 2. Logging setup
# ----------------------------------------------------------------------

logging.basicConfig(
    filename=str(LOG_FILE),
    level=logging.INFO,
    format="%(asctime)s  %(levelname)s  %(message)s",
)
# Also print to the console/cron output, useful when testing by hand.
console = logging.StreamHandler(sys.stdout)
console.setLevel(logging.INFO)
console.setFormatter(logging.Formatter("%(levelname)s  %(message)s"))
logging.getLogger().addHandler(console)

log = logging.getLogger("pi_cloud_sync")


# ----------------------------------------------------------------------
# 3. Check rclone is installed and the remote is reachable
# ----------------------------------------------------------------------

def rclone_is_ready() -> bool:
    """
    Runs a couple of cheap rclone commands to fail fast with a clear
    error message, instead of a confusing crash halfway through a
    transfer.
    """
    try:
        subprocess.run(
            ["rclone", "version"],
            capture_output=True, check=True, text=True
        )
    except FileNotFoundError:
        log.error("rclone is not installed. Run: sudo apt install rclone")
        return False
    except subprocess.CalledProcessError as e:
        log.error("rclone --version failed: %s", e.stderr)
        return False

    # `rclone lsd <remote>:` lists top-level folders on the remote.
    # If the remote name is wrong or not authenticated, this fails.
    result = subprocess.run(
        ["rclone", "lsd", f"{REMOTE_NAME}:"],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        log.error(
            "Cannot reach remote '%s'. Did you run `rclone config`? Details: %s",
            REMOTE_NAME, result.stderr.strip()
        )
        return False

    return True


# ----------------------------------------------------------------------
# 4. Work out which files still need uploading
# ----------------------------------------------------------------------

def load_state() -> dict:
    """Returns {filename: iso_timestamp_uploaded} for files we've already sent."""
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2))


def list_pending_files(state: dict) -> list[Path]:
    """
    Anything in LOCAL_WATCH_DIR that isn't already recorded in `state`
    is considered new and gets uploaded. We deliberately compare by
    filename, not by scanning cloud storage on every run -- that would
    be slow and would need extra API calls.
    """
    if not LOCAL_WATCH_DIR.exists():
        log.error("Watch folder %s does not exist.", LOCAL_WATCH_DIR)
        return []

    all_files = [p for p in LOCAL_WATCH_DIR.iterdir() if p.is_file()]
    pending = [p for p in all_files if p.name not in state]
    return sorted(pending)


# ----------------------------------------------------------------------
# 5. Upload one file, with retries
# ----------------------------------------------------------------------

def upload_file(path: Path) -> bool:
    """
    Uses `rclone copyto` to send a single file to <remote>:<subfolder>/<name>.
    copyto (rather than copy) lets us control the exact destination
    filename and check the result of exactly one file at a time, which
    is easier to reason about and log than a bulk `rclone sync`.
    """
    destination = f"{REMOTE_NAME}:{REMOTE_SUBFOLDER}/{path.name}"

    for attempt in range(1, MAX_RETRIES + 1):
        log.info("Uploading %s -> %s (attempt %d/%d)",
                  path.name, destination, attempt, MAX_RETRIES)
        result = subprocess.run(
            ["rclone", "copyto", str(path), destination, "--checksum"],
            capture_output=True, text=True
        )
        if result.returncode == 0:
            log.info("Uploaded %s successfully.", path.name)
            return True

        log.warning("Attempt %d failed for %s: %s",
                    attempt, path.name, result.stderr.strip())
        if attempt < MAX_RETRIES:
            time.sleep(RETRY_DELAY_SECONDS)

    log.error("Giving up on %s after %d attempts.", path.name, MAX_RETRIES)
    return False


# ----------------------------------------------------------------------
# 6. Main - glue everything together
# ----------------------------------------------------------------------

def main() -> None:
    log.info("=== pi_cloud_sync run started ===")

    if not rclone_is_ready():
        log.error("Aborting run: rclone not ready.")
        sys.exit(1)

    state = load_state()
    pending = list_pending_files(state)

    if not pending:
        log.info("Nothing new to upload.")
        return

    log.info("%d new file(s) to upload.", len(pending))

    for path in pending:
        success = upload_file(path)
        if success:
            state[path.name] = datetime.now(timezone.utc).isoformat()
            save_state(state)  # save after every file, not just at the end,
                                # so a crash mid-run doesn't lose progress

            if DELETE_AFTER_UPLOAD == "delete":
                path.unlink()
                log.info("Deleted local copy of %s.", path.name)

    log.info("=== pi_cloud_sync run finished ===")


if __name__ == "__main__":
    main()
