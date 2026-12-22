"""
icloudpd Menubar Monitor
macOS status bar app to monitor and control icloudpd Docker container on Unraid.
"""

import rumps
import paramiko
import threading
import time
import re
import subprocess
from datetime import datetime, timezone
from PyObjCTools import AppHelper

from config import (
    SSH_HOST, SSH_PORT, SSH_USER, SSH_PASSWORD,
    CONTAINER_NAME, POLL_INTERVAL, LOG_LINES,
    CONFIG_PATH, COOKIE_FILE, MFA_WARN_DAYS,
)
from i18n import t


# ── Status bar icons (emoji-based) ──────────────────────────────────────
ICON_RUNNING = "☁️"
ICON_STOPPED = "⛅"
ICON_ERROR = "🌧"
ICON_SYNCING = "⏳"
ICON_MFA_WARN = "⚠️"


class SSHConnection:
    """Manages a reusable SSH connection to the Unraid server."""

    def __init__(self):
        self._client = None
        self._lock = threading.Lock()

    def _connect(self):
        """Establish SSH connection."""
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            SSH_HOST,
            port=SSH_PORT,
            username=SSH_USER,
            password=SSH_PASSWORD,
            timeout=10,
            banner_timeout=10,
        )
        return client

    def execute(self, command, timeout=15):
        """Execute a command over SSH. Returns (stdout, stderr, exit_code)."""
        with self._lock:
            try:
                if self._client is None or self._client.get_transport() is None or not self._client.get_transport().is_active():
                    self._client = self._connect()
                stdin, stdout, stderr = self._client.exec_command(command, timeout=timeout)
                exit_code = stdout.channel.recv_exit_status()
                return stdout.read().decode("utf-8", errors="replace"), stderr.read().decode("utf-8", errors="replace"), exit_code
            except Exception as e:
                # Reset connection on error
                self._client = None
                raise e

    def close(self):
        with self._lock:
            if self._client:
                self._client.close()
                self._client = None


class ICloudPDMenubar(rumps.App):
    def __init__(self):
        super().__init__(
            ICON_ERROR,
            title=None,
            quit_button=None,
        )

        self.ssh = SSHConnection()
        self._status = "unknown"
        self._last_check = None
        self._logs_cache = ""
        self._days_remaining = None
        self._mfa_expiry_date = None

        # ── Build menu ──────────────────────────────────────────────
        self.status_item = rumps.MenuItem(t("status_checking"), callback=None)
        self.status_item.set_callback(None)

        self.last_check_item = rumps.MenuItem(t("last_check_none"), callback=None)
        self.last_check_item.set_callback(None)

        self.separator1 = rumps.separator

        # ── MFA section ─────────────────────────────────────────────
        self.mfa_expiry_item = rumps.MenuItem(t("mfa_checking"), callback=None)
        self.mfa_expiry_item.set_callback(None)

        self.mfa_days_item = rumps.MenuItem(t("days_remaining_none"), callback=None)
        self.mfa_days_item.set_callback(None)

        self.mfa_reauth_item = rumps.MenuItem(t("reauth_button"), callback=self.on_reauth)

        self.separator_mfa = rumps.separator

        # ── Container controls ──────────────────────────────────────
        self.start_item = rumps.MenuItem(t("start_container"), callback=self.on_start)
        self.stop_item = rumps.MenuItem(t("stop_container"), callback=self.on_stop)
        self.restart_item = rumps.MenuItem(t("restart_container"), callback=self.on_restart)

        self.separator2 = rumps.separator

        self.logs_item = rumps.MenuItem(t("show_logs"), callback=self.on_show_logs)
        self.refresh_item = rumps.MenuItem(t("check_now"), callback=self.on_refresh)

        self.separator3 = rumps.separator

        self.quit_item = rumps.MenuItem(t("quit"), callback=self.on_quit)

        self.menu = [
            self.status_item,
            self.last_check_item,
            self.separator1,
            self.mfa_expiry_item,
            self.mfa_days_item,
            self.mfa_reauth_item,
            self.separator_mfa,
            self.start_item,
            self.stop_item,
            self.restart_item,
            self.separator2,
            self.logs_item,
            self.refresh_item,
            self.separator3,
            self.quit_item,
        ]

        # Start background polling
        self._poll_thread = threading.Thread(target=self._poll_loop, daemon=True)
        self._poll_thread.start()

    # ── Polling ─────────────────────────────────────────────────────
    def _poll_loop(self):
        while True:
            self._check_status()
            time.sleep(POLL_INTERVAL)

    def _check_status(self):
        try:
            cmd = f'docker inspect --format "{{{{.State.Status}}}} {{{{.State.StartedAt}}}}" {CONTAINER_NAME} 2>/dev/null'
            stdout, stderr, code = self.ssh.execute(cmd)

            if code != 0 or not stdout.strip():
                self._update_ui("not_found", t("container_not_found"))
                return

            parts = stdout.strip().split(" ", 1)
            state = parts[0]
            started = parts[1] if len(parts) > 1 else ""

            if state == "running":
                # Get a quick health indicator from recent logs
                log_cmd = f"docker logs {CONTAINER_NAME} --tail 3 2>&1 | tail -1"
                log_out, _, _ = self.ssh.execute(log_cmd, timeout=10)
                last_log = log_out.strip().split("\n")[-1] if log_out.strip() else ""

                short_info = last_log[:60] + "…" if len(last_log) > 60 else last_log
                self._update_ui("running", t("running", short_info))
            elif state == "exited":
                self._update_ui("stopped", t("container_stopped"))
            elif state == "restarting":
                self._update_ui("syncing", t("container_restarting"))
            else:
                self._update_ui("unknown", f"Status: {state}")

            # Check MFA expiry
            self._check_mfa_expiry()

        except Exception as e:
            self._update_ui("error", t("ssh_error", str(e)[:50]))

    def _check_mfa_expiry(self):
        """Read DAYS_REMAINING and cookie expiry date from the server."""
        try:
            # Read DAYS_REMAINING
            cmd_days = f"cat {CONFIG_PATH}/DAYS_REMAINING 2>/dev/null"
            stdout, _, code = self.ssh.execute(cmd_days, timeout=10)
            if code == 0 and stdout.strip().isdigit():
                self._days_remaining = int(stdout.strip())
            else:
                self._days_remaining = None

            # Read MFA cookie expiry date from cookie file
            cmd_expiry = (
                f"grep 'X-APPLE-WEBAUTH-USER' {CONFIG_PATH}/{COOKIE_FILE} 2>/dev/null"
                f" | sed -e 's#.*expires=\"\\(.*\\)Z\"; HttpOnly.*#\\1#'"
            )
            stdout, _, code = self.ssh.execute(cmd_expiry, timeout=10)
            expiry_str = stdout.strip()
            if expiry_str:
                try:
                    self._mfa_expiry_date = datetime.strptime(expiry_str, "%Y-%m-%d %H:%M:%S")
                except ValueError:
                    self._mfa_expiry_date = None
            else:
                self._mfa_expiry_date = None

            # Update MFA UI on main thread
            AppHelper.callAfter(self._apply_mfa_ui)

        except Exception:
            AppHelper.callAfter(self._apply_mfa_error)

    def _apply_mfa_error(self):
        """Set MFA error text (must be called on main thread)."""
        self.mfa_expiry_item.title = t("mfa_fetch_error")
        self.mfa_days_item.title = t("days_remaining_unknown")

    def _apply_mfa_ui(self):
        """Update MFA-related menu items (must be called on main thread)."""
        if self._mfa_expiry_date:
            expiry_display = self._mfa_expiry_date.strftime("%d.%m.%Y %H:%M")
            self.mfa_expiry_item.title = t("mfa_expires", expiry_display)
        else:
            self.mfa_expiry_item.title = t("mfa_expiry_unknown")

        if self._days_remaining is not None:
            days = self._days_remaining
            if days <= 0:
                self.mfa_days_item.title = t("mfa_expired")
                # Override status bar icon
                self.title = ICON_MFA_WARN
            elif days <= MFA_WARN_DAYS:
                self.mfa_days_item.title = t("days_remaining_warn", days)
                if self._status == "running":
                    self.title = ICON_MFA_WARN
            else:
                self.mfa_days_item.title = t("days_remaining_ok", days)
        else:
            self.mfa_days_item.title = t("days_remaining_none")

    def _update_ui(self, status, text):
        self._status = status
        self._last_check = datetime.now().strftime("%H:%M:%S")
        AppHelper.callAfter(self._apply_ui, status, text)

    def _apply_ui(self, status, text):
        """Apply UI changes (must be called on main thread)."""
        icon_map = {
            "running": ICON_RUNNING,
            "stopped": ICON_STOPPED,
            "error": ICON_ERROR,
            "not_found": ICON_ERROR,
            "syncing": ICON_SYNCING,
            "unknown": ICON_ERROR,
        }
        self.title = icon_map.get(status, ICON_ERROR)
        self.status_item.title = f"Status: {text}"
        self.last_check_item.title = t("last_check", self._last_check)

        # Enable/disable buttons based on state
        is_running = status == "running"
        self.start_item.set_callback(None if is_running else self.on_start)
        self.stop_item.set_callback(self.on_stop if is_running else None)

    # ── Actions ─────────────────────────────────────────────────────
    def _run_docker_action(self, action, label):
        """Run a docker action in a background thread."""
        def _do():
            self._update_ui("syncing", f"{label}…")
            try:
                cmd = f"docker {action} {CONTAINER_NAME}"
                stdout, stderr, code = self.ssh.execute(cmd, timeout=60)
                if code != 0:
                    err = stderr.strip() or stdout.strip()
                    rumps.notification(
                        "icloudpd Monitor",
                        t("action_failed", label),
                        err[:100],
                    )
                else:
                    rumps.notification(
                        "icloudpd Monitor",
                        label,
                        t("action_success"),
                    )
                # Re-check immediately
                time.sleep(2)
                self._check_status()
            except Exception as e:
                self._update_ui("error", t("error", str(e)[:50]))
                rumps.notification("icloudpd Monitor", t("error", ""), str(e)[:100])

        threading.Thread(target=_do, daemon=True).start()

    def on_start(self, _):
        self._run_docker_action("start", t("action_start"))

    def on_stop(self, _):
        self._run_docker_action("stop", t("action_stop"))

    def on_restart(self, _):
        self._run_docker_action("restart", t("action_restart"))

    def on_refresh(self, _):
        threading.Thread(target=self._check_status, daemon=True).start()

    def on_show_logs(self, _):
        """Fetch logs and display in a window."""
        def _fetch_and_show():
            try:
                cmd = f"docker logs {CONTAINER_NAME} --tail {LOG_LINES} 2>&1"
                stdout, stderr, code = self.ssh.execute(cmd, timeout=20)
                log_text = stdout if stdout else stderr
                if not log_text.strip():
                    log_text = t("no_logs")

                # Write to temp file and open in TextEdit for a quick viewer
                tmp_path = "/tmp/icloudpd_logs.txt"
                header = t("logs_header", LOG_LINES) + "\n"
                header += t("logs_retrieved", datetime.now().strftime('%Y-%m-%d %H:%M:%S')) + "\n\n"
                with open(tmp_path, "w") as f:
                    f.write(header + log_text)
                subprocess.Popen(["open", "-a", "TextEdit", tmp_path])

            except Exception as e:
                rumps.notification("icloudpd Monitor", t("log_error"), str(e)[:100])

        threading.Thread(target=_fetch_and_show, daemon=True).start()

    def on_reauth(self, _):
        """Start re-authentication so Apple can push a code to trusted devices."""
        def _do_reauth():
            self._update_ui("syncing", t("auth_in_progress"))
            AppHelper.callAfter(lambda: setattr(self.mfa_reauth_item, "title", t("reauth_in_progress")))
            AppHelper.callAfter(lambda: self.mfa_reauth_item.set_callback(None))
            rumps.notification(
                "icloudpd Monitor",
                t("reauth_push_title"),
                t("reauth_push_msg"),
            )

            try:
                result = self._run_interactive_reauth()

                if result.get("cancelled"):
                    rumps.notification(
                        "icloudpd Monitor",
                        t("reauth_cancelled"),
                        t("reauth_cancelled_msg"),
                    )
                elif result["success"]:
                    rumps.notification(
                        "icloudpd Monitor",
                        t("auth_success"),
                        t("auth_session_renewed"),
                    )
                    self.ssh.execute(f"docker restart {CONTAINER_NAME}", timeout=60)
                    time.sleep(3)
                else:
                    rumps.notification(
                        "icloudpd Monitor",
                        t("auth_failed"),
                        result.get("error", t("auth_unknown_error"))[:100],
                    )

                self._check_status()

            except Exception as e:
                rumps.notification("icloudpd Monitor", t("auth_error"), str(e)[:100])
                self._update_ui("error", t("auth_error") + f": {str(e)[:50]}")
            finally:
                AppHelper.callAfter(self._reset_reauth_button)

        threading.Thread(target=_do_reauth, daemon=True).start()

    def _reset_reauth_button(self):
        self.mfa_reauth_item.title = t("reauth_button")
        self.mfa_reauth_item.set_callback(self.on_reauth)

    def _ask_mfa_code(self):
        """Ask for the Apple device code on the main thread. Returns code, or None if cancelled."""
        result = {"code": None}
        done = threading.Event()

        def _show():
            while True:
                window = rumps.Window(
                    message=t("reauth_message"),
                    title=t("reauth_title"),
                    default_text="",
                    ok=t("reauth_ok"),
                    cancel=t("reauth_cancel"),
                    dimensions=(280, 24),
                )
                response = window.run()
                if not response.clicked:
                    result["code"] = None
                    break
                mfa_code = response.text.strip()
                if re.match(r"^\d{6}$", mfa_code):
                    result["code"] = mfa_code
                    break
                rumps.notification(
                    "icloudpd Monitor",
                    t("invalid_code"),
                    t("invalid_code_msg"),
                )
            done.set()

        AppHelper.callAfter(_show)
        if not done.wait(timeout=180):
            return None
        return result["code"]

    def _mfa_prompt_seen(self, output):
        text = output.lower()
        return (
            "enter the code" in text
            or "verification code" in text
            or "two-factor authentication code" in text
            or "two-factor" in text
            or "2fa" in text
            or "please enter" in text
        )

    def _run_interactive_reauth(self):
        """Start icloudpd --auth-only, wait for the device prompt, then submit the code."""
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            SSH_HOST,
            port=SSH_PORT,
            username=SSH_USER,
            password=SSH_PASSWORD,
            timeout=15,
        )

        try:
            channel = client.get_transport().open_session()
            channel.settimeout(300)
            channel.get_pty()

            reauth_cmd = (
                f"docker exec -i {CONTAINER_NAME} sh -c '"
                f"rm -f /config/{COOKIE_FILE} /config/{COOKIE_FILE}.session 2>/dev/null; "
                f"/opt/icloudpd/bin/icloudpd "
                f"--username $(grep apple_id /config/icloudpd.conf | cut -d= -f2) "
                f"--cookie-directory /config "
                f"--auth-only "
                f"--domain com"
                f"'"
            )

            channel.exec_command(reauth_cmd)

            output = ""
            mfa_sent = False
            start_time = time.time()
            prompt_deadline = start_time + 90
            finish_deadline = start_time + 360

            while time.time() < finish_deadline:
                if channel.recv_ready():
                    chunk = channel.recv(4096).decode("utf-8", errors="replace")
                    output += chunk

                    if not mfa_sent and self._mfa_prompt_seen(output):
                        mfa_code = self._ask_mfa_code()
                        if not mfa_code:
                            channel.close()
                            return {"success": False, "cancelled": True, "output": output}
                        channel.sendall(mfa_code + "\n")
                        mfa_sent = True

                if channel.exit_status_ready():
                    while channel.recv_ready():
                        output += channel.recv(4096).decode("utf-8", errors="replace")
                    break

                if not mfa_sent and time.time() > prompt_deadline:
                    channel.close()
                    return {
                        "success": False,
                        "error": t("reauth_no_prompt"),
                        "output": output,
                    }

                time.sleep(0.5)

            if not channel.exit_status_ready():
                channel.close()
                return {
                    "success": False,
                    "error": t("reauth_timeout"),
                    "output": output,
                }

            exit_code = channel.recv_exit_status()
            output_lower = output.lower()
            if exit_code == 0 or "authentication successful" in output_lower or "great" in output_lower:
                return {"success": True, "output": output}

            lines = [l.strip() for l in output.strip().split("\n") if l.strip()]
            error_msg = lines[-1] if lines else f"Exit code: {exit_code}"
            return {"success": False, "error": error_msg, "output": output}

        finally:
            client.close()

    def on_quit(self, _):
        self.ssh.close()
        rumps.quit_application()


if __name__ == "__main__":
    ICloudPDMenubar().run()
