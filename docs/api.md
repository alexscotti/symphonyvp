# SymphonyVP API (version 1)

HTTP on port 80 of the box, JSON in and out. The web UI uses exactly this
API: nothing it does is private. No password (a LAN product; optional
password is planned).

Errors answer `{"error": "<why>"}` with 400 (bad value: the change is not
made, or the body is not a JSON object), 404 (no such profile, area, menu
page or endpoint), 409 (an update already in progress, nothing to go back
to, or a key for a closed menu), 503 (the on-screen menu is not running) or
500 (the box failed to handle the request; the reason is in the answer and
the log).

## Finding the box

The box is `http://symphony-vp-0.local/` (its mDNS name), and it advertises
the DNS-SD service `_symphonyvp._tcp` on port 80 with the TXT records
`api=1` (this API's version) and `model=Fire TV Cube (3rd gen)`. A
controller can browse for that service instead of using the name.

## Reading

| | |
|---|---|
| `GET /api/info` | `api_version`, `version` (firmware), `model` |
| `GET /api/schema` | every setting a UI may show: `processor` and `profile` lists, `groups` (order). Each entry: `key`, `label`, `group`, `type` (`number`, `choice`, `text`), `default`, and `min`/`max`/`step` (+ `stops` for button UIs) or `choices` (`[value, label]`), optional `unit`, `help`, `when` (`{key: value}`: shown only then) |
| `GET /api/light` | Light Modulation (see LIGHT below): `mode` (`on`/`off`), `wanted` (the share of full light the box wants, 0 to 1), `wanted_age_s`, `applied` (the share last reported, or null when no report came in the last 5 s), `delay_ms` (Light Delay at the frame rate now), `lead_ms` (announce a command at least this long before it goes out), `device` (`iris`, `laser`, or null: what the controller last said it drives), `due_ms` (the level wanted is for a cut: its command should go out in this many ms, announced at once; null when it is for none), `flips` (the colour changes of the last `light_timing` test: `[1 to low light or 0 to full, when (s, the box's clock), Light Delay then]`), `timing` (null, or while the `light_timing` pattern shows: `every_s`, `low`, `left_s`, and `report_ms`, how long after the projector took the last change its report arrived; `mode` then reads `on` whatever the setting, and `wanted` goes between 1 and `low`), `applied_age_s` |
| `GET /api/settings` | `processor`, `profiles` (each: `id`, `name` + every profile key), `active_profile`, `can_undo` |
| `GET /api/status` | `api_version`, `version`, `processing`, `setting` and `compare_s` (see PROCESSING below), `lookahead` (`frames`, `ms`: 0 during a `POST /api/lowlatency`; `sdr_low_latency`: true while the `sdr_low_latency` setting holds nothing for an SDR input), `low_latency_s` (seconds of it left, 0: none), `geometry` (as `GET /api/geometry`), `input` (`present`, `source` (what the source says it is, or null: see [For a player](#for-a-player-feeding-the-box)), `width`, `height`, `rate`, `colour_format`, `depth` (bits a component on the link: 12 for YUV422, which HDMI always carries at 12; a progressive 2D YUV422 picture keeps all 12 into the processing, unless it is above 1920x1080 with a width that is not a multiple of 6 (4096 wide); that and any other format 10), `eotf` PQ/HLG/SDR (PQ for Dolby Vision of either kind, which carries no HDR infoframe), `dolby_vision`, `lldv` (Dolby Vision low latency: PQ video the source mapped to the target in the EDID's Dolby Vision block, `lldv_target_nits`), `dolby_vision_picture` (only for a Dolby Vision input that is not low latency, once known: `ok` when the metadata inside its picture is read whole, `damaged` when the source still sends the picture through a conversion after the input was re-announced, `no_metadata` when frames with metadata came and have stopped: none for 2 seconds now, the last read still in use), `hdr10plus` (the source signals HDR10+: an HDR10 picture with each scene's own figures beside it, which the tone mapping uses), `hdr10plus_figures` (with `hdr10plus`, once known: `ok` while frames arrive with figures the box takes, `unusable` while every packet fails its checksum, as a Dune Real Vision 4K's do; the picture is then mapped as HDR10), `frame_packed` (frame packed 3D: 1080p, 720p, 576p or 480p with both eyes and the space between them), `three_d` (3D of any kind the source names, side by side and top and bottom too; null: not known), `colorimetry` (the colours the source names: `none` (not said), `bt601`, `bt709`, `bt2020`, `xvycc601`, `xvycc709`, `sycc601`, `opycc601`, `oprgb` or `other`; null: not known), and when the source sends HDR static metadata `max_cll`, `max_fall`, `mastering_peak`, `mastering_black` (nits)), `output` (`mode`, `colour_format`, `depth`, `signal` as the transmitter reports its EOTF, `colorimetry`, `frame_packing`; sent as an `output` event when it changes), `aspect` (as `GET /api/aspect`), `source_direct` (null while the active profile's `source_direct` is `none` or the processing is bypassed; else what the picture on the input is sent as: `dolby_vision` (a standard Dolby Vision picture passed on as one), `hdr10plus` (an HDR10+ input, each frame's packet sent with it), `as_input` (HDR10 as HDR10, and with `all` anything else as it is), `processed` (a format the setting does not send on: it goes out as `output_mode` says), `none` (no picture)), `restart` (as in `GET /api/restart`: the box restarted itself and nobody has dismissed it yet; null otherwise), `engine_running`, and while it runs `engine`: `frame`, `fps` (frames shown a second) and `lost` (measurement records the engine missed because it was slow; the few frames a minute the black bar search measures through another window are neither), `scene_cuts`, `curve_applied` (share of frames that got the engine's curve; `lost`, `scene_cuts` and `curve_applied` are of the last 2 seconds or so, not totals), `frame_peak_nits`, `frame_avg_nits` (above black), `smoothed_peak_nits`, `source_peak_nits`, `picture_share` (non-black share), `curve`, `display_peak`, `display_black`, `display_gamma` (the gamma the display is set to: `2.2`, the default, `2.4` or `bt1886`, which uses `display_peak` and `display_black`; the output curve follows it from the next frame), `output_curve` (`normal`/`scaled`), `output_scale`, `gamut` (`bt2020`, `p3`, `bt709`: what the 3D table maps the colours into; `bt2020`: no table) and `gamut_map`, `dark_boost_ev` (the Dark Scene Boost on the frame now, stops), `curve_source` (`lookahead`: `lut_out`, `smoothed_peak_nits`, `source_peak_nits` and `dark_boost_ev` are those of the curve made ahead for the frame now; `reacting`: of the curve made as it is shown), `hist` (128 bins of max(R,G,B), PQ-uniform: bin i = PQ [i/128, (i+1)/128)), `lut_in_nits` and `lut_out` (the curve's 149 points: input nits, output as a share of display white) |
| | `measured`: the part of the frame the brightness is measured in (`left`, `right`, `top`, `bottom` in frame pixels, `width`, `height`) and the black `bars` found (`top`, `bottom`, `left`, `right`), when the processor reports them |
| `GET /api/live` | Server-Sent Events: the status, four times a second, while connected |
| `GET /api/export` | the whole settings file (a download) |
| `GET /api/edid` | the input EDID: `mode` (the `edid_mode` setting), `source` (`follow`, `follow_strict`, `builtin`, `custom`, or `source_direct` while the setting Source Direct on All has the display's own EDID offered: what is in use, which differs from `mode` when it falls back), `note` (why, if it does), `display_connected`, `no_ycbcr422_for_3d` (true while a frame packed 3D input that arrived as 4:2:2 has YCbCr 4:2:2 withdrawn from the input EDID, so the source sends 4:4:4), and a summary of each EDID: `advertised` (what the input presents now), `display` (the display's, the last one seen), `custom` (the uploaded one), `builtin`. A summary: `valid`, `manufacturer`, `name`, `blocks`, `modes` (`[{mode: "3840x2160p", rates: [24, 25, ...]}]`), `hdr` (`SDR`, `HDR10`, `HLG`, `Dolby Vision`, `HDR10+`), `bt2020`, `ycbcr`, `max_tmds_mhz`, `frl` |
| `GET /api/update` | the software: `version` (running), `running_slot`, `next_slot`, `slots` (`A`/`B`: `version`, `kernel`, `layers` (it can be gone back to), `running`, `next`), `trial` (a newly installed slot not yet confirmed), `last_result` (`result`: `installed`, `ok`, `failed`, `went_back`, `layers_restored`; `version`, `message`, `time`), `progress` (`phase`: `idle`, `receiving`, `checking`, `writing`, `rebooting`, `failed`; `message`, `received`/`total` bytes) |
| `GET /api/geometry` | the picture's placement in effect: `crop` (`top`/`left`/`bottom`/`right`: shares of the input left out), `window` (`x`, `y`, `width`, `height`: where the rest goes, as shares of the display panel (the output on a 16:9 Panel; with Panel 17:9, of the 4096 x 2160 panel, which a 16:9 output fills the middle 3840 columns of); it may reach past the screen), `stretch` (`linear` or `non-linear`), `shift` and `zoom` (the window's centre offset and height), `panel` (the panel's ratio, 1.778 or 1.896), `shift3d` (the Screen's: with frame packing out, the vertical shift in shares of an eye's height, the picture shown line for line), `source` (`manual` or `screen`), `manual` (the manual values), and `visible` and `picture` (see [For a player](#for-a-player-feeding-the-box)) |
| `GET /api/source_hints` | what a source feeding the box should send (see [For a player](#for-a-player-feeding-the-box)) |
| `GET /api/aspect` | the picture's aspect ratio as the box finds it from the black bars, for a controller to read, and the Screen's ratio when no controller has set one with `PUT /api/screen` (kept while `cropped`, dropped while `searching` or `unavailable`, and not used while a paired player says it plays nothing). The bars are found on the input, for any input (SDR, HDR, any format), whatever the box does with the picture (a frame packed 3D input's in its first eye, `frame` then the eye's size); for a standard (TV-led) Dolby Vision input they are the ones the tone mapping finds (or the picture names). `state`: `detected` (`ratio`: the standard film ratio the bars make, 1.33 to 2.76, taken once it has held 3 s; a reading that is no standard ratio, a black frame or a new search keeps it), `searching` (none taken yet for this input), `cropped` (standard Dolby Vision only: a crop on both sides of the picture hides how far it goes), `unavailable` (no input). The bars at the top and bottom need not be the same (a source that moves the picture down sends all the black on top); left and right bars count only when both are there. Each reading (one a second) that is within 1.2 % of a standard ratio is a vote, and the ratio is the one with 60 % of the last 10 s of votes (5 at least; a reading within 0.6 % of the ratio taken votes for it, so 2.39 and 2.40, a row apart, do not take turns): a subtitle in a bar or a dark scene reaching into the bars makes readings that match no standard ratio and are not counted, and a change of ratio (a film opening up) is taken in about 6 s. While none is taken yet, a top bar deeper than the bottom one (a subtitle in it) that has stood still for 12 readings is taken as both, for 2.00 and wider. `ratio` (null unless `detected`), `measured` (the ratio the bars make now, before it is matched to a standard one), `bars` (`top`, `bottom`, `left`, `right` in frame pixels, the last reading), `frame` (`width`, `height`), `source` (`input`, `tonemap`, or `lookahead`: the ratio is the one `aspect_switch` decided frame by frame, for the frame shown, taken at once with no vote), `since_s` (how long the ratio has been the one taken). Sent as an `aspect` event when `state` or `ratio` changes |
| `GET /api/screen` | the Screen: `mode`, `picture_ratio` and its `source` (`whole_frame`: a controller asked for the whole frame; `controller`; `detected`: none set, the one found from the black bars, as `GET /api/aspect`; `player_menus`: none set, and the paired player says it plays nothing, so its own menus are a 16:9 frame whatever bars they have; `frame`: neither, the whole 16:9 frame), `whole_frame`, `follow_wider`, `wider_shift`, `panel` (`16:9` or `17:9`), `screen_ratio`, `narrower`, `balanced`, `shift`, `lens`, and `geometry` (as `GET /api/geometry`) |
| `GET /api/edid/{advertised,display,custom,builtin}.json` | that EDID for the editor: `json` (edidjson's JSON, byte-exact both ways; `_derived` values are read-only), `features` (`hdr10`, `hlg`, `bt2020`, `hdr10plus`, `dolbyvision`, `threed`, and `cta`/`hdmi`: the blocks that carry them), `dv` (the Dolby Vision v2 block in people's units, or null), `bytes`, `summary` |
| `GET /api/edid/{advertised,display,custom,builtin}.bin` | that EDID, as raw bytes (404 when there is none) |

## Changing (every change applies to the picture at once and is saved)

| | |
|---|---|
| `GET /api/light/levels` | The test of the light at each of the device's positions (`PUT /api/pattern` `{"kind": "light_levels"}`): `state` (null, `lead`, `running`, `done`, `failed`), `error`, `positions`, `shares` (the controller's present ones), `marks` (`[patch: 1 blue, 0 amber or null none, when, position number, grey code, block: `s<n>` back and forth between position n and the next, `n<n>` the nudges at n]`), `nudge`, `ref` (the grey at full light), `gamma`, `parts`, `lead_s` |
| `PUT /api/light/table` | `{"shares": [1, ...]}`, one for each of the last test's positions, falling, and optionally `fast_limit`, the last position before a second, slower iris: offered to the controller as `GET /api/light` `table` (`id`, `positions`, `shares`, `taken`), which keeps it and answers `PUT /api/light` `{"table": id}` |
| `GET /api/light/projector` | The box's own light controller of a JVC, over RS-232C or the network (see LIGHT below): `kind` (`serial`, `network` or null), `port` (the adaptor, or the projector's address), `network` (as set), `has_password`, `mac` (the one chosen), `preset` (values measured on its model, or null: `name`, `config` for the PUT, `settings` for `PATCH /api/processor`), `state` (`none`: no USB to serial adaptor, and the network off; `silent`: no projector answers; `standby`; `ready`: over the network, not connected until the light is wanted; `driving`; `holding`), `model`, `class` (`iris` or `laser`), `calibrated`, `value` and `target` (device values), `applied`, `lowest`, `note`, `config` |
| `POST /api/light/projector/find` | `{}`: the JVC projectors on the box's network, or `{"address": one}`; `password` to try. Up to 20 s. `{"found": [{"address", "mac", "model", "name", "power", "class", "error"}]}` |
| `PUT /api/light/projector` | Any of `{"network": "off" (the default), "auto" (found on the LAN) or the projector's address, "mac": the one meant of several, found again by it ("": any), "password": its network password ("": none; never read back), "table": [[device value, share of full light], ...], "range": [lowest, highest device value], "class": "iris"\|"laser", and how the projector behaves: "min_interval_s": between two commands, "max_step": the most device values a command (0, the default: any), "unit_ms": how long it takes to acknowledge each and hears nothing meanwhile (an iris 250), "open_slack_ms": how much later the light moves when it leaves full light, "fast_limit": the last value before a second, slower iris, used past it only for a black picture, in commands of "deep_step" (3), "deep_open_ms": how much later the light is back from there}`. Kept on the box; a new `table` moves the one before to `table_before`. Answers as the GET |
| `PUT /api/light` | `{"applied": share}`, 0 < share <= 1: the share of full light the projector reached. Optional `age_ms`: how long ago the command for that level was sent to the projector, in ms (not when it acknowledged it: some acknowledge only seconds later, with the light long since moving); without it, the moment of the report counts. Below 0: the command goes out that much later. Optional `planned`: true with a level whose command has not gone out yet; when the same level is then reported without it, the `age_ms` of that report replaces the announced moment (a command that went out late). `GET /api/light` `lead_ms` says how long before a command goes out it should be reported; a Light Delay below 0 works only with a controller that does so. Optional `device`: `iris` or `laser`, what the controller drives, which decides when it moves (`light_speed`); not said, it is taken for an iris. Optional `ramp_ms`: how long the light takes to travel to that level, used in place of Light Ramp; and with it `path`: the shares it passes in equal times, the last one `applied`, for a light that moves in steps (the picture then steps with it, each step over Light Ramp at most). Light Delay runs from the send, so send it with a new level and report at once: a controller that polls, and says no age, times the picture unevenly. Report it after each change and at least every few seconds: after 5 s without a report the box makes the picture for full light again |
| `PATCH /api/profiles/{id}` | `{key: value, ...}`, any profile keys and `name`; all or nothing |
| `POST /api/profiles` | `{"copy_from": id?, "name": text?}`: a new profile (a copy, or defaults); answers 201 with `created`. 404 when `copy_from` names no profile, 400 for a blank name or one over 40 characters |
| `DELETE /api/profiles/{id}` | not the last one; deleting the active profile activates the first remaining |
| `POST /api/profiles/order` | `{"ids": [...]}`: every profile once |
| `POST /api/active` | `{"id": id}` |
| `PATCH /api/processor` | `{key: value}` of the processor settings (`edid_mode`) |
| `POST /api/undo` | undo the last change (up to 20; not kept across restarts) |
| `POST /api/import` | a file from `/api/export`: replaces everything (values outside the schema are repaired to defaults; a profile id that is not 1-32 letters, digits, `_` or `-`, or that repeats, gets a new one; a blank name becomes "Profile"; a file from before 2026-12-18 with `screen_mode` `stretch` or `panorama` gets the settings that place the picture the same today: `ratio` 1.78 with `screen_narrower` `stretch` or `panorama`; its `shift` mode reads as `off`). 400 for a file of another `schema_version` or shape |
| `PUT /api/edid/custom` | the body is an EDID (raw bytes, 1 to 4 blocks of 128 with valid checksums), or `application/json` `{"json": ...}` from the editor; stored, and used when `edid_mode` is `custom`. Answers the new `/api/edid` |
| `POST /api/update` | the body is a `.vpupdate` file (raw bytes). Answers 202 once received; it is then checked and installed in the background (`GET /api/update`), and the box restarts into it on trial. 400 when it cannot be received (no space) or stops arriving for 60 s (it is then abandoned), 409 when an update is already in progress or the version just installed is still on trial |
| `POST /api/update/goback` | start the other slot's version (202; the box restarts; a version that failed its trial before starts on trial again). 409 when the other slot is empty or predates per-slot software |
| `POST /api/edid/decode` | body: an EDID file (raw bytes); answers as `GET /api/edid/*.json` |
| `POST /api/edid/edit` | `{"json": ..., "op": "validate" \| "features" \| "dv", "set": {...}}`: `features` sets any of the feature flags (`{"hdr10": true}`), `dv` sets Dolby Vision v2 values (`max_cdm2`, `min_pq`, `backlt_cdm2`, `dm_version`, `interface`, `s444`, `yuv422`, `backlight_control`, `global_dimming`, `Rx`..`By`; snapped to what the block stores). Answers as `GET /api/edid/*.json`; 400 with the reason when the JSON does not make an EDID the input takes (at most 4 blocks) |
| `POST /api/edid/encode` | `{"json": ...}`: the EDID file (a download) |
| `PUT /api/geometry` | `{"shift": f, "zoom": z, "crop": {"top": t, "left": l, "bottom": b, "right": r}}` (any of them; crop edges not given are kept): the manual placement, for every source: moved down by that share of the output height (negative: up), shrunk about the centre (0.5-1), each edge of the input cropped (0-0.25); kept until changed, across restarts. While the Screen's mode is on, its placement applies instead (`source` in the answer). 400 outside those ranges |
| `PUT /api/screen` | `{"picture_ratio": r, "whole_frame": b, "follow_wider": f, "wider_shift": s}` (any of them; one not given is kept). `picture_ratio` (1.0-3.0): the aspect ratio of the picture now, for the Screen, from a controller that knows it (e.g. from a film database); `null`: none (the one found from the bars, else the whole frame). `whole_frame` `true`: the whole 16:9 frame, never cut off, pillarboxed into the screen at its full height whatever the ratio and Narrower Pictures say (a controller's own menus on screen); `false`: the ratio's placement again. `follow_wider` `true` (default `false`), for a film that mixes ratios (16:9 scenes in a scope film, say): with a `picture_ratio`, the frames the box finds wider than that ratio are placed as their own ratio, frame by frame as `aspect_switch` decides them (fitted to the screen as that ratio, with `screen_shift`), and every other frame as `picture_ratio`; the picture never gets narrower than the controller says. `wider_shift` `false` (default `true`): those wider frames are centred on the screen instead of moved by `screen_shift`. Not with `aspect_switch` `off`. Kept until changed (not across restarts) |
| `POST /api/compare` | `{"seconds": n}` (0-120, default 30): no tone mapping for n seconds, then back by itself (the processing setting is unchanged); `0` ends it at once. Answers `{"processing": "on"\|"bypass", "setting": ..., "compare_s": seconds left}` |
| `POST /api/lowlatency` | `{"seconds": n}` (0-600): no look-ahead for n seconds, then the Look-ahead setting again by itself; `0` ends it at once. With no look-ahead (this, a Look-ahead of 0, `sdr_low_latency` with an SDR input, or Processing Bypass) the picture leaves the box about 4 ms after it starts arriving (up to a frame more at first: the output's clock is brought to the input's by about 0.1 ms a second, so it can take a few minutes; and when their rates differ), the box's own measurements of the picture are two frames late, and the box no longer leaves out the frames around a break in the input's signal, which may show for a frame. For a controller showing an interactive picture (its own menus): it renews this while the picture is up, so a controller that goes away leaves the box as set. Not saved, no undo step; the setting is unchanged. Answers `low_latency_s` (seconds left) |
| `GET /api/remote` | Bluetooth remotes: `paired` (`mac`, `name`, `connected`), `found` (this scan's HID devices not yet paired: `mac`, `name`, `amazon`), `scanning_s` (at least 1 while a remote is being paired), `pairing` (a remote is being paired), `message` |
| `POST /api/remote/scan` | look for remotes for 60 s; an Amazon remote found is paired, trusted and connected by itself |
| `POST /api/remote/pair` | `{"mac": "AA:BB:..."}`: pair a device the scan found |
| `DELETE /api/remote/<mac>` | forget a paired remote |
| `GET /api/pattern` | the test pattern showing: `kind` (null: none), `level`, `size`, `left_s` |
| `PUT /api/pattern` | `{"kind": "light_timing", "every_s": 2-10 (3), "low": 10-90 (50)}`: the Light timing test (a patch that changes colour with the projector's light; see LIGHT below). Or `{"kind": "window"\|"field"\|"ramp"\|"bars", "level": 0-100, "size": 1-100}`: a test pattern over the picture, in the box's output signal, which for an SDR input is the profile's `output_mode` while a pattern shows, whatever `sdr_input` says, so the display is measured in the mode films use (not with `output_mode` `sdr709`, Processing Bypass or Source Direct All, which send the input as it is) (window: a centred patch of `size` % of the screen at `level` % on black; field: the whole screen at `level` %; ramp: 0-100 % in 21 steps; bars: 75 % colour bars). Ends after 15 min, or from the remote's Back key |
| `DELETE /api/pattern` | end the test pattern |
| `GET /api/osd` | on-screen messages: `areas`, `showing`, `anchors` (see [On-screen messages](#on-screen-messages)) |
| `POST /api/osd/show` | `{"area", "text", "seconds"}`: show text in an area (see [On-screen messages](#on-screen-messages)) |
| `DELETE /api/osd/show` | clear every area |
| `PUT /api/osd/areas/<name>` | define an area or change one (see [On-screen messages](#on-screen-messages)) |
| `DELETE /api/osd/areas/<name>` | remove an area (and what it shows); 404 when there is none |
| `GET /api/record` | the recorder: `recording`, `left_s`, `frames`, `bytes` |
| `POST /api/record` | `{"seconds": 1-300}` (default 60): record each frame's measurements (peak, average, smoothed peak, scene cut, histogram; `hp`: an HDR10+ input's figures for the frame's scene, as `struct vp_tm_hp` in `src/tonemap/tonemap_uapi.h` lists them) while HDR or LLDV plays, after a line of the settings in use |
| `DELETE /api/record` | stop recording |
| `GET /api/record/file` | the last recording, gzipped JSON lines (a download) |
| `POST /api/replay` | body: a recording (JSON lines, or gzipped), or empty for the last one: its frames through the engine with the active profile's settings now. Answers `frames`, `seconds`, `recorded_settings`, `current_settings`, `t`, `recorded` (`peak`, `smoothed`, `cuts`) and `replayed` (`smoothed`, `cuts`), thinned to about 1500 points |
| `GET /api/logs` | the box's services' log for this start (text, a download) |
| `GET /api/support` | a support bundle (.tar.gz): settings, status, logs, kernel messages, versions, the input signal, the input EDID, the previous boot's journal, every boot's reason (`boots.txt`) and the newest 5 restarts the box made by itself (`crash/<id>/`: the kernel's crash store, a panic's log in `dmesg-ramoops-*`, and the journal of the boot that ended) |
| `GET /api/restart` | the box restarting by itself (a watchdog reset or a kernel panic): `restart` (the newest one not dismissed, or null: `id`, `reason` (`watchdog_reboot`, `kernel_panic`, or another the bootloader reports), `time` (Unix time of the last log line before it, or null), `why`, `message` (text to show), `panic_log` (a panic's log was kept)), `saved` (how many are kept, at most 20), `email` (where users send a support bundle) |
| `POST /api/restart/dismiss` | `{"id"}`: the restart was dealt with; `restart` is null until the next one. Answers `GET /api/restart` |
| `POST /api/hotplug` | a hot-plug pulse on the input: it is re-announced with the EDID it already presents, so the source handshakes again (as after an unplug). For a controller that switched sources upstream, or a source that lost the picture. Answers `{"hotplug": true}`; 500 when the input could not be re-announced |
| `GET /api/tv` | the TV's power, asked over HDMI-CEC: `power` is `on`, `standby`, or a change under way in words (`in transition from standby to on`); null when no TV answers. Takes a second or two. 500 when the box's CEC cannot be used |
| `POST /api/tv` | `{"power": "on"\|"standby", "active_source": b}`: turn the TV on or put it in standby over HDMI-CEC, from the box's output. The box is a source of its own to the TV, so a controller asks here. With `on`, `active_source` (default `true`) also turns the TV to the input the box is on. Answers once sent (a few seconds): `power` as asked, and `acknowledged`, whether a TV took it; it says nothing of whether the TV has finished turning on (`GET /api/tv`), and is `false` while a receiver in between does not pass CEC on yet (starting up): ask again. 500 when the box's CEC cannot be used |
| `POST /api/reboot` | restart the box (202) |
| `POST /api/factory-reset` | every profile and processor setting to its default (a new store), the picture position, the uploaded EDID and the on-screen message areas removed; the network and the remote's pairing are kept. Answers the new `/api/settings` |
| `DELETE /api/edid/custom` | remove the uploaded EDID. Answers the new `/api/edid` |

Every change answers with the new `/api/settings`.

## Settings today

Profile: `display_peak` (20-4000 nits; below ~157 the output curve is
scaled so white still reaches the display peak; applied from the next frame), `display_black`,
`curve` (libplacebo's spline, BT.2390, BT.2446a, ST 2094-40, ST 2094-10, Reinhard,
Mobius, Hable, clip), `brightness` (EV before the curve), `knee` (scene adaptation:
low/medium/high), `contrast` (spline), `dark_boost` (off/low/medium/high:
scenes whose peak is below the display peak are brightened by a quarter, a
half or three quarters of the stops they sit below it, at most two counted),
`knee_position` (0.2-0.6), `knee_range` (narrow/normal/wide) and
`highlight_slope` (0.5-3, spline), `slope_offset` (0-1, spline), `bt2390_knee`
(0.5-2) and `mobius_knee` (0.1-0.9) (group CURVE SHAPE: libplacebo's
knee_default, knee_minimum / knee_maximum, slope_tuning, slope_offset,
knee_offset and linear_knee; each shown for its curves only), `shadow_lift`
(0-1 EV below 1 nit, none from 5), `shadow_depth` (0-100 %: how much of the curve's
lift toward the display's black is left out), `highlight_colour` (`hue`: tone mapped by
max(R,G,B); `luminance`; `balanced`: by luminance with the curve's peak half
way between the two), `peak_limit` (`off` / `maxcll` / `mastering`: caps the
measured peak), `lookahead_cut` (0.2-1: how much of a scene-change blend
starts a new scene for the look-ahead; 1 = full cuts only), `governor` (0-10: the most
the curve changes in a frame inside a shot, %; 0 = no limit), `meta_scene_detect` (`off`,
the default / `on`: cuts found in the picture as well while Dolby Vision or HDR10+ metadata
names the scenes), `mode` (dynamic / fixed source
peak), `fixed_source_peak`, `peak_percentile`, `smoothing` (frames),
`scene_cut` (off/low/medium/high), `measure` (group MEASUREMENT: `bars`,
the default, the picture without black bars, found automatically; `bars_subs`,
also without the bottom 15 % of the picture; `frame`, the whole frame),
`output_mode` (group OUTPUT, Video Output Format on the page and the menu; the output is SDR
whatever the display accepts: `sdr2020`, the default, HDR video's BT.2020
colours as they are in a signal labelled BT.2020; `sdr2020_p3`, the colours
mapped into P3 and sent in the same BT.2020 signal; `sdr709`, mapped into
BT.709 and sent as BT.709; `hdr10`, tone mapped to `display_peak` as always
and sent as HDR10: PQ, BT.2020 and a DRM infoframe naming `display_peak` and
`display_black` as the mastering display and `display_peak` as MaxCLL, for a
display that takes HDR10; `display_gamma` does not apply),
`source_direct` (the formats not tone mapped but sent on as they came in,
resized and placed, with the film's own metadata; every other picture goes
out as `output_mode` says: `none`, the default; `dv`, standard Dolby Vision,
over an 8-bit 4:4:4 link whatever `output_depth` says; `hdr10plus`, with each
frame's packet; `hdr10`, HDR10 that is not HDR10+; `dv_hdr10plus`; `all`,
those and HLG, SDR and low latency Dolby Vision, `output_mode` then doing
nothing. The input EDID offers the display's own version of a format chosen,
or none when the display has none, whatever `edid_mode`, `edid_dv` and
`edid_hdr10plus` say; with `all` it is the display's own EDID with 4K added.
`GET /api/status` `source_direct` says what the picture is sent as
(`dolby_vision_ll`: a low latency Dolby Vision input, sent on with `all` and
with `processing` `bypass`, with the source's own Dolby packet). Until
2026-12-29 this was the `output_mode` `source`: a stored or imported profile
with it becomes `source_direct` `all`, and a `PATCH` with it is refused),
`sdr_input` (what an SDR input is sent as: `source`, the default, BT.709 as it
came, or native BT.2020 for HDMI YCbCr marked BT.2020 NCL on an SDR BT.2020
output; `output`, converted into `output_mode`'s format, with nothing to do for
`sdr709`), `sdr_white` (nits, 20 to 1000, default 203, held to `display_peak`)
and `sdr_gamma` (2.4, the default, or 2.2), both for `sdr_input` `output`
with `output_mode` `hdr10`, `output_depth`
(0, the default: the transmitter's own choice; 8, 10 or 12 bits a colour,
taken when the display and the mode can carry it; a change sets the output
mode again), `output_format` (`auto`, the default: 4:4:4, and 4:2:2 only at
2160p50/60 above 8 bits, where 4:4:4 does not fit; `422`: YCbCr 4:2:2 in
every 2D mode, carried at 12 bits whatever `output_depth` says; a change
sets the output mode again) and `gamut_mapping` (for the last two: libplacebo's
`perceptual`, the default, `softclip`, `relative`, `saturation`,
`desaturate`, `darken`, `clip`, applied through the output's 3D table, 17
points an axis, which is on only while frames are tone mapped; or `matrix`,
for `sdr709` only: the chip's own conversion without the table, exact inside
BT.709 and cut off outside); applied within a second. Processor settings, in groups `AUDIO`,
`INPUT`, `SCREEN`, `SCALING`, `3D` and `LIGHT`, after `PROCESSING` (`processor_groups` in the
schema: every processor setting's group, in the order to show them).

PROCESSING: `processing`, `on` (the default: the box tone maps) or `bypass`
(every picture sent on in the format, size, rate and colour format it came
in, as soon as it arrives). On `bypass` the box works as with `source_direct`
`all` and no look-ahead, and nothing is scaled, shifted, cropped or converted:
the settings for those, `PUT /api/geometry` and `PUT /api/screen` are kept and
take effect again with `on`. An RGB input goes out as RGB (`output`
`colour_format` `RGB`), a full range one as full range, unconverted. The input EDID is the display's own, with nothing
added, so switching announces the input again. `GET /api/aspect` reads
`unavailable`, `geometry` has `source` `bypass`, and `source_direct` in the
status says what the picture is sent as. (The limits: user guide, Bypass.)
`GET /api/status` reports `processing` (in effect: `bypass` during a Compare
too), `setting` and `compare_s`. A Compare leaves out the tone mapping alone:
the picture's place, the EDID and the output mode stay. Also in PROCESSING: `lookahead_ms`
(0, 50, 100, 150, 200, 250 or 300; 150 is the default): each frame is shown about that long after
it arrives, measured when it arrives, and given a curve made knowing the
frames that follow (it rises before a highlight is shown, holds through it,
and changes on the exact frame of a scene cut). The box holds the whole
frames nearest that time at the input's frame rate (at most 24; 150 ms is 4
frames at 24 Hz, 9 at 60 Hz), so the delay is about the same at every rate
and one AVR lip sync setting fits. `GET /api/status` reports `lookahead`
(`frames` held now, `ms`: the look-ahead's part of the picture's delay at
this rate; an AVR's lip sync needs the whole delay, `audio.picture_ms`) and `engine.lookahead_active`. The frames are never more than
the capture's buffers for the input carry (their count less 5): a 2160p
YUV422 input, kept at 12 bits, gets fewer, bigger buffers, and a longer
setting is held to what fits, in `time` and in `frames`. An SDR input is
held the same (not tone mapped, but its bars are found ahead for
`aspect_switch`), unless `sdr_low_latency` takes it: `off` (the default), `all`
(every SDR input), `2d` (not 3D), `2d_bt709` (2D with BT.709 colours, or none named
and 720 lines or more), `60hz` (every SDR input at 59.94 or 60 Hz) or
`above24` (every SDR input faster than 24 Hz). Such an input is shown as it arrives, from about three seconds
after it starts; any HDR one is held as set. `aspect_switch` still works there, taking a new ratio on
one frame (two for more bars), shown a few frames late. No frames are held
with `processing` `bypass`: `lookahead` then reports 0.

AUDIO, with `audio` `on`: `audio_display_delay` (`off` default, `on`) adds the
video latency the display's EDID says it has to the sound's delay, for a sound
system that does not allow for the display itself. `GET /api/status` reports
`audio.display_ms` (what the display says, 0: nothing) and `audio.display_added`.

AUDIO, for a box placed after the AVR (`audio` `off`): `avr_delay` tells the AVR
how long the picture takes (the box's delay and the display's own, 500 ms at
most): `off` (default); `edid`, the video latency in the input EDID's HDMI
block (not with `edid_mode` `follow_strict`); `cec`, HDMI Dynamic Auto
Lipsync: the box answers Request Current Latency as the TV and broadcasts
Report Current Latency when the delay changes, only while no TV answers on
that address. `avr_delay_rate`, for `edid`: `film` (default: the delay at 24
fps, whatever plays) or `follow` (the delay at the input's rate: a change of
20 ms or more that holds 3 s announces the input again, at most 3 times a
minute). `GET /api/status` reports `audio.avr`: `method`, `ms` (what is told,
or null), `state` (`off`, `active`, `strict`, `no_room` (it does not fit in the
EDID), `tv_present` (a TV holds the address: asked again each minute), `waiting`
(the display changed), `no_cec`) and, for `cec`, `requests` (times an AVR asked) and
`last_request` (`time`, `from` its logical address, `ms`, or null).

AUDIO: `audio`, `on` (the default: the input's sound goes out on HDMI OUT,
held back as long as the picture) or `off` (the output carries no sound), and
`audio_offset` (-200 to 500 ms in steps of 5, default 0: added to the sound's
delay). `GET /api/status` reports `audio`: `setting`, `picture_ms` (how long
after a frame starts arriving it is shown, measured by the box for the input
playing: the look-ahead and the box's own 2 to 3 frames, which differ by up to
a frame from one start of the input to the next; with no look-ahead, about
4 ms, every frame shown as it is captured, once the output's clock is held to
the input's (a frame more until then, or when their rates differ); with no
frames going through, worked out with 2.5 frames, or the 4 ms), `picture_measured` (true: `picture_ms` is
measured), what an AVR's lip sync is set to when the sound
does not go through the box, reported whether Audio is on or off, and sent as
a `delay` event when it changes), `delay_ms` (what the sound is held: `picture_ms`
and the offset, 20 ms at least), and from the audio service `state` (`running`, `starting`,
`no_input`, `off`, or `not_running` when the service is not there), `rate`,
`channels`, `kind` (`pcm`, `ac3`, `eac3`, `dts`, `dtshd`, `truehd`), `output`
(`spdif`: the two channel path, `tdm`: the eight channel one), `measured_ms`
(the delay as measured), `trim_ppm` (the output clock's trim that holds it)
and `restarts`.

The output's clock is held to the input's: the input's clock is the source's
and the output's the box's own, a few parts in a million apart, and left alone
the output's refresh drifts against the input's frames until one is shown
twice or left out (once in an hour or two) and the picture's delay moves by a
frame. The box trims its HDMI clock to keep the two in step, so the delay a
film starts with is the delay it keeps; nothing to set. `GET /api/status`
reports `clock` (absent before the first frame): `state` (`locked`; `idle`, no
frames; `apart`, the output's rate is not the input's and there is nothing to
hold; `limit`, the clocks are further apart than the 100 ppm the trim
reaches), `trim_ppm` (the output clock's trim), `phase_ms` (where in the
output's period frames are taken) and `held_ms` (where they are held: where
the first frames were, a quarter period from either end at least), and `steps`
(times the delay has moved by half a period or more between two frames since
the box started: a new input counts one).

`lookahead_unit` chooses how it is set: `time` (the default: `lookahead_ms`)
or `frames` (`lookahead`: 0, 2, 4, 6, 8, 10, 12, 16, 20 or 24 frames whatever the rate, so the
delay depends on the frame rate: fixed for films that are all 24 fps, or for
a controller that sets the AVR's delay for each film from `audio.picture_ms`, or the `delay` event). `osd_timeout` (5, 10, 20 or 30
s): the on-screen menu closes after this long with no key.

SCREEN fits the picture to the screen from its aspect ratio. `screen_panel`:
`16:9` (the default) or `17:9`, the display's own panel; with `17:9` every 2D
output is 4096 x 2160 where the display lists it (a smaller input enlarged to it) (else 3840 x 2160,
which the projector shows on the panel's middle 3840 columns), placements
are in shares of the panel, and the manual placement (`PUT /api/geometry`)
is in shares of the 16:9 frame centred on the panel at its full height (the
whole frame 1:1, never stretched). `screen_mode`:
`off` (the default: the box leaves the placement to `PUT /api/geometry`),
`ratio` (a screen of aspect ratio `screen_ratio`, 1.78, the default, 1.85,
1.9, 2.0, 2.2, 2.35, 2.37, 2.39 or 2.4, with the projector zoomed so a
picture of that ratio centred on the panel fills it; within 1 % of the
panel's own ratio, the whole panel: 1.9 on a 17:9 panel) or `anamorphic`
(an anamorphic lens: the black bars cropped and the picture stretched taller
by `screen_lens`, 1.1 to 2.0, 1.33 by default; the screen is 16:9 times the
lens factor). With either, a picture as wide as the screen or wider fills its
width, and: `screen_narrower`, for a narrower picture: `pillarbox` (the
default: the screen's full height, black at the sides), `stretch` (stretched
evenly to the whole screen), `panorama` (the same, keeping its middle and
stretching the sides), `zoom` (enlarged to the screen's width, its top and
bottom cut off), `balanced` (`zoom` shrunk to `screen_balanced`, 90-99 %,
default 97: what still reaches past the screen's height cut off, black at
the sides) or `full` (as large as a picture of the screen's ratio,
reaching past the screen's top and bottom); `screen_shift`, `off` (the
default: centred), `bottom` or `top` (a picture not the screen's height has
its lower or upper edge on the screen's: moved by half the difference of the
two heights, the shift a controller makes to a base picture of the screen's
ratio); `screen_trim` (-5 to 5 % of the picture height, positive: down) and
`screen_zoom` (85 to 100 %: the picture shrunk; `screen_shift` keeps it on
the screen's edge). The picture's aspect ratio is the one a controller set
(`PUT /api/screen`), else the one the box finds from the black bars (`GET
/api/aspect`), else the whole 16:9 frame. A controller that changes the
projector's lens (say, to another lens memory) sets `screen_ratio` with
`PATCH /api/processor`. `aspect_narrower` (`off`, the default, or `on`): off,
a picture that fills the 16:9 frame is never taken for a narrower one (1.66,
1.37, 1.33) by its dark sides; a film that starts narrower is still found.
`aspect_switch`: `normal` (the default), `instant`,
`fast`, `careful` or `off`: a film that changes ratio is placed anew on the frame it
changes. Each frame's bars are read as it arrives, in the look-ahead, and a
new ratio is taken from its first frame once it has held 1 (`instant`), 2
(`fast`), 4 (`normal`) or 8 (`careful`) frames, twice that when it brings more bars. A
shorter look-ahead cuts it to the frames read before a frame is shown (the
look-ahead's and one more; 2 at least for more bars), so the switch is on the
exact frame with any look-ahead, with less to go on the shorter it is. A ratio that comes on without a cut (a fade) is taken after
144 frames. Each frame is laid out with the Screen's placement for its own
ratio (the box hands the placement of every standard ratio to the video layer
ahead). Not while a controller has set the ratio (`PUT /api/screen`), except
for the ratios wider than it when it asks for `follow_wider`. A standard
(TV-led) Dolby Vision input is read the same way. `off`: the ratio is the one `GET /api/aspect` takes from
its readings.

SCALING: `scaler`, what resizes a picture that is made taller: `gpu` (the
default: the graphics processor makes the height from eight lines, the chip's
scaler the width; the input is then stored at 10 bits and whole. It needs a
look-ahead of 150 ms or 4 frames at least; with a shorter one, which is held as
set, everything is as with `hardware`) or `hardware` (the chip's scaler, four
lines to a line). With `gpu`, Dolby Vision (low latency or standard) is still
stored as with `hardware`, its 12 bits kept, and resized by the chip. So are
the other pictures the GPU cannot take: 3D, interlaced, a 2160p picture above
25 frames a second, a picture not made taller, any picture in Bypass or with
no look-ahead (a `POST /api/lowlatency`, or `sdr_low_latency`). A change starts the capture again. `scaler` was `hardware`
by default until the release that changed Scaling Filter's (below): a box set
up before it takes `gpu` once, with those. `gpu_sharpness` (0 to
10, default 0): its filter, Lanczos over eight lines at 0. `GET /api/status`
`scaler`: `setting`, and with `gpu`: `lookahead_short` (true: Look-ahead is
too short for it, so the chip resizes), `daemon` (it is running), `given` (frames
given to it), `made`, `shown` (shown from it), `late` (not ready when wanted:
shown resized by the chip), `moved` (placed anew meanwhile: the same),
`mean_ms` and `max_ms` (the time of a frame), `last` (what happened to the
newest frame considered), `sharpness`.

`scaling`, the video scaler's filter: `custom` (the default), `auto` (the
chip's choice for each resize), `lanczos`, `bicubic`, `mitchell`, `soft`
(B-spline) or `bilinear`. `custom`: while the picture is being enlarged the
box loads filters of its own, at four times the precision of the chip's,
as sharp as `scaling_sharpness_v` and `scaling_sharpness_h` ask (0 to 10,
6 and 5 by default: the values that measured most accurate against an ideal
resize; 0 is the chip's own kind of filter, Catmull-Rom down and Lanczos a=4
across; above the defaults detail is raised above the source's); a picture
being shrunk gets `auto`. These three were `auto`, 8 and 0 until the release that made `custom` the default: a box set
up before it takes the new values once, at its first start on that release
(the settings' `defaults_applied` then lists `scaling_custom`), and keeps
whatever is chosen after that. `super_resolution`
(`off`/`on`): the hardware upscaler that sharpens as it enlarges, used for a
picture enlarged twice (a 1080p input on a 4K output). `edge_smoothing`
(`off`, the default, or `on`): its smoothing of stair-stepped diagonal edges,
which works on every picture Super Resolution handles, one shown at its own
size included.

3D: `stereo`, for a frame packed 3D input (Blu-ray 3D): `auto` (the
default) passes it on as frame packing when the display lists that mode in
3D, else shows the left eye in 2D; `2d` always shows the left eye. While the
output is frame packed, of the placement only the vertical shift applies
(the Screen's `shift3d`: the picture line for line, its lower or upper edge
on the screen's as `screen_shift` says; else `PUT /api/geometry` `shift`, in
eye lines): the whole packed frame moves, so
both eyes move alike, and the lines the gap between the eyes moves into are
drawn black. The on-screen menu and on-screen messages appear in both eyes
(an area's position is within one eye). `GET /api/status` reports
`input.frame_packed` and `output.frame_packing`.

INPUT, the input EDID, `edid_mode`:

- `edid_mode`: `follow` (default) a copy of the display's EDID as read
  from HDMI OUT (with `edid_dv`'s Dolby Vision block), following a change of display (the
  last display seen is kept, so it still applies while the display is off).
  A display with no 2160p mode (a 1080p TV) gets 2160p at 24, 25, 30, 50
  and 60 Hz added after its own modes, with the TMDS limits the input takes
  (300 MHz in the HDMI VSDB, 600 MHz and SCDC in an HDMI Forum VSDB): the
  source sends its 4K picture and the box scales it to the display.
  `follow_strict`: the display's EDID exactly, as read, following a change
  of display: nothing added (no 4K, and `edid_dv` and `edid_hdr10plus` do
  not apply; the schema shows them only for the other modes).
  `builtin`: SymphonyVP's own EDID (`edid/make_edid.py`), everything the input
  takes. `custom`: the uploaded EDID. With no display
  seen yet, a display EDID of more than 4 blocks, or no upload, the built-in
  one is used (`source` and `note` in `/api/edid` say so).

- `edid_dv`, the Dolby Vision the input offers, in any mode but `follow_strict`: `standard`
  (the default) puts a Dolby Vision v2 block with the standard and
  low-latency interfaces in that EDID, so a player may send standard
  (TV-led) Dolby Vision, unmapped with its metadata, or low latency; `lldv`
  the same block with the low-latency interface only; `standard_only` a
  version 1 block that offers standard Dolby Vision and no low latency (a
  version 2 block cannot say so), for a player that sends low latency
  whenever it is offered; `edid` adds nothing,
  so the EDID is presented exactly as it is (Dolby Vision only if it has
  its own block). An EDID whose CTA-861 extensions have no room (an AVR's,
  often) has room made for it with what is not lost or the box cannot use: a
  detailed timing the video block already names as a VIC, zero (not
  indicated) luminance bytes at the end of the HDR static metadata block,
  HDMI interlaced latencies equal to the progressive ones, and HDMI
  latencies whose video and audio values are the same (a source corrects
  lip sync by their difference, which is none); then audio formats
  its audio path does not carry (One Bit Audio / DSD, DST), then pixel
  repetition SD modes at the end of the video block (never a mode another
  block refers to). When that is not enough the block is not added and
  `GET /api/edid`'s `note` says so: it never goes in a third block, since a
  repeater that keeps 256 bytes (an HDFury in EDID copy mode) serves the
  first two with block 0 still counting the third, and every source behind
  it then reads an EDID that is not valid. The block has BT.2020 primaries (so the player leaves
  the colours to the processor) and the low-latency target `lldv_mode` gives: `shared` (the default:
  the player's Dolby mapping to `lldv_shared`, 300, 500, 700, 1000 (default)
  or 1500 nits, held in the block as 320, 499, 669, 1037, 1604, and the
  processor's from there), `player` (the active profile's `display_peak`, the nearest
  storable value at or below it: the player maps all of it), `processor`
  (9434: the player hardly maps) or `custom` (`edid_lldv_nits`, any of the 32
  values the block can store, 93 to 9434; default 3857). Any Dolby Vision
  block the EDID already has is replaced by this one. For low latency the
  player sends PQ video mapped to that target (both layers, 12-bit); the kernel (`vp_lldv`)
  takes it as PQ / BT.2020 and the curve tone maps it. While the input is
  LLDV the engine never takes the measured peak above the target (5 % to
  spare), and in Static mode the target is the source peak. The target is
  the one in the EDID the input presents (`edid_dv`'s block, or with `edid` a Custom EDID's own
  Dolby Vision block, or a followed display's); with no Dolby Vision v2 block
  there is none. `/api/status`
  reports `input.lldv`, `input.lldv_target_nits` and
  `input.lldv_target_trusted`: false when the picture kept reading more than
  a quarter above the target, which means the player maps to another EDID (a
  switch or AVR between it and the box that presents its own); the engine
  then ignores the target until it changes, or until the picture has read
  within it for 7200 frames in a row (5 minutes at 24 frames a second).

- `edid_hdr10plus`, HDR10 and HDR10+, in any mode but `follow_strict`: `on` (the default)
  first makes that EDID offer HDR10 when it does not (PQ in its HDR static
  metadata block and BT.2020 in its colorimetry block, each block added when
  missing), so a source sends HDR10 to the box for it to tone map even when
  the display takes no HDR (an SDR TV in `follow`), then puts an
  HDR10+ block (application version 1) in it when it has none, so a player may send HDR10+: the HDR10 picture with each
  scene's own figures in a packet beside it. The picture is tone mapped as
  HDR10 is, with the shot's own peak (the value 99.98 % of its pixels stay
  under) in place of the peak measured frame by frame. With the profile's
  `hdr10plus_curve` on `hdr10plus` (the default) or `film` (`curve`: never) a scene that sends its own curve (a knee point and up to 9
  Bezier anchors, for a display of a named peak) is mapped with it, adapted
  to the display's peak by libplacebo's ST 2094-40 and in place of the
  profile's `curve`; the live `engine.film_curve` is 1 while it is. With
  `hdr10plus` a scene of the film that sends none is mapped with a curve of
  the same form (libplacebo's own ST 2094-40), also in place of `curve`;
  `engine.hdr10plus_shape` is 1 while it is. (A
  standard Dolby Vision shot, with the profile's `dv_curve` on `dolby`, the
  default, in Dynamic mode, is mapped with Dolby's own curve for it in place of
  `curve`; `engine.dolby_curve` is 1 while it is: see tone-mapping.md.) The
  figures reach the input some frames after the picture they describe (8
  with one player), so vpd finds the delay from the picture's cuts and
  puts each shot's figures on its first frame out of the look-ahead; a
  look-ahead shorter than the delay leaves them unused. `edid` adds
  nothing (HDR10+ only if the EDID has its own block). Room is made for the
  block as for `edid_dv`'s, after it: when the Dolby Vision block took the
  last room, HDR10+ is not offered (`note` says so). `GET /api/status` reports `input.hdr10plus`.

LIGHT, Light Modulation (experimental): `light_mode` (`off`, the default, or
`on`), `light_max_area` (% of the picture that may be brighter than the
dimmed light: 0.25, 0.5, 1 (default), 2, 5), `light_strength` (% of the
picture x stops those pixels may be compressed in all: 0.1 (default), 0.25,
0.5, 1, 2), `light_speed` (`slowest`, `very_slow`, `slow`, the default, `medium`, `fast`: how readily the light comes down).
An iris (`PUT /api/light` `device`, or none said) moves at cuts only: down once the scene has been dark for 16, 8, 5, 0 or 0 s and
10, 5, 4, 9 or 3 s after the last move, up at the cut to a brighter scene (or, with no cut, a picture that needs twice the light: a fade in, a dissolve). A laser does so (at the first cut) while the curve is made for each scene
(Dolby's own, HDR10+'s) or fixed; else it also moves within a scene, down when the picture has needed 25 to 40 % less for 8 to 0.5 s, up for one more than 25 % brighter than the light allows. `light_dark` (the light stays full unless a scene needs less than this % of it: 100 (default, any
scene), 70, 60, 50, 40, 30, 20), `light_deep` (`on` (default) or `off`: while the picture is black, `GET /api/light` `deep` is true and `wanted`
the least: a controller may then use what answers too late for anything else, such as a second iris), `light_delay` (ms from the
projector taking a level, `PUT /api/light` `age_ms`, to the start of the
compensation, at 60 Hz: -500 to 1000 in steps of 5, default 150; below 0 the picture starts first),
`light_delay_frames` (0 to 8, default 0: the frames the projector takes to show a picture. At another frame rate
the delay used is `light_delay` - `light_delay_frames` x (that rate's frame time - 16.7 ms); `GET /api/light` `delay_ms` is that delay now),
`light_ramp` (ms the compensation takes to reach the new level: 0, 50, 100, 150, 200,
300, 400 (default), 600, 800), `light_min` (% of full light: the least the
projector can give; 0, the default, unknown: the box then allows down to 20
nits of white; a controller that knows its device's range can set it). While HDR is tone mapped the box publishes the
wanted share (`GET /api/light`); a controller sets the projector's laser or
iris and reports the share it reached (`PUT /api/light`), and each frame is
tone mapped for that light. A controller maps shares to device values with a
table it measures (the light at each value over the light at full) and rounds
up, never giving less light than wanted.

The box is its own controller for a JVC projector, on RS-232C or over the
network. RS-232C: a USB to
serial adaptor (FTDI, Prolific, CP210x, CH341) in one of the box's USB ports or
a hub on one, and a cross (null modem) cable to the projector (19200 bps, 8
bits, no parity). The box looks for an adaptor every 5 s and asks who is there.
The network (`network`, TCP 20554): off unless set, as a JVC takes one connection at
a time. The box connects when the light has been wanted for 5 s, unless another
controller reported (`PUT /api/light`) in the last 15 s, and lets go when it is no
longer wanted. The password is sent plain, then hashed as newer models (NZ900) want it; `auto` looks for
JVC's MAC addresses on the box's own /24.
When a JVC answers, `GET /api/light` has `controller` (as `GET
/api/light/projector`), the box drives the projector's iris (lamp models: Lens
Aperture with the dynamic aperture off) or laser itself, each command announced before it goes out and timed to its cut, and `PUT /api/light` from
another controller is answered and left aside: a network controller must stop
driving the projector while `controller` is not null. The projector's own
setting is kept for each of its picture modes and put back when the light is
no longer wanted, the projector's picture mode changes, or after a restart of
the box. It needs a table (the `light_levels` test below, or `PUT
/api/light/projector`); a lamp JVC's range defaults to -15..0, a laser's must be
set. A projector in standby answers
only with its ECO Mode off. While the box is off or restarting nothing puts the
projector's setting back; it is put back when the box runs again.

How a level becomes commands is one file, `src/vpapi/projector_light.py`
(plain Python, no wire in it): a controller of your own can use it as it is.

To set `light_delay`, show the `light_timing` pattern (`PUT /api/pattern`, or
Timing on the Projector page). The box asks for full light and `low` % in
turns through the same exchange, whatever `light_mode` is, and changes the
patch's colour `light_delay` after the projector took each level. Change
`light_delay` (`PATCH /api/processor`) while it runs, until the colour and the
light change together; each change of the pattern uses the value of that
moment. The controller needs nothing new for it.

The `light_levels` test measures a controller's table. While `GET /api/light`
has `hold` (a position's number, 0 the most light), the controller sets the
device to exactly that value, whatever `mode` is, and as soon as the command has gone out (or it was there already) answers
`PUT /api/light` `{"hold": number, "age_ms": how long ago its command went out, "positions": [device values, the most light
first, 2 to 32], "shares": [its present table's, optional]}`, or `{"error":
text}` when it cannot. It gives the light back when `hold` is null again.

When what the input presents changes, the box re-announces it (a hot-plug
pulse), and the source reads the new EDID; otherwise it never does by itself,
not even when vpapi restarts (`POST /api/hotplug` asks for one).

The schema is the authority: settings appear there when the engine does them.

## For a player feeding the box

A player can find out by itself that its HDMI output goes into this box,
send what the box handles best, and keep what it draws on the picture
(subtitles, its own menus) on the part of the frame that is seen.

**Is it this box?** `GET /api/status` has `input.source`: what the source at
the input says it is in its Source Product Description InfoFrame (`vendor`,
up to 8 characters; `product`, up to 16; `type`, CTA-861's source information
code), or null when it sends none. A player puts a name of its own choosing
in `product` (one that changes each time it starts will do), browses for
`_symphonyvp._tcp`, and the box whose `input.source.product` is that name is
the one it feeds. The InfoFrame goes through HDMI switches that present an
EDID of their own, which a mark in the EDID would not. Read it again every
few seconds: it changes when the input is switched to another source.

**Say so:** a player that has found its box tells it, `POST
/api/source/follow` `{"product": <the name in its InfoFrame>, "name": <a
name for people, 40 characters at most>, "playing": <true/false>}`, and again every few seconds (the
answer's `lease_s`, 20, is how long it holds). While the product at the
input is one that says so, `input.source` has `paired` true and `player`
(the name), and the Dashboard, on the web page and on screen, shows the
source as that name, "paired". Otherwise the Dashboard shows the source's
own vendor and product.

`playing` (optional): does the player play a video now? Say it at once when it
changes. While it is `false` the box takes the picture for the player's own
menus, a 16:9 frame, and looks for no film ratio in it. A player that draws
its menus inside `visible` needs this: the last film's ratio would give it the
film's band, its menu would have the film's bars, and those would keep the
ratio. Left out, the ratio found from the bars is used, as for any source.

**What to send:** `GET /api/source_hints`:

| Key | Values | Meaning |
|---|---|---|
| `version` | 1 | of these hints; keys are added without changing it |
| `scaling` | `none` | every film at its own resolution and frame rate: the box scales |
| `conversion` | `none` | no conversion between SDR, HDR and Dolby Vision and no tone mapping in the player |
| `picture_shift` | `none` | the player moves the picture nowhere: the box places it |
| `dolby_vision` | `standard`, `lldv`, null | the Dolby Vision to send (the `edid_dv` setting); null: as the EDID says (an EDID the box adds nothing to). While Processing is on Bypass: `standard` when the display's own EDID offers standard Dolby Vision, else null |
| `dolby_vision_direct` | true, false | standard Dolby Vision with the player's last stage converting nothing, for a player that can (the box reads the metadata's matrices); false while Processing is bypassed |
| `dolby_vision_film` | true, false | ... and in the film's own colour format, for a player that can: the picture as the film holds it (Y Cb Cr for most titles, I P T for profile 5) with the film's own matrices and offsets in the metadata, which the box reads from every frame; false while Processing is bypassed |
| `stereo` | `frame_packing`, `2d` | 3D as frame packing, or none wanted (the `stereo` setting) |
| `processing` | `on`, `bypass` | as `GET /api/status` |

A player applies what it understands for as long as it feeds the box, and
puts its own settings back when it no longer does.

**Where the frame lands:** `GET /api/geometry` has `visible`: the part of
the incoming frame that lands on the screen, `x`, `y`, `width`, `height` in
shares of the frame (null: none of it). What the box crops, and what its
placement puts past the screen's edges (a 16:9 frame zoomed to the width of
a 2.40 screen), is outside it. With 3D frame packing it is within one eye.
The frame shown decides: while the box places each ratio its own way
(Aspect Ratio Switching), `visible` is the shown frame's. `picture` is
`visible` less the black bars the box measures in the frame (null when it
measures none): where the film's own picture is. A `visible` event
([Events](#events-get-apievents)) tells each change, so a player holds the
long poll and reads nothing else.

## On-screen messages

Text a controller puts over the picture for a while: the volume, the film's
format, a notice. The text goes in an AREA, which says where it goes, how it
looks and how long it stays by default. Areas are saved on the box and kept
across restarts and updates; a new box (or a factory reset) has none, so a
controller defines the areas it uses, typically each time it starts. The web
page (Display > On-screen messages) edits the same areas.

### Showing text: `POST /api/osd/show`

| Field | Value |
|---|---|
| `area` | the name of an area already defined (required; 400 when there is none of that name) |
| `text` | up to 400 characters. `\n` starts a new line. A line that fits is drawn exactly as sent (spacing kept); a longer one wraps at spaces; text past the area's `lines` ends in "...". Empty: clears the area |
| `seconds` | how long it stays, 0 to 3600; 0: until cleared. Omitted: the area's own `seconds` |

New text in an area replaces what it showed and restarts its clock. Each area
shows one text at a time; several areas can show at once. Messages are drawn
under the on-screen menu. Answers as `GET /api/osd`.

Colours are sRGB, and the box encodes messages and menus for the signal they
go out in: over an HDR10 output (HDR10 out, or Bypass passing HDR10 through)
white is 203 nits (BT.2408's graphics white), and with HDR10 out no brighter
than the Display Peak; over a BT.2020 output the colours keep their look. Over
a picture whose colours the box maps into DCI-P3 or BT.709 (Gamut Mapping),
the menu goes through the same map.

### Defining an area: `PUT /api/osd/areas/<name>`

`<name>`: 1 to 32 of `a-z`, `0-9`, `_`, `-`. At most 16 areas. The body
gives any of the fields below: on an existing area only those change; a new
area takes the default for the rest. A field outside its range, or a field
not in the table, is refused with 400 and nothing changes. Answers as
`GET /api/osd`.

| Field | Values | Default | Meaning |
|---|---|---|---|
| `anchor` | `top-left`, `top`, `top-right`, `left`, `center`, `right`, `bottom-left`, `bottom`, `bottom-right` | `top-left` | which corner or edge of the area (`within`) the box is placed against |
| `within` | `picture`, `screen` | `picture` | `picture`: inside the picture, out of its black bars where the box has measured them (HDR input), and following the picture's shift and zoom. `screen`: the whole output |
| `x`, `y` | 0 to 50 (% ) | 1.5, 2 | distance from the anchored edges, as a share of the area's width and height; ignored along an axis the anchor centres on |
| `width` | 0 to 100 (%) | 0 | the box's width as a share of the area's width; 0: as wide as the text |
| `lines` | 1 to 10 | 1 | the most lines shown |
| `align` | `left`, `center`, `right` | `left` | the text's alignment inside the box |
| `font_size` | 12 to 160 (px) | 34 | the text's size on a 1080-line output; scaled on others |
| `text_color` | `#rrggbb` | `#ffffff` | the text's colour |
| `background` | `#rrggbb` | `#101218` | the box's colour |
| `opacity` | 0 to 100 (%) | 70 | the box's opacity; 0: no box, the text alone |
| `padding` | 0 to 80 (px) | 14 | space between the text and the box's edge (at 1080 lines) |
| `radius` | 0 to 80 (px) | 10 | the box's corner radius (at 1080 lines) |
| `seconds` | 0 to 3600 | 5 | how long text stays when `POST /api/osd/show` gives no `seconds`; 0: until cleared |

### Reading: `GET /api/osd`

`areas`: every area's full definition (`name` and every field above);
`showing`: `{area: {"text": ..., "left_s": seconds left, or null until
cleared}}`; `anchors`: the anchor names.

### Examples

    # define an area for the volume, bottom right, larger, 3 s
    curl -X PUT http://symphony-vp-0.local/api/osd/areas/volume \
         -H 'Content-Type: application/json' \
         -d '{"anchor": "bottom-right", "x": 3, "y": 4, "font_size": 56, "seconds": 3}'

    # show the volume (the area's 3 s)
    curl -X POST http://symphony-vp-0.local/api/osd/show \
         -H 'Content-Type: application/json' -d '{"area": "volume", "text": "-32.5 dB"}'

    # a two-line notice until cleared, then clear it
    curl -X PUT http://symphony-vp-0.local/api/osd/areas/notice \
         -H 'Content-Type: application/json' -d '{"anchor": "center", "lines": 2, "align": "center"}'
    curl -X POST http://symphony-vp-0.local/api/osd/show \
         -H 'Content-Type: application/json' -d '{"area": "notice", "text": "Intermission\nBack in 10 minutes", "seconds": 0}'
    curl -X POST http://symphony-vp-0.local/api/osd/show \
         -H 'Content-Type: application/json' -d '{"area": "notice", "text": ""}'

## Controller menus

A controller (Symphony, Home Assistant, a script) can put its own pages in
the box's on-screen menu, over the film: a player's settings, lights,
anything it can change. The box draws them and handles the remote; the
controller is told what the user did and does it.

A controller names itself: its OWNER name (any 1-64 of `A-Z a-z 0-9 _ . -`,
e.g. `symphony`, `homeassistant`). Page names follow the same rule. At most
8 owners, 64 pages an owner, 100 rows a page.

### Pages

| | |
|---|---|
| `PUT /api/menu/pages/<owner>/<page>` | create or replace a page (below). Renews the owner's lease. Answers as `GET /api/menu`; 400 when the page is refused (nothing changes) |
| `DELETE /api/menu/pages/<owner>/<page>` | remove one page (renews the lease); 404 when there is none |
| `DELETE /api/menu/pages/<owner>` | remove all the owner's pages, and the owner |
| `POST /api/menu/lease/<owner>` | `{"lease_s": n}` (5-600, default 60): renew the owner's lease and set its length. Answers `{"owner", "lease_s", "pages"}` |
| `GET /api/menu` | `boot_id`, `seq` (the newest event's: start the event long poll from it), `open` (the menu is up), `owner` and `page` (the controller page it shows; both null on the box's own pages, but for the Dashboard: `page` `dashboard`, `owner` null), `owners` (`{owner: [page, ...]}`), `langs` (the languages the box's fonts draw: `en`, `ru`, `es`, `zh`, `ja` and others; a box without this field draws English only), `delay` (the last `delay` event's fields, null before the first: a controller starting up sets the AVR from it), `output` (the last `output` event's fields, null before the first), `aspect` (the last `aspect` event's fields, null before the first), `placement` (the last `placement` event with `phase` `shown`, null before the first) |

The lease is per owner: when no call from the owner (a PUT, a DELETE of one
page, a lease) arrives for `lease_s` seconds, all its pages go, and the menu
closes if it shows one of them. Pages are not kept across a restart of the
box.

A page:

| Field | Value |
|---|---|
| `title` | the page's title, and the label of its door on the first page. Default: the page name |
| `lang` | the language its words are in (default `en`): picks the font. `zh` draws in Noto Sans CJK SC, `ja` in Noto Sans CJK JP, anything else in the Latin fonts (Latin, Cyrillic, Greek). Only the language part counts (`zh-CN` is `zh`) |
| `root` | `true`: a door to the page on the box's first page, after its own rows |
| `rows` | the rows, in order (below) |
| `pending_s` | 1 to 60 (default 5): how long a change waits for the owner's answer |
| `ack` | the `seq` of the newest `change` event this page answers (default 0: none) |
| `message` | one line the box shows in the menu, above the rows, until the next PUT (an error, for instance). Text sent to `/api/osd/show` is drawn under the menu and would be hidden by it |

A row:

| Field | Rows | Value |
|---|---|---|
| `id` | all | 1 to 128 characters, once a page |
| `type` | all | `choice`, `number`, `info`, `door`, `action` |
| `label` | all | the words on the left |
| `value` | choice, number, info | the value now (a number for `number`) |
| `value_label` | choice, number, info | the value as shown, when it is not the option's label (or the number and its unit) |
| `options` | choice | `[{"value", "label"}, ...]`, 1 to 1000. Left and Right step through them (and wrap); OK steps too |
| `min`, `max`, `step`, `unit` | number | Left and Right step by `step` (default 1) and stop at `min` and `max`; `unit` is shown after the number |
| `page` | door | the owner's page it opens |
| `confirm` | action | words shown on the row at the first OK; the second OK runs it. Without: one OK runs it |
| `enabled` | all | `false`: drawn grey, the cursor passes over it |
| `note` | all | a short line under the row ("Applies at the next film") |

Labels are drawn as sent. Fields the box does not know are left out. The
box's own words (`...`, "Not applied", "Unavailable") are English, like the
rest of its menu.

### A change, and the answer

Left or Right (or OK) on a choice or number row:

1. The box shows the new value at once, dimmed and followed by `...`, and
   sends a `change` event with its `seq`.
2. The owner applies it and PUTs the page back with `ack` = that `seq` and
   the value it now has. A PUT whose `ack` is older than the row's newest
   change leaves the pending value up (it answers a step the user has
   passed); a PUT with the newest `ack` is the truth, and the row shows the
   value the owner sent.
3. No answering PUT within `pending_s`: the row shows the owner's last value
   again, with the note "Not applied".

More presses on a pending row step from the pending value, so holding Right
works; each step is its own `change`, and the owner may skip to the newest.
An action sends `action` (after the second OK when the row has `confirm`). A
door to a page the owner has not published sends `door` and shows `...`
for `pending_s`, then "Unavailable"; when the page arrives meanwhile, it
opens.

### Opening, closing, keys

| | |
|---|---|
| `POST /api/menu/open` | `{"owner", "page"}`: open the menu on that page (404 when there is none); Back on it closes the menu. `{}`: open the box's first page. `{"page": "dashboard"}`: open the Dashboard over the film (the input and output signal, the readings and the two charts, as on the web page); the Menu Timeout leaves it up, and Back or `POST /api/menu/close` closes it. Answers as `GET /api/menu` |
| `POST /api/menu/close` | close the menu, whatever it shows. Answers as `GET /api/menu` |
| `POST /api/menu/key` | `{"key": "up"\|"down"\|"left"\|"right"\|"ok"\|"back"\|"menu"}`: as if pressed on the Cube's remote. `{"used": true}` when the open menu took it; 409 when the menu is closed (nothing is done: open it with `POST /api/menu/open`). The menu itself decides, after its Menu Timeout, so a key is never both refused and taken |

Open, close and key answer 503 when the on-screen menu is not running or
does not answer within 2.5 s (under a 6 s client timeout). On 503 the key
was not taken and the box cannot say whether the menu is open: do not also
send the key elsewhere (to a player); read `GET /api/menu` or try again.
The Menu Timeout closes controller pages as it closes the box's.

### Events: `GET /api/events`

`?since=<seq>&boot_id=<id>&timeout=<s>`: a long poll. Answers
`{"boot_id", "seq", "events": [...]}` as soon as there is an event newer
than `since`, or with an empty list after `timeout` seconds (0 to 60,
default 0: at once). A `boot_id` that is not the box's current one answers
at once with the current `boot_id` and `seq` and no events: the box has
restarted, its pages and events are gone, and the controller starts again
from its own state (publishes its pages, and polls from the new `seq`). The
box keeps the last 256 events; a controller that falls further behind sees
a gap in `seq`.

Every event has `type`, `seq` and `time` (the box's clock, seconds):

| `type` | Fields |
|---|---|
| `menu_opened` | `owner`, `page` (both null for the box's own first page; `page` `dashboard`, `owner` null, for the Dashboard) |
| `pattern` | `kind`: the test pattern now showing (`window`, `field`, ...), or null when it has ended, however it ended (`DELETE /api/pattern`, Back, its 15 minutes). Also in `GET /api/menu` as `pattern`. While one shows, `POST /api/menu/key` takes every key (`used`: true) and `back` ends the pattern |
| `menu_closed` | `reason`: `key` (Menu, Back), `timeout` (the Menu Timeout), `api` (`POST /api/menu/close`, or the page shown was deleted), `lease` (the owner's lease ended), `restart` (the box's menu program started again while the menu was open) |
| `change` | `owner`, `page`, `row`, `value` |
| `action` | `owner`, `page`, `row` |
| `door` | `owner`, `page`, `row`, `target` (the page the door asks for) |
| `key` | `key` (`up`, `down`, `left`, `right`, `ok`, `back`, `menu`, `playpause`), `source` (`ir`, `bluetooth`): a key of the Cube's remote while the menu is closed. Menu and Play/Pause still do what they do on the box |
| `delay` | `picture_ms`, `lookahead_ms`, `lookahead_frames`, `rate`, `audio` (the Audio setting: `on`, the box carries the sound and holds it back itself; `off`, it does not), `audio_offset` (the Audio Offset setting, ms): the picture's delay or one of these settings changed (a new film, frame rate or format, the Look-ahead setting, a low-latency hold, Audio, Audio Offset), once the new figures have held 2 s. With `audio` `off`, an AVR's lip sync is `picture_ms` plus `audio_offset` (no less than 0): what the box would have held the sound (`GET /api/status` `audio.delay_ms`). Only while an input is present |
| `output` | `mode` (the HDMI output mode, e.g. `2160p23hz`), `colour_format`, `depth`, `signal` (the EOTF as the transmitter reports it: `SDR`, or the HDR one, `HDR10+` with its packets; `Dolby Vision`, with `colour_format` `RGB`, while Source Direct passes a standard Dolby Vision picture on), `colorimetry`, `frame_packing` (as `GET /api/status` `output`), `output_mode` (the active profile's Video Output Format setting), `input` (what the output is made from, as `GET /api/status` `input`: `present`, `eotf`, `dolby_vision`, `lldv`, `hdr10plus`, `frame_packed`, `max_cll`, `max_fall`, `mastering_peak`, `mastering_black`; null when not known or not sent, the rest null with no input, `present` false): one of these changed (a new film, frame rate or format, the Video Output Format, Colour Depth or Colour Format setting, another profile) and has held 2 s. A box whose `GET /api/menu` has no `output` field does not send it |
| `aspect` | `state`, `ratio` (as `GET /api/aspect`): the aspect ratio found from the black bars changed (a new film, one that changes ratio, an input on which none can be found) and has held 2 s. The Screen uses it when no controller has set a ratio. A box whose `GET /api/menu` has no `aspect` field does not send it |
| `placement` | `phase`, `ratio` (the frames' ratio, decided frame by frame in the look-ahead with Aspect Ratio Switching on; null: none decided, or switching off), `placed_ratio` (the ratio the frames are placed as, from the Screen's placements by ratio: with a controller's `follow_wider`, a ratio wider than it and the screen; null: the Screen's own placement), `frames` and `in_ms` (`coming` only: how far ahead, at the input's rate; 0 for `shown`): which placement the frames get changed. Sent twice, at once (no 2 s hold): `coming` when the switch is decided, its first frame still in the look-ahead (not sent when there is no look-ahead to be ahead in), and `shown` when that frame is shown. Ratios with the same placement (1.78 and 1.85 under a 1.78 controller ratio) send nothing. For a controller moving a mask: up on `coming` for a picture that grows, down on `shown` for one that shrinks. A box whose `GET /api/menu` has no `placement` field does not send it |
| `visible` | `x`, `y`, `width`, `height` (as `GET /api/geometry`'s `visible`; all null when none of the frame is seen): the part of the incoming frame that lands on the screen changed. Told at once, and once after the box starts |

`POST /api/menu/report` is how the box's menu itself reports these; it
answers only the box (403 from anywhere else).

### Examples

    # a page with a door on the first page, in Spanish
    curl -X PUT http://symphony-vp-0.local/api/menu/pages/homeassistant/salon \
         -H 'Content-Type: application/json' -d '{"title": "Salón", "lang": "es", "root": true,
           "rows": [{"id": "light.lamp", "type": "choice", "label": "Lámpara", "value": "off",
                     "options": [{"value": "off", "label": "Apagada"}, {"value": "on", "label": "Encendida"}]},
                    {"id": "scene.film", "type": "action", "label": "Escena: película"}]}'

    # where the events are now, then wait for the next ones
    curl http://symphony-vp-0.local/api/menu
    curl 'http://symphony-vp-0.local/api/events?since=12&boot_id=<boot_id>&timeout=30'

    # a change came: {"type": "change", "row": "light.lamp", "value": "on", "seq": 13, ...}
    # the lamp is on: answer it
    curl -X PUT http://symphony-vp-0.local/api/menu/pages/homeassistant/salon \
         -H 'Content-Type: application/json' -d '{"title": "Salón", "lang": "es", "root": true, "ack": 13,
           "rows": [{"id": "light.lamp", "type": "choice", "label": "Lámpara", "value": "on",
                     "options": [{"value": "off", "label": "Apagada"}, {"value": "on", "label": "Encendida"}]},
                    {"id": "scene.film", "type": "action", "label": "Escena: película"}]}'

    # keep the pages while the controller runs
    curl -X POST http://symphony-vp-0.local/api/menu/lease/homeassistant -d '{"lease_s": 120}'

    # open the page, move, close
    curl -X POST http://symphony-vp-0.local/api/menu/open -d '{"owner": "homeassistant", "page": "salon"}'
    curl -X POST http://symphony-vp-0.local/api/menu/key -d '{"key": "down"}'
    curl -X POST http://symphony-vp-0.local/api/menu/close
    curl -X POST http://symphony-vp-0.local/api/menu/open -d '{"page": "dashboard"}'
