# Configuration

Everything lives in `config.toml`; any missing key falls back to the defaults in
`tf_daemon/config.py`. Highlights:

- Every device has a `source`: `audio.source` is `device`, `synth`, `stage` or `wav`
  (with `audio.wav = "path"`); `rf.source`, `qlxd.source` and `tf5.source` are
  `device`, `demo` (simulated) or `off`. The command-line flags (`--source`,
  `--rf-source`, ..., `--demo`) and the `TF_DAEMON_*_SOURCE` variables override
  them. `enabled = false` under `[rf]` / `[qlxd]` (from earlier versions) still
  means `off`. Unknown keys are logged at startup and ignored.
- `server.pin_file` (default `pin.json` in the working directory): where the optional **PIN
  for changes** is kept, as a salted hash readable only by the service's user. There is no
  PIN until someone sets one from the connected panel (see [Features](features.md)); it never
  appears in config.toml. Forgotten it? Delete the file on the server and restart. `""`: no
  PIN can be set.
- `audio.device`: case-insensitive substring of the capture device name (default `"TF"`).
  `audio.channels` (34) channels are opened (a device with fewer is zero-padded),
  and every one can be picked in the browser: the channel bar under the header shows
  every input as a tile (number, name and console colour) in a row that scrolls
  sideways, with a minimap of the whole desk to jump anywhere and ‹ › to step through them
  one by one. An input is
  analyzed only while someone views it, except the `[[channels]]` ones, which
  are always analyzed.
- **Unplugged devices don't stop anything.** The server starts without the TF5
  connected and opens it when it appears (retrying every 3 s; the reason shows in
  `GET /api/audio/status` under `source_stats.error`). If the USB audio stops
  delivering for 2 s (unplugged, power-cycled) the stream is closed, PortAudio
  rescanned and the device reopened when it's back; the audio page shows
  "no audio" meanwhile. The tinySA, the TF5's network control and the QLX-D
  receivers reconnect on their own the same way, and a tinySA that stops
  answering times out after 20 s instead of tsapython's 120 s.
- `audio.samplerate`: must be 48000 (the TF5 is fixed at 48 kHz).
- `dsp.fft_size` (32768, ~1.46 Hz bins), `dsp.hop` (2400, ~20 updates/s),
  `dsp.average_tau` (3 s).
- `[[channels]]`: `index` (0-based device input) and `label`. These get a name in the
  channel bar, and continuous analysis (their average and
  peak hold are already warm when you switch to them).
- `[synth]`: test-signal levels and the ring tone frequency/level; for the simulated
  stage also `house_mic` (input, -1 = none), `pa_leak_db` (PA level at an open mic) and
  `room_rt60` (s).
- `[rf]`: `source` (`device` = tinySA, `demo`, `off`), `auto_connect`
  (default `true`) and the default sweep (`start_hz`, `stop_hz`, `points` ≤ 450,
  `rbw` `"auto"` or kHz, `interval_s`). With `auto_connect` the tinySA is opened
  and swept from startup, nobody needs to press Connect, and the range is the
  span of the known QLX-D receivers (`start_hz`/`stop_hz` only apply when none
  are known). With `auto_connect = false` it opens only on **Connect**.
- `[qlxd]`: `source` (`device`, `demo`, `off`), `interface` (NIC the
  receivers are on; `""` = first physical, up interface with a 169.254.x.x
  address), `hosts` (receivers to always monitor, `"ip"` or `"ip:port"`),
  `state_file`, `meter_poll_s`, `full_poll_s`. Interface and hosts are normally
  set on the `/qlxd` page (**Network…**); that choice is saved to `state_file`
  (default `qlxd_state.json` in the working directory) and overrides config.toml.
- `[recording]`: `dir` (default `recordings` in the working directory) is the folder
  takes go in, `min_free_gb` (2) the disk space recording leaves free. A track takes
  about 0.5 GB an hour, all 34 about 18 GB: for long takes use a USB drive rather
  than the SD card.
- `[tf5]`: `source` (`device`, `demo`, `off`), `host` (console IP; `""` = off), `port` (49280), `username` /
  `password`, `poll_s`, `usb_patch`, `usb_post_fader` (default `false`: the USB
  Direct Outs are tapped before the fader; see Ring detection). With a host set, the server reads the TF5's
  channel names over Yamaha's remote control protocol and uses them as input
  labels (an explicit `[[channels]]` label still wins). The audio page also shows
  a **Console** sidebar (toggle with the icon at the top right of the plot or in the
  **Show** menu, which is the only one on a phone; stacks under the spectrum on narrow screens) for the shown input: a
  skinny channel strip laid out like TF StageMix's, top to bottom its tool row (IN, EQ, GATE,
  COMP, SEND), EQ, pan, ON,
  the fader with its level, and the name in the channel's colour at the foot. It fits
  a tablet screen without scrolling and its controls are finger-sized. The sends are on the
  SEND tab of the tool row's panel. With `tf5.fader_write` on, an input channel's **ON** button and **fader** work
  from the page: click ON to switch the channel, drag the fader (it moves with the
  pointer from where it is, never jumps to it; Shift for fine) or use the arrow keys
  (1 dB, Shift 0.1 dB). Each change is sent to the desk at once (`PUT /api/tf5/fader/<usb>`
  with `"confirm": true`); moving a fader of a mic that is being rung out hands the
  ring-out back to you. On a real desk the stereo bus, mixes and sends stay read-only
  (in demo mode a send can be set on the simulated desk). On connect the console's parameter list (`prminfo`) is read, and any
  input-channel gain / EQ / HPF / dynamics parameters it offers are shown too. A
  TF5 lists none of those (checked on the desk at tf5-daemon); its EQ comes from
  `eq` below instead. Desk changes and scene recalls update live: the desk pushes
  each change, and the server forwards it to open pages over their audio
  websocket within ~50 ms (just the changed values; a fader moving on the desk
  moves on the page). The protocol has no login, so
  `username` / `password` are accepted but not sent. It also doesn't expose the
  USB output patch, so `usb_patch` says which console channel each USB capture
  channel carries (`"InCh N"`, `"St L"`, `"St R"`, `""`). The default is the TF
  recording patch: USB 1–32 = InCh 1–32, USB 33–34 = St L/R. Status:
  `GET /api/tf5/status`, values: `GET /api/tf5/channels`.
- `tf5.eq` (default `false`) / `tf5.eq_port` (50368): also read every channel's
  EQ over the TF Editor protocol (`tf_daemon/console/editor/`, protocol notes in
  `guides/tf5_api.md`) and offer an **EQ** toggle that overlays the console's EQ
  curve on the spectrum (at the spectrum's dB scale from the View range, 0 dB at
  mid-height; band handles sit on the curve). The **Console** sidebar also gets an
  **EQ** section: on/off, a small curve graph (same scale as on the spectrum; tap
  it to show / hide the EQ on the spectrum), and the HPF / low / high band shapes, live with every change on the desk. The curve
  is computed with TF Editor's own filter maths (decompiled; see the guide's EQ
  curve section). The client is **read-only** by default: it joins as a
  StageMix client with `SYNCDIR:2` (console → client), and a guard refuses to
  send anything but the subscribe / hash / sync / keepalive handshake.
  `tf5.eq_write` (default `false`) allows changes a person makes: the vocal
  assist's **Apply to desk** / **Undo**, EQ profile recall / copy, auto EQ once a
  person turns it on, and **editing the EQ on the spectrum**: with the EQ overlay
  shown, drag a band's handle (frequency sideways, gain up / down; the HPF moves
  sideways), scroll on it for Q, or click it to type exact frequency, gain, Q and
  (L / H) type. The curve follows the drag at once (the page uses the desk's own
  filter maths) and the desk's value arrives a moment later. For each of these
  the guard lets through exactly the requested set-param messages, only for
  input-channel PEQ parameters (switch, HPF, bands) with values in range.
  `GET /api/tf5/eq/<usb>` returns the settings and curve (`writable`: editing is
  allowed for it), `PUT /api/tf5/eq/<usb>` `{"changes": [[path, raw], ...],
  "confirm": true}` sets them. `tf5.fader_write` (default `false`, needs
  `eq_write`) also lets the vocal assist's **ring-out** move input channels' fader
  level and on switch, only while a ring-out a person started runs (and its Mute &
  cancel mute them); never the stereo bus, mixes, sends or DCAs. One-off read-only
  probe from a shell:
  `python -m tf_daemon.console.editor <console-ip> --channels 1-8 [--watch]`.
- `[tf5]`, the rest of the desk over the same connection (all need `tf5.eq = true`):
  `functions` (default: all ten functions of the TF5's V4.55 tree, `Property`, `Mixing`,
  `Processing`, `FX`, `Setup`, `Volatile`, `Status`, `SceneList`, `SceneStatus`, `ConsoleSetup`;
  `Mixing` is required) says which the client subscribes. `Property` is always subscribed for the
  handshake and its data (the console password) dropped unparsed; no password is ever returned.
  `GET /api/tf5/param?func=<function>&path=<name path>` reads any parameter with its schema
  (range, default, scaling, unit). Writing more than the EQ and input faders needs one switch per
  **write family** (`console/editor/guard.py` `FAMILIES`), each `false` by default, each only for a
  person's edit (`POST /api/tf5/param` `{"func", "changes": [[path, raw], ...], "confirm": true}`),
  each value within the desk's own schema range (strings only from a verified list):
  `mix_write` (faders / ON of every strip but inputs, balance, pan, sends, DCA and mute group
  assignment, mute masters, cue), `processing_write` (phase, digital gain, gate, compressor,
  de-esser, bus PEQ, 1-knob EQ, EQ type, GEQ, leveler / ducker, delay, output gain / phase),
  `headamp_write` (head-amp gain), `phantom_write` (+48V and the phantom master: phantom power can
  damage gear, so it has its own switch), `label_write` (names, colours, icons), `fx_write` (FX /
  insert FX bypass, mix balance, parameters), `scene_recall` (`POST /api/tf5/event/recall_scene`
  `{"number": "A05", "confirm": true}`). `--demo` turns them all on against the simulated desk.
- `tf5.meters` (default `true`), `tf5.meter_interval_ms` (100, 20–2000) and
  `tf5.meter_point` (`PreFader`; `PreHPF`, `PreEQ`, `PreFader` or `PostOn`): read the
  desk's level meters over RCP (`tf_daemon/console/meters.py`, its own connection to
  `tf5.port`) and show them as a bar along the foot of each channel tile and beside
  the **Console** sidebar's fader (green, amber from −18 dBFS, red from −6 dBFS). Input
  channels are metered at `meter_point`, the stereo bus post-ON. The client sends only
  `mtrnum`, `mtrinfo`, `mtrstart` and `mtrstop`, which change nothing on the desk.
  The reply grammar is **unverified on a real TF5**: values the console sends as dB × 100
  show in dBFS; if it sends raw meter steps instead, the bars show the fraction of full
  scale and their readout says "raw". A console that refuses the commands just shows no
  meters (`GET /api/tf5/status` → `meters`). Values: `GET /api/tf5/meters`; pages get
  `{"type": "tf5-meters"}` over `/ws/audio` at most 10 times a second. One-off
  read-only probe that prints the console's meter list and a few seconds of data:
  `python -m tf_daemon.console.meters --host <console-ip> [--seconds 5] [--address ADDR]`.

Levels are dBFS with AES17 convention: a full-scale sine reads 0 dBFS.
