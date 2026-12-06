"""
SymphonyVP Setup
Prepares a Fire TV Cube 3rd gen for booting from a USB stick:
  1. Guides first boot without network (to prevent firmware updates)
  2. Enables ADB debugging
  3. Runs the Pro-me3us bootloader unlock
  4. Guides post-unlock device setup
"""

import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import urllib.request
import zipfile

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

PLATFORM_TOOLS_URLS = {
    "Darwin":  "https://dl.google.com/android/repository/platform-tools-latest-darwin.zip",
    "Windows": "https://dl.google.com/android/repository/platform-tools-latest-windows.zip",
    "Linux":   "https://dl.google.com/android/repository/platform-tools-latest-linux.zip",
}
XDA_THREAD = (
    "https://xdaforums.com/t/"
    "unlock-magisk-twrp-firetv-3nd-gen-cube-gazelle-ps7718.4800530/"
)
ADB_PORT = 5555
MAX_FIRMWARE_BUILD = 7718
DL_CHUNK = 65536


# ---------------------------------------------------------------------------
# ADB
# ---------------------------------------------------------------------------

class Adb:
    def __init__(self, exe_path):
        self.exe = exe_path
        # The network serial of the Cube we are talking to. Every shell/push/
        # getprop is pinned to it with "-s", so another ADB device (a phone on
        # USB, or another network target) can never be picked by mistake.
        self.serial = None

    def _run(self, args, timeout=30):
        return subprocess.run([self.exe] + args,
                              capture_output=True, text=True, timeout=timeout)

    def _targeted(self, args, timeout):
        pre = ["-s", self.serial] if self.serial else []
        return self._run(pre + args, timeout=timeout)

    def connect(self, ip):
        self.serial = f"{ip}:{ADB_PORT}"
        r = self._run(["connect", self.serial], timeout=15)
        return "connected" in (r.stdout + r.stderr).lower()

    def disconnect(self):
        # Only drop our own connection, never every network ADB device.
        if self.serial:
            self._run(["disconnect", self.serial])

    def shell(self, cmd, timeout=120):
        r = self._targeted(["shell", cmd], timeout)
        return r.returncode, r.stdout.strip()

    def push(self, local, remote, timeout=300):
        r = self._targeted(["push", local, remote], timeout)
        return r.returncode == 0

    def getprop(self, prop):
        _, out = self.shell(f"getprop {prop}")
        return out


def app_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def tools_dir():
    """A writable directory to download platform-tools into. Prefer next to
    the app, but fall back to ~/.symphonyvp when the app lives somewhere
    read-only (a .app bundle, a read-only mount, Program Files)."""
    d = app_dir()
    if os.access(d, os.W_OK):
        return d
    home = os.path.join(os.path.expanduser("~"), ".symphonyvp")
    os.makedirs(home, exist_ok=True)
    return home


def find_adb():
    adb_name = "adb.exe" if sys.platform == "win32" else "adb"
    for base in (app_dir(), tools_dir()):
        local = os.path.join(base, "platform-tools", adb_name)
        if os.path.isfile(local):
            return local
    which = shutil.which("adb")
    if which:
        return which
    home = os.path.expanduser("~")
    for sdk in [
        os.path.join(home, "Library", "Android", "sdk"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk"),
    ]:
        p = os.path.join(sdk, "platform-tools", adb_name)
        if os.path.isfile(p):
            return p
    return None


def download_platform_tools(dest_dir, progress_cb=None):
    url = PLATFORM_TOOLS_URLS.get(platform.system())
    if not url:
        raise RuntimeError(f"No platform-tools for {platform.system()}")
    zip_path = os.path.join(dest_dir, "platform-tools.zip")
    with urllib.request.urlopen(url, timeout=60) as resp:
        total = int(resp.headers.get("Content-Length", 0))
        got = 0
        with open(zip_path, "wb") as f:
            while True:
                chunk = resp.read(DL_CHUNK)
                if not chunk:
                    break
                f.write(chunk)
                got += len(chunk)
                if progress_cb:
                    progress_cb(got, total)
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(dest_dir)
    os.remove(zip_path)
    adb_name = "adb.exe" if sys.platform == "win32" else "adb"
    adb_path = os.path.join(dest_dir, "platform-tools", adb_name)
    if sys.platform != "win32":
        os.chmod(adb_path, 0o755)
    return adb_path


def parse_firmware_build(version_str):
    m = re.search(r"PS(\d+)", version_str)
    return int(m.group(1)) if m else None


# ---------------------------------------------------------------------------
# GUI
# ---------------------------------------------------------------------------

STEPS = [
    "Welcome",
    "Prepare the Cube",
    "Connect",
    "Unlock Bootloader",
    "Device Setup",
    "Done",
]


class SetupApp:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("SymphonyVP Setup")
        self.root.geometry("720x580")
        self.root.resizable(False, False)

        style = ttk.Style()
        for theme in ("aqua", "vista", "clam"):
            try:
                style.theme_use(theme)
                break
            except Exception:
                pass

        self.adb = None
        self.cube_ip = tk.StringVar()
        # Gate for the unlock: only true once we have confirmed, in this
        # session, a gazelle Cube on a supported firmware.
        self.cube_ok = False
        # Set true once the unlock script has actually been launched with root.
        self.unlock_ran = False

        self._build_chrome()
        builders = [
            self._page_welcome,
            self._page_prepare,
            self._page_connect,
            self._page_unlock,
            self._page_setup,
            self._page_done,
        ]
        self.page_frames = []
        for b in builders:
            f = ttk.Frame(self.content)
            b(f)
            self.page_frames.append(f)
        self.current_page = 0
        self._show_page(0)

    def _build_chrome(self):
        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=24, pady=(16, 0))
        ttk.Label(top, text="SymphonyVP Setup",
                  font=("Helvetica", 18, "bold")).pack(anchor="w")
        self.lbl_step = ttk.Label(top, text="", font=("Helvetica", 10))
        self.lbl_step.pack(anchor="w", pady=(2, 0))
        ttk.Separator(self.root).pack(fill="x", padx=24, pady=8)
        self.content = ttk.Frame(self.root)
        self.content.pack(fill="both", expand=True, padx=24)
        ttk.Separator(self.root).pack(fill="x", padx=24, pady=8)
        nav = ttk.Frame(self.root)
        nav.pack(fill="x", padx=24, pady=(0, 16))
        self.btn_back = ttk.Button(nav, text="Back", command=self._go_back)
        self.btn_back.pack(side="left")
        self.btn_next = ttk.Button(nav, text="Next", command=self._go_next)
        self.btn_next.pack(side="right")

    def _show_page(self, idx):
        for f in self.page_frames:
            f.pack_forget()
        self.current_page = idx
        self.page_frames[idx].pack(fill="both", expand=True)
        if idx == len(STEPS) - 1:
            self._refresh_done()
        if idx < len(STEPS) - 1:
            self.lbl_step.config(
                text=f"Step {idx+1} of {len(STEPS)}: {STEPS[idx]}")
        else:
            self.lbl_step.config(text=STEPS[idx])
        self.btn_back.config(state="normal" if idx > 0 else "disabled")
        self.btn_next.config(
            text="Finish" if idx == len(STEPS) - 1 else "Next")

    def _go_back(self):
        if self.current_page > 0:
            self._show_page(self.current_page - 1)

    def _go_next(self):
        if self.current_page < len(STEPS) - 1:
            self._show_page(self.current_page + 1)
        else:
            self.root.destroy()

    def _log(self, widget, text):
        def do():
            widget.config(state="normal")
            widget.insert("end", text + "\n")
            widget.see("end")
            widget.config(state="disabled")
        self.root.after(0, do)

    # ---- Page 1: Welcome ----

    def _page_welcome(self, p):
        ttk.Label(p, text=(
            "This tool prepares a new Fire TV Cube (3rd gen) so it can "
            "boot from a USB stick."
        ), wraplength=650, justify="left").pack(anchor="w", pady=(8, 10))

        ttk.Label(p, text=(
            "What it does:\n\n"
            "1.  Walks you through the Cube's first boot without letting "
            "it update\n"
            "2.  Connects to the Cube and checks the firmware version\n"
            "3.  Unlocks the bootloader\n"
            "4.  Walks you through the post-unlock device setup"
        ), wraplength=650, justify="left").pack(anchor="w", pady=(0, 10))

        req = ttk.LabelFrame(p, text="Before you start")
        req.pack(fill="x", pady=(0, 6))
        for line in [
            "  Fire TV Cube 3rd gen (2022 model)",
            "  Do NOT plug in Ethernet yet",
            "  Download gazelle_unlock_v1.5.tar.gz from the XDA thread:",
        ]:
            ttk.Label(req, text=line, wraplength=630,
                      justify="left").pack(anchor="w", padx=12, pady=1)

        url_label = ttk.Label(req, text=f"  {XDA_THREAD}",
                              foreground="blue", cursor="hand2",
                              wraplength=630)
        url_label.pack(anchor="w", padx=12, pady=(0, 2))
        url_label.bind("<Button-1>", lambda e: self._open_url(XDA_THREAD))

        ttk.Label(req, text=(
            "  (You need an XDA account to download the attachment at the "
            "bottom of the first post)"
        ), wraplength=630, justify="left").pack(anchor="w", padx=12, pady=(0, 4))

        # ADB check
        self.lbl_adb = ttk.Label(p, text="")
        self.lbl_adb.pack(anchor="w", pady=(8, 0))
        row = ttk.Frame(p)
        row.pack(anchor="w", pady=(4, 0))
        ttk.Button(row, text="Check for ADB",
                   command=self._check_adb).pack(side="left")
        self.btn_dl_adb = ttk.Button(row, text="Download ADB",
                                     command=self._download_adb)

    @staticmethod
    def _open_url(url):
        import webbrowser
        webbrowser.open(url)

    def _check_adb(self):
        path = find_adb()
        if path:
            self.adb = Adb(path)
            self.lbl_adb.config(text=f"Found: {path}", foreground="green")
            self.btn_dl_adb.pack_forget()
        else:
            self.lbl_adb.config(text="ADB not found.", foreground="red")
            self.btn_dl_adb.pack(side="left", padx=(8, 0))

    def _download_adb(self):
        self.lbl_adb.config(text="Downloading platform-tools...",
                            foreground="black")
        self.root.update()
        def do():
            try:
                path = download_platform_tools(tools_dir())
                self.adb = Adb(path)
                self.root.after(0, lambda: self.lbl_adb.config(
                    text=f"Downloaded: {path}", foreground="green"))
            except Exception as e:
                # Bind the message now; `e` is gone by the time the lambda runs.
                msg = str(e)
                self.root.after(0, lambda: self.lbl_adb.config(
                    text=f"Failed: {msg}", foreground="red"))
        threading.Thread(target=do, daemon=True).start()

    # ---- Page 2: Prepare the Cube ----

    def _page_prepare(self, p):
        ttk.Label(p, text="First boot (no Ethernet)",
                  font=("Helvetica", 14, "bold")).pack(anchor="w", pady=(6, 6))

        ttk.Label(p, text=(
            "The Cube must go through Fire OS setup once before ADB is "
            "available. Do this without Ethernet so it cannot update its "
            "firmware."
        ), wraplength=650, justify="left").pack(anchor="w", pady=(0, 8))

        steps = [
            ("1.  Power on without Ethernet",
             "Plug in the Cube's power cable only. Do NOT connect Ethernet."),

            ("2.  Pair the remote",
             "If the remote does not pair automatically, reset it:\n"
             "Hold  LEFT + BACK + MENU  for 12 seconds (repeat once to be "
             "sure), then press the Alexa button or hold Home for 10 seconds."),

            ("3.  Skip the update check",
             "When the setup reaches \"Checking for updates\" or asks for "
             "a network connection:\n"
             "Hold  BACK + MENU  for 5 seconds to trigger VoiceView, "
             "then press  BACK  to skip past it."),

            ("4.  Finish setup and enable ADB",
             "Complete or skip the remaining setup screens. Then:\n"
             "  Settings > My Fire TV > About > tap \"Fire TV Cube\" 7 times\n"
             "  Settings > My Fire TV > Developer Options > ADB Debugging > ON"),

            ("5.  Plug in Ethernet and find the IP address",
             "Now connect the Ethernet cable. Find the Cube's IP address:\n"
             "  Settings > My Fire TV > About > Network\n"
             "Look for the IP address next to \"Connection\" (e.g. "
             "192.168.1.xxx).\n"
             "You will need this on the next screen. Then click Next."),
        ]

        for title, body in steps:
            f = ttk.LabelFrame(p, text=title)
            f.pack(fill="x", pady=(0, 4))
            ttk.Label(f, text=body, wraplength=620,
                      justify="left").pack(padx=12, pady=4)

    # ---- Page 3: Connect ----

    def _page_connect(self, p):
        ttk.Label(p, text=(
            "Enter the Cube's IP address (from Settings > About > Network)."
        ), wraplength=650, justify="left").pack(anchor="w", pady=(8, 12))

        row = ttk.Frame(p)
        row.pack(fill="x", pady=(0, 4))
        ttk.Label(row, text="Cube IP address:").pack(side="left")
        ttk.Entry(row, textvariable=self.cube_ip, width=18).pack(
            side="left", padx=(8, 8))
        ttk.Button(row, text="Connect",
                   command=self._do_connect).pack(side="left")

        self.lbl_conn = ttk.Label(p, text="")
        self.lbl_conn.pack(anchor="w", pady=(8, 0))
        self.lbl_fw = ttk.Label(p, text="")
        self.lbl_fw.pack(anchor="w", pady=(4, 0))

        note = ttk.LabelFrame(p, text="Important: watch the TV screen")
        note.pack(fill="x", pady=(16, 0))
        ttk.Label(note, text=(
            "When you click Connect, the Cube will show an \"Allow USB "
            "debugging\" prompt on the TV. You must approve it on the TV "
            "using the remote:\n\n"
            "  1. Check \"Always allow from this computer\"\n"
            "  2. Press OK\n\n"
            "The connection will fail if you do not approve the prompt."
        ), wraplength=630, justify="left").pack(padx=12, pady=8)

    def _do_connect(self):
        ip = self.cube_ip.get().strip()
        if not ip:
            self.lbl_conn.config(text="Enter the IP address.", foreground="red")
            return
        if not self.adb:
            self.lbl_conn.config(text="Go back and set up ADB first.",
                                 foreground="red")
            return
        self.cube_ok = False
        self.lbl_conn.config(text="Connecting...", foreground="black")
        self.lbl_fw.config(text="")
        self.root.update()

        def do():
            try:
                self.adb.disconnect()
                if not self.adb.connect(ip):
                    self.root.after(0, lambda: self.lbl_conn.config(
                        text="Could not connect. Check IP, enable ADB "
                             "debugging, and approve the prompt on the TV.",
                        foreground="red"))
                    return
                time.sleep(2)
                model = self.adb.getprop("ro.product.model")
                device = self.adb.getprop("ro.build.product")
                # The PSxxxx build id can live in any of several props
                # depending on the Fire OS version; search them all.
                build = self.adb.getprop("ro.build.version.incremental")
                fw_raw = " ".join(self.adb.getprop(p) for p in (
                    "ro.build.version.incremental",
                    "ro.build.version.name",
                    "ro.build.display.id",
                    "ro.build.fireos.version"))

                def update():
                    # adb "connect" succeeds at the TCP level even when the
                    # TV prompt has not been approved; then every getprop is
                    # empty. Treat that as "not authorised yet".
                    if not (model or device):
                        self.lbl_conn.config(
                            text="Reached the Cube, but it has not authorised "
                                 "this computer. Approve \"Allow USB "
                                 "debugging\" on the TV, then click Connect "
                                 "again.",
                            foreground="red")
                        return
                    self.lbl_conn.config(
                        text=f"Connected: {model} ({device}) at {ip}",
                        foreground="green")
                    if device and "gazelle" not in device.lower():
                        self.lbl_fw.config(
                            text=f"This is a {device}, not a 3rd gen Cube "
                                 "(gazelle). The unlock only works on the "
                                 "Fire TV Cube 3rd gen (2022).",
                            foreground="red")
                        return
                    bn = parse_firmware_build(fw_raw)
                    if bn and bn > MAX_FIRMWARE_BUILD:
                        self.lbl_fw.config(
                            text=f"Firmware {build} (PS{bn}) is too new. "
                                 f"Unlock supports PS{MAX_FIRMWARE_BUILD} "
                                 "and earlier.",
                            foreground="red")
                        return
                    if bn:
                        self.lbl_fw.config(
                            text=f"Firmware {build} (PS{bn}) -- supported.",
                            foreground="green")
                    else:
                        self.lbl_fw.config(
                            text=f"Firmware: {build or 'unknown'}. Could not "
                                 f"read a PSxxxx build number -- make sure it "
                                 f"is PS{MAX_FIRMWARE_BUILD} or earlier before "
                                 "unlocking.",
                            foreground="#b05a00")
                    # Gazelle, and firmware is supported or unknown.
                    self.cube_ok = True
                self.root.after(0, update)
            except Exception as e:
                msg = str(e)
                self.root.after(0, lambda: self.lbl_conn.config(
                    text=f"Error: {msg}", foreground="red"))

        threading.Thread(target=do, daemon=True).start()

    # ---- Page 4: Unlock ----

    def _page_unlock(self, p):
        ttk.Label(p, text=(
            "Select the gazelle_unlock_v1.5.tar.gz file."
        ), wraplength=650, justify="left").pack(anchor="w", pady=(8, 8))

        row = ttk.Frame(p)
        row.pack(fill="x", pady=(0, 8))
        self.unlock_path = tk.StringVar()
        ttk.Entry(row, textvariable=self.unlock_path, width=52).pack(
            side="left")
        ttk.Button(row, text="Browse...",
                   command=self._browse_unlock).pack(side="left", padx=(8, 0))

        self.btn_unlock = ttk.Button(p, text="Unlock Bootloader",
                                     command=self._do_unlock)
        self.btn_unlock.pack(anchor="w", pady=(4, 8))

        warn = ttk.LabelFrame(p, text="Warning")
        warn.pack(fill="x", pady=(0, 8))
        ttk.Label(warn, text=(
            "This will factory-reset the Cube and unlock the bootloader. "
            "Do not unplug the Cube or close this program until it finishes. "
            "In rare cases the unlock can permanently brick the device."
        ), wraplength=630, justify="left").pack(padx=12, pady=6)

        self.unlock_log = tk.Text(p, height=10, width=80, state="disabled",
                                  font=("Menlo" if sys.platform == "darwin"
                                        else "Consolas", 10))
        self.unlock_log.pack(fill="both", expand=True, pady=(4, 0))

    def _browse_unlock(self):
        initial = os.path.join(os.path.expanduser("~"), "Downloads")
        if not os.path.isdir(initial):
            initial = os.path.expanduser("~")
        path = filedialog.askopenfilename(
            title="Select unlock package",
            initialdir=initial,
            filetypes=[("tar.gz files", "*.tar.gz *.tgz"),
                       ("All files", "*.*")])
        if path:
            self.unlock_path.set(path)

    @staticmethod
    def _validate_package(path):
        try:
            with tarfile.open(path, "r:gz") as tf:
                names = tf.getnames()
        except Exception as e:
            return False, f"Cannot read archive: {e}"
        # The package is extracted with "-C /", so refuse anything that would
        # write outside /data/local/tmp (absolute paths, "..", stray trees).
        root = "data/local/tmp"
        ancestors = {"data", "data/local", "data/local/tmp"}
        for n in names:
            norm = n.replace("\\", "/").lstrip("./").rstrip("/")
            if n.startswith("/") or ".." in norm.split("/"):
                return False, f"Package has an unsafe path: {n}"
            if norm in ancestors:
                continue
            if not (norm == root or norm.startswith(root + "/")):
                return False, (
                    f"Package would write outside /{root}: {n}")
        has_ghost = any("gazl_ghostlock" in n for n in names)
        has_unlock = any("gazl_unlock" in n for n in names)
        if not has_ghost:
            return False, "Package does not contain gazl_ghostlock."
        if not has_unlock:
            return False, "Package does not contain gazl_unlock.sh."
        return True, None

    def _do_unlock(self):
        pkg = self.unlock_path.get().strip()
        if not pkg or not os.path.isfile(pkg):
            messagebox.showerror("Error", "Select the unlock package.")
            return
        if not self.adb:
            messagebox.showerror("Error", "ADB not set up -- go back.")
            return
        ip = self.cube_ip.get().strip()
        if not ip:
            messagebox.showerror("Error", "Not connected -- go back.")
            return
        # Never push the exploit at a device we have not confirmed is a
        # gazelle Cube on a supported firmware.
        if not self.cube_ok:
            messagebox.showerror(
                "Not confirmed",
                "Go back to Connect and confirm this is a Fire TV Cube 3rd "
                "gen (gazelle) on a supported firmware. The unlock is blocked "
                "until that check passes.")
            return

        ok, err = self._validate_package(pkg)
        if not ok:
            messagebox.showerror("Invalid package", err)
            return

        if not messagebox.askyesno(
                "Confirm",
                "This will factory-reset the Cube and unlock the bootloader.\n\n"
                "Continue?"):
            return

        log = self.unlock_log
        # Running gazl_ghostlock twice in one boot crashes the Cube, so make
        # sure a second click cannot start another run.
        self.btn_unlock.config(state="disabled")

        def do():
            phase = "connecting"
            try:
                # Connect
                self._log(log, f"Connecting to {ip}...")
                self.adb.disconnect()
                if not self.adb.connect(ip):
                    self._log(log, "ERROR: could not connect.")
                    return
                time.sleep(1)

                # Push
                phase = "pushing the package"
                self._log(log, f"Pushing {os.path.basename(pkg)}...")
                if not self.adb.push(pkg,
                        "/data/local/tmp/gazelle_unlock.tar.gz", timeout=120):
                    self._log(log, "ERROR: push failed.")
                    return
                self._log(log, "Push complete.")

                # Extract to /
                phase = "extracting the package"
                self._log(log, "Extracting...")
                rc, out = self.adb.shell(
                    "tar -xzvf /data/local/tmp/gazelle_unlock.tar.gz -C /",
                    timeout=60)
                if out:
                    for line in out.split("\n")[-8:]:
                        self._log(log, f"  {line}")
                # tar prints "chown ... Permission denied" for the data/
                # ancestors and still exits non-zero; that is expected here.

                # Verify files
                rc, out = self.adb.shell(
                    "ls -la /data/local/tmp/gazl_ghostlock "
                    "/data/local/tmp/gazl_unlock.sh 2>&1")
                self._log(log, out)

                # Temp root + unlock, in ONE shell. gazl_ghostlock elevates the
                # shell it runs in (the XDA thread runs both at one adb shell
                # prompt: "$" becomes "#"); it does NOT restart adbd, so the two
                # steps must share a session and we must not reconnect between
                # them. gazl_unlock.sh only runs if that shell is really root.
                # NOTE: this single-shell flow still needs verifying on a Cube.
                phase = "running gazl_ghostlock and gazl_unlock.sh"
                self._log(log,
                    "\nGaining temporary root and running the unlock...")
                self._log(log,
                    "Do not unplug the Cube. This may take several minutes.")
                rc, out = self.adb.shell(
                    "/data/local/tmp/gazl_ghostlock; "
                    "echo __ID__; id; "
                    "if [ \"$(id -u)\" = 0 ]; then "
                    "echo __ROOT_OK__; /data/local/tmp/gazl_unlock.sh; "
                    "else echo __NO_ROOT__; fi",
                    timeout=600)
                self._log(log, out or "(no output)")

                if "__NO_ROOT__" in out:
                    self._log(log, (
                        "\nERROR: gazl_ghostlock did not give root, so the "
                        "unlock was NOT run. gazl_ghostlock only works once "
                        "per boot -- if it was already run this boot, reboot "
                        "the Cube (unplug power) and try again."))
                    return

                self.unlock_ran = "__ROOT_OK__" in out
                self._log(log, (
                    "\n----\n"
                    "The Cube will reboot to TWRP to finish the unlock, "
                    "then boot into Fire OS for device setup.\n\n"
                    "Wait for the Fire OS setup screen, then click Next."))

            except subprocess.TimeoutExpired:
                # Only the final step rebooting the Cube is an expected
                # timeout; earlier phases are real failures.
                if phase.startswith("running gazl_ghostlock"):
                    self.unlock_ran = True
                    self._log(log,
                        "\nThe connection dropped -- the Cube most likely "
                        "rebooted for the unlock. Check the TV. If you see "
                        "the Fire OS setup screen, click Next.")
                else:
                    self._log(log,
                        f"\nTimed out while {phase}. The unlock did NOT run. "
                        "Check the Cube and try again.")
            except Exception as e:
                self._log(log, f"\nERROR while {phase}: {e}")
            finally:
                self.root.after(
                    0, lambda: self.btn_unlock.config(state="normal"))

        threading.Thread(target=do, daemon=True).start()

    # ---- Page 5: Device Setup ----

    def _page_setup(self, p):
        ttk.Label(p, text="Post-unlock device setup",
                  font=("Helvetica", 14, "bold")).pack(anchor="w", pady=(6, 6))

        ttk.Label(p, text=(
            "The unlock factory-resets the Cube. It will boot into Fire OS "
            "setup again. OTA updates are already disabled."
        ), wraplength=650, justify="left").pack(anchor="w", pady=(0, 8))

        steps = [
            ("1.  Pair the remote",
             "If the remote does not pair at the setup screen, reset it:\n"
             "Hold  LEFT + BACK + MENU  for 12 seconds (repeat once to be "
             "sure), then press the Alexa button or hold Home for 10 seconds."),

            ("2.  Skip \"Checking for updates\"",
             "Hold  BACK + MENU  for 5 seconds to trigger VoiceView, "
             "then press  BACK  to skip past it."),

            ("3.  Register the device",
             "Sign in with your Amazon account. Complete the remaining "
             "setup screens normally."),
        ]

        for title, body in steps:
            f = ttk.LabelFrame(p, text=title)
            f.pack(fill="x", pady=(0, 5))
            ttk.Label(f, text=body, wraplength=620,
                      justify="left").pack(padx=12, pady=5)

        ttk.Label(p, text=(
            "Once the Cube reaches the Fire TV home screen, the bootloader "
            "is unlocked. Click Next."
        ), wraplength=650, justify="left").pack(anchor="w", pady=(8, 0))

    # ---- Page 6: Done ----

    def _page_done(self, p):
        self.lbl_done_title = ttk.Label(p, text="Setup complete!",
                  font=("Helvetica", 14, "bold"))
        self.lbl_done_title.pack(anchor="w", pady=(16, 10))

        self.lbl_done_status = ttk.Label(p, text="", wraplength=650,
                                         justify="left")
        self.lbl_done_status.pack(anchor="w", pady=(0, 8))

        ttk.Label(p, text=(
            "When the bootloader is unlocked, the Cube boots from a USB stick "
            "when one is plugged in, and starts Fire OS when no stick is "
            "present.\n\n"
            "To install SymphonyVP:\n\n"
            "1.  Download the USB image (.img.gz) from the releases page\n"
            "2.  Write it to a USB stick (8 GB+) with balenaEtcher "
            "(validation on)\n"
            "3.  Plug the stick into the Cube's USB port (no hub), connect "
            "HDMI and Ethernet, power on\n"
            "4.  After about two minutes, open:"
        ), wraplength=650, justify="left").pack(anchor="w")

        url = "http://symphony-vp-0.local/"
        url_label = ttk.Label(p, text=url,
                              font=("Helvetica", 12, "underline"),
                              foreground="blue", cursor="hand2")
        url_label.pack(anchor="w", padx=24, pady=(4, 10))
        url_label.bind("<Button-1>", lambda e: self._open_url(url))

        ttk.Label(p, text=(
            "If that address doesn't resolve, find the Cube's IP in "
            "your router and open  http://<ip>/  instead."
        ), wraplength=650, justify="left").pack(anchor="w")

    def _refresh_done(self):
        if self.unlock_ran:
            self.lbl_done_title.config(text="Setup complete!")
            self.lbl_done_status.config(
                text="The unlock ran on the Cube. Once it has finished "
                     "rebooting and you have completed the Fire OS device "
                     "setup, the bootloader is unlocked.",
                foreground="green")
        else:
            self.lbl_done_title.config(text="Unlock not confirmed")
            self.lbl_done_status.config(
                text="This tool did not run the unlock on the Cube. If you "
                     "did not complete the Unlock Bootloader step, go back "
                     "and run it before writing the USB stick.",
                foreground="#b05a00")

    def run(self):
        self.root.mainloop()


def main():
    SetupApp().run()


if __name__ == "__main__":
    main()
