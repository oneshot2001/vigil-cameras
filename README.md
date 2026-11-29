# vigil-cameras

Live IP camera tiles inside a Claude Code pane, with the camera's own analytics boxes drawn on them. A Python publisher (`libexec/campub.py`) pulls the camera's RTSP substream (its own RTSP client and PyAV decode), burns the ONVIF analytics boxes into each frame, writes the frame to a fresh POSIX shared-memory object, and the pane mod swaps a keyed `Image` to it with `$.ui.blit`. The terminal reads the pixels itself; nothing crosses the model.

## Install

At the prompt of a Claude Code terminal session:

```
/plugin install vigil-cameras --marketplace oneshot2001/vigil-cameras
```

Answer `y` to add the marketplace, then pick a scope. From a shell: `claude plugin install vigil-cameras --marketplace oneshot2001/vigil-cameras`.

While developing: `claude --plugin-dir /path/to/vigil-cameras`.

Then write a camera registry (see `cameras.example.json`) and point `VIGIL_CAMERAS_JSON` and `VIGIL_CRED_CMD` at your file and your password store, as described under Needs.

## Use

- `/cam` opens the Cameras pane with every camera in the registry, in a grid (2 columns up to 4 tiles, 3 beyond) at 640×360 per tile.
- `/cam <id> [<id>…]` shows just those cameras; a single camera draws one tile at 1280×720.
- `/cam add <id>…` and `/cam rm <id>…` change the set. A tile that stays keeps streaming; when the count crosses one camera its resolution changes, and its publisher opens the new size beside the old stream and hands over once the new one has a frame (about 2 s on an Axis camera, measured 2026-11-01), so the picture is scaled for a moment and never black.
- `/cam boxes [<id>…] live|aligned|off` sets the analytics-boxes mode for those tiles (every tile when no id is given, and that becomes the mode new tiles start in). It takes effect on the running stream within a quarter second; nothing restarts. live → aligned pauses the picture for the hold time (about 0.6 s) while the hold fills; aligned → live drops the hold, so the picture jumps forward by that much.
  - `live` (default): video at the lowest latency; the newest ONVIF analytics document's boxes are drawn on it, so a box trails a moving object by the camera's analytics delay (about 0.5 s on an Axis camera). The header shows how old the boxes are.
  - `aligned`: each frame is held until its own analytics document has arrived (about 0.6 s on top of the live latency) and only that document's boxes are drawn, so a box sits on the object it was computed for. Axis analytics run at 10 documents a second against a 15 fps stream, so two frames in three carry the previous document's boxes (at most 67 ms old); the publisher counts those as held.
  - `off`: no boxes drawn. Same stream and client as `live` (so the same ~0.27 s latency); the metadata track is still read so a flip to `live` or `aligned` has boxes at once.
  - Box colour by class: person green, vehicle orange, anything else white. No labels yet.
- `/cam watch <id> person|vehicle [l,t,r,b]` flags that tile when the camera's own analytics see one arrive: the header shows `watching vehicle`, then `● vehicle 14:02:11` (camera time of the newest arrival) and a toast says so. The optional rectangle is in the boxes' ONVIF units (−1..1, y up, `l,t,r,b` with l<r and b<t); an object counts when the bottom-centre of its box is inside it. An arrival counts only after the area has been clear for 10 s of analytics documents, so a car stopping and starting does not fire twice, and a vehicle must stay at least 1 s (camera time) before it fires, because analytics flicker produces sub-second vehicles; a person fires on arrival. Both values come from a 24 h measurement of five watches on three Axis cameras (2026-11-23): person arrivals per hour barely moved between 5 and 20 s, and on one camera all but 6 of 1,499 vehicle arrivals lasted under 1 s. On a busy road the watch stays "present" most of the day; use a tight rectangle, and expect tens of arrivals an hour even then. Setting a watch, a reconnect and a size swap start from no baseline, so none of them fires by itself; until the area has then been clear for 10 s the header says `arming vehicle` instead of `watching vehicle` (unless it is still showing an earlier flag), and an arrival in that window is not flagged. A second arrival while the area is already occupied is not flagged either (one flag per occupancy, not per object). On a PTZ camera the rectangle is in picture coordinates: after the camera moves it covers different ground, and nothing says so. Known gap: one analytics document stamped in the future, or a camera clock stepped back, leaves the watch unable to see new documents until the next reconnect (video keeps showing). It works in every boxes mode, needs the metadata track (otherwise the header says `watch unavailable`), sends nothing anywhere and stores nothing. `/cam watch <id> off` stops it. The publisher also prints an `edge` line on every present/clear change, for measuring how often a watch would fire; edges carry camera times, so a vehicle hold replays only approximately from them, and the `wake` lines are the actual count.
- `/cam off` stops every stream and closes the pane. Closing the pane by hand does the same.
- The status line shows each tile's blit rate or state; each tile's header row shows camera, state, boxes mode, object count.

## Needs

- A terminal that draws kitty graphics from shared memory: kitty, Ghostty, cmux. Not tmux, ssh, iTerm2 or the desktop app.
- `python3` ≥ 3.13 on PATH and PyAV (`pip3 install av`; on a Homebrew Python add `--user --break-system-packages`). Without PyAV the tile says `error` and a toast gives the reason. ffmpeg is no longer used (v0.5.2).
- A camera registry, a JSON file at `$VIGIL_CAMERAS_JSON` (default `~/Projects/onvif-mcp/cameras.json`): `{ "<id>": { "base": "http://<ip>", "user": "...", "credKey": "..." } }`. `cameras.example.json` is a template. Extra keys are ignored. Only Axis RTSP URLs are built so far.
- A password command: `$VIGIL_CRED_CMD` is run with the camera's `credKey` appended and must print the password on stdout. Default `~/.claude/bin/cred get`. On macOS the keychain works as is: store each password with `security add-generic-password -s <credKey> -a <user> -w` and set `VIGIL_CRED_CMD="security find-generic-password -w -s"`. Passwords never sit in the registry or in argv. The password never leaves the publisher process in clear (RTSP digest computed in-process, Basic refused, core dumps disabled). But RTSP here is plain TCP with MD5 digest: every connect puts a hash of the password on the wire that a device on the same network can try to crack offline, and nothing proves the far end is the camera, so a device that answers as the camera can show any picture and any analytics. Use a view-only camera account with a long random password for this tool, never an admin account. RTSP over TLS with a pinned certificate is not built yet.
- For boxes: the camera must offer an ONVIF analytics metadata track on the same RTSP session (Axis: `analytics=polygon`); the publisher reads the camera capture time from the RTP `0xABAC` header extension (`onvifreplayext=1`) to match documents to frames. A metadata track whose SETUP fails (refused or timed out) costs one reconnect; the next attempt runs video-only and says so, and metadata is tried again on the reconnect after that.

## Status

v0.5.4: a camera that expires its digest nonce mid-session (an AXIS P3285 with anonymous viewing turned off answers the keepalive `401 … stale=TRUE` every 120 s) no longer drops the tile: the keepalive is sent again under the new nonce, once; a second 401 in a row still reconnects. Before this, that tile reconnected every two minutes and each reconnect cost the watch its 10 s arming window.

v0.5.3: from a Gemini 4 Neon review of v0.5.2: an analytics document whose XML names an unknown encoding is skipped instead of dropping the stream; nested analytics frames are read once each (a 57 KB document could make 90,000 boxes); one 15 s budget per RTSP setup response however much media arrives meanwhile; the header's watch part says `watch waiting` while the tile is not live. v0.5.2: ffmpeg fallback removed (it answered a Basic challenge with the password in clear), PyAV required; boxes that multiply out to infinity are dropped and the rest are clipped before drawing; the header says `arming` until a watch can fire; a publisher error stays on the tile with a toast; README states what plain RTSP exposes (from a Claude Mythos 5.2 review, 2026-11-28). v0.5.1: per-class minimum presence (vehicle 1 s) and the measured 10 s rearm. v0.5.0: `/cam watch` (camera-analytics arrival flag per tile; unit tests in `tests/`, `python3 -m unittest tests/test_watch.py`). v0.4.0: grid of tiles (2 columns up to 4 cameras, 3 beyond; six tiles verified 2026-11-01 at ~11 % of one core), one publisher per camera, Axis RTSP URLs, ONVIF analytics boxes (`live` / `aligned` / `off`). Boxes mode and tile resolution change on the running publisher through a control file: a mode flip is applied on the stream, a resolution change opens the new size beside the old one and hands over on its first frame (headless: flips in ≤ 0.3 s, swaps in 0.3–2.0 s, a size the camera refuses leaves the old stream up and retries with backoff; Q6358-LE, 2026-11-01). Reconnect verified (stall → live again in ~13 s; v0.4). Command-to-glass latency measured at ~0.27 s with boxes live (PTZ nudge on a Q6358-LE, 1280×720 at 15 fps, cmux 0.65.2, 2026-11-01; the figure includes the PTZ motor's own start delay); `off` now runs the same stream, so the same figure is expected but was not re-measured (v0.3's ffmpeg `off` measured ~0.4 s). A hot-reload of the plugin closes the pane and clears the status line (the publishers die with the old module). Not done: class text labels, track IDs, non-Axis RTSP dialects, HEVC/AV1.

Built with Claude Code, with OpenAI's Codex reading each change before it landed. Three cameras, one terminal, one person: it draws boxes, it does not record, and it is not a product.

## License

MIT, see `LICENSE`.
