# Installing SymphonyVP

This guide takes a Fire TV Cube from the box to a tone-mapped picture on your
display.

SymphonyVP runs from a USB stick. It does not change Fire OS: take the stick
out and the Cube starts Fire OS as before.

## 1. What you need

- **A Fire TV Cube, 3rd generation** (2022, model "gazelle"). Other Fire TV
  devices and earlier Cubes do not work.
- **A USB stick of 8 GB or more.** Everything on it is erased.
- **Wired Ethernet** to the same network as the phone or computer you will
  set it up from. The box does not use Wi-Fi.
- **A computer** to write the stick (Windows, macOS or Linux).
- **Your source and display**: a disc or media player, and a TV or projector.
  Two HDMI cables: source to the Cube, Cube to the display (or to your AV
  receiver).
- **Optional: a Raspberry Pi 3B+ or 4 with an SD card**, to run
  [dnsblock](https://github.com/alexscotti/dnsblock). It is a simple way to
  keep Fire OS from updating before the unlock. You do not need it if you can
  block DNS lookups on your own network (section 2).

## 2. Unlock the Cube's bootloader (once)

A Cube as it comes from Amazon only starts Fire OS. Its bootloader has to be
unlocked once so it can start from a USB stick. Follow the unlock in
Pro-me3us's XDA thread,
[[UNLOCK/MAGISK/TWRP] FireTV 3rd gen Cube (gazelle)](https://xdaforums.com/t/unlock-magisk-twrp-firetv-3nd-gen-cube-gazelle-ps7718.4800530/),
to the end of its instructions. SymphonyVP needs nothing else from that
thread.

SymphonyVP comes with a small guided tool,
[SymphonyVP Setup](../tools/vpsetup/README.md), that walks you through this
unlock on Windows, macOS or Linux: it finds or downloads ADB, checks the
Cube's model and firmware, and runs the unlock for you. Download
`SymphonyVPSetup-windows.exe` or `SymphonyVPSetup-macos.zip` from the
[latest release](https://github.com/alexscotti/symphonyvp/releases/latest).
The tool is not code-signed, so Windows and macOS warn the first time you open
it; the [tool's page](../tools/vpsetup/README.md) says how to open it anyway.
You still need the `gazelle_unlock_v1.5.tar.gz` file from the
[XDA thread](https://xdaforums.com/t/unlock-magisk-twrp-firetv-3nd-gen-cube-gazelle-ps7718.4800530/)
(the attachment at the bottom of its first post).
If you would rather do the unlock by hand, follow the thread's instructions
directly; the tool is only a convenience.

### Keep Fire OS from updating first

The unlock works only on firmware **PS7718 or earlier**, and a Cube that is
online can update itself past that. Do not let it update before the unlock.

To stop the updates, block DNS lookups of Amazon's update servers. Do this
before you connect the Cube to any network. These are the names to block:

    softwareupdates.amazon.com
    updates.amazon.com
    amzdigitaldownloads.edgesuite.net
    amzdigital-a.akamaihd.net
    d1s31zyz7dcc2d.cloudfront.net

There are two ways to do it. You only need one.

**On your own network.** If your router or a DNS server such as Pi-hole or
AdGuard Home can block names, add the five names there and make sure the Cube
uses that DNS server. Then connect the Cube to your network as normal, by
Ethernet or Wi-Fi.

**With dnsblock.** [dnsblock](https://github.com/alexscotti/dnsblock) is an
optional utility that makes this simpler if you cannot, or would rather not,
change your own network. It is an SD card image that turns a Raspberry Pi into
a Wi-Fi hotspot with these names already blocked. It has been tested on a
Raspberry Pi 3B+ and a Raspberry Pi 4. Use version 1.1 or later: 1.0 can be very
slow where Wi-Fi channel 6 is crowded.

1. Set up dnsblock as its page describes.
2. Leave the Cube's Ethernet unplugged. When Fire OS asks for a network, choose
   the dnsblock hotspot (**DNSBLOCK**, unless you renamed it) and no other
   Wi-Fi.
3. Connect the computer you run the unlock from to the same hotspot. From your
   home network it cannot reach the Cube.

The block is only needed until the unlock is done: the unlock itself stops
Fire OS updates. SymphonyVP then uses wired Ethernet to your normal network.

### Set up Fire OS and run the unlock

Set the Cube up in Fire OS and sign in with your Amazon account. If the setup
stops at "Checking for updates", see the end of this section. Then turn on
ADB: open Settings > My Fire TV > About, select "Fire TV Cube" seven times,
then turn on Developer Options > ADB Debugging. The tool checks the Cube's
firmware before unlocking. The unlock resets the Cube to its factory settings.

Watch the TV while the unlock runs. When it succeeds, the Cube restarts into
**TWRP** (a recovery screen with large buttons) and then into Fire OS's
first-time setup. If TWRP never appears, the unlock did not finish: see
"If something goes wrong" below.

After the unlock, the Cube looks for a USB stick every time it is switched
on, and starts Fire OS when there is none. You do not need to finish Fire OS's
first-time setup to use SymphonyVP. Do keep the remote working, though: if
SymphonyVP does not start, you need the remote to get through that setup and
turn ADB on again. If the setup's "Searching for remote" screen does not find
the remote when you hold Home for 10 seconds, the remote is still paired from
before the unlock: hold **Left, Menu and Back** together for 12 seconds, wait
a minute, then hold **Home** for 10 seconds again, close to the Cube.

The unlock blocks Fire OS updates, so the setup cannot get past its update
step on its own: it stops at "Checking for updates" or shows "Unable to update
your Fire TV Cube". To get past it, once "Checking for updates" is on the
screen, hold **Back and Menu** together for 5 seconds. VoiceView (the screen
reader) starts. Press **Back** to turn VoiceView off, and the setup goes on to
signing in to your Amazon account. If "Unable to update your Fire TV Cube" is
already showing, unplug the Cube's power and plug it back in (with no USB
stick), go through the setup to "Checking for updates" again, and do this
there.

## 3. Write the USB stick

1. Download `symphonyvp-cube-<version>-usb.img.gz` and its `.sha256` file
   from the release page. Optionally check the download against the
   `.sha256` file.
2. Write the `.img.gz` file to the stick with **balenaEtcher** (it reads the
   `.gz` directly; leave validation on). Do not unzip it first, and do not
   copy the file onto the stick: Etcher writes it as a disk image.
3. When Etcher finishes, eject the stick.

## 4. Connect and start

1. Plug the stick into the **Cube's own USB port**. Do not use a USB hub and
   do not plug in a second USB stick or drive: the Cube starts from the first
   USB device it finds, and with another one in the way it starts Fire OS.
2. Connect **Ethernet**.
3. Connect your **source to the Cube's HDMI IN** and the Cube's **HDMI OUT to
   your display** (or to your AV receiver's input).
4. Plug in the Cube's power. The Cube's logo appears first. About two minutes
   later the box is ready and passes your source's picture on.

## 5. Open the web page

On a phone or computer on the same network, open:

    http://symphony-vp-0.local/

If the name does not open (some Windows and Android versions do not look up
`.local` names), find the box's address in your router's list of connected
devices and open `http://<that address>/`.

Every setting is on this page, and every change reaches the picture at once.
The [user guide](user-guide.md) describes each page.

## 6. First setup

Work through these once, in this order.

1. **Input EDID** (Setup > Input EDID). This decides what your source sends.
   The default, Follow Display, tells the source exactly what your display
   accepts. If your display or projector takes HDR, keep it. If it takes only
   SDR, choose **Built-in**, so the source still sends HDR for the box to tone
   map. Whichever you choose, the box offers Dolby Vision (standard and low
   latency) to the source by default (**Dolby Vision**, below it), whether
   or not your display takes Dolby Vision.
2. **Your display** (Tune):
   - **Display Peak**: how bright your display is with full white, in nits.
     With a meter, measure it on the Display page (a white window, 10 % of
     the screen, level 100) and enter the reading. Without one, start from
     your display's specification (projectors are often 48 to 150 nits, TVs
     200 and more) and adjust by eye.
   - **Display Gamma**: what your display is set to (2.2 for most TVs, 2.4
     or BT.1886 for a display calibrated for a dark room).
3. **The Cube's remote**: it works by infrared at once; pair it for
   Bluetooth (next section).
4. **Look-ahead** (Setup > Processing). 150 ms by default. The box
   sees scene changes before it shows them, which keeps bright scenes from
   pumping, but it delays the picture. Set in Time (50 to 300 ms), the delay
   is about the same at every frame rate; set in Frames (up to 24), it looks
   further ahead (24 frames is 1 s at 24 fps) and the delay depends on the
   frame rate. The Dashboard shows the picture's whole delay as the box
   measures it (the look-ahead plus the box's own 3 to 4 frames). With Audio on (the default) the box holds
   the sound back by the same delay and nothing else needs setting; if your
   sound does not go through the box, set your AV receiver's audio delay
   (lip sync) to the delay the Dashboard shows.
5. **Back up your settings** (Setup > Settings backup > Download settings) once you
   are happy with them.

Play an HDR film and compare: **Compare** on the Dashboard (or Play/Pause on
the remote) shows the picture without SymphonyVP for 30 seconds.

## 7. The Cube's remote

The Cube's remote reaches the box in two ways:

- **Infrared**, with no setup: point the remote at the Cube. Every key
  SymphonyVP uses works this way: Menu, the direction keys, OK, Back and
  Play/Pause.
- **Bluetooth**, once paired: from anywhere in the room. Its pairing with
  Fire OS does not carry over, so pair it with SymphonyVP once:

1. Point the remote at the Cube and press **Menu**. A small menu opens over
   the picture.
2. Go down to **Pair remote** and press **OK**. The box looks for the remote
   for 60 seconds and shows on screen what to do.
3. Hold the remote's **Home** button for 10 seconds, close to the Cube. The
   screen shows "Remote paired." Press **Back** to close it.

You can also start the search from the web page: **Setup > Remote > Find
remote**, then hold Home for 10 seconds. A remote that is not an Amazon one
is listed there under the remotes found: press **Pair** beside it.

Pairing is kept across restarts and updates. Pair remote leaves the menu's
first page once a remote is paired (Setup in the menu still has it);
the web page's **Setup > Remote > Forget** removes one.

In the menu, Up/Down pick a row, Left/Right change a setting, OK opens a page
and Back goes back, then closes the menu.
**Play/Pause** starts a 30-second Compare.

If the remote does not pair, choose Pair remote (or Find remote) again and
hold Home for the full 10 seconds.

## If something goes wrong

| What you see | What to do |
|---|---|
| Fire OS starts instead of SymphonyVP | Either the Cube did not find the stick or the unlock did not take. Plug the stick straight into the Cube's USB port with nothing else plugged in, and unplug the Cube's power and plug it back in. If it still starts Fire OS, write the stick again. If that does not help, the unlock did not take: get through Fire OS's setup (pair the remote as in section 2, resetting it first if it is not found), turn ADB on again and run the unlock again, watching for TWRP on the TV. |
| The setup tool says the Cube's firmware is too new | Fire OS has updated past PS7718, the last version the unlock works on. |
| The setup tool does not find the Cube | The computer has to be on the same network as the Cube. With dnsblock, that is the dnsblock hotspot, not your home network. Check that ADB Debugging is on. |
| Fire OS's setup stops at "Checking for updates" or "Unable to update your Fire TV Cube" | The unlock blocks updates, and so does blocking the update servers. At "Checking for updates", hold Back and Menu together for 5 seconds (VoiceView starts), then press Back: the setup goes on to sign-in. See section 2. |
| Fire OS's "Searching for remote" screen never finds the remote | The remote is still paired from before the unlock. Hold Left, Menu and Back together for 12 seconds, wait a minute, then hold Home for 10 seconds close to the Cube. Try fresh batteries if it still is not found. |
| The Cube's logo keeps coming back, or the screen stays black after it | Switch off, write the stick again with Etcher (validation on), and start again. |
| The remote does nothing, by infrared or Bluetooth | It still counts itself paired with a box that no longer has it. Reset it: hold Left, Menu and Back together for 12 seconds. It then works by infrared, and you can pair it again. |
| The web page does not open | Check the Ethernet cable and that your phone or computer is on the same network. Try the address from your router instead of the name. Wait two full minutes after power-on. |
| No picture from the source | Make sure the source is on and playing. The Dashboard shows whether the box sees a signal on its input. On Setup > Input EDID, try Built-in. |
| The picture is there but looks wrong | Check Display Peak and Display Gamma. Compare shows the picture without SymphonyVP. |
| The sound is ahead of the picture | Look-ahead delays the picture: set your AV receiver's audio delay to the time the Dashboard shows, or turn Look-ahead off. |

To return the Cube to Fire OS, switch it off and take out the stick. To
update SymphonyVP later, see "Updates and reverting" in the
[user guide](user-guide.md): updates are installed from the web page, without
writing the stick again.
