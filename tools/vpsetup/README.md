# SymphonyVP Setup

A small guided (Tkinter) tool that prepares a **Fire TV Cube, 3rd generation
(gazelle)** for booting from a SymphonyVP USB stick. It walks through the
Pro-me3us bootloader unlock from the XDA thread so you do not have to run the
ADB steps by hand:

1. Setting up the Cube in Fire OS, without letting it update past the last
   firmware the unlock works on, and turning on ADB. The
   [install guide](../../docs/install.md#keep-fire-os-from-updating-first)
   lists the names to block on your own network, or you can use the optional
   [dnsblock](https://github.com/alexscotti/dnsblock).
2. Finding or downloading ADB (Android platform-tools).
3. Connecting to the Cube over the network and checking its model and
   firmware version.
4. Pushing and running the unlock package (`gazl_ghostlock` + `gazl_unlock.sh`).
5. Guiding the post-unlock Fire OS device setup.

The unlock itself is Pro-me3us's work, not ours. You still need to download
`gazelle_unlock_v1.5.tar.gz` yourself from the attachment at the bottom of the
first post of the XDA thread:
<https://xdaforums.com/t/unlock-magisk-twrp-firetv-3nd-gen-cube-gazelle-ps7718.4800530/>

## Running it

The easiest way is to download a prebuilt binary from the SymphonyVP
[releases page](https://github.com/alexscotti/symphonyvp/releases):
`SymphonyVPSetup-windows.exe` or `SymphonyVPSetup-macos.zip`. These are built
automatically for each release.

The binaries are not code-signed, so the operating system shows a warning the
first time you open one:

- **Windows:** SmartScreen says "Windows protected your PC". Click "More
  info", then "Run anyway".
- **macOS:** Gatekeeper says "Apple could not verify SymphonyVPSetup is
  free of malware". Click "Done" (not "Move to Trash"). Open System Settings >
  Privacy & Security, scroll to the bottom, and next to "SymphonyVPSetup was
  blocked" click "Open Anyway". Enter your password, then click "Open Anyway"
  again when the app starts. This is needed only the first time.

Or run from source (needs Python 3 with Tkinter, which ships with the standard
python.org and most system Python builds):

    python3 vpsetup.py

## Building a standalone app

Install PyInstaller (`pip install pyinstaller`), then:

- Windows: run `build.bat` (produces `dist\SymphonyVP Setup.exe`)
- macOS / Linux: run `./build.sh` (produces `dist/SymphonyVP Setup`)

## Notes

- The unlock works only up to a certain Fire OS version (the XDA thread's
  title gives the maximum build). The tool checks this and refuses to run on a
  device that is not a gazelle Cube or whose firmware is too new.
- The unlock factory-resets the Cube. OTA updates are disabled by the unlock.
- It does not change anything on the Cube's internal storage beyond the
  unlock: remove the USB stick and the Cube starts Fire OS as before.
