#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""vpapi - SymphonyVP's settings store, HTTP API and web UI server.

The box is the store: /storage/symphonyvp/settings.json (schema-versioned,
written atomically, the previous good copy kept as settings.json.prev). The
active profile is turned into vpd's engine file (/run/symphonyvp/engine.conf),
which vpd re-reads on change; vpd's live state (/run/symphonyvp/status.json)
is served as /api/status and streamed as Server-Sent Events on /api/live.

Every setting the UIs show comes from /api/schema, so any client (the web UI,
a remote control app, a home-automation driver) draws itself from the box's
own description. API reference: docs/api.md.

  vpapi.py [--port 80] [--settings FILE] [--run-dir DIR] [--web DIR]
"""
import argparse
import copy
import gzip
import io
import subprocess
import tarfile
import tempfile
import traceback
import zlib
import json
import math
import os
import re
import socket
import socketserver
import sys
import threading
import time
import uuid
import urllib.parse
from http import HTTPStatus

import avrdelay
import edid as edidlib
import edidedit
import fonts
import jvclight
import remote
import scalefilter
import sdrmap
import tvpower
import vpupdate
from http.server import BaseHTTPRequestHandler

API_VERSION = 1
SCHEMA_VERSION = 1
# Look-ahead: the box holds at most LOOKAHEAD_MAX_FRAMES (vdin0's buffers, kernel
# patch 0005), so a time is at most what that holds at 60 Hz.
LOOKAHEAD_MAX_FRAMES = 24
# The held frames stay in vdin0's buffers, which also needs this many for its
# writer and the video layer (measured 2026-12-05: 15 buffers hold 10 frames
# smoothly and not 12; with too few vdin drops frames). The buffers it gets
# depend on the input: a 2160p one through the 12-bit tunnel is 3 bytes a
# pixel, 2.5 otherwise, out of the same pool. vpin reports the count at each
# capture start (run_dir/vdin_buffers) and no more frames are held than fit.
LOOKAHEAD_SPARE_BUFFERS = 5
# At most what fits at every rate: 300 ms is 18 frames at 60 Hz, and a 2160p
# input through the 12-bit tunnel leaves room for 21 (26 buffers).
LOOKAHEAD_MS = (0, 50, 100, 150, 200, 250, 300)
# The picture leaves the box its look-ahead plus this many output frames after
# it starts arriving (capture and display), for a rate not being played. The
# delay of the input playing is measured, not worked out: tonemap.ko's
# taken_us, a frame's arrival starting (vdin's stamp) to the video layer
# taking it, which matched the picture's arrival at a second box downstream
# within 1 ms (2026-12-18, 6 starts at 23.976 and 60). With frames held it is
# 2 frames and a part of one, the output's phase to the input, new when the
# output starts: measured 2026-12-27 at 1, 4, 7 and 24 frames held at 23.976
# (2160p HDR10, 5 starts: 2.2 to 3.0 frames; 150 ms: 260-291 ms) and at 3, 9
# and 18 at 60 Hz (2.3 to 2.4; 150 ms: 188-189 ms). (3 to 4 frames was
# measured with none held, which since goes out another way, below.)
PICTURE_BOX_FRAMES = 2.5
# With no look-ahead (Low Latency, Bypass) every frame is shown as it is
# captured (vpin: vdin's skip_vf_num 0 and its game mode 2, tonemap.ko's
# early): the 4 ms the output's clock is held behind the input's
# (lock_lead_us). Measured 2026-12-24 at 60 Hz: 4.6 ms (56.4 ms before; 20.7 ms
# while the clock is not held yet, or the rates differ: a frame more).
PICTURE_BOX_LEAD_MS = 4
# the measured delay is taken up when it moves this much (it wavers by 1 ms)
PICTURE_LIVE_STEP_MS = 2
LOOKAHEAD_RATE = 24                    # the rate assumed before any input is seen
SDR_READINGS = 3                       # an input is SDR once it has read so this many times in a row, a second apart
# The delay told in the EDID with Delay Told on Follow Frame Rate is worked out
# from the input (its rate, and whether Auto Low Latency takes it), and a new
# figure announces the input again, which takes the input away for a few
# seconds. Worked out meanwhile, or before the input is known for what it is
# again (SDR_READINGS), the figure was another one, which announced the input
# again: once a minute, for ever (a 60 Hz SDR input with Auto Low Latency
# behind an AVR). It is only worked out once the input has been there this long.
INPUT_STEADY_S = SDR_READINGS + 2
# Defaults changed for boxes already set up, each applied once to a settings
# store that has not had it (Store._valid; the store's `defaults_applied`
# lists those it has). scaling_custom (2026-12, user: "Default to custom with
# the highest quality enabled on the next release. Releases after that will
# honor the existing preferences"; then "Custom with highest quality should be
# enabled but also so should gpu"): the GPU scaler, and the box's own filters in
# place of the chip's choice, at the sharpness that measured most accurate
# (user, later: "You need to measure"; 6 down and 5 across, 2026-12-24).
NEW_DEFAULTS = {'scaling_custom': {'scaler': 'gpu', 'scaling': 'custom', 'scaling_sharpness_v': 6,
                                   'scaling_sharpness_h': 5}}
GPU_SCALER_FRAMES = 4                  # the look-ahead the GPU scaler needs, in frames (tonemap.ko's GS_AHEAD + 1)
# vpaudio never holds the sound for less (src/vpaudio/logic.h, VA_DELAY_MIN_MS)
AUDIO_DELAY_MIN_MS = 20

# ---- the settings model ------------------------------------------------------
# Only what the engine does today. Each entry: key, type, label, group,
# default, and either choices (value, label) or min/max/step (+ stops for
# remote-style UIs).

CURVES = [('spline', 'Spline'), ('bt2390', 'BT.2390'), ('bt2446a', 'BT.2446a'),
          ('st2094-40', 'ST 2094-40'), ('st2094-10', 'ST 2094-10'), ('reinhard', 'Reinhard'),
          ('mobius', 'Mobius'), ('hable', 'Hable'), ('clip', 'Clip')]
KNEE_CURVES = ['spline', 'st2094-40', 'st2094-10']     # the curves whose knee follows the scene (libplacebo)
PEAK_STOPS = [20, 30, 40, 48, 60, 70, 80, 90, 100, 120, 150, 200, 250, 300, 400, 500, 600, 800, 1000, 1500, 2000, 4000]

PROFILE_SCHEMA = [
    {'key': 'display_peak', 'group': 'DISPLAY', 'label': 'Display Peak', 'type': 'number',
     'unit': 'nits', 'min': 20, 'max': 4000, 'step': 1, 'stops': PEAK_STOPS, 'default': 200,
     'help': 'How bright the display is with a full white signal. White in the output.'},
    {'key': 'display_black', 'group': 'DISPLAY', 'label': 'Display Black', 'type': 'choice',
     'unit': 'nits', 'choices': [[v, str(v)] for v in (0, 0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1)],
     'default': 0.005},
    {'key': 'display_gamma', 'group': 'DISPLAY', 'label': 'Display Gamma', 'type': 'choice',
     'choices': [['2.2', '2.2'], ['2.4', '2.4'], ['bt1886', 'BT.1886']], 'default': '2.2',
     'when': {'output_mode': ['sdr2020', 'sdr2020_p3', 'sdr709']},
     'help': 'The gamma the display is set to. 2.2: most TVs in their usual modes. 2.4: '
             'a display calibrated for a dark room, often a projector. BT.1886: 2.4 adjusted '
             'for the display\'s black level (uses Display Peak and Display Black).'},
    {'key': 'curve', 'group': 'PICTURE', 'label': 'Curve', 'type': 'choice',
     'choices': [list(c) for c in CURVES], 'default': 'spline'},
    {'key': 'hdr10plus_curve', 'group': 'PICTURE', 'label': 'HDR10+ Curve', 'type': 'choice',
     'choices': [['hdr10plus', 'HDR10+ Throughout'], ['film', "Film's Own"], ['curve', 'As Curve']],
     'default': 'hdr10plus',
     'help': "Some HDR10+ films send a tone curve of their own for each scene, made for a display "
             "of a named peak. Film's Own: those scenes are mapped with it, adapted to this "
             "display's peak, in place of Curve above (Scene Adaptation and Contrast shape that "
             'one, so they do nothing there); scenes without one, and every other input, are '
             'mapped with Curve. HDR10+ Throughout: the same, and an HDR10+ scene that sends no '
             "curve gets one of the same form (a knee and a roll-off made from the scene's peak "
             'and average: the ST 2094-40 curve), so the film keeps one kind of curve from scene '
             'to scene; Curve is then for other inputs. Both take a Look-ahead of about half a '
             'second (the film\'s figures reach the box after the picture and are put back on '
             'their own frames); with less, Curve is used. As Curve: Curve for everything.'},
    {'key': 'dv_curve', 'group': 'PICTURE', 'label': 'Dolby Vision Curve', 'type': 'choice',
     'choices': [['dolby', "Dolby's Own"], ['curve', 'As Curve']], 'default': 'dolby',
     'when': {'mode': 'dynamic'},
     'help': "A Dolby Vision film sent display-led (not low latency) names each shot's darkest, "
             "average and brightest level. Dolby's Own: each shot is mapped with the curve Dolby's "
             "own mapping makes from those levels for this display, in place of Curve above "
             '(Scene Adaptation, Contrast and the Curve Shape settings do nothing there). '
             'As Curve: Curve for everything.'},
    {'key': 'dv_highlights', 'group': 'PICTURE', 'label': 'Dolby Vision Highlights', 'type': 'choice',
     'choices': [['film', 'As the Film Says'], ['picture', 'From the Picture']], 'default': 'film',
     'when': {'mode': 'dynamic', 'dv_curve': 'dolby'},
     'help': "Dolby's Own curve brings each shot's brightest level, as the film names it, to Display "
             'Peak. Some shots have parts brighter than that level (thin lines of light, fine '
             'sparkle), and those come out white. From the Picture: where a thousandth of the '
             "picture or more is brighter than the film's level, the curve reaches Display Peak at "
             "the picture's own level instead, so those parts keep their detail. Such a shot is "
             'then a little darker between its average and its brightest level; its average does '
             "not move. The level is found in the shot's first frames, as far as the Look-ahead "
             'reaches, and kept for the whole shot, so nothing changes brightness inside a shot; '
             'parts that only become that bright later in the shot still come out white. Needs '
             'Look-ahead; a longer one sees more of each shot.'},
    {'key': 'brightness', 'group': 'PICTURE', 'label': 'Brightness', 'type': 'number',
     'unit': 'EV', 'min': -2, 'max': 2, 'step': 0.25, 'default': 0,
     'help': 'Exposure before the curve, in stops.'},
    {'key': 'knee', 'group': 'PICTURE', 'label': 'Scene Adaptation', 'type': 'choice',
     'choices': [['low', 'Low'], ['medium', 'Medium'], ['high', 'High']], 'default': 'medium',
     'help': "How far the curve's knee follows the scene's average brightness (libplacebo knee adaptation)."},
    {'key': 'contrast', 'group': 'PICTURE', 'label': 'Contrast', 'type': 'number',
     'min': 0, 'max': 1, 'step': 0.1, 'default': 0.5, 'when': {'curve': ['spline', 'reinhard']},
     'help': 'Spline and Reinhard curves: higher keeps midtone contrast, lower keeps highlight detail.'},
    {'key': 'shadow_lift', 'group': 'PICTURE', 'label': 'Shadow Lift', 'type': 'number',
     'unit': 'EV', 'min': 0, 'max': 1, 'step': 0.25, 'default': 0,
     'help': 'Raises the darkest part of the picture, in stops: in full below 1 nit, less up to 5 nits, '
             'nothing above. For a room or screen that swallows shadow detail.'},
    {'key': 'shadow_depth', 'group': 'PICTURE', 'label': 'Shadow Depth', 'type': 'number',
     'unit': '%', 'min': 0, 'max': 100, 'step': 10, 'default': 0,
     'help': 'A curve lifts the shadows to keep them above Display Black. This is how much of that lift '
             'is left out: 0 all of it stays, 100 none, so shadows keep the brightness the film gives '
             'them and what is darker than Display Black is lost. Nothing with Display Black at 0, and '
             "nothing to a Dolby Vision picture on Dolby's Own curve."},
    {'key': 'highlight_colour', 'group': 'PICTURE', 'label': 'Highlight Colour', 'type': 'choice',
     'choices': [['hue', 'Preserve hue'], ['balanced', 'Balanced'], ['luminance', 'Luminance']],
     'default': 'hue',
     'help': 'What a pixel is tone mapped by. Preserve hue: its brightest colour channel, so no colour '
             'ever clips, and saturated colours come out darker. Luminance: its brightness as the eye '
             'sees it, so saturated colours keep their brightness; a very bright saturated colour can '
             'reach the top of a channel and lose saturation there. Balanced: luminance, with the curve '
             'made for a peak half way between the two. Luminance and Balanced measure the picture '
             'in the look-ahead: with Look-ahead off they are tone mapped by luminance with the '
             'measurements of Preserve hue.'},
    {'key': 'dark_boost', 'group': 'PICTURE', 'label': 'Dark Scene Boost', 'type': 'choice',
     'choices': [['off', 'Off'], ['low', 'Low'], ['medium', 'Medium'], ['high', 'High']], 'default': 'off',
     'help': 'Brightens scenes whose brightest part is below Display Peak, the more the darker the scene '
             '(at most half a stop, one stop, one and a half stops). The scene keeps its shape and never '
             'reaches Display Peak, so nothing clips. Scenes at or above Display Peak are not changed.'},
    {'key': 'knee_position', 'group': 'CURVE SHAPE', 'label': 'Knee Position', 'type': 'number',
     'min': 0.2, 'max': 0.6, 'step': 0.05, 'default': 0.4, 'when': {'curve': KNEE_CURVES},
     'help': "Where the curve's knee sits between black and the scene's peak when the scene's average "
             'does not place it (libplacebo knee_default). Lower: the highlights get more of the range.'},
    {'key': 'knee_range', 'group': 'CURVE SHAPE', 'label': 'Knee Range', 'type': 'choice',
     'choices': [['narrow', 'Narrow'], ['normal', 'Normal'], ['wide', 'Wide']], 'default': 'normal',
     'when': {'curve': KNEE_CURVES},
     'help': "How far the knee may follow the scene's average brightness (libplacebo knee_minimum and "
             'knee_maximum: 0.2-0.7, 0.1-0.8, 0.05-0.9 of the range).'},
    {'key': 'highlight_slope', 'group': 'CURVE SHAPE', 'label': 'Highlight Slope', 'type': 'number',
     'min': 0.5, 'max': 3, 'step': 0.25, 'default': 1.5, 'when': {'curve': 'spline'},
     'help': 'Spline curve only: how fast the curve moves from straight (a scene barely above Display Peak) '
             'to fully curved (far above it) (libplacebo slope_tuning).'},
    {'key': 'slope_offset', 'group': 'CURVE SHAPE', 'label': 'Slope Offset', 'type': 'number',
     'min': 0, 'max': 1, 'step': 0.05, 'default': 0.2, 'when': {'curve': 'spline'},
     'help': 'Spline curve only: the least the curve bends, for a scene barely above Display Peak '
             '(libplacebo slope_offset).'},
    {'key': 'bt2390_knee', 'group': 'CURVE SHAPE', 'label': 'BT.2390 Knee', 'type': 'number',
     'min': 0.5, 'max': 2, 'step': 0.1, 'default': 1.0, 'when': {'curve': 'bt2390'},
     'help': 'BT.2390 curve only: moves the point where the roll-off starts; 1.0 is the '
             'recommendation\'s (libplacebo knee_offset).'},
    {'key': 'mobius_knee', 'group': 'CURVE SHAPE', 'label': 'Mobius Knee', 'type': 'number',
     'min': 0.1, 'max': 0.9, 'step': 0.05, 'default': 0.3, 'when': {'curve': 'mobius'},
     'help': 'Mobius curve only: the share of the range below which the picture is left as it is '
             '(libplacebo linear_knee).'},
    {'key': 'mode', 'group': 'DYNAMICS', 'label': 'Mode', 'type': 'choice',
     'choices': [['dynamic', 'Dynamic'], ['fixed', 'Static (fixed source peak)']], 'default': 'dynamic'},
    {'key': 'fixed_source_peak', 'group': 'DYNAMICS', 'label': 'Fixed Source Peak', 'type': 'choice',
     'unit': 'nits', 'choices': [[v, str(v)] for v in (1000, 2000, 4000, 10000)], 'default': 1000,
     'when': {'mode': 'fixed'}},
    {'key': 'peak_percentile', 'group': 'DYNAMICS', 'label': 'Peak Percentile', 'type': 'choice',
     'choices': [[v, str(v)] for v in (99.0, 99.5, 99.8, 99.9, 99.995, 100.0)], 'default': 99.995,
     'when': {'mode': 'dynamic'}},
    {'key': 'smoothing', 'group': 'DYNAMICS', 'label': 'Smoothing', 'type': 'choice', 'unit': 'frames',
     'choices': [[v, str(v)] for v in (5, 10, 20, 40, 80)], 'default': 20, 'when': {'mode': 'dynamic'}},
    {'key': 'scene_cut', 'group': 'DYNAMICS', 'label': 'Scene Cut', 'type': 'choice',
     'choices': [['off', 'Off'], ['low', 'Low'], ['medium', 'Medium'], ['high', 'High']],
     'default': 'medium', 'when': {'mode': 'dynamic'},
     'help': 'How readily a jump in scene brightness resets the smoothing. A cut to a different '
             'picture always does. Off: nothing does; the peak is always smoothed.'},
    {'key': 'meta_scene_detect', 'group': 'DYNAMICS', 'label': 'Scene Detection in DV/HDR10+',
     'type': 'choice', 'choices': [['off', 'Off'], ['on', 'On']], 'default': 'off',
     'when': {'mode': 'dynamic'},
     'help': "A Dolby Vision (display-led) or HDR10+ film names its own shots or scenes: the "
             "colourist's cuts. Off: those are the only cuts while the film sends them; within one "
             'the picture is smoothed, as with Scene Cut Off. On: cuts are also found in the picture, '
             'as Scene Cut decides, inside the film\'s scenes too. Low latency Dolby Vision and HDR10 '
             'name none: their cuts are always found in the picture.'},
    {'key': 'peak_limit', 'group': 'DYNAMICS', 'label': 'Source Peak Limit', 'type': 'choice',
     'choices': [['off', 'Off'], ['maxcll', 'MaxCLL'], ['mastering', 'Mastering peak']], 'default': 'off',
     'when': {'mode': 'dynamic'},
     'help': "The measured peak is never taken above the film's own figure: MaxCLL (its brightest "
             'pixel) or the peak of the display it was mastered on, as the source sends them. Off '
             'trusts the measurement alone: the figures are missing or wrong on many discs.'},
    {'key': 'dv_trims', 'group': 'DYNAMICS', 'label': 'Dolby Vision Trims', 'type': 'choice',
     'choices': [['off', 'Off'], ['on', 'On']], 'default': 'on',
     'help': "A Dolby Vision film sent display-led (not low latency) can carry the colourist's trims: "
             'a slope, an offset and a power for a display of a given peak, shot by shot. On applies '
             "them to the curve's output, whole for a display at the trim's own peak and less for a "
             'brighter one. The trims\' saturation gain is applied too: a little more or less colour, '
             'less of it the brighter the display. They were made for Dolby\'s own mapping, not this '
             'one, so judge the result by eye. The trims\' chroma weight is applied as well: '
             'saturated colours a little brighter or darker, greys as they are, again less of it the '
             'brighter the display. A film made with content mapping 4.0 gets its own trims. '
             'Off: the curve alone.'},
    {'key': 'lookahead_cut', 'group': 'DYNAMICS', 'label': 'Look-ahead Scene Break', 'type': 'number',
     'min': 0.2, 'max': 1, 'step': 0.1, 'default': 1.0, 'when': {'mode': 'dynamic'},
     'help': 'With Look-ahead: how strong a change of brightness must be for the frames after it to '
             'count as a new scene, which the curve does not prepare for or carry over. 1.0: a full '
             'scene cut only (as Scene Cut decides it). Lower: smaller changes break the scene too, so '
             'the curve follows them at once and stops easing across them.'},
    {'key': 'governor', 'group': 'DYNAMICS', 'label': 'Governor', 'type': 'number',
     'min': 0, 'max': 10, 'step': 1, 'default': 3, 'when': {'mode': 'dynamic'},
     'help': 'The most the picture may brighten or darken from one frame to the next, in percent, '
             'on a frame that is not a scene cut. Whatever the curve asks for inside a shot is '
             'eased to at this rate, so a flare or a change of light never jumps the picture; the '
             'cost is a bright highlight held back a little, for a moment, while the curve catches '
             'up. At a scene cut the curve changes at once. 3%: about double or half in a second. '
             '0: no limit.'},
    {'key': 'measure', 'group': 'MEASUREMENT', 'label': 'Measure', 'type': 'choice',
     'choices': [['bars', 'Picture (without black bars)'], ['bars_subs', 'Picture, without the subtitle band'],
                 ['frame', 'Whole frame']], 'default': 'bars',
     'help': 'Which part of the frame the brightness is measured in. Black bars are found '
            'automatically (top, bottom, left, right); subtitles in a bar are never measured. '
            'Without the subtitle band also leaves out the bottom of the picture, where '
            'subtitles inside the picture appear.'},
    {'key': 'output_mode', 'group': 'OUTPUT', 'label': 'Video Output Format', 'type': 'choice',
     'choices': [['sdr2020', 'BT.2020'], ['sdr2020_p3', 'DCI-P3 (BT.2020 signal)'], ['sdr709', 'BT.709'],
                 ['hdr10', 'HDR10 (BT.2020)']],
     'default': 'sdr2020',
     'help': "What the display is sent for every picture the box tone maps (all of them, unless Source "
             "Direct passes the source's format on). The first three are SDR, at the display's gamma. BT.2020: HDR video's "
             'colours as they are, in a signal labelled BT.2020 (for a display with a BT.2020 SDR mode '
             'that maps them itself). DCI-P3: the colours are mapped into P3 by the box and sent in the '
             'same BT.2020 signal, for a display that takes BT.2020 but shows about P3, such as most '
             'projectors. BT.709: mapped into BT.709 and sent as BT.709, for a display with no BT.2020 '
             'SDR mode. HDR10: the picture is still tone mapped to Display Peak, and sent as HDR10 (PQ, '
             'BT.2020) with Display Peak and Display Black as its mastering display and Display Peak as '
             'MaxCLL, for a display in its HDR mode: set Display Peak to what that mode really reaches, '
             'so the display has nothing left to tone map. The display must take HDR10.'},
    {'key': 'source_direct', 'group': 'OUTPUT', 'label': 'Source Direct (experimental)', 'type': 'choice',
     'choices': [['none', 'None'], ['all', 'All'], ['dv', 'Dolby Vision'], ['hdr10plus', 'HDR10+'],
                 ['hdr10', 'HDR10'], ['dv_hdr10plus', 'Dolby Vision, HDR10+']],
     'default': 'none',
     'help': 'Which formats are not tone mapped but sent on as they came in, for a display that maps them '
             'itself. The box still resizes and places the picture, and the film keeps its own metadata. '
             'None: every picture is tone mapped and sent as Video Output Format says. Dolby Vision: a '
             'standard Dolby Vision picture goes out as Dolby Vision (8 bits 4:4:4 on the link, whatever '
             'Colour Depth says); a low latency one is still tone mapped. HDR10+: an HDR10+ picture goes '
             'out as HDR10+, each frame with its own packet. HDR10: an HDR10 picture goes out as HDR10 '
             "with the film's own mastering figures; an HDR10+ one is still tone mapped. All other "
             'pictures are then sent as Video Output Format says. All: those three, and HLG, SDR and low '
             'latency Dolby Vision as '
             "they are; Video Output Format does nothing. The sources are offered the display's own "
             'version of a format chosen here, whatever Input EDID, Dolby Vision and HDR10+ say (All: the '
             "display's whole EDID, with 4K added), so a source sends it only to a display that takes it. "
             'For a picture sent on, the tone mapping settings do nothing and the GPU scaler is not used. '
             'The on-screen menu has wrong colours over a Dolby Vision picture sent on.'},
    {'key': 'sdr_input', 'group': 'OUTPUT', 'label': 'SDR Input', 'type': 'choice',
     'choices': [['source', 'As It Came'], ['output', 'Video Output Format']], 'default': 'source',
     'when': {'output_mode': ['sdr2020', 'sdr2020_p3', 'hdr10']},
     'help': 'What the display is sent for an SDR picture. As It Came: BT.709, so the display changes '
             'mode between SDR and HDR sources. Video Output Format: converted into the format chosen '
             'there, so the display stays in one mode. The picture is meant to look the same: BT.709 '
             'colours keep their place in BT.2020 and greys their level; nothing is made brighter or more '
             'saturated. Levels above white and below black are cut off. The display must show that '
             'format as accurately as BT.709. Not for pictures Source Direct sends on.'},
    {'key': 'sdr_white', 'group': 'OUTPUT', 'label': 'SDR White', 'type': 'number',
     'unit': 'nits', 'min': 20, 'max': 1000, 'step': 1,
     'stops': [48, 60, 80, 100, 120, 150, 203, 250, 300, 400, 500], 'default': 203,
     'when': {'sdr_input': 'output', 'output_mode': 'hdr10'},
     'help': 'How bright the white of an SDR picture is sent in HDR10. 203 nits is the reference level '
             '(ITU-R BT.2408). Never more than Display Peak.'},
    {'key': 'sdr_gamma', 'group': 'OUTPUT', 'label': 'SDR Gamma', 'type': 'choice',
     'choices': [[2.2, '2.2'], [2.4, '2.4']], 'default': 2.4,
     'when': {'sdr_input': 'output', 'output_mode': 'hdr10'},
     'help': 'The gamma an SDR picture is shown with when it is sent in HDR10. 2.4: for a dark room, as '
             'films are mastered. 2.2: brighter shadows, for a lit room and for computers and games.'},
    {'key': 'output_depth', 'group': 'OUTPUT', 'label': 'Colour Depth', 'type': 'choice', 'unit': 'bit',
     'choices': [[0, 'Automatic'], [8, '8'], [10, '10'], [12, '12']], 'default': 0,
     'help': "The output's bits a colour. Automatic: the transmitter's own choice for the display and "
             'the mode. A depth the display or the mode cannot carry is not taken (the Dashboard shows '
             'what is sent). Changing it sets the output mode again: the picture blinks.'},
    {'key': 'output_format', 'group': 'OUTPUT', 'label': 'Colour Format', 'type': 'choice',
     'choices': [['auto', 'Automatic'], ['422', '4:2:2']], 'default': 'auto',
     'help': 'How colour is sent to the display. Automatic: full colour resolution (4:4:4), and 4:2:2 '
             'only where 4:4:4 at the Colour Depth does not fit the link (2160p at 50 or 60 Hz above '
             '8 bits). 4:2:2: always YCbCr 4:2:2, which HDMI carries at 12 bits whatever Colour Depth '
             'says, for a display that handles it better; the display then rebuilds the colour '
             "resolution. 3D is not affected. Changing it sets the output mode again: the picture "
             'blinks.'},
    {'key': 'gamut_mapping', 'group': 'OUTPUT', 'label': 'Gamut Mapping', 'type': 'choice',
     'choices': [['perceptual', 'Perceptual'], ['softclip', 'Soft clip'], ['relative', 'Relative'],
                 ['saturation', 'Saturation'], ['desaturate', 'Desaturate'], ['darken', 'Darken'],
                 ['clip', 'Clip'], ['matrix', 'Matrix (BT.709 only)']],
     'default': 'perceptual', 'when': {'output_mode': ['sdr2020_p3', 'sdr709']},
     'help': "How colours outside the target are brought into it (libplacebo's functions, through the "
             "output's 3D table). Perceptual: all colours move a little so the saturated ones keep "
             'their differences. Soft clip and Relative: colours inside stay, the ones outside are '
             'brought to the edge with their hue kept. Saturation: stretched to the edge, vivid. '
             'Desaturate and Darken: toward white or toward black. Clip: each channel cut off. Matrix: '
             "the chip's own conversion to BT.709 without the table, exact for every colour inside "
             'BT.709 and cut off outside; the table is approximate for the most saturated colours '
             '(17 points an axis).'},
]

# A screen's aspect ratio (Screen Ratio): 16:9 and the wider ones screens are sold in.
SCREEN_RATIOS = (1.78, 1.85, 1.9, 2.0, 2.2, 2.35, 2.37, 2.39, 2.4)

# The Input EDID modes the Dolby Vision and HDR10+ settings add to (not
# Follow Display (strict), the display's EDID exactly).
EDID_ADDS = ['follow', 'builtin', 'custom']
# A test's file in the run directory: while it exists the input EDID is the one
# the settings ask for even with Source Direct (which
# otherwise offers the display's own formats): the only way to send the box
# Dolby Vision or HDR10+ in that format with a display that takes neither.
EDID_AS_SET_FLAG = 'edid_as_set'
PROCESSOR_SCHEMA = [
    {'key': 'processing', 'group': 'PROCESSING', 'label': 'Processing', 'type': 'choice',
     'choices': [['on', 'On'], ['bypass', 'Bypass']], 'default': 'on',
     'help': 'On: the box tone maps the picture. Bypass: every picture is sent on in the format, '
             'size and rate it came in, as soon as it arrives: no tone mapping, scaling, shift, '
             'crop, aspect ratio detection or conversion, and no Look-ahead, whatever the other '
             "settings say (they are kept). The sources are offered the display's own EDID, so "
             'they send only what it takes. The sources are announced again when it is switched. '
             'Compare (Dashboard, API: /api/compare) only leaves out the tone mapping, for 30 s, '
             'and comes back by itself.'},
    {'key': 'lookahead_unit', 'group': 'PROCESSING', 'label': 'Look-ahead In', 'type': 'choice',
     'choices': [['time', 'Time'], ['frames', 'Frames']], 'default': 'time',
     'help': 'Time: the same delay at every frame rate, so one lip sync setting on the AVR fits '
             'every film (at most 300 ms). Frames: up to 24 frames at every rate, so the delay '
             'depends on the frame rate (24 frames: 1 s at 24 fps, 400 ms at 60 fps): fixed '
             'for films that are all 24 fps, or for a controller that sets the AVR for each film.'},
    {'key': 'lookahead_ms', 'group': 'PROCESSING', 'label': 'Look-ahead', 'type': 'choice',
     'unit': 'ms', 'choices': [[n, f'{n} ms' if n else 'Off'] for n in LOOKAHEAD_MS],
     'default': 150, 'when': {'lookahead_unit': 'time'},
     'help': 'How far ahead the box looks: each frame is shown this long after it arrives, so '
             'the curve for it is made knowing the frames that follow. The picture is delayed by '
             'this, at every frame rate. An SDR picture is held the same (it is not tone mapped, '
             'but its bars are found ahead: Aspect Ratio Switching). None with Processing on '
             'Bypass. With Audio on the box delays the sound to match; with it off the AVR must '
             '(the Dashboard shows the delay): 50 ms for one that cannot go past 250 ms.'},
    {'key': 'lookahead', 'group': 'PROCESSING', 'label': 'Look-ahead', 'type': 'choice',
     'unit': 'frames', 'choices': [[n, f'{n} frames' if n else 'Off'] for n in (0, 2, 4, 6, 8, 10, 12, 16, 20, 24)],
     'default': 0, 'when': {'lookahead_unit': 'frames'},
     'help': 'Frames held between the input and the output, so the curve for each frame is made '
             'knowing the frames that follow. Delays the picture by that many frames, a time that '
             'depends on the frame rate (the Dashboard shows it). An SDR picture is held the same (it '
             'is not tone mapped, but its bars are found ahead: Aspect Ratio Switching). None with '
             'Processing on Bypass.'},
    {'key': 'sdr_low_latency', 'group': 'PROCESSING', 'label': 'Auto Low Latency', 'type': 'choice',
     'choices': [['off', 'Off'], ['all', 'All Non-HDR'], ['2d', 'All 2D SDR'], ['2d_bt709', '2D SDR BT.709'],
                 ['60hz', 'SDR 60 Hz'], ['above24', 'SDR Above 24 Hz']],
     'default': 'off',
     'help': 'Low latency switched on and off by itself: which pictures are shown as they arrive, not '
             'held for the Look-ahead. All Non-HDR: every SDR picture, 3D too. All 2D SDR: not 3D. 2D SDR BT.709: only '
             'those with BT.709 colours, not SDR sent as BT.2020. SDR 60 Hz: every SDR picture at 59.94 '
             'or 60 Hz, so films at 24 Hz are held. SDR Above 24 Hz: every SDR picture but those at 23.976 '
             'or 24 Hz. HDR10, HDR10+, HLG and Dolby Vision '
             'are always held as set. It starts a few seconds after such a picture does. The aspect '
             'ratio is still found, on fewer frames: a change shows a few frames late and a wrong one '
             'is likelier. The chip resizes the picture, not the GPU (Scaler).'},
    {'key': 'osd_timeout', 'group': 'PROCESSING', 'label': 'Menu Timeout', 'type': 'choice',
     'unit': 's', 'choices': [[5, '5 s'], [10, '10 s'], [20, '20 s'], [30, '30 s']], 'default': 10,
     'help': "The on-screen menu (the Cube remote's Menu key) closes itself after this long "
             'with no key.'},
    {'key': 'audio', 'group': 'AUDIO', 'label': 'Audio', 'type': 'choice',
     'choices': [['on', 'On'], ['off', 'Off']], 'default': 'on',
     'help': "On: the source's sound goes out with the picture (HDMI OUT), held back by as long "
             'as the box holds the picture, so the two arrive together and nothing downstream '
             'needs a lip sync setting. Off: the output carries no sound (for a setup where the '
             'sound reaches the AVR another way).'},
    {'key': 'audio_offset', 'group': 'AUDIO', 'label': 'Audio Offset', 'type': 'number', 'unit': 'ms',
     'min': -200, 'max': 500, 'step': 5, 'default': 0, 'when': {'audio': 'on'},
     'help': "Added to the sound's delay, for what happens after the box: a display that is "
             'slower than the sound system needs more (a positive figure), one that is quicker '
             'less. The sound is never held for less than 20 ms.'},
    {'key': 'audio_display_delay', 'group': 'AUDIO', 'label': "Add the Display's Delay", 'type': 'choice',
     'choices': [['off', 'Off'], ['on', 'On']], 'default': 'off', 'when': {'audio': 'on'},
     'help': "On: the sound is also held by the delay your display says it has (its EDID's video "
             'latency; the Dashboard shows it, and many displays say none). For a sound system '
             'that does not allow for the display itself: an AVR with no auto lip sync, or one '
             'with it off. Leave it Off with an AVR that does its own auto lip sync, and when the '
             "sound comes from the TV's own speakers: the delay would be counted twice."},
    {'key': 'avr_delay', 'group': 'AUDIO', 'label': 'Tell the AVR the Delay', 'type': 'choice',
     'choices': [['off', 'Off'], ['edid', 'EDID'], ['cec', 'CEC']], 'default': 'off', 'when': {'audio': 'off'},
     'help': 'For a box placed after the AVR, which then holds the sound itself: tells it how long '
             "the picture takes, the display's own delay included (at most 500 ms). Set the AVR to "
             'auto lip sync, with no delay set by hand. EDID: suits most setups; the AVR reads it at '
             'each connection. CEC: mainly for projectors; follows changes with no black picture, but '
             'the AVR must support HDMI Dynamic Auto Lipsync and have CEC on. If your display is a TV '
             'with CEC on, use EDID: the TV would answer the AVR instead of the box. Not every AVR '
             'takes either: check by eye.'},
    {'key': 'avr_delay_rate', 'group': 'AUDIO', 'label': 'Delay Told', 'type': 'choice',
     'choices': [['film', 'Fixed (24 fps)'], ['follow', 'Follow Frame Rate']], 'default': 'film',
     'when': {'audio': 'off', 'avr_delay': 'edid'},
     'help': 'Fixed: the delay of a 24 fps film, whatever plays, so the picture is never interrupted '
             '(the sound is late by up to 0.1 s at 60 fps). Follow Frame Rate: the delay of what '
             'plays; each change of 20 ms or more announces the input again a few seconds into the '
             'new rate: the picture goes black once more, and some players may stop.'},
    {'key': 'edid_mode', 'group': 'INPUT', 'label': 'Input EDID', 'type': 'choice',
     'choices': [['follow', 'Follow Display'], ['follow_strict', 'Follow Display (strict)'],
                 ['builtin', 'Built-in'], ['custom', 'Custom']],
     'default': 'follow',
     'help': "What the HDMI input tells the source it can show. Follow Display: a copy "
             "of the display's EDID (HDMI OUT), following a change of display, with 4K "
             "added for a display that has none (the box scales the picture to it). Follow "
             "Display (strict): the display's EDID exactly, with nothing added. Built-in: "
             'everything the input takes (up to 4K60, HDR10, HLG). Custom: an uploaded EDID. '
             'Dolby Vision and HDR10+ below decide what the others offer of those.'},
    {'key': 'screen_panel', 'group': 'SCREEN', 'label': 'Panel', 'type': 'choice',
     'choices': [['16:9', '16:9 (3840 x 2160)'], ['17:9', '17:9 (4096 x 2160)']], 'default': '16:9',
     'help': "The shape of the display's own panel. 17:9: a projector whose panel is 4096 wide "
             '(JVC and Sony native 4K): the box sends 4096 x 2160 where the display takes it, and '
             'a picture as wide as the screen fills all 4096 columns. Set the projector to show '
             'the signal as it comes (JVC: Aspect Auto). A display that only takes a 4096 signal '
             'and scales it (most TVs) is 16:9.'},
    {'key': 'screen_mode', 'group': 'SCREEN', 'label': 'Screen', 'type': 'choice',
     'choices': [['off', 'Off'], ['ratio', 'Screen Ratio'], ['anamorphic', 'Anamorphic Lens']],
     'default': 'off',
     'help': "Fits the picture to the screen, from the picture's aspect ratio: the one a "
             'controller sets (API: /api/screen), else the one the box finds from the black bars '
             '(none: 16:9). Off: the picture as it comes (or as a controller places it). Screen '
             'Ratio: a screen of the ratio below, filled by zooming the projector. Anamorphic Lens: '
             'the black bars cropped and the picture stretched taller for an anamorphic lens.'},
    {'key': 'screen_ratio', 'group': 'SCREEN', 'label': 'Screen Ratio', 'type': 'choice',
     'choices': [[r, f'{r:.2f}:1'] for r in SCREEN_RATIOS], 'default': 1.78,
     'when': {'screen_mode': 'ratio'},
     'help': "Your screen's aspect ratio: the projector zoomed so a picture of this ratio, "
             "centred on the panel, fills the screen. With a 17:9 panel, 1.90 is the whole "
             'panel.'},
    {'key': 'screen_lens', 'group': 'SCREEN', 'label': 'Lens Factor', 'type': 'number', 'unit': 'x',
     'min': 1.1, 'max': 2.0, 'step': 0.01, 'default': 1.33, 'when': {'screen_mode': 'anamorphic'},
     'help': 'How much the anamorphic lens widens the picture (1.33 for most; 1.25 for some).'},
    {'key': 'screen_narrower', 'group': 'SCREEN', 'label': 'Narrower Pictures', 'type': 'choice',
     'choices': [['pillarbox', 'Pillarbox'], ['stretch', 'Stretch'], ['panorama', 'Panorama'],
                 ['zoom', 'Zoom to Fill'], ['balanced', 'Balanced'], ['full', 'Full Size']],
     'default': 'pillarbox',
     'when': {'screen_mode': ['ratio', 'anamorphic']},
     'help': 'A picture narrower than the screen (16:9 on a 2.40 screen, 4:3 on 16:9). Pillarbox: '
             "the screen's full height, black at the sides. Stretch: stretched evenly to the "
             'full width. Panorama: the same, keeping the middle as it is and stretching the sides. '
             'Zoom to Fill: enlarged to the full width, its top and bottom cut off. Balanced: '
             'between the two, Zoom to Fill shrunk to the Balanced Size: a little of the top and '
             'bottom cut off, a little black at the sides. Full Size: as large as a film of the '
             "screen's ratio, reaching past the screen (onto a mask)."},
    {'key': 'screen_balanced', 'group': 'SCREEN', 'label': 'Balanced Size', 'type': 'number', 'unit': '%',
     'min': 90, 'max': 99, 'step': 0.5, 'default': 97,
     'when': {'screen_mode': ['ratio', 'anamorphic'], 'screen_narrower': 'balanced'},
     'help': "Balanced: the size of the picture against Zoom to Fill's. Lower keeps more of the "
             'top and bottom and leaves more black at the sides.'},
    {'key': 'screen_shift', 'group': 'SCREEN', 'label': 'Image Shift', 'type': 'choice',
     'choices': [['off', 'Off'], ['bottom', 'Bottom'], ['top', 'Top']], 'default': 'off',
     'when': {'screen_mode': ['ratio', 'anamorphic']},
     'help': "A picture not the screen's height has its lower (Bottom) or upper (Top) edge on "
             "the screen's: a wider film with all its black above (or below), a Full Size one "
             'reaching past the other edge. Off: centred.'},
    {'key': 'screen_trim', 'group': 'SCREEN', 'label': 'Trim', 'type': 'number', 'unit': '%',
     'min': -5, 'max': 5, 'step': 0.1, 'default': 0, 'when': {'screen_mode': ['ratio', 'anamorphic']},
     'help': 'Moves the picture a little further (positive: down), as a share of the picture height.'},
    {'key': 'screen_zoom', 'group': 'SCREEN', 'label': 'Zoom', 'type': 'number', 'unit': '%',
     'min': 85, 'max': 100, 'step': 0.5, 'default': 100, 'when': {'screen_mode': ['ratio', 'anamorphic']},
     'help': 'Shrinks the screen the picture is fitted to about its centre, e.g. for a screen a '
             'little smaller than the projected picture.'},
    {'key': 'aspect_switch', 'group': 'SCREEN', 'label': 'Aspect Ratio Switching', 'type': 'choice',
     'choices': [['instant', 'Instant'], ['fast', 'Fast'], ['normal', 'Normal'], ['careful', 'Careful'],
                 ['off', 'Off']],
     'default': 'normal', 'when': {'screen_mode': ['ratio', 'anamorphic']},
     'help': "When the film changes its aspect ratio (an IMAX scene), the picture is fitted "
             'again on the frame it changes, found ahead in the Look-ahead: a new ratio is taken '
             'once it has held for 1 (Instant), 2 (Fast), 4 (Normal) or 8 (Careful) frames, twice that when '
             'it brings more black bars (a dark scene can look like one). A shorter Look-ahead '
             'cuts it to the frames the box has (2 at least for more bars), so the switch '
             'stays on the exact frame. Off: a ratio is taken once the bars have '
             'shown it for some seconds.'},
    {'key': 'aspect_narrower', 'group': 'SCREEN', 'label': 'Switch to Narrower Ratios', 'type': 'choice',
     'choices': [['off', 'Off'], ['on', 'On']], 'default': 'off',
     'when': {'screen_mode': ['ratio', 'anamorphic']},
     'help': 'Off: Aspect Ratio Switching never takes a picture that fills the 16:9 frame for a '
             'narrower one (1.66, 1.37, 1.33): the dark sides of a 16:9 picture look like '
             "that far more often than a film turns narrower. A film that starts narrower is "
             'still found. On: those changes are followed too.'},
    {'key': 'scaler', 'group': 'SCALING', 'label': 'Scaler', 'type': 'choice',
     'choices': [['hardware', 'Hardware (12-bit)'], ['gpu', 'GPU (10-bit)']], 'default': 'gpu',
     'help': "What resizes a picture that is made taller. Hardware: the chip's scaler, which has four "
             "lines to work with. GPU: the graphics processor makes the height from eight lines, and "
             "the chip's scaler the width (it has eight pixels for that): more fine detail from line "
             'to line, with less overshoot. For that the input is stored at 10 bits. Dolby Vision, low '
             'latency or standard, is 12-bit: it is never stored that way and is always resized by the '
             'chip, as with Hardware. So are 3D, a 2160p picture above 25 frames a second and a picture '
             'that is not made taller. GPU needs a Look-ahead of 150 ms or 4 frames at least: with a '
             'shorter one, or Off, the chip resizes every picture. Changing it starts the capture '
             'again: the picture blinks.'},
    {'key': 'gpu_sharpness', 'group': 'SCALING', 'label': 'GPU Sharpness', 'type': 'number',
     'min': 0, 'max': 10, 'step': 1, 'default': 0, 'when': {'scaler': 'gpu'},
     'help': "The GPU scaler's filter from line to line. 0 is the most accurate (Lanczos over eight "
             'lines): measured against an ideal resize of a film frame it keeps detail as it is '
             '(within 1 %) up to the finer detail and 98 % of that. 10 keeps a little more of the '
             'very finest and raises the rest slightly (by 1 to 2 %).'},
    {'key': 'scaling', 'group': 'SCALING', 'label': 'Scaling Filter', 'type': 'choice',
     'choices': [['auto', 'Automatic'], ['custom', 'Custom'], ['lanczos', 'Lanczos (sharp)'], ['bicubic', 'Bicubic'],
                 ['mitchell', 'Mitchell'], ['soft', 'Soft (B-spline)'], ['bilinear', 'Bilinear']],
     'default': 'custom',
     'help': 'The filter the video scaler resizes the picture with. Automatic: chosen for each '
             'resize (sharper for shrinking a 4K picture, softer for enlarging). Custom: for a '
             "picture being enlarged, the box's own filters at four times the precision, as sharp "
             'as Vertical and Horizontal Sharpness ask; a picture being shrunk gets Automatic.'},
    {'key': 'scaling_sharpness_v', 'group': 'SCALING', 'label': 'Vertical Sharpness', 'type': 'number',
     'min': 0, 'max': 10, 'step': 1, 'default': 6, 'when': {'scaling': 'custom'},
     'help': "How much fine detail an enlarged picture keeps from line to line, where the chip's "
             'scaler has four lines to work with. 6 is the most accurate: measured against an ideal '
             'resize of a film frame, detail is kept as it is (within 3 %) up to the finer detail, '
             "and 92 % of that, where the chip's own filter (0) keeps 88 %. Above 6 the middle of "
             'the range is raised above what the source holds (by 5 % at 10): a sharper look, not a '
             'truer one, with more overshoot at a hard edge.'},
    {'key': 'scaling_sharpness_h', 'group': 'SCALING', 'label': 'Horizontal Sharpness', 'type': 'number',
     'min': 0, 'max': 10, 'step': 1, 'default': 5, 'when': {'scaling': 'custom'},
     'help': "The same from side to side, where the scaler has eight pixels to work with and its "
             'own filter (0) is already close. 5 is the most accurate: detail kept as it is (within '
             '1 %) through the finer detail. Above it the range is raised (by 3 % at 10).'},
    {'key': 'super_resolution', 'group': 'SCALING', 'label': 'Super Resolution', 'type': 'choice',
     'choices': [['off', 'Off'], ['on', 'On']], 'default': 'off',
     'help': 'The hardware upscaler that sharpens as it enlarges, for a picture enlarged to '
             'twice its size (a 1080p input on a 4K output).'},
    {'key': 'edge_smoothing', 'group': 'SCALING', 'label': 'Edge Smoothing', 'type': 'choice',
     'choices': [['off', 'Off'], ['on', 'On']], 'default': 'off', 'when': {'super_resolution': 'on'},
     'help': "Super Resolution's smoothing of stair-stepped diagonal edges. It changes the "
             'picture wherever Super Resolution is at work, a picture shown at its own size '
             'included. Off: Super Resolution leaves such a picture as it is.'},
    {'key': 'light_mode', 'group': 'LIGHT', 'label': 'Light Modulation', 'type': 'choice',
     'choices': [['off', 'Off'], ['on', 'On']], 'default': 'off',
     'help': "The box sets the projector's light (laser level or iris) for each scene and raises "
             'the picture to match, so blacks drop while the picture keeps its brightness. Needs a '
             "controller that drives the projector and reports the light it reached (API: "
             '/api/light); without one nothing changes. Turn off the projector\'s own dynamic '
             'iris or laser dimming.'},
    {'key': 'light_max_area', 'group': 'LIGHT', 'label': 'Max Compressed Area', 'type': 'choice',
     'unit': '%', 'choices': [[v, str(v)] for v in (0.25, 0.5, 1, 2, 5)], 'default': 1,
     'when': {'light_mode': 'on'},
     'help': 'At most this much of the picture may be brighter than the light allows; it is '
             'compressed (tone mapped into the dimmer light), never clipped. A large bright area '
             'keeps the light up.'},
    {'key': 'light_strength', 'group': 'LIGHT', 'label': 'Strength', 'type': 'choice',
     'choices': [[v, str(v)] for v in (0.1, 0.25, 0.5, 1, 2)], 'default': 0.1,
     'when': {'light_mode': 'on'},
     'help': 'How much those pixels may be compressed in all, in % of the picture x stops: 0.5 '
             'lets 0.5% of the picture lose a stop, or 0.05% ten. Higher: deeper blacks, dimmer '
             'small highlights.'},
    {'key': 'light_speed', 'group': 'LIGHT', 'label': 'Light Speed', 'type': 'choice',
     'choices': [['slowest', 'Slowest'], ['very_slow', 'Very Slow'], ['slow', 'Slow'], ['medium', 'Medium'],
                 ['fast', 'Fast']], 'default': 'slow', 'when': {'light_mode': 'on'},
     'help': 'How readily the light comes down. An iris moves at scene changes only, where it is hidden: the '
             'slower, the longer a scene must have been dark, and the longer between two moves. A laser '
             'does so too with a curve made for each scene (Dolby Vision, HDR10+) or a fixed one; with '
             'a curve that follows the picture it also moves within a scene, for large changes only: the '
             'slower, the longer the picture must have been darker. Needs Look-ahead of about half a second.'},
    {'key': 'light_dark', 'group': 'LIGHT', 'label': 'Dim Only Below', 'type': 'choice', 'unit': '%',
     'choices': [[100, 'Any scene'], [70, '70'], [60, '60'], [50, '50'], [40, '40'], [30, '30'], [20, '20']],
     'default': 100, 'when': {'light_mode': 'on'},
     'help': 'The light stays full unless a scene needs less than this much of it, and goes back to '
             'full in one move when the scene no longer does. Lower: only the darkest scenes dim it.'},
    {'key': 'light_deep', 'group': 'LIGHT', 'label': 'Deep Black', 'type': 'choice',
     'choices': [['off', 'Off'], ['on', 'Black pictures']], 'default': 'on', 'when': {'light_mode': 'on'},
     'help': 'While the picture is black (a fade to black, a pause between scenes) the light goes as low as '
             'the projector can, an iris also with a second one that is too slow for anything seen. It needs Look-ahead '
             'of half a second or more, to be back before the picture is.'},
    {'key': 'light_delay', 'group': 'LIGHT', 'label': 'Light Delay', 'type': 'number', 'unit': 'ms',
     'min': -500, 'max': 1000, 'step': 5, 'stops': list(range(-500, 1050, 50)), 'default': 150,
     'when': {'light_mode': 'on'},
     'help': "How long after the projector takes a new light level its light starts to change: the "
             "picture's compensation starts then. Below 0: the picture starts first, for a projector "
             "whose light moves before its picture gets to the screen. Measure it on the web page's "
             'Projector page (Timing).'},
    {'key': 'light_delay_frames', 'group': 'LIGHT', 'label': 'Projector Picture Delay', 'type': 'choice', 'unit': 'frames',
     'choices': [[n, str(n) if n else 'None'] for n in range(9)], 'default': 0, 'when': {'light_mode': 'on'},
     'help': "How many frames the projector takes to show a picture. A frame lasts longer at 24 Hz than "
             "at 60, but the light's own time is the same, so Light Delay (set at 60 Hz) becomes this many "
             "frames' difference earlier at a lower frame rate: 4 frames are 100 ms at 24 Hz. A JVC RS500 measured 4."},
    {'key': 'light_ramp', 'group': 'LIGHT', 'label': 'Light Ramp', 'type': 'choice', 'unit': 'ms',
     'choices': [[n, str(n)] for n in (0, 50, 100, 150, 200, 300, 400, 600, 800)], 'default': 400,
     'when': {'light_mode': 'on'},
     'help': 'How long the compensation takes to move to the new level, to follow an iris that '
             'travels rather than jumps. 0: at once. With a controller that says each step the light '
             'takes: how long each step lasts. Set it so the steps show least.'},
    {'key': 'light_min', 'group': 'LIGHT', 'label': 'Lowest Light', 'type': 'choice', 'unit': '%',
     'choices': [[n, str(n) if n else 'Unknown'] for n in (0, 15, 20, 25, 30, 35, 40, 50, 60, 70, 80)],
     'default': 0, 'when': {'light_mode': 'on'},
     'help': "The least light the projector can give, in % of full (its iris closed as far as it "
             'goes, or its lowest laser level). The box never asks for less, and it keeps the '
             'precision it would spend on levels the projector cannot reach for the highlights. '
             'Unknown: down to 20 nits of white.'},
    {'key': 'stereo', 'group': '3D', 'label': '3D Input', 'type': 'choice',
     'choices': [['auto', '3D (frame packing)'], ['2d', '2D (left eye)']], 'default': 'auto',
     'help': '3D from the source (Blu-ray 3D, frame packing): passed on as 3D when the display '
             'takes it, else shown in 2D; or always in 2D.'},
    {'key': 'edid_dv', 'group': 'INPUT', 'label': 'Dolby Vision', 'type': 'choice',
     'choices': [['standard', 'Standard and LLDV'], ['standard_only', 'Standard only'], ['lldv', 'LLDV only'],
                 ['edid', 'As the EDID has it']],
     'default': 'standard', 'when': {'edid_mode': EDID_ADDS},
     'help': 'The Dolby Vision the EDID above offers. Standard and LLDV: a player may send its '
             'Dolby Vision picture unmapped, with the film\'s metadata, which the processor reads '
             'and tone maps itself (standard, or TV-led), or low latency (LLDV), mapped by the '
             'player to the target below. Standard only: standard only, for a player that sends '
             'low latency whenever it is offered. LLDV only: low latency only, for a player that does not '
             'manage standard Dolby Vision. As the EDID has it: nothing added, so the EDID above '
             'is presented exactly (Dolby Vision only if it has its own block).'},
    {'key': 'lldv_mode', 'group': 'INPUT', 'label': 'LLDV Tone Mapping', 'type': 'choice',
     'choices': [['shared', 'Shared'], ['player', 'Player maps'], ['processor', 'Processor maps'],
                 ['custom', 'Custom']],
     'default': 'shared', 'when': {'edid_mode': EDID_ADDS, 'edid_dv': ['standard', 'lldv']},
     'help': 'Who tone maps a Dolby Vision low latency picture: the player maps it to the peak the '
             'EDID names, and the processor maps what arrives to the display. Shared: the player '
             'brings it to Shared Level with Dolby\'s own mapping and the '
             'processor does the rest. Player maps: the EDID names the active profile\'s Display Peak '
             '(the nearest value below it the block can hold), so the player does all of it. Processor '
             f'maps: the highest value ({edidedit.LLDV_ALL[-1]:,} nits), so the player hardly maps. Custom: '
             'the value below. The processor never takes the picture to be brighter than the target. '
             'Changing it makes the player read the EDID again.'},
    {'key': 'lldv_shared', 'group': 'INPUT', 'label': 'Shared Level', 'type': 'choice', 'unit': 'nits',
     'choices': [[n, f'{n:,}'] for n in edidedit.LLDV_SHARED], 'default': edidedit.LLDV_SHARED_DEFAULT,
     'when': {'edid_mode': EDID_ADDS, 'edid_dv': ['standard', 'lldv'], 'lldv_mode': 'shared'},
     'help': 'Shared: the peak the player maps the picture to, before the processor maps it to the '
             'display. Lower: more of the work is the player\'s Dolby mapping, and the highlights are '
             'compressed twice over a wider range. The EDID holds the nearest value it can: '
             + ', '.join(f'{v:,}' for v in edidedit.LLDV_SHARED.values()) + ' nits.'},
    {'key': 'edid_lldv_nits', 'group': 'INPUT', 'label': 'LLDV Target', 'type': 'choice',
     'unit': 'nits', 'choices': [[n, f'{n:,}'] for n in edidedit.LLDV_ALL], 'default': 3857,
     'when': {'edid_mode': EDID_ADDS, 'edid_dv': ['standard', 'lldv'], 'lldv_mode': 'custom'},
     'help': 'The peak the player maps the picture to: every value the Dolby Vision block can hold.'},
    {'key': 'edid_hdr10plus', 'group': 'INPUT', 'label': 'HDR10+', 'type': 'choice',
     'choices': [['on', 'Offered'], ['edid', 'As the EDID has it']], 'default': 'on', 'when': {'edid_mode': EDID_ADDS},
     'help': 'Offered: the EDID above also offers HDR10 (when a followed display takes no HDR) and HDR10+, so a player may '
             'send a film\'s HDR10+ figures with the picture: each scene\'s own peak, which the '
             'processor takes in place of the one it measures frame by frame. As the EDID has it: '
             'nothing added (HDR10+ only if the EDID has its own block).'},
]
KNEE = {'low': 0.2, 'medium': 0.4, 'high': 0.7}
KNEE_RANGE = {'narrow': (0.2, 0.7), 'normal': (0.1, 0.8), 'wide': (0.05, 0.9)}
HIGHLIGHT = {'hue': (0, 1), 'balanced': (1, 0.5), 'luminance': (1, 0)}   # vpd index_luma, peak_mix
HP_CURVE = {'hdr10plus': 2, 'film': 1, 'curve': 0}    # the engine's hp_curve
PEAK_LIMIT = {'off': 0, 'maxcll': 1, 'mastering': 2}
DARK_BOOST = {'off': 0, 'low': 0.25, 'medium': 0.5, 'high': 0.75}   # share of the stops below Display Peak (at most 2)
COMPARE_S = 30
LOW_LATENCY_MAX_S = 600
def clock_of(text):
    """tonemap.ko's lock_state ("locked phase P want W period T trim N ppb
    ... steps S ...") as /api/status reports it; None when it says nothing."""
    words = (text or '').split()
    if not words or words[0] not in ('idle', 'apart', 'locked', 'limit'):
        return None
    vals = {k: words[words.index(k) + 1] for k in ('phase', 'want', 'trim', 'steps') if k in words[:-1]}
    try:
        return {'state': words[0], 'trim_ppm': round(int(vals['trim']) / 1000, 1),
                'phase_ms': round(int(vals['phase']) / 1000, 1), 'held_ms': round(int(vals['want']) / 1000, 1),
                'steps': int(vals['steps'])}
    except (KeyError, ValueError):
        return None


def light_delay_at(delay_ms, frames, rate):
    """Light Delay (ms, set at 60 Hz) at another frame rate: a projector shows its
    picture some frames late and moves its light some time after a command, so
    what is left between the two depends on how long a frame lasts. The rate's
    class (24 for 23.976): readings that waver change nothing."""
    rate = round(rate or 60)
    return delay_ms - round(frames * (1000 / rate - 1000 / 60)) if rate > 0 else delay_ms


def lookahead_frames_of(proc, rate, buffers=None):
    """The frames the hold keeps for these processor settings at this input rate:
    a time (lookahead_ms) gives the frames nearest it at this rate; frames
    (lookahead) are kept whatever the rate. Never more than vdin0's `buffers`
    carry (None or 0: not known)."""
    if proc.get('lookahead_unit') == 'frames':
        n = int(proc.get('lookahead', 0))
    else:
        ms = proc.get('lookahead_ms', 0)
        n = max(1, min(LOOKAHEAD_MAX_FRAMES, int(ms * (rate or LOOKAHEAD_RATE) / 1000 + 0.5))) if ms else 0
    if buffers:
        n = min(n, max(0, buffers - LOOKAHEAD_SPARE_BUFFERS))
    return n


def sdr_kinds(sig):
    """The Auto Low Latency choices that take this input (input_signal).
    3D or its colours not known: none of the 2D ones. A source that does not name
    its colours has BT.709 ones from 720 lines up (CTA-861's default)."""
    if not sig.get('present') or sig.get('eotf') != 'SDR':
        return []
    rate = sig.get('rate') or 0
    # (24.5: a 24 Hz input is measured a few hundredths either way)
    kinds = ['all'] + (['60hz'] if 59 <= rate <= 61 else []) + (['above24'] if rate > 24.5 else [])
    if sig.get('three_d') is not False:
        return kinds
    colour, height = sig.get('colorimetry'), sig.get('height') or 0      # (1080i may read as its field's 540)
    if colour in ('bt709', 'xvycc709') or (colour == 'none' and (height >= 720 or height == 540)):
        return kinds + ['2d', '2d_bt709']
    return kinds + ['2d']


def gpu_scaler_of(proc):
    """Does the GPU make the height with these processor settings? With Scaler
    GPU and a Look-ahead that holds the frames it needs. A shorter one, or none,
    is held as it was set and the chip resizes: a delay chosen for games or for
    an AVR's lip sync is never lengthened. Judged at LOOKAHEAD_RATE, whatever
    the input: how frames are stored follows from it, and a new rate must not
    start the capture again. A film's 150 ms are four frames."""
    return proc.get('scaler', 'gpu') == 'gpu' and lookahead_frames_of(proc, LOOKAHEAD_RATE) >= GPU_SCALER_FRAMES


def scaler_view(setting, run_dir, tonemap_params=None, short=False):
    """GET /api/status `scaler`: the setting, and with GPU what tonemap.ko's
    stage and the daemon report: frames given out, made in time (`shown`),
    late, placed anew meanwhile (`moved`), the mean time of one, and why the
    last frame not taken was not. `short`: Look-ahead is too short for it
    (gpu_scaler_of), so the chip resizes."""
    out = {'setting': setting}
    if setting != 'gpu':
        return out
    out['lookahead_short'] = short
    text = read_text(os.path.join(tonemap_params or TONEMAP_PARAMS, 'gs_state')) or ''
    m = re.match(r'client (\d+) jobs (\d+) done (\d+) shown (\d+) late (\d+) moved (\d+) full (\d+) mean_us (\d+) last: (.*)', text)
    if m:
        out.update(daemon=m.group(1) == '1', given=int(m.group(2)), made=int(m.group(3)), shown=int(m.group(4)),
                   late=int(m.group(5)), moved=int(m.group(6)), mean_ms=round(int(m.group(8)) / 1000, 1),
                   last=m.group(9).strip())
    try:
        with open(os.path.join(run_dir, 'scale.json')) as f:
            d = json.load(f)
        out['sharpness'] = d.get('sharpness')
        out['max_ms'] = d.get('max_ms')
    except (OSError, ValueError):
        pass
    return out


# aml_media's scaler filters: (horz_scaler_filter_8tap, vert_scaler_filter);
# 255: the kernel's own choice. 8-tap horizontal: 0 bicubic, 1-3 Lanczos
# a=2/3/4, 4 Mitchell-Netravali, 5 B-spline, 6 bilinear. Vertical: 0
# bicubic, 3 bilinear, 8 4-point B-spline. Never vertical 5 (bicubic sharp):
# it turns the picture green (seen 2026-12-04 on a 4K Dolby Vision LLDV
# input shrunk to 1080p; 0, 3 and 8 were fine there).
SCALERS = {'auto': (255, 255), 'lanczos': (2, 0), 'bicubic': (0, 0), 'mitchell': (4, 0),
           'soft': (5, 8), 'bilinear': (6, 3)}
VIDEO_CLASS = '/sys/class/video'
PQ_REG = '/sys/class/amvecm/pq_reg_rw'       # 'bw <register> <value> <first bit> <bits>', hex
SR0_DEJ_CTRL = 0x3e64                    # SRSHARP0_DEJ_CTRL (amvecm adds the chip's offset)
# Settings the kernel applies: aml_media parameters (our kernel's patch
# image/patches/kernel/0001-force-sdr-out-bt2020-container.patch).
KERNEL_PARAMS = '/sys/module/aml_media/parameters'
# aml_media force_sdr_out: 1 BT.2020 signal; 2 the kernel's matrix to BT.709; 3 BT.2020 processing labelled
# BT.709 (kernel patch 0009), the 3D table making it BT.709
def force_sdr_out_of(p):
    if p['output_mode'] == 'hdr10':
        return 4                    # the same processing labelled HDR10 (kernel patch 0010)
    if p['output_mode'] != 'sdr709':
        return 1
    return 2 if p['gamut_mapping'] == 'matrix' else 3


def sdr_curves_of(p):
    """The curves that map SDR video into the output's format (sdrmap), or None:
    sent as it came, or BT.709 out, which it is already."""
    if p.get('sdr_input', 'source') != 'output' or p['output_mode'] == 'sdr709':
        return None
    if p['output_mode'] == 'hdr10':
        return sdrmap.curves(p.get('sdr_gamma', 2.4), p['display_peak'],
                             pq_white=min(p.get('sdr_white', 203), p['display_peak']))
    return sdrmap.curves(p['display_gamma'], p['display_peak'], p['display_black'])


# Source Direct: what each choice sends on as it came in. 'rest': everything
# that is none of standard Dolby Vision, HDR10+ and HDR10.
SOURCE_DIRECT = {'none': frozenset(), 'all': frozenset({'dv', 'hdr10plus', 'hdr10', 'rest'}),
                 'dv': frozenset({'dv'}), 'hdr10plus': frozenset({'hdr10plus'}), 'hdr10': frozenset({'hdr10'}),
                 'dv_hdr10plus': frozenset({'dv', 'hdr10plus'})}
HDR_KIND_GONE_READINGS = 3          # readings in a row that say another kind before the input is taken as it


def direct_of(p):
    """The kinds of picture this profile sends on (a set of SOURCE_DIRECT's words)."""
    return SOURCE_DIRECT[p.get('source_direct', 'none')]


def bypass_profile(p):
    """Profile `p` as Processing on Bypass has it: Source Direct for every
    picture, and nothing asked of the output's colour format (vpin: the input's)."""
    return dict(p, source_direct='all', sdr_input='source', output_depth=0, output_format='auto')


# ... and the processor's settings: nothing moved, resized or filtered, 3D as it comes
BYPASS_PROCESSOR = {'scaler': 'hardware', 'scaling': 'auto', 'super_resolution': 'off', 'edge_smoothing': 'off',
                    'screen_mode': 'off', 'screen_panel': '16:9', 'stereo': 'auto'}


def gamut_of(p):
    """vpd's gamut and gamut_map: what its 3D table maps the colours into, and how."""
    if 'rest' in direct_of(p):      # nothing is tone mapped: no table
        return 'bt2020', 'clip'
    table = p['gamut_mapping'] != 'matrix'
    gamut = {'sdr2020': 'bt2020', 'sdr2020_p3': 'p3', 'sdr709': 'bt709' if table else 'bt2020',
             'hdr10': 'bt2020'}[p['output_mode']]
    return gamut, (p['gamut_mapping'] if table else 'clip')
# tonemap.ko window_mode; the whole frame is measured in mode 4, which still finds the
# bars, for the aspect ratio report (Aspect)
WINDOW_MODE = {'frame': 4, 'bars': 1, 'bars_subs': 2}
ASPECT_HOLD = {'off': 0, 'instant': 1, 'fast': 2, 'normal': 4, 'careful': 8}   # tonemap.ko aspect_hold
TONEMAP_PARAMS = '/sys/module/tonemap/parameters'
SCENE = {'off': (0, 0), 'low': (2.0, 6.0), 'medium': (1.0, 3.0), 'high': (0.5, 1.5)}
# Light Speed for vpd. An iris: (light_hold share, light_cut_gap_s,
# light_cut_dark_s); Medium by eye on a JVC RS500, with Dim Only Below 50.
# Slow and slower wait for a scene of several shots: one long dark shot has no
# cut for them to close at. Slowest from a whole dark film
# (Alien, simulated from its frames, Dim Only Below 60: 9 moves, all in time;
# at 5 s 52, nearly half the closings over within 6 s and 7 openings late, as
# the iris hears nothing for 2.5 s after a move). A laser:
# (light_hold share, light_wait_s, light_fall stops a second): not tuned on one yet.
LIGHT_SPEED = {'slowest': (0.3, 10, 16), 'very_slow': (0.3, 5, 8), 'slow': (0.3, 4, 5), 'medium': (0.3, 9, 0),
               'fast': (0.2, 3, 0)}
LASER_SPEED = {'slowest': (0.4, 8, 0.3), 'very_slow': (0.35, 4, 0.3), 'slow': (0.3, 2, 0.3), 'medium': (0.3, 1, 0.5),
               'fast': (0.25, 0.5, 1)}
PROFILE_NAME_MAX = 40
PROFILE_ID = re.compile(r'[A-Za-z0-9_-]{1,32}')     # what /api/profiles/<id> can address
UNDO_DEPTH = 20


class Light:
    """Light modulation's exchange with a controller (plan R-L): vpd publishes the
    wanted share of full light (run/light_wanted); the controller drives the
    projector and reports the share it reached (PUT /api/light), which vpd
    compensates for (run/light_applied: the share, when it was last reported
    and when the projector took it; ignored after 5 s without a report).

    While the `light_timing` test pattern shows (Pattern), the box asks for
    full light and the pattern's `low` in turns instead, by the same exchange,
    and changes the pattern's colour Light Delay after the projector took each
    level (run/light_flip, drawn by vpin): what vpd does with the picture."""

    def __init__(self, run_dir, clock=time.time):
        self.wanted_path = os.path.join(run_dir, 'light_wanted')
        self.applied_path = os.path.join(run_dir, 'light_applied')
        self.flip_path = os.path.join(run_dir, 'light_flip')
        self.pattern = Pattern(run_dir, clock)
        self.levels = LightLevels(self)
        self.clock = clock
        self.lock = threading.Lock()
        self.delay = lambda: 150         # Light Delay now, ms
        self.rate = lambda: None         # the input's frame rate
        self.flips = []                  # this test's colour changes: [low, when, Light Delay], for a video of it
        self.flips_of = None             # the test's start
        self.device = None               # what the controller drives, when it says: 'iris' or 'laser'
        self.on_device = lambda device: None
        self.report_ms = None            # the last change: how long after the projector took it its report came
        self.jvc = None                  # jvclight.JvcLight: the box's own controller, when a JVC answers it
        self.other_at = None             # when another controller last reported
        self.planned = False             # the level last reported was announced, not sent yet

    @staticmethod
    def _read(path):
        """(share, when written, when the projector took it), or Nones."""
        try:
            v = [float(x) for x in (read_text(path) or '').split()[:3]]
            return v[0], v[1], v[2] if len(v) > 2 else v[1]
        except (ValueError, IndexError):
            return None, None, None

    def timing(self):
        """The light_timing pattern showing now, or None."""
        p = self.pattern.view()
        return p if p.get('kind') == 'light_timing' else None

    def view(self, mode):
        w, wt, _ = self._read(self.wanted_path)
        a, at, _ = self._read(self.applied_path)
        now = self.clock()
        t, lv = self.timing(), self.levels
        deep = (read_text(self.wanted_path) or '').split()[2:3] == ['1'] and wt is not None and now - wt < 3
        if lv.hold is not None:          # the positions themselves are asked for
            mode, w, wt = 'off', None, None
        if t:                            # full light first, then in turns
            low = int((now - t['start']) / t['every_s']) % 2 == 1
            mode, w, wt = 'on', t['low'] / 100 if low else 1.0, now
        fresh = at is not None and now - at <= 5
        return {'mode': mode, 'wanted': w, 'wanted_age_s': round(now - wt, 2) if wt else None,
                'applied': a if fresh else None, 'applied_age_s': round(now - at, 2) if at else None,
                'deep': bool(deep and not t and lv.hold is None), 'lead_ms': light_lead(self.delay()), 'due_ms': self.due(now) if not t and lv.hold is None else None, 'delay_ms': self.delay(), 'device': self.device, 'rate': self.rate(), 'flips': self.flips, 'hold': lv.hold, 'table': lv.table,
                'controller': self.jvc.view() if self.jvc and self.jvc.active() else None,
                'timing': {'every_s': t['every_s'], 'low': t['low'], 'left_s': t['left_s'],
                           'report_ms': self.report_ms} if t else None}

    def due(self, now):
        """In how many ms the command must go out for `wanted` to land on the
        cut it is for; None when it is for none, or that is past."""
        try:
            at = float((read_text(self.wanted_path) or '').split()[3])
        except (ValueError, IndexError):
            return None
        ms = round((at - now) * 1000 - self.delay())
        return ms if at > 0 and 0 < ms < 5000 else None

    def set_applied(self, body, delay_ms=0):
        """A controller's report. `age_ms`: how long ago the projector took the
        level (0 when the controller does not say). `delay_ms`: Light Delay."""
        if not isinstance(body, dict):
            raise ValueError('a JSON object is needed')
        if any(k in body for k in ('hold', 'error', 'table')):
            return self.levels.report(body)
        share, age = body.get('applied'), body.get('age_ms', 0)
        if isinstance(share, bool) or not isinstance(share, (int, float)) or not 0 < share <= 1:
            raise ValueError('applied: a share of full light, 0 < x <= 1')
        if isinstance(age, bool) or not isinstance(age, (int, float)) or not age >= -5000:
            raise ValueError('age_ms: milliseconds, -5000 or more (below 0: the command goes out that much later)')
        ramp = body.get('ramp_ms')
        if ramp is not None and (isinstance(ramp, bool) or not isinstance(ramp, (int, float)) or not 0 <= ramp <= 10000):
            raise ValueError('ramp_ms: milliseconds, 0 to 10000')
        path = body.get('path')
        if path is not None and (ramp is None or not isinstance(path, list) or not 1 <= len(path) <= 16 or any(
                isinstance(x, bool) or not isinstance(x, (int, float)) or not 0 < x <= 1 for x in path)):
            raise ValueError('path: 1 to 16 shares, 0 < x <= 1, with a ramp_ms')
        planned = body.get('planned', False)
        if not isinstance(planned, bool):
            raise ValueError('planned: true while the command for the level has not gone out yet')
        device = body.get('device')
        if device not in (None, 'iris', 'laser'):
            raise ValueError("device: 'iris' or 'laser'")
        if device and device != self.device:
            self.device = device
            self.on_device(device)
        with self.lock:
            now = self.clock()
            was, at, taken = self._read(self.applied_path)
            if was is None or now - at > 5:
                was = None
            changed = was is None or abs(was - share) > 1e-4
            # A level reported again keeps the time it was taken, but for one
            # that was announced and has now gone out: at another moment than
            # planned, when the projector's wire was not free for it.
            sent = not changed and self.planned and not planned
            self.planned = planned
            if changed or sent:
                taken = now - min(age, 60000) / 1000
            write_atomic(self.applied_path, f'{share:.4f} {now:.3f} {taken:.3f}'
                                            + ('' if ramp is None else f' {ramp:.0f}')
                                            + ''.join(f' {x:.4f}' for x in path or []) + '\n')
            if sent and self.timing() and self.flips and \
                    (read_text(self.flip_path) or '').split()[:1] == [str(self.flips[-1][0])]:
                when = round(taken + delay_ms / 1000, 3)
                write_atomic(self.flip_path, f'{self.flips[-1][0]} {when:.3f}\n')
                self.flips[-1][1] = when
            t = self.timing() if changed else None
            if t:
                low = share < (was if was is not None else (1 + t['low'] / 100) / 2)
                self.report_ms = round((now - taken) * 1000) if was is not None else None
                # An iris goes step by step: the colour changes with the first.
                if (read_text(self.flip_path) or '0').split()[0] != str(int(low)):
                    write_atomic(self.flip_path, f'{int(low)} {taken + delay_ms / 1000:.3f}\n')
                    if self.flips_of != t['start']:
                        self.flips, self.flips_of = [], t['start']
                    self.flips = self.flips[-299:] + [[int(low), round(taken + delay_ms / 1000, 3), delay_ms] + ([self.rate()] if self.rate() else [])]


class LightLevels:
    """The light at each of the projector's steps, for a phone's video of it:
    the `light_levels` pattern, a grey over the whole screen. A controller
    holds the device's positions (GET /api/light `hold`: a position's number, 0
    the most light; PUT {"hold", "positions", "shares"} when it is there), and
    the picture is made as much brighter as its present table says the light is
    lower: the screen stays as bright as it was, and only the table's error is
    seen. The light goes back and forth between each position and the next
    CYCLES times, and in the same rhythm, at a few positions, the picture by
    NUDGE. A phone makes up for what it sees, and drifts; it does so alike for
    both, so their ratio is the error. A patch changes colour at the start and
    the end only, for the video's clock (a phone's exposure follows colours
    too: seen 2026-12-29, +-6 % of the grey beside it)."""

    REF = 122                                    # the grey at full light, 8 bit code
    NUDGE = 0.9                                  # of the light
    CYCLES = 4
    LEAD_S, PART_S = 25.0, 1.0
    SYNC_S = (1.0, 0.8, 1.2, 0.9, 1.1, 1.0, 0.8, 1.2)    # each colour of the patch, at the start and the end
    PATCH = ((205, 120, 0), (0, 110, 255))       # vposd's TIMING_COLOURS
    HOLD_WAIT_S = 20.0                           # for a controller to be at a position

    def __init__(self, light, sleep=time.sleep):
        self.light, self.sleep, self.lock = light, sleep, threading.Lock()
        self.state, self.error = None, None      # None, lead, running, done, failed
        self.hold = self.at = None
        self.taken, self.lag = 0.0, 0.2          # when the last position's command went out; the light's lag
        self.delay_ms = None                     # Light Delay in the test
        self.gamma = 2.2                         # the display's, as the picture is made for it
        self.positions, self.shares, self.marks = [], [], []
        self.table = None                        # {"id", "positions", "shares", "taken"}: for the controller to keep
        self.starts, self.start, self.parts = 0, 0.0, 0

    def view(self):
        with self.lock:
            return {'state': self.state, 'error': self.error, 'positions': list(self.positions),
                    'shares': list(self.shares), 'marks': [list(m) for m in self.marks], 'nudge': self.NUDGE, 'delay_ms': self.delay_ms, 'ref': self.REF, 'gamma': self.gamma,
                    'parts': self.parts,
                    'lead_s': max(0, round(self.start + self.LEAD_S - self.light.clock())) if self.state == 'lead' else 0}

    def report(self, body):
        """A controller holds a position, cannot, or has kept the new table."""
        with self.lock:
            if 'table' in body:
                if self.table and body['table'] == self.table['id']:
                    self.table['taken'] = True
                return
            if 'error' in body:
                self.error = str(body['error'])[:300]
                return
            pos, now = body.get('positions'), body.get('shares') or []
            if not isinstance(pos, list) or not 2 <= len(pos) <= 32 or not all(is_real(x) for x in pos):
                raise ValueError('positions: the device\'s 2 to 32 values, the most light first')
            if now and (not isinstance(now, list) or len(now) != len(pos) or not all(is_real(x) and 0 < x <= 1 for x in now)):
                raise ValueError('shares: one for each position, 0 < x <= 1')
            if isinstance(body['hold'], bool) or body['hold'] not in range(len(pos)):
                raise ValueError('hold: the number of a position')
            age = body.get('age_ms') or 0
            if not is_real(age) or age < -5000:
                raise ValueError('age_ms: milliseconds, -5000 or more')
            if self.at != body['hold']:
                self.taken = self.light.clock() - min(age, 5000) / 1000
            self.positions, self.shares, self.at, self.error = pos, now, body['hold'], None

    def set_table(self, body):
        """The measured shares, for the controller to keep in its table."""
        shares = body.get('shares') if isinstance(body, dict) else None
        with self.lock:
            if not isinstance(shares, list) or len(shares) != len(self.positions) or not shares:
                raise ValueError('shares: one for each position of the last test')
            if not all(is_real(x) and 0 < x <= 1 for x in shares) or shares[0] != 1 or any(
                    b >= a for a, b in zip(shares, shares[1:])):
                raise ValueError('shares: 1 first, then each less than the one before')
            self.table = {'id': uuid.uuid4().hex[:12], 'positions': list(self.positions),
                          'shares': [round(float(x), 4) for x in shares], 'taken': False}
            limit = body.get('fast_limit')
            if limit is not None:
                if isinstance(limit, bool) or limit not in self.positions:
                    self.table = None
                    raise ValueError('fast_limit: one of the positions')
                self.table['fast_limit'] = limit

    def begin(self, gamma=2.2, delay_ms=150, ramp_ms=100):
        with self.lock:
            self.delay_ms = delay_ms
            self.gamma, self.lag = gamma, (delay_ms + min(ramp_ms, 250) / 2) / 1000
            self.starts += 1
            me = self.starts
            self.state, self.error, self.at, self.hold = 'lead', None, None, 0
            self.marks, self.table, self.positions, self.shares = [], None, [], []
            self.start, self.parts = self.light.clock(), 0
        threading.Thread(target=self.run, args=(me,), daemon=True, name='light-levels').start()

    def run(self, me):
        try:
            self.test(me)
            end, err = 'done', None
        except InterruptedError:
            end, err = 'failed', 'The test was stopped before its end.'
        except Exception as e:
            end, err = 'failed', str(e)
        with self.lock:
            if me == self.starts:
                self.state, self.error, self.hold = end, err, None
                mine = True
            else:
                mine = False
        if mine and self.light.pattern.view().get('kind') == 'light_levels':
            self.light.pattern.clear()

    def wait(self, me, until, ready=lambda: False):
        while self.light.clock() < until and not ready():
            if me != self.starts or self.light.pattern.view().get('kind') != 'light_levels':
                raise InterruptedError
            self.sleep(0.05)

    def reach(self, me, pos):
        with self.lock:
            self.hold = pos
        self.wait(me, self.light.clock() + self.HOLD_WAIT_S, lambda: self.at == pos)
        if self.at != pos:
            raise RuntimeError(f'{self.error}. Is the projector on and warmed up?' if self.error else
                               'No controller holds the projector\'s light. Is the projector on, and the '
                               'controller (Symphony) up to date?')

    def code(self, pos, nudge=1.0):
        """The grey that is as bright at `pos` as REF at full light, by the present table."""
        return min(255, round(self.REF * (nudge / self.share[pos]) ** (1 / self.gamma)))

    def show(self, when, pos, code, patch=None, block=None):
        """The grey `code` at `when`, the patch 1 (blue), 0 (amber) or gone."""
        with self.lock:
            self.marks.append([patch, round(when, 3), pos, code, block])
        colour = [code] * 3 if patch is None else [round(c * code / 255) for c in self.PATCH[patch]]
        write_atomic(self.light.flip_path, f'0 {when:.3f} ff{code:02x}{code:02x}{code:02x} '
                                           'ff{:02x}{:02x}{:02x}\n'.format(*colour))

    def part(self, me, block, pos, nudge=1.0):
        """A part of the test: the grey, with the light at `pos`."""
        moves = self.at != pos
        self.reach(me, pos)
        # With the light, as a film's picture: its first step is half done Light
        # Delay and half a Light Ramp after the command goes out. A nudge comes
        # as long after its beginning, for one rhythm.
        ahead = light_lead(self.light.delay()) / 1000 + self.lag
        when = self.taken + self.lag if moves else self.light.clock() + ahead + 0.05
        self.show(when, pos, self.code(pos, nudge), None, block)
        self.wait(me, when + self.PART_S - ahead)

    def sync(self, me):
        """The patch in one colour and the other: the video's clock."""
        for i, s in enumerate(self.SYNC_S):
            self.show(self.light.clock() + 0.05, 0, self.REF, (i + 1) % 2)
            self.wait(me, self.light.clock() + s)

    def test(self, me):
        self.wait(me, self.start + self.LEAD_S)
        self.reach(me, 0)
        n = len(self.positions)
        self.share = self.shares or [1 - 0.75 * i / (n - 1) for i in range(n)]
        nudged = sorted({0, n // 3, 2 * n // 3, n - 1})
        each = 1 + 2 * self.CYCLES
        with self.lock:
            self.state = 'running'
            self.parts = each * (n - 1 + len(nudged)) + 2 * len(self.SYNC_S) + 2
        self.sync(me)
        self.show(self.light.clock() + 0.05, 0, self.REF)
        self.wait(me, self.light.clock() + 3.0)      # the phone settles from the colours
        for pos in range(n):
            if pos in nudged:
                for i in range(each):
                    self.part(me, f'n{pos}', pos, self.NUDGE if i % 2 else 1.0)
            if pos < n - 1:
                for i in range(each):
                    self.part(me, f's{pos}', pos + i % 2)
        self.reach(me, 0)
        self.show(self.taken + self.lag, 0, self.REF)
        self.wait(me, self.light.clock() + 6.0)      # all the way back, the picture ahead of it
        self.sync(me)
        self.wait(me, self.light.clock() + 2.0)


def light_lands(delay_ms):
    """How long after vpd asks for a level its picture can change at the
    soonest: the announcement, then Light Delay."""
    return light_lead(delay_ms) + round(delay_ms)


CUT_SPARE_MS = 200       # a cut's move is asked for this much sooner still: the controller's polling, a slow first move


def light_lead(delay_ms):
    """How long before it goes out a controller announces a command: the
    picture starts Light Delay after it, its curves are made a few frames
    before they are shown, and the announcement takes a moment to arrive."""
    return max(0, 200 - round(delay_ms))


def is_real(x):
    return not isinstance(x, bool) and isinstance(x, (int, float)) and math.isfinite(x)


def write_atomic(path, text):
    """Write a small file whole: a temporary file of its own (two requests at
    once never share one), then renamed over `path`."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + '.', suffix='.tmp', dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(text)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def profile_defaults():
    return {e['key']: e['default'] for e in PROFILE_SCHEMA}


def check_value(entry, value):
    """The value as stored, or raise ValueError naming the problem."""
    t = entry['type']
    if t == 'choice':
        for v, _ in entry['choices']:
            if value == v or (isinstance(v, (int, float)) and isinstance(value, (int, float))
                              and not isinstance(value, bool) and float(value) == float(v)):
                return v
        raise ValueError(f"{entry['key']}: {value!r} is not one of {[c[0] for c in entry['choices']]}")
    if t == 'number':
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{entry['key']}: a number is needed")
        if not entry['min'] <= value <= entry['max']:
            raise ValueError(f"{entry['key']}: {value} is outside {entry['min']}..{entry['max']}")
        step = entry.get('step')
        if step:
            value = round(round((value - entry['min']) / step) * step + entry['min'], 6)
        return int(value) if float(value).is_integer() and isinstance(entry['default'], int) else value
    if t == 'text':
        if not isinstance(value, str) or not value.strip() or len(value) > entry['max_length']:
            raise ValueError(f"{entry['key']}: 1-{entry['max_length']} characters")
        return value.strip()
    raise ValueError(f"{entry['key']}: unknown type")


SCHEMA_BY_KEY = {e['key']: e for e in PROFILE_SCHEMA}
PROC_BY_KEY = {e['key']: e for e in PROCESSOR_SCHEMA}


def old_screen(proc):
    """A store's or an export's processor settings with the Stretch or
    Panorama Screen mode of before 2026-12-18 in today's settings (the same
    placement): Screen Ratio 1.78 with Narrower Pictures Stretch or Panorama
    (they had no Trim or Zoom). Any other mode: `proc` as it is. The old
    Image Shift mode (`shift`) is not carried over: it reads as Off."""
    mode = proc.get('screen_mode')
    if mode in ('stretch', 'panorama'):
        return dict(proc, screen_mode='ratio', screen_ratio=1.78, screen_narrower=mode,
                    screen_shift='off', screen_trim=0, screen_zoom=100)
    return proc


def old_source_direct(p):
    """A profile from when Source Direct was a Video Output Format (before
    2026-12-29) in today's settings: Source Direct All, and the output format
    its default (the old choice says nothing of one)."""
    if p.get('output_mode') != 'source':
        return p
    p = {k: v for k, v in p.items() if k != 'output_mode'}
    p.setdefault('source_direct', 'all')
    return p


# ---- the store -----------------------------------------------------------------

class Store:
    def __init__(self, path, run_dir, kernel_params=KERNEL_PARAMS, tonemap_params=TONEMAP_PARAMS,
                 video_class=VIDEO_CLASS, pq_reg=PQ_REG):
        self.path, self.run_dir, self.kernel_params = path, run_dir, kernel_params
        self.tonemap_params, self.video_class = tonemap_params, video_class
        self.pq_reg = pq_reg
        self._dejaggy = None             # the edge smoothing bit as last written
        self._scale_tables = (None, None)    # ((v, h) sharpness, the two tables made for it)
        self.compare_until = 0.0         # monotonic time Compare ends (0: off)
        self.compare_timer = None
        self.low_latency_until = 0.0     # monotonic time Low Latency ends (0: off)
        self.low_latency_timer = None
        self.lock = threading.RLock()
        self.undo = []
        self.on_change = None            # called after every saved change (the input EDID)
        self.rate = None                 # the input's frame rate, last seen (look-ahead in time)
        self.save_error = None           # why the settings could not be saved, last time
        self.light_device = None         # what the light's controller drives: 'iris', 'laser' or not said
        self.pattern_showing = lambda: False     # a test pattern is on the screen (Pattern)
        self.input_since = None          # when the input last appeared (monotonic), None: none now
        self.mono = time.monotonic
        self.display_ms = 0              # the video latency the display's EDID says it has (follow_display)
        self.buffers = None              # vdin0's buffers for the input captured (follow_buffers)
        self.lldv = False                # the input is Dolby Vision low latency (follow_lldv)
        self.sdr = set()                 # the Auto Low Latency choices that take the input (follow_sdr)
        self.sdr_readings = {}           # how many times in a row each has
        self.hdr_kind = None             # the input is 'hdr10plus' or 'hdr10' (follow_direct)
        self.hdr_kind_gone = 0           # readings in a row that say another
        self.passing_dv = False          # vpin passes a standard Dolby Vision picture on (follow_direct)
        self.picture_live = None         # the picture's delay measured now, ms (follow_picture)
        self.lldv_served = None          # the target in the EDID the input presents (None: not known yet)
        self.data = self._load()
        if not os.path.exists(self.path):
            self.save()                  # a new store keeps its store_id from the start
        self.write_engine()

    def _fresh(self):
        pid = 'p1'
        # store_id names THIS settings store: a new one each time a box starts
        # with no settings, kept across saves and imports. A client keeping a
        # backup restores only onto a store it has not seen,
        # so a box whose owner simply chose the default settings keeps them.
        return {'schema_version': SCHEMA_VERSION, 'store_id': uuid.uuid4().hex,
                'defaults_applied': sorted(NEW_DEFAULTS),
                'processor': {e['key']: e['default'] for e in PROCESSOR_SCHEMA},
                'profiles': [dict(id=pid, name='Film', **profile_defaults())],
                'active_profile': pid}

    def _valid(self, d):
        """The stored data, repaired key by key against the schema."""
        if not isinstance(d, dict) or d.get('schema_version') != SCHEMA_VERSION:
            raise ValueError('not a settings file of this version')
        if not isinstance(d.get('processor', {}), dict) or not isinstance(d.get('profiles', []), list) \
                or not all(isinstance(p, dict) for p in d.get('profiles', [])):
            raise ValueError('not a settings file: processor is an object, profiles a list of objects')
        out = self._fresh()
        if isinstance(d.get('store_id'), str) and re.fullmatch(r'[0-9a-f]{32}', d['store_id']):
            out['store_id'] = d['store_id']
        proc = old_screen(d.get('processor', {}))
        for k, e in PROC_BY_KEY.items():
            if k in proc:
                try:
                    out['processor'][k] = check_value(e, proc[k])
                except ValueError:
                    pass
        # A default changed for every box, once: a store that has not had it yet
        # gets the new values whatever it held, and is marked; from then on
        # what it holds is the owner's choice and stays.
        had = d.get('defaults_applied')
        had = {x for x in had if isinstance(x, str)} if isinstance(had, list) else set()
        for name, values in NEW_DEFAULTS.items():
            if name not in had:
                out['processor'].update(values)
        out['defaults_applied'] = sorted(had | set(NEW_DEFAULTS))
        profiles, ids = [], set()
        for p in map(old_source_direct, d.get('profiles', [])):
            pid = p.get('id')
            if not isinstance(pid, str) or not PROFILE_ID.fullmatch(pid) or pid in ids:
                pid = uuid.uuid4().hex[:8]           # an id the API cannot address, or one used twice
            ids.add(pid)
            name = p.get('name') if isinstance(p.get('name'), str) else ''
            q = dict(id=pid, name=name.strip()[:PROFILE_NAME_MAX] or 'Profile', **profile_defaults())
            for k, e in SCHEMA_BY_KEY.items():
                if k in p:
                    try:
                        q[k] = check_value(e, p[k])
                    except ValueError:
                        pass
            profiles.append(q)
        if profiles:
            out['profiles'] = profiles
        ids = [p['id'] for p in out['profiles']]
        out['active_profile'] = d.get('active_profile') if d.get('active_profile') in ids else ids[0]
        return out

    def _load(self):
        for path in (self.path, self.path + '.prev'):
            try:
                with open(path) as f:
                    raw = json.load(f)
                data = self._valid(raw)
                if raw.get('store_id') != data['store_id'] or \
                        raw.get('defaults_applied') != data['defaults_applied']:
                    # A file from before store_id: give it one and keep it.
                    # One that just took a new default: keep that it did.
                    self.data = data
                    self.save()
                return data
            except Exception as e:             # whatever is wrong with it: the previous copy, then defaults
                if os.path.exists(path):
                    print(f'vpapi: {path}: {e!r}', flush=True)
        return self._fresh()

    def save(self):
        # A box that lost its drive still does what it is told, until it restarts
        # (seen 2026-12-30: the settings were kept, shown, and not used).
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + '.tmp'
            with open(tmp, 'w') as f:
                json.dump(self.data, f, indent=1)
                f.flush()
                os.fsync(f.fileno())
            if os.path.exists(self.path):
                os.replace(self.path, self.path + '.prev')
            os.replace(tmp, self.path)
            self.save_error = None
        except OSError as e:
            self.save_error = f'Settings cannot be saved ({e.strerror or e}): the box does not reach its drive. They hold until it restarts.'
            print(f'vpapi: {self.save_error}', flush=True)
        self.write_engine()
        if self.on_change:
            self.on_change()

    def active(self):
        return next(p for p in self.data['profiles'] if p['id'] == self.data['active_profile'])

    def bypass_set(self):
        """Processing is on Bypass: the picture sent on exactly as it comes (not
        a Compare, which leaves out the tone mapping alone: no new EDID, no new
        output mode, so the two pictures follow each other at once)."""
        return self.data['processor'].get('processing') == 'bypass'

    def profile(self):
        """The active profile as it is in effect (bypass_profile)."""
        return bypass_profile(self.active()) if self.bypass_set() else self.active()

    def processor(self):
        """The processor settings as they are in effect (BYPASS_PROCESSOR)."""
        proc = self.data['processor']
        return dict(proc, **BYPASS_PROCESSOR) if self.bypass_set() else proc

    def write_engine(self):
        self.write_audio()
        p = self.profile()
        low, high = SCENE[p['scene_cut']]
        proc = self.data['processor']
        speed, laser = proc.get('light_speed', 'slow'), self.light_device == 'laser'
        hold, gap, dark = LIGHT_SPEED[speed]
        wait, fall = 0, 0.3              # not for an iris
        if laser:
            (hold, wait, fall), gap, dark = LASER_SPEED[speed], 1, 0
        lines = [f"display_peak={p['display_peak']}", f"display_black={p['display_black']}",
                 f"curve={p['curve']}", f"brightness={p['brightness']}", f"contrast={p['contrast']}",
                 f"knee={KNEE[p['knee']]}", f"percentile={p['peak_percentile']}",
                 f"smoothing={p['smoothing']}", f"scene_low={low}", f"scene_high={high}",
                 # an LLDV picture was mapped to the EDID's target: the engine's ceiling for the measured
                 # peak, and the source peak itself in Static mode
                 f"lldv_target={self.lldv_in_use() if self.lldv else 0}",
                 f"fixed_peak={((self.lldv and self.lldv_in_use()) or p['fixed_source_peak']) if p['mode'] == 'fixed' else 0}",
                 f"gamma={'pq' if p['output_mode'] == 'hdr10' else p['display_gamma']}",
                 f"gamut={gamut_of(p)[0]}", f"gamut_map={gamut_of(p)[1]}",
                 f"knee_default={p['knee_position']}",
                 f"knee_min={KNEE_RANGE[p['knee_range']][0]}", f"knee_max={KNEE_RANGE[p['knee_range']][1]}",
                 f"slope_tuning={p['highlight_slope']}", f"dark_boost={DARK_BOOST[p['dark_boost']]}",
                 f"slope_offset={p['slope_offset']}", f"knee_offset={p['bt2390_knee']}",
                 f"linear_knee={p['mobius_knee']}", f"shadow_lift={p['shadow_lift']}",
                 f"shadow_depth={p.get('shadow_depth', 0) / 100}",
                 f"index_luma={HIGHLIGHT[p['highlight_colour']][0]}",
                 f"peak_mix={HIGHLIGHT[p['highlight_colour']][1]}",
                 f"peak_limit={PEAK_LIMIT[p['peak_limit']]}", f"la_cut={p['lookahead_cut']}", f"governor={p.get('governor', 3)}", f"meta_detect={1 if p.get('meta_scene_detect', 'off') == 'on' else 0}",
                 f"dv_trim={1 if p.get('dv_trims') == 'on' else 0}",
                 f"hp_curve={HP_CURVE[p.get('hdr10plus_curve', 'hdr10plus')]}",
                 f"dv_curve={1 if p.get('dv_curve', 'dolby') == 'dolby' else 0}",
                 f"dv_top={1 if p.get('dv_highlights', 'film') == 'picture' else 0}",
                 f"light_min={self.data['processor'].get('light_min', 0) / 100}",
                 f"light={1 if self.data['processor'].get('light_mode') == 'on' else 0}",
                 f"light_max_area={self.data['processor'].get('light_max_area', 1)}",
                 f"light_strength={self.data['processor'].get('light_strength', 0.1)}",
                 f'light_fall={fall}', f'light_hold={hold}', f'light_wait_s={wait}', 'light_margin=0.05',
                 'light_big=0.25', f'light_cuts={int(not laser)}', f'light_cut_gap_s={gap}', f'light_cut_dark_s={dark}',
                 f"light_deep={1 if self.data['processor'].get('light_deep') == 'on' else 0}",
                 f"light_dark={self.data['processor'].get('light_dark', 100) / 100}",
                 f'light_delay_ms={self.light_delay()}',
                 f'light_lead_ms={light_lands(self.light_delay())}',
                 f'light_cut_ahead_ms={light_lands(self.light_delay()) + CUT_SPARE_MS}',
                 f"light_ramp_ms={self.data['processor'].get('light_ramp', 400)}",
                 f"lookahead={self.lookahead_frames()}"]
        os.makedirs(self.run_dir, exist_ok=True)
        path = os.path.join(self.run_dir, 'engine.conf')
        text = f"# written by vpapi from profile {p['name']!r}\n" + '\n'.join(lines) + '\n'
        # unchanged (a Menu Timeout or Screen change): not rewritten, as vpd
        # rereads it on every write (a new look-ahead window, the 3D LUT)
        if read_text(path) != text:
            with open(path + '.tmp', 'w') as f:
                f.write(text)
            os.replace(path + '.tmp', path)
        self.write_kernel()

    def _write_param(self, path, want, what):
        """Write `want` to a kernel parameter file unless it holds it already;
        True when written."""
        if not os.path.exists(path):           # a kernel or module without it
            return False
        try:
            if (read_text(path) or '').strip() == want:
                return False
            with open(path, 'w') as f:
                f.write(want + '\n')
            return True
        except OSError as e:                   # a kernel or module without it
            print(f'vpapi: {what}: {e}', flush=True)
            return False

    def scaler_enlarges(self):
        """Is the video scaler enlarging the picture (in one direction at least,
        shrinking it in neither)? From the video layer's own state: its
        phase steps, source pixels an output pixel in 24-bit fractions."""
        text = read_text(os.path.join(self.video_class, 'video_state')) or ''
        h = re.search(r'hscale phase step (0x[0-9a-fA-F]+)', text)
        v = re.search(r'vscale phase step (0x[0-9a-fA-F]+)', text)
        if not h or not v:
            return False
        h, v = int(h.group(1), 16), int(v.group(1), 16)
        return 0 < h <= 1 << 24 and 0 < v <= 1 << 24 and (h < 1 << 24 or v < 1 << 24)

    def write_scaler(self):
        """The scaler's filters. Custom: our tables (scalefilter), forced on
        both axes (they share one precision switch) while the picture is being
        enlarged; a forced table would serve a shrink too, so then, and for
        every other choice, the kernel's tables. True when the scaler must
        load its filters again."""
        proc = self.processor()
        choice = proc.get('scaling', 'auto')
        kp = lambda name: os.path.join(self.kernel_params, name)
        custom = choice == 'custom' and self.scaler_enlarges()
        changed = False
        if custom:
            key = (proc.get('scaling_sharpness_v', 6), proc.get('scaling_sharpness_h', 5))
            if self._scale_tables[0] != key:
                self._scale_tables = (key, scalefilter.tables(*key))
            vt, ht = self._scale_tables[1]
            changed |= self._write_param(kp('test_pps_v_coef'), vt, 'scaling')
            changed |= self._write_param(kp('test_pps_h_coef_8tap'), ht, 'scaling')
        for name in ('force_pps_vcoef_update', 'force_pps_hcoef_update'):
            changed |= self._write_param(kp(name), '1' if custom else '0', 'scaling')
        if custom and changed:          # a forced table is loaded when this is set
            self._write_param(os.path.join(self.video_class, 'load_pps_coefs'), '1', 'scaling')
        h, v = SCALERS.get(choice, SCALERS['auto'])
        changed |= self._write_param(kp('horz_scaler_filter_8tap'), str(h), 'scaling')
        changed |= self._write_param(kp('vert_scaler_filter'), str(v), 'scaling')
        return changed

    def follow_scaler(self):
        """Custom follows the resize in effect (called every second)."""
        if self.processor().get('scaling') == 'custom' and self.write_scaler():
            self._write_param(os.path.join(self.video_class, 'force_property_change'), '1', 'scaling')

    def write_kernel(self):
        """The kernel's part of the settings. A force_sdr_out change counts as a
        signal change: the next frame is processed and labelled the new way."""
        p, proc = self.profile(), self.processor()
        # a Compare: nothing of ours in the path. (Processing on Bypass is
        # Source Direct All with nothing held: profile().)
        bypass = self.compare_left() > 0 and not self.bypass_set()
        # Source Direct: nothing tone mapped, as in a Compare, but the look-ahead
        # is kept. `direct`: the input now is sent on by the kernel's own
        # handling (every input with All, an HDR10+ or HDR10 one when chosen), an
        # HDR10+ one with its packets (tonemap.ko pass.c). A standard Dolby Vision
        # one is vpin's (run_dir/source_direct, below): the kernel then sends
        # it on whatever force_sdr_out says, which stays as it is for the
        # picture after it; only our curve and its 3D table are taken out.
        sends = frozenset() if bypass else direct_of(p)
        direct = 'rest' in sends or self.hdr_kind in sends
        self._write_param(os.path.join(self.tonemap_params, 'pass_hp'),
                          '1' if direct and 'hdr10plus' in sends else '0', 'source_direct')
        # the video layer's black clip out of the way (tonemap.ko pass.c)
        self._write_param(os.path.join(self.tonemap_params, 'pass_exact'),
                          '1' if self.bypass_set() else '0', 'processing')
        # Passed on: the stock HDR handling (force_sdr_out 0) and the chip's own
        # curve (hdr10_tm_sel 1) instead of ours (2, the tonemap.ko hook).
        # HDR10 out: what the display is told the picture was made for (before the mode that uses it)
        self._write_param(os.path.join(self.kernel_params, 'vp_hdr10_out'),
                          f"{round(p['display_peak'])},{round(p['display_black'] * 10000)},"
                          f"{round(p['display_peak'])},0", 'output_mode')
        self._write_param(os.path.join(self.kernel_params, 'force_sdr_out'),
                          '0' if bypass or direct else str(force_sdr_out_of(p)), 'output_mode')
        # SDR video into that format (kernel patch 0031, which leaves it alone
        # while force_sdr_out is 0): the curves first, then what loads them
        # A test pattern is for measuring the display as films are shown on it:
        # while one shows, an SDR input goes out in the output's format whatever
        # SDR Input says, so the display is in the mode the films use.
        sdr = sdr_curves_of(dict(p, sdr_input='output') if self.pattern_showing() else p)
        for name, table in zip(('vp_sdr_eo', 'vp_sdr_oe'), sdr or ()):
            self._write_param(os.path.join(self.kernel_params, name), ','.join(map(str, table)), 'sdr_input')
        self._write_param(os.path.join(self.kernel_params, 'vp_sdr_map'),
                          str(sdrmap.token(*sdr) if sdr else 0), 'sdr_input')
        self._write_param(os.path.join(self.kernel_params, 'hdr10_tm_sel'),
                          '1' if bypass or direct or ('dv' in sends and self.passing_dv) else '2', 'processing')
        self._write_param(os.path.join(self.tonemap_params, 'lookahead'),
                          str(self.lookahead_frames()), 'lookahead')
        self._write_param(os.path.join(self.tonemap_params, 'aspect_hold'),
                          str(self.aspect_hold()), 'aspect_switch')
        self._write_param(os.path.join(self.tonemap_params, 'aspect_narrow'),
                          '1' if proc.get('aspect_narrower', 'off') == 'on' else '0',
                          'aspect_narrower')
        self._write_param(os.path.join(self.tonemap_params, 'window_mode'),
                          str(WINDOW_MODE[p['measure']]), 'measure')
        # the gain indexed by luminance, and the captured frames' luminance measured for it
        for name in ('capture_luma', 'index_mode'):
            self._write_param(os.path.join(self.tonemap_params, name),
                              str(HIGHLIGHT[p['highlight_colour']][0]), 'highlight_colour')
        # tonemap.ko's GPU scaler: frames handed to vpscale (not in Bypass, nor with too short a look-ahead)
        self._write_param(os.path.join(self.tonemap_params, 'gs'),
                          '1' if gpu_scaler_of(proc) and not bypass and not direct and self.lookahead_frames() else '0',
                          'scaler')
        changed = self.write_scaler()
        sr = 'Y' if proc.get('super_resolution') == 'on' else 'N'
        path = os.path.join(self.kernel_params, 'super_scaler')
        if (read_text(path) or '').strip() not in ('', sr):
            changed |= self._write_param(path, '1' if sr == 'Y' else '0', 'super_resolution')
        if changed:                     # the scaler reloads its filters on a property change
            self._write_param(os.path.join(self.video_class, 'force_property_change'), '1', 'scaling')
        # Super Resolution's edge smoothing (SR0's dejaggy, enable bit 0 of
        # SRSHARP0_DEJ_CTRL): no kernel code writes it, and the chip starts
        # with it set, so Super Resolution changed a picture shown 1:1 (seen
        # 2026-12-24: bit for bit the same with it cleared). Written when the
        # setting is first applied and when it changes.
        dej = '1' if proc.get('edge_smoothing', 'off') == 'on' else '0'
        if dej != self._dejaggy and os.path.exists(self.pq_reg):
            try:
                with open(self.pq_reg, 'w') as f:
                    f.write(f'bw {SR0_DEJ_CTRL:x} {dej} 0 1\n')
                self._dejaggy = dej
            except OSError as e:
                print(f'vpapi: edge_smoothing: {e}', flush=True)
        try:
            os.makedirs(self.run_dir, exist_ok=True)
            path = os.path.join(self.run_dir, 'stereo')
            if read_text(path) != proc.get('stereo', 'auto') + '\n':
                with open(path + '.tmp', 'w') as f:
                    f.write(proc.get('stereo', 'auto') + '\n')
                os.replace(path + '.tmp', path)
            # (not with Source Direct All: the GPU scaler is not used then, and the chip's
            # own storage keeps a 4:2:2 input's 12 bits, where whole frames are 10;
            # vpin does the same for an HDR10+ or HDR10 input it is told is sent on)
            gpu = gpu_scaler_of(proc) and 'rest' not in direct_of(p)
            path = os.path.join(self.run_dir, 'scaler')            # vpin: frames stored whole for the GPU scaler
            if read_text(path) != ('gpu\n' if gpu else 'hardware\n'):
                write_atomic(path, 'gpu\n' if gpu else 'hardware\n')
            path = os.path.join(self.run_dir, 'scale.conf')        # vpscale: its filter
            text = f"sharpness={proc.get('gpu_sharpness', 0)}\n"
            if read_text(path) != text:
                write_atomic(path, text)
            path = os.path.join(self.run_dir, 'panel')             # vpin: 4096 wide output for a 17:9 panel
            if read_text(path) != proc.get('screen_panel', '16:9') + '\n':
                with open(path + '.tmp', 'w') as f:
                    f.write(proc.get('screen_panel', '16:9') + '\n')
                os.replace(path + '.tmp', path)
            path = os.path.join(self.run_dir, 'source_direct')     # vpin: the formats sent on
            # ('lldv': a low latency Dolby Vision input goes out with its own Dolby packet)
            want = (' '.join(k for k in ('dv', 'hdr10plus', 'hdr10') if k in sends) or 'none') + \
                (' lldv' if 'rest' in sends else '') + '\n'
            if read_text(path) != want:
                write_atomic(path, want)
            path = os.path.join(self.run_dir, 'bypass')            # vpin: the input's own mode and colour format out
            want = 'on\n' if self.bypass_set() else 'off\n'
            if read_text(path) != want:
                write_atomic(path, want)
            path = os.path.join(self.run_dir, 'output_depth')      # vpin: the output's colour depth
            if read_text(path) != f"{p.get('output_depth', 0)}\n":
                with open(path + '.tmp', 'w') as f:
                    f.write(f"{p.get('output_depth', 0)}\n")
                os.replace(path + '.tmp', path)
            path = os.path.join(self.run_dir, 'output_format')     # vpin: 4:2:2 asked for, or the depth's rule
            if read_text(path) != f"{p.get('output_format', 'auto')}\n":
                with open(path + '.tmp', 'w') as f:
                    f.write(f"{p.get('output_format', 'auto')}\n")
                os.replace(path + '.tmp', path)
        except OSError as e:
            print(f'vpapi: stereo: {e}', flush=True)

    def compare_left(self):
        return max(0.0, self.compare_until - time.monotonic())

    def follow_picture(self, taken_us):
        """The picture's delay measured by the kernel (taken_us; None: no
        frames going through). The sound follows it."""
        ms = round(taken_us / 1000) if taken_us and 0 < taken_us < 5000000 else None
        with self.lock:
            if ms is None and self.picture_live is None:
                return
            if (ms is None or self.picture_live is None or
                    abs(ms - self.picture_live) >= PICTURE_LIVE_STEP_MS):
                self.picture_live = ms
                self.write_audio()

    def picture_delay_ms(self, rate=None):
        """How long after a frame starts arriving it is shown: measured for
        the input playing (follow_picture), else the look-ahead and the box's
        own frames at this rate (none seen yet: LOOKAHEAD_RATE)."""
        if self.picture_live is not None and (
                rate is None or not self.rate or abs(rate - self.rate) < 0.05):
            return self.picture_live
        rate = rate or self.rate or LOOKAHEAD_RATE
        held = self.lookahead_frames(rate)
        if not held:
            return round(min(PICTURE_BOX_LEAD_MS, 250 / rate))
        return round((held + PICTURE_BOX_FRAMES) * 1000 / rate)

    def audio_delay_ms(self, rate=None):
        """What the sound is held: the picture's delay, the display's own when
        Add the Display's Delay asks for it, and the Audio Offset; never less
        than vpaudio holds it."""
        return max(AUDIO_DELAY_MIN_MS, self.picture_delay_ms(rate) + self.display_delay_added()
                   + self.data['processor'].get('audio_offset', 0))

    def display_delay_added(self):
        """The display's own delay in the sound's: what its EDID says, with
        Add the Display's Delay on."""
        return self.display_ms if self.data['processor'].get('audio_display_delay', 'off') == 'on' else 0

    def follow_display(self, ms):
        """The video latency the connected display's EDID says (0: none said)."""
        with self.lock:
            if ms != self.display_ms:
                self.display_ms = ms
                self.write_audio()

    def avr_delay(self):
        """How the AVR is told the picture's delay: 'off', 'edid' or 'cec'
        (off while the box carries the sound: both would hold it)."""
        p = self.data['processor']
        return p.get('avr_delay', 'off') if p.get('audio', 'on') == 'off' else 'off'

    def edid_delay_ms(self):
        """The picture's delay for the EDID: worked out, not measured (a figure
        that moves by a frame would announce the input again). Fixed: at
        24 fps as set, whatever plays. A controller's low-latency hold is left out."""
        p = self.data['processor']
        follow = p.get('avr_delay_rate', 'film') == 'follow'
        rate = round(self.rate) if follow and self.rate else LOOKAHEAD_RATE
        if self.bypass_set() or (follow and self.sdr_low_latency()):
            held = 0
        else:
            held = lookahead_frames_of(p, rate, self.buffers if follow else None)
        return round((held + PICTURE_BOX_FRAMES) * 1000 / rate) if held else PICTURE_BOX_LEAD_MS

    def write_audio(self):
        """vpaudio's file: whether it carries the sound, and the delay it holds
        (it reads the file again when it changes)."""
        text = (f"enabled={1 if self.data['processor'].get('audio', 'on') == 'on' else 0}\n"
                f"delay_ms={self.audio_delay_ms()}\n"
                f"offset_ms={self.data['processor'].get('audio_offset', 0)}\n")
        os.makedirs(self.run_dir, exist_ok=True)
        path = os.path.join(self.run_dir, 'audio.conf')
        if read_text(path) != text:
            write_atomic(path, text)

    def follow_light(self, device):
        """What the controller says it drives: 'iris' or 'laser' (not said: taken for an iris)."""
        with self.lock:
            if device != self.light_device:
                self.light_device = device
                self.write_engine()

    def light_delay(self):
        """Light Delay at the input's frame rate now, ms: the setting is for 60 Hz."""
        p = self.data['processor']
        return light_delay_at(p.get('light_delay', 150), p.get('light_delay_frames', 0), self.rate)

    def lookahead_frames(self, rate=None):
        if self.low_latency_left() > 0:
            return 0
        # Processing set to Bypass (not a Compare, which comes back in
        # seconds). An SDR input is held like any other: its frames are not
        # tone mapped, but the bars are found ahead (aspect ratio switching);
        # not with Auto Low Latency.
        if self.bypass_set() or self.sdr_low_latency():
            return 0
        return lookahead_frames_of(self.data['processor'], rate or self.rate, self.buffers)

    def sdr_low_latency(self):
        """The input is one Auto Low Latency takes: nothing is held."""
        return self.data['processor'].get('sdr_low_latency', 'off') in self.sdr

    def aspect_hold(self):
        """tonemap.ko's aspect_hold: the frames a new ratio holds before it is
        taken, while the Screen is on (0: switching off; the Screen then
        follows the bars by the vote, Aspect)."""
        proc = self.processor()
        if proc.get('screen_mode', 'off') == 'off':
            return 0
        return ASPECT_HOLD.get(proc.get('aspect_switch', 'normal'), 0)

    def low_latency_left(self):
        return max(0.0, self.low_latency_until - time.monotonic())

    def low_latency(self, body):
        """POST /api/lowlatency {"seconds": n}: no look-ahead for n s (0 to
        LOW_LATENCY_MAX_S), then the setting again by itself; 0 ends it now. Not
        saved: a controller showing an interactive picture (a menu) renews it
        while the picture is up, so a controller that goes away leaves the box
        as set. The look-ahead setting is unchanged."""
        n = (body or {}).get('seconds') if isinstance(body, dict) else None
        if isinstance(n, bool) or not isinstance(n, (int, float)) or not 0 <= n <= LOW_LATENCY_MAX_S:
            raise ValueError(f'seconds: 0 to {LOW_LATENCY_MAX_S}')
        with self.lock:
            if self.low_latency_timer:
                self.low_latency_timer.cancel()
                self.low_latency_timer = None
            self.low_latency_until = time.monotonic() + n if n else 0.0
            if n:
                self.low_latency_timer = threading.Timer(n + 0.05, self._low_latency_end)
                self.low_latency_timer.daemon = True
                self.low_latency_timer.start()
            self.write_engine()             # rewrites only what changed
        return {'low_latency_s': round(self.low_latency_left(), 1)}

    def _low_latency_end(self):
        with self.lock:
            if self.low_latency_left() > 0:     # renewed while this timer waited for the lock
                return
            self.low_latency_timer = None
            self.low_latency_until = 0.0
            self.write_engine()

    def lldv_target(self):
        """The peak (nits) the EDID's Dolby Vision block names: by LLDV Tone Mapping."""
        proc = self.data['processor']
        mode = proc.get('lldv_mode', 'shared')
        if mode == 'player':
            return edidedit.lldv_at_or_below(self.active()['display_peak'])
        if mode == 'shared':
            return edidedit.LLDV_SHARED[proc.get('lldv_shared', edidedit.LLDV_SHARED_DEFAULT)]
        return edidedit.LLDV_ALL[-1] if mode == 'processor' else proc['edid_lldv_nits']

    def lldv_in_use(self):
        """The peak the source maps an LLDV picture to: what the EDID the input
        presents says (0: it has no Dolby Vision v2 block, so nothing is known);
        the settings' target until the input EDID is known."""
        return self.lldv_target() if self.lldv_served is None else self.lldv_served

    def follow_served(self, nits):
        """The Dolby Vision target in the EDID the input presents now (InputEdid)."""
        nits = int(nits or 0)
        if nits == self.lldv_served:
            return
        with self.lock:
            self.lldv_served = nits
            if self.lldv:
                self.write_engine()

    def follow_lldv(self, lldv):
        """Is the input Dolby Vision low latency now? The engine then knows the
        picture was mapped to the EDID's target."""
        lldv = bool(lldv)
        if lldv == self.lldv:
            return
        with self.lock:
            self.lldv = lldv
            self.write_engine()

    def follow_sdr(self, sig):
        """Which of Auto Low Latency's choices take the input now
        (input_signal's answer, once a second)? Taken after SDR_READINGS in a
        row: an HDR input can read SDR for a moment (input_signal), as it
        starts too, and letting the held frames go in a film is seen. Any
        other reading, no signal too, ends it at once, so an HDR film that
        follows starts with its frames held."""
        self.sdr_readings = {k: self.sdr_readings.get(k, 0) + 1 for k in sdr_kinds(sig)}
        sdr = {k for k, n in self.sdr_readings.items() if n >= SDR_READINGS}
        if sdr == self.sdr:
            return
        with self.lock:
            before = self.lookahead_frames()
            self.sdr = sdr
            if self.lookahead_frames() != before:
                self.write_engine()

    def follow_present(self, present):
        """Whether there is a picture on the input now (once a second)."""
        if not present:
            self.input_since = None
        elif self.input_since is None:
            self.input_since = self.mono()

    def input_steady(self):
        """The input has been there long enough to be known for what it is."""
        return self.input_since is not None and self.mono() - self.input_since >= INPUT_STEADY_S

    def follow_direct(self, sig):
        """What Source Direct can send on of the input now (input_signal's
        answer, once a second): HDR10+ whose packets are whole, or HDR10 (a
        player that signals HDR10+ and sends no packet that adds up too).
        HDR10+ from its first reading, and either from no kind at all; else a
        kind stays until HDR_KIND_GONE_READINGS in a row say another: a
        moment's wrong reading would switch the display's mode in the middle
        of a film. Dolby Vision as vpin passes it on."""
        figures = sig.get('hdr10plus_figures')
        now = None
        if sig.get('hdr10plus') and figures == 'ok':
            now = 'hdr10plus'
        elif sig.get('eotf') == 'PQ' and not sig.get('dolby_vision') and \
                (not sig.get('hdr10plus') or figures == 'unusable'):
            now = 'hdr10'
        self.hdr_kind_gone = 0 if now == self.hdr_kind else self.hdr_kind_gone + 1
        kind = self.hdr_kind
        if kind is None or now == 'hdr10plus' or self.hdr_kind_gone >= HDR_KIND_GONE_READINGS:
            kind, self.hdr_kind_gone = now, 0
        dv = (read_text(os.path.join(self.run_dir, 'passing')) or '').strip() == 'dolby_vision'
        if (kind, dv) == (self.hdr_kind, self.passing_dv):
            return
        with self.lock:
            self.hdr_kind, self.passing_dv = kind, dv
            self.write_kernel()

    def follow_rate(self, rate):
        """The input's frame rate now (None: no signal, the last one kept). A
        look-ahead set as a time holds the frames that make that time at this
        rate: the engine and the hold change with it."""
        if not rate or rate == self.rate:
            return
        with self.lock:
            before = self.lookahead_frames(), self.light_delay()
            self.rate = rate
            if (self.lookahead_frames(), self.light_delay()) != before:
                self.write_engine()
            self.write_audio()           # the box's own frames are a time that follows the rate

    def follow_buffers(self, text):
        """vdin0's buffers for the input being captured (vpin's vdin_buffers file;
        None or unreadable: the last count kept). The look-ahead holds no more
        frames than they carry: the engine and the hold change with it."""
        try:
            n = int(text)
        except (TypeError, ValueError):
            return
        if n <= 0 or n == self.buffers:
            return
        with self.lock:
            before = self.lookahead_frames()
            self.buffers = n
            if self.lookahead_frames() != before:
                self.write_engine()

    def bypassed(self):
        return self.bypass_set() or self.compare_left() > 0

    def compare(self, body):
        """POST /api/compare {"seconds": n}: no tone mapping for n s (1-120,
        default 30), then back by itself; 0 ends it now. The picture's place,
        the EDID and the output mode stay (bypass_set)."""
        n = (body or {}).get('seconds', COMPARE_S) if isinstance(body, dict) else None
        if isinstance(n, bool) or not isinstance(n, (int, float)) or not 0 <= n <= 120:
            raise ValueError('seconds: 0 to 120')
        with self.lock:
            if self.compare_timer:
                self.compare_timer.cancel()
                self.compare_timer = None
            self.compare_until = time.monotonic() + n if n else 0.0
            if n:
                self.compare_timer = threading.Timer(n + 0.05, self._compare_end)
                self.compare_timer.daemon = True
                self.compare_timer.start()
            self.write_kernel()
        return self.processing_view()

    def _compare_end(self):
        with self.lock:
            if self.compare_left() > 0:         # started again while this timer waited for the lock
                return
            self.compare_timer = None
            self.compare_until = 0.0
            self.write_kernel()

    def processing_view(self):
        return {'processing': 'bypass' if self.bypassed() else 'on',
                'setting': self.data['processor'].get('processing', 'on'),
                'compare_s': round(self.compare_left(), 1)}

    def source_direct_view(self, inp):
        """Source Direct now (GET /api/status source_direct): None when the
        setting is None (and Processing is not on Bypass, which sends every
        picture on) or during a Compare; else what the picture on the input is
        sent as: 'dolby_vision' (a standard Dolby Vision picture
        passed on: vpin's run_dir/passing), 'hdr10plus' (an HDR10+ input's
        packets sent on with its frames), 'as_input' (HDR10 as HDR10 when
        chosen; with All, anything else too: the kernel's own handling), 'processed' (a
        format the setting does not send on: tone mapped, Video Output
        Format), 'none' (no picture)."""
        sends = direct_of(self.profile())
        if not sends or (self.compare_left() > 0 and not self.bypass_set()):
            return None
        if not inp.get('present'):
            return 'none'
        passing = (read_text(os.path.join(self.run_dir, 'passing')) or '').strip()
        if passing in ('dolby_vision', 'dolby_vision_ll'):
            return passing
        other = 'as_input' if 'rest' in sends else 'processed'
        if inp.get('dolby_vision') and not inp.get('lldv'):
            return other                # not passed on (not chosen, or a kernel or module without it)
        if 'rest' in sends:
            return 'hdr10plus' if inp.get('hdr10plus') else other
        return {'hdr10plus': 'hdr10plus', 'hdr10': 'as_input'}[self.hdr_kind] if self.hdr_kind in sends else other

    def factory_reset(self):
        """Every profile and processor setting back to its default (a new
        store: a client's backup of the old one may be restored onto it)."""
        with self.lock:
            self.undo = []
            self.data = self._fresh()
            self.save()

    def change(self, fn):
        """Apply fn to a copy; keep it (and an undo step) only if it succeeds."""
        with self.lock:
            before = copy.deepcopy(self.data)
            work = copy.deepcopy(self.data)
            result = fn(work)
            self.data = self._valid(work)
            if self.data != before:
                self.undo = (self.undo + [before])[-UNDO_DEPTH:]
                self.save()
            return result

    def undo_last(self):
        with self.lock:
            if not self.undo:
                raise ValueError('nothing to undo')
            self.data = self.undo.pop()
            self.save()


# ---- live state ----------------------------------------------------------------

def read_text(path):
    try:
        with open(path, errors='replace') as f:    # kernel files are not all UTF-8 (/proc/cmdline)
            return f.read()
    except OSError:
        return None


FRAME_PACKED_LINES = (2205, 1470, 1201, 1005)


def hdr_metadata(path='/sys/module/tonemap/parameters/hdr_meta'):
    """The input's HDR static metadata as tonemap.ko has it from the frames:
    MaxCLL, MaxFALL and the mastering display's peak (nits) and black (nits).
    Absent when the source sends none."""
    try:
        cll, fall, mmax, mmin = (int(v) for v in (read_text(path) or '').split())
    except ValueError:
        return {}
    out = {}
    if cll:
        out.update(max_cll=cll, max_fall=fall)
    if mmax:
        out.update(mastering_peak=mmax, mastering_black=mmin / 10000)
    return out


RX_HDR_STATUS = '/sys/class/hdmirx/hdmirx0/hdmi_hdr_status'
LLDV_REREAD_S = 0.012


def input_lldv():
    """Is the input Dolby Vision low latency? From the receiver's hdmi_hdr_status.
    The capture clears the receiver's packet flags about every ten frames and
    they are read again from the next packet: for some 10 ms in every 400 the
    attribute says SDR for an LLDV input (measured on the Cube: 62 of 1966
    readings 10 ms apart). So a reading that is not LLDV is taken twice more,
    12 ms apart, and any one that says LLDV counts."""
    for attempt in range(3):
        if 'lowlatency' in (read_text(RX_HDR_STATUS) or '').lower():
            return True
        if attempt < 2:
            time.sleep(LLDV_REREAD_S)
    return False


def input_hdr10plus():
    """Is the source sending HDR10+ (its packet beside the HDR10 picture)? From
    the same attribute, read the same way (see input_lldv)."""
    for attempt in range(3):
        if 'hdr10plus' in (read_text(RX_HDR_STATUS) or '').lower():
            return True
        if attempt < 2:
            time.sleep(LLDV_REREAD_S)
    return False


HP_STATE = '/sys/module/tonemap/parameters/hp_state'
HP_RECENT_S = 5.0
_hp_seen = {'ok': None, 'none': None, 't_ok': 0.0, 't_none': 0.0}


def hdr10plus_figures(now=None):
    """Are an HDR10+ input's figures usable? tonemap.ko counts the frames whose
    packet it took ("ok N") and those it did not ("none M": none, or one whose
    checksum does not add up). A Dune Real Vision 4K signals HDR10+ with every
    such disc and sends packets that never add up (2026-12-19), so the signal
    alone says nothing of the figures. 'ok' while frames with figures were
    counted in the last HP_RECENT_S, 'unusable' while only frames without
    were; absent until the counts have been seen to move (the counts are
    tonemap.ko's since it loaded, so one reading says nothing)."""
    now = time.monotonic() if now is None else now
    m = re.match(r'ok (\d+) none (\d+)', read_text(HP_STATE) or '')
    if not m:
        return {}
    ok, none = int(m.group(1)), int(m.group(2))
    seen = _hp_seen
    if seen['ok'] is not None:
        if ok > seen['ok']:
            seen['t_ok'] = now
        if none > seen['none']:
            seen['t_none'] = now
    seen['ok'], seen['none'] = ok, none
    if now - seen['t_ok'] < HP_RECENT_S:
        return {'hdr10plus_figures': 'ok'}
    if now - seen['t_none'] < HP_RECENT_S:
        return {'hdr10plus_figures': 'unusable'}
    return {}


DV_PICTURE = '/run/symphonyvp/dv_picture'


def dv_picture():
    word = (read_text(DV_PICTURE) or '').strip()
    return {'dolby_vision_picture': word} if word in ('ok', 'damaged', 'no_metadata') else {}


INPUT_PRESENT = '/run/symphonyvp/input_present'
INPUT_KIND = '/run/symphonyvp/input_kind'


def input_kind(height):
    """3D or not, and the colours the source names, as vpin reads them (None:
    not known). A frame packed picture is 3D by its lines, whatever vpin says."""
    words = (read_text(INPUT_KIND) or '').split()
    known = len(words) == 2 and words[0] in ('2d', '3d')
    return {'three_d': True if height in FRAME_PACKED_LINES else words[0] == '3d' if known else None,
            'colorimetry': words[1] if known else None}


def input_signal():
    """The HDMI input as the receiver reports it (absent fields: unknown)."""
    # The receiver keeps the last picture's size, rate and kind after its signal
    # has gone: vpin says when there has been none for some seconds ("0"). No
    # word from it yet: the receiver's report as it is.
    if (read_text(INPUT_PRESENT) or '').strip() == '0':
        return {'present': False}
    t = read_text('/sys/class/hdmirx/hdmirx0/info') or ''
    def field(name):
        m = re.search(r'^' + re.escape(name) + r':\s*(.+)$', t, re.M)
        return m.group(1).strip() if m else None
    hact, vact, fr = field('Hactive'), field('Vactive'), field('Frame Rate')
    cs, depth = field('Color Space'), field('Color Depth')
    if not hact or hact == '0':
        return {'present': False}
    width, height = int(hact), int(vact)
    if cs and 'YUV420' in cs:
        width *= 2                       # the receiver counts 4:2:0 at half width
    eotf = field('HDR EOTF') or ''
    # The receiver clears its packet flags about every ten frames, the HDR
    # infoframe's with them: for some 10 ms in 400 an HDR10 input's EOTF reads
    # SDR (seen on the Cube 2026-12-19: 6 of 200 readings 10 ms apart, and a
    # status that said SDR in the middle of a film). So, as for LLDV, a reading
    # of SDR is taken twice more, 12 ms apart, and any HDR one counts. The Dolby
    # Vision flag is cleared with them and read again the same way: a standard
    # Dolby Vision input has no HDR infoframe, so that flag alone says it is PQ.
    dv_flag = (field('Dolby Vision') or '0') != '0'
    for attempt in range(2):
        if dv_flag or '2048' in eotf or '2084' in eotf or 'HLG' in eotf:
            break
        time.sleep(LLDV_REREAD_S)
        t = read_text('/sys/class/hdmirx/hdmirx0/info') or ''
        eotf = field('HDR EOTF') or eotf
        dv_flag = (field('Dolby Vision') or '0') != '0'
    # The receiver's Color Depth is the link's deep colour mode. HDMI carries
    # 4:2:2 at 12 bits a component in the 8-bit mode, so it reads 8 there.
    depth = int(depth) if (depth or '').isdigit() else None
    if cs and 'YUV422' in cs:
        depth = 12
    lldv = input_lldv()
    dolby_vision = lldv or dv_flag
    # Dolby Vision is PQ with no HDR infoframe, so the receiver's EOTF reads SDR for
    # it: low latency is PQ video (the kernel's vp_lldv labels it so), the standard
    # kind PQ-coded I P T (tonemap.ko labels its frames so)
    kind = 'PQ' if dolby_vision or '2048' in eotf or '2084' in eotf else ('HLG' if 'HLG' in eotf else 'SDR')
    return {'present': True, 'width': width, 'height': height,
            'rate': round(int(fr) / 100, 3) if fr and fr.isdigit() else None,
            'colour_format': cs.split('-', 1)[-1] if cs else None,
            'depth': depth,
            'eotf': kind,
            'dolby_vision': dolby_vision,
            # tonemap.ko keeps the last HDR film's figures after the input goes
            # SDR: an SDR input has none
            **(hdr_metadata() if kind != 'SDR' else {}),
            'lldv': lldv,
            # HDR10+: an HDR10 picture with each scene's own figures beside it
            'hdr10plus': (hp := kind == 'PQ' and not dolby_vision and input_hdr10plus()),
            # ... and whether its figures are usable ('ok', 'unusable'; absent while not known)
            **(hdr10plus_figures() if hp else {}),
            # a standard (TV-led) Dolby Vision input: does its picture arrive whole?
            # (vpin: 'ok', 'damaged' when the source still sends it converted
            # after the input was re-announced, 'no_metadata' when frames with it
            # have stopped coming; absent while not known or not such an input)
            **dv_picture(),
            # frame packed 3D: two eyes and the space between them (1080p, 720p, 576p, 480p)
            'frame_packed': height in FRAME_PACKED_LINES,
            # any 3D the source names (side by side, top and bottom too), and its colours
            **input_kind(height),
            # what the source says it is (its SPD InfoFrame), or None
            'source': source_name()}


# HDMI_IOC_GET_SPD_SRC_INFO: _IOR('H', 0x11, struct spd_infoframe_st), 32 bytes
SPD_IOCTL = (2 << 30) | (32 << 16) | (ord('H') << 8) | 0x11
SPD_TYPE = 0x83


def spd_text(raw):
    """An SPD InfoFrame's text field: ASCII up to the first NUL, spaces trimmed."""
    return ''.join(chr(c) for c in raw.split(b'\0', 1)[0] if 32 <= c < 127).strip()


def parse_spd(pkt):
    """The Source Product Description InfoFrame as the receiver hands it over
    (type, version, length, checksum, then the payload: 8 bytes of vendor
    name, 16 of product description, 1 of source information): `vendor`,
    `product`, `type` (CTA-861's source information code). None: not one, or
    an empty one."""
    if len(pkt) < 29 or pkt[0] != SPD_TYPE:
        return None
    vendor, product = spd_text(bytes(pkt[4:12])), spd_text(bytes(pkt[12:28]))
    if not vendor and not product:
        return None
    return {'vendor': vendor, 'product': product, 'type': pkt[28]}


def input_source(dev='/dev/hdmirx0'):
    """What the source says it is (its SPD InfoFrame), or None: the receiver
    keeps the last one of the signal it has. A player puts a name there for
    the box it feeds to be told apart from any other on the network."""
    try:
        import fcntl
        fd = os.open(dev, os.O_RDONLY)
    except (ImportError, OSError):
        return None
    try:
        buf = bytearray(32)
        fcntl.ioctl(fd, SPD_IOCTL, buf)
        return parse_spd(buf)
    except OSError:
        return None
    finally:
        os.close(fd)


class SourceName:
    """input_source, its gaps ridden over: the receiver's copy of the packet
    reads empty for about 0.1 s every 2 to 4 s with the source unchanged
    (measured 2026-12-31, two sources). An empty reading is the last name for
    HOLD_S; another name is taken at once."""
    HOLD_S = 3.0

    def __init__(self, read=input_source, clock=time.monotonic):
        self.read, self.clock, self.lock = read, clock, threading.Lock()
        self.last, self.at = None, None

    def __call__(self):
        with self.lock:
            s, now = self.read(), self.clock()
            if s:
                self.last, self.at = s, now
            elif self.at is not None and now - self.at > self.HOLD_S:
                self.last = self.at = None
            return dict(self.last) if self.last else None


source_name = SourceName()


# vpin: "dolby_vision" while a standard Dolby Vision picture is passed on (Source Direct)
PASSING = '/run/symphonyvp/passing'
PASS_STATE = '/sys/module/tonemap/parameters/pass_state'


def output_signal():
    # Source Direct passing Dolby Vision on: the transmitter is set for 8-bit
    # 4:4:4 and knows nothing of the packets tonemap.ko sends through it (its
    # report reads SDR, YUV444); what the display is told is Dolby Vision over RGB.
    passing = (read_text(PASSING) or '').strip()
    passing_dv = passing == 'dolby_vision'
    # Bypass sending an RGB input on: its samples go through the transmitter's
    # YCbCr 4:4:4 mode untouched and the display is told RGB (tonemap.ko, pass.c)
    rgb = (read_text(PASS_STATE) or '').startswith('as it came: colour format 0 ')
    mode = (read_text('/sys/class/display/mode') or '').strip()
    cfg = read_text('/sys/class/amhdmitx/amhdmitx0/config') or ''
    m = re.search(r'Colour depth:\s*(\d+)-bit\s*Colourspace:\s*(\S+)', cfg)
    stereo = (read_text('/sys/class/amhdmitx/amhdmitx0/stereo_mode') or '').strip()
    eotf = re.search(r'EOTF:\s*(\S+)', cfg)
    cm = re.search(r'Colourimetry:\s*(\S+)', cfg)
    return {'mode': mode or None, 'depth': int(m.group(1)) if m else None,
            'colour_format': 'RGB' if passing_dv or rgb else m.group(2) if m else None,
            'signal': 'Dolby Vision' if passing.startswith('dolby_vision') else
                      'SDR' if not eotf or eotf.group(1) == 'SDR' else eotf.group(1),
            'colorimetry': cm.group(1) if cm else None,
            'frame_packing': stereo == '8'}     # RENDER_STEREO_MODE_HARDWAREBASED: 3D frame packing


UNREAD = object()


class Followers:
    """Players that say they follow this box (POST /api/source/follow): each
    names itself as it does in its SPD InfoFrame (`product`) and gives a name
    for people (`name`), and says so again every few seconds. The one whose
    `product` is at the input now is the source, paired. It may say whether it
    is `playing` a video (false: its own menus are on screen)."""
    LEASE_S = 20.0
    MAX = 16

    def __init__(self, clock=time.monotonic):
        self.clock, self.lock, self.said = clock, threading.Lock(), {}

    def follow(self, body):
        if not isinstance(body, dict) or not isinstance(body.get('product'), str) or \
           not 1 <= len(body['product']) <= 16:
            raise ValueError('{"product": <the name in the SPD InfoFrame, 1-16 characters>, "name": <text>, '
                             '"playing": true/false}')
        name = body.get('name')
        if name is not None and (not isinstance(name, str) or len(name) > 40):
            raise ValueError('name: text, 40 characters at most')
        playing = body.get('playing')
        if playing is not None and not isinstance(playing, bool):
            raise ValueError('playing: true or false')
        now = self.clock()
        with self.lock:
            self.said = {p: v for p, v in self.said.items() if v[1] > now}
            if body['product'] not in self.said and len(self.said) >= self.MAX:
                raise ValueError(f'at most {self.MAX} players')
            self.said[body['product']] = ((name or '').strip() or None, now + self.LEASE_S, playing)
        return {'lease_s': self.LEASE_S}

    def name_of(self, product):
        """(paired, name) for the product at the input."""
        with self.lock:
            v = self.said.get(product)
            if not v or v[1] <= self.clock():
                return False, None
            return True, v[0]

    def playing_of(self, product):
        """Is the product at the input playing a video? None: not known (it
        does not follow this box, or does not say)."""
        with self.lock:
            v = self.said.get(product)
            return v[2] if v and v[1] > self.clock() else None


class Live:
    edid = None                      # the InputEdid (for the LLDV target)
    geometry = None                  # the Geometry
    store = None                     # the Store (processing / compare)
    cec_delay = None                 # the CecDelay (the delay told to the AVR over CEC)
    aspect = None                    # the Aspect (the ratio found from the bars)
    restarts = None                  # the Restarts (the box restarting by itself)
    visible = None                   # the Visible (where the incoming frame lands)
    followers = None                 # the Followers (players that follow this box)

    def __init__(self, run_dir, version):
        self.status_path = os.path.join(run_dir, 'status.json')
        self.version = version

    def follow_player(self, screen, sig):
        """The Screen told whether the paired player at the input (`sig`:
        input_signal's) plays a video or shows its own menus."""
        if screen is None or not self.followers:
            return
        playing = self.followers.playing_of((sig.get('source') or {}).get('product'))
        if screen.follow_source(playing) and playing is not False and self.aspect:
            self.aspect.again()

    def geometry_view(self, measured=UNREAD):
        """Geometry's view, and with it `visible` (the part of the incoming
        frame that lands on the screen) and `picture` (that less the black
        bars measured), each in shares of the frame, or None."""
        g = self.geometry.view()
        if self.visible:
            if measured is UNREAD:
                measured = self.measured()
            g['visible'] = self.visible.view()
            g['picture'] = picture_rect(g['visible'], measured)
        return g

    @staticmethod
    def measured():
        """The picture tonemap.ko measures in the frame and its bars, or None."""
        pic = (read_text(os.path.join(TONEMAP_PARAMS, 'picture')) or '').split()
        bars = (read_text(os.path.join(TONEMAP_PARAMS, 'bars')) or '').split()
        if len(pic) != 4 or not all(x.isdigit() for x in pic):
            return None
        hs, he, vs, ve = map(int, pic)
        m = {'left': hs, 'right': he, 'top': vs, 'bottom': ve, 'width': he - hs + 1, 'height': ve - vs + 1}
        if len(bars) == 4 and all(x.isdigit() for x in bars):
            m['bars'] = dict(zip(('top', 'bottom', 'left', 'right'), map(int, bars)))
        return m

    def status(self, full=True):
        eng = None
        try:
            with open(self.status_path) as f:
                eng = json.load(f)
        except (OSError, ValueError):
            pass
        age = time.time() - eng['time'] if eng else None
        inp = input_signal()
        if inp.get('source'):
            # a player that follows this box and is the source now: paired
            paired, name = self.followers.name_of(inp['source'].get('product')) if self.followers else (False, None)
            inp['source'].update(paired=paired, player=name)
        if inp.get('lldv') and self.edid:
            # the source mapped the picture to the target our EDID advertises
            dv = self.edid.dv_target()
            if dv:
                inp['lldv_target_nits'] = dv
                # the engine drops the target when the picture reads well above it: the player is
                # mapping to another EDID (a switch or AVR in between with one of its own)
                if eng and eng.get('lldv_target'):
                    inp['lldv_target_trusted'] = bool(eng.get('lldv_trusted'))
        out = {'api_version': API_VERSION, 'version': self.version, 'input': inp,
               'geometry': self.geometry.view() if self.geometry else None,
               'output': output_signal(), 'engine_running': bool(eng and age is not None and age < 2),
               'aspect': self.aspect.view() if self.aspect else None,
               'save_error': getattr(getattr(self, 'store', None), 'save_error', None),
               'restart': self.restarts.current() if self.restarts else None}
        if self.store:
            out.update(self.store.processing_view())
            out['source_direct'] = self.store.source_direct_view(inp)
            rate = inp.get('rate') or 0
            la = self.store.lookahead_frames(rate)
            # the picture's extra delay, for the AVR's lip sync
            out['lookahead'] = {'frames': la, 'ms': round(la * 1000 / rate) if la and rate else 0,
                                'sdr_low_latency': self.store.sdr_low_latency()}
            out['low_latency_s'] = round(self.store.low_latency_left(), 1)
            out['scaler'] = scaler_view(self.store.processor().get('scaler', 'gpu'),
                                        os.path.dirname(self.status_path),
                                        short=not gpu_scaler_of(self.store.processor()))
            # the sound: what vpaudio is doing (audio.json) and the delays it is given
            audio = {'setting': self.store.data['processor'].get('audio', 'on'),
                     'picture_ms': self.store.picture_delay_ms(rate),
                     'picture_measured': self.store.picture_live is not None,
                     'display_ms': self.store.display_ms,
                     'display_added': self.store.display_delay_added() > 0,
                     'delay_ms': self.store.audio_delay_ms(rate)}
            try:
                with open(os.path.join(os.path.dirname(self.status_path), 'audio.json')) as f:
                    live = json.load(f)
                audio.update({k: live[k] for k in ('state', 'rate', 'channels', 'kind', 'output',
                                                   'measured_ms', 'trim_ppm', 'restarts') if k in live})
            except (OSError, ValueError):
                audio['state'] = 'not_running'
            how = self.store.avr_delay()
            view = (self.edid.delay_view if how == 'edid' and self.edid else
                    self.cec_delay.view() if how == 'cec' and self.cec_delay else None)
            audio['avr'] = dict(view or {'state': 'off', 'ms': None}, method=how)
            out['audio'] = audio
        # the output's clock held to the input's (tonemap.ko, lock.c)
        clock = clock_of(read_text(os.path.join(TONEMAP_PARAMS, 'lock_state')))
        if clock:
            out['clock'] = clock
        measured = self.measured()
        if measured:
            out['measured'] = measured
        if self.geometry:
            out['geometry'] = self.geometry_view(measured)
        if out['engine_running']:
            if not full:
                eng = {k: v for k, v in eng.items() if k not in ('hist', 'lut_in_nits', 'lut_out')}
            out['engine'] = eng
        return out


# ---- the input EDID -------------------------------------------------------------

FP422_FLAG = 'fp422'          # in the run directory: vpin, while a 3D input arrives as 4:2:2


class InputEdid:
    """Keeps the HDMI input's EDID what the settings say (edid.py has the modes).

    Files in the settings directory: edid_custom.bin (an uploaded EDID),
    edid_display.bin (the last display seen, so Follow Display still follows it
    when the display is off at boot) and edid_port0.bin (what was last given
    to the input; symphonyvp-input.service loads it at boot, so a restart does
    not re-announce the input). The input is re-announced (a hot-plug pulse to
    the source) only when what it presents changes."""

    def __init__(self, store, settings_dir, builtin_path, read_display=edidlib.read_display,
                 loader=edidlib.load, poll=2.0, reannouncer=edidlib.reannounce):
        self.store, self.dir, self.builtin_path = store, settings_dir, builtin_path
        self.no422 = False
        self.read_display, self.loader, self.poll = read_display, loader, poll
        self.reannouncer = reannouncer
        self.lock = threading.RLock()
        self.custom_path = os.path.join(settings_dir, 'edid_custom.bin')
        self.display_path = os.path.join(settings_dir, 'edid_display.bin')
        self.applied_path = os.path.join(settings_dir, 'edid_port0.bin')
        self.display_connected = False
        self.state = {}
        self.dv_cache = (None, None)
        self._dv_seen = (None, False)       # the display's EDID, and whether it offers standard Dolby Vision
        self.applied = self._applied_at_boot()
        self.delay = avrdelay.EdidDelay()
        self.delay_view = self.delay_set = None
        if store.avr_delay() == 'edid' and self.applied:
            # what the AVR was told before a restart, so starting does not announce the input
            self.delay.ms = edidedit.video_latency_ms(self.applied) or None
        self.store.follow_served(self.dv_target())

    @staticmethod
    def _read(path):
        try:
            with open(path, 'rb') as f:
                return edidlib.validate(f.read())
        except (OSError, edidlib.EdidError):
            return None

    def _write(self, path, data):
        os.makedirs(self.dir, exist_ok=True)
        with open(path + '.tmp', 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(path + '.tmp', path)

    def _applied_at_boot(self):
        try:
            with open(self.applied_path, 'rb') as f:
                raw = f.read()
            n = edidlib.MAX_BLOCKS * edidlib.BLOCK
            return edidlib.validate(raw[1:1 + n][:edidlib.block_count(raw[1:1 + n]) * edidlib.BLOCK])
        except (OSError, IndexError, edidlib.EdidError):
            return self._read(self.builtin_path)

    def builtin(self):
        return self._read(self.builtin_path)

    def custom(self):
        return self._read(self.custom_path)

    def display_seen(self):
        """Which display is connected (its EDID as last read by the poll), None: none."""
        return self._read(self.display_path) if self.display_connected else None

    def display_latency_ms(self):
        d = self._read(self.display_path)
        return edidedit.video_latency_ms(d) if d else 0

    def display(self):
        """The display's EDID: (bytes or None, why not). The connected display's,
        else the last valid one seen."""
        raw = self.read_display()
        self.display_connected = raw is not None
        if raw is not None:
            try:
                d = edidlib.validate(raw)
            except edidlib.EdidError as e:
                return None, f"The display's EDID cannot be copied ({e})"
            if d != self._read(self.display_path):
                self._write(self.display_path, d)
            return d, ''
        d = self._read(self.display_path)
        return d, '' if d is None else 'The display is not connected: following the last one seen.'

    def display_takes_standard_dv(self):
        """Does the display's own EDID offer standard (TV-led) Dolby Vision?"""
        with self.lock:
            d, _ = self.display()
        if d is None:
            return False
        if d != self._dv_seen[0]:
            self._dv_seen = (d, edidedit.dv_takes_standard(d))
        return self._dv_seen[1]

    def target(self):
        """(edid bytes, source, note) for the settings and the display now:
        the base EDID (the mode), with our Dolby Vision block unless the
        setting leaves the EDID as it is, and an HDR10+ block when that
        setting asks for one; with the picture's delay when the AVR is told
        it that way."""
        return self.with_delay(*self.formats())

    def with_delay(self, raw, source, note):
        if self.store.avr_delay() != 'edid':
            self.delay.reset()
            self.delay_view, self.delay_set = None, None
            return raw, source, note
        if self.store.data['processor'].get('edid_mode') == 'follow_strict':
            self.delay_view = {'state': 'strict', 'ms': None}
            return raw, source, ' '.join(x for x in (note, "The delay is not added: Input EDID is strict.") if x)
        how = {k: self.store.data['processor'].get(k) for k in
               ('avr_delay_rate', 'processing', 'lookahead_unit', 'lookahead_ms', 'lookahead')}
        if how != self.delay_set:
            if self.delay_set is not None:
                self.delay.reset()              # set by hand: at once
            self.delay_set = how
        display = self._read(self.display_path)
        ms = min(avrdelay.MAX_MS, (edidedit.video_latency_ms(display) if display else 0)
                 + self.store.edid_delay_ms())
        # What was told is kept while nothing has been seen since the start,
        # and, where the figure follows the input, while the input is away or
        # not yet known for what it is (INPUT_STEADY_S).
        follows = self.store.data['processor'].get('avr_delay_rate', 'film') == 'follow'
        if self.delay.ms is None or (self.store.rate and (not follows or self.store.input_steady())):
            ms = self.delay.follow(ms)
        else:
            ms = self.delay.ms
        try:
            raw = edidedit.set_video_latency(raw, ms)
            self.delay_view = {'state': 'active', 'ms': ms}
        except edidedit.EditError as e:
            self.delay_view = {'state': 'no_room', 'ms': None}
            note = ' '.join(x for x in (note, f'The delay is not added: {e}.') if x)
        return raw, source, note

    def formats(self):
        """target() without the delay."""
        raw, source, note = self.base()
        sends = direct_of(self.store.profile())
        if os.path.exists(os.path.join(self.store.run_dir, EDID_AS_SET_FLAG)):
            sends = frozenset()
        if 'rest' in sends:
            # Source Direct, All: the picture goes to the display in the format the
            # source sends, so the source is offered what the display itself
            # takes of Dolby Vision, HDR10+ and HDR, whatever Input EDID and
            # the two settings below it say: the display's own EDID, with 4K
            # added as Follow Display adds it (the box still scales). With no
            # display seen yet, the EDID the settings give.
            d, why = self.display()
            if d is not None:
                note = ' '.join(x for x in (why, "Source Direct: the display's own formats are offered.") if x)
                if self.store.bypass_set():
                    # nothing is resized: only the modes the display has
                    note = ' '.join(x for x in (why, "Bypass: the display's own EDID is offered.") if x)
                elif self.store.data['processor'].get('edid_mode') != 'follow_strict':
                    try:
                        d = edidedit.add_4k(d)
                    except edidedit.EditError as e:
                        note = ' '.join(x for x in (note, f'4K not added: {e}.') if x)
                return self.without_422_for_3d(d, 'source_direct', note)
        if source == 'follow_strict':
            # The display's EDID byte for byte: nothing added (only the 4:2:2
            # withdrawn below for a 3D source, which would else go green).
            return self.without_422_for_3d(raw, source, note)
        # Source Direct for some formats only: of those the source is offered
        # what the display takes, its own block or none,
        # whatever the format's setting says; the rest is the settings'. With
        # no display seen yet, all of it is.
        if raw and source == 'follow':
            # the display's EDID without what the input cannot receive (8K,
            # 4K at 120 Hz, FRL, DSC): not offered, and room for our blocks
            raw = edidedit.limit_to_input(raw)
        theirs = self.display()[0] if sends else None
        if raw and theirs is not None and 'hdr10' in sends:
            # its whole HDR block: HLG and the luminance figures come with it
            raw, note = self.displays_own(raw, theirs, 'HDR10', note, block='hdr_static_metadata')
        dv = self.store.data['processor'].get('edid_dv', 'standard')
        if raw and theirs is not None and 'dv' in sends:
            raw, note = self.displays_own(raw, theirs, 'Dolby Vision', note, kind='dolby_vision')
        elif raw and dv != 'edid':
            try:
                raw = edidedit.add_dv(raw, self.store.lldv_target(),
                                      {'lldv': 'low_latency', 'standard_only': 'standard'}.get(dv, 'standard+low_latency'))
            except edidedit.EditError as e:
                note = ' '.join(x for x in (note, f'Dolby Vision not added: {e}.') if x)
        if raw and self.store.data['processor'].get('edid_hdr10plus', 'on') == 'on':
            # HDR10 first: a followed display without it (an SDR TV) still
            # gets the HDR10 picture tone mapped by the box, and HDR10+ with it.
            # (Not when HDR10 itself is sent on: the display's own, below.)
            if theirs is None or 'hdr10' not in sends:
                try:
                    raw = edidedit.add_hdr10(raw)
                except edidedit.EditError as e:
                    note = ' '.join(x for x in (note, f'HDR10 not added: {e}.') if x)
            if theirs is None or 'hdr10plus' not in sends:
                try:
                    raw = edidedit.add_hdr10plus(raw)
                except edidedit.EditError as e:
                    note = ' '.join(x for x in (note, f'HDR10+ not added: {e}.') if x)
        if raw and theirs is not None and 'hdr10plus' in sends:
            raw, note = self.displays_own(raw, theirs, 'HDR10+', note, kind='hdr10plus')
        if raw and source == 'follow':
            # A display without 4K (a 1080p TV): the source still sends its
            # 4K picture, which the box scales to the display.
            try:
                raw = edidedit.add_4k(raw)
            except edidedit.EditError as e:
                note = ' '.join(x for x in (note, f'4K not added: {e}.') if x)
        return self.without_422_for_3d(raw, source, note)

    @staticmethod
    def displays_own(raw, display, name, note, **match):
        """(`raw` with the display's own block of a format, or none when the
        display has none, the note saying which)."""
        try:
            raw, has = edidedit.block_from(raw, display, **match)
            say = f"Source Direct: the display's own {name} is offered." if has else \
                f'Source Direct: the display takes no {name}, so none is offered.'
        except edidedit.EditError as e:
            say = f"The display's {name} not copied: {e}."
        return raw, ' '.join(x for x in (note, say) if x)

    def without_422_for_3d(self, raw, source, note):
        # A frame packed 3D input arriving as 4:2:2 comes out of the receiver
        # with its chroma unsplit (every colour on one green-magenta axis,
        # measured 2026-12-08; 4:4:4 and 2D 4:2:2 are right). While vpin
        # flags one, 4:2:2 is withdrawn from the EDID, and the source sends
        # 4:4:4; vpin clears the flag once a 2D input runs again.
        self.no422 = bool(raw) and os.path.exists(os.path.join(self.store.run_dir, FP422_FLAG))
        if self.no422:
            raw = edidlib.without_ycbcr422(raw)
            note = ' '.join(x for x in (note, 'YCbCr 4:2:2 withheld while a 3D source plays.') if x)
        return raw, source, note

    def base(self):
        proc = self.store.data['processor']
        mode = proc['edid_mode']
        if mode == 'custom':
            c = self.custom()
            if c:
                return c, 'custom', ''
            return self.builtin(), 'builtin', 'No custom EDID uploaded: using the built-in one.'
        if mode in ('follow', 'follow_strict'):
            d, why = self.display()
            if d is None:
                return self.builtin(), 'builtin', (why or 'No display has been seen yet') + ': using the built-in EDID.'
            return d, mode, why
        return self.builtin(), 'builtin', ''

    def refresh(self):
        with self.lock:
            want, source, note = self.target()
            loaded = False
            if want and want != self.applied:
                try:
                    self.loader(want)
                    self.applied = want
                    self._write(self.applied_path, edidlib.port_file(want))
                    loaded = True
                    print(f'vpapi: input EDID now {source} '
                          f"({edidlib.summary(want).get('name') or 'unnamed'}); input re-announced", flush=True)
                except OSError as e:
                    note = f'The input EDID could not be loaded: {e}'
                    print(f'vpapi: {note}', flush=True)
            self.state = {'mode': self.store.data['processor']['edid_mode'], 'source': source,
                          'note': note, 'display_connected': self.display_connected,
                          'no_ycbcr422_for_3d': self.no422}
        self.store.follow_served(self.dv_target())     # outside our lock: the store's is taken
        return loaded

    def hotplug(self):
        """A hot-plug pulse on request (POST /api/hotplug): the input
        re-announced with the EDID it has, so the source handshakes again.
        Under the lock, so it never lands in the middle of an EDID load."""
        with self.lock:
            self.reannouncer()
        print('vpapi: input re-announced (hot-plug on request)', flush=True)

    def run(self):
        while True:
            try:
                self.refresh()
            except Exception as e:                 # keep following whatever happens
                print(f'vpapi: input EDID: {e!r}', flush=True)
            time.sleep(self.poll)

    def view(self):
        with self.lock:
            disp = self._read(self.display_path)
            cust = self.custom()
            return dict(self.state, advertised=edidlib.summary(self.applied) if self.applied else None,
                        display=edidlib.summary(disp) if disp else None,
                        custom=edidlib.summary(cust) if cust else None,
                        builtin=edidlib.summary(self.builtin()) if self.builtin() else None)

    def set_custom(self, data):
        data = edidlib.validate(data)
        with self.lock:
            self._write(self.custom_path, data)
        self.refresh()

    def delete_custom(self):
        with self.lock:
            try:
                os.remove(self.custom_path)
            except FileNotFoundError:
                pass
        self.refresh()

    def dv_target(self):
        """The Dolby Vision target max (nits) in the EDID the input presents, or None."""
        applied = self.applied
        if self.dv_cache[0] != applied:
            try:
                v = edidedit.handle({'json': edidedit.to_json(applied), 'op': 'validate'})
                self.dv_cache = (applied, v['dv'] and v['dv'].get('max_cdm2'))
            except Exception:
                self.dv_cache = (applied, None)
        return self.dv_cache[1]

    def file(self, which):
        return {'advertised': lambda: self.applied, 'display': lambda: self._read(self.display_path),
                'custom': self.custom, 'builtin': self.builtin}[which]()


# ---- geometry -----------------------------------------------------------------

CROP_EDGES = ('top', 'left', 'bottom', 'right')
CROP_MAX = 0.25


def window_for(shift, zoom):
    """The window (x, y, w, h; fractions of the output) of a picture moved down
    by `shift` of the output height and shrunk about the centre by `zoom`."""
    return [(1 - zoom) / 2, (1 - zoom) / 2 + shift, zoom, zoom]


def placement(crop=(0, 0, 0, 0), window=(0, 0, 1, 1), stretch=1, panel=None, shift3d=None):
    """What vpin shows: the input less `crop` (fractions: top left bottom
    right) in `window` (fractions of the output: x y of the top-left corner,
    width height), with the video layer's screen_mode `stretch` (1 linear,
    4 non-linear).

    `panel`: the window is in fractions of a display PANEL of that aspect
    ratio, not of the output: vpin maps it onto the output it actually set
    (a 4096 x 2160 output on a 17:9 panel is the whole panel; a 16:9 output,
    frame packed 3D or a display without 4096 modes, is the panel's middle
    3840 columns, the projector pillarboxing it). None: the output's own
    fractions. `shift3d`: with frame packing out, the vertical shift as a share
    of the eye's height (the picture is shown line for line); None: the
    window's centre offset."""
    pl = {'crop': [round(float(c), 5) for c in crop], 'window': [round(float(v), 5) for v in window],
          'stretch': stretch}
    if panel is not None and abs(panel / FRAME_RATIO - 1) > 1e-6:
        pl['panel'] = round(float(panel), 6)
    if shift3d is not None:
        pl['shift3d'] = round(float(shift3d), 5)
    return pl


def placement_line(pl):
    """A placement as vpin reads it."""
    line = 'crop {} {} {} {} window {} {} {} {} stretch {}'.format(*pl['crop'], *pl['window'], pl['stretch'])
    if 'panel' in pl:
        line += ' panel {}'.format(pl['panel'])
    if 'shift3d' in pl:
        line += ' shift3d {}'.format(pl['shift3d'])
    return line


class Geometry:
    """Where the picture goes on the output. Two sources: the manual values
    (PUT /api/geometry: `shift`, down by that fraction of the output height,
    negative up; `zoom`, shrunk about the centre, 0.5-1; `crop`, a share of
    each edge of the input left out, 0-0.25; kept until changed, across
    restarts, in geometry.json) and the Screen (its mode), which takes
    precedence while it is on. The placement in effect is handed to vpin
    (run_dir/geometry), which sets the video layer."""

    def __init__(self, settings_dir, run_dir):
        self.path = os.path.join(settings_dir, 'geometry.json')
        self.run_path = os.path.join(run_dir, 'geometry')
        self.lock = threading.Lock()
        self.shift, self.zoom, self.crop = 0.0, 1.0, {e: 0.0 for e in CROP_EDGES}
        self.auto = None                       # a placement from the Screen, or None
        self.panel = FRAME_RATIO               # the display panel's ratio (the Panel setting)
        self.bypass = False                    # Processing on Bypass: the whole picture, 1:1
        try:
            with open(self.path) as f:
                d = json.load(f)
            self.shift, self.zoom, self.crop = self.check(d.get('shift', 0), d.get('zoom', 1),
                                                          d.get('crop') or {})
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        self.publish()

    @staticmethod
    def check(shift, zoom, crop):
        for name, v in (('shift', shift), ('zoom', zoom)):
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                raise ValueError(f'{name}: a number is needed')
        if not -0.5 <= shift <= 0.5:
            raise ValueError('shift: -0.5 to 0.5 (a fraction of the picture height)')
        if not 0.5 <= zoom <= 1:
            raise ValueError('zoom: 0.5 to 1')
        if not isinstance(crop, dict) or set(crop) - set(CROP_EDGES):
            raise ValueError('crop: {"top": t, "left": l, "bottom": b, "right": r}')
        out = {}
        for e in CROP_EDGES:
            v = crop.get(e, 0)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= CROP_MAX:
                raise ValueError(f'crop {e}: 0 to {CROP_MAX} (a share of the picture)')
            out[e] = round(float(v), 5)
        return round(float(shift), 5), round(float(zoom), 4), out

    def manual(self):
        """The manual values. They are fractions of the 16:9 frame; on a wider
        panel (17:9) that frame is centred on it at its full height, 1:1, so
        the whole frame shows as it comes, black at the sides, never stretched."""
        x, y, w, h = window_for(self.shift, self.zoom)
        if abs(self.panel / FRAME_RATIO - 1) > 1e-6:
            k = FRAME_RATIO / self.panel
            x, w = (1 - k) / 2 + x * k, w * k
            return placement([self.crop[e] for e in CROP_EDGES], (x, y, w, h), panel=self.panel)
        return placement([self.crop[e] for e in CROP_EDGES], (x, y, w, h))

    def effective(self):
        if self.bypass:
            return placement()
        return self.auto if self.auto is not None else self.manual()

    def view(self):
        pl = self.effective()
        x, y, w, h = pl['window']
        return {'shift': round(y + h / 2 - 0.5, 5), 'zoom': round(h, 4),
                'crop': dict(zip(CROP_EDGES, pl['crop'])),
                'window': dict(zip(('x', 'y', 'width', 'height'), pl['window'])),
                'stretch': 'non-linear' if pl['stretch'] == 4 else 'linear',
                'source': 'bypass' if self.bypass else 'screen' if self.auto is not None else 'manual',
                'panel': round(pl.get('panel', FRAME_RATIO), 6),
                **({'shift3d': pl['shift3d']} if 'shift3d' in pl else {}),
                'manual': {'shift': self.shift, 'zoom': self.zoom, 'crop': dict(self.crop)}}

    def set(self, body):
        if not isinstance(body, dict):
            raise ValueError('a JSON object is needed')
        with self.lock:
            crop = dict(self.crop, **body['crop']) if isinstance(body.get('crop'), dict) else body.get('crop', self.crop)
            shift, zoom, crop = self.check(body.get('shift', self.shift), body.get('zoom', self.zoom), crop)
            if (shift, zoom, crop) != (self.shift, self.zoom, self.crop):
                self.shift, self.zoom, self.crop = shift, zoom, crop
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                with open(self.path + '.tmp', 'w') as f:
                    json.dump({'shift': shift, 'zoom': zoom, 'crop': crop}, f)
                os.replace(self.path + '.tmp', self.path)
            self.publish()
        return self.view()

    def set_auto(self, value, panel=None, bypass=False):
        """The Screen's placement, or None to hand back to the manual values;
        `panel` the Panel setting's ratio (None: kept); `bypass`: neither, the
        whole picture as it comes."""
        with self.lock:
            changed = value != self.auto or bypass != self.bypass
            self.bypass = bypass
            self.auto = value
            if panel is not None and panel != self.panel:
                self.panel, changed = panel, True
            if changed:
                self.publish()

    def publish(self):
        line = placement_line(self.effective()) + '\n'
        try:
            os.makedirs(os.path.dirname(self.run_path), exist_ok=True)
            if read_text(self.run_path) == line:
                return
            with open(self.run_path + '.tmp', 'w') as f:
                f.write(line)
            os.replace(self.run_path + '.tmp', self.run_path)
        except OSError as e:
            print(f'vpapi: geometry: {e}', flush=True)


# ---- the recorder ------------------------------------------------------------------

RECORD_MAX_S = 300
REPLAY_MAX_BYTES = 64 << 20
REPLAY_POINTS = 1500
VPD = '/storage/.vp/bin/vpd'


class Recorder:
    """Per-frame measurements of a stretch of a film, for bug reports and for
    tuning: vpd records while run_dir/record holds an end time (each frame's
    peak, average, smoothed peak, scene cut and histogram, after a line of the
    settings), into run_dir/record.jsonl. A recording replays through vpd's
    engine with the current settings (vpd --replay), so the result of a
    change can be seen on the same frames."""

    def __init__(self, run_dir, vpd=VPD):
        self.flag = os.path.join(run_dir, 'record')
        self.out = os.path.join(run_dir, 'record.jsonl')
        self.engine_conf = os.path.join(run_dir, 'engine.conf')
        self.vpd = vpd

    def view(self):
        until = 0.0
        try:
            until = float(read_text(self.flag) or 0)
        except ValueError:
            pass
        frames, size = 0, 0
        try:
            size = os.path.getsize(self.out)
            with open(self.out, 'rb') as f:
                frames = max(0, sum(1 for _ in f) - 1)
        except OSError:
            pass
        left = until - time.time() if until else 0
        return {'recording': left > 0, 'left_s': max(0, round(left)), 'frames': frames, 'bytes': size}

    def start(self, body):
        n = (body or {}).get('seconds', 60) if isinstance(body, dict) else None
        if isinstance(n, bool) or not isinstance(n, (int, float)) or not 1 <= n <= RECORD_MAX_S:
            raise ValueError(f'seconds: 1 to {RECORD_MAX_S}')
        write_atomic(self.flag, f'{time.time() + n:.3f}\n')
        return self.view()

    def stop(self):
        try:
            os.unlink(self.flag)
        except FileNotFoundError:
            pass
        return self.view()

    def replay(self, data=None):
        """Recorded vs replayed (current settings), thinned to REPLAY_POINTS."""
        if data is None:
            try:
                with open(self.out, 'rb') as f:
                    data = f.read()
            except OSError:
                raise ValueError('no recording yet')
        if data[:2] == b'\x1f\x8b':
            try:
                data = gzip.decompress(data)
            except (OSError, EOFError, zlib.error) as e:
                raise ValueError(f'not a recording (gzip: {e})')
        lines = data.decode('utf-8', 'replace').splitlines()
        if not lines:
            raise ValueError('an empty recording')
        # A recording made with the look-ahead holds frames measured when
        # captured ("k": 1) and when shown ("k": 0): replay the captured ones.
        targets = {}                  # look-ahead: "k": 2, each frame's curve target
        if any(re.search(r'"k":\s*1\b', l) for l in lines):
            for l in lines:
                if re.search(r'"k":\s*2\b', l):
                    try:
                        d = json.loads(l)
                        targets[d['s']] = d['sp']
                    except (ValueError, KeyError):
                        pass
            lines = [l for l in lines if re.search(r'"k":\s*1\b', l) or '"settings"' in l]
        try:
            r = subprocess.run([self.vpd, '--replay', '-', '--config', self.engine_conf],
                               input='\n'.join(lines).encode(), capture_output=True, timeout=60,
                               env=dict(os.environ, LD_LIBRARY_PATH='/storage/.vp/lib'))
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ValueError(f'replay: {e}')
        rec_settings, rec = None, []
        for l in lines:
            try:
                d = json.loads(l)
            except ValueError:
                continue
            if 'settings' in d:
                rec_settings = d['settings']
            elif 'f' in d:
                if d.get('s') in targets:
                    d['sp'] = targets[d['s']]
                rec.append(d)
        now_settings, rep = None, []
        for l in r.stdout.decode().splitlines():
            d = json.loads(l)
            if 'settings' in d:
                now_settings = d['settings']
            else:
                rep.append(d)
        if not rec:
            raise ValueError('not a recording (no frames)')
        step = max(1, len(rec) // REPLAY_POINTS)
        t0 = rec[0].get('t', 0)
        pick = lambda xs, k: [x.get(k) for x in xs[::step]]
        return {'frames': len(rec), 'seconds': round(rec[-1].get('t', 0) - t0, 2),
                'recorded_settings': rec_settings, 'current_settings': now_settings,
                't': [round(x.get('t', 0) - t0, 3) for x in rec[::step]],
                'recorded': {'peak': pick(rec, 'pk'), 'smoothed': pick(rec, 'sp'),
                             'cuts': [round(x.get('t', 0) - t0, 3) for x in rec if x.get('cut')]},
                'replayed': {'smoothed': pick(rep, 'sp'),
                             'cuts': [round(x.get('t', 0) - t0, 3) for x in rep if x.get('cut')]}}


# ---- maintenance: logs, support bundle, restart, factory reset ------------------

VP_UNITS = ('symphonyvp-api', 'symphonyvp-input', 'symphonyvp-vpd', 'symphonyvp-tonemap',
            'symphonyvp-audio', 'symphonyvp-osd', 'symphonyvp-hdcp', 'symphonyvp-slot', 'symphonyvp-update-check')


def run_text(cmd, timeout=20):
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout)
        out = r.stdout + (r.stderr if r.returncode else b'')
        return out.decode('utf-8', 'replace')      # kernel messages are not all UTF-8
    except (OSError, subprocess.TimeoutExpired) as e:
        return f'({" ".join(cmd)}: {e})\n'


def box_logs(lines=3000):
    cmd = ['journalctl', '-b', '--no-pager', '-n', str(lines)]
    for u in VP_UNITS:
        cmd += ['-u', u]
    return run_text(cmd)


# Where users send a support bundle (the web page, the on-screen menu, the guide).
SUPPORT_EMAIL = 'alexscotti@gmail.com'
CRASH_DIR = '/storage/.vp-crash'
RESTART_WHY = {'watchdog_reboot': 'it stopped responding, and the watchdog restarted it',
               'kernel_panic': 'its system stopped with an error (a kernel panic)'}
CRASH_ID = re.compile(r'^[0-9]{4}-[a-z_]+$')


class Restarts:
    """The box restarting by itself. At boot src/wdt/vplogs saves each such
    restart in CRASH_DIR/<n>-<reason>/: the kernel's crash store (a panic's
    log and stack traces) and a README (reason, crashed_at, the boot ids). The
    newest one is shown (web page, on-screen menu, /api/status) until someone
    dismisses it; `dismissed` holds the last one dismissed."""

    def __init__(self, crash_dir=CRASH_DIR):
        self.dir = crash_dir
        self.dismissed_path = os.path.join(crash_dir, 'dismissed')
        self.lock = threading.Lock()

    def records(self):
        """Every saved restart, oldest first: dicts with id, reason and the README's fields."""
        try:
            names = sorted(n for n in os.listdir(self.dir)
                           if CRASH_ID.match(n) and os.path.isdir(os.path.join(self.dir, n)))
        except OSError:
            return []
        out = []
        for n in names:
            r = {'id': n, 'reason': n.split('-', 1)[1]}
            for line in (read_text(os.path.join(self.dir, n, 'README')) or '').splitlines():
                k, sep, v = line.partition(':')
                if sep:
                    r[k.strip().replace(' ', '_')] = v.strip()
            try:
                r['panic_log'] = any(f.startswith('dmesg-') for f in os.listdir(os.path.join(self.dir, n)))
            except OSError:
                r['panic_log'] = False
            out.append(r)
        return out

    def current(self):
        """The newest restart nobody has dismissed, or None."""
        recs = self.records()
        if not recs:
            return None
        last = recs[-1]
        if last['id'] <= (read_text(self.dismissed_path) or '').strip():
            return None
        t = last.get('crashed_at') or ''
        why = RESTART_WHY.get(last['reason'], f"it restarted unexpectedly ({last['reason']})")
        return {'id': last['id'], 'reason': last['reason'], 'time': int(t) if t.isdigit() else None,
                'why': why, 'message': f'The box restarted itself: {why}.', 'panic_log': last['panic_log']}

    def view(self):
        return {'restart': self.current(), 'saved': len(self.records()), 'email': SUPPORT_EMAIL}

    def dismiss(self, rid):
        if not isinstance(rid, str) or not CRASH_ID.match(rid):
            raise ValueError('id: a restart id from GET /api/restart')
        with self.lock:
            os.makedirs(self.dir, exist_ok=True)
            tmp = self.dismissed_path + '.tmp'
            with open(tmp, 'w') as f:
                f.write(rid + '\n')
            os.replace(tmp, self.dismissed_path)
        return self.view()


def crash_files(restarts, newest=5):
    """For the support bundle: the newest saved restarts' files, and the
    journal of the boot each one ended."""
    files = {}
    if not restarts:
        return files
    for r in restarts.records()[-newest:]:
        d = os.path.join(restarts.dir, r['id'])
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for n in names:
            try:
                with open(os.path.join(d, n), 'rb') as f:
                    files[f"crash/{r['id']}/{n}"] = f.read()
            except OSError:
                pass
        prev = r.get('previous_boot') or ''
        if re.match(r'^[0-9a-f]{32}$', prev):
            files[f"crash/{r['id']}/journal.txt"] = run_text(
                ['journalctl', '-b', prev, '--no-pager', '-o', 'short-iso', '-n', '20000'], timeout=60)
    return files


def support_bundle(live, settings_path, run_dir, restarts=None):
    """One .tar.gz for a bug report: settings, status, logs, kernel messages,
    versions, the signal and the kernel's state as files; the previous boot's
    journal and the restarts the box made by itself (crash/)."""
    files = {
        'status.json': json.dumps(live.status(), indent=1),
        'logs.txt': box_logs(10000),
        'dmesg.txt': run_text(['dmesg']),
        'versions.txt': ''.join(f'{p}:\n{read_text(p) or "-"}\n' for p in
                                ('/storage/.vp/VERSION', '/flash/slot.ini', '/proc/version', '/proc/cmdline')),
        'hdmirx.txt': read_text('/sys/class/hdmirx/hdmirx0/info') or '',
        'vfm.txt': read_text('/sys/class/vfm/map') or '',
        'video_state.txt': read_text('/sys/class/video/video_state') or '',
        'tonemap.txt': ''.join(f'{n}: {(read_text(os.path.join(TONEMAP_PARAMS, n)) or "").strip()}\n'
                               for n in sorted(os.listdir(TONEMAP_PARAMS))) if os.path.isdir(TONEMAP_PARAMS) else '',
        'units.txt': run_text(['systemctl', 'status', '--no-pager', *VP_UNITS]),
        'journal_previous_boot.txt': run_text(['journalctl', '-b', '-1', '--no-pager', '-o', 'short-iso',
                                               '-n', '20000'], timeout=60),
        'boots.txt': run_text(['journalctl', '--list-boots', '--no-pager'])
                     + '\nboot id, reason (vp_reboot_mode):\n'
                     + (read_text(os.path.join(restarts.dir if restarts else CRASH_DIR, 'boots.log')) or '-\n'),
    }
    files.update(crash_files(restarts))
    for name, path in (('settings.json', settings_path), ('engine.conf', os.path.join(run_dir, 'engine.conf')),
                       ('input_edid.bin', os.path.join(os.path.dirname(settings_path), 'edid_port0.bin'))):
        try:
            with open(path, 'rb') as f:
                files[name] = f.read()
        except OSError:
            pass
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as t:
        for name, data in files.items():
            data = data.encode() if isinstance(data, str) else data
            ti = tarfile.TarInfo('symphonyvp-support/' + name)
            ti.size, ti.mtime = len(data), int(time.time())
            t.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


# ---- test patterns ---------------------------------------------------------------

PATTERN_KINDS = ('window', 'field', 'ramp', 'bars', 'light_timing', 'light_levels')
PATTERN_S = 15 * 60


class Pattern:
    """A test pattern over the picture, for measuring the display (drawn by
    vposd on the graphics layer, in the output's own signal, which for an SDR
    input is the output's format while one shows: Store.write_kernel): `window` (a
    centred patch of `size` % of the screen at `level` % on black), `field`
    (the whole screen at `level` %), `ramp` (0-100 % in 21 steps), `bars`
    (75 % colour bars), `light_timing` (a patch on grey that changes colour
    with the projector's light, every `every_s` seconds between full light and
    `low` %: Light), `light_levels` (LightLevels). Ends after PATTERN_S, or from the remote's Back key."""

    def __init__(self, run_dir, clock=time.time):
        self.path = os.path.join(run_dir, 'pattern.json')
        self.flip_path = os.path.join(run_dir, 'light_flip')
        self.clock = clock

    def view(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            return {'kind': None}
        if d.get('until', 0) <= self.clock():
            return {'kind': None}
        d['left_s'] = round(d['until'] - self.clock())
        return d

    def set(self, body):
        if not isinstance(body, dict) or body.get('kind') not in PATTERN_KINDS:
            raise ValueError(f'kind: one of {", ".join(PATTERN_KINDS)}')
        d = {'kind': body['kind'], 'until': self.clock() + PATTERN_S}
        fields = (('level', 0, 100, 100), ('size', 1, 100, 10))
        if d['kind'] == 'light_timing':
            d['start'] = self.clock()
            fields = (('every_s', 2, 10, 3), ('low', 10, 90, 50))
        elif d['kind'] == 'light_levels':
            d['level'] = LightLevels.REF * 100 / 255
            fields = ()
        for k, lo, hi, dflt in fields:
            v = body.get(k, dflt)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not lo <= v <= hi:
                raise ValueError(f'{k}: {lo} to {hi}')
            d[k] = float(v)
        try:
            os.unlink(self.flip_path)    # an earlier test's last colour
        except FileNotFoundError:
            pass
        write_atomic(self.path, json.dumps(d))
        return self.view()

    def clear(self):
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        return self.view()


# ---- on-screen messages -----------------------------------------------------------

OSD_ANCHORS = ('top-left', 'top', 'top-right', 'left', 'center', 'right',
               'bottom-left', 'bottom', 'bottom-right')
OSD_NAME = re.compile(r'[a-z0-9_-]{1,32}')
OSD_COLOR = re.compile(r'#[0-9a-fA-F]{6}')
OSD_TEXT_MAX = 400
OSD_AREAS_MAX = 16
# Every field of an area: (default, low, high) for numbers, the choices for
# words. Sizes are pixels on a 1080-line output (scaled on others); x, y and
# width are % of the picture (or of the screen, `within` "screen").
OSD_FIELDS = {
    'anchor': ('top-left', OSD_ANCHORS),
    'within': ('picture', ('picture', 'screen')),
    'align': ('left', ('left', 'center', 'right')),
    'x': (1.5, 0, 50), 'y': (2.0, 0, 50),
    'width': (0, 0, 100),               # 0: as wide as the text
    'lines': (1, 1, 10),
    'font_size': (34, 12, 160),
    'text_color': ('#ffffff', None), 'background': ('#101218', None),
    'opacity': (70, 0, 100),            # the background's, %
    'padding': (14, 0, 80), 'radius': (10, 0, 80),
    'seconds': (5, 0, 3600),            # 0: until cleared
}


def osd_area(name, body, base=None):
    """An area's definition, checked: every field, from `body`, else `base`, else the default."""
    if not OSD_NAME.fullmatch(str(name)):
        raise ValueError('name: 1-32 of a-z 0-9 _ -')
    if not isinstance(body, dict):
        raise ValueError('an area is an object')
    unknown = set(body) - set(OSD_FIELDS) - {'name'}
    if unknown:
        raise ValueError(f'unknown field: {", ".join(sorted(unknown))}')
    out = {'name': name}
    for k, spec in OSD_FIELDS.items():
        v = body.get(k, (base or {}).get(k, spec[0]))
        if len(spec) == 3:
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not spec[1] <= v <= spec[2]:
                raise ValueError(f'{k}: {spec[1]} to {spec[2]}')
            v = int(v) if k in ('lines',) else float(v)
        elif spec[1] is None:
            if not isinstance(v, str) or not OSD_COLOR.fullmatch(v):
                raise ValueError(f'{k}: a colour, #rrggbb')
            v = v.lower()
        elif v not in spec[1]:
            raise ValueError(f'{k}: one of {", ".join(spec[1])}')
        out[k] = v
    return out


class Osd:
    """On-screen messages: text a controller puts in a named AREA of the
    picture for a while (drawn by vposd on the graphics layer, under the
    menu). An area (where, how it looks, how long by default) is saved on the
    box; showing text in it replaces what it showed and restarts its clock.
    A new box has no area: the controller defines the ones it uses."""

    def __init__(self, settings_dir, run_dir):
        self.areas_path = os.path.join(settings_dir, 'osd_areas.json')
        self.path = os.path.join(run_dir, 'osd_messages.json')
        self.draw_path = os.path.join(run_dir, 'osd_draw.json')   # what vposd draws
        self.lock = threading.Lock()
        self.areas = self._load()
        with self.lock:
            self._publish()

    def _load(self):
        try:
            with open(self.areas_path) as f:
                raw = json.load(f)
            return {n: osd_area(n, a) for n, a in raw.items()}
        except (OSError, ValueError, AttributeError):
            return {}

    @staticmethod
    def _write(path, d):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + '.tmp', 'w') as f:
            json.dump(d, f)
        os.replace(path + '.tmp', path)

    def _messages(self):
        try:
            with open(self.path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            return {}
        now = time.time()
        return {n: m for n, m in d.items() if not m.get('until') or m['until'] > now}

    def view(self):
        with self.lock:
            now = time.time()
            showing = {n: {'text': m['text'],
                           'left_s': round(m['until'] - now, 1) if m.get('until') else None}
                       for n, m in self._messages().items() if n in self.areas}
            return {'areas': list(self.areas.values()), 'showing': showing,
                    'anchors': list(OSD_ANCHORS)}

    def set_area(self, name, body):
        with self.lock:
            if name not in self.areas and len(self.areas) >= OSD_AREAS_MAX:
                raise ValueError(f'at most {OSD_AREAS_MAX} areas')
            self.areas[name] = osd_area(name, body, self.areas.get(name))
            self._write(self.areas_path, self.areas)
            self._publish()
        return self.view()

    def delete_area(self, name):
        with self.lock:
            if name not in self.areas:
                raise KeyError(name)
            del self.areas[name]
            self._write(self.areas_path, self.areas)
            msgs = self._messages()
            msgs.pop(name, None)                  # what it showed goes with it
            self._write(self.path, msgs)
            self._publish(msgs)
        return self.view()

    def show(self, body):
        if not isinstance(body, dict):
            raise ValueError('{"area", "text", "seconds"}')
        name, text = body.get('area'), body.get('text', '')
        if not isinstance(text, str) or len(text) > OSD_TEXT_MAX:
            raise ValueError(f'text: up to {OSD_TEXT_MAX} characters')
        with self.lock:
            if name not in self.areas:
                raise ValueError(f'no area named {name!r}: define it first (PUT /api/osd/areas/<name>)'
                                 if name else 'area: which area to show the text in')
            secs = body.get('seconds', self.areas[name]['seconds'])
            if isinstance(secs, bool) or not isinstance(secs, (int, float)) or not 0 <= secs <= 3600:
                raise ValueError('seconds: 0 (until cleared) to 3600')
            msgs = self._messages()
            if text.strip():
                msgs[name] = {'text': text.rstrip(), 'until': time.time() + secs if secs else 0}
            else:
                msgs.pop(name, None)
            self._write(self.path, msgs)
            self._publish(msgs)
        return self.view()

    def clear(self):
        with self.lock:
            self._write(self.path, {})
            self._publish({})
        return self.view()

    def reset(self):
        """Factory reset: no area, nothing showing."""
        with self.lock:
            try:
                os.unlink(self.areas_path)
            except FileNotFoundError:
                pass
            self.areas = {}
            self._write(self.path, {})
            self._publish({})

    def _publish(self, msgs=None):
        """What vposd draws: each showing area with its message (the lock is held)."""
        msgs = self._messages() if msgs is None else msgs
        self._write(self.draw_path, [dict(self.areas[n], text=m['text'], until=m.get('until', 0))
                                          for n, m in msgs.items() if n in self.areas])


# ---- controller menus ---------------------------------------------------------------
# A controller (an OWNER: any name it picks, "symphony", "homeassistant")
# publishes pages that vposd draws in the on-screen menu over the film. vpapi
# keeps the pages, each owner's lease, the boot id and the event ring, and
# writes run_dir/menu_pages.json for vposd. vposd keeps the menu itself (what
# is open, the cursor, the Menu Timeout) and tells vpapi what happens
# (POST /api/menu/report); keys and opens from a controller go to vposd over
# the unix socket run_dir/menu.sock, and vposd's answer is the reply.

MENU_NAME = re.compile(r'[A-Za-z0-9_.-]{1,64}')      # owner and page names
MENU_LANG = re.compile(r'[A-Za-z]{2,8}([_-][A-Za-z0-9]{1,8})*')
MENU_ROW_TYPES = ('choice', 'number', 'info', 'door', 'action')
MENU_KEYS = ('up', 'down', 'left', 'right', 'ok', 'back', 'menu')
MENU_EVENTS = 256
MENU_OWNERS_MAX = 8
MENU_PAGES_MAX = 64
MENU_ROWS_MAX = 100
MENU_OPTIONS_MAX = 1000          # a player numeric setting arrives as a long choice list
MENU_TEXT_MAX = 120
DELAY_SETTLE_S = 2                  # a new picture delay or output holds this long before its event
OUTPUT_EVENT_INPUT = ('present', 'eotf', 'dolby_vision', 'lldv', 'hdr10plus', 'frame_packed',
                      'max_cll', 'max_fall', 'mastering_peak', 'mastering_black')   # the input's part of an `output` event
MENU_LEASE = (60, 5, 600)                   # default, low, high (seconds)
MENU_PENDING = (5, 1, 60)
MENU_REMOVED_KEEP_S = 30                    # how long vposd can learn why a page went
MENU_SOCKET_TIMEOUT_S = 2.5               # under a controller's HTTP timeout: a clear 503, not a hang


class MenuClosed(Exception):
    """The menu is closed: the key was not taken (409)."""


class MenuUnavailable(Exception):
    """vposd did not answer on its socket (503)."""


def _menu_text(v, what, empty=True):
    if v is None and empty:
        return None
    if not isinstance(v, str) or len(v) > MENU_TEXT_MAX or (not empty and not v.strip()):
        raise ValueError(f'{what}: text, up to {MENU_TEXT_MAX} characters')
    return v


def _menu_number(v, what):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f'{what}: a number')
    return v


def _menu_scalar(v, what):
    if v is not None and (isinstance(v, (dict, list)) or (isinstance(v, str) and len(v) > 1000)):
        raise ValueError(f'{what}: a string, number, true/false or null')
    return v


def menu_row(r):
    """A page's row, checked: only the fields the box knows are kept."""
    if not isinstance(r, dict):
        raise ValueError('a row is an object')
    rid = r.get('id')
    if not isinstance(rid, str) or not 1 <= len(rid) <= 128:
        raise ValueError('row id: 1 to 128 characters')
    typ = r.get('type')
    if typ not in MENU_ROW_TYPES:
        raise ValueError(f'row {rid}: type is one of {", ".join(MENU_ROW_TYPES)}')
    enabled = r.get('enabled', True)
    if not isinstance(enabled, bool):
        raise ValueError(f'row {rid}: enabled is true or false')
    out = {'id': rid, 'type': typ, 'label': _menu_text(r.get('label') or '', f'row {rid}: label') or '',
           'enabled': enabled,
           'note': _menu_text(r.get('note'), f'row {rid}: note') or None}
    if typ in ('choice', 'number', 'info'):
        out['value'] = _menu_scalar(r.get('value'), f'row {rid}: value')
        out['value_label'] = _menu_text(r.get('value_label'), f'row {rid}: value_label')
    if typ == 'choice':
        opts = r.get('options')
        if not isinstance(opts, list) or not 1 <= len(opts) <= MENU_OPTIONS_MAX:
            raise ValueError(f'row {rid}: options, 1 to {MENU_OPTIONS_MAX} of {{"value", "label"}}')
        out['options'] = []
        for o in opts:
            if not isinstance(o, dict) or 'value' not in o:
                raise ValueError(f'row {rid}: an option is {{"value", "label"}}')
            out['options'].append({'value': _menu_scalar(o['value'], f'row {rid}: option value'),
                                   'label': _menu_text(o.get('label', str(o['value'])), f'row {rid}: option label',
                                                       empty=False)})
    elif typ == 'number':
        lo, hi = _menu_number(r.get('min'), f'row {rid}: min'), _menu_number(r.get('max'), f'row {rid}: max')
        st = _menu_number(r.get('step', 1), f'row {rid}: step')
        if lo > hi or st <= 0:
            raise ValueError(f'row {rid}: min <= max, and step above 0')
        out.update(min=lo, max=hi, step=st, unit=_menu_text(r.get('unit'), f'row {rid}: unit') or '',
                   value=_menu_number(r.get('value'), f'row {rid}: value'))
    elif typ == 'door':
        if not isinstance(r.get('page'), str) or not MENU_NAME.fullmatch(r['page']):
            raise ValueError(f'row {rid}: page, the page the door opens (1-64 of A-Z a-z 0-9 _ . -)')
        out['page'] = r['page']
    elif typ == 'action':
        out['confirm'] = _menu_text(r.get('confirm'), f'row {rid}: confirm') or None
    return out


def menu_page(name, body):
    """A page as PUT, checked. Fields the box does not know are left out."""
    if not MENU_NAME.fullmatch(str(name)):
        raise ValueError('page: 1-64 of A-Z a-z 0-9 _ . -')
    if not isinstance(body, dict):
        raise ValueError('a page is an object')
    lang = body.get('lang', 'en') or 'en'
    if not isinstance(lang, str) or not MENU_LANG.fullmatch(lang):
        raise ValueError('lang: a language tag (en, ru, es, zh, ja, ...)')
    root = body.get('root', False)
    if not isinstance(root, bool):
        raise ValueError('root: true or false')
    pending_s = body.get('pending_s', MENU_PENDING[0])
    if isinstance(pending_s, bool) or not isinstance(pending_s, (int, float)) \
            or not MENU_PENDING[1] <= pending_s <= MENU_PENDING[2]:
        raise ValueError(f'pending_s: {MENU_PENDING[1]} to {MENU_PENDING[2]}')
    ack = body.get('ack', 0)
    if ack is None:
        ack = 0
    if isinstance(ack, bool) or not isinstance(ack, int) or ack < 0:
        raise ValueError('ack: the seq of the last change the page answers (0: none)')
    rows = body.get('rows', [])
    if not isinstance(rows, list) or len(rows) > MENU_ROWS_MAX:
        raise ValueError(f'rows: a list, up to {MENU_ROWS_MAX}')
    rows = [menu_row(r) for r in rows]
    if len({r['id'] for r in rows}) != len(rows):
        raise ValueError('row ids repeat')
    message = body.get('message')
    if message is not None and (not isinstance(message, str) or len(message) > 200):
        raise ValueError('message: one line, up to 200 characters')
    title = body.get('title', name)
    return {'title': _menu_text(title, 'title', empty=False), 'lang': lang, 'root': root, 'rows': rows,
            'pending_s': pending_s, 'ack': ack, 'message': (message or '').strip() or None}


def _limit(v, spec, what):
    if v is None:
        return spec[0]
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not spec[1] <= v <= spec[2]:
        raise ValueError(f'{what}: {spec[1]} to {spec[2]}')
    return v


class Menus:
    """Controller pages, their owners' leases, and the event stream."""

    def __init__(self, run_dir, clock=time.time, font_dirs=None):
        self.path = os.path.join(run_dir, 'menu_pages.json')
        self.sock_path = os.path.join(run_dir, 'menu.sock')
        self.clock = clock
        self.boot_id = uuid.uuid4().hex             # new at each start: a controller's seq is void after it
        self.seq = 0
        self.events = []                            # the newest MENU_EVENTS
        self.cond = threading.Condition()           # the lock, and the long polls' wake-up
        self.owners = {}                            # owner -> {'lease_s', 'renewed', 'pages': {name: page}}
        self.pending = {}                           # (owner, page, row) -> {'value', 'seq', 'until'}
        self.removed = {}                           # 'owner/page' -> (reason, when)
        self.shown = {'open': False, 'owner': None, 'page': None}     # as vposd last said
        self.langs = fonts.langs(fonts.search_dirs() if font_dirs is None else font_dirs)
        self.delay = None                           # the picture delay last announced (a `delay` event)
        self.delay_seen = None                      # (delay, since): a new figure waits DELAY_SETTLE_S
        self.output = None                          # the video output last announced (an `output` event)
        self.output_seen = None                     # (output, since): as delay_seen
        self.aspect = None                          # the aspect ratio last announced (an `aspect` event)
        self.aspect_seen = None                     # (aspect, since): as delay_seen
        self.placement = None                       # the last `placement` shown (a `placement` event)
        self.pattern = None                         # the test pattern showing (a `pattern` event)
        with self.cond:
            self._publish()

    # -- the lock is held in the methods starting with _

    def _event(self, typ, **fields):
        self.seq += 1
        ev = dict(fields, type=typ, seq=self.seq, time=round(self.clock(), 3))
        self.events.append(ev)
        del self.events[:-MENU_EVENTS]
        self.cond.notify_all()
        return ev

    def _renew(self, owner, lease_s=None):
        if not MENU_NAME.fullmatch(str(owner)):
            raise ValueError('owner: 1-64 of A-Z a-z 0-9 _ . -')
        o = self.owners.get(owner)
        if o is None:
            if len(self.owners) >= MENU_OWNERS_MAX:
                raise ValueError(f'at most {MENU_OWNERS_MAX} owners')
            o = self.owners[owner] = {'lease_s': MENU_LEASE[0], 'renewed': self.clock(), 'pages': {}}
        if lease_s is not None:
            o['lease_s'] = lease_s
        o['renewed'] = self.clock()
        return o

    def _remove(self, owner, names, reason):
        o = self.owners.get(owner)
        if not o:
            return
        now = self.clock()
        for n in names:
            o['pages'].pop(n, None)
            self.removed[f'{owner}/{n}'] = (reason, now)
            for k in [k for k in self.pending if k[:2] == (owner, n)]:
                del self.pending[k]

    def _expire(self):
        now, changed = self.clock(), False
        for owner, o in list(self.owners.items()):
            if now - o['renewed'] > o['lease_s']:
                self._remove(owner, list(o['pages']), 'lease')
                del self.owners[owner]
                changed = True
        for k, (_, when) in list(self.removed.items()):
            if now - when > MENU_REMOVED_KEEP_S:
                del self.removed[k]
                changed = True
        if changed:
            self._publish()

    def _page_out(self, owner, name, page):
        rows = []
        for r in page['rows']:
            p = self.pending.get((owner, name, r['id']))
            rows.append(dict(r, pending=dict(p)) if p else r)
        return dict(page, rows=rows)

    def _publish(self):
        """What vposd draws from: every page, with its rows' pending values
        (`until` in wall-clock seconds: past it, vposd shows the owner's value
        and "Not applied"), and why recently removed pages went."""
        d = {'boot_id': self.boot_id,
             'owners': {owner: {n: self._page_out(owner, n, p) for n, p in o['pages'].items()}
                        for owner, o in self.owners.items()},
             'removed': {k: r for k, (r, _) in self.removed.items()}}
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path + '.tmp', 'w') as f:
            json.dump(d, f)
        os.replace(self.path + '.tmp', self.path)

    def _page(self, owner, name):
        try:
            return self.owners[owner]['pages'][name]
        except KeyError:
            raise KeyError(f'no page {owner}/{name}') from None

    # -- the API

    def expire(self):
        with self.cond:
            self._expire()

    def view(self):
        with self.cond:
            self._expire()
            return {'boot_id': self.boot_id, 'seq': self.seq, 'open': self.shown['open'],
                    'owner': self.shown['owner'], 'page': self.shown['page'],
                    'owners': {owner: list(o['pages']) for owner, o in self.owners.items()},
                    'langs': list(self.langs),
                    'delay': dict(self.delay) if self.delay else None,
                    'output': dict(self.output) if self.output else None,
                    'aspect': dict(self.aspect) if self.aspect else None,
                    'placement': dict(self.placement) if self.placement else None,
                    'pattern': self.pattern}

    def put_page(self, owner, name, body):
        page = menu_page(name, body)
        with self.cond:
            self._expire()
            o = self.owners.get(owner)
            if (o is None or name not in o['pages']) and o is not None and len(o['pages']) >= MENU_PAGES_MAX:
                raise ValueError(f'at most {MENU_PAGES_MAX} pages an owner')
            o = self._renew(owner)
            # The pending rule: a change newer than this page's ack keeps its
            # pending value (the PUT answers a step the user has passed); one
            # the ack covers is answered, and the row shows the owner's value.
            types = {r['id']: r['type'] for r in page['rows']}
            for k in [k for k in self.pending if k[:2] == (owner, name)]:
                if self.pending[k]['seq'] <= page['ack'] or types.get(k[2]) not in ('choice', 'number'):
                    del self.pending[k]
            o['pages'][name] = page
            self.removed.pop(f'{owner}/{name}', None)
            self._publish()
        return self.view()

    def lease(self, owner, body):
        lease_s = _limit(body.get('lease_s'), MENU_LEASE, 'lease_s')
        with self.cond:
            self._expire()
            o = self._renew(owner, lease_s)
            return {'owner': owner, 'lease_s': o['lease_s'], 'pages': list(o['pages'])}

    def delete(self, owner, name=None):
        with self.cond:
            self._expire()
            o = self.owners.get(owner)
            if o is None or (name is not None and name not in o['pages']):
                raise KeyError('no such page')
            if name is None:
                self._remove(owner, list(o['pages']), 'api')
                del self.owners[owner]
            else:
                self._renew(owner)
                self._remove(owner, [name], 'api')
            self._publish()
        return self.view()

    def follow_delay(self, picture_ms, lookahead_ms, frames, rate, audio, audio_offset):
        """The picture's delay now (GET /api/status audio.picture_ms), with the
        Audio setting and Audio Offset: a `delay` event once a new figure has
        held DELAY_SETTLE_S (an input change passes through several rates and
        formats on its way), so a controller that sets an AVR's lip sync
        follows each film, and whether the box carries the sound, without
        polling."""
        now = self.clock()
        cur = {'picture_ms': picture_ms, 'lookahead_ms': lookahead_ms,
               'lookahead_frames': frames, 'rate': rate, 'audio': audio, 'audio_offset': audio_offset}
        self._settle('delay', cur, now)

    def follow_output(self, signal, output_mode, inp):
        """The video output now (GET /api/status output: mode, colour_format,
        depth, signal, colorimetry, frame_packing) with the Video Output Format setting
        and the input it comes from (GET /api/status input: OUTPUT_EVENT_INPUT,
        None when not known): an `output` event once it has held
        DELAY_SETTLE_S, so a controller that sets a display's picture mode (SDR
        or HDR10, 3D, or by the film's own HDR) follows each film without
        polling."""
        src = {k: inp.get(k) for k in OUTPUT_EVENT_INPUT}
        src['present'] = bool(src['present'])
        self._settle('output', {**signal, 'output_mode': output_mode, 'input': src}, self.clock())

    def follow_pattern(self, kind):
        """The test pattern showing now (Pattern's `kind`, None: none): a
        `pattern` event when one starts, changes or ends, however it ended
        (DELETE, Back, its 15 minutes). While one shows the menu's keys are
        its (POST /api/menu/key), so a controller routes them here."""
        with self.cond:
            if kind != self.pattern:
                self.pattern = kind
                self._event('pattern', kind=kind)

    def follow_aspect(self, aspect):
        """The picture's aspect ratio as found from the black bars now (Aspect's
        view): an `aspect` event with its `state` and `ratio` once they have
        held DELAY_SETTLE_S. Reported only: the box does nothing with it."""
        self._settle('aspect', {'state': aspect['state'], 'ratio': aspect['ratio']}, self.clock())

    def follow_placement(self, events):
        """Placement's events, each a `placement` event at once (no settling)."""
        with self.cond:
            for ev in events:
                if ev['phase'] == 'shown':
                    self.placement = dict(ev)
                self._event('placement', **ev)

    def follow_visible(self, rect):
        """Visible's view as it changes: a `visible` event at once (`x`, `y`,
        `width`, `height`, each null when none of the frame is seen)."""
        with self.cond:
            self._event('visible', **(rect or dict.fromkeys(('x', 'y', 'width', 'height'))))

    def _settle(self, kind, cur, now):
        """A `kind` event (self.<kind>, self.<kind>_seen) once `cur` has held
        DELAY_SETTLE_S and differs from the last one sent."""
        with self.cond:
            seen = getattr(self, kind + '_seen')
            if seen is None or seen[0] != cur:
                seen = (cur, now)
                setattr(self, kind + '_seen', seen)
            if cur != getattr(self, kind) and now - seen[1] >= DELAY_SETTLE_S:
                setattr(self, kind, cur)
                self._event(kind, **cur)

    def delay_view(self):
        with self.cond:
            return dict(self.delay) if self.delay else None

    def events_since(self, since=0, boot_id=None, timeout=0):
        """Events newer than `since`, waiting up to `timeout` s for one."""
        with self.cond:
            if boot_id and boot_id != self.boot_id:
                return {'boot_id': self.boot_id, 'seq': self.seq, 'events': []}
            since = min(since, self.seq)
            self.cond.wait_for(lambda: self.seq > since, timeout)
            return {'boot_id': self.boot_id, 'seq': self.seq,
                    'events': [e for e in self.events if e['seq'] > since]}

    def report(self, body):
        """What vposd tells: the menu opened, shows another page, closed; a
        change, an action, a door; a key of the Cube's remote while closed."""
        typ = body.get('type')
        with self.cond:
            self._expire()
            if typ in ('opened', 'showing'):
                self.shown = {'open': True, 'owner': body.get('owner'), 'page': body.get('page')}
                if typ == 'opened':
                    self._event('menu_opened', owner=body.get('owner'), page=body.get('page'))
                return {'seq': self.seq}
            if typ == 'closed':
                reason = body.get('reason')
                reason = reason if reason in ('key', 'timeout', 'api', 'lease', 'restart') else 'key'
                was_open, self.shown = self.shown['open'], {'open': False, 'owner': None, 'page': None}
                if reason == 'restart' and not was_open:
                    return {'seq': self.seq}            # vposd started; nothing was open
                return {'seq': self._event('menu_closed', reason=reason)['seq']}
            if typ == 'key':
                if body.get('key') not in MENU_KEYS + ('playpause',):
                    raise ValueError('key: ' + ', '.join(MENU_KEYS + ('playpause',)))
                source = body.get('source') if body.get('source') in ('ir', 'bluetooth') else 'ir'
                return {'seq': self._event('key', key=body['key'], source=source)['seq']}
            owner, name, rid = body.get('owner'), body.get('page'), body.get('row')
            page = self._page(owner, name)
            row = next((r for r in page['rows'] if r['id'] == rid), None)
            if row is None:
                raise KeyError(f'no row {rid}')
            if not row['enabled']:
                raise ValueError(f'row {rid} is not enabled')
            if typ == 'change':
                if row['type'] not in ('choice', 'number'):
                    raise ValueError(f'row {rid} is not a choice or a number')
                value = body.get('value')
                if row['type'] == 'choice' and value not in [o['value'] for o in row['options']]:
                    raise ValueError(f'row {rid}: not one of its options')
                if row['type'] == 'number' and (isinstance(value, bool) or not isinstance(value, (int, float))
                                                or not row['min'] <= value <= row['max']):
                    raise ValueError(f"row {rid}: {row['min']} to {row['max']}")
                ev = self._event('change', owner=owner, page=name, row=rid, value=value)
                self.pending[(owner, name, rid)] = {'value': value, 'seq': ev['seq'],
                                                    'until': self.clock() + page['pending_s']}
                self._publish()
                return {'seq': ev['seq']}
            if typ == 'action' and row['type'] == 'action':
                return {'seq': self._event('action', owner=owner, page=name, row=rid)['seq']}
            if typ == 'door' and row['type'] == 'door':
                return {'seq': self._event('door', owner=owner, page=name, row=rid, target=row['page'])['seq']}
            raise ValueError(f'report: {typ} does not fit row {rid}')

    # -- to vposd, over its socket (never with the lock held: vposd reports
    # back over HTTP while it handles the request)

    def ask_osd(self, msg):
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sk:
                sk.settimeout(MENU_SOCKET_TIMEOUT_S)
                sk.connect(self.sock_path)
                sk.sendall(json.dumps(msg).encode() + b'\n')
                buf = b''
                while not buf.endswith(b'\n'):
                    chunk = sk.recv(4096)
                    if not chunk:
                        break
                    buf += chunk
            return json.loads(buf or b'{}')
        except (OSError, ValueError) as e:
            raise MenuUnavailable(f'the on-screen menu is not answering ({e.__class__.__name__})') from None

    def key(self, body):
        k = body.get('key')
        if k not in MENU_KEYS:
            raise ValueError('key: one of ' + ', '.join(MENU_KEYS))
        r = self.ask_osd({'key': k})
        if r.get('used'):
            return {'used': True}
        if r.get('closed'):
            raise MenuClosed('the menu is closed')
        raise MenuUnavailable(r.get('error') or 'the on-screen menu did not take the key')

    def open(self, body):
        owner, name = body.get('owner'), body.get('page')
        if owner is None and name == 'dashboard':        # the box's Dashboard
            r = self.ask_osd({'open': {'box': 'dashboard'}})
            if r.get('error'):
                raise MenuUnavailable(r['error'])
            return self.view()
        if owner is not None or name is not None:
            with self.cond:
                self._expire()
                self._page(owner, name)              # KeyError: 404
        r = self.ask_osd({'open': {'owner': owner, 'page': name} if owner is not None else None})
        if r.get('error'):
            raise MenuUnavailable(r['error'])
        return self.view()

    def close(self):
        r = self.ask_osd({'close': 'api'})
        if r.get('error'):
            raise MenuUnavailable(r['error'])
        return self.view()

    def run(self):
        """Leases end by themselves."""
        while True:
            time.sleep(1)
            try:
                self.expire()
            except Exception as e:                  # keep going whatever happens
                print(f'vpapi: menus: {e!r}', flush=True)


# ---- the screen: fitting the picture to it -----------------------------------

FRAME_RATIO = 16 / 9


def picture_height(ratio):
    """A centred picture of `ratio` as a share of the 16:9 frame's height
    (within 1 % of 16:9: the whole frame)."""
    r = float(ratio)
    if r <= 0 or abs(r / FRAME_RATIO - 1) < 0.01:
        return 1.0
    return min(1.0, FRAME_RATIO / r)


def picture_width(ratio):
    """A centred picture of `ratio` as a share of the 16:9 frame's width."""
    r = float(ratio)
    if r <= 0 or abs(r / FRAME_RATIO - 1) < 0.01:
        return 1.0
    return min(1.0, r / FRAME_RATIO)


def bar_crop(share):
    """The crop of each bar beside a centred picture taking `share` of the frame."""
    return round((1 - share) / 2, 5)


def fit_to_screen(ratio, rect, screen_ratio, narrower, zoom=1.0, trim=0.0, shift='off', balanced=0.97):
    """The placement of a picture of `ratio` (its black bars cropped) on a
    screen: `rect` (x, y, w, h; fractions of the panel) whose real aspect
    ratio is `screen_ratio`; the picture fitted to it shrunk by `zoom`.

    A picture as wide or wider fills the width. A narrower one is shown as
    `narrower` says: pillarbox (the full height), stretch / panorama (the
    whole screen: evenly / the sides more), zoom (the full width, its top and
    bottom cut off), balanced (zoom shrunk to `balanced` of its size: what
    still reaches past the screen's height cut off, black at the sides; a
    picture that fits the height shrunk that much is pillarboxed instead),
    full (the size a picture of the screen's ratio has: past the screen's top
    and bottom; what goes past the output is cut off).

    Then `shift`: off centres the picture on the screen, bottom / top puts
    its lower / upper edge on the screen's own edge, whatever the zoom (moved
    by half the difference of the heights: a controller's shift to a base
    picture of the screen's ratio); and `trim` moves it down by that share
    of its height."""
    cv, ch = bar_crop(picture_height(ratio)), bar_crop(picture_width(ratio))
    hp, wp = 1 - 2 * cv, 1 - 2 * ch
    r = wp / hp * FRAME_RATIO                  # the picture's ratio as the bars leave it
    x, y, sw, sh0 = rect
    cx, cy = x + sw / 2, y + sh0 / 2
    sw, sh = sw * zoom, sh0 * zoom             # the screen fitted to
    w, h, stretch = sw, sh, 1
    if r >= screen_ratio * 0.995:              # as wide or wider: the full width
        h = sh * screen_ratio / r
    elif narrower == 'pillarbox':
        w = sw * r / screen_ratio
    elif narrower == 'zoom':                   # the picture's middle of the screen's ratio
        cv += (hp - wp * FRAME_RATIO / screen_ratio) / 2
    elif narrower == 'balanced':               # zoom, shrunk: its height past the screen's cut off
        tall = sh * screen_ratio / r * balanced
        if tall > sh:
            w = sw * balanced
            cv += hp * (1 - sh / tall) / 2
        else:                                  # it fits shrunk: never smaller than pillarboxed
            w = sw * r / screen_ratio
    elif narrower == 'panorama':
        stretch = 4
    elif narrower == 'full':                   # the width a screen-filling picture's height gives it
        w = sw * wp
        h = sh * screen_ratio / r * wp
    if shift == 'bottom':                      # on the screen's own edge, zoomed or not
        cy += (sh0 - h) / 2
    elif shift == 'top':
        cy -= (sh0 - h) / 2
    cy += trim * h
    return placement((cv, ch, cv, ch), (cx - w / 2, cy - h / 2, w, h), stretch=stretch)


PANELS = {'16:9': FRAME_RATIO, '17:9': 4096 / 2160}


def panel_ratio(proc):
    """The display panel's aspect ratio (the Panel setting)."""
    return PANELS.get(proc.get('screen_panel'), FRAME_RATIO)


def screen_rect(mode, proc):
    """The screen on the panel: (x, y, w, h) in fractions of the panel, and
    its real aspect ratio. None: the Screen is off."""
    p = panel_ratio(proc)
    if mode == 'ratio':
        # The projector zoomed so a centred picture of the screen's ratio fills
        # it: the screen is that band of the panel (a ratio within 1 % of the
        # panel's: all of it).
        s = float(proc['screen_ratio'])
        if abs(s / p - 1) < 0.01:
            return (0, 0, 1, 1), p
        if s > p:
            hb = p / s
            return (0, (1 - hb) / 2, 1, hb), s
        wb = s / p
        return ((1 - wb) / 2, 0, wb, 1), s
    if mode == 'anamorphic':
        # The lens widens the whole panel by L: the screen is all of it, of
        # real ratio panel x L.
        return (0, 0, 1, 1), p * proc['screen_lens']
    return None


def shift_3d(ratio, rect, shift, trim, whole):
    """With frame packing out, the picture is shown line for line (the frame
    packed eye is the whole 16:9 output, which the projector centres on the
    panel at its full height): the vertical shift, a share of the eye's
    height, that puts its lower (upper) edge on the screen's, as the Screen
    does in 2D. A picture taller than the screen is centred on it."""
    x, y, w, h = rect
    hp = 1.0 if whole else picture_height(ratio)
    bar = (1 - hp) / 2
    if hp >= h - 1e-6 or shift == 'off':
        s = (y + h / 2) - 0.5
    elif shift == 'bottom':
        s = (y + h) - (1 - bar)
    else:
        s = y - bar
    return s + trim * hp


def screen_placement(mode, ratio, proc, whole=False):
    """The placement for the Screen's mode and a picture of `ratio` (None:
    off). `whole`: the whole 16:9 frame, never cropped (a controller's own
    menus): pillarboxed into the screen whatever Narrower Pictures says."""
    sr = screen_rect(mode, proc)
    if sr is None:
        return None
    rect, s = sr
    if whole:
        ratio = FRAME_RATIO
    narrower = 'pillarbox' if whole else proc['screen_narrower']
    pl = fit_to_screen(ratio, rect, s, narrower, proc['screen_zoom'] / 100, proc['screen_trim'] / 100,
                       proc['screen_shift'], proc.get('screen_balanced', 97) / 100)
    return placement(pl['crop'], pl['window'], pl['stretch'], panel=panel_ratio(proc),
                     shift3d=shift_3d(ratio, rect, proc['screen_shift'], proc['screen_trim'] / 100, whole))


KNOWN_RATIOS = (1.33, 1.37, 1.66, 1.78, 1.85, 1.9, 2.0, 2.2, 2.35, 2.39, 2.4, 2.55, 2.76)


SNAP = 0.012           # a measured ratio within this of a standard one is that one


def snap_ratio(r):
    """The standard film ratio within SNAP of a measured one, else None (13
    dark rows at the foot of a 1080 picture read 1.82: not 1.85)."""
    best = min(KNOWN_RATIOS, key=lambda k: abs(k / r - 1))
    return best if abs(best / r - 1) <= SNAP else None


def _ints(text, n):
    try:
        v = [int(x) for x in (text or '').split()]
    except ValueError:
        return None
    return v if len(v) == n else None


class Aspect:
    """The picture's aspect ratio, found from its black bars: reported (GET
    /api/aspect, the `aspect` event), and the Screen's ratio when no
    controller has set one.

    The bars: tonemap.ko's input bar search (in_bars: the capture side's luma
    histogram, for every input, SDR or HDR, before any crop), except for a
    standard (TV-led) Dolby Vision input (tonemap.ko's in_state "dv"), whose
    signal is not luma: there the tone mapper's bars (the ones its picture names, or its search on the
    shown frame; `bars_state`). `state`:
      detected     `ratio` is the standard film ratio the bars make (below); a
                   black frame or a new search keeps it
      searching    no ratio taken yet on this input
      cropped      (Dolby Vision only: the tone mapper sees the picture as
                   shown) a crop on both sides hides how far it goes
      unavailable  no bars are being found (no input, or Processing on Bypass)

    The input's bars (one reading a second): the picture is the frame less
    the bars found at the top and bottom, when they are the same or all on
    one side (within EVEN of the height; a source that moves the picture down
    for an image shift sends all the black on top; split any other way, a
    subtitle in a bar, they are no reading), and less the left and right bars
    when both are there (a pillarbox is centred; a dark edge on one side is
    no bar). Each reading's ratio within SNAP of a
    standard one is a vote; the ratio is the one with at least VOTE_SHARE of
    the votes of the last HISTORY_S, and at least MIN_VOTES; a reading within
    STICK of the ratio taken votes for it (standard ratios a row apart, 2.39
    and 2.40, do not take turns as a bar reads a row deeper). A reading no
    standard ratio matches (a subtitle in a bar, a dark scene reaching into
    the bars) does not vote, and a stray one is outvoted. A change of ratio
    is taken once the new one has the votes: about 6 s.

    A film that starts with a subtitle in its bottom bar has no reading until
    the text goes. While no ratio is taken, the top bar alone then says it:
    deeper than the bottom one, standing still for TOP_READINGS readings with
    no picture in it, it is taken as both (TOP_MIN and wider: a narrower
    film's bars have no room for text).

    The tone mapper's bars (standard Dolby Vision) are taken as centred, and a
    ratio once it has been the same for STABLE_S.

    With Aspect Ratio Switching on (tonemap.ko's aspect_hold), the input's
    ratio (a standard Dolby Vision input's too: its frames' intensity is
    read) is tonemap.ko's instead (aspect_now: the ratio of the frame shown,
    decided frame by frame in the look-ahead, from the frame it starts on;
    `source` lookahead), as soon as it has one; the bars are still reported.

    A new frame size (another input or mode) starts again from `searching`,
    and so does a change between 3D and 2D: a frame packed 1080p picture is
    reported at its eye's size, the size of the 1080p menu after the film."""
    STABLE_S = 3.0
    STALE_S = 2.0
    HISTORY_S = 10.0
    VOTE_SHARE = 0.6
    STICK = 0.006
    MIN_VOTES = 5
    TOP_READINGS = 12
    TOP_MIN = 2.0
    TOP_SAME = 1 / 270      # the top bar stands still: within this share of the height
    EDGE = 0.005            # a bar within this share of the frame of the crop reaches it
    EVEN = 0.01             # top and bottom bars the same, or one none, within this share of the height

    def __init__(self, tonemap_params=TONEMAP_PARAMS, clock=time.monotonic):
        self.params, self.clock = tonemap_params, clock
        self.lock = threading.Lock()
        self.frames, self.frames_at = None, 0.0
        self.cycles, self.cycles_at = None, 0.0
        self.frame = None                       # (w, h) the bars are in
        self.source = None                      # 'input' or 'tonemap'
        self.packed = False                     # ... and are a frame packed 3D input's
        self.history = []                       # [(time, the standard ratio voted)]
        self.detected = None                    # (ratio, since) taken
        self.candidate = None                   # (ratio, since) seen
        self.top = None                         # (the top bar watched alone, how many readings)
        self.ahead = False                      # the ratio is tonemap.ko's, decided in the look-ahead
        self.last = {'state': 'unavailable', 'ratio': None, 'measured': None, 'bars': None,
                     'frame': None, 'source': None, 'since_s': None}
        self.off = lambda: False                # Processing on Bypass: no ratio is found

    def _param(self, name):
        return (read_text(os.path.join(self.params, name)) or '').strip()

    def _view(self, state, now, measured=None, bars=None):
        if state == 'detected':
            ratio, since = self.detected[0], round(now - self.detected[1], 1)
        else:
            ratio, since = None, None
        return {'state': state, 'ratio': ratio,
                'measured': round(measured, 3) if measured else None,
                'bars': dict(zip(('top', 'bottom', 'left', 'right'), bars)) if bars else None,
                'frame': {'width': self.frame[0], 'height': self.frame[1]} if self.frame else None,
                'source': None if state == 'unavailable' else 'lookahead' if self.ahead else self.source,
                'since_s': since}

    def update(self, now=None):
        """Reads tonemap.ko's bars and answers the view now."""
        now = self.clock() if now is None else now
        with self.lock:
            self.last = self._update(now)
            return dict(self.last)

    def view(self):
        with self.lock:
            return dict(self.last)

    def _reset(self):
        self.detected = self.candidate = self.top = None
        self.history = []
        self.ahead = False

    def again(self):
        """Another picture at the same size (the player's menu, then a film):
        its ratio is searched from the start."""
        with self.lock:
            self._reset()

    def _top_alone(self, now, w, h, bars):
        """No ratio yet: does the top bar alone say it, a subtitle being in
        the bottom one? A reading with picture in the bar watched starts
        again; a darker one (a deeper bar) neither counts nor ends it."""
        t, b, l, r = bars
        same, even = max(2, h * self.TOP_SAME), max(2, h * self.EVEN)
        if self.top and t + same < self.top[0]:
            self.top = None
        if b <= even or t <= b + even or min(l, r) > max(2, w * self.TOP_SAME) or h - 2 * t <= 0:
            return
        ratio = snap_ratio(w / (h - 2 * t))
        if ratio is None or ratio < self.TOP_MIN:
            return
        if self.top is None:
            self.top = (t, 0)
        if abs(t - self.top[0]) > same:
            return
        self.top = (self.top[0], self.top[1] + 1)
        if self.top[1] >= self.TOP_READINGS:
            self.detected, self.top = (ratio, now), None
            print(f'vpapi: aspect: {ratio:.2f} (input: the top bar alone, bars {t} {b} {l} {r} in {w}x{h})',
                  flush=True)

    def _lookahead_ratio(self):
        """The ratio tonemap.ko gives the frame shown (Aspect Ratio Switching,
        aspect_now), or None: switching off, or no ratio decided yet."""
        hold = self._param('aspect_hold')
        if not hold.isdigit() or int(hold) == 0:
            return None
        v = _ints(self._param('aspect_now'), 3)
        if not v or v[0] <= 0:
            return None
        r = v[0] / 100
        return r if r in KNOWN_RATIOS else None

    def _take_ahead(self, now, ratio):
        if self.detected is None or self.detected[0] != ratio or not self.ahead:
            if self.detected is None or self.detected[0] != ratio:
                self.detected = (ratio, now)
                print(f'vpapi: aspect: {ratio:.2f} (look-ahead: from its first frame)', flush=True)
            self.ahead = True
            self.history = []

    def _new_frame(self, w, h, source):
        packed = self._param('in_eye') not in ('', '0')         # vpin: an eye's lines
        if (w, h) != self.frame or source != self.source or packed != self.packed:
            if self.frame is not None and self.detected:
                print(f'vpapi: aspect: {w}x{h} ({source}): searching again', flush=True)
            self.frame, self.source, self.packed = (w, h), source, packed
            self._reset()

    def _take(self, now, raw, bars):
        """A raw ratio read: snapped, and taken once stable."""
        held = 'detected' if self.detected else 'searching'
        ratio = snap_ratio(raw)
        if ratio is None:                       # not a film's ratio: hold
            return self._view(held, now, raw, bars)
        if self.candidate is None or self.candidate[0] != ratio:
            self.candidate = (ratio, now)
        if now - self.candidate[1] >= self.STABLE_S and (self.detected is None or self.detected[0] != ratio):
            self.detected = (ratio, now)
            print(f'vpapi: aspect: {ratio:.2f} ({self.source}: bars {" ".join(map(str, bars))} '
                  f'in {self.frame[0]}x{self.frame[1]})', flush=True)
        return self._view('detected' if self.detected else 'searching', now, raw, bars)

    def _update(self, now):
        if self.off():
            self._reset()
            self.frame = None
            return self._view('unavailable', now)
        # tonemap.ko marks a standard Dolby Vision input frame by frame ("dv")
        if self._param('in_state').startswith('dv'):
            return self._update_tonemap(now)
        return self._update_input(now)

    def _update_input(self, now):
        c = self._param('in_cycles')
        if c != self.cycles:
            self.cycles, self.cycles_at = c, now
        state = self._param('in_state').split()
        if not state or state[0] not in ('found', 'searching', 'black'):
            self._reset()
            self.frame = None
            return self._view('unavailable', now)
        try:
            w, h = (int(x) for x in state[1].split('x'))
        except (IndexError, ValueError):
            return self._view('detected' if self.detected else 'searching', now)
        self._new_frame(w, h, 'input')
        ahead = self._lookahead_ratio()
        if ahead is not None:
            self._take_ahead(now, ahead)
        elif self.ahead:                        # switching turned off: the vote again
            self._reset()
        held = 'detected' if self.detected else 'searching'
        if state[0] != 'found' or now - self.cycles_at > self.STALE_S:
            return self._view(held, now)        # searching, a black frame: hold
        v = _ints(self._param('in_bars').rsplit(' ', 1)[0], 4)
        if v is None:
            return self._view(held, now)
        t, b, l, r = v
        if self.detected is None:
            self._top_alone(now, w, h, v)
            held = 'detected' if self.detected else 'searching'
        side = l + r if min(l, r) else 0
        if w - side <= 0 or h - t - b <= 0:
            return self._view(held, now, bars=v)
        even = max(2, h * self.EVEN)
        if abs(t - b) > even and min(t, b) > even:      # neither centred nor moved to an edge
            return self._view(held, now, bars=v)
        raw = (w - side) / (h - t - b)
        if ahead is not None:                   # reported; the ratio is tonemap.ko's
            return self._view(held, now, raw, v)
        self.history = [x for x in self.history if now - x[0] <= self.HISTORY_S]
        # within STICK of the ratio taken: a vote for it (2.39 and 2.40 are a
        # row apart at 1080; a bar read a row deeper must not change it)
        if self.detected and abs(raw / self.detected[0] - 1) <= self.STICK:
            vote = self.detected[0]
        else:
            vote = snap_ratio(raw)
        if vote is not None:
            self.history.append((now, vote))
        votes = [x[1] for x in self.history]
        if votes:
            best = max(set(votes), key=votes.count)
            n = votes.count(best)
            if n >= self.MIN_VOTES and n >= self.VOTE_SHARE * len(votes) and \
               (self.detected is None or self.detected[0] != best):
                self.detected = (best, now)
                print(f'vpapi: aspect: {best:.2f} (input: bars {t} {b} {l} {r} in {w}x{h}; '
                      f'{n} of {len(votes)} readings)', flush=True)
        return self._view('detected' if self.detected else 'searching', now, raw, v)

    def _update_tonemap(self, now):
        f = self._param('frames')
        if f != self.frames:
            self.frames, self.frames_at = f, now
        state = self._param('bars_state').split()
        if now - self.frames_at > self.STALE_S or not state or state[0] not in ('found', 'searching'):
            self._reset()
            self.frame = None
            return self._view('unavailable', now)
        try:
            w, h = (int(x) for x in state[1].split('x'))
        except (IndexError, ValueError):
            return self._view('detected' if self.detected else 'searching', now)
        self._new_frame(w, h, 'tonemap')
        bars = _ints(self._param('bars'), 4)
        # Aspect Ratio Switching: tonemap.ko reads each frame's intensity for
        # its bars and decides in the look-ahead, as for any other input
        ahead = self._lookahead_ratio()
        if ahead is not None:
            self._take_ahead(now, ahead)
            return self._view('detected', now, bars=bars)
        if self.ahead:                          # switching turned off
            self._reset()
        held = 'detected' if self.detected else 'searching'
        if state[0] != 'found' or bars is None or w <= 0 or h <= 0:
            return self._view(held, now, bars=bars)              # searching: hold
        t, b, l, r = bars
        ct, cl, cb, cr = _ints(self._param('crop'), 4) or (0, 0, 0, 0)
        # The bar on the side shown less cropped is the one measured; the
        # picture is centred, so the other is the same.
        top = b if ct > cb else t
        side = r if cl > cr else l
        if (min(ct, cb) > 0 and top - min(ct, cb) < self.EDGE * h) or \
           (min(cl, cr) > 0 and side - min(cl, cr) < self.EDGE * w):
            self._reset()
            return self._view('cropped', now, bars=bars)
        if w - 2 * side <= 0 or h - 2 * top <= 0:
            return self._view(held, now, bars=bars)
        return self._take(now, (w - 2 * side) / (h - 2 * top), bars)


def _seq_after(a, b):
    """Frame count a later than b (32-bit counters that wrap)."""
    return 0 < ((a - b) & 0xffffffff) < 0x80000000


class Placement:
    """Which placement the frames get, told as it changes: a `placement`
    event (no settling: a masking controller needs it at once).

    tonemap.ko decides each switch of ratio while its first frame is still in
    the look-ahead (aspect_next) and names the frame shown (aspect_now). A
    frame's placement is its own ratio's when the Screen lists one for it
    (Screen.placed: the ratios handed to tonemap.ko), else the Screen's own
    (placed_ratio null). Each change is told twice:
      `coming`: decided, its first frame `frames` (`in_ms`) from being shown;
                not told when it is shown at once (no look-ahead)
      `shown`:  its first frame is being shown now
    So a controller moving a mask can start early for a picture that grows
    (coming) and wait for the frame itself for one that shrinks (shown).
    Switching off or no ratio decided: shown with ratio null."""
    POLL_S = 0.02
    UNSET = object()

    def __init__(self, screen, tonemap_params=TONEMAP_PARAMS):
        self.screen, self.params = screen, tonemap_params
        self.rate = None                        # the input's frame rate (in_ms)
        self.last_n = None                      # aspect_next's switch count last read
        self.coming_key = self.UNSET            # the placement last told coming
        self.shown_key = self.UNSET             # the placement last told shown
        self.last = None                        # the last `shown` told (GET /api/menu)

    def _param(self, name):
        return (read_text(os.path.join(self.params, name)) or '').strip()

    def _key(self, r100):
        """The placed ratio x100 a frame of this ratio gets (0: the Screen's own)."""
        return r100 if r100 and r100 in self.screen.placed else 0

    def _ev(self, phase, r100, key, frames=0):
        rate = self.rate
        return {'phase': phase, 'ratio': r100 / 100 if r100 else None,
                'placed_ratio': key / 100 if key else None, 'frames': frames,
                'in_ms': round(frames * 1000 / rate) if rate else None}

    def poll(self):
        """The events since the last poll (a list, often empty)."""
        hold = self._param('aspect_hold')
        if not hold.isdigit() or int(hold) == 0:
            self.last_n, self.coming_key = None, None
            if self.shown_key is not None:
                self.shown_key = None
                self.last = self._ev('shown', 0, 0)
                return [self.last]
            return []
        nx = _ints(self._param('aspect_next'), 5)
        now = _ints(self._param('aspect_now'), 3)
        if nx is None or now is None:
            return []
        n, first, r100, out, have_out = nx
        pending = bool(n) and bool(have_out) and _seq_after(first, out)
        evs = []
        shown = self._key(now[0])
        if shown != self.shown_key:
            self.shown_key = shown
            self.last = self._ev('shown', now[0], shown)
            evs.append(self.last)
            if not pending:
                self.coming_key = shown
        if n != self.last_n:
            self.last_n = n
            if pending:
                key = self._key(r100)
                if key != self.coming_key:
                    evs.append(self._ev('coming', r100, key, (first - out) & 0xffffffff))
                self.coming_key = key
        return evs


class Screen:
    """The Screen: while its mode is on, the placement that fits the picture
    to the screen, for the picture's aspect ratio: the one a controller set
    (PUT /api/screen {"picture_ratio": r}), else the one the box found from
    the black bars (Aspect, followed with follow_aspect), else the whole 16:9
    frame.

    A paired player that says it plays nothing (follow_source) shows its own
    menus: a 16:9 frame, whatever bars are found. It draws those menus inside
    the part of the frame this box shows (Visible), so the last film's ratio,
    kept, would have it draw the film's bars again, and they would keep the
    ratio.

    A detected ratio is kept while the bars cannot be seen for the Screen's
    own crop (Aspect's `cropped`: a standard Dolby Vision input, whose bars
    are measured on the shown picture) and dropped when the search starts
    again (another input or mode) or the input goes."""

    def __init__(self, store, geometry, run_dir=None):
        self.store, self.geometry = store, geometry
        self.placements_path = os.path.join(run_dir, 'placements') if run_dir else None
        self.client_ratio = None
        self.whole_frame = False               # a controller's menus: the whole frame, never cropped
        self.follow_wider = False              # a controller's ratio, frames found wider placed as theirs
        self.wider_shift = True                # ... with the Screen Shift (false: centred)
        self.detected_ratio = None
        self.menus = False                     # the paired player plays nothing: its own menus
        self.placed = frozenset()              # ratios x100 handed to tonemap.ko (Placement)
        self.lock = threading.Lock()
        # One refresh at a time (the kernel thread, a settings change, GET
        # /api/screen): an older state never lands after a newer one. Taken
        # with the store's lock held (on_change), never the other way round.
        self.refresh_lock = threading.Lock()

    def state(self):
        proc = self.store.processor()
        with self.lock:
            client, detected, whole = self.client_ratio, self.detected_ratio, self.whole_frame
            follow, wshift, menus = self.follow_wider, self.wider_shift, self.menus
        if whole:
            ratio, source = FRAME_RATIO, 'whole_frame'
        elif client is not None:
            ratio, source = client, 'controller'
        elif menus:
            ratio, source = FRAME_RATIO, 'player_menus'
        elif detected is not None:
            ratio, source = detected, 'detected'
        else:
            ratio, source = FRAME_RATIO, 'frame'
        mode = proc.get('screen_mode', 'off')
        return {'mode': mode, 'picture_ratio': round(ratio, 3), 'source': source, 'whole_frame': whole,
                'follow_wider': follow, 'wider_shift': wshift,
                'panel': proc.get('screen_panel', '16:9'),
                'screen_ratio': proc.get('screen_ratio'), 'narrower': proc.get('screen_narrower'),
                'balanced': proc.get('screen_balanced'),
                'shift': proc.get('screen_shift'), 'lens': proc.get('screen_lens'),
                'placement': screen_placement(mode, ratio, proc, whole=whole)}

    def refresh(self):
        with self.refresh_lock:
            st = self.state()
            self.geometry.set_auto(st['placement'], panel_ratio(self.store.processor()),
                                   bypass=self.store.bypass_set())
            self.publish_placements(st)
        return st

    def placements(self, st=None):
        """The placement of each standard ratio, for tonemap.ko's switching on
        the frame (vpin hands them on): while the mode is on, Aspect Ratio
        Switching is not off and no controller has set the ratio. With a
        controller's ratio and `follow_wider`, only the ratios wider than it:
        a frame found that wide is placed as its own ratio, every other frame
        as the controller's; `wider_shift` false centres those (no Screen
        Shift). (Until 2026-12-23 only the ratios wider than the screen too:
        on a 2.40 screen the 2.35 scenes of a 1.78 film stayed in the 16:9
        window, small, their bars not cropped.)
        Else none: every frame is laid out the one way (the
        geometry file). A frame of a ratio not listed keeps that one way."""
        st = st or self.state()
        proc = self.store.processor()
        if st['mode'] == 'off' or st['source'] in ('whole_frame', 'player_menus') or \
           proc.get('aspect_switch', 'normal') == 'off':
            return []
        if st['source'] == 'controller':
            if not st['follow_wider']:
                return []
            if screen_rect(st['mode'], proc) is None:
                return []
            floor = st['picture_ratio'] * 1.005
            wp = proc if st['wider_shift'] else dict(proc, screen_shift='off')
            return [(r, screen_placement(st['mode'], r, wp)) for r in KNOWN_RATIOS if r > floor]
        return [(r, screen_placement(st['mode'], r, proc)) for r in KNOWN_RATIOS]

    def publish_placements(self, st=None):
        pls = self.placements(st)
        self.placed = frozenset(round(r * 100) for r, _ in pls)
        if not self.placements_path:
            return
        # (no shift3d: none are handed on while frame packing goes out)
        text = ''.join('{} {}\n'.format(round(r * 100), placement_line(
            {k: v for k, v in pl.items() if k != 'shift3d'})) for r, pl in pls)
        try:
            if read_text(self.placements_path) == text:
                return
            write_atomic(self.placements_path, text)
        except OSError as e:
            print(f'vpapi: placements: {e}', flush=True)

    def follow_aspect(self, aspect):
        """The ratio found from the bars (GET /api/aspect's view)."""
        state = (aspect or {}).get('state')
        if state == 'detected':
            ratio = aspect.get('ratio')
        elif state == 'cropped':
            return
        else:
            ratio = None
        with self.lock:
            if ratio == self.detected_ratio:
                return
            self.detected_ratio = ratio
        self.refresh()

    def follow_source(self, playing):
        """Does the paired player at the input play a video (Followers'
        playing_of)? None: not known, as a source that is not paired. Whether
        that changed the Screen: after the menus, their ratio is not the
        film's, and the caller has the search start again."""
        with self.lock:
            if self.menus == (playing is False):
                return False
            self.menus = playing is False
            if not self.menus:
                self.detected_ratio = None
        self.refresh()
        return True

    def set_client(self, body):
        """PUT /api/screen: `picture_ratio` (the picture's ratio, null: none)
        and/or `whole_frame` (true: the whole 16:9 frame, never cropped,
        whatever the ratio and Narrower Pictures; for a controller's own
        menus) and/or `follow_wider` (true: with a picture_ratio, the frames
        the box finds wider than it placed as their own ratio;
        a film mixing ratios) and/or `wider_shift` (false: those frames
        centred rather than moved by the Screen Shift). A key not given is
        kept."""
        keys = {'picture_ratio', 'whole_frame', 'follow_wider', 'wider_shift'}
        if not isinstance(body, dict) or not (keys & set(body)):
            raise ValueError('{"picture_ratio": <ratio, 1.0-3.0> or null, "whole_frame": true/false, '
                             '"follow_wider": true/false, "wider_shift": true/false}')
        r = body.get('picture_ratio')
        if r is not None and (isinstance(r, bool) or not isinstance(r, (int, float)) or not 1.0 <= r <= 3.0):
            raise ValueError('picture_ratio: 1.0 to 3.0, or null for the whole frame')
        whole = body.get('whole_frame')
        if 'whole_frame' in body and not isinstance(whole, bool):
            raise ValueError('whole_frame: true or false')
        follow = body.get('follow_wider')
        if 'follow_wider' in body and not isinstance(follow, bool):
            raise ValueError('follow_wider: true or false')
        wshift = body.get('wider_shift')
        if 'wider_shift' in body and not isinstance(wshift, bool):
            raise ValueError('wider_shift: true or false')
        with self.lock:
            if 'picture_ratio' in body:
                self.client_ratio = None if r is None else float(r)
            if 'whole_frame' in body:
                self.whole_frame = whole
            if 'follow_wider' in body:
                self.follow_wider = follow
            if 'wider_shift' in body:
                self.wider_shift = wshift
        return self.view()

    def view(self):
        st = self.refresh()
        del st['placement']
        st['geometry'] = self.geometry.view()
        return st


# ---- what the source should know: where its frame lands, what to send -----------

def _clip(lo, hi, a, b):
    return max(lo, a), min(hi, b)


def visible_rect(pl, screen=None, frame_packing=False, output_wide=True):
    """The part of the incoming frame that lands on the screen, in shares of
    the frame: {'x', 'y', 'width', 'height'}; None when none of it does.

    `pl`: the placement in effect (crop, window, panel, shift3d). `screen`:
    the screen on the panel (x, y, w, h; screen_rect's), None: the whole
    panel. What the window puts past the screen's edges, or the panel's, is
    not seen. `output_wide` false: the output is the panel's middle 16:9 (a
    16:9 output on a 17:9 panel), and what goes past that is not sent.
    `frame_packing`: 3D out, each eye shown line for line and moved by
    `shift3d` only (as vpin does)."""
    sx, sy, sw, sh = screen or (0.0, 0.0, 1.0, 1.0)
    k = FRAME_RATIO / pl['panel'] if 'panel' in pl else 1.0
    ox0, ox1 = (0.0, 1.0) if output_wide or k >= 1 - 1e-6 else ((1 - k) / 2, (1 + k) / 2)
    X0, X1 = _clip(ox0, ox1, sx, sx + sw)
    Y0, Y1 = _clip(0.0, 1.0, sy, sy + sh)
    if frame_packing:
        s = pl.get('shift3d') or 0.0
        if abs(s) > 1 / 3:
            s = 0.0
        ex, ew = (1 - k) / 2, k             # the eye: the 16:9 frame centred on the panel
        u0, u1 = _clip(0.0, 1.0, (X0 - ex) / ew, (X1 - ex) / ew)
        v0, v1 = _clip(0.0, 1.0, Y0 - s, Y1 - s)
    else:
        ct, cl, cb, cr = pl['crop']
        x, y, w, h = pl['window']
        if w <= 0 or h <= 0:
            return None
        X0, X1 = _clip(X0, X1, x, x + w)
        Y0, Y1 = _clip(Y0, Y1, y, y + h)
        fw, fh = 1 - cl - cr, 1 - ct - cb
        u0, u1 = cl + (X0 - x) / w * fw, cl + (X1 - x) / w * fw
        v0, v1 = ct + (Y0 - y) / h * fh, ct + (Y1 - y) / h * fh
    if u1 - u0 <= 1e-6 or v1 - v0 <= 1e-6:
        return None
    return {'x': round(u0, 4), 'y': round(v0, 4), 'width': round(u1 - u0, 4), 'height': round(v1 - v0, 4)}


def picture_rect(visible, measured):
    """`visible` less the black bars the box measured (status `measured`):
    where the film's own picture is, in shares of the frame. None: no bars
    measured, or nothing left."""
    bars = (measured or {}).get('bars')
    if not visible or not bars:
        return None
    fw = measured['right'] + 1 + bars['right']
    fh = measured['bottom'] + 1 + bars['bottom']
    if fw <= 1 or fh <= 1:
        return None
    u0, u1 = _clip(visible['x'], visible['x'] + visible['width'], bars['left'] / fw, 1 - bars['right'] / fw)
    v0, v1 = _clip(visible['y'], visible['y'] + visible['height'], bars['top'] / fh, 1 - bars['bottom'] / fh)
    if u1 - u0 <= 1e-6 or v1 - v0 <= 1e-6:
        return None
    return {'x': round(u0, 4), 'y': round(v0, 4), 'width': round(u1 - u0, 4), 'height': round(v1 - v0, 4)}


class Visible:
    """Where the incoming frame lands (visible_rect), for a source that draws
    on its picture (subtitles, its own menus): GET /api/geometry `visible`,
    and a `visible` event when it changes.

    The placement is the one the frame shown has: its own ratio's while the
    box switches placements frame by frame (Placement's last `shown`), else
    the one in effect (Geometry)."""
    OUTPUT_S = 1.0                      # how often the output's mode is read
    UNSET = object()

    def __init__(self, store, geometry, screen, placement=None, output=output_signal, clock=time.monotonic):
        self.store, self.geometry, self.screen, self.placement = store, geometry, screen, placement
        self.output, self.clock = output, clock
        self.out, self.out_at = None, None
        self.last = self.UNSET

    def _output(self):
        now = self.clock()
        if self.out_at is None or now - self.out_at >= self.OUTPUT_S:
            try:
                o = self.output() or {}
            except Exception:
                o = {}
            self.out = (bool(o.get('frame_packing')), str(o.get('mode') or '').startswith('4096'))
            self.out_at = now
        return self.out

    def view(self):
        proc = self.store.processor()
        mode = proc.get('screen_mode', 'off')
        pl = self.geometry.effective()
        shown = (self.placement.last or {}).get('placed_ratio') if self.placement else None
        if shown:
            for r, p in self.screen.placements():
                if round(r * 100) == round(shown * 100):
                    pl = p
                    break
        sr = screen_rect(mode, proc)
        packing, wide = self._output()
        return visible_rect(pl, sr[0] if sr else None, frame_packing=packing, output_wide=wide)

    def poll(self):
        """The view when it is not the last one polled, else the UNSET mark."""
        v = self.view()
        if v == self.last:
            return self.UNSET
        self.last = v
        return v


SOURCE_HINTS_VERSION = 1


def source_hints(store, display_standard_dv=False):
    """What a source feeding this box should send (GET /api/source_hints), in
    words a player turns into its own settings. The box does the scaling, the
    tone mapping and the placement, so the source sends each film as it is.
    `display_standard_dv`: the display's own EDID offers standard Dolby Vision."""
    proc = store.processor()
    bypass = store.bypassed()
    if store.bypass_set():
        # the display's own EDID is offered: standard where the display takes
        # it (the picture is then its to map, and a player that sent standard
        # before Bypass came on goes on as it was), else what that EDID says
        dv = 'standard' if display_standard_dv else None
    elif proc.get('edid_mode', 'follow') not in EDID_ADDS or proc.get('edid_dv', 'standard') == 'edid':
        dv = None                           # the EDID is not ours to speak for
    else:
        dv = 'lldv' if proc.get('edid_dv') == 'lldv' else 'standard'
    return {'version': SOURCE_HINTS_VERSION,
            # every film at its own resolution and frame rate
            'scaling': 'none',
            # no SDR / HDR / Dolby Vision conversion and no tone mapping in the source
            'conversion': 'none',
            # the box places the picture: the source moves nothing
            'picture_shift': 'none',
            # the Dolby Vision to send: 'standard' (TV-led), 'lldv', or None (as the EDID says)
            'dolby_vision': dv,
            # standard Dolby Vision with the source's last stage converting nothing
            # (the box reads the metadata's matrices); not while the picture is passed on as it is
            'dolby_vision_direct': dv == 'standard' and not bypass,
            # ... and in the film's own colour format (Y Cb Cr for most titles, with
            # the film's own matrices and offsets in the metadata: the box reads them)
            'dolby_vision_film': dv == 'standard' and not bypass,
            # 3D as frame packing
            'stereo': 'frame_packing' if proc.get('stereo', 'auto') == 'auto' else '2d',
            'processing': 'bypass' if bypass else 'on'}


# ---- HTTP ------------------------------------------------------------------------

HOME_PORT_FILE = '/storage/.symphony/current/share/home_port'

class Handler(BaseHTTPRequestHandler):
    server_version = 'vpapi'
    protocol_version = 'HTTP/1.1'

    def log_message(self, fmt, *args):
        pass

    # helpers
    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def fail(self, code, msg):
        self.send_json({'error': msg}, code)

    def body(self):
        n = int(self.headers.get('Content-Length') or 0)
        if n > 1 << 20:
            raise ValueError('request too large')
        raw = self.rfile.read(n) if n else b''
        obj = json.loads(raw) if raw else {}
        if not isinstance(obj, dict):
            raise ValueError('a JSON object is needed')
        return obj

    def send_response(self, code, message=None):
        self.answered = True
        super().send_response(code, message)

    @property
    def store(self):
        return self.server.store

    def settings_view(self):
        d = self.store.data
        return {'processor': d['processor'], 'active_profile': d['active_profile'],
                'profiles': d['profiles'], 'can_undo': bool(self.store.undo),
                'store_id': d['store_id']}

    # routes
    def do_GET(self):
        path = self.path.split('?', 1)[0]
        if path == '/api/info':
            return self.send_json({'api_version': API_VERSION, 'version': self.server.version,
                                   'model': 'Fire TV Cube (3rd gen)'})
        if path == '/api/schema':
            return self.send_json({'api_version': API_VERSION, 'processor': PROCESSOR_SCHEMA,
                                   'profile': PROFILE_SCHEMA,
                                   'groups': ['DISPLAY', 'OUTPUT', 'PICTURE', 'CURVE SHAPE', 'DYNAMICS', 'MEASUREMENT'],
                                   'processor_groups': ['PROCESSING', 'AUDIO', 'INPUT', 'SCREEN', 'SCALING',
                                                        '3D', 'LIGHT']})
        if path == '/api/settings':
            return self.send_json(self.settings_view())
        if path == '/api/edid':
            return self.send_json(self.server.edid.view())
        if path == '/api/update':
            return self.send_json(self.update_view())
        if path == '/api/geometry':
            live = getattr(self.server, 'live', None)
            return self.send_json(live.geometry_view() if live and live.geometry else
                                  self.server.geometry.view())
        if path == '/api/source_hints':
            takes = getattr(getattr(self.server, 'edid', None), 'display_takes_standard_dv', None)
            return self.send_json(source_hints(self.server.store, bool(takes and takes())))
        if path == '/api/pattern':
            return self.send_json(self.server.pattern.view())
        if path == '/api/osd':
            return self.send_json(self.server.osd.view())
        if path == '/api/menu':
            return self.send_json(self.server.menus.view())
        if path == '/api/events':
            return self.menu_events()
        if path in ('/api/logs', '/api/support'):
            if path == '/api/logs':
                body, ctype = box_logs().encode(), 'text/plain; charset=utf-8'
                fname = 'symphonyvp-logs-' + time.strftime('%Y%m%d-%H%M%S') + '.txt'
            else:
                body, ctype = support_bundle(self.server.live, self.server.settings_path,
                                             self.server.run_dir, self.server.restarts), 'application/gzip'
                fname = 'symphonyvp-support-' + time.strftime('%Y%m%d-%H%M%S') + '.tar.gz'
            self.send_response(200)
            self.send_header('Content-Type', ctype)
            self.send_header('Content-Disposition', f'attachment; filename="{fname}"')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if path == '/api/restart':
            return self.send_json(self.server.restarts.view())
        if path == '/api/record':
            return self.send_json(self.server.recorder.view())
        if path == '/api/record/file':
            try:
                with open(self.server.recorder.out, 'rb') as f:
                    body = gzip.compress(f.read(), 6)
            except OSError:
                return self.fail(404, 'no recording yet')
            self.send_response(200)
            self.send_header('Content-Type', 'application/gzip')
            self.send_header('Content-Disposition', 'attachment; filename="symphonyvp-recording-'
                             + time.strftime('%Y%m%d-%H%M%S') + '.jsonl.gz"')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        if path == '/api/light':
            return self.send_json(self.light_view())
        if path == '/api/light/projector' and self.server.light.jvc:
            return self.send_json(self.server.light.jvc.view())
        if path == '/api/light/levels':
            return self.send_json(self.server.light.levels.view())
        if path == '/api/remote':
            return self.send_json(self.server.remotes.view())
        if path == '/api/screen':
            return self.send_json(self.server.screen.view())
        if path == '/api/tv':
            try:
                return self.send_json(self.server.tv.view())
            except tvpower.CecError as e:
                return self.fail(500, str(e))
        if path == '/api/aspect':
            return self.send_json(self.server.aspect.view())
        m = re.fullmatch(r'/api/edid/(advertised|display|custom|builtin)\.json', path)
        if m:
            data = self.server.edid.file(m.group(1))
            if not data:
                return self.fail(404, f'no {m.group(1)} EDID')
            try:
                return self.send_json(self.edit_view(data))
            except edidedit.EditError as e:
                return self.fail(400, str(e))
        m = re.fullmatch(r'/api/edid/(advertised|display|custom|builtin)\.bin', path)
        if m:
            data = self.server.edid.file(m.group(1))
            if not data:
                return self.fail(404, f'no {m.group(1)} EDID')
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Disposition', f'attachment; filename="edid-{m.group(1)}.bin"')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        if path == '/api/status':
            return self.send_json(self.server.live.status())
        if path == '/api/live':
            return self.live_stream()
        if path == '/api/export':
            body = json.dumps(self.store.data, indent=1).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Disposition', 'attachment; filename="symphonyvp-settings.json"')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            return self.wfile.write(body)
        return self.static(path)

    @staticmethod
    def edit_view(raw):
        """What the EDID editor shows for EDID bytes."""
        return edidedit.handle({'json': edidedit.to_json(raw), 'op': 'validate'})

    def raw_body(self, limit=4096):
        n = int(self.headers.get('Content-Length') or 0)
        if n > limit:
            raise ValueError(f'at most {limit} bytes')
        return self.rfile.read(n)

    def edid_post(self, path):
        """The EDID editor: decode a .bin, edit, encode to a .bin."""
        try:
            if path == '/api/edid/decode':
                return self.send_json(self.edit_view(self.raw_body()))
            if path == '/api/edid/edit':
                return self.send_json(edidedit.handle(self.body()))
            if path == '/api/edid/encode':
                raw = edidedit.encode(edidedit.parse(self.body().get('json')))
                self.send_response(200)
                self.send_header('Content-Type', 'application/octet-stream')
                self.send_header('Content-Disposition', 'attachment; filename="edid.bin"')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                return self.wfile.write(raw)
        except (edidedit.EditError, ValueError) as e:
            return self.fail(400, str(e))
        return self.fail(404, 'no such endpoint')

    def update_view(self):
        u = self.server.updater
        return dict(u.box.status(), progress=u.state, version=self.server.version)

    def do_POST(self):
        path = self.path.split('?', 1)[0]
        if path == '/api/update':
            return self.receive_update()
        if path in ('/api/edid/decode', '/api/edid/edit', '/api/edid/encode'):
            return self.edid_post(path)
        if path in ('/api/remote/scan', '/api/remote/pair'):
            try:
                rm = self.server.remotes
                body = self.body()
                return self.send_json(rm.scan(bool(body.get('replace'))) if path.endswith('scan')
                                      else rm.pair(body.get('mac')))
            except (ValueError, AttributeError) as e:
                return self.fail(400, str(e))
        if path == '/api/restart/dismiss':
            try:
                return self.send_json(self.server.restarts.dismiss(self.body().get('id')))
            except (ValueError, AttributeError, json.JSONDecodeError) as e:
                return self.fail(400, str(e))
        if path == '/api/hotplug':
            try:
                self.server.edid.hotplug()
            except OSError as e:
                return self.fail(500, f'The input could not be re-announced: {e}')
            return self.send_json({'hotplug': True})
        if path == '/api/tv':
            try:
                return self.send_json(self.server.tv.set(self.body()))
            except ValueError as e:
                return self.fail(400, str(e))
            except tvpower.CecError as e:
                return self.fail(500, str(e))
        if path == '/api/reboot':
            self.send_json({'rebooting': True}, 202)
            threading.Timer(1.0, lambda: subprocess.run(['systemctl', 'reboot'])).start()
            return
        if path.startswith('/api/menu/'):
            return self.menu_post(path)
        if path == '/api/source/follow':
            try:
                followers = self.server.live.followers
                r = followers.follow(self.body())
                # at once: a film that ended leaves its ratio before the menu is drawn to it
                self.server.live.follow_player(getattr(self.server, 'screen', None), input_signal())
                return self.send_json(r)
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self.fail(400, str(e))
        if path == '/api/osd/show':
            try:
                return self.send_json(self.server.osd.show(self.body()))
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self.fail(400, str(e))
        if path == '/api/factory-reset':
            self.server.store.factory_reset()
            self.server.osd.reset()
            self.server.geometry.set({'shift': 0, 'zoom': 1, 'crop': {e: 0 for e in CROP_EDGES}})
            self.server.edid.delete_custom()
            return self.send_json(self.settings_view())
        if path == '/api/light/projector/find' and self.server.light.jvc:
            try:
                return self.send_json(self.server.light.jvc.look_for(self.body()))
            except (ValueError, TypeError, RuntimeError, json.JSONDecodeError) as e:
                return self.fail(400, str(e))
        if path == '/api/record':
            try:
                return self.send_json(self.server.recorder.start(self.body()))
            except ValueError as e:
                return self.fail(400, str(e))
        if path == '/api/replay':
            try:
                data = self.raw_body(REPLAY_MAX_BYTES) or None
                return self.send_json(self.server.recorder.replay(data))
            except (ValueError, OSError) as e:
                return self.fail(400, str(e))
        if path == '/api/compare':
            try:
                return self.send_json(self.server.store.compare(self.body()))
            except ValueError as e:
                return self.fail(400, str(e))
        if path == '/api/lowlatency':
            try:
                return self.send_json(self.server.store.low_latency(self.body()))
            except ValueError as e:
                return self.fail(400, str(e))
        if path == '/api/update/goback':
            try:
                self.server.updater.go_back()
            except vpupdate.UpdateError as e:
                return self.fail(409, str(e))
            return self.send_json(self.update_view(), 202)
        return self.mutate('POST')

    def receive_update(self):
        """POST /api/update: the update file as the body. Stored, then checked
        and installed in the background (GET /api/update has the progress); the
        box then restarts into it."""
        u = self.server.updater
        n = int(self.headers.get('Content-Length') or 0)
        if n <= 0:
            return self.fail(400, 'send the update file as the request body')
        # An upload that stops arriving ends here (and gives the lock back), not never.
        self.connection.settimeout(float(os.environ.get('VPAPI_UPLOAD_TIMEOUT', 60)))
        try:
            return self._receive_update(u, n)
        finally:
            self.connection.settimeout(None)

    def _receive_update(self, u, n):
        try:
            u.begin(n)                            # the lock and the space: nothing read yet
        except vpupdate.UpdateError as e:
            # Read the upload and drop it, so the client is still there to hear why
            # (a browser that is cut off mid-upload reports a network error instead).
            left = n
            while left > 0:
                try:
                    b = self.rfile.read(min(1 << 20, left))
                except OSError:
                    break
                if not b:
                    break
                left -= len(b)
            self.close_connection = True
            return self.fail(409 if 'in progress' in str(e) else 400, str(e))
        try:
            path = u.receive(self.rfile, n, begun=True)
        except (vpupdate.UpdateError, OSError) as e:      # the upload stopped, or stalled (the socket's timeout)
            self.close_connection = True
            return self.fail(400, str(e))
        def run():
            try:
                u.install(path)
            except Exception as e:
                print(f'vpapi: update failed: {e}', flush=True)
        try:
            threading.Thread(target=run, daemon=True, name='update').start()
        except RuntimeError as e:                 # no thread: install() will never release the lock
            u.abandon(str(e))
            return self.fail(500, str(e))
        return self.send_json(self.update_view(), 202)

    def do_PATCH(self):
        return self.mutate('PATCH')

    def do_DELETE(self):
        m = re.fullmatch(r'/api/menu/pages/([^/]+)(?:/([^/]+))?', self.path.split('?', 1)[0])
        if m:
            try:
                return self.send_json(self.server.menus.delete(m.group(1), m.group(2)))
            except KeyError:
                return self.fail(404, 'no such page')
        if self.path.split('?', 1)[0] == '/api/osd/show':
            return self.send_json(self.server.osd.clear())
        m = re.fullmatch(r'/api/osd/areas/([^/]+)', self.path.split('?', 1)[0])
        if m:
            try:
                return self.send_json(self.server.osd.delete_area(m.group(1)))
            except KeyError:
                return self.fail(404, 'no such area')
        if self.path.split('?', 1)[0] == '/api/pattern':
            out = self.server.pattern.clear()
            with self.store.lock:
                self.store.write_kernel()        # an SDR input as SDR Input says again
            if getattr(self.server, 'menus', None):
                self.server.menus.follow_pattern(None)      # at once: a controller's keys are no longer its
            return self.send_json(out)
        if self.path.split('?', 1)[0] == '/api/record':
            return self.send_json(self.server.recorder.stop())
        m = re.fullmatch(r'/api/remote/([0-9A-Fa-f:]{17})', self.path.split('?', 1)[0])
        if m:
            return self.send_json(self.server.remotes.forget(m.group(1).upper()))
        if self.path.split('?', 1)[0] == '/api/edid/custom':
            self.server.edid.delete_custom()
            return self.send_json(self.server.edid.view())
        return self.mutate('DELETE')

    def do_PUT(self):
        m = re.fullmatch(r'/api/menu/pages/([^/]+)/([^/]+)', self.path.split('?', 1)[0])
        if m:
            try:
                return self.send_json(self.server.menus.put_page(m.group(1), m.group(2), self.body()))
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self.fail(400, str(e))
        m = re.fullmatch(r'/api/osd/areas/([^/]+)', self.path.split('?', 1)[0])
        if m:
            try:
                return self.send_json(self.server.osd.set_area(m.group(1), self.body()))
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self.fail(400, str(e))
        if self.path.split('?', 1)[0] == '/api/pattern':
            try:
                out = self.server.pattern.set(self.body())
                with self.store.lock:
                    self.store.write_kernel()    # an SDR input in the output's format (write_kernel)
                if getattr(self.server, 'menus', None):
                    self.server.menus.follow_pattern(out.get('kind'))   # at once, before the menu closes over it
                if out.get('kind') == 'light_levels':
                    self.server.light.levels.begin(
                        2.2 if self.store.active().get('display_gamma') == '2.2' else 2.4,
                        self.store.light_delay(), self.store.data['processor'].get('light_ramp', 100))
                return self.send_json(out)
            except ValueError as e:
                return self.fail(400, str(e))
        if self.path.split('?', 1)[0] == '/api/geometry':
            try:
                return self.send_json(self.server.geometry.set(self.body()))
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self.fail(400, str(e))
        if self.path.split('?', 1)[0] == '/api/screen':
            try:
                return self.send_json(self.server.screen.set_client(self.body()))
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self.fail(400, str(e))
        if self.path.split('?', 1)[0] == '/api/light/table':
            try:
                self.server.light.levels.set_table(self.body())
                return self.send_json(self.light_view())
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self.fail(400, str(e))
        if self.path.split('?', 1)[0] == '/api/light/projector' and self.server.light.jvc:
            try:
                self.server.light.jvc.configure(self.body())
                return self.send_json(self.server.light.jvc.view())
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self.fail(400, str(e))
        if self.path.split('?', 1)[0] == '/api/light':
            try:
                if self.server.light.jvc and self.server.light.jvc.active():    # the box drives the projector itself
                    return self.send_json(self.light_view())
                self.server.light.set_applied(self.body(), self.store.light_delay())
                self.server.light.other_at = self.server.light.clock()
                return self.send_json(self.light_view())
            except (ValueError, TypeError, json.JSONDecodeError) as e:
                return self.fail(400, str(e))
        return self.put_edid()

    def menu_events(self):
        q = urllib.parse.parse_qs(self.path.split('?', 1)[1] if '?' in self.path else '')
        try:
            since = int(q.get('since', ['0'])[0])
            timeout = max(0.0, min(60.0, float(q.get('timeout', ['0'])[0])))
        except ValueError:
            return self.fail(400, 'since: a seq; timeout: seconds, up to 60')
        return self.send_json(self.server.menus.events_since(since, q.get('boot_id', [None])[0], timeout))

    def menu_post(self, path):
        menus = self.server.menus
        try:
            body = self.body()
            if path == '/api/menu/report':
                # vposd, on this box: nobody else speaks for the menu
                if self.client_address[0] not in ('127.0.0.1', '::1', '::ffff:127.0.0.1'):
                    return self.fail(403, 'only the box itself reports what its menu does')
                return self.send_json(menus.report(body))
            m = re.fullmatch(r'/api/menu/lease/([^/]+)', path)
            if m:
                return self.send_json(menus.lease(m.group(1), body))
            if path == '/api/menu/key':
                return self.send_json(menus.key(body))
            if path == '/api/menu/open':
                return self.send_json(menus.open(body))
            if path == '/api/menu/close':
                return self.send_json(menus.close())
        except KeyError as e:
            return self.fail(404, str(e.args[0]) if e.args else 'not found')
        except MenuClosed as e:
            return self.fail(409, str(e))
        except MenuUnavailable as e:
            return self.fail(503, str(e))
        except (ValueError, TypeError, json.JSONDecodeError) as e:
            return self.fail(400, str(e))
        return self.fail(404, 'not found')

    def light_view(self):
        return self.server.light.view(self.store.data['processor'].get('light_mode', 'off'))

    def put_edid(self):
        """PUT /api/edid/custom: the EDID itself as the body (1-4 blocks of 128 bytes),
        or application/json {"json": <the editor's EDID JSON>}."""
        if self.path.split('?', 1)[0] != '/api/edid/custom':
            return self.fail(404, 'no such endpoint')
        n = int(self.headers.get('Content-Length') or 0)
        if n > 1 << 20:
            return self.fail(400, 'too large')
        body = self.rfile.read(n)
        try:
            if (self.headers.get('Content-Type') or '').startswith('application/json'):
                obj = json.loads(body or b'{}')
                if not isinstance(obj, dict):
                    raise ValueError('a JSON object is needed')
                body = edidedit.encode(edidedit.parse(obj.get('json')))
            self.server.edid.set_custom(body)
        except (edidlib.EdidError, edidedit.EditError, ValueError) as e:
            return self.fail(400, str(e))
        return self.send_json(self.server.edid.view())

    def mutate(self, method):
        path = self.path.split('?', 1)[0]
        try:
            b = self.body()
            m = re.fullmatch(r'/api/profiles/([A-Za-z0-9_-]+)', path)
            if method == 'PATCH' and path == '/api/processor':
                def f(d):
                    for k, v in b.items():
                        if k not in PROC_BY_KEY:
                            raise ValueError(f'unknown setting {k}')
                        d['processor'][k] = check_value(PROC_BY_KEY[k], v)
                self.store.change(f)
            elif method == 'PATCH' and m:
                pid = m.group(1)
                def f(d):
                    p = next((p for p in d['profiles'] if p['id'] == pid), None)
                    if not p:
                        raise LookupError('no such profile')
                    for k, v in b.items():
                        if k == 'name':
                            if not isinstance(v, str) or not v.strip() or len(v) > PROFILE_NAME_MAX:
                                raise ValueError(f'name: 1-{PROFILE_NAME_MAX} characters')
                            p['name'] = v.strip()
                        elif k in SCHEMA_BY_KEY:
                            p[k] = check_value(SCHEMA_BY_KEY[k], v)
                        else:
                            raise ValueError(f'unknown setting {k}')
                self.store.change(f)
            elif method == 'POST' and path == '/api/profiles':
                def f(d):
                    src = None
                    if b.get('copy_from') is not None:
                        src = next((p for p in d['profiles'] if p['id'] == b['copy_from']), None)
                        if src is None:
                            raise LookupError('no such profile')
                    q = dict(src) if src else dict(name='Profile', **profile_defaults())
                    q['id'] = uuid.uuid4().hex[:8]
                    name = b.get('name', (src['name'] + ' copy')[:PROFILE_NAME_MAX] if src else 'Profile')
                    if not isinstance(name, str) or not name.strip() or len(name) > PROFILE_NAME_MAX:
                        raise ValueError(f'name: 1-{PROFILE_NAME_MAX} characters')
                    q['name'] = name.strip()
                    d['profiles'].append(q)
                    return q['id']
                pid = self.store.change(f)
                return self.send_json(dict(self.settings_view(), created=pid), 201)
            elif method == 'DELETE' and m:
                pid = m.group(1)
                def f(d):
                    if not any(p['id'] == pid for p in d['profiles']):
                        raise LookupError('no such profile')
                    if len(d['profiles']) == 1:
                        raise ValueError('the last profile cannot be deleted')
                    d['profiles'] = [p for p in d['profiles'] if p['id'] != pid]
                    if d['active_profile'] == pid:
                        d['active_profile'] = d['profiles'][0]['id']
                self.store.change(f)
            elif method == 'POST' and path == '/api/active':
                def f(d):
                    if not any(p['id'] == b.get('id') for p in d['profiles']):
                        raise LookupError('no such profile')
                    d['active_profile'] = b['id']
                self.store.change(f)
            elif method == 'POST' and path == '/api/profiles/order':
                def f(d):
                    ids = b.get('ids')
                    if sorted(ids or []) != sorted(p['id'] for p in d['profiles']):
                        raise ValueError('ids must list every profile once')
                    by = {p['id']: p for p in d['profiles']}
                    d['profiles'] = [by[i] for i in ids]
                self.store.change(f)
            elif method == 'POST' and path == '/api/undo':
                self.store.undo_last()
            elif method == 'POST' and path == '/api/import':
                new = self.store._valid(b)
                def f(d):
                    keep = d['store_id']          # an import changes the settings, not the store
                    d.clear()
                    d.update(new, store_id=keep)
                self.store.change(f)
            else:
                return self.fail(404, 'no such endpoint')
        except LookupError as e:
            return self.fail(404, str(e))
        except (ValueError, TypeError, json.JSONDecodeError) as e:
            return self.fail(400, str(e))
        return self.send_json(self.settings_view())

    def live_stream(self):
        """Server-Sent Events: the status, 4 times a second, until the client goes."""
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        try:
            while True:
                data = json.dumps(self.server.live.status())
                self.wfile.write(f'data: {data}\n\n'.encode())
                self.wfile.flush()
                time.sleep(0.25)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    TYPES = {'.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
             '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml', '.json': 'application/json',
             '.png': 'image/png', '.ico': 'image/x-icon'}

    def extension_home(self):
        """Where `/` goes instead of this UI: an extension layer (image/build
        --symphony-tar) with a main page of its own puts that page's port in
        HOME_PORT_FILE. None without one, and while nothing answers there: this
        UI is then at `/` as ever. It is always at /index.html too."""
        try:
            port = int(read_text(getattr(self.server, 'home_port_file', None) or '') or '')
            host = re.fullmatch(r'(\[[0-9A-Fa-f:.%]+\]|[\w.-]+)(:\d+)?', self.headers.get('Host') or '')[1]
            socket.create_connection(('127.0.0.1', port), 0.5).close()
        except (ValueError, TypeError, OverflowError, OSError):
            return None
        return f'http://{host}:{port}/'

    def static(self, path):
        home = self.extension_home() if path in ('/', '') else None
        if home:
            self.send_response(302)
            self.send_header('Location', home)
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        web = self.server.web_dir
        rel = 'index.html' if path in ('/', '') else path.lstrip('/')
        full = os.path.realpath(os.path.join(web, rel))
        if not full.startswith(os.path.realpath(web) + os.sep) or not os.path.isfile(full):
            return self.fail(404, 'not found')
        with open(full, 'rb') as f:
            body = f.read()
        self.send_response(200)
        self.send_header('Content-Type', self.TYPES.get(os.path.splitext(full)[1], 'application/octet-stream'))
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class BodyReader:
    """The request's stream, counting what a handler reads of the body."""

    def __init__(self, stream):
        self.stream, self.taken = stream, 0

    def read(self, n=-1):
        b = self.stream.read(n)
        self.taken += len(b)
        return b


DRAIN_MAX = 1 << 20          # a body left unread is read and dropped up to this; a longer one ends the connection


def _guard(fn):
    """A handler that fails still answers: 500 with the reason (and the
    traceback in the log), unless the answer had begun. A request body the
    handler did not read (an endpoint that takes none, an unknown path, a
    refusal before the read) is read and dropped, so it is not taken for the
    start of the next request on a kept connection."""
    def run(self):
        self.answered = False
        stream = self.rfile
        self.rfile = body = BodyReader(stream)
        try:
            return fn(self)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True
        except Exception as e:
            print(f'vpapi: {self.command} {self.path}: {e!r}\n{traceback.format_exc()}', flush=True)
            self.close_connection = True
            if not self.answered:
                self.fail(500, f'internal error: {e!r}')
        finally:
            self.rfile = stream
            if not self.close_connection:
                try:
                    left = int(self.headers.get('Content-Length') or 0) - body.taken
                except ValueError:
                    left = -1
                if 0 < left <= DRAIN_MAX:
                    try:
                        left -= len(stream.read(left))
                    except OSError:
                        pass
                if left:
                    self.close_connection = True
    return run


for _m in ('do_GET', 'do_POST', 'do_PUT', 'do_PATCH', 'do_DELETE'):
    setattr(Handler, _m, _guard(getattr(Handler, _m)))


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


class DualStackServer(Server):
    """IPv6 and IPv4 on one socket. avahi publishes the box's IPv6 address
    too and clients try it first: an IPv4-only server made every request by
    name (symphony-vp-0.local) wait 5 s for that attempt to time out."""
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--port', type=int, default=80)
    ap.add_argument('--settings', default='/storage/symphonyvp/settings.json')
    ap.add_argument('--run-dir', default='/run/symphonyvp')
    ap.add_argument('--web', default=os.path.join(here, 'web'))
    ap.add_argument('--home-port-file', default=HOME_PORT_FILE,
                    help="an extension layer's main page: the file with its port")
    ap.add_argument('--version-file', default=os.path.join(here, '..', 'VERSION'))
    ap.add_argument('--builtin-edid', default=os.path.join(here, '..', 'edid_builtin.bin'))
    ap.add_argument('--no-edid', action='store_true', help='leave the input EDID alone (not on a box)')
    ap.add_argument('--crash-dir', default=CRASH_DIR, help='where vplogs saves the restarts the box made by itself')
    a = ap.parse_args()
    version = (read_text(a.version_file) or 'unknown').strip()
    try:
        srv = DualStackServer(('::', a.port), Handler)
    except OSError as e:                     # no IPv6 on this host
        print(f'vpapi: IPv6 unavailable ({e}); IPv4 only', flush=True)
        srv = Server(('', a.port), Handler)
    srv.store = Store(a.settings, a.run_dir)
    srv.updater = vpupdate.Updater()
    srv.geometry = Geometry(os.path.dirname(a.settings), a.run_dir)
    srv.light = Light(a.run_dir)
    srv.light.delay = lambda: srv.store.light_delay()
    srv.light.on_device = srv.store.follow_light
    srv.light.rate = lambda: srv.store.rate and round(srv.store.rate)
    srv.light.jvc = jvclight.JvcLight(
        srv.light, lambda: (srv.store.data['processor'].get('light_mode', 'off'),
                            srv.store.light_delay()),
        os.path.join(os.path.dirname(a.settings), 'light_projector.json'))
    threading.Thread(target=srv.light.jvc.run, daemon=True, name='light-jvc').start()
    srv.screen = Screen(srv.store, srv.geometry, a.run_dir)
    srv.screen.refresh()
    srv.aspect = Aspect()
    srv.aspect.off = srv.store.bypass_set
    srv.placement = Placement(srv.screen)

    def keep_kernel():
        # Restarting tonemap.ko (or the kernel's own resets) puts its
        # parameters back to defaults: write the settings again whenever they
        # differ (write_kernel only writes what differs).
        n = 0
        last_out = None
        while True:
            time.sleep(1)
            n += 1
            try:
                sig = input_signal()
                srv.store.follow_rate(sig.get('rate'))   # look-ahead in time
                srv.placement.rate = sig.get('rate') if sig.get('present') else None
                # the picture's delay, measured while frames go through the hold
                m = re.search(r'\bout (\d+)', read_text(os.path.join(TONEMAP_PARAMS, 'hold_state')) or '')
                out = m and m.group(1)
                taken = (read_text(os.path.join(TONEMAP_PARAMS, 'taken_us')) or '').strip()
                flowing = bool(sig.get('present') and out and out != last_out and taken.isdigit())
                last_out = out
                srv.store.follow_picture(int(taken) if flowing else None)
                srv.store.follow_buffers(read_text(os.path.join(a.run_dir, 'vdin_buffers')))
                if getattr(srv, 'edid', None):
                    srv.store.follow_display(srv.edid.display_latency_ms())
                srv.store.follow_lldv(sig.get('lldv'))
                srv.store.follow_sdr(sig)
                srv.store.follow_present(bool(sig.get('present')))
                srv.store.follow_direct(sig)
                with srv.store.lock:
                    srv.store.follow_scaler()
                if getattr(srv, 'menus', None) and sig.get('present') and sig.get('rate'):
                    rate = sig['rate']
                    la = srv.store.lookahead_frames(rate)
                    proc = srv.store.data['processor']
                    srv.menus.follow_delay(srv.store.picture_delay_ms(rate),
                                           round(la * 1000 / rate) if la else 0, la, round(rate, 3),
                                           proc.get('audio', 'on'), proc.get('audio_offset', 0))
                if getattr(srv, 'menus', None):
                    srv.menus.follow_output(output_signal(),
                                            srv.store.active().get('output_mode', 'sdr2020'),
                                            sig)
                srv.live.follow_player(srv.screen, sig)
                aspect = srv.aspect.update()
                srv.screen.follow_aspect(aspect)
                if getattr(srv, 'menus', None):
                    srv.menus.follow_aspect(aspect)
                    srv.menus.follow_pattern(srv.pattern.view().get('kind') if hasattr(srv, 'pattern') else None)
                if n % 5 == 0:
                    with srv.store.lock:
                        srv.store.write_kernel()
            except Exception as e:          # keep going whatever happens
                print(f'vpapi: kernel settings: {e!r}', flush=True)
    threading.Thread(target=keep_kernel, daemon=True, name='kernel').start()
    srv.edid = InputEdid(srv.store, os.path.dirname(a.settings), a.builtin_edid,
                         **({'loader': lambda e: None, 'read_display': lambda: None,
                            'reannouncer': lambda: None} if a.no_edid else {}))
    srv.store.on_change = lambda: (srv.edid.refresh(), srv.screen.refresh() if hasattr(srv, 'screen') else None)
    threading.Thread(target=srv.edid.run, daemon=True, name='edid').start()
    srv.live = Live(a.run_dir, version)
    srv.live.edid = srv.edid
    srv.live.geometry = srv.geometry
    srv.live.aspect = srv.aspect
    srv.live.store = srv.store
    srv.visible = Visible(srv.store, srv.geometry, srv.screen, srv.placement)
    srv.live.visible = srv.visible
    srv.live.followers = Followers()
    srv.restarts = Restarts(a.crash_dir)
    srv.live.restarts = srv.restarts
    srv.remotes = remote.Remotes()
    srv.cec_delay = avrdelay.CecDelay(
        lambda: srv.store.avr_delay() == 'cec',
        lambda: srv.store.picture_delay_ms() + srv.edid.display_latency_ms(),
        srv.edid.display_seen)
    srv.live.cec_delay = srv.cec_delay
    threading.Thread(target=srv.cec_delay.run, daemon=True, name='cec-delay').start()
    srv.tv = tvpower.TvPower(adapter=srv.cec_delay.released)
    srv.pattern = Pattern(a.run_dir)
    srv.store.pattern_showing = lambda: srv.pattern.view().get('kind') is not None
    srv.osd = Osd(os.path.dirname(a.settings), a.run_dir)
    srv.menus = Menus(a.run_dir)

    def watch_placement():
        failed = False
        while True:
            time.sleep(Placement.POLL_S)
            try:
                evs = srv.placement.poll()
                if evs:
                    srv.menus.follow_placement(evs)
                rect = srv.visible.poll()
                if rect is not srv.visible.UNSET:
                    srv.menus.follow_visible(rect)
                failed = False
            except Exception as e:          # keep going whatever happens
                if not failed:
                    print(f'vpapi: placement: {e!r}', flush=True)
                failed = True
    threading.Thread(target=watch_placement, daemon=True, name='placement').start()
    threading.Thread(target=srv.menus.run, daemon=True, name='menus').start()
    srv.recorder = Recorder(a.run_dir)
    srv.settings_path, srv.run_dir = a.settings, a.run_dir
    srv.web_dir, srv.home_port_file = a.web, a.home_port_file
    srv.version = version
    print(f'vpapi: {version}, port {a.port}, settings {a.settings}, profile '
          f"{srv.store.active()['name']!r}", flush=True)
    srv.serve_forever()


if __name__ == '__main__':
    sys.exit(main())
