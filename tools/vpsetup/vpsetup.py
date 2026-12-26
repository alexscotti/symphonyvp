"""
SymphonyVP Setup
Prepares a Fire TV Cube 3rd gen for booting from a USB stick:
  1. Guides the Cube's normal Fire OS setup and turning on ADB
  2. Connects and checks the model and firmware
  3. Runs the Pro-me3us bootloader unlock
  4. Guides post-unlock device setup
"""

import os
import platform
import re
import shutil
import socket
import concurrent.futures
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
DNSBLOCK_URL = "https://github.com/alexscotti/dnsblock"
# Fire OS updates come from these. The same list is in docs/install.md.
UPDATE_SERVERS = (
    "softwareupdates.amazon.com",
    "updates.amazon.com",
    "amzdigitaldownloads.edgesuite.net",
    "amzdigital-a.akamaihd.net",
    "d1s31zyz7dcc2d.cloudfront.net",
)
DL_CHUNK = 65536


# ---------------------------------------------------------------------------
# ADB
# ---------------------------------------------------------------------------

# The tool runs its own ADB server on this port, as a child process of the
# app, rather than sharing the usual one on 5037. A server that adb starts by
# itself detaches from the app, and on macOS a detached server is not covered
# by the app's Local Network permission: every "adb connect" then fails with
# "No route to host" although the Cube is reachable. A child process is
# covered. The private port also leaves any other ADB server alone.
ADB_SERVER_PORT = 5038


class Adb:
    def __init__(self, exe_path):
        self.exe = exe_path
        # The network serial of the Cube we are talking to. Every shell/push/
        # getprop is pinned to it with "-s", so another ADB device (a phone on
        # USB, or another network target) can never be picked by mistake.
        self.serial = None
        # adb's own words from the last failed connect, for the error label.
        self.last_error = ""
        self.env = dict(os.environ, ANDROID_ADB_SERVER_PORT=str(ADB_SERVER_PORT))
        self.server = None
        self._start_server()

    def _start_server(self):
        # A leftover server on our port (from an earlier run of this tool)
        # would be detached; replace it with one that is our child.
        self._run(["kill-server"], timeout=10)
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NO_WINDOW
        self.server = subprocess.Popen(
            [self.exe, "-L", f"tcp:localhost:{ADB_SERVER_PORT}",
             "server", "nodaemon"],
            env=self.env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=flags)
        # Wait until it answers, so the first command does not race it into
        # starting a second, detached server.
        for _ in range(50):
            try:
                with socket.create_connection(
                        ("127.0.0.1", ADB_SERVER_PORT), timeout=0.2):
                    return
            except OSError:
                if self.server.poll() is not None:
                    raise RuntimeError("the ADB server did not start")
                time.sleep(0.1)
        raise RuntimeError("the ADB server did not start")

    def stop(self):
        if self.server and self.server.poll() is None:
            self.server.terminate()
            try:
                self.server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.server.kill()

    def _run(self, args, timeout=30):
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NO_WINDOW
        return subprocess.run([self.exe] + args, env=self.env,
                              capture_output=True, text=True, timeout=timeout,
                              creationflags=flags)

    def _targeted(self, args, timeout):
        pre = ["-s", self.serial] if self.serial else []
        return self._run(pre + args, timeout=timeout)

    def connect(self, ip):
        self.serial = f"{ip}:{ADB_PORT}"
        r = self._run(["connect", self.serial], timeout=15)
        out = (r.stdout + r.stderr).strip()
        ok = ("connected to" in out.lower()
              and "failed" not in out.lower())
        self.last_error = "" if ok else out
        return ok

    def disconnect(self):
        # Only drop our own connection, never every network ADB device.
        if self.serial:
            self._run(["disconnect", self.serial])

    def shell(self, cmd, timeout=120):
        r = self._targeted(["shell", cmd], timeout)
        return r.returncode, r.stdout.strip()

    def shell_stdin(self, cmd, stdin_text, timeout=600):
        # Run `adb shell <cmd>` and feed stdin_text to the remote process's
        # stdin. gazl_ghostlock gives root by exec'ing an INTERACTIVE root
        # shell that reads its commands from stdin; the only way to run
        # anything as root is to pipe those commands in here. Running them as
        # later ";" commands puts them in the original, non-root shell.
        flags = 0
        if sys.platform == "win32":
            flags = subprocess.CREATE_NO_WINDOW
        pre = ["-s", self.serial] if self.serial else []
        r = subprocess.run([self.exe] + pre + ["shell", cmd],
                           input=stdin_text, env=self.env,
                           capture_output=True, text=True, timeout=timeout,
                           creationflags=flags)
        return r.returncode, (r.stdout + r.stderr).strip()

    def push(self, local, remote, timeout=300):
        r = self._targeted(["push", local, remote], timeout)
        return r.returncode == 0

    def getprop(self, prop):
        _, out = self.shell(f"getprop {prop}")
        return out


def local_ipv4():
    """This computer's LAN address: the source address the OS would use to
    reach the internet. Connecting a UDP socket sends nothing."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("192.0.2.1", 9))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def find_adb_hosts(timeout=0.4):
    """Addresses on this computer's /24 that accept a TCP connection on the
    ADB port: a Fire TV with ADB debugging on. Only opens and closes a TCP
    connection, so nothing is asked of any device."""
    me = local_ipv4()
    if not me or me.startswith("127."):
        return []
    prefix = me.rsplit(".", 1)[0]

    def probe(n):
        ip = f"{prefix}.{n}"
        if ip == me:
            return None
        try:
            with socket.create_connection((ip, ADB_PORT), timeout=timeout):
                return ip
        except OSError:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as pool:
        hits = [ip for ip in pool.map(probe, range(1, 255)) if ip]
    return hits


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
        if STEPS[idx] == "Connect" and not self.cube_ip.get().strip():
            self._do_find()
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
            "1.  Walks you through setting up the Cube and turning on ADB\n"
            "2.  Connects to the Cube and checks the firmware version\n"
            "3.  Unlocks the bootloader\n"
            "4.  Walks you through the post-unlock device setup"
        ), wraplength=650, justify="left").pack(anchor="w", pady=(0, 10))

        req = ttk.LabelFrame(p, text="Before you start")
        req.pack(fill="x", pady=(0, 6))
        for line in [
            "  Fire TV Cube 3rd gen (2022 model)",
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
            "  (Download the attachment at the bottom of the first post)"
        ), wraplength=630, justify="left").pack(anchor="w", padx=12, pady=(0, 4))

        # The adb program on this computer: found or downloaded at start-up,
        # no button needed.
        self.lbl_adb = ttk.Label(p, text="")
        self.lbl_adb.pack(anchor="w", pady=(8, 0))
        self.root.after(100, self._check_adb)

    @staticmethod
    def _open_url(url):
        import webbrowser
        webbrowser.open(url)

    def _check_adb(self):
        path = find_adb()
        if path:
            try:
                self.adb = Adb(path)
            except Exception as e:
                self.lbl_adb.config(text=f"ADB failed: {e}", foreground="red")
                return
            self.lbl_adb.config(text=f"ADB: {path}", foreground="green")
        else:
            self._download_adb()

    def _download_adb(self):
        self.lbl_adb.config(
            text="Downloading ADB (Google's Android platform-tools, 8 MB)...",
            foreground="black")
        self.root.update()
        def do():
            try:
                path = download_platform_tools(tools_dir())
                self.adb = Adb(path)
                self.root.after(0, lambda: self.lbl_adb.config(
                    text=f"ADB: {path}", foreground="green"))
            except Exception as e:
                # Bind the message now; `e` is gone by the time the lambda runs.
                msg = str(e)
                self.root.after(0, lambda: self.lbl_adb.config(
                    text=f"Could not download ADB: {msg}. Check the "
                         "internet connection and restart this tool.",
                    foreground="red"))
        threading.Thread(target=do, daemon=True).start()

    # ---- Page 2: Prepare the Cube ----

    def _page_prepare(self, p):
        ttk.Label(p, text="Set up the Cube",
                  font=("Helvetica", 14, "bold")).pack(anchor="w", pady=(6, 6))

        steps = [
            ("1.  Keep Fire OS from updating",
             f"The unlock works only on firmware PS{MAX_FIRMWARE_BUILD} or "
             "earlier, and a Cube that is online can update past it. Before "
             "you connect the Cube to a network, block these names in your "
             "router or DNS server:\n"
             + ", ".join(UPDATE_SERVERS) + "\n"
             "Or use dnsblock, an optional Raspberry Pi 3B+ or 4 Wi-Fi hotspot that "
             f"already blocks them: {DNSBLOCK_URL}\n"
             "With dnsblock, leave the Cube's Ethernet unplugged, and join "
             "the Cube and this computer to its hotspot."),

            ("2.  Set up Fire OS",
             "Go through Fire OS setup and sign in with your Amazon account. "
             "If it stops at \"Checking for updates\", hold Back and Menu "
             "together for 5 seconds (VoiceView starts), then press Back."),

            ("3.  Turn on ADB",
             "Settings > My Fire TV > About: select \"Fire TV Cube\" 7 "
             "times.\n"
             "Settings > My Fire TV > Developer Options > ADB Debugging: On."),

            ("4.  Leave the Cube on",
             "Keep it connected to the same network as this computer and "
             "click Next. The next page finds it."),
        ]

        for title, body in steps:
            f = ttk.LabelFrame(p, text=title)
            f.pack(fill="x", pady=(0, 4))
            ttk.Label(f, text=body, wraplength=620,
                      justify="left").pack(padx=12, pady=4)

    # ---- Page 3: Connect ----

    def _page_connect(self, p):
        ttk.Label(p, text=(
            "The tool looks for the Cube on your network. If it is not found, "
            "type its address (Settings > My Fire TV > About > Network)."
        ), wraplength=650, justify="left").pack(anchor="w", pady=(8, 12))

        row = ttk.Frame(p)
        row.pack(fill="x", pady=(0, 4))
        ttk.Label(row, text="Cube address:").pack(side="left")
        self.cmb_ip = ttk.Combobox(row, textvariable=self.cube_ip, width=18)
        self.cmb_ip.pack(side="left", padx=(8, 8))
        self.btn_find = ttk.Button(row, text="Find Cube",
                                   command=self._do_find)
        self.btn_find.pack(side="left", padx=(0, 8))
        ttk.Button(row, text="Connect",
                   command=self._do_connect).pack(side="left")
        self.lbl_find = ttk.Label(p, text="")
        self.lbl_find.pack(anchor="w", pady=(4, 0))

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

    def _do_find(self):
        self.btn_find.config(state="disabled")
        self.lbl_find.config(text="Looking for the Cube on your network...",
                             foreground="black")

        def do():
            try:
                hits = find_adb_hosts()
            except Exception as e:
                hits, err = [], str(e)
            else:
                err = None

            def update():
                self.btn_find.config(state="normal")
                self.cmb_ip["values"] = hits
                if err:
                    self.lbl_find.config(text=f"Search failed: {err}",
                                         foreground="red")
                elif not hits:
                    self.lbl_find.config(
                        text="No Cube found. Check that ADB Debugging is on "
                             "and the Cube is on this network, or type its "
                             "address.", foreground="red")
                elif len(hits) == 1:
                    self.cube_ip.set(hits[0])
                    self.lbl_find.config(
                        text=f"Found {hits[0]}. Connecting...",
                        foreground="green")
                    self._do_connect()
                else:
                    self.cube_ip.set(hits[0])
                    self.lbl_find.config(
                        text=f"Found {len(hits)} devices with ADB on. Pick "
                             "the Cube from the list, then click Connect.",
                        foreground="#b05a00")
            self.root.after(0, update)

        threading.Thread(target=do, daemon=True).start()

    def _do_connect(self):
        ip = self.cube_ip.get().strip()
        if not ip:
            self.lbl_conn.config(text="Enter the IP address.", foreground="red")
            return
        if not self.adb:
            self.lbl_conn.config(
                text="ADB is not ready yet (see the first page).",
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
                    why = self.adb.last_error
                    self.root.after(0, lambda: self.lbl_conn.config(
                        text="Could not connect. Check the address and that "
                             "ADB Debugging is on, and approve the prompt on "
                             f"the TV.\nADB said: {why}",
                        foreground="red"))
                    return
                time.sleep(2)
                model = self.adb.getprop("ro.product.model")
                device = self.adb.getprop("ro.build.product")
                # The PSxxxx build id can live in any of several props
                # depending on the Fire OS version; search them all.
                build = (self.adb.getprop("ro.build.display.id")
                         or self.adb.getprop("ro.build.version.incremental"))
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
            "Select the gazelle_unlock_v1.5 file you downloaded (.tar.gz, "
            "or .tar if your browser unpacked it)."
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
            # Single-part extensions only: Tk's macOS dialog aborts the
            # whole app (NSInvalidArgumentException) on "*.tar.gz". Safari
            # unpacks the download to a plain .tar, so accept that too.
            filetypes=[("Unlock package (.tar.gz or .tar)",
                        "*.gz *.tgz *.tar"),
                       ("All files", "*")])
        if path:
            self.unlock_path.set(path)

    @staticmethod
    def _validate_package(path):
        try:
            # "r:*": the XDA .tar.gz, or the plain .tar Safari leaves.
            with tarfile.open(path, "r:*") as tf:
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
                # Pushed under a fixed name; plain or gzipped is decided by
                # the file's own first bytes, not its name.
                with open(pkg, "rb") as f:
                    gz = f.read(2) == b"\x1f\x8b"
                remote = "/data/local/tmp/gazelle_unlock.tar"
                if not self.adb.push(pkg, remote, timeout=120):
                    self._log(log, "ERROR: push failed.")
                    return
                self._log(log, "Push complete.")

                # Extract to /
                phase = "extracting the package"
                self._log(log, "Extracting...")
                rc, out = self.adb.shell(
                    f"tar -x{'z' if gz else ''}vf {remote} -C /",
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

                # Temp root + unlock. gazl_ghostlock does NOT elevate the
                # current shell; it exec's an interactive root shell that reads
                # its commands from stdin. So the unlock must be piped into
                # ghostlock's stdin (see shell_stdin). Verified on a gazelle
                # Cube (PS7718.5826): piping "id" returns uid=0.
                phase = "running gazl_ghostlock and gazl_unlock.sh"
                self._log(log,
                    "\nGaining temporary root and running the unlock...")
                self._log(log,
                    "Do not unplug the Cube. This may take several minutes.")
                # gazl_ghostlock opens an interactive root shell on its own
                # stdin and evaluates each line it reads. Feed FLAT, one-command
                # lines only -- a multi-line "if/then/fi" is mis-parsed by this
                # shell and the body (the unlock) never runs even though root
                # was gained. The marker line proves root; the script's own
                # output tells us whether it actually flashed.
                root_payload = (
                    "echo __ROOT_UID__=$(id -u)\n"
                    "sh /data/local/tmp/gazl_unlock.sh\n"
                    "echo __UNLOCK_RC__=$?\n"
                    "exit\n")
                rc, out = self.adb.shell_stdin(
                    "/data/local/tmp/gazl_ghostlock", root_payload,
                    timeout=600)
                self._log(log, out or "(no output)")

                if "__ROOT_UID__=0" not in out:
                    self._log(log, (
                        "\nERROR: gazl_ghostlock did not give root, so the "
                        "unlock did NOT run. gazl_ghostlock only works once "
                        "per boot -- reboot the Cube (unplug its power, plug "
                        "back in, wait for the home screen) and try the unlock "
                        "once more."))
                    return

                # Root was gained. Judge the UNLOCK by gazl_unlock.sh's own
                # output, not by root: the script self-exits with "Error: ..."
                # on any failed check, and ends with "Rebooting to TWRP" then
                # reboots (which drops this connection) on success.
                if "Rebooting to TWRP" in out or "__UNLOCK_RC__=0" in out:
                    self.unlock_ran = True
                    self._log(log, (
                        "\n========================================\n"
                        " UNLOCK COMPLETE. This tool is done with the Cube.\n"
                        "========================================\n\n"
                        "The Cube is now rebooting itself, to TWRP (a "
                        "recovery screen with large buttons) and then into "
                        "Fire OS's first-time setup. SymphonyVP does not need "
                        "that setup finished, but keep the remote working: if "
                        "the Cube does not start from the stick, you need it "
                        "to get back into Fire OS. If the setup's remote search never finds the remote, hold Left + Menu + Back together for 12 seconds, wait a minute, then hold Home for 10 seconds next to the Cube.\n\n"
                        "Click Next for the last step: writing the SymphonyVP "
                        "USB stick."))
                else:
                    # Root worked but the script bailed on a check. Surface its
                    # own Error line so the cause is visible.
                    err = ""
                    for line in out.splitlines():
                        if "Error:" in line or "in use" in line:
                            err = line.strip()
                    self._log(log, (
                        "\nERROR: got root, but the unlock script did not "
                        "finish." + (f"\n{err}" if err else "") +
                        "\n\nReboot the Cube (unplug its power, wait for the "
                        "home screen) and try the unlock once more. If it keeps "
                        "stopping at the same step, send this log."))

            except subprocess.TimeoutExpired:
                # Only the final step rebooting the Cube is an expected
                # timeout; earlier phases are real failures.
                if phase.startswith("running gazl_ghostlock"):
                    # A timeout is not proof: the script never reported
                    # success. Only TWRP on the TV shows the unlock finished.
                    self.unlock_ran = None
                    self._log(log,
                        "\nThe Cube stopped answering without the unlock "
                        "reporting success. Look at the TV: if TWRP (a "
                        "recovery screen with large buttons) appeared, the "
                        "unlock finished. If it did not, the unlock did NOT "
                        "run: get through Fire OS's setup, turn ADB on again "
                        "and run the unlock once more. If the setup's remote search never finds the remote, hold Left + Menu + Back together for 12 seconds, wait a minute, then hold Home for 10 seconds next to the Cube.")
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

    # ---- Final page: Done ----

    def _page_done(self, p):
        self.lbl_done_title = ttk.Label(p, text="Setup complete!",
                  font=("Helvetica", 14, "bold"))
        self.lbl_done_title.pack(anchor="w", pady=(16, 10))

        self.lbl_done_status = ttk.Label(p, text="", wraplength=650,
                                         justify="left")
        self.lbl_done_status.pack(anchor="w", pady=(0, 8))

        ttk.Label(p, text=(
            "An unlocked Cube boots from a USB stick whenever one is "
            "plugged in, and starts Fire OS only when none is. SymphonyVP "
            "does not need Fire OS's setup on the TV finished, but keep the "
            "remote working: if the Cube starts Fire OS with the stick in, "
            "you need it to turn ADB on again. If the remote search never "
            "finds the remote, hold Left + Menu + Back together for 12 "
            "seconds, wait a minute, then hold Home for 10 seconds next to "
            "the Cube.\n\n"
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
                text="The unlock ran on the Cube and the bootloader is "
                     "unlocked.",
                foreground="green")
        elif self.unlock_ran is None:
            self.lbl_done_title.config(text="Unlock not confirmed")
            self.lbl_done_status.config(
                text="The Cube stopped answering before the unlock reported "
                     "success. If TWRP appeared on the TV, it finished; if "
                     "not, run the unlock again.",
                foreground="#b05a00")
        else:
            self.lbl_done_title.config(text="Unlock not confirmed")
            self.lbl_done_status.config(
                text="This tool did not run the unlock on the Cube. If you "
                     "did not complete the Unlock Bootloader step, go back "
                     "and run it before writing the USB stick.",
                foreground="#b05a00")

    def run(self):
        try:
            self.root.mainloop()
        finally:
            if self.adb:
                self.adb.stop()


def selftest(ip, out_path):
    """VPSETUP_SELFTEST=<cube ip>: connect the way the app does, write the
    result to VPSETUP_SELFTEST_OUT and quit. For checking the packaged app
    (launched with `open --env`) without clicking through it."""
    lines = []
    adb = None
    try:
        path = find_adb()
        lines.append(f"adb: {path}")
        adb = Adb(path)
        ok = adb.connect(ip)
        lines.append(f"connect: {ok} {adb.last_error}")
        if ok:
            time.sleep(2)
            lines.append("device: " + adb.getprop("ro.build.product"))
            lines.append("build: " + adb.getprop("ro.build.version.incremental"))
            adb.disconnect()
    except Exception as e:
        lines.append(f"error: {e}")
    finally:
        if adb:
            adb.stop()
        with open(out_path, "w") as f:
            f.write("\n".join(lines) + "\n")


def main():
    ip = os.environ.get("VPSETUP_SELFTEST")
    if ip:
        selftest(ip, os.environ.get("VPSETUP_SELFTEST_OUT",
                                    os.path.expanduser("~/vpsetup_selftest.txt")))
        return
    SetupApp().run()


if __name__ == "__main__":
    main()
