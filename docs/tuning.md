# Tuning the tone mapping to taste

The defaults are a good place to stay. This page is for when something about the picture bothers you: find it in the table, change one setting, and look again. What each setting does inside the engine is in [Tone mapping, end to end](tone-mapping.md).

## Before you tune

Get these right first. They describe your equipment, and a wrong one looks like a taste problem.

1. **Display Peak**: measure it (**Display** page, 10% white window) and enter the reading. Too high gives a dim picture, too low a bright one with less highlight detail. Do not use it to adjust brightness; that is what Brightness is for.
2. **Display Black** and **Display Gamma**: what your display really has and is set to. A wrong gamma shifts all the shadows and midtones.
3. **Target Colour Space**: what your display accepts.
4. **Look-ahead**: as long as your installation allows. With it Off, highlights that appear inside a shot can clip for a moment, and Dolby Vision Highlights and the HDR10+ curves do not work.

## How to compare

- **Copy your profile** and change the copy. Switch between the two to compare. You can always go back.
- **Change one thing at a time.** Undo (**Tune**) takes back up to 20 changes.
- **Pause on a frame** to judge brightness and highlights. Wait for the player's pause display to disappear first: it is part of the picture and is measured with it. A change shows after about the Look-ahead's length.
- **Play the scene** to judge anything under "Movement". A paused frame cannot show it.
- **Use at least three scenes:** a dark interior, a normal daylight scene, and one with very bright highlights (sun, fire, explosions). A setting that helps one can hurt another.
- **Compare** on the Dashboard is something else: it shows the picture without tone mapping for 30 seconds.

## What bothers you?

| The picture | Try first | Then |
|---|---|---|
| Too dark overall | Brightness +0.25 to +0.5 | Curve: BT.2390 |
| Too bright or washed out | Brightness -0.25 | Curve: Spline, if you changed it |
| Dark in scenes with bright highlights, fine otherwise | Scene Adaptation: Low | Curve: BT.2390 or ST 2094-40 |
| Dark only in dark scenes | Dark Scene Boost: Low | Medium |
| Shadow detail lost | Shadow Lift 0.25 | Check Display Gamma and Display Black |
| Blacks look raised or grey | Shadow Depth 50% | Shadow Lift 0; check Display Black |
| Highlights flat, lacking detail | Curve: Spline, if you changed it | Scene Adaptation: High |
| Small highlights burn out to white | Peak Percentile 99.995 or 100 | Source Peak Limit: Off |
| Same, in Dolby Vision | Dolby Vision Highlights: From the Picture | A longer Look-ahead |
| A few tiny sparkles darken the whole scene | Peak Percentile 99.9 | 99.8 |
| Bright saturated colours too dark | Highlight Colour: Balanced | Luminance |
| Brightness visibly moves inside a shot | Governor 1 or 2 | Smoothing 40 |
| Stays dark too long after a highlight | Smoothing 10 | |

## The settings that matter most

The figures here are for a display of 200 nits and Spline with everything else at its default. "A bright scene" is one with a 1,000-nit peak and an average of 8 nits.

### Curve

The biggest choice. Each curve divides your display's range between the midtones and the highlights in its own way. What a film's level comes out as, in nits:

| Curve | 10 nits, bright scene | 100 nits, bright scene | 500 nits, bright scene | 100 nits, scene with a 4,000-nit peak | 50 nits, scene that fits the display |
|---|---|---|---|---|---|
| **Spline** (default) | 7 | 50 | 139 | 33 | 51 |
| ST 2094-10 | 7 | 59 | 158 | 43 | 52 |
| ST 2094-40 | 8 | 66 | 185 | 48 | 54 |
| BT.2390 | 10 | 86 | 185 | 61 | 50 |
| Mobius | 10 | 92 | 180 | 91 | 50 |
| Reinhard | 11 | 80 | 171 | 70 | 80 |
| Hable | 5 | 45 | 144 | 32 | 61 |
| BT.2446a | 5 | 41 | 143 | 19 | 72 |
| Clip | 10 | 100 | 200 | 100 | 50 |

- **Spline** keeps the most separation in the highlights and gives up midtone brightness for it.
- **BT.2390** keeps the midtones close to the film and squeezes the highlights harder. The one to try if Spline is too dark for you.
- **ST 2094-40** and **ST 2094-10** sit between the two.
- **Mobius** goes further than BT.2390, most of all with very bright films.
- **Reinhard**, **Hable** and **BT.2446a** also brighten scenes that already fit your display.
- **Clip** does not roll off: everything above Display Peak is white. Useful for comparing, not for films.

### Brightness

Exposure before the curve. In the bright scene, 100 nits comes out at 42 with -0.5, 50 with 0, 60 with +0.5 and 70 with +1. Highlights are compressed harder to make room, and no more of them clip. Steps of 0.25 are enough to see.

### Scene Adaptation

How far the curve follows the scene's average. **Low** gives brighter midtones in scenes the curve has to compress, and squeezes the highlights more. **High** does the opposite. Scenes that fit your display hardly change.

### Peak Percentile

How many of the brightest pixels are ignored when the peak is measured. Lower gives a brighter picture and more clipping of small highlights. 99.995 ignores almost none; 99.9 is a clear step; below 99.8 large highlights begin to go.

### Dark Scene Boost

Brightens only scenes whose peak is below Display Peak. For a scene with a 60-nit peak, 10 nits comes out at 14 with Low, 19 with Medium and 26 with High. Nothing clips, but night scenes look less like night. Meant for dim displays.

### Shadows

- **Shadow Lift** raises what is below 1 nit, less up to 5 nits, and nothing above. At 0.5, a level of 0.5 nits comes out about 40% brighter.
- **Shadow Depth** is the other direction: it leaves out the curve's own lift toward Display Black. Deeper shadows, with the very darkest detail lost.

Use one or the other, not both.

### Highlight Colour

Preserve hue never clips a colour, but bright saturated colours (neon, fire, brake lights) come out darker. Balanced brings some of that brightness back, Luminance more, at the risk of losing some saturation at the very top.

## Settings that change little

**Contrast**, **Highlight Slope** and **Slope Offset** are fine adjustments of Spline. In the bright scene, moving Contrast all the way from 0 to 1 takes 100 nits from 49 to 52. With a 4,000-nit peak it is a little more: 30 to 36. Leave them until the settings above are where you want them.

**Knee Position** has no single direction: with the same change, one scene gets brighter and another darker, depending on its average. **Knee Range** limits how far that goes. Best left alone.

## Movement

These decide how the curve changes over time, not how it looks on a still.

- **Governor** (3%): the most the picture may change from one frame to the next inside a shot. Lower is steadier and slower to catch up. It is per frame, so a 60 fps picture may change 2.5 times faster than a 24 fps one at the same value.
- **Smoothing** (20 frames): with Look-ahead, how slowly the picture brightens back after a highlight has gone. At 20 a fall from 1,000 to 200 nits takes nearly 7 seconds at 24 fps; 10 halves that, 40 doubles it.
- **Scene Cut**, **Scene Detection in DV/HDR10+** and **Look-ahead Scene Break**: leave at the defaults unless cuts themselves look wrong.

The **Recorder** page can replay the same recorded frames with new settings and plot the difference.

## Which settings work with which input

Some settings do nothing for some films, because the film brings its own curve.

| Setting | HDR10, LLDV | HDR10+ | Dolby Vision, standard |
|---|---|---|---|
| Curve | Yes | No | No |
| Scene Adaptation | Yes | Only scenes without their own curve | No |
| Contrast, Highlight Slope, Slope Offset | Yes | No | No |
| Brightness, Dark Scene Boost, Shadow Lift | Yes | Yes | Yes |
| Shadow Depth | Yes | Yes | No |
| Peak Percentile | Yes | Only without the film's figures | No |
| Governor | Yes | Yes | Yes |

This is with HDR10+ Curve and Dolby Vision Curve at their defaults. To have your own Curve used for those films too, set them to **As Curve**. You then lose what the film's own curve or Dolby's mapping does for each scene.

**Dolby Vision only:**

- **Dolby Vision Highlights**: From the Picture keeps detail in parts brighter than the film's own figure. Those shots are a little darker between their average and their peak.
- **Dolby Vision Trims**: the colourist's corrections for dimmer displays. Leave on.

**LLDV only:** the player maps the picture before the box does. If highlights look flat whatever you do here, raise **Shared Level** (**Setup > Input EDID**), so that the player leaves more of the work to the box.

## Starting points

Copy your profile, make these changes, and adjust from there. Everything not named stays at its default.

| | Brighter picture | Highlight detail first | Dim projector | Bright room |
|---|---|---|---|---|
| Curve | BT.2390 | Spline | Spline | BT.2390 |
| Brightness | 0 | 0 | +0.25 | +0.5 |
| Scene Adaptation | (no effect) | High | Low | (no effect) |
| Dark Scene Boost | Off | Off | Low | Medium |
| Shadow Lift | 0 | 0 | 0 | 0.5 |
| Dolby Vision Highlights | As the Film Says | From the Picture | As the Film Says | As the Film Says |

These are suggestions to start from, not measured optimums.

## If you get lost

Undo, switch back to the profile you copied, or make a new one with the defaults: Curve Spline, Brightness 0, Scene Adaptation Medium, Contrast 0.5, Shadow Lift 0, Shadow Depth 0%, Dark Scene Boost Off, Highlight Colour Preserve hue, Peak Percentile 99.995, Smoothing 20, Scene Cut Medium, Governor 3%. Keep your own Display Peak, Display Black and Display Gamma.
