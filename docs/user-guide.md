# SymphonyVP user guide

SymphonyVP turns a Fire TV Cube (3rd generation) into an HDR video processor:
a player's HDMI output goes into the Cube, and the Cube sends a tone-mapped
picture on to your display. It is not a player and runs no apps.

This guide describes what works today. Anything not listed here is not built
yet.

## What you need

- A Fire TV Cube, 3rd generation, with its bootloader unlocked (see
  Pro-me3us's XDA thread
  [[UNLOCK/MAGISK/TWRP] FireTV 3rd gen Cube (gazelle)](https://xdaforums.com/t/unlock-magisk-twrp-firetv-3nd-gen-cube-gazelle-ps7718.4800530/), and
  [Installing SymphonyVP](install.md)).
  SymphonyVP does not change Fire OS; it boots from a USB stick.
- A USB stick of 8 GB or more.
- Wired Ethernet on the same network as the phone or computer you will use
  to set it up.
- An HDR10 source (a disc player or media player) and a display.

## Installing

See [Installing SymphonyVP](install.md): unlocking the Cube, writing the USB
stick, connecting it, and the first setup.

## The web page

Open `http://symphony-vp-0.local/` (or the Cube's IP address) in a browser
on the same network. Everything is set there; every change reaches the
picture at once.

- **Dashboard**: the input and output signal, the measured peak and average
  brightness, and two live charts: how bright the picture is right now (a
  histogram), and the tone curve in use. The table under the charts gives the
  curve as numbers.
- **Tune**: the active profile's settings (below). **Undo** takes back the
  last change (up to 20).
- **Profiles**: keep several sets of settings (for example "Film" and
  "Night"), copy, rename, reorder, delete, and choose which one is active.
- **Setup**: settings for your room and equipment, the same for every
  profile: processing (Look-ahead, Menu Timeout), the input EDID, the
  screen, scaling, 3D, projector light, the remote, and a settings backup
  you can download and restore.
- **Display**: test patterns for measuring your display, and the on-screen
  message areas.
- **Recorder**: records what the box measures, for bug reports and for
  trying settings on the same frames.
- **System**: the box's version, maintenance (logs, support bundle,
  restart, factory reset) and software updates.

## Settings

| Setting | What it does |
|---|---|
| Display Peak | How bright your display is with full white, in nits (20 to 4000). The tone curve maps the film's highlights into this. Projectors are often 48 to 150 nits; TVs 200 and more. |
| Display Black | Your display's black level, in nits. |
| Display Gamma | The gamma your display is set to: 2.2 (most TVs), 2.4 (a display calibrated for a dark room, often a projector) or BT.1886 (2.4 adjusted for the display's black level). The dashboard shows which one the output is made for. |
| Video Output Format | What the display is sent for every picture the box tone maps (all of them, unless Source Direct sends the source's format on). BT.2020 (the default): HDR video's colours as they are, in a signal labelled BT.2020, for a display with a BT.2020 SDR mode that maps them itself. DCI-P3: the box maps the colours into P3 and sends them in the same BT.2020 signal, for a display that takes BT.2020 but shows about P3, such as most projectors. BT.709: mapped into BT.709 and sent as BT.709, for a display with no BT.2020 SDR mode. HDR10: for a display in its HDR mode. The picture is still tone mapped to Display Peak, then sent as HDR10 (PQ, BT.2020), with Display Peak and Display Black named as the display it was made for: set Display Peak to what the display really reaches in that mode, and it has nothing left to tone map. Display Gamma does not apply. The display must accept HDR10. |
| Source Direct (experimental) | Which formats are sent on as they came in instead of tone mapped, for a display that does its own tone mapping (such as a Dolby Vision or HDR10+ television): None (the default), All, Dolby Vision, HDR10+, HDR10, or Dolby Vision and HDR10+. Everything else is tone mapped and sent as Video Output Format says. The sources are then offered what the display itself takes of those formats (see [Source Direct](#source-direct)). |
| SDR Input | What the display is sent for an SDR picture. As It Came (the default): ordinary SDR stays BT.709, so the display changes mode between SDR and HDR sources. Video Output Format: converted into the format chosen there (BT.2020, the DCI-P3 choice's BT.2020 signal, or HDR10), so the display stays in one mode. It is a conversion, not an enhancement: BT.709 colours keep their place in BT.2020 and greys their level, so on a display that shows both formats accurately the picture looks the same. Levels above white and below black are cut off. With BT.709 as the format there is nothing to convert. With either SDR Input setting and BT.2020 or DCI-P3 output, HDMI YCbCr SDR already marked BT.2020 non-constant luminance keeps its colours and BT.2020 label without a second conversion or P3 gamut mapping. Pictures Source Direct sends on (All) and Processing on Bypass are not converted. |
| SDR White | With SDR Input on Video Output Format and HDR10 out: how bright an SDR picture's white is, in nits (203, the reference level of ITU-R BT.2408, by default). Never more than Display Peak. |
| SDR Gamma | With the same: the gamma an SDR picture is shown with, 2.4 (the default, for a dark room) or 2.2 (brighter shadows, for a lit room, computers and games). The SDR formats keep the picture's own signal levels, so they need no such choice. |
| Colour Depth | Automatic (the default), 8, 10 or 12 bits a colour on the output. A depth the display or the mode cannot carry is not taken; the Dashboard shows what is sent. Changing it sets the output mode again, so the picture blinks. |
| Colour Format | Automatic (the default) sends full colour resolution (4:4:4), and 4:2:2 only where 4:4:4 at the Colour Depth does not fit the link (2160p at 50 or 60 Hz above 8 bits). 4:2:2 always sends YCbCr 4:2:2, which HDMI carries at 12 bits whatever Colour Depth says, for a display that handles it better. 3D is not affected. Changing it sets the output mode again, so the picture blinks. |
| Gamut Mapping | With DCI-P3 or BT.709: how colours outside the target are brought into it. Perceptual (the default) moves all colours a little so the saturated ones keep their differences; Soft clip and Relative leave colours inside alone and bring the ones outside to the edge with their hue; Saturation stretches to the edge; Desaturate and Darken go toward white or black; Clip cuts each channel off. These work through a table of 17 points an axis on the output signal: with DCI-P3 colours that fit are within 2 % of their value; with BT.709, where the table also re-encodes the signal, ordinary colours are within about 3 % and the most saturated ones further off. Matrix (BT.709 only) uses the chip's own conversion instead: exact for every colour inside BT.709, cut off outside. |
| Measure | Which part of the frame the brightness is measured in: the picture without black bars (found automatically; subtitles in the bars are never measured), the same without the subtitle band at the bottom of the picture, or the whole frame. |
| Curve | The tone mapping function, from libplacebo: Spline (default), BT.2390, BT.2446a, ST 2094-40, Reinhard, Hable, Clip. |
| HDR10+ Curve | Some HDR10+ films send a tone curve of their own for each scene. Film's Own: those scenes are mapped with it, adapted to your display's peak, in place of Curve; Scene Adaptation and Contrast do nothing there; scenes without one are mapped with Curve. HDR10+ Throughout (default): the same, and an HDR10+ scene that sends no curve gets one of the same form, made from the scene's peak and average (the ST 2094-40 curve), so the film keeps one kind of curve throughout. Both need the Look-ahead (see HDR10+ under Input EDID). As Curve: Curve for everything. |
| Dolby Vision Curve | For a standard Dolby Vision input (see Input EDID), in Dynamic mode. Dolby's Own (default): each shot is mapped with the curve Dolby's own mapping makes for your display from the shot's darkest, average and brightest levels, in place of Curve; Scene Adaptation, Contrast and the Curve Shape settings do nothing there. A film made with content mapping 4.0 is mapped from its shot figures with their 4.0 offsets, and the 2.9 trims it also carries. As Curve: Curve for everything. |
| Dolby Vision Highlights | With Dolby Vision Curve on Dolby's Own. As the Film Says (default): each shot's brightest level, as the film names it, is shown at Display Peak; parts of the picture brighter than that level (thin lines of light, fine sparkle) come out white. From the Picture: in a shot where a thousandth of the picture or more is brighter than the film's level, Display Peak is reached at the picture's own level, so those parts keep their detail; that shot is a little darker between its average and its brightest level, and its average does not move. The level is found in the shot's first frames, as far as the Look-ahead reaches, and kept for the whole shot, so nothing changes brightness inside a shot; parts that only become that bright later in the shot still come out white. Other shots are unchanged. Needs Look-ahead; a longer one sees more of each shot. |
| Brightness | Exposure before the curve, in quarter stops (EV, as on a camera). 0 shows the film as mastered; +1 doubles the light going into the curve (brighter midtones and shadows, highlights compressed harder); -1 halves it. For taste or the room, such as a dark film on a dim screen; Display Peak should stay at your display's measured value. |
| Scene Adaptation | How far the curve's knee follows the scene's average brightness. |
| Contrast | Spline and Reinhard: higher keeps midtone contrast, lower keeps highlight detail. |
| Shadow Depth | How much of a curve's lift toward Display Black is left out. At 0 (the default) the curve raises the darkest shadows so none fall below what the display can show; at 100 they keep the brightness the film gives them, and what is darker than Display Black is lost. Does nothing with Display Black at 0, or to a Dolby Vision picture on Dolby's Own curve. |
| Shadow Lift | Raises the darkest part of the picture, in quarter stops up to one: in full below 1 nit, less up to 5 nits, nothing above. For a room or screen that swallows shadow detail. |
| Highlight Colour | What each pixel is tone mapped by. Preserve hue (the default): its brightest colour channel, so no colour ever clips and saturated colours come out darker. Luminance: its brightness as the eye sees it, so saturated colours keep their brightness; a very bright saturated colour can reach the top of a channel and lose some saturation there. Balanced: by luminance, with the curve made for a peak half way between the two, so fewer colours reach the top. Luminance and Balanced measure the picture in the look-ahead; with Look-ahead off the curve is made from Preserve hue's measurements, which is safe but darker than it need be. |
| Dark Scene Boost | Brightens scenes whose brightest part is below Display Peak, the more the darker the scene: Low, Medium and High give a quarter, a half and three quarters of the stops the scene sits below Display Peak, counting at most two (so at most half a stop, one stop, one and a half). The scene keeps its shape and stays below Display Peak, so nothing clips; scenes at or above Display Peak are not changed. For a dim display, such as a projector, where dark films look too dark. Off shows every scene as mastered. |
| Knee Position | Where the curve's knee sits between black and the scene's peak when the scene's average does not place it. Lower gives the highlights more of the range. |
| Knee Range | How far the knee may follow the scene's average brightness: Narrow, Normal or Wide. |
| Highlight Slope | Spline only: how fast the curve goes from straight, for a scene barely above Display Peak, to fully curved, for one far above it. |
| Slope Offset | Spline only: the least the curve bends, for a scene barely above Display Peak. |
| BT.2390 Knee | BT.2390 only: moves the point where the roll-off starts; 1.0 is the recommendation's. |
| Mobius Knee | Mobius only: the share of the range below which the picture is left as it is. |
| Mode | Dynamic: the curve follows each scene's measured peak. Static: a fixed source peak (1000 to 10000 nits). |
| Peak Percentile | Which share of the brightest pixels count as the peak (99.995 by default). |
| Smoothing | Over how many frames the measured peak is smoothed. With Look-ahead: how many frames the picture takes to brighten back after a highlight, inside a shot eight times that. |
| Scene Cut | How readily a jump in brightness counts as a new scene. A cut to a different picture counts whatever its brightness, so two shots alike in overall brightness but not in their highlights do not ease from one to the other. With Look-ahead, the frames after each frame tell a cut from fast motion, a flash or light changing in the shot. Off: nothing does; the peak is always smoothed, and with Look-ahead the whole film is one scene. |
| Source Peak Limit | Off (the default), MaxCLL or Mastering peak: the measured peak is never taken above the film's own figure, as the source sends it (the Dashboard shows both). The figures are missing or wrong on many discs, so Off trusts the measurement alone. |
| Dolby Vision Trims | On (the default) or Off, for a standard Dolby Vision input (see Input EDID). Such a film can carry the colourist's trims: a slope, an offset and a power for a display of a given peak, shot by shot. On applies them to the curve's output, whole for a display at the trim's own peak and less for a brighter one. The trims' saturation gain is applied as well: a little more or less colour, less of it the brighter the display. They are meant for Dolby's own mapping: with Dolby Vision Curve on Dolby's Own they are applied to a curve that follows it; with As Curve, to another, so judge the result by eye. Their chroma weight is applied too: it makes saturated colours a little brighter or darker and leaves greys as they are, again less of it the brighter the display. A film made with Dolby's content mapping 4.0 gets its own (4.0) trims. |
| Scene Detection in DV/HDR10+ | A Dolby Vision (display-led) or HDR10+ film names its own shots or scenes. Off (the default): those are the only cuts while the film sends them, and within one the picture is smoothed as with Scene Cut Off. On: cuts are also found in the picture, inside the film's scenes too. Low latency Dolby Vision and HDR10 name none, so their cuts are always found in the picture. |
| Look-ahead Scene Break | With Look-ahead: how strong a change of brightness must be for the frames after it to count as a new scene, which the curve neither prepares for nor carries over. 1.0 (the default): a full scene cut only. Lower: smaller changes break the scene too, so the curve follows them on their frame and stops easing across them. |
| Governor | The most the picture may brighten or darken from one frame to the next, in percent, on a frame that is not a scene cut. Whatever the curve asks for inside a shot is eased to at this rate, so a flare or a change of light never jumps the picture; a bright highlight is held back a little, for a moment, while the curve catches up. At a scene cut the curve changes at once. 3% (the default): about double or half in a second. 0: no limit. |

The measured peak follows libplacebo's own peak detection; letterbox bars do
not count towards the average. [Tone mapping, end to end](tone-mapping.md)
explains how each of these settings acts on the picture, for every input.
[Tuning the tone mapping to taste](tuning.md) says which one to change when
something about the picture bothers you.

## Measuring the display

**Display** page: test patterns drawn over the picture in the box's output
signal. While a pattern shows, an SDR input (a player's menu, say) is sent in
your Video Output Format, as a film is, so your display is in the picture mode
it uses for films while you measure; when the pattern ends, the input goes out
as SDR Input says again. For Display Peak, show a white window (10 % of the screen, level 100)
and measure it with a meter; enter the reading in the profile's Display Peak.
For Display Black, show a black field. The remote's Back key, or Stop, ends a
pattern; it ends by itself after 15 minutes.

## Input EDID (what the source is told)

A source picks its resolution, frame rate and HDR from the EDID the box's
HDMI input shows it. **Setup > Input EDID** chooses that EDID:

| Choice | What the source sees |
|---|---|
| Follow Display (default) | A copy of your display's EDID, with **Dolby Vision** and **HDR10+** below, and 4K for a display that has none. Change the display and the source is told at once. |
| Follow Display (strict) | Your display's EDID exactly, with nothing added: the source sends only what the display itself takes. |
| Built-in | Everything the box takes in: up to 4K60, HDR10 and HLG. |
| Custom | An EDID file you upload (choose Custom, then **Upload EDID file**), with **Dolby Vision** and **HDR10+** below. |

Follow Display passes on everything else the display says, including what the box
cannot take in (above 4K60, HDMI 2.1 features). Two things are added for a
display that lacks them, so the source still sends its best picture: HDR10
(with HDR10+ and Dolby Vision below), which the box tone maps for an SDR
display, and 4K (2160p at 24 to 60 Hz), which the box scales down to a 1080p
display. Follow Display (strict) adds neither, nor Dolby Vision or HDR10+.

The page shows the display's EDID beside the one the input presents, and
both can be downloaded.

**Dolby Vision** chooses the Dolby Vision the EDID offers, for any EDID
chosen above but Follow Display (strict):

- **Standard and LLDV** (the default): a player may send standard (TV-led)
  Dolby Vision, unmapped with the film's own metadata, which SymphonyVP reads
  and tone maps itself (see Standard Dolby Vision below), or low latency
  (LLDV), mapped by the player.
- **Standard only**: standard Dolby Vision only, for a player that sends low
  latency whenever it is offered.
- **LLDV only**: low latency only, for a player that does not manage
  standard Dolby Vision.
- **As the EDID has it**: nothing added. The EDID is presented exactly as it
  is, with Dolby Vision only if it has its own block (a Dolby Vision display
  followed, or a custom EDID made in the editor below).

With low latency, the player sends its Dolby Vision picture already mapped
to the peak the EDID names, and SymphonyVP maps what arrives to your
display. **LLDV Tone Mapping** chooses that peak, which is who does the
tone mapping:

- **Shared** (the default): the player's Dolby Vision mapping, with the
  film's own scene-by-scene data, brings the picture down to **Shared
  Level** (300, 500, 700, 1,000 or 1,500 nits; 1,000 unless changed), and
  SymphonyVP does the rest. The highlights are mapped twice; the lower the
  level, the more of the picture that is.
- **Player maps**: your profile's Display Peak (the nearest value below it
  the EDID can hold, 93 nits at the lowest). The player does all of it and
  SymphonyVP passes the picture on as it is.
- **Processor maps**: the highest value, 9,434 nits. The player hardly
  changes the picture and SymphonyVP tone maps all of it.
- **Custom**: **LLDV Target**, any of the 32 values the EDID can hold.

SymphonyVP never takes an LLDV picture to be brighter than that peak, and
with Mode set to Static it uses the peak as the source peak. Changing the
setting, or Display Peak with Player maps, makes the player read the EDID
again. This works only if the player reads SymphonyVP's EDID: an HDMI switch
or AVR between them that presents an EDID of its own decides the peak
instead, whatever is set here (set that device to pass the EDID through, or
give it SymphonyVP's, which the Input page lets you download). If the
picture arrives clearly brighter than the peak, SymphonyVP stops relying on
it and the Dashboard says so. The EDID tells the player the display shows all of BT.2020, so the
player leaves the colours alone and Video Output Format decides them.

### Source Direct

This setting is experimental.

The formats chosen in Source Direct are not tone mapped. The box still
resizes and places the picture (Screen, aspect ratio switching, the manual
placement), holds it for the Look-ahead, and carries the sound, and it sends
the display what the source sent. Every other format is tone mapped and sent
as Video Output Format says.

| Source Direct | Sent on as it came |
|---|---|
| None (the default) | nothing |
| All | every picture; Video Output Format does nothing |
| Dolby Vision | standard ("TV-led") Dolby Vision; a low latency one is tone mapped |
| HDR10+ | HDR10+ |
| HDR10 | HDR10, but not HDR10+, which is tone mapped |
| Dolby Vision, HDR10+ | both of those |

| The source sends | The display gets |
|---|---|
| HDR10 | HDR10, with the film's own mastering display, MaxCLL and MaxFALL |
| HDR10+ | HDR10+: the same picture, and each frame's own HDR10+ packet |
| Dolby Vision (standard, "TV-led") | Dolby Vision: the picture as it came, 12 bits, with each frame's own metadata. The link is 8 bits 4:4:4, the way this format is carried, whatever Colour Depth says. When the box moves or resizes the picture, the metadata's picture area is set to where the picture now is |
| Dolby Vision low latency, HLG, SDR (All only) | as it came |

- **What the sources are offered.** Of each format chosen, what the display
  itself takes, or none of it when the display takes none, whatever Input
  EDID, Dolby Vision and HDR10+ are set to; the other formats stay as those
  settings say. With All, the input EDID becomes the display's own (with 4K
  added for a display that has none). A player then sends a format chosen here
  only when the display takes it. With a receiver between the box and two
  displays, the box sees what the receiver reports. A display that takes no
  HDR10, with HDR10 chosen, leaves the player to make SDR of an HDR10 film.
- **Changing formats.** The display changes mode when a film is sent in
  another format than the picture before it. HDR10+ and HDR10 are recognised
  up to about a second after the film starts, so its first moment can still
  be the tone mapped picture (not with All).
- **Low latency Dolby Vision** is sent on with All: the picture as it came,
  with the source's own Dolby packet, so the display shows it as Dolby Vision.
- **What does nothing** for a picture sent on: every tone mapping setting,
  Display Peak and the
  rest of the profile's picture settings, the GPU scaler (the chip resizes)
  and Colour Depth for Dolby Vision.
- **The on-screen menu** has wrong colours over a Dolby Vision picture: the
  display reads the whole frame as Dolby Vision.
- Processing on Bypass sends every format on, whatever is chosen here (below).

Measured on a Cube, with every format sent on (a UHD Blu-ray from a CoreELEC player, the output pictured
behind the chip's Dolby Vision packer and compared with the input, same
size): the brightness samples equal on every pixel at 12 bits; the two colour
samples within one code of the 11 bits the format carries on 99 % of the
pixels; the metadata's packets whole and equal to the input's, byte for byte.
Not yet seen on a television.

### Bypass

Processing on Bypass makes the box as good as absent. Every picture goes out in the
format it came in (as Source Direct on All), as soon as it arrives
(as Low Latency), at its own size, rate and colour format. Nothing is tone
mapped, resized, shifted, cropped or filtered, and no aspect ratio is found.
All other settings are kept, and are back with Processing on On. The
remote's Fast-forward key, held for a second, switches it on and off.

- The sources are offered the display's own EDID, with nothing added, so they
  send what the display takes. Switching Bypass on or off announces the input
  again: the picture is gone for a few seconds.
- Dolby Vision (not low latency) and HDR10+ carry figures for each frame. Such
  a picture is shown once each frame is whole, 110 to 165 ms after it arrives
  at 24 frames a second, so that every frame goes out with its own. Any other
  picture is shown as it arrives, within one frame.
- RGB goes out as RGB and YCbCr as YCbCr, 4:4:4, 4:2:2 or 4:2:0 as it came,
  full range as full range, with no conversion on the way. Low latency Dolby
  Vision goes out as low latency Dolby Vision, with the source's own Dolby
  packet.
- What cannot be exact: 4:4:4, RGB and 4:2:0 above 10 bits are kept at 10 (the
  chip captures no more; 4:2:2 keeps its 12); an interlaced picture goes out
  progressive; a size or rate the display does not list goes out in the
  nearest one it does.
- The on-screen menu has wrong colours over an RGB, a full range or a Dolby
  Vision picture: it is drawn for the usual kind.
- A Compare is not a Bypass: for its 30 seconds only the tone mapping is left
  out, so that the picture changes at once and stays in its place.

**Standard Dolby Vision.** With Standard and LLDV or Standard only (or an EDID of its own
that offers standard Dolby Vision), a player can send its Dolby Vision picture
unmapped, with the film's own metadata inside it. The box offers standard Dolby
Vision in its 8-bit RGB form only, which every player has; one that arrives
as 12-bit YCbCr 4:2:2 (a display's own EDID may allow it, and that EDID is
what a player sees with Source Direct or Bypass) is taken just the same. SymphonyVP reads that
metadata on every frame and tone maps the picture itself: the peak is each
shot's own figure from the metadata (steady through the shot, a new figure
is a scene cut), each shot is mapped with Dolby's own curve for it unless
**Dolby Vision Curve** (Settings) is As Curve, the black bars are the ones
the metadata names, and the colourist's trims are applied unless **Dolby Vision Trims** (Settings) is
Off. Look-ahead works as for HDR10. The box's receiver reads the metadata
as each frame arrives, and that reading is used when the stored picture
no longer carries it. The metadata only arrives whole if the player sends the
picture without converting it to 4:2:2 on the way; if no frame arrives whole
the box makes the player start its output again, once, and
the status then says the picture is damaged (`dolby_vision_picture` in the
[API](api.md)). A player that sends metadata and then stops (a disc's
opening clip with it, the film without) leaves the box on the last it
read; the status then says `no_metadata`. A CoreELEC player needs its own Dolby Vision setting on
TV-led for this.

**HDR10+.** With **Setup > HDR10+** on Offered (the default), the EDID
offers HDR10 (also when it follows a display that takes no HDR, so the
source still sends HDR10 for SymphonyVP to tone map) and HDR10+, and a player that has it sends an
HDR10+ film as HDR10 with each scene's own figures beside the picture.
SymphonyVP tone maps the picture as it does HDR10 and takes the peak from
those figures: the shot's own, known from its first frame and steady
through it, where a measured peak moves from frame to frame. Some films
also send a tone curve of their own for each scene, made for a display of a
named peak: with **HDR10+ Curve** (Settings) on HDR10+ Throughout (the
default) or Film's Own those scenes are mapped with the film's curve,
adapted to your display's peak, whatever **Curve** is set to. Scenes
without one get a curve of the same form with HDR10+ Throughout, and Curve,
as HDR10 does, with Film's Own. As Curve uses Curve for everything. A player's figures
reach the box a few frames after the picture they describe, so the box
finds that delay from the cuts and uses the **Look-ahead** to put each
shot's figures on its first frame: it takes a Look-ahead at least as long
as the delay (a third of a second with one player), and the first few
shots after a film starts. Otherwise the figures are left out and the
picture is mapped as HDR10. The status shows `PQ (HDR10+)`.
As the EDID has it leaves the EDID alone. A film with both Dolby Vision and
HDR10+ arrives as whichever the player prefers. The EDID stays within its
first two blocks, which is all an HDFury passes on. When your display's EDID
is full (an AV receiver's often is), SymphonyVP makes the room itself, from
bytes that tell the player nothing and things the box cannot use; only if
that is not enough is HDR10+ left out, and the EDID page says so.

**Edit EDID** opens an editor. Load the display's EDID, the one the input
presents, the built-in or custom one, or an EDID file; switch HDR10, HLG,
BT.2020, HDR10+, Dolby Vision or 3D on and off (with the Dolby Vision
details: peak brightness, colour primaries, interface), or change any field
in the EDID itself. **Use as custom EDID** makes the input present it;
**Save .bin** downloads it. For example, to get HDR from the source with an
SDR display: load the display's EDID, switch HDR10 on, and use it. When the
choice changes what the input presents, the source briefly loses the picture while it reads the new EDID.

## Look-ahead

**Setup > Processing > Look-ahead**, set in **Time** (Off, or 50 to 300
ms in steps of 50; 150 ms by default) or in **Frames** (Off, 2 to 24), as **Look-ahead In**
chooses. The box holds
each frame back that long and measures it the moment it arrives, so the
curve for each frame is made knowing what comes next: the picture makes room
for a bright highlight before it is shown instead of reacting after it,
holds while it is on screen, and a scene cut changes the curve on exactly its
first frame. A highlight that bursts into a shot all at once (fire, a flare,
an explosion) is prepared for like any other, over the frames before it: a
curve changed on its first frame made the whole picture jump. A spark
or flash lasting a frame or two is left to clip rather than dimming the
picture around it, and inside a shot the picture brightens back slowly after
a highlight leaves (Smoothing sets how slowly; with Look-ahead it is eight
times that), so a shot keeps one look.

Use the deepest Look-ahead your installation allows: the more frames the box
sees ahead, the better the curve follows the film. The limits are the box's
memory for the picture it is getting (below) and keeping the sound in step.
The default, 150 ms, makes the picture's whole delay (the look-ahead and the
box's own 2 to 3 frames) about 270 ms at 24 fps and 190 ms at 60 fps. When the
sound goes through the box (Audio on, the default) it is delayed to match and
nothing else needs setting. When it does not, the AVR's lip sync must reach
that far: for one that stops at 250 ms choose 50 ms, which keeps the whole
delay at about 170 ms or less at every frame rate. For one that reaches
further there are 200, 250 and 300 ms: 300 ms makes the whole delay about
400 ms at 24 fps and 340 ms at 60 fps. The box measures the delay
of what it is playing and the Dashboard shows it.

In Time, the picture is delayed by about that time at every frame rate (the
box holds the frames that make that time: 150 ms is 4 frames at 24 fps and
9 at 60 fps; the Dashboard shows the exact delay). The sound the box sends
on (see Audio) is held back by the same time. If your sound does not go
through the box, set Audio to Off and set your AVR's audio delay (lip sync)
to the picture's delay once (the Dashboard shows it), or the sound will lead
the picture; a controller can set it for you from the box's `delay` event
(see the API). Use Off for games: the picture then leaves the box at most
about a frame after it arrives, and the box brings that down to about 4 ms
over the next few minutes, when the output runs at the source's rate.

In Frames the box looks further ahead (24 frames is 1 s at 24 fps), but
the delay depends on the frame rate (24 frames is 400 ms at 60 fps). Films
are almost all 24 fps, so for films alone it is one fixed delay; set the AVR
for 24 fps, and the sound will be off for anything at another rate (sound
through the box follows the delay at every rate).

Every picture is held the same, SDR too: an SDR picture is not tone
mapped, but its black bars are found ahead (Aspect Ratio Switching, under
Screen). With Processing on Bypass no frames are held.

**Auto Low Latency** (Off by default) switches low latency on and off by itself, by
what the source sends: the SDR pictures you choose are shown as they arrive, as
with Look-ahead Off, while HDR10, HDR10+, HLG and Dolby Vision are held as
set: for games, menus and television in SDR with films in HDR. It takes:

- **All Non-HDR**: every SDR picture, 3D too.
- **All 2D SDR**: every SDR picture but 3D. A side by side or top and bottom
  picture whose source does not say it is 3D counts as 2D.
- **2D SDR BT.709**: of those, the ones with BT.709 colours, not SDR sent as
  BT.2020 (a player that tone maps HDR itself) or standard definition's
  BT.601. A source that does not name its colours counts as BT.709 from 720
  lines up.
- **SDR 60 Hz**: every SDR picture at 59.94 or 60 Hz, 3D too: games, menus and
  most television, while SDR films at 24 Hz (and anything at 50 Hz) are held.
- **SDR Above 24 Hz**: every SDR picture, 3D too, but those at 23.976 or 24 Hz:
  as SDR 60 Hz, with 25, 30 and 50 Hz as well.

It starts about three seconds after such a picture does, once the box is sure of it; the picture skips ahead by the frames that were held. Sound
through the box follows. Aspect Ratio Switching still works, with less to go
on: a new ratio is taken on one frame (two when it brings more black bars), so
it shows a few frames late and a dark scene is taken for a new ratio more
easily. The chip resizes the picture, not the GPU (see Scaler), so for SDR films
choose SDR 60 Hz or SDR Above 24 Hz, or leave it Off.

The frames held stay in the box's memory, and a 2160p picture that arrives as
YCbCr 4:2:2 takes more of it a frame (it is kept at 12 bits), so fewer of
them fit. A Look-ahead longer than the box can hold for the picture it is
getting is shortened to what it can hold; the Dashboard shows the delay in
use.

## Audio

**Setup > Audio**. **Audio** On (the default): the source's sound goes out
on HDMI OUT with the picture, held back by as long as the box holds the
picture, so the two arrive together and nothing downstream needs a lip sync
setting. PCM up to eight channels and compressed sound (bitstreams, up to
Dolby TrueHD) are passed on as they arrive. Off:
the output carries no sound, for a setup where the sound takes another path;
the AVR then delays the sound by as long as the box holds the picture (see
Look-ahead).

**Tell the AVR the Delay** (with Audio Off, for a box placed after the AVR; off
by default) lets an AVR with auto lip sync set itself. Turn auto lip sync on in the
AVR and take out any delay set there by hand, or the two add up.
**EDID** suits most setups. The AVR reads it once at each
connection, so **Delay Told** is **Fixed (24 fps)**, right for films and up to
0.1 s late at 60 fps, or **Follow Frame Rate**, right for everything but with
the picture black once more a few seconds after each change of rate.
**CEC** is mainly for projectors. It follows every change with no black
picture, but the AVR must support HDMI Dynamic Auto Lipsync and have CEC on. If
your display is a TV with CEC on, use EDID: the TV would answer the AVR instead
of the box. The Dashboard shows what the AVR is told, and for CEC whether it
has asked. Not every AVR takes either: check by eye, and set the
delay by hand if it does not.

**Add the Display's Delay** (with Audio On; off by default) also holds the sound
by the delay your display says it has. Many displays say none; the Dashboard's
sound line shows the figure when there is one. Turn it on for a sound system
that does not allow for the display itself: an AVR with no auto lip sync, or
with it switched off. Leave it off with an AVR that does auto lip sync, and
when the sound comes from the TV's own speakers, or the delay is counted twice.

**Audio Offset** (-200 to 500 ms) is added to the sound's delay, for what
happens after the box: a display slower than the sound system needs a
positive figure, a quicker one a negative one.

## Light Modulation (projectors)

The web page's **Projector** page, experimental, off by default. While HDR is tone mapped,
the box works out how much light each scene needs and asks for the
projector's light (laser level or lens iris) to come down for dark scenes
and back up for bright ones. Every frame is tone mapped for the light the
projector actually gives at that moment, so blacks get deeper and the
picture keeps its brightness. SDR input is left alone: the projector keeps
its own light.

**Set it up on the web page's Projector page**, step by step:

1. **Connect.** Turn network control on in a JVC's menu, press Find projectors
   and choose yours (with its network password, if it has one). The box follows
   that projector by its hardware address when its address changes. One on
   another network than the box is given by its address, which then must not
   change. Or put a USB to serial adaptor (FTDI, Prolific, CP210x or CH341) in
   one of the box's USB ports, or in a hub on one, and join it to the
   projector's RS-232C socket with a cross (null modem) cable: nothing is set
   up for that. Leave this step when home automation already sets the
   projector's light: a JVC takes one connection at a time.
2. **Settings to start with**, for an iris or for a laser. For a model that
   was measured (the JVC RS500 family) there are its values too, and you can
   stop there.
3. **The light at each step**, from a phone's video of a four-minute test.
4. **Timing**, from two videos of a minute each, at 60 and at 24 Hz.

The box connects to a JVC only while it drives the light. It turns the
projector's own dynamic iris or laser dimming off then, and puts the
projector's setting back when it stops. (A projector in standby answers a
serial cable only with its ECO Mode off; the box waits for it.) If the box
loses power while it holds the light down, the projector stays so until the
box runs again, or until you set its aperture or laser yourself. Tested on a
JVC RS500 over the network; over RS-232C and on a laser model only on a
simulated one so far.

Any other projector needs a controller (home automation, a script), which reads the level the box wants (`GET /api/light`), sets the laser or
iris, and reports the share of full light it reached (`PUT /api/light`; see
the API). Without reports the picture is made for full light, so nothing
changes. Turn off the projector's own dynamic iris or laser dimming while a
controller drives it.

| Setting | What it does |
|---|---|
| Max Compressed Area | At most this much of the picture (0.25 to 5 %, default 1 %) may be brighter than the dimmed light allows. Those pixels are tone mapped into the dimmer light, never clipped; a large bright area keeps the light up. |
| Strength | How much those pixels may be compressed in all, in % of the picture x stops (0.1, the default, to 2). Higher: deeper blacks, dimmer small highlights. |
| Light Speed | How readily the light comes down (see below). For an iris start with Medium, and Dim Only Below at 50 %: it closes on the cut into a dark shot, at least 9 s after the last move. Fast: 3 s after it. Slow, Very Slow and Slowest also wait until the scene has been dark for 5, 8 or 16 s, so they never close for one long dark shot. |
| Dim Only Below | The light stays full unless a scene needs less than this much of it, and goes back to full in one move after it. Lower: only the darkest scenes dim it. Any scene (the default): no limit. |
| Deep Black | While the picture is black (a fade to black) the light goes as low as the projector can, an iris also with a second one that would be too slow for anything seen; it is back before the picture is. The one exception to the rules below, for an iris and a laser alike. Needs a Look-ahead of half a second or more. On by default. |
| Light Delay | How long after the projector takes a new level its light starts to change (-500 to 1000 ms, default 150; below 0 the picture starts first, for a light that moves before the picture gets through the projector): the picture's compensation starts then. Measured on the Projector page (Timing). |
| Projector Picture Delay | How many frames the projector takes to show a picture (None, the default, to 8). A frame lasts 42 ms at 24 Hz and 17 ms at 60 Hz, but an iris takes the same time at both: with Light Delay set at 60 Hz, the box works out the delay for every other frame rate from this. A JVC RS500 measured 4. |
| Light Ramp | How long the compensation takes to move to the new level (0 to 800 ms, default 400), to follow an iris that travels rather than jumps. 0: at once. With a controller that says each step the light takes, how long each step lasts. |
| Lowest Light | The least light the projector can give, in % of full: its iris closed as far as it goes, or its lowest laser level. The box never asks for less, and it keeps for the highlights the precision it would spend on levels the projector cannot reach. Unknown (the default): down to 20 nits of white. |

**When the light moves** depends on what the controller says it drives, and on the curve in use:

| | A curve that follows the picture (HDR10, and Dolby Vision or HDR10+ set to As Curve) | A curve for each scene (Dolby's Own, HDR10+), or Static |
|---|---|---|
| Iris (or not said) | At scene changes only | At scene changes only |
| Laser | Within a scene too, for large changes only; the curve makes up the small ones | At scene changes only |

At scene changes the move is hidden by the cut and timed to land on it: down at the cut to a dark shot (at the slower speeds, at a cut inside a
scene that has been dark for some seconds), up at the cut to a brighter one. A highlight that comes in the middle of such a scene is
compressed until the next cut. A picture that comes to need twice the light without a cut (a fade in, a dissolve) counts as a new scene. It needs a Look-ahead of about half a second.

The defaults were set by eye on a JVC RS540 (a lamp projector with a
mechanical iris). The Light section shows the level wanted and the level
reached.

**Timing** (Projector page, step 4): Run the phone test, record the screen for
a minute (60 frames a second is enough; focus, exposure and white balance
locked, a fast shutter, the grey not white, the phone on something steady), and
choose the video. Once with nothing playing (60 Hz) and once over a paused film
(24 Hz): from the two the page knows Light Delay and Projector Picture Delay,
right within about 15 ms. The videos are read in the browser and are not sent
anywhere; it takes a few minutes. Or set Light Delay by eye, below it: Start
shows a coloured patch on grey, and every few seconds dims or brightens the
light and changes the patch's colour. Raise the latency when the colour changes
first, lower it when the light does. The test works with Light Modulation Off,
ends with Stop, the remote's Back key or by itself after 15 minutes.

**The light at each step** (step 3): an ordinary video of a four-minute test
gives how much light the projector has at each position of its iris (or level
of its laser). A phone makes up for a darker picture, whatever its settings, so
the box makes the picture brighter by as much as the light goes down and the
screen stays nearly the same. What the phone still sees change is how far the
present levels are off. It also finds where a second, slower iris begins, which is
then used for black pictures only. Use these levels hands them to the controller, which
keeps them in its table; when they were well off, run the test once more.

Then tune Light Ramp until a change of level does not show: on a dark scene,
watch for a brightness step when the light moves.

## Screen

Fits the picture to your screen. **Setup > Screen**.

**Panel** is the shape of your display's own panel. 16:9 (the default) is
3840 x 2160, every TV. 17:9 is a 4096 x 2160 projector panel (JVC and Sony
native 4K): the box then sends 4096 x 2160 where the display takes it (a 1080p source enlarged to it), and a
picture as wide as the screen fills all 4096 columns instead of 3840. Set the
projector to show the signal as it comes (on a JVC, Aspect: Auto), not to
zoom it. With 17:9 and the Screen off, a 16:9 picture is sent as it is, black
at the sides, never stretched. 3D is sent as it comes (16:9): the projector
shows it at the panel's height, and of the placement only the vertical shift
applies.

The Screen setting:

| Choice | For |
|---|---|
| Off | The picture as it comes (or as a home-automation system places it). |
| Screen Ratio | A screen of a given aspect ratio (Screen Ratio: 1.78:1, the default, up to 2.40:1), with the projector zoomed so a picture of that ratio, centred on the panel, fills it. With a 17:9 panel, 1.90:1 is the whole panel: a screen masked to the panel, the lens zoomed so its 4096 columns fill the width. |
| Anamorphic Lens | A projector with an anamorphic lens. The black bars are cropped and the picture stretched taller by the Lens Factor (1.33 for most lenses), so a wide film fills the screen. |

With Screen Ratio or Anamorphic Lens, a picture as wide as the screen or wider
fills its width, and these settings add to it:

| Setting | What it does |
|---|---|
| Narrower Pictures | A picture narrower than the screen, such as 16:9 on a 2.40:1 screen or 4:3 on a 16:9 one. Pillarbox (the default): the screen's full height, black at the sides. Stretch: stretched evenly to the whole screen. Panorama: the same, keeping the middle as it is and stretching the sides. Zoom to Fill: enlarged to the screen's width, its top and bottom cut off. Balanced: Zoom to Fill shrunk to the Balanced Size (97 % by default), so a little of the top and bottom is cut off and a little black is left at the sides (a picture that would then be shorter than the screen is pillarboxed instead). Full Size: as large as a film of the screen's ratio, reaching past the screen's top and bottom (onto a mask). |
| Balanced Size | With Balanced: the picture's size against Zoom to Fill's, 90 to 99 %. |
| Image Shift | Off (the default): every picture centred on the screen. Bottom: every picture not the screen's height has its lower edge on the screen's, so a wider film has all its black above (for a top mask) and a Full Size one reaches up past the screen. Top: the same with the upper edge. |
| Trim | Moves the picture a little further (positive: down), as a share of its height. |
| Zoom | Shrinks the picture, for a screen a little smaller than the projected picture; Image Shift keeps it on the screen's edge. |

For a constant-height screen with a top mask, or a projector whose lens is set
for one picture: Screen Ratio set to that picture's ratio, Image Shift Bottom,
and Narrower Pictures Full Size (every picture keeps its size, its lower edge
on one line) or Pillarbox (taller pictures shrunk to the screen).

The Screen works from the picture's aspect ratio: the one a home-automation
system that knows the film's aspect ratio tells the box (see the
[API](api.md), `/api/screen`), else the one the box finds from the picture's
black bars, else the whole 16:9 frame. The page shows the ratio in use,
where it came from, and how the picture is shown. A home-automation system
can also ask for the whole frame (its own menus): shown complete at the
screen's height, never cut off, whatever Narrower Pictures says.

For a projector with a 4096-wide panel on a 16:9 screen masked to the panel
(the lens zoomed out so 4096 columns fill the width, a top mask): Panel 17:9,
Screen Ratio 1.90:1, Image Shift Bottom. Scope films fill the 4096 columns
with their lower edge on the panel's; 1.85 is shown at the full height; 16:9
as Narrower Pictures says (Pillarbox, Balanced or Zoom to Fill). The
projector stays in Aspect Auto throughout, so 3D works at every ratio.

Aspect Ratio Switching: a film that changes its aspect ratio (IMAX scenes)
is fitted again on the frame it changes. The box reads the black bars of
every frame as it arrives, while the frame waits in the Look-ahead, and takes
a new ratio once it has held for a few frames: Instant (1 frame), Fast (2),
Normal (4, the default) or Careful (8); twice that when the new ratio brings
more black bars, since a dark scene can look like one. A shorter Look-ahead
does not delay the switch: the box decides on the frames it has, so the
switch lands on the exact frame with any Look-ahead, 50 ms
included, with less to go on the shorter it is (a change to more black bars
is never taken on one frame alone). Off: a new ratio is taken once the bars have shown
it for a few seconds.

A standard (TV-led) Dolby Vision picture is switched on the frame the same
way.

What the box takes for black bars: bars that are the same at the top and
the bottom (and at both sides), that stand still from frame to frame, and
that have picture lit along the edge beside them. So subtitles in a bar, a
shot that is dark along one edge, and text or a logo on black (titles, end
credits) do not change the ratio. A film that slides its bars in over a
second or two is followed as one that cuts. A new ratio that first shows in a
very dark shot is taken when the picture lights up, from the cut it came with.
A film that starts with subtitles in its bottom bar is found from the top bar
alone, once that has stood still for a while: about 6 seconds, or 12 for a 3D
picture or with Aspect Ratio Switching off.

Switch to Narrower Ratios (Off by default): a picture that fills the 16:9
frame is never taken for a narrower one (1.66, 1.37, 1.33), because the dark
sides of a 16:9 picture look like that far more often than a film turns
narrower. A film that is narrower from its start is still found. On: those
changes are followed as well.

## Scaling

**Setup > Scaling**. Scaling Filter: how the picture is resized to the
output. Custom (the default) uses the box's own filters, described below.
Automatic is the chip's own choice for each resize; Lanczos is the sharpest
of the chip's own, Soft the smoothest.

Custom is for a picture that is enlarged (a 17:9 panel, a zoom, an
anamorphic lens' stretch). The scaler has eight pixels to work with from
side to side but only four lines from top to bottom, and the chip's own
filter for those four lines is a soft one: fine detail keeps about 84 % of
its contrast, against nearly all of it from side to side. With Custom the
box loads its own filters, at four times the precision. Vertical Sharpness
(0 to 10, default 6) and Horizontal Sharpness (0 to 10, default 5) set how
much fine detail is kept from line to line and from side to side. The
defaults are the values that measured most accurate: with a film frame
compared against an ideal resize of itself, they keep detail as it is (within
3 % down the picture, 1 % across) up to the finer detail, and 92 % of that
down the picture where the chip's own filter (0) keeps 88 %. Higher values
raise the middle of the range above what the source holds (by 5 % at 10): a
sharper look, not a truer one, with more overshoot at a hard edge. A picture
that is shrunk gets the Automatic filter, and a picture shown at its own size
is not filtered at all.

Scaler chooses what makes a picture taller. GPU (the default) gives the
height to the box's graphics processor, which works from eight lines where
the chip has four, and leaves the width to the chip: nearly all of the fine
detail from line to line is kept, more than any Custom setting keeps without
raising the rest. Hardware is the chip's scaler for both directions. With GPU
the input is stored at 10 bits, which is what HDR10, HDR10+ and SDR carry.
Dolby Vision is 12-bit, from a player set to low latency or not: it is never
stored that way, and is always resized by the chip with its 12 bits kept,
whichever Scaler is chosen. The same goes for the other pictures the GPU
cannot take: 3D, a 2160p picture above 25 frames a second, and any picture
while Processing is Bypass, a controller has asked for low latency, or Auto
Low Latency is in use. GPU
needs a Look-ahead of at least 150 ms, or 4 frames. With a shorter one, or
Off, your Look-ahead is kept as you set it and the chip resizes every
picture, as with Hardware. Changing Scaler, or moving Look-ahead across that
limit, restarts the capture, so the picture blinks. GPU Sharpness (0 to 10, default
0) is its filter: 0 is the most accurate (it keeps detail as it is, within
1 %, up to the finer detail and 98 % of that), 10 keeps a little more of the
very finest and raises the rest slightly. The Dashboard's status shows how many frames came from the
GPU and how long one takes.

Super Resolution turns on the hardware upscaler that sharpens as it
enlarges, for a 1080p picture on a 4K display. Edge Smoothing (Off by
default) is its smoothing of stair-stepped diagonal edges; it works on every
picture Super Resolution handles, so with it off a picture shown at its own
size passes through unchanged.

## 3D

**Setup > 3D**. A 3D source (Blu-ray 3D, sent as frame packing) is passed
on in 3D when your display accepts 3D at that resolution and frame rate;
otherwise the box shows it in 2D (the left eye). Choose 2D to always watch in
2D. The page shows whether the input and the output are 3D. Tone mapping
does not apply (3D is SDR), and of the Screen settings only the vertical
shift is used while the output is 3D: both eyes move together, the picture
shown line for line with its lower (or upper) edge on the screen's as Image
Shift says. A 3D film's aspect ratio is found from the black bars of the
left eye, a few seconds after the picture starts (Aspect Ratio Switching on
the frame is for 2D). The on-screen
menu and messages appear in both eyes.

A player sends 3D only when it is told the display takes it. The built-in
EDID does not offer 3D: use Follow Display with a 3D display, or a custom
EDID with 3D switched on (Edit EDID, under Input EDID).

3D is always passed on at 8 bits, whatever Colour Depth says (3D Blu-ray is
8 bits, and some projectors refuse 3D at 12). A player that sends 3D as
YCbCr 4:2:2 is asked for 4:4:4 instead: the box's input cannot keep the
colours of 4:2:2 3D, so when 3D arrives that way the box re-announces its
EDID without 4:2:2 (one extra re-sync as the film starts), and puts 4:2:2
back once 2D plays again. Everything else in the EDID stays as you set it.

## Copy protection (HDCP)

The box uses the Cube's own HDCP keys, loaded from its Fire OS at start-up,
so players that require HDCP (Blu-ray and 4K Blu-ray players, streaming
devices) work through it: HDCP 1.4 and 2.2 on the input and the output.

## The remote and the on-screen menu

The Cube's own remote opens a small menu over the picture: **Menu** opens and
closes it, **Up/Down** pick a row, **Left/Right** change a setting, **OK**
changes it too, opens a page or runs an action, **Back** goes back a page,
then closes. **Play/Pause** starts or ends a Compare from anywhere.
**Fast-forward**, held for a second, switches Processing between On and
Bypass from anywhere (a note in the picture's corner says which; the picture
is gone for a few seconds while the source is announced again). The menu
closes by itself after the Menu Timeout (Setup > Processing, 10 s by
default). During a Compare a red BYPASS tag shows in the picture's corner.

The menu follows the web page. Its first page has the Dashboard's controls
(Profile, Processing, Compare), then a page for each tab:

- **Dashboard**: the web page's Dashboard over the film: what comes in and
  goes out, the readings now, and the two charts (the picture's brightness
  this frame and the tone curve), updated every second. It stays up until
  Back or Menu (the Menu Timeout does not close it).
- **Tune**: the active profile's settings, in the web page's sections, and
  Undo.
- **Profiles**: choose the active profile, New profile (a copy of the active
  one, which becomes active), delete the active one, Undo.
- **Setup**: every Setup setting (Processing, Input EDID, Screen, Scaling,
  3D, Projector light) and Pair remote.
- **Display**: the test patterns. Show closes the menu so nothing covers the
  pattern; Back ends it.
- **System**: the version, the web page's address, and Restart.

Delete and Restart ask first: press OK a second time. What needs a file or
typing stays on the web page: profile names, EDID upload and editing,
software updates, settings backup, the recorder, on-screen message areas,
logs and factory reset.

After the box has restarted itself, the menu opens on a page that says so
and where to send its logs (see [If the box restarted itself](#if-the-box-restarted-itself)).

The remote works by infrared, with no setup, when pointed at the Cube: Menu,
the direction keys, OK, Back, Play/Pause and Fast-forward.
Pair it once to use it over Bluetooth from anywhere in the room: while no
remote is paired the menu's first page has **Pair remote** (it is always
under Setup); press OK, then hold the
remote's Home button for 10 seconds (or **Setup > Remote > Find remote** on
the web page; step by step in [Installing](install.md)).
After the Cube starts, the first key press on a paired remote only connects
it (the remote sends that key before the Cube has set it up); from the next
press on, keys work.

### Pages from a controller

A controller (Symphony, Home Assistant) can add its own pages to the menu:
a player's settings, for instance, changed without leaving the film. They
look like the box's pages, in the controller's language (Chinese and
Japanese included). A page the controller puts on the first page has a row
there, after the box's own rows, with the page's name; OK opens it.

- Left/Right (or OK) change a setting. The new value shows at once, dimmed
  and followed by "...", until the controller confirms it. If it does not
  within a few seconds, the old value comes back with "Not applied".
- A grey row cannot be changed now; the cursor passes over it. A short line
  under a row says more ("Applies at the next film").
- A row that asks a question on the first OK ("Restart the film from
  here?") does it on the second.
- A line at the top of the page, under its title, is the controller's
  message (why a change did not work).

Back on a controller page opened from the first page returns to the first
page. A controller can also open its page by itself (a button on its own
remote, for instance): Back on that page closes the menu. The Menu Timeout
closes controller pages too. When a controller stops (it is turned off, or
loses the network), its pages go after a minute; if one is showing, the menu
closes.

## On-screen messages

A controller (a home automation system, a script) can put text over the
picture for a while: the volume, the film's format, anything. **Display >
On-screen messages** defines the AREAS it can use: where the text goes (one
of nine positions, inside the picture or on the whole screen), how it looks
(size, colours, background, corners, width, lines) and how long it stays.
A new box has none: the controller usually defines the ones it uses when
it starts, or you define them here. The controller sends the area, the
text and, if it wants, the seconds (`POST /api/osd/show`, see the
[API](api.md)); newer text in an area replaces the old.

## Recorder

**Recorder** page: while an HDR or Dolby Vision film plays, Record keeps what
the box measures on each frame (up to 5 minutes). Download it to attach to a
bug report. Replay runs the recording through the box with the current
settings and plots the peak the curve is made for, recorded against now, with
the scene cuts: change Smoothing or Scene Cut in Tune, replay, and compare on
the same frames.

## What it does today, and does not

- HDR10 input is tone mapped, and so is Dolby Vision, standard (TV-led) or
  low latency (both offered by default, Dolby Vision under Input EDID).
  HDR10+ input is tone mapped as HDR10 with each shot's own peak, and with
  the film's own curve when it sends one (HDR10+ Curve); both need the
  Look-ahead. HLG input is not handled by
  SymphonyVP's curve yet; SDR input passes through, or is converted into the
  output's format (SDR Input).
- The output follows the input's frame rate (23.976, 24, 25, 29.97, 30, 50,
  59.94 or 60) at the input's resolution, or the largest the display offers at
  that rate, so films are not converted to 60 Hz.

## Updates and reverting

The Cube keeps two installed versions, in slots A and B. **System > Software**
shows both, which one is running, and which one starts next.

- **Install update file**: choose a `symphonyvp-cube-<version>.vpupdate`
  file. The box checks every part of it, writes it into the slot that is not
  running and restarts into it (about a minute without picture). The version
  you were running stays installed. If an update fails while installing (not
  enough space, for example), the box stays on the version it runs.
- While a newly installed version is still being checked (the first five
  minutes after it starts), another update is refused: the previous version
  is the one to fall back to.
- If the new version does not come up properly within three minutes (its web
  page does not answer, or the video input does not start or keeps
  restarting), the box goes back to the previous version by itself, and the
  page says what happened. A version is kept once it has run steadily for
  about half a minute.
- **Go back to <version>**: start the other slot's version again. A version
  that failed its check before is checked again in the same way, so the box
  still comes back by itself if it fails again.

Your settings, profiles and input EDID are kept across updates and going back.

If a new version's kernel stops with an error, the box restarts by itself
into the previous version. If it hangs instead (no picture and no web page
after a few minutes), switch the box off and on: while a new version is on
trial, starting from power-on always starts the previous version.

## Maintenance

**System > Maintenance**: download the logs or a support bundle (email it to
alexscotti@gmail.com with a bug report), restart the box, or reset every setting to its default
(Factory reset: profiles, processor settings, picture position, the
uploaded EDID and the on-screen message areas; the network settings and
the remote's pairing are kept).

## If the box restarted itself

The box restarts by itself when it stops responding (a hardware watchdog
restarts it within about two and a half minutes) or when its system stops
with an error. It keeps the logs of what happened, and says so:

- the web page shows **The box restarted itself** at the top of every page,
  with when and why;
- the on-screen menu opens on a page that says the same the next time you
  press Menu, and keeps a **Box restarted itself** row until it is dealt with.

Please press **Download support bundle** (on the notice, or System >
Maintenance) and email the file to alexscotti@gmail.com, with what was
playing and what you saw. Then press **Sent: hide this** on the web page,
or OK on the menu's page. The bundle carries the logs of the last
restarts the box made by itself, so it is still worth sending after the
notice is hidden or the box has been switched off and on.

<a name="with-a-player-that-follows-the-box"></a>

## With a paired player

A player can find out by itself that its picture goes into SymphonyVP, and
then send each film the way the box handles best and keep its subtitles and
menus on the part of the picture the box puts on your screen (a subtitle in a
black bar the box crops would otherwise be lost). The
[Symphony CoreELEC build](https://github.com/alexscotti/symphony-coreelec)
for the Ugoos AM9 Pro does, with nothing to set up: both boxes on the same
network is all it needs. The player's own settings come back when it is no
longer the source. How it works, for other players, is in the
[API](api.md#for-a-player-feeding-the-box).

## For developers

The HTTP API the web page uses is documented in the [API](api.md); every setting
and its range comes from `/api/schema`, so other clients can draw themselves
from the box's own description. The box also announces itself on the network
as `_symphonyvp._tcp` (port 80).
