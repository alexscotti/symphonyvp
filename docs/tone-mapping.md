# SymphonyVP tone mapping, end to end

How the box turns an HDR picture into one for your display, and every setting that changes it. The settings themselves are listed in the [user guide](user-guide.md); this page explains what each one does inside the engine, and [Tuning the tone mapping to taste](tuning.md) which one to change.

SymphonyVP builds a new tone curve for every HDR frame and applies it in hardware. The curve maps the frame's highlights into your display's peak. HDR10, HDR10+, standard Dolby Vision and Dolby Vision LLDV all end in this same engine; they differ in where the frame's peak comes from, where scene cuts are known exactly, and which curve is used. SDR input passes through untouched. HLG input is not tone mapped yet.

![The seven steps each frame goes through, and which run on the chip and which on the CPU](images/tone-mapping-pipeline.png)

## Overview

Software chooses the curve; the video chip applies it. For each frame the CPU reads a sample of the picture and works out 149 numbers, and the chip multiplies every pixel by them. The CPU never writes a pixel of the film, and the GPU takes no part in the tone mapping: it only resizes the picture (**Scaler**).

Each frame goes through seven steps:

| Step | Where | In short |
|---|---|---|
| 1. Capture | Chip | The HDMI input writes the frame to memory |
| 2. Hold | CPU, `tonemap.ko` | The frame waits, so the ones after it are known |
| 3. Measure | CPU, `tonemap.ko` | A histogram, a map of zones and the film's metadata |
| 4. Decide | CPU, `vpd` | Scene cuts, the peak and average to use, the curve, the 149 gains |
| 5. Load | CPU, `tonemap.ko` | The frame's own gains go to the chip as it is shown |
| 6. Apply | Chip | Every pixel times its gain, then the output's gamma |
| 7. Check | Chip | Its own histogram of the whole picture goes back to step 4 |

What follows is HDR10 with the default settings; the other inputs are compared after it. Each part is explained further down the page.

**1. Capture** (chip)

- The HDMI receiver takes the signal, and the capture block writes each frame to memory. The EDID the box shows the player decides which HDR form arrives.
- With **Scaler** on GPU (default) HDR10 and HDR10+ frames are stored whole, at 10 bits. Dolby Vision keeps its 12 bits.

**2. Hold** (`tonemap.ko`)

- Each frame gets a number and waits in a queue for the length of the **Look-ahead** (default 150 ms: 4 frames at 24 fps). The pixels stay where the capture wrote them.
- The sound is delayed to match.

**3. Measure** (`tonemap.ko`)

- Black bars are left out.
- The picture is sampled at some 130,000 to 173,000 points (2160p), and the brightest of R, G and B at each is counted in a 128-bin histogram, evenly spaced in PQ.
- The same samples are averaged in 16 by 9 zones: the histogram says how much of each brightness there is, the zones where it is.
- The film's metadata is read: HDR10's static figures, HDR10+'s scene figures and curve, Dolby Vision's shot figures, trims and bars.
- The result goes to `vpd`, with the frame's number.

**4. Decide** (`vpd`)

- *The frame's figures.* The peak is the level 99.995% of the samples stay below (**Peak Percentile**); the average is the mean PQ level of the samples that are not black.
- *Cuts.* The zones and histograms of the frames before and after tell a cut from motion, a flash or changing light. Nothing below crosses a cut.
- *The peak to use:* the highest of the frame's own (as far as it lasts three frames), a ramp toward brighter frames ahead, and a slow fall from brighter ones before. What step 7 found the measurement short by is added.
- *The average to use:* the mean over the scene's frames on either side.
- *The curve.* A libplacebo function (**Curve**, default Spline) maps black to that peak onto Display Black to Display Peak. There is no base curve that is adjusted: it is made anew for every frame, at 149 input levels. The same peak and average give the same curve.
- *The gains.* Each is the curve's output divided by its input, in the chip's units.
- *The Governor.* Inside a scene, a level already on the screen changes by at most 3% from one frame to the next. At a cut the gains go as they are.
- The gains go back to `tonemap.ko`, tagged with the frame's number.

**5. Load** (`tonemap.ko`)

- In the vsync that shows a frame, that frame's own gains are written to the chip, so a new scene's curve starts on its first frame.
- If a frame's gains have not come, the newest ones are used. If `vpd` stops, a fixed curve takes over within 2 seconds, so the picture continues.

**6. Apply** (the chip's HDR block)

- Every pixel, at full resolution, is turned into linear R, G and B.
- The brightest of the three looks up a gain in the 149-point table, and all three are multiplied by it, which keeps the hue (**Highlight Colour**).
- A second table encodes the result for the display (**Display Gamma**), with full white at Display Peak.
- With DCI-P3 or BT.709 as the **Video Output Format**, a 3D table then maps the colours into it.

**7. Check** (the chip's HDR block)

- The chip counts a histogram of its own, of the picture being shown, before the gain. It reaches `vpd` about two frames later.
- Samples can miss thin highlights (sparkle, fine lines of light). Where they read the peak short, the difference is added in step 4 for the rest of the scene.

With Look-ahead off, steps 2 and 3 drop out except for the metadata: the chip's histogram is the measurement, and the curve made from one frame applies from the next.

What the other inputs do differently, at the default settings:

| | LLDV | HDR10+ | Dolby Vision, standard (TV-led) |
|---|---|---|---|
| Step 3 samples | A small 12-bit copy | As HDR10 | Pixels of the 12-bit frame |
| Cuts | As HDR10 | From the metadata | From the metadata |
| Peak | As HDR10, capped at the LLDV target | From the metadata | From the metadata |
| Average | Measured | Measured | From the metadata |
| Curve | As HDR10 | The film's own, or one of its form (libplacebo's ST 2094-40) | Dolby's own curve, made by `vpd`, and the film's trims |
| Step 6 | The chip's Dolby block unpacks the 12-bit samples first | As HDR10 | The same, then the film's matrices turn them into R, G and B |
| Step 7's correction | Yes | Not where the peak is from the metadata | No |

The Dolby block is used for that unpacking only; none of its picture processing runs. HDR10+ is mapped as HDR10 where the Look-ahead is too short for its metadata (see HDR10+ below), as it is at the default 150 ms.

The software is in three parts:

| Part | Where it runs | Job |
|---|---|---|
| `tonemap.ko` (`src/tonemap/`) | Kernel module | Steps 2, 3 and 5: holds frames, measures them, reads Dolby Vision and HDR10+ metadata, loads each curve in the vsync that shows its frame |
| `vpd` (`src/vpd/`) | C daemon | Step 4: finds scene cuts, turns measurements into a peak and an average, builds the curve (libplacebo's, Dolby's own or the film's own) |
| `vpapi` (`src/vpapi/`) | Python service, port 80 | Settings, web page, on-screen menu, EDID; writes the active profile to `vpd` |

## Input paths

The player sends whichever HDR form the box's EDID offers and the player prefers. **Setup > Input EDID** decides what is offered: Follow Display (default: a copy of the display's EDID plus the Dolby Vision and HDR10+ choices below), Built-in (up to 4K60, HDR10 and HLG), or Custom (an uploaded file). With Follow Display and an SDR display, the player sends SDR, which passes through; use Built-in or an edited EDID to get HDR from the player.

|  | HDR10 | HDR10+ | Dolby Vision, standard (TV-led) | Dolby Vision LLDV |
|---|---|---|---|---|
| Offered by | Any HDR EDID | HDR10+: Offered (default) | Dolby Vision: Standard and LLDV (default) or Standard only | Dolby Vision: Standard and LLDV (default) or LLDV only |
| Who maps first | Nobody | Nobody | Nobody: the box gets the unmapped master | The player, down to the LLDV target |
| Peak used | Measured | The scene's own figure | The shot's L1 max | Measured, capped at the LLDV target |
| Exact scene cuts | No (detected) | Yes, when the figures change | Yes, when the shot's figures or trims change | No (detected) |
| Extra | Source Peak Limit can cap the peak at MaxCLL or mastering peak | The film's own curve, or one of its form (HDR10+ Curve) | Dolby's own curve (Dolby Vision Curve), trims (L2), letterbox (L5) | Shared, Player maps or Processor maps |
| Needs Look-ahead | No | Yes, about a third of a second or more | No | No |

### HDR10

The base case. Each frame's peak and average are measured from its pixels, smoothed, and cut-detected as described below. The stream's static metadata (MaxCLL, MaxFALL, mastering peak) is read but ignored unless **Source Peak Limit** is set to MaxCLL or Mastering peak; then the measured peak can never go above that figure. Off is the default because many films carry missing or wrong figures.

### HDR10+

The player sends the HDR10 picture plus per-scene dynamic metadata. The box takes the peak from the figure that 99.98% of the scene's pixels stay below, so the peak is known from the scene's first frame and stays steady through it. A change in the figures is a scene cut. A figure at the top of its range means "this much or more", and then the measured peak is used.

Some films also send a tone curve of their own for each scene, made for a display of a named peak: a knee point and a Bezier roll-off (ST 2094-40). **HDR10+ Curve** decides what is done with it:

- **HDR10+ Throughout** (default): those scenes use the film's curve, adapted to Display Peak, instead of **Curve**. A scene that sends none gets a curve of the same form, its knee and roll-off made by libplacebo from the scene's peak and its measured average (the Curve list's ST 2094-40), so the film keeps one kind of curve from scene to scene. The standard leaves those numbers to the display; these are libplacebo's, not any TV maker's.
- **Film's Own**: the film's curve where a scene sends one; Curve for the scenes that do not.
- **As Curve**: Curve everywhere.

Scene Adaptation and Contrast do nothing to a film's own curve. The room the output keeps for a curve's lift toward black follows the curve in use, so Curve has no say in the shadows of a scene it does not map.

The player delivers the figures a few frames after the picture they describe (about a third of a second with one player). The box finds that delay from the cuts and uses Look-ahead to put each scene's figures back on its first frame. With Look-ahead shorter than the delay, which includes the 150 ms default (choose Frames for a longer one), and for the first few scenes after a film starts, the figures are ignored and the picture is mapped as HDR10. The status shows `PQ (HDR10+)`.

### Dolby Vision, standard (TV-led)

The player sends the unmapped 12-bit master picture (I/P/T, or Y/Cb/Cr from a player that sends the film's own format: the metadata's matrices and offsets say which, and the box reads both; packed in an 8-bit container) with Dolby Vision metadata hidden in the lowest chroma bit of every frame. No Dolby software runs on the box. The box reads the metadata from each frame: the colour matrices, L1 (shot min, max, average), L2 (trims), L3 (a 4.0 film's offsets to L1), L5 (letterbox) and L6 (mastering). Hardware converts the picture to linear BT.2020 RGB with those matrices, and from there the HDR10 engine runs, with these differences:

- **Peak and average:** the shot's L1 max, steady through the shot. Dolby's own curve takes the shot's average from L1 too; with Dolby Vision Curve on As Curve the average is measured.
- **Cuts:** a change of the shot's figures (L1) or of its trims is a scene cut. These are the colourist's own shot boundaries.
- **Bars:** L5 names them; they are left out of the measurement.
- **Curve:** with **Dolby Vision Curve** on Dolby's Own (default, Dynamic mode), each shot is mapped with the curve Dolby's own mapping makes from its L1 figures for this display, instead of **Curve** (below).
- **Trims:** with **Dolby Vision Trims** on (default), the colourist's slope, offset and power for a display of a given peak are applied to the curve's output, fully for a display at the trim's peak and less for a brighter one. In a film with black bars (L5) an offset that would raise black is not applied, as in Dolby's own mapping. Saturation gain and chroma weight are applied too. The trims are meant for Dolby's own mapping, which Dolby's Own follows; with Dolby Vision Curve on As Curve they land on a different curve: judge them by eye there.

### Dolby's own curve

The curve is that of content mapping version 2.9; a film made with version 4.0 is mapped with the same curve and its own trims (Limits, below).

The curve passes through three points, the shot's L1 min, average and max (in PQ), used as the film gives them, and is smooth between them:

| Point | Source | Display |
|---|---|---|
| Mid | The shot's average | The average, moved by the two offsets below |
| Top | The shot's max | As far above the mid point as in the shot, at most Display Peak |
| Black | The shot's min | As far below the mid point as in the shot, at least Display Black |

Two offsets move the mid point, each looked up in a table and interpolated:

- **The highlights' pull** lowers it. It grows with the shot's average and with how far the shot's max is above Display Peak, and is never more than that distance. It is nothing for a shot whose average is within about PQ 0.1 of Display Black.
- **The lift of a dark shot** raises it, when the shot's min is below Display Black: by up to the difference, less the brighter the average, and nothing from about PQ 0.1 above Display Black.

So a shot that fits between Display Black and Display Peak is shown as it is, and a shot whose darkest part is well above black keeps its contrast below the average.

Limits:

- **A shot's max below its picture.** The film's figure for a shot's brightest level can be well under what the picture reaches where the bright parts are thin (lines of light, fine sparkle). The curve reaches Display Peak at the film's figure, so those parts come out white. **Dolby Vision Highlights** on From the Picture (default As the Film Says) changes that for the shots it applies to: where a thousandth of the picture or more is brighter than the film's figure, the curve's top is put at the level 99.9 % of the picture stays below. That level is the highest among the shot's frames in the Look-ahead at the shot's first frame, and it is kept to the shot's end: the film's own figures hold for a whole shot, and a level that followed the picture through the shot changed the brightness of everything between the average and the max inside it, with nothing in the film to account for the change. So a part that only becomes brighter than that level later in the shot still comes out white; a longer Look-ahead sees more of each shot. The mid point stays as the film's figures place it, so the shot's average does not move; the part between the average and the brightest level is shown a little darker to make the room. Other shots are mapped exactly as before. It needs Look-ahead.
- **Dim displays.** For a Display Peak below about 94 nits the curve is an extension of the brighter displays', down to about 25 nits, and a straight line on from there. It has no reference to be checked against.
- **Display Black** above 0.1 nits is treated as 0.1 for the lift.
- **Content mapping version 4.0.** A film made with it sends offsets to the shot's figures (L3) and its own trims (L8) beside the 2.9 ones. The box counts the offsets into the shot's min, average and max, without which such a film's average is often a placeholder and the picture far too dark. With **Dolby Vision Trims** on it applies the 4.0 trims and leaves the 2.9 ones alone: slope, offset and power (within the display's own range), mid contrast (the curve's slope at the average), clip trim (moves the shot's max), saturation gain and chroma weight, mixed between the displays the film has trims for. Mid contrast and clip trim need Dolby Vision Curve on Dolby's Own. Trims for a display the box does not know by its number, and the hue and saturation adjustments some films carry for six colours, are not applied.

Brightness and Dark Scene Boost scale the shot's figures as they scale the other curves' peak and average. Shadow Lift and the trims apply on top of it. Scene Adaptation, Contrast and the Curve Shape settings do nothing to it. The room the output keeps for a curve's lift toward black is this curve's own while it is in use, so Curve has no say in its shadows. Static mode uses Curve.

The metadata arrives whole only if the player sends the picture without converting it to 4:2:2. If no frame has valid metadata after 2 seconds, the box asks the player to restart its output, once, then reports the picture as damaged. If frames with metadata stop coming for 2 seconds, the last metadata read stays in use and the status reports `no_metadata` until they come again. Frames without metadata are shown either way (the video layer's own check, which would drop them and black the screen out, is off for such an input). A CoreELEC player needs its own Dolby Vision setting on TV-led.

### Dolby Vision LLDV (low latency)

The player runs its own Dolby mapping, using the film's scene-by-scene data, down to the target peak named in the box's EDID. It sends ordinary 12-bit PQ BT.2020 with no per-frame metadata. The box measures it like HDR10 and maps what remains to the display. **LLDV Tone Mapping** sets the EDID target, which decides how the work is split:

| LLDV Tone Mapping | EDID target | Who does the work |
|---|---|---|
| Shared (default) | Shared Level: 300, 500, 700, 1,000 (default) or 1,500 nits | The player brings the picture to that level using Dolby's metadata; the box maps the rest. Highlights are mapped twice. |
| Player maps | Display Peak (nearest EDID value below it, 93 nits at the lowest) | The player does it all; the box passes it on. |
| Processor maps | 9,434 nits | The player hardly changes the picture; the box does it all. |
| Custom | LLDV Target, any of the 32 values the EDID can hold | Your split. |

The measured peak is capped at the target (with 5% to spare), and in Static mode the target is the source peak. If an HDMI switch or AVR between player and box shows the player an EDID of its own, the player maps to that device's figure instead. The box notices: if the picture stays well above the target, it stops relying on the target until the target changes, and the Dashboard says so. Changing the target, or Display Peak with Player maps, makes the player read the EDID again.

## Measurement

Every frame yields two numbers: a peak and an average, both in PQ. They come from a 128-bin histogram of each pixel's brightest channel, max(R,G,B). The bins are evenly spaced in PQ. This follows libplacebo's own peak detection.

Where the histogram comes from depends on Look-ahead:

- **Look-ahead off:** the SoC's HDR block measures the frame as it is shown. The curve made from it applies from the next frame, so the picture always reacts one frame late.
- **Look-ahead on:** each frame is measured as it is captured, from a spread of samples (below). The curve is ready before the frame is shown. The samples can read the peak short where the bright parts are thin (lines of light, fine sparkle), so the box compares it with the SoC's own measurement of each frame once it has been shown, and adds what the samples missed to the peak for the rest of that scene. A peak taken from the film's metadata needs no such correction. A scene's first few frames are shown before any such measurement of it exists; they get what the film has been short by so far.

What is sampled with Look-ahead on depends on how the frame is stored. For a full 2160p frame:

| Input | What is read | Samples |
|---|---|---|
| HDR10 and HDR10+, **Scaler** on GPU (default) | The stored 10-bit frame, in blocks of 6 by 4 pixels, each averaged to two samples; every other block both ways | About 173,000 |
| Dolby Vision LLDV, and 4:2:2 HDR10 and HDR10+ with **Scaler** on Hardware | A 1280x540 copy the capture makes beside the frame, with its 12 bits; every other pixel pair of every other line | About 173,000 |
| Dolby Vision, standard | Pixels of the stored 12-bit frame itself, not averaged; every eighth pair of every eighth line | About 130,000 |

A 2160p input that is none of these is read from a 960x540 8-bit copy.

**Peak.** The **Peak Percentile** of the histogram (default 99.995%: the brightest 0.005% of pixels are ignored), interpolated inside its bin. It is never taken below a floor of about 92 nits (PQ 0.5) or the display's peak, whichever is lower, so a scene that already fits the display is not compressed.

**Average.** The mean PQ of the pixels above the black cutoff (1% PQ). The curve's knee follows it (Scene Adaptation), and the scene-cut test compares it from frame to frame.

**Mode.** Dynamic (default) uses the measured peak. Static uses **Fixed Source Peak** (1,000, 2,000, 4,000 or 10,000 nits) for every frame, so the curve never changes; for an LLDV input it uses the LLDV target. Most of the settings below apply only in Dynamic.

| Setting | Choices (default) | Effect |
|---|---|---|
| Peak Percentile | 99.0, 99.5, 99.8, 99.9, **99.995**, 100 | Lower ignores more small highlights: brighter picture, more clipping of specular detail. |
| Measure | **Picture (without black bars)**, Picture without the subtitle band, Whole frame | Where the frame is measured. Bars are found automatically on all four sides; subtitles in a bar never count. Without the subtitle band also leaves out the bottom of the picture. |
| Source Peak Limit | **Off**, MaxCLL, Mastering peak | Caps the measured peak at the HDR10 stream's own figure. |
| Highlight Colour | **Preserve hue**, Balanced, Luminance | Also changes what is measured: Luminance and Balanced measure luminance in the look-ahead (see The curve). |

With standard Dolby Vision, the metadata's L5 bars are used instead of the detected ones.

## Smoothing and scene cuts

Within a scene the curve moves slowly; at a cut it jumps straight to the new scene. Frame-to-frame measurements are noisy, and a curve that follows them exactly makes the picture pump. A slow curve, though, would carry one shot's look into the next.

**Smoothing.** Without Look-ahead, the peak and average each pass through a low-pass filter. Each frame moves the smoothed value a share 1 - e^(-1/S) of the way toward the frame's own value, where S is **Smoothing** (5, 10, **20**, 40 or 80 frames). At 20 frames that is about 5% a frame. HDR10+ and Dolby Vision peaks are steady within a shot, so for them smoothing mainly shapes the average.

With Look-ahead on, the curve does not use these filtered values. Its peak and average come from the frames before and after (see What the curve does with the frames ahead), and Smoothing sets how slowly the peak falls after a highlight.

**Detected cuts.** Each frame gets a cut score from 0 to 1: how far its average departs from the smoothed average, scaled by the share of the frame that is not black. The score rises smoothly between two thresholds set by **Scene Cut**:

| Scene Cut | Score starts rising at | Full cut at |
|---|---|---|
| Low | 2% PQ | 6% PQ |
| **Medium** (default) | 1% PQ | 3% PQ |
| High | 0.5% PQ | 1.5% PQ |
| Off | never | never |

The smoothed values are then pulled toward the frame by the score: a score of 1 resets them to the frame's values, 0.5 moves them halfway. These thresholds match libplacebo's scene detection. Off means smoothing only, with no detected cuts.

The average alone never makes a full cut. A frame whose picture changed less than a cut's moves the curve at most that share of the way, so a slow pan or the sky leaving the frame cannot walk the average across the line and snap the curve on an ordinary frame.

**Picture cuts.** A cut to a different picture is a cut whatever its brightness, so two shots alike in average but not in highlights do not ease from one to the other.

- *Without Look-ahead,* a frame is a cut when its histogram is far from the frame before's (half the summed difference of their shares at least 0.2) and the frame before had moved less than half that (a fade moves every frame that far, and is not a cut on every frame). Inside a fade the average makes no cut either: a frame that moved that far after one that did is smoothed like any frame inside a shot.
- *With Look-ahead,* the box knows the frames after each frame too, and also measures the picture's layout: its brightness in 16 by 9 zones. A frame is a cut when the zones changed widely (not a subtitle or one figure moving) and the frames before it are further from the frames after it than either side's frames are from each other, and the picture does not come back within three frames (a flash). A cut through one passing frame (a dark frame, a blur) and a cut into fast motion are found the same way, from the steady frames on one side. Light changing inside a shot keeps the layout, and is not a cut. Measured on ten minutes of *Mad Max: Fury Road* against the disc's own frames: 156 cuts of 156 found and none false, where the histogram test alone found 146, with one false. Then, on five minutes of *Blade Runner 2049* it was not tuned on: 43 of 43, none false. Each frame is decided three frames after it is captured, well before it is shown. The first frames after a gap, and any frame the module did not measure in zones, take the histogram test.

A frame measured over another part of the picture than the frame before it (the black bars found, lost or changed) is not a cut by its histogram or its average: what changed is the area measured, not the picture. With Look-ahead that frame comes without zones, and it and the three frames either side take the histogram test.

**Metadata's scenes.** While a standard Dolby Vision picture sends its shot figures, or an HDR10+ picture its scene figures, those name the cuts, and by default (**Scene Detection in DV/HDR10+** Off) they are the only ones: no cut is detected in the picture, and within a shot or scene the peak and average are smoothed as with Scene Cut Off. On, cuts are also detected as below, inside the metadata's scenes too. Low latency Dolby Vision and HDR10 carry no scenes, and HDR10+ frames go without figures until their delay is learnt; their cuts are always detected.

**Cuts that are always made,** whatever Scene Cut says:

- A change of a Dolby Vision shot's figures or trims (standard Dolby Vision).
- A change of the HDR10+ scene figures, or HDR10+ figures starting or stopping. Changes the box knows to be inside one shot are not cuts.
- A gap in the frames: an HDMI re-sync or a new stream. Nothing carries over from before it.


**Without Look-ahead,** a detected cut takes effect one frame late: the cut frame itself is measured as it is shown, and the reset applies from the next frame. With Look-ahead on, every cut, detected or from metadata, changes the curve on the cut frame itself.

## Look-ahead

Look-ahead holds each frame back before showing it, so the curve for each frame is made knowing what comes next. The default is 150 ms. SDR is held as long as HDR, though it is not tone mapped: the frames ahead are also used to find a change of aspect ratio. With **Processing** on Bypass, or while a controller asks for low latency, nothing is held; nor is an SDR picture that **Auto Low Latency** takes.

**Recommendation: use the deepest Look-ahead your installation allows.** More frames ahead always give the algorithm more to work with: highlights are prepared for over more frames, cuts land exactly, and HDR10+ figures can be put back on their own frames. The limits are the box's memory for the incoming picture (the Dashboard shows the delay actually in use) and lip sync: the sound must be delayed to match, by the box or the AVR. Keep it Off only where delay matters, such as games.

With the box's own 2 to 3 frames, the 150 ms default makes the picture's whole delay about 270 ms at 24 fps and 190 ms at 60 fps. With **Audio** on (the default) the box delays the sound to match. If the sound does not go through the box and the AVR's lip sync stops at 250 ms, choose 50 ms: the whole delay is then about 170 ms or less at every frame rate, but at 24 fps that is a single frame ahead, which prepares for very little. For one that reaches further, 300 ms makes the whole delay about 400 ms at 24 fps and 340 ms at 60 fps. The part of a frame differs from one start of the picture to the next, by up to 42 ms at 24 fps; the Dashboard shows the delay measured now.

| Setting | Choices (default) | Effect |
|---|---|---|
| Look-ahead In | **Time**, Frames | Time keeps one delay at every frame rate, so one lip-sync setting fits everything. Frames looks further ahead, but the delay depends on the frame rate. |
| Look-ahead (Time) | Off, 50, 100, **150**, 200, 250, 300 ms | 150 ms is 4 frames at 24 fps, 9 at 60 fps; 300 ms is 7 and 18. |
| Look-ahead (Frames) | **Off**, 2, 4, 6, 8, 10, 12, 16, 20, 24 | 24 frames is 1 s at 24 fps, 400 ms at 60 fps. |
| Auto Low Latency | **Off**, All Non-HDR, All 2D SDR, 2D SDR BT.709, SDR 60 Hz, SDR Above 24 Hz | Which SDR pictures are shown as they arrive; HDR is held as set. |
| Look-ahead Scene Break | 0.2 to **1.0** | Where look-ahead treats the picture as a new scene (below). |

The frames are held in the box's memory. A length the box cannot hold for the incoming picture is shortened to what fits; a 2160p 4:2:2 picture takes more memory a frame.

**Sound.** The sound must be delayed by as much as the picture, by the box or by the AVR, never both:

- **Sound through the box** (**Audio** On, the default): the box holds the sound back itself, plus **Audio Offset** (-200 to 500 ms) for anything slower or faster downstream. The AVR needs no lip sync.
- **Sound around the box** (player straight to the AVR): set **Audio** to Off and set the AVR's lip sync to the picture's delay, shown on the Dashboard. A controller can set it for you from the box's delay event (see the API), or **Tell the AVR the Delay** lets an AVR with auto lip sync set itself.

### What the curve does with the frames ahead

When a frame leaves the queue to be shown, its curve's peak is the highest of three things, all limited to that frame's scene:

1. **Its own peak,** as far as it lasts. A peak counts at the level it and its neighbours all reach over three frames in a row. A spark, a muzzle flash or a glint lasting one or two frames is not prepared for or carried over, and is shown clipped on its own frames: dimming the picture around it for over a second was worse.
2. **Prepare:** a ramp toward any brighter frame ahead, a flare that bursts into the shot too. With N frames known ahead, the frames counted are those up to R = N - 2 ahead (the last two cannot yet be seen to last three frames), and R = N - 3 where cuts are found in the picture, because the newest three frames may still turn out to be another shot. A highlight d frames ahead counts in proportion 1 - d/(R+1), so the curve rises across the window and reaches the highlight's level on the highlight's first frame. A highlight of three frames or more does not clip on arrival, and the picture before it dims gradually rather than in a step.
3. **Carry over:** after a brighter frame, the peak falls at 0.17 PQ per 8 x Smoothing frames (at Smoothing 20, a fall from about 1,000 to 200 nits takes 160 frames, nearly 7 seconds at 24 frames a second). The fall lasts its full length, however long that is, and stops at the next cut. It is eight times slower than Smoothing alone because the Look-ahead knows where the cuts are, so a shot can keep one look.

The average is the mean over the N frames either side, also within the scene. A frame's curve is tagged with its frame and loaded in the vsync that shows it.

### Look-ahead Scene Break

Preparing and carrying over are right within a shot and wrong across a cut. At a cut, the whole picture changes anyway, so a curve step there is invisible. Look-ahead therefore never prepares or carries over across a scene boundary. **Look-ahead Scene Break** decides where those boundaries are.

Every picture cut (see Smoothing and scene cuts) is a boundary. Every frame also has a cut score from 0 to 1 for its change of average brightness; below 1.0 this setting makes that a boundary too, when the score reaches it:

- **1.0 (default):** picture cuts only.
- **0.5:** also, on Scene Cut Medium, a jump of about 2% PQ or more in average brightness.
- **0.2:** almost any noticeable change.

Metadata cuts and signal gaps are always boundaries.

Example: inside one shot, a door opens onto a 1,000-nit window, raising the average enough to score 0.5. Look-ahead is 10 frames.

- At 1.0 this is not a boundary. The frames before the door opens dim gradually as the curve prepares for the window.
- At 0.5 it is a boundary. The curve switches on the frame the door opens.

Lower values turn changes inside a shot into boundaries: a light switching on, a pan onto a window, an explosion. There the curve steps rather than eases. Highlights of three frames or more still do not clip, because a frame's own peak counts as far as it lasts, but the rest of the picture visibly moves.

### Governor

Whatever the steps above ask for, the curve sent to the hardware changes by at most **Governor** percent from one frame to the next (default 3, 0 to 10, 0: no limit) on a frame that is not a scene boundary. At 3% the picture can double or halve in about a second at 24 frames a second.

- It limits the picture as it is seen: each level's gain times the output's scale and, with Light Modulation, the projector's light when the frame is shown. A curve that only follows the light, or is remade for a new output scale, is not held.
- It limits the levels the frame before showed, up to that frame's peak. Brighter levels, which nothing was shown at, take the new curve at once, so a flare entering is not held back; they are never shown darker than a level below them.
- A gain goes up by at most that percentage and down by at most the same ratio; the saturation sent with a Dolby Vision trim is limited the same way.
- At a boundary (a cut, a Look-ahead Scene Break, a gap in the frames) the curve is taken as it is.
- The engine's own peak and average are not changed by it: held back, the curve catches up at the limit. It works with and without Look-ahead.

## The curve

The curve maps the scene, from black to its smoothed peak, onto the display, from **Display Black** to **Display Peak**. It is built with libplacebo's tone-mapping functions and sampled at the 149 input points of the SoC's gain table, which covers 0 to 10,000 nits. In hardware, each pixel is decoded to linear light and multiplied by the gain looked up for it.

**Display.** Display Peak (20 to 4,000 nits, default 200) is the display's full-white brightness: measure a 10% white window on the **Display** page and enter it. Display Black (0 to 0.1 nits, default 0.005) is its black level. Brightness and the boosts below are for taste; Display Peak should stay at the measured value.

**Curve** (default Spline) picks the function: Spline, BT.2390, BT.2446a, ST 2094-40, ST 2094-10, Reinhard, Mobius, Hable or Clip. Spline, ST 2094-40 and ST 2094-10 place their knee from the scene's average; the others do not. With HDR10+ Curve on Film's Own, HDR10+ scenes that carry their own curve ignore this setting, and with HDR10+ Throughout every HDR10+ scene does; with Dolby Vision Curve on Dolby's Own, so do standard Dolby Vision shots.

### Picture

| Setting | Choices (default) | Effect |
|---|---|---|
| Brightness | -2 to +2 EV in quarter stops (**0**) | Exposure before the curve. +1 doubles the light going in: brighter midtones and shadows, highlights compressed harder. |
| Scene Adaptation | Low, **Medium**, High | How far the knee follows the scene's average brightness. In a scene the curve has to compress, Low gives brighter midtones and High leaves more for the highlights. |
| Contrast | 0 to 1 (**0.5**) | Spline and Reinhard: higher keeps midtone contrast, lower keeps highlight detail. With Spline a fine adjustment: in a scene of 1,000 nits on a 200-nit display, the whole range moves 100 nits from 49 to 52. |
| Shadow Depth | 0 to 100 % in tens (**0**) | How much of the curve's lift toward Display Black is left out. At 0 the shadows are raised to stay above Display Black; at 100 they keep the film's own brightness, and what is darker than Display Black is lost. The spline's midtones also go down slightly (about 3 % at 50 nits); BT.2390's do not. No effect with Display Black at 0, or on Dolby's Own curve. |
| Shadow Lift | 0 to 1 EV in quarter stops (**0**) | Raises the darkest part of the picture: fully below 1 nit, less up to 5 nits, nothing above. For a room or screen that swallows shadows. |
| Dark Scene Boost | **Off**, Low, Medium, High | Brightens scenes whose peak is below Display Peak, by a quarter, half or three quarters of the stops they sit below it (counting at most two stops: at most 1/2, 1 or 1 1/2 EV). The scene keeps its shape and stays below Display Peak, so nothing clips. For dim displays such as projectors. |
| Highlight Colour | **Preserve hue**, Balanced, Luminance | What each pixel is mapped by (below). |

### Highlight Colour

- **Preserve hue:** the gain is looked up by the pixel's brightest channel and applied to all three, so no colour ever clips and hue is kept. Saturated colours come out darker.
- **Luminance:** the gain is looked up by luminance, so saturated colours keep their brightness. A very bright saturated colour can reach the top of a channel and lose some saturation.
- **Balanced:** by luminance, with the curve made for a peak halfway between the two measurements, so fewer colours reach the top.

Luminance and Balanced measure luminance in the look-ahead. With Look-ahead off, their curve is made from Preserve hue's measurements: safe, but darker than it needs to be.

### Curve Shape

These fine-tune libplacebo's constants. Each appears only for the curves it affects.

| Setting | Curves | Range (default) | Effect |
|---|---|---|---|
| Knee Position | Spline, ST 2094-40, ST 2094-10 | 0.2 to 0.6 (**0.4**) | Where the knee sits between black and the scene peak when the average does not place it. The same change brightens one scene and darkens another, depending on the average. |
| Knee Range | Spline, ST 2094-40, ST 2094-10 | Narrow, **Normal**, Wide | How far the knee may move with the scene's average. |
| Highlight Slope | Spline | 0.5 to 3 (**1.5**) | How fast the curve goes from straight, for a scene barely above Display Peak, to fully curved, for one far above. |
| Slope Offset | Spline | 0 to 1 (**0.2**) | The least the curve bends, for a scene barely above Display Peak. |
| BT.2390 Knee | BT.2390 | 0.5 to 2 (**1.0**) | Moves where the roll-off starts; 1.0 is the recommendation's. |
| Mobius Knee | Mobius | 0.1 to 0.9 (**0.3**) | The share of the range left untouched. |

### Per-format additions

- **Dolby Vision Curve** (standard Dolby Vision, default Dolby's Own): Dolby's own curve for each shot replaces Curve. See Input paths.
- **Dolby Vision Highlights** (standard Dolby Vision with Dolby's Own curve, default As the Film Says): From the Picture keeps detail in parts of a shot brighter than the film's own figure for it. See Dolby's own curve, Limits.
- **Dolby Vision Trims** (standard Dolby Vision, default On): the colourist's slope, offset and power applied to the curve's output; saturation gain and chroma weight applied to colour. See Input paths.
- **HDR10+ Curve** (default HDR10+ Throughout): the film's own per-scene curve, adapted to Display Peak, replaces Curve for scenes that carry one; a curve of the same form replaces it for the film's other scenes.

### Light Modulation (projectors)

Off by default. While HDR is tone mapped, the box works out how much light each scene needs and publishes a level for a controller (home automation, a script) to set the projector's laser or iris to. Each frame is then tone mapped for the light the projector reports it is giving. Without reports from a controller, nothing changes.

## Output

After the gain, the picture is re-encoded for the display and, if the display's gamut is smaller than BT.2020, mapped into it. By default the output is SDR in a BT.2020 signal at gamma 2.2, with white at Display Peak.

| Setting | Choices (default) | Effect |
|---|---|---|
| Processing | **On**, Bypass | Bypass sends every picture on as it came, with no tone mapping and no Look-ahead (user guide, Bypass); nothing on this page applies. |
| Video Output Format | **BT.2020**, DCI-P3 (BT.2020 signal), BT.709, HDR10 (BT.2020) | What the display is sent (below) for a picture that is tone mapped. |
| Source Direct (experimental) | **None**, All, Dolby Vision, HDR10+, HDR10, Dolby Vision and HDR10+ | Formats sent on as they came in, with no tone mapping (user guide, Source Direct); nothing on this page applies to them. |
| Display Gamma | **2.2**, 2.4, BT.1886 | SDR outputs only. 2.2 for most TVs; 2.4 for a display calibrated for a dark room, often a projector; BT.1886 is 2.4 adjusted for Display Black. |
| Gamut Mapping | **Perceptual**, Soft clip, Relative, Saturation, Desaturate, Darken, Clip, Matrix (BT.709 only) | DCI-P3 and BT.709 only: how colours outside the target are brought in. |
| Colour Depth | **Automatic**, 8, 10, 12 bits | A depth the link cannot carry is not used. Changing it re-sets the output: the picture blinks. |
| Colour Format | **Automatic**, 4:2:2 | Automatic sends 4:4:4, and 4:2:2 only where 4:4:4 does not fit (2160p at 50 or 60 Hz above 8 bits). 4:2:2 always sends 12-bit 4:2:2. |

**Video Output Format:**

- **BT.2020:** HDR's colours as they are, labelled BT.2020, for a display with a BT.2020 SDR mode that maps them itself.
- **DCI-P3 (BT.2020 signal):** the box maps colours into P3 and sends them in a BT.2020 signal. For a display that accepts BT.2020 but shows about P3, as most projectors do.
- **BT.709:** mapped into BT.709 and sent as BT.709, for a display with no BT.2020 SDR mode.
- **HDR10:** still tone mapped to Display Peak, then sent as PQ BT.2020 with Display Peak and Display Black as the mastering display and Display Peak as MaxCLL. Set Display Peak to what the display's HDR mode really reaches, so the display has nothing left to tone map. Display Gamma does not apply.

**Gamut Mapping** uses libplacebo's functions through a 3D table of 17 points an axis on the output signal. Colours that fit come out within 2% with DCI-P3, about 3% with BT.709, with the most saturated further off. Perceptual moves all colours a little so saturated ones keep their differences. Soft clip and Relative leave colours inside alone and bring those outside to the edge with their hue. Saturation stretches to the edge. Desaturate and Darken go toward white or black. Clip cuts each channel. Matrix (BT.709 only) uses the chip's own conversion with no table: exact inside BT.709, cut off outside.

The output follows the input's frame rate, at the input's resolution or the largest the display offers at that rate.

## Settings reference

Every setting that changes the tone mapping, in pipeline order. Profile settings belong to the active profile; Setup settings apply to the whole box. "All" means HDR10, HDR10+, standard Dolby Vision and LLDV.

| Setting | Where | Default | Stage | Inputs |
|---|---|---|---|---|
| Input EDID | Setup | Follow Display | Input | all |
| Dolby Vision | Setup | Standard and LLDV | Input | Dolby Vision |
| LLDV Tone Mapping | Setup | Shared | Input | LLDV |
| Shared Level | Setup | 1,000 nits | Input | LLDV |
| LLDV Target | Setup | (Custom only) | Input | LLDV |
| HDR10+ | Setup | Offered | Input | HDR10+ |
| Processing | Setup | On | Whole pipeline | all |
| Look-ahead In | Setup | Time | Look-ahead | all |
| Look-ahead | Setup | 150 ms | Look-ahead | all |
| Auto Low Latency | Setup | Off | Look-ahead | SDR |
| Audio, Audio Offset | Setup | On, 0 ms | Look-ahead (sound delay) | all |
| Mode | Profile | Dynamic | Measurement | all |
| Fixed Source Peak | Profile | 1,000 nits | Measurement (Static) | all but LLDV, which uses its target |
| Peak Percentile | Profile | 99.995 | Measurement | all; HDR10+ and Dolby Vision use the shot's figure when present |
| Measure | Profile | Picture (without black bars) | Measurement | all; standard Dolby Vision uses L5 bars |
| Source Peak Limit | Profile | Off | Measurement | HDR10, HDR10+ |
| Smoothing | Profile | 20 frames | Smoothing, Look-ahead fall | all |
| Scene Cut | Profile | Medium | Scene cuts | all |
| Look-ahead Scene Break | Profile | 1.0 | Look-ahead | all |
| Governor | Profile | 3% | Look-ahead (Governor) | all |
| Display Peak | Profile | 200 nits | Curve | all |
| Display Black | Profile | 0.005 nits | Curve | all |
| Curve | Profile | Spline | Curve | all |
| HDR10+ Curve | Profile | HDR10+ Throughout | Curve | HDR10+ |
| Brightness | Profile | 0 EV | Curve | all |
| Scene Adaptation | Profile | Medium | Curve | all |
| Contrast | Profile | 0.5 | Curve | all |
| Shadow Depth | Profile | 0 % | Curve | all but Dolby's Own |
| Shadow Lift | Profile | 0 EV | Curve | all |
| Dark Scene Boost | Profile | Off | Curve | all |
| Highlight Colour | Profile | Preserve hue | Measurement and curve | all |
| Knee Position, Knee Range | Profile | 0.4, Normal | Curve | all |
| Highlight Slope, Slope Offset | Profile | 1.5, 0.2 | Curve (Spline) | all |
| BT.2390 Knee, Mobius Knee | Profile | 1.0, 0.3 | Curve | all |
| Dolby Vision Curve | Profile | Dolby's Own | Curve | standard Dolby Vision |
| Dolby Vision Highlights | Profile | As the Film Says | Curve | standard Dolby Vision |
| Dolby Vision Trims | Profile | On | Curve | standard Dolby Vision |
| Video Output Format | Profile | BT.2020 | Output | all |
| Display Gamma | Profile | 2.2 | Output | all |
| Gamut Mapping | Profile | Perceptual | Output | all |
| Colour Depth, Colour Format | Profile | Automatic, Automatic | Output | all |
| Light Modulation | Setup | Off | Curve | all |
