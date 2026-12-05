# The Cube's bootloader: what it does every boot (measured 2026-12-04)

The unlock's U-Boot 2019.01 (its default environment is in the `logo`
partition) runs, on every boot, `preboot`:

    ... run trigger_menu; run irremote_update; run switch_bootmode; run uboot_cmd2;
    run usb_boot; run uboot_cmd3;

`usb_boot` = `usb start 0; ... run recovery_from_udisk`, and
`recovery_from_udisk` = `if fatload usb 0 ${loadaddr} aml_autoscript; then autoscr ...`.

So `aml_autoscript` is loaded from **usb 0 only**, on every boot, before
anything of ours. Ours (`aml_autoscript.txt`) starts with `defenv`, sets a few
variables, `saveenv`s, and boots `cfgload` (again from usb 0:1).

Consequences:

- With a second USB stick on a hub, the boot stick must be `usb 0`, or the box
  starts Fire OS.
- Never `saveenv` from `cfgload` (or anything that has not run `defenv` first):
  the live environment holds values `preboot` set during that boot, and saving
  them sent every later boot to Fire OS (the `vpenv` attempt, 2026-12-04).
  Recovered by booting once with only the boot stick: `aml_autoscript`'s
  `defenv` + `saveenv` resets it.
- The saved environment is not stored as plain text anywhere readable from
  Fire OS (boot0/1, the first 160 MB, every named partition but data, the
  gaps between partitions): where it lives is unknown.
- `get_rebootmode` sets `reboot_mode`: measured `normal` after a reboot,
  `kernel_panic` after a panic (our kernel's panic notifier, then panic=5),
  `cold_boot` after power is cut and restored (twice).
  `cfgload` passes it to Linux as `vp_reboot_mode`.

Searching every USB disk: `aml_autoscript`'s `cfgloadusb` tries usb 0 to 5
for `cfgload` (and `cfgload_env` loads from the device found). `preboot` itself
is left alone; a second stick that should not stop the boot needs its own
copy of `aml_autoscript` in its root, so whichever stick is usb 0 runs it.
`vp_as` (2 = the searching script) and `vp_dev` (the boot stick's device) are
on the kernel command line. Measured 2026-12-04: only the boot stick:
vp_dev=usb0 (two boots); two sticks, one order: usb0; the other order (the
second stick, with a copy of `aml_autoscript`, is usb 0): vp_dev=usb1,
booted. The bootloader's usb numbering is not Linux's.

## Trial boots

`cfgload` reads `trial.ini` (`vptrial`, `vpprevious`, `vpversion`; vpupdate
writes it when it installs a slot). When the slot about to start is on trial
and `reboot_mode` is not `normal` (a panic, a power cut, a watchdog reset),
it starts `vpprevious` instead and passes `vp_fellback=1`. The installer
restarts into a trial with a normal reboot. In Linux, `vpupdate.py sync`
(first thing at boot) settles a trial that is not the running slot: slot.ini
-> the running slot, trial.ini removed, the reason recorded, before any
restart. Measured 2026-12-04: no trial, normal: own slot; trial + normal:
trial slot, kept; trial + kernel panic: previous slot, trial settled, the
slot's own software put back, stays there.
