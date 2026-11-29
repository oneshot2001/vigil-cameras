#!/usr/bin/env python3
"""campub: pull one IP camera and publish every frame as a fresh POSIX shared-memory
object, one JSON line per frame on stdout for the pane mod to blit.

  campub.py --camera q6358 [--tile 0] [--size 640x360] [--fps 15] [--boxes live|aligned|off]

Lines:  {"tile":0,"state":"starting","camera":"q6358","ctl":"/…/ctl.json","pid":4242}   (first)
        {"tile":0,"shm":"/vc3f9a1c-0-17","w":640,"h":360}
        {"tile":0,"state":"connecting|live|reconnecting|stopped|error","camera":"q6358","ctl":"/…/ctl.json",...}
        {"tile":0,"stats":{"boxes":"live","objects":3,"box_age_ms":480,"meta_lag_ms":560,"held":0,"unmatched":2,"size":"1280x720"},"ctl":"…"}
        {"tile":0,"swap":{"size":"640x360","state":"starting|connecting|reconnecting|done|error",...}}
        {"tile":0,"wake":{"cls":"Vehicle","rev":3,"n":7,"utc_ms":…,"seen_utc_ms":…[,"frame":"pinned|none"]}}
        {"tile":0,"look":{"n":7,"rev":3,"bytes":…,"sha256":"…","w":640,"h":360,"frame_utc_ms":…}}   or {"n":7,"rev":3,"failed":"busy|…"}
        {"tile":0,"edge":{"state":"present|clear|unknown","mono_ms":…,"utc_ms":…,"seq":12}}

Control (v0.4): the publisher owns a small JSON file, `ctl` on every state/stats line. The mod
writes the whole desired state to it, `{"boxes":"live|aligned|off","size":"WxH","watch":…}`, and
the publisher reads it every 0.25 s. `{"stop":true}` (v0.6) asks it to end: it stops as on SIGTERM,
and the end of its output is its exit. A boxes change is applied on the running stream. A size
change opens a second RTSP session at the new size beside the running one and hands
publication over once it has a decoded frame (the "swap" lines), so nothing goes black;
the old session is then closed.

Watch (v0.5): `"watch": {"cls":"Human|Vehicle","rect":[l,t,r,b],"rev":n}` (rect optional, ONVIF
−1..1, y up) or null. The camera's own analytics documents decide: a watched-class object whose
foot point is in the rectangle after REARM_S of observed absence, and stays for MIN_PRESENT_S of
its class, is a `wake` (stamped with the arrival's camera time). Every occupancy
change is an `edge` line, so any rearm time can be replayed offline. One watch state per
publisher, fed only by the owner stream; it starts from no baseline on every connection,
promotion and watch change, so setting a watch never fires by itself.

Look (v0.6): a watch with `"look": true` (only that JSON value) also keeps the last second of decoded
pictures, and on a wake writes the one captured nearest the analytics sample that fired it
(`seen_utc_ms`; within one frame interval, else none) as `look-<n>.png` beside the control file: the
decoded picture as it is, no boxes.
The wake says whether that frame was there (`frame`); the `look` line says the file is written, or
why not. One such file at most; it is deleted when the watch changes or goes, on exit, and 30 s
after it was written. Without `look` none of this runs: no pictures are kept and nothing is written.

Decoding: this process speaks RTSP itself (TCP interleaved, MD5 digest, never Basic), depacketizes
H.264, decodes with PyAV (libavcodec in-process, required) so every frame keeps its camera capture
time (RTP 0xABAC header extension), and draws the ONVIF analytics boxes whose tt:Frame UtcTime
equals that capture time (aligned) or the newest ones (live), or none (off). All three modes run on
one stream. (v0.2-v0.5.1 fell back to ffmpeg without PyAV; removed in v0.5.2 because ffmpeg answers
a Basic challenge with the password in clear.)
Credentials: cameras.json names a cred key; the password is fetched here by running
$VIGIL_CRED_CMD with the key appended (default `~/.claude/bin/cred get`; e.g. the macOS
keychain: `security find-generic-password -w -s`) and reading its stdout.
Python >= 3.13 (multiprocessing.shared_memory track=False).
"""
import sys

if sys.version_info < (3, 13):
    sys.stdout.write('{"tile":0,"state":"error","error":"campub needs python3 >= 3.13 (found %d.%d)"}\n' % sys.version_info[:2])
    sys.exit(2)   # runs before stdout is made non-blocking below

import argparse
import base64
import calendar
import hashlib
import json
import math
import os
import re
import resource
import secrets
import shlex
import signal
import socket
import struct
import subprocess
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
import zlib
from collections import OrderedDict, deque
from itertools import islice
from multiprocessing import shared_memory
from urllib.parse import quote, urljoin, urlsplit

REGISTRY = os.environ.get("VIGIL_CAMERAS_JSON", os.path.expanduser("~/Projects/onvif-mcp/cameras.json"))
CRED_CMD = os.environ.get("VIGIL_CRED_CMD", "~/.claude/bin/cred get")   # parsed in password(), inside the error handler
CONNECT_S = 15.0 # first frame: RTSP setup + encoder spin-up measured at 4.5-5.8 s on the Q6358 (2026-10-23)
STALL_S = 5.0    # no frame for this long once live -> restart
STALE_S = 0.2    # an unread object older than this was never going to be read (blit denied) -> replace it
CRED_TIMEOUT_S = 10
CRED_GRACE_S = 0.1   # after the helper exits, its written bytes are already in the pipe; a descendant still holding it is not the credential
BACKOFF = (1, 2, 4, 8, 10)
TICK_S = 0.25    # the control file is read, and swaps are driven, this often
MODES = ("live", "aligned", "off")
MAX_DIM = 4096   # the control file may ask for any size up to the cameras' own 4K ceiling
CTL = None       # path of the control file, on every state/stats line

stop = threading.Event()   # set from normal code (broken pipe); never from a signal handler
SIGNALLED = False           # Event.set() is not signal-safe (non-reentrant lock): handlers flip a plain flag


def _on_signal(*_):
    global SIGNALLED
    SIGNALLED = True


signal.signal(signal.SIGTERM, _on_signal)
signal.signal(signal.SIGINT, _on_signal)


def stopping():
    return SIGNALLED or stop.is_set()


def pause(seconds, stopping=stopping):
    end = time.monotonic() + seconds
    while not stopping() and time.monotonic() < end:
        time.sleep(0.25)

SECRETS = []  # raw and percent-encoded forms of every credential fetched, for redact()


os.set_blocking(1, False)   # a reader that stopped reading must never pin us past SIGTERM

EMIT_LOCK = threading.Lock()   # stream threads and the main thread all emit
_PENDING = [b""]               # the tail of a record cut by a full pipe; goes out before the next record


def _write_out(data):
    """Writes as much of `data` as the pipe takes; the rest waits in _PENDING. True when all went."""
    while data and not stopping():
        try:
            n = os.write(1, data)
        except BlockingIOError:
            _PENDING[0] = bytes(data)
            return False
        except BrokenPipeError:
            stop.set()
            return False
        data = data[n:]
    _PENDING[0] = b""
    return not data


def emit(**kv):
    """One JSON line on stdout; never blocks. When the reader is behind, a whole record is
    dropped rather than a record cut in two: a cut tail is finished before the next record goes."""
    data = (json.dumps(kv, separators=(",", ":")) + "\n").encode()
    with EMIT_LOCK:
        if _PENDING[0] and not _write_out(_PENDING[0]):
            return
        _write_out(data)


def redact(text):
    text = re.sub(r"rtsp://[^@\s/]*@", "rtsp://***@", text)
    alts = sorted((s for s in SECRETS if s), key=len, reverse=True)   # longest first, one pass
    if alts:
        text = re.sub("|".join(re.escape(s) for s in alts), "***", text)
    return text


def password(cam, stopping=stopping):
    """Runs $VIGIL_CRED_CMD <credKey>. The child is watched, not waited on: a stop request kills it
    at once, so no credential helper outlives the publisher."""
    cmd = shlex.split(CRED_CMD)   # ValueError on an unmatched quote: reported by the caller's handler
    if not cmd:
        raise ValueError("VIGIL_CRED_CMD is empty")
    cmd[0] = os.path.expanduser(cmd[0])
    p = subprocess.Popen(cmd + [cam["credKey"]], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         start_new_session=True)   # its own process group: a kill reaches any descendant holding the pipe
    chunks = []

    def reader():   # the pipe is read on its own thread, so neither the helper nor a descendant can block the stream
        fd = p.stdout.fileno()
        try:
            while True:
                b = os.read(fd, 4096)
                if not b:
                    return
                chunks.append(b)
        except OSError:
            return

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    deadline = time.monotonic() + CRED_TIMEOUT_S
    exited_at = None
    while True:
        if exited_at is None and p.poll() is not None:
            exited_at = time.monotonic()
        if exited_at is not None and (not t.is_alive() or time.monotonic() - exited_at > CRED_GRACE_S):
            break   # the helper is gone and its output is in (EOF), or a descendant kept the pipe open: that is not the credential
        if stopping() or time.monotonic() > deadline:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            p.wait()
            if stopping():
                raise RuntimeError("stopping")
            raise RuntimeError(f"{cmd[0]} took more than {CRED_TIMEOUT_S} s for credKey {cam['credKey']!r}")
        time.sleep(0.05)   # not join(): once the reader has hit EOF a join returns at once and this loop would spin
    try:
        os.killpg(p.pid, signal.SIGKILL)   # whatever the helper left behind holding its stdout
    except ProcessLookupError:
        pass
    p.stdout.close()
    if p.returncode != 0:   # the message never repeats argv: the command may carry a store token
        raise RuntimeError(f"{cmd[0]} exited {p.returncode} for credKey {cam['credKey']!r}")
    pw = b"".join(chunks).decode("utf-8", "replace").rstrip("\r\n")   # keep any spaces the password has
    if not pw:
        raise ValueError(f"{cmd[0]} printed no password for credKey {cam['credKey']!r}")
    for s in (pw, quote(pw, safe="")):
        if s not in SECRETS:
            SECRETS.append(s)
    return pw


class Want:
    """The desired (boxes, w, h); the tuple is replaced whole, so a reader sees one state or the other."""

    def __init__(self, v):
        self.v = v
        self.watch = None   # parse_watch() result, replaced whole; kept off `v` so a watch change never reads as a size change


def parse_watch(d):
    """The control file's watch → {"cls", "rect", "rev"[, "look": True]} or None. ValueError/KeyError/TypeError when invalid."""
    if d is None:
        return None
    cls, rev = d["cls"], d["rev"]
    if cls not in WATCH_CLASSES or type(rev) is not int:
        raise ValueError("watch")
    rect = d.get("rect")
    if rect is not None:
        # exactly four JSON numbers in −1..1, range-checked before float() (a 400-digit integer overflows it)
        if type(rect) is not list or len(rect) != 4 or not all(type(x) in (int, float) and -1 <= x <= 1 for x in rect):
            raise ValueError("watch rect")
        l, t, r, b = (float(x) for x in rect)
        if not (l < r and b < t):
            raise ValueError("watch rect")
        rect = (l, t, r, b)
    spec = {"cls": cls, "rect": rect, "rev": rev}
    if d.get("look") is True:   # only the JSON value true asks for look frames
        spec["look"] = True
    return spec


class Control:
    """Reads the control file every tick and moves `want` to it. Any torn or invalid content is
    skipped; the next tick sees the finished write. Compared as raw bytes so an unchanged file
    costs one small read and no parse."""

    def __init__(self, path, want):
        self.path, self.want, self.applied = path, want, None

    def poll(self):
        try:
            with open(self.path, "rb") as f:
                raw = f.read(4096)
        except OSError:
            return False
        if not raw or raw == self.applied:
            return False
        try:
            d = json.loads(raw)
            if d.get("stop") is True:
                stop.set()   # the mod asks this publisher to end itself; it then reads our output to its end, which is our exit
                return False
            boxes = d["boxes"]
            w, h = (int(x) for x in str(d["size"]).lower().split("x"))
            watch = parse_watch(d.get("watch"))
        except (ValueError, KeyError, TypeError, AttributeError):
            return False
        if boxes not in MODES or not (1 <= w <= MAX_DIM and 1 <= h <= MAX_DIM):
            return False
        self.applied = raw
        self.want.watch = watch
        if self.want.v == (boxes, w, h):
            return False
        self.want.v = (boxes, w, h)
        return True


class Publisher:
    """Writes frames to fresh shm objects. Exactly one stream, the owner, may publish or report;
    ownership moves under the lock, so a stream being retired mid-frame publishes nothing."""

    def __init__(self, tile, look_dir=None):
        self.tile = tile
        self.ns = secrets.token_hex(3)   # per-publisher namespace: two sessions never share a name
        self.last = None                 # (name, monotonic time written)
        self.n = 0
        self.lock = threading.Lock()
        self.owner = None
        self.watch = Watch()
        self.look_dir = look_dir         # where look frames go (main's 0700 directory)
        self.look_file = None            # (path, monotonic time written): the one look frame on disk
        self.look_tmp = None             # the temporary file a worker is writing: registered, so a revocation can delete it
        self.look_trash = set()          # files whose deletion failed: retried on every tick and at exit; nothing new is staged meanwhile
        self.look_worker = None          # the one encode under way
        self.look_void = False           # stopping: nothing pending may still be published
        self.encode = look_png

    def publish(self, stream, frame, w, h):
        with self.lock:
            if self.owner is not stream:
                return False
            return self._publish(frame, w, h)

    def promote(self, stream):
        """Hands publication to `stream` and shows its ready frame at once. False, and nothing
        changes, when the frame is gone (the stream disconnected since the caller looked)."""
        with self.lock:
            frame = stream.ready        # streams clear `ready` under this same lock
            if frame is None:
                return False
            self.owner = stream
            self._watch_out(self.watch.reset(time.monotonic()))   # the new owner starts from no baseline: one arrival never wakes twice
            self._publish(frame, stream.w, stream.h)
            return True

    def _watch_out(self, events):
        """Under self.lock: [("edge"|"wake", record)] in the order they happened."""
        for kind, rec in events:
            emit(tile=self.tile, **{kind: rec})

    def watch_set(self, spec):
        with self.lock:
            if spec != self.watch.spec:
                self._look_revoke()   # the frame was kept for the watch that is going
            self._watch_out(self.watch.set(spec, time.monotonic()))

    def watch_reset(self, stream):
        """A new connection: what happened while it was down is unknown, not absence."""
        with self.lock:
            if self.owner is stream:
                self._watch_out(self.watch.reset(time.monotonic()))

    def watch_feed(self, stream, frames, mono, history=None):
        """One metadata document's frames, from the owner only, checked and emitted under the lock.
        For a watch with look on, the wake's frame is taken from the owner's `history` here, before the wake line
        goes out and under the same owner check: a hand-over or a new watch cannot come between a wake and its frame."""
        with self.lock:
            if self.owner is not stream:
                return
            events = self.watch.feed(frames, mono)
            pinned = []
            for kind, rec in events:
                if kind == "wake" and self.watch.spec.get("look") and history is not None and self.look_dir is not None:
                    frame, cap = history.find(rec["seen_utc_ms"], mono)
                    rec["frame"] = "none" if frame is None else "pinned"
                    if frame is None:
                        rec["miss"] = cap
                    else:
                        pinned.append((frame, cap, rec))
            self._watch_out(events)
            for frame, cap, rec in pinned:
                if self.look_worker is not None and self.look_worker.is_alive():
                    self._look_say(rec["n"], rec["rev"], failed="busy")
                else:
                    self.look_worker = threading.Thread(target=self._look_run, daemon=True,
                                                        args=(frame, rec["rev"], rec["n"], cap, stream.w, stream.h))
                    self.look_worker.start()

    def watch_tick(self):
        """From main's timer, so a silence (a reconnect included) turns unknown even with no stats line."""
        with self.lock:
            self._watch_out(self.watch.tick(time.monotonic()))
            for path in list(self.look_trash):
                self._look_unlink(path)
            if self.look_file is not None and time.monotonic() - self.look_file[1] > LOOK_FILE_S:
                self._look_unlink(self.look_file[0])   # a watch that never wakes again does not keep its last frame
                self.look_file = None

    def _look_say(self, n, rev, **kv):
        """Under self.lock: the look line for wake n, also kept on the last-wake record (stats) while that wake is the newest."""
        look = {"n": n, "rev": rev, **kv}
        if self.watch.last is not None and self.watch.last["n"] == n:
            self.watch.last["look"] = look
        emit(tile=self.tile, look=look)

    def _look_ok(self, rev):
        """Under self.lock: the watch that fired is still the one set, with look on, and the publisher is not stopping."""
        spec = self.watch.spec
        return not self.look_void and spec is not None and spec.get("look") is True and spec["rev"] == rev

    def _look_unlink(self, path):
        """Under self.lock. False when the file is still there: it is then remembered and tried again."""
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        except OSError:
            self.look_trash.add(path)
            return False
        self.look_trash.discard(path)
        return True

    def _look_revoke(self):
        """Under self.lock: the watch changed or the publisher is stopping. The published frame goes now, and so does
        a temporary file a worker is still writing (its commit then finds the watch gone and publishes nothing)."""
        for path in (self.look_file and self.look_file[0], self.look_tmp, *self.look_trash):
            if path:
                self._look_unlink(path)
        self.look_file = None

    def _look_run(self, frame, rev, n, utc, w, h):
        """The worker: encodes off the stream thread and outside the lock; opens its temporary file under the lock,
        and only if the watch that fired is still the one set; writes outside the lock; publishes under the lock on
        the same condition. Whatever goes wrong, no temporary file stays, and there is never a second final file."""
        final = os.path.join(self.look_dir, f"look-{n}.png")   # n: the publisher-wide wake count, never reused
        tmp = final + ".tmp"
        why = data = fd = None
        try:
            data, pw, ph = self.encode(frame)
            del frame
            if pw > w or ph > h:
                raise ValueError(f"the picture is {pw}x{ph}, larger than the {w}x{h} tile")
        except Exception as e:   # the decoder's frame or zlib: the look fails, the video goes on
            why = redact(f"{type(e).__name__}: {e}")
        with self.lock:
            if not self._look_ok(rev):
                return   # revoked while encoding: nothing is written at all
            if why is None and self.look_trash:
                why = "an earlier look frame could not be deleted"
            if why is None:
                try:
                    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    self.look_tmp = tmp
                except OSError as e:
                    why = redact(f"{type(e).__name__}: {e}")
            if why is not None:
                self._look_say(n, rev, failed=why)
                return
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
        except Exception as e:   # the disk
            why = redact(f"{type(e).__name__}: {e}")
        with self.lock:
            self.look_tmp = None
            ok = self._look_ok(rev)   # false after a revocation, which has already deleted the temporary file
            if ok and why is None and self.look_trash:
                why = "an earlier look frame could not be deleted"   # it came due while this one was being written
            if ok and why is None:
                old, self.look_file = self.look_file, None
                if old is not None and not self._look_unlink(old[0]):
                    why = "the previous look frame could not be deleted"   # it is retried every tick; never two final files
                else:
                    try:
                        os.rename(tmp, final)
                        self.look_file = (final, time.monotonic())
                    except OSError as e:
                        why = redact(f"{type(e).__name__}: {e}")
            if self.look_file is None or self.look_file[0] != final:
                self._look_unlink(tmp)
            if ok:
                if why is None:
                    self._look_say(n, rev, bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), w=pw, h=ph, frame_utc_ms=utc)
                else:
                    self._look_say(n, rev, failed=why)

    def _publish(self, frame, w, h):
        if self.last:
            name, t = self.last
            try:
                old = shared_memory.SharedMemory(name=name, track=False)
            except FileNotFoundError:
                old = None
            if old is not None:
                if time.monotonic() - t < STALE_S:
                    old.close()
                    return False            # the terminal has not read it yet: drop this frame
                old.close()
                try:
                    old.unlink()            # never read (pane hidden, blit denied): replace it
                except FileNotFoundError:
                    pass                    # the terminal read it between our open and unlink
        self.n = (self.n + 1) % 100000
        name = f"vc{self.ns}-{self.tile}-{self.n}"   # <= 30 chars with the slash (macOS limit)
        shm = shared_memory.SharedMemory(name=name, create=True, size=len(frame), track=False)
        shm.buf[: len(frame)] = frame
        shm.close()
        self.last = (name, time.monotonic())
        emit(tile=self.tile, shm="/" + name, w=w, h=h)
        return True

    def look_end(self):
        """Stopping: nothing pending may publish and what is on disk goes. The watch spec is unchanged at exit, so
        this, not the spec, is what stops a worker that is still encoding or writing."""
        with self.lock:
            self.look_void = True
            self._look_revoke()

    def cleanup(self):
        self.look_end()
        with self.lock:
            self.owner = None
            if not self.last:
                return
            try:
                s = shared_memory.SharedMemory(name=self.last[0], track=False)
                s.close()
                s.unlink()
            except FileNotFoundError:
                pass
            self.last = None


class Stream(threading.Thread):
    """One camera connection at one size, reconnecting on its own. While it is not the
    Publisher's owner it keeps its newest frame in `ready` (None whenever it is not connected)
    and reports its state as `swap` lines; as owner it publishes and reports normally."""

    def __init__(self, a, cam, want, pub, w, h):
        super().__init__(daemon=True)
        self.a, self.cam, self.want, self.pub, self.w, self.h = a, cam, want, pub, w, h
        self.stop_flag = False
        self.ready = None
        self.stats_due = False   # set by main at promotion: report at once, not at the next second
        self.error = None
        self.done = False

    @property
    def size(self):
        return (self.w, self.h)

    def stopping(self):
        return stopping() or self.stop_flag

    def stop(self):
        self.stop_flag = True

    def sink(self, rgb):
        if self.pub.owner is self:
            self.pub.publish(self, rgb, self.w, self.h)
        else:
            self.ready = rgb

    def clear_ready(self):
        """Not connected: nothing to promote. Under the publisher's lock so promote() cannot read a frame
        that is being withdrawn."""
        with self.pub.lock:
            self.ready = None

    def say(self, watch=None, **kv):
        """A state or stats line, from the owner only; a warming stream's state goes out as `swap`.
        The lock is held through the write so a stream retired mid-call cannot speak after its successor.
        `watch` (stats only): whether this stream can feed the watch; the watch part is read here, after
        the owner check, so it is never a predecessor's."""
        with self.pub.lock:
            if self.pub.owner is self:
                if watch is not None:
                    kv["stats"]["watch"] = self.pub.watch.stats(watch)
                emit(tile=self.a.tile, camera=self.a.camera, ctl=CTL, **kv)
                return
        if "state" in kv:
            emit(tile=self.a.tile, swap={"size": f"{self.w}x{self.h}", **kv})

    def run(self):
        try:
            self.body()
        except Exception as e:   # cred failure, bad registry entry: main reports it
            self.error = redact(f"{type(e).__name__}: {e}")
        finally:
            self.clear_ready()
            self.done = True


# ---------------------------------------------------------------- RTSP + PyAV path

NTP_EPOCH = 2208988800
START = b"\x00\x00\x00\x01"
TT = "{http://www.onvif.org/ver10/schema}"
COLOURS = {"Human": (0, 230, 0), "Vehicle": (255, 160, 0)}   # anything else: white
HOLD_FLOOR_S, HOLD_CAP_S, HOLD_MARGIN_S = 0.6, 1.0, 0.1       # aligned: hold = max lag seen in 30 s + margin, clamped
TCP_CONNECT_S = 3.0                                          # a LAN camera accepts in ms; longer means it is down, and stop must not wait
LIVE_MAX_AGE = 3                                             # live: drop boxes older than this many metadata intervals
STATS_S = 1.0
REARM_S = 10.0   # watch: observed absence before a new arrival wakes. Started from Frigate's VLM watch cooldown; kept after
                 # a 24 h, 5-watch measurement (2026-11-23): person wakes/h were flat from 5 to 20 s
MIN_PRESENT_S = {"Vehicle": 1.0}   # watch: camera-time a presence must last to wake (others: 0). Same measurement: 1493 of
                                   # 1499 vehicle wakes on one camera were analytics flicker shorter than 1 s; half of real
                                   # person visits on another lasted under 1.6 s, so people are not held
WATCH_CLASSES = ("Human", "Vehicle")
LOOK_FILE_S = 30.0   # a look frame is deleted this long after it was written: the mod ends a look 30 s after admitting it
# What one camera may make this process hold. The two numbers are the owner's (2026-11-28), set over what the three lab
# cameras send: exactly one Source value each; at most 29 objects in a frame (a road at morning rush hour, 2026-11-03).
SOURCES_MAX = 4     # analytics Source values taken per connection; frames from any later one are ignored
OBJECTS_MAX = 128   # objects read from one analytics frame; the rest of that frame is ignored


class RtspError(Exception):
    pass


def md5(s):
    return hashlib.md5(s.encode()).hexdigest()


_TOKEN = r"[!#$%&'*+.^_`|~0-9A-Za-z-]+"   # RFC 7230 token
_PARAM = re.compile(rf'[ \t]*({_TOKEN})[ \t]*=[ \t]*(?:"([^"\\\x00-\x1f\x7f]*)"|({_TOKEN}))[ \t]*(?:,|\Z)')


def stale_challenge(head):
    """Mid-session only; setup reads its challenge as it always has. The parameters (names lower-cased) of the first
    `WWW-Authenticate` header that is one MD5 Digest challenge and nothing else, or None. Whatever this cannot read
    whole is not a challenge it answers, and the caller reconnects as before: a second scheme on the line, a name
    twice, an empty unquoted value, a control character or a backslash in a quoted value (an escape would have to be
    undone for the digest and redone for the header). The caller has already refused a head with a folded line."""
    for line in head.split("\r\n")[1:]:
        name, _, value = line.partition(":")
        value = value.strip(" \t")
        if name.lower() != "www-authenticate" or value[:7].lower() != "digest ":
            continue
        out, pos = {}, 6
        while out is not None and pos < len(value):
            m = _PARAM.match(value, pos)
            if not m or m.group(1).lower() in out:
                out = None
            else:
                out[m.group(1).lower()] = m.group(2) if m.group(2) is not None else m.group(3)
                pos = m.end()
        if out and out.get("algorithm", "MD5").upper() == "MD5":
            return out
    return None


class Rtsp:
    """RTSP/1.0 over one TCP socket, RTP/RTCP interleaved on it (RFC 2326 §10.12), MD5 digest.
    One framed reader serves both the responses and the `$`-framed media."""

    HEAD_MAX = 64 * 1024
    BODY_MAX = 1024 * 1024

    def __init__(self, host, user, pw, stopping):
        self.user, self.pw = user, pw
        self.stopping = stopping
        self.sock = socket.create_connection((host, 554), timeout=TCP_CONNECT_S)
        self.sock.settimeout(0.25)   # every blocking read wakes often enough to honour stop (SIGTERM only flips a flag)
        self.buf = b""
        self.cseq = 0
        self.auth = None
        self.session = None
        self.timeout_s = 60
        self.keepalive_at = None
        self.keepalive_method = "GET_PARAMETER"
        self.keepalive_url = None
        self.out = {}    # keepalives not yet answered: CSeq -> (the nonce it went out under, True if it is itself the answer to a stale 401)
        self.sched = 0   # CSeq of the last scheduled keepalive

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def _recv(self, deadline):
        while True:
            if self.stopping():
                raise RtspError("stopping")
            if time.monotonic() > deadline:
                raise socket.timeout("read deadline")
            try:
                data = self.sock.recv(65536)
            except socket.timeout:
                continue
            if not data:
                raise RtspError("connection closed by the camera")
            self.buf += data
            return

    def read(self, timeout):
        """Next item within `timeout` s: ("rtp", channel, packet) or ("rtsp", head, body).
        Nothing is consumed until a whole item is in, so a timeout leaves the framing intact."""
        deadline = time.monotonic() + timeout
        while True:
            if self.buf[:1] == b"$":
                if len(self.buf) >= 4:
                    ch, n = self.buf[1], struct.unpack(">H", self.buf[2:4])[0]
                    if len(self.buf) >= 4 + n:
                        pkt, self.buf = self.buf[4:4 + n], self.buf[4 + n:]
                        return "rtp", ch, pkt
                self._recv(deadline)
                continue
            if self.buf and not b"RTSP/1.0".startswith(self.buf[:8]):
                marks = [i for i in (self.buf.find(b"$"), self.buf.find(b"RTSP/1.0")) if i >= 0]
                self.buf = self.buf[min(marks):] if marks else self.buf[-7:]   # out of sync: skip to the next frame or response, keep a split prefix
                if not marks:
                    self._recv(deadline)
                continue
            end = self.buf.find(b"\r\n\r\n")
            if end < 0:
                if len(self.buf) > self.HEAD_MAX:
                    raise RtspError("RTSP header too long")
                self._recv(deadline)
                continue
            head = self.buf[:end].decode("latin-1")
            m = re.search(r"^content-length:\s*(\d+)", head, re.I | re.M)
            n = int(m.group(1)) if m else 0
            if n > self.BODY_MAX:
                raise RtspError("RTSP body too long")
            if len(self.buf) < end + 4 + n:
                self._recv(deadline)
                continue
            body, self.buf = self.buf[end + 4:end + 4 + n], self.buf[end + 4 + n:]
            return "rtsp", head, body.decode("utf-8", "replace")

    def send(self, method, url, extra=()):
        self.cseq += 1
        lines = [f"{method} {url} RTSP/1.0", f"CSeq: {self.cseq}", "User-Agent: vigil-cameras", *extra]
        if self.session:
            lines.append(f"Session: {self.session}")
        if self.auth:
            realm, nonce = self.auth
            ha1, ha2 = md5(f"{self.user}:{realm}:{self.pw}"), md5(f"{method}:{url}")
            lines.append(f'Authorization: Digest username="{self.user}", realm="{realm}", nonce="{nonce}", '
                         f'uri="{url}", response="{md5(f"{ha1}:{nonce}:{ha2}")}"')
        self.sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())

    def request(self, method, url, extra=()):
        """Setup-phase request: waits for the response (no media flows yet); answers one 401 with digest."""
        for _ in range(2):
            self.send(method, url, extra)
            deadline = time.monotonic() + CONNECT_S   # one budget for the response: interleaved media must not extend it
            while True:
                item = self.read(max(0.0, deadline - time.monotonic()))
                if time.monotonic() > deadline:
                    raise socket.timeout("setup response deadline")   # a response that came in with late media is still late
                if item[0] == "rtsp":
                    break
            _, head, body = item
            status = head.split("\r\n")[0]
            if " 401 " in status and self.auth is None:
                realm, nonce = re.search(r'realm="([^"]*)"', head), re.search(r'nonce="([^"]*)"', head)
                if not realm or not nonce:
                    raise RtspError(f"{method}: 401 without a digest challenge")
                self.auth = (realm.group(1), nonce.group(1))
                continue
            if " 200 " not in status:
                raise RtspError(f"{method}: {status}")
            return head, body
        raise RtspError(f"{method}: digest authentication refused")

    def setup(self, control, channel):
        head, _ = self.request("SETUP", control, [f"Transport: RTP/AVP/TCP;unicast;interleaved={channel}-{channel + 1}"])
        m = re.search(r"^session:\s*([^;\r\n\s]+)(.*)$", head, re.I | re.M)
        if not m:
            raise RtspError("SETUP: no Session header")
        self.session = m.group(1)
        t = re.search(r"timeout\s*=\s*(\d+)", m.group(2), re.I)
        if t:
            self.timeout_s = max(5, int(t.group(1)))

    def play(self, url):
        self.request("PLAY", url, ["Range: npt=now-"])
        self.keepalive_at = time.monotonic() + self.timeout_s / 2

    def keepalive(self, url):
        if self.keepalive_at and time.monotonic() >= self.keepalive_at:
            # the previous scheduled keepalive stays known, older ones are forgotten; a re-sent one stays until it is answered
            self.out = {c: v for c, v in self.out.items() if c >= self.sched or v[1]}
            self.sched = self.cseq + 1
            self._keepalive(url, False)

    def _keepalive(self, url, retry):
        self.keepalive_url = url
        self.send(self.keepalive_method, url)   # the response comes back through read(); see answered()
        self.out[self.cseq] = (self.auth[1] if self.auth else None, retry)
        self.keepalive_at = time.monotonic() + self.timeout_s / 2

    def answered(self, head):
        """A response that arrived mid-stream (keepalive). 405/501 → OPTIONS next time; any other failure → reconnect.
        One exception, see _stale: a keepalive refused only because its nonce expired is sent again."""
        if self._stale(head):
            return
        status = head.split("\r\n")[0]
        if " 200 " in status:
            return
        if (" 405 " in status or " 501 " in status) and self.keepalive_method == "GET_PARAMETER":
            self.keepalive_method = "OPTIONS"
            return
        raise RtspError(f"{self.keepalive_method}: {status}")

    def _stale(self, head):
        """True when `head` is a 401 to a scheduled keepalive still waiting for its answer, whose challenge
        (stale_challenge) says stale=true and offers, for the realm setup answered, a nonce other than the one that
        keepalive went out under (the nonce expired: the P3285 does this 120 s into a session); the keepalive has then
        been sent again under the new nonce, in place of the next scheduled one. A 401 to that second request
        reconnects, and so does a second expiry while the first re-send is still unanswered. Read strictly: a response
        is matched to its request only by exactly one CSeq header, all digits and not continued on the next line; a
        re-send also needs a `401` status code and a head with no folded line at all. Anything else is left to
        answered()."""
        lines = head.split("\r\n")
        folded = [i for i, line in enumerate(lines) if i and line[:1] in (" ", "\t")]   # a continuation belongs to the header above it
        at = [i for i, line in enumerate(lines) if i and line.partition(":")[0].lower() == "cseq"]
        if len(at) != 1 or at[0] + 1 in folded:
            return False
        cseq = lines[at[0]].partition(":")[2].strip(" \t")
        if not re.fullmatch(r"[0-9]+", cseq):
            return False
        try:
            n = int(cseq.lstrip("0") or "0")
        except ValueError:   # more digits than int() converts
            return False
        used, retry = self.out.pop(n, (None, False))   # each request is answered once
        if not re.match(r"RTSP/1\.0 401(?: |\Z)", lines[0]):
            return False
        if retry:
            raise RtspError(f"{self.keepalive_method}: {lines[0]}")
        if used is None or folded or any(r for _, r in self.out.values()):
            return False
        ch = stale_challenge(head)
        if not (ch and ch.get("realm") == self.auth[0] and ch.get("nonce") and ch["nonce"] != used
                and ch.get("stale", "").lower() == "true"):
            return False
        self.auth = (self.auth[0], ch["nonce"])   # never a new realm: the digest stays tied to the one setup answered
        self._keepalive(self.keepalive_url, True)
        return True


def rtp_header(pkt):
    """(marker, seq, payload start, payload end, capture time in ms from the 0xABAC extension or None).
    Raises ValueError on a packet that does not fit its own header."""
    if len(pkt) < 12 or pkt[0] >> 6 != 2:
        raise ValueError("short or non-RTP packet")
    b0, b1 = pkt[0], pkt[1]
    end = len(pkt)
    if b0 & 0x20:                                     # padding: the last byte counts the pad
        end -= pkt[-1]
    p = 12 + 4 * (b0 & 0x0F)
    cap = None
    if (b0 >> 4) & 1:
        if p + 4 > end:
            raise ValueError("extension header beyond the packet")
        eid, el = struct.unpack(">HH", pkt[p:p + 4])
        if p + 4 + 4 * el > end:
            raise ValueError("extension beyond the packet")
        if eid == 0xABAC and el >= 2:
            ns, nf = struct.unpack(">II", pkt[p + 4:p + 12])
            cap = (ns - NTP_EPOCH) * 1000 + (nf * 1000) // 2**32   # floor to the ms; UtcTime is floored the same way
        p += 4 + 4 * el
    if p > end:
        raise ValueError("payload beyond the packet")
    return b1 >> 7, struct.unpack(">H", pkt[2:4])[0], p, end, cap


class H264Depacketizer:
    """RFC 6184 single NAL / STAP-A / FU-A → Annex B access units, closed on the marker bit.
    Starts at the first IDR; any corruption drops the current unit and waits for the next IDR.
    So does a unit that would grow past `au_max` bytes, counting the SDP's parameter sets once it is known they will
    be put in front of it (an IDR while one is awaited); it is dropped before the bytes that would cross are taken, and the rest of it is skipped up to its
    marker. The caller passes the size of one raw 4:2:0 picture at the size it asked for. The largest unit the lab
    cameras sent was 8.7 % of that (2026-11-28). This is a cap chosen with that room, not the standard's: level 4.1,
    which those cameras signal, allows a 15 fps picture of about 3.1 MB (384 × MaxMBPS ÷ fps ÷ MinCR)."""

    def __init__(self, sps_pps, au_max):
        self.sps_pps = sps_pps
        self.au_max = au_max
        self.oversize = 0          # units dropped for their size
        self.skip = False          # dropping the rest of one, up to its marker
        self.seq = None
        self.wait_idr = True
        self._reset()

    class Oversize(Exception):
        pass

    def drop(self):
        """After a packet that could not be read: the unit in progress is abandoned and the next IDR awaited.
        A size drop under way stays under way, and the count stays."""
        self.seq = None
        self._reset(resync=True)

    def _append(self, data):
        prefix = len(self.sps_pps) if self.wait_idr and self.has_idr else 0   # this unit will get the parameter sets in front
        if len(self.au) + len(data) + prefix > self.au_max:
            raise self.Oversize
        self.au += data

    def _reset(self, resync=False):
        self.au = bytearray()
        self.cap = None
        self.has_idr = False
        self.fu = False            # inside a fragmented NAL
        if resync:
            self.wait_idr = True

    def feed(self, pkt):
        m, seq, p, end, cap = rtp_header(pkt)
        if self.seq is not None and seq != (self.seq + 1) & 0xFFFF:
            self._reset(resync=True)
        self.seq = seq
        if self.skip:
            self.skip = not m
            return None
        if self.cap is None:
            self.cap = cap
        d = pkt[p:end]
        if not d:
            return None
        try:
            if self._payload(d) is False:
                return self._reset(resync=True)   # unsupported, truncated or out-of-place packetization
        except self.Oversize:
            self.oversize += 1
            self.skip = not m
            return self._reset(resync=True)
        if not m:
            return None
        au, cap, idr = bytes(self.au), self.cap, self.has_idr
        self._reset()
        if self.wait_idr:
            if not idr:
                return None
            self.wait_idr = False
            au = self.sps_pps + au           # parameter sets from the SDP in front of the first unit
        return au, cap

    def _payload(self, d):
        """One RTP payload into the unit. False when it cannot be part of one."""
        t = d[0] & 0x1F
        if 1 <= t <= 23:
            self.fu = False
            self._nal(d)
        elif t == 24:                        # STAP-A
            self.fu = False
            i = 1
            while i < len(d):
                if i + 2 > len(d):
                    return False
                n = struct.unpack(">H", d[i:i + 2])[0]
                if n == 0 or i + 2 + n > len(d):
                    return False
                self._nal(d[i + 2:i + 2 + n])
                i += 2 + n
        elif t == 28 and len(d) >= 2:        # FU-A
            s, e, ft = d[1] >> 7, (d[1] >> 6) & 1, d[1] & 0x1F
            if s:
                self.fu = True
                self._nal(bytes([(d[0] & 0xE0) | ft]) + d[2:])
            elif self.fu:
                self._append(d[2:])
            else:
                return False                 # continuation without a start
            if e:
                self.fu = False
        else:
            return False
        return True

    def _nal(self, nal):
        if nal and nal[0] & 0x1F == 5:
            self.has_idr = True   # before the size check: from the first IDR slice on, the whole unit is counted with its prefix
        self._append(START + nal)


def utc_ms(s):
    """ONVIF UtcTime "2026-11-01T15:14:58.677116Z" (or with a ±hh:mm offset) → ms since the epoch,
    floored to the ms like the 0xABAC conversion. None when it does not parse."""
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)(?:\.(\d+))?(Z|[+-]\d\d:?\d\d)?$", s.strip())
    if not m:
        return None
    y, mo, d, hh, mm, ss, frac, tz = m.groups()
    try:
        base = calendar.timegm((int(y), int(mo), int(d), int(hh), int(mm), int(ss), 0, 0, 0))
    except (ValueError, OverflowError):
        return None
    if tz and tz != "Z":
        sign = -1 if tz[0] == "-" else 1
        base -= sign * (int(tz[1:3]) * 3600 + int(tz[-2:]) * 60)
    return base * 1000 + int((frac or "0")[:3].ljust(3, "0"))


def _f(v, default):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return default
    return x if math.isfinite(x) else default


def parse_metadata(doc):
    """Every tt:Frame in a metadata document → [(source, utc_ms, [(l, t, r, b, cls), …])], from the first OBJECTS_MAX
    Object elements of each (counted before any is checked). Anything malformed is skipped; nothing here can stop
    the video."""
    out = []
    try:
        root = ET.fromstring(doc)
    except (ET.ParseError, LookupError, ValueError):   # an XML declaration can name an unknown or unusable encoding
        return out
    for fr in root.iter(TT + "Frame"):
        utc = utc_ms(fr.get("UtcTime", ""))
        if utc is None:
            continue
        sx = sy = 1.0
        tx = ty = 0.0
        tr = fr.find(TT + "Transformation")
        if tr is not None:
            t = tr.find(TT + "Translate")
            s = tr.find(TT + "Scale")
            if t is not None:
                tx, ty = _f(t.get("x"), 0.0), _f(t.get("y"), 0.0)
            if s is not None:
                sx, sy = _f(s.get("x"), 1.0), _f(s.get("y"), 1.0)
        objs = []
        for ob in islice(fr.iterfind(TT + "Object"), OBJECTS_MAX):   # its own objects only: iter() would also count every nested frame's, N² for N nested frames
            bb = ob.find(f"./{TT}Appearance/{TT}Shape/{TT}BoundingBox")
            if bb is None:
                continue
            cls = ob.find(f"./{TT}Appearance/{TT}Class/{TT}Type")
            l, t_, r, b = (_f(bb.get(k), None) for k in ("left", "top", "right", "bottom"))
            if None in (l, t_, r, b):
                continue
            box = (l * sx + tx, t_ * sy + ty, r * sx + tx, b * sy + ty)
            if not all(map(math.isfinite, box)):
                continue   # finite parts can multiply out to ±inf (1e308 × 1e308): not a box
            objs.append((*box, (cls.text or "").strip() if cls is not None else ""))
        out.append((fr.get("Source", ""), utc, objs))
    return out


def cap_sources(frames, seen):
    """The frames whose Source is one of the first SOURCES_MAX values this connection has shown; `seen`, a set, grows.
    None when there were frames and every one was from an ignored source: that document is not evidence of
    anything, the camera's document rate included."""
    out = []
    for f in frames:
        if f[0] in seen or len(seen) < SOURCES_MAX:
            seen.add(f[0])
            out.append(f)
    return out if out or not frames else None


def burn(frame, w, h, box, boxes):
    """2 px rectangles into an rgb24 bytearray, clipped to box = (ox, oy, cw, ch), the content
    rectangle inside the letterboxed tile. ONVIF coordinates run −1..1 with y up."""
    ox, oy, cw, ch = box
    xmax, ymax = ox + cw - 1, oy + ch - 1
    for l, t, r, b, cls in boxes:
        l, t, r, b = (max(-1.0, min(1.0, v)) for v in (l, t, r, b))   # off-picture parts clip to the edge; a huge finite value would overflow round()
        colour = bytes(COLOURS.get(cls, (255, 255, 255)))
        xs = sorted((ox + (l + 1) / 2 * cw, ox + (r + 1) / 2 * cw))
        ys = sorted((oy + (1 - t) / 2 * ch, oy + (1 - b) / 2 * ch))
        x0, x1 = (max(ox, min(xmax, int(round(v)))) for v in xs)
        y0, y1 = (max(oy, min(ymax, int(round(v)))) for v in ys)
        if x1 - x0 < 2 or y1 - y0 < 2:
            continue
        row = colour * (x1 - x0 + 1)
        for y in (y0, y0 + 1, y1 - 1, y1):
            o = (y * w + x0) * 3
            frame[o:o + len(row)] = row
        side = colour * 2
        for y in range(y0, y1 + 1):
            o = (y * w) * 3
            frame[o + x0 * 3:o + x0 * 3 + 6] = side
            frame[o + (x1 - 1) * 3:o + (x1 - 1) * 3 + 6] = side


def content_rect(src_w, src_h, w, h):
    """Where a src_w×src_h picture lands inside a w×h tile after scale-to-fit and centre pad."""
    s = min(w / src_w, h / src_h)
    cw, ch = max(1, int(round(src_w * s))), max(1, int(round(src_h * s)))
    return (w - cw) // 2, (h - ch) // 2, cw, ch


class Boxes:
    """Metadata documents keyed (source, utc_ms); joins them to frames by capture time.
    Timestamps match within ±1 ms: the camera writes the same instant into the 0xABAC NTP
    fraction and the UtcTime text, but the two encodings can floor to neighbouring ms."""

    TOL = 1

    def __init__(self, mode):
        self.mode = mode
        self.docs = OrderedDict()          # (source, utc) -> (objs, arrival_mono)
        self.latest = {}                   # source -> (utc, objs, arrival_mono): live mode draws every source still fresh
        self.interval_ms = 100             # between document arrivals, measured
        self.last_arrival = None
        self.frame_arrival = OrderedDict() # cap_ms -> arrival_mono, last ~4 s
        self.lags = deque()                # (mono, lag_s) over the last 30 s
        self.held = 0
        self.unmatched = 0
        self.matched = 0

    def frame_seen(self, cap, mono):
        if cap is None:
            return
        self.frame_arrival[cap] = mono
        while len(self.frame_arrival) > 64:
            self.frame_arrival.popitem(last=False)

    def _near(self, table, key):
        for k in (key, key - self.TOL, key + self.TOL):
            if k in table:
                return k
        return None

    def add(self, frames, mono):
        if self.last_arrival is not None:
            gap = (mono - self.last_arrival) * 1000
            if 0 < gap < 5000:
                self.interval_ms = int(0.8 * self.interval_ms + 0.2 * gap)
        self.last_arrival = mono
        for source, utc, objs in frames:
            self.docs[(source, utc)] = (objs, mono)
            self.latest[source] = (utc, objs, mono)
            k = self._near(self.frame_arrival, utc)
            if k is not None:
                self.lags.append((mono, mono - self.frame_arrival[k]))
                self.matched += 1
            else:
                self.unmatched += 1
        while len(self.docs) > 128:
            self.docs.popitem(last=False)
        cut = mono - 30
        while self.lags and self.lags[0][0] < cut:
            self.lags.popleft()

    def hold_s(self):
        worst = max((l for _, l in self.lags), default=HOLD_FLOOR_S - HOLD_MARGIN_S)
        return min(HOLD_CAP_S, max(HOLD_FLOOR_S, worst + HOLD_MARGIN_S))

    def for_frame(self, cap, mono):
        """(boxes, age_ms, held) for a frame with capture time `cap` published at `mono`.
        age_ms = how far the boxes trail the frame in camera time (frame capture − document time)."""
        if self.mode == "off":
            return [], None, False
        if self.mode == "live":
            fresh = [(utc, objs) for utc, objs, arr in self.latest.values() if (mono - arr) * 1000 <= LIVE_MAX_AGE * self.interval_ms]
            if not fresh:
                return [], None, False
            age = max(cap - utc for utc, _ in fresh) if cap is not None else None
            return [o for _, objs in fresh for o in objs], age, False
        if cap is None:
            return [], None, False
        exact = [v for (src, utc), v in self.docs.items() if abs(utc - cap) <= self.TOL]
        if exact:
            return [o for objs, _ in exact for o in objs], 0, False
        prev = [(utc, v) for (src, utc), v in self.docs.items() if self.TOL < cap - utc <= self.interval_ms + 20]
        if prev:
            self.held += 1
            utc = max(u for u, _ in prev)
            return [o for u, (objs, _) in prev if u == utc for o in objs], cap - utc, True
        return [], None, False


class Watch:
    """Occupancy of one watched class (in an optional rectangle), from analytics documents only.
    unknown → present | clear. A valid frame with an in-zone object is presence; one without is
    observed absence; a metadata silence longer than REARM_S makes it unknown again. A wake is presence
    after at least REARM_S of observed absence that lasts MIN_PRESENT_S of its class in camera time;
    a shorter presence still breaks the absence (it is an edge) but never wakes. From unknown the first frame only sets the baseline,
    so a reset (new connection, promotion, changed watch) never wakes. Every state change is an edge,
    a reset included, so an offline replay never mistakes a broken baseline for continuous absence.
    Methods return [("edge"|"wake", record)] in the order things happened."""

    def __init__(self):
        self.spec = None
        self.n = 0          # wakes, publisher-scoped: never jumps backward across a swap
        self.seq = 0        # edges, so a lost stdout line shows as a gap
        self.last = None    # newest wake under the current spec
        self.k = 0          # wakes under the current spec: the mod counts lost lines from it
        self.state = "unknown"
        self.clear_since = None
        self.arrival = None  # camera utc_ms of a presence that wakes once it has lasted MIN_PRESENT_S
        self.last_doc = None
        self.latest = {}    # source -> (in_zone, arrival_mono): occupancy, expires
        self.hw = {}        # source -> newest utc_ms seen: stale-update guard, outlives occupancy expiry

    def _edge(self, state, mono, utc):
        self.state = state
        self.seq += 1
        return ("edge", {"state": state, "mono_ms": int(mono * 1000), "utc_ms": utc, "seq": self.seq})

    def reset(self, mono):
        edges = [self._edge("unknown", mono, None)] if self.spec is not None and self.state != "unknown" else []
        self.state = "unknown"
        self.clear_since = None
        self.arrival = None
        self.last_doc = None
        self.latest = {}
        self.hw = {}
        return edges

    def set(self, spec, mono):
        if spec == self.spec:
            return []
        events = self.reset(mono)
        self.spec = spec
        self.last = None
        self.k = 0
        return events

    def tick(self, mono):
        """Metadata silence longer than REARM_S → unknown (checked once a second by the owner)."""
        if self.spec is None or self.state == "unknown" or self.last_doc is None or mono - self.last_doc <= REARM_S:
            return []
        self.latest.clear()
        self.clear_since = None
        self.arrival = None
        return [self._edge("unknown", mono, None)]

    def _held(self, u):
        """The pending arrival wakes once it has been present MIN_PRESENT_S of its class (camera time)."""
        if self.arrival is None or u - self.arrival < MIN_PRESENT_S.get(self.spec["cls"], 0.0) * 1000:
            return []
        self.n += 1
        self.k += 1
        self.last = {"cls": self.spec["cls"], "rev": self.spec["rev"], "n": self.n, "k": self.k, "utc_ms": self.arrival,
                     "seen_utc_ms": u}   # the sample showing the class in the zone that fired it: the arrival itself, or the one completing the hold
        self.arrival = None
        return [("wake", self.last)]

    def in_zone(self, obj):
        l, t, r, b, cls = obj
        if cls != self.spec["cls"]:
            return False
        xmin, xmax = sorted((l, r))   # a Transformation can flip either axis
        ymin, ymax = sorted((t, b))
        if xmin == xmax or ymin == ymax:
            return False
        rect = self.spec["rect"]
        if rect is None:
            return True
        fx, fy = (xmin + xmax) / 2, ymin   # foot point, y up
        rl, rt, rr, rb = rect
        return rl <= fx <= rr and rb <= fy <= rt

    def feed(self, frames, mono):
        """One document's frames, applied in camera-time order (frames sharing a time together)."""
        if self.spec is None:
            return []
        events = self.tick(mono)
        groups = {}
        for source, u, objs in frames:
            if u > self.hw.get(source, -1):
                groups.setdefault(u, []).append((source, u, objs))
        if not groups:
            return events   # malformed or stale: not evidence either way
        self.last_doc = mono
        for u in sorted(groups):
            seen = False   # a frame at u itself shows the class in zone: only that can complete a hold
            for source, _, objs in groups[u]:
                self.hw[source] = u
                self.latest[source] = (any(self.in_zone(o) for o in objs), mono)
                seen = seen or self.latest[source][0]
            for src in [k for k, v in self.latest.items() if mono - v[1] > REARM_S]:
                del self.latest[src]   # a source that went quiet stops holding presence
            present = any(v[0] for v in self.latest.values())
            if present and self.state != "present":
                if self.state == "clear" and mono - self.clear_since >= REARM_S:
                    self.arrival = u
                self.clear_since = None
                events += self._held(u) if seen else []   # no hold for this class: the wake comes before its edge
                events.append(self._edge("present", mono, u))
            elif present:
                events += self._held(u) if seen else []
            elif self.state != "clear":
                self.arrival = None
                self.clear_since = mono
                events.append(self._edge("clear", mono, u))
        return events

    def stats(self, available, mono=None):
        if self.spec is None:
            return None
        mono = time.monotonic() if mono is None else mono
        silent = self.last_doc is not None and mono - self.last_doc > REARM_S   # tick() has not run yet: the next arrival is only a baseline
        if not available:
            state = "unavailable"
        elif self.state == "unknown" or silent:
            state = "waiting"
        else:
            state = "on"
        armed = state == "on" and (self.arrival is not None or (self.state == "clear" and self.clear_since is not None and mono - self.clear_since >= REARM_S))
        return {"state": state, "armed": armed, "cls": self.spec["cls"], "rev": self.spec["rev"], "wakes": self.n, "last": self.last}


class LookHistory:
    """The decoder's last pictures, for a watch with look on: (capture ms, frame, monotonic time decoded). The stream
    hands `keep` the watch it is asked for on every pass, and None when it disconnects: pictures are kept only while
    that watch has look on. One larger than the tile in either dimension is never kept (a camera that sends more
    than it was asked for gets no look at that size). A picture leaves when it was decoded more than HOLD_CAP_S ago
    (checked on every pass, so a stalled video releases them and cannot serve an old one) and the list never holds
    more than `most`.
    `tol_ms` is one video frame interval: the analytics run on their own clock (10 a second against 15 pictures on
    the lab cameras; on a road at night one sample in three fell on a picture's own millisecond, 2026-11-28), so
    the picture for a sample is the one captured nearest to it, and none if that is further than one interval."""

    def __init__(self, most, tol_ms, w, h):
        self.most = most
        self.tol_ms = tol_ms
        self.w, self.h = w, h
        self.frames = deque()
        self.on = False

    def keep(self, spec, mono):
        self.on = spec is not None and spec.get("look") is True
        if not self.on:
            self.frames.clear()
        self._age(mono)

    def offer(self, frame, mono):
        """A decoded picture, with its own capture time in `pts` (0 for a unit that carried none)."""
        self.add(frame.pts if frame.width <= self.w and frame.height <= self.h else None, frame, mono)

    def _age(self, mono):
        while self.frames and mono - self.frames[0][2] > HOLD_CAP_S:
            self.frames.popleft()

    def add(self, cap, frame, mono):
        """`cap` is the returned picture's own capture time; one without (None or 0) can never be matched, so is not kept."""
        if self.on and cap:
            self.frames.append((cap, frame, mono))
            while len(self.frames) > self.most:
                self.frames.popleft()
        self._age(mono)

    def find(self, seen, mono):
        """(frame, its capture ms) for the picture captured nearest `seen`, the earlier of two equally near; or
        (None, why) when none is within tol_ms: `empty` (no timed picture in the last HOLD_CAP_S), `left` (the
        sample is older than every kept picture), `early` (newer: its picture is not decoded yet), `gap` (between
        two). Capture times are taken as they are, whatever order they arrived in."""
        self._age(mono)
        if not self.frames:
            return None, "empty"
        cap, frame = min(((c, f) for c, f, _ in self.frames), key=lambda x: (abs(x[0] - seen), x[0]))
        if abs(cap - seen) <= self.tol_ms:
            return frame, cap
        caps = [c for c, _, _ in self.frames]
        return None, "left" if seen < min(caps) else "early" if seen > max(caps) else "gap"


def look_png(frame):
    """A decoded av.VideoFrame → (PNG bytes, width, height): the whole picture as decoded, no padding, no boxes.
    zlib level 1: 7.8 ms at 640×360 and 22.3 ms at 1280×720 on a night frame (2026-11-28)."""
    pic = frame.reformat(format="rgb24")
    plane = pic.planes[0]
    w, h, ls = pic.width, pic.height, plane.line_size
    src = bytes(plane)
    raw = b"".join(b"\x00" + src[y * ls:y * ls + w * 3] for y in range(h))

    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 1)) + chunk(b"IEND", b"")), w, h


def sdp_tracks(sdp, base):
    """[(media, control_url)] per m= section, controls resolved against the DESCRIBE base (RFC 2326 C.1.1)."""
    out = []
    for section in re.split(r"^(?=m=)", sdp, flags=re.M)[1:]:
        media = re.match(r"m=(\w+) ", section)
        ctrl = re.search(r"^a=control:(\S+)", section, re.M)
        if media and ctrl:
            out.append((media.group(1), urljoin(base, ctrl.group(1))))
    return out


IDENTITY = "1.000000,0.000000,0.000000;0.000000,1.000000,0.000000;0.000000,0.000000,1.000000"
META_MAX = 1024 * 1024


class RtspStream(Stream):
    def __init__(self, *args, av):
        super().__init__(*args)
        self.av = av
        self.skip_meta = False   # a metadata SETUP the camera refused: the next connection runs video-only

    def body(self):
        a, cam, w, h, av = self.a, self.cam, self.w, self.h, self.av
        host = urlsplit(cam["base"]).hostname
        size = w * h * 3
        attempt = 0
        while not self.stopping():
            self.clear_ready()
            pw = password(cam, self.stopping)
            if self.stopping():
                break
            self.say(state="connecting", attempt=attempt)
            errors = deque(maxlen=5)
            rtsp = None
            live = False
            history = self.history = LookHistory(2 * a.fps, 1000 // max(1, a.fps), w, h)   # per connection; the same ceiling as the aligned hold
            try:
                rtsp = Rtsp(host, cam["user"], pw, self.stopping)
                del pw
                url = f"rtsp://{host}/axis-media/media.amp?camera=1&videocodec=h264&resolution={w}x{h}&fps={a.fps}&audio=0&analytics=polygon&onvifreplayext=1"
                head, sdp = rtsp.request("DESCRIBE", url, ["Accept: application/sdp"])
                cb = re.search(r"^content-base:\s*(\S+)", head, re.I | re.M)
                tracks = dict(sdp_tracks(sdp, cb.group(1) if cb else url))
                if "video" not in tracks:
                    raise RtspError("no video track in the SDP")
                transform = re.search(r"^a=transform:(\S+)", sdp, re.M)
                boxes_ok = transform is None or transform.group(1) == IDENTITY
                note = None
                if not boxes_ok:
                    note = "non-identity a=transform in the SDP; boxes off"
                m = re.search(r"sprop-parameter-sets=([^;\s]+)", sdp)
                try:
                    sps_pps = b"".join(START + base64.b64decode(x) for x in m.group(1).split(",")) if m else b""
                except ValueError:
                    sps_pps = b""
                vch, mch = 0, 2
                rtsp.setup(tracks["video"], vch)
                skip_meta, self.skip_meta = self.skip_meta, False   # one-shot: the attempt after a failed metadata SETUP runs video-only
                if skip_meta:
                    boxes_ok = False
                    note = "metadata SETUP failed last time; boxes off"
                elif "application" in tracks:
                    try:
                        rtsp.setup(tracks["application"], mch)
                    except (RtspError, OSError) as e:   # refused, or timed out: either way the video must not wait on it
                        self.skip_meta = True
                        raise RtspError(f"metadata SETUP {type(e).__name__}: {e}; retrying video-only") from None
                else:
                    boxes_ok = False
                    note = "no metadata track; boxes off"
                if note:
                    errors.append(note)
                rtsp.play(url)
                self.pub.watch_reset(self)

                ctx = av.CodecContext.create("h264", "r")
                ctx.flags |= av.codec.context.Flags.low_delay
                ctx.thread_type = "SLICE"
                au_max = w * h * 3 // 2
                depack = H264Depacketizer(sps_pps, au_max)
                meta = bytearray()
                sources = set()
                mode = self.want.v[0]
                boxes = Boxes(mode)
                hold = deque()                      # aligned: (rgb bytearray, cap, arrival_mono)
                rect = None
                last = time.monotonic()
                stats_at = last + STATS_S
                objects = age = 0
                bad = 0

                def publish(rgb, cap):
                    nonlocal objects, age
                    objs, age_ms, _ = (boxes.for_frame(cap, time.monotonic()) if boxes_ok else ([], None, False))
                    if objs:
                        burn(rgb, w, h, rect[:4], objs)
                    objects, age = len(objs), age_ms
                    self.sink(rgb)

                while not self.stopping():
                    history.keep(self.want.watch, time.monotonic())
                    want_mode = self.want.v[0]
                    if want_mode != mode:
                        if mode == "aligned":
                            hold.clear()            # aligned → live/off: the picture jumps forward by the hold time
                        mode = boxes.mode = want_mode   # live → aligned: the picture pauses while the hold fills
                        if mode == "off":
                            objects, age = 0, None
                        self.stats_due = True
                    try:
                        item = rtsp.read(0.25)
                    except socket.timeout:
                        item = None
                    now = time.monotonic()
                    if item is not None and item[0] == "rtsp":
                        rtsp.answered(item[1])
                    elif item is not None:
                        _, ch, pkt = item
                        try:
                            if ch == vch:
                                r = depack.feed(pkt)
                            elif ch == mch:
                                r = None
                                m_, _, p, end, _ = rtp_header(pkt)
                                meta += pkt[p:end]
                                if len(meta) > META_MAX:
                                    meta.clear()
                                elif m_:
                                    doc = bytes(meta)
                                    meta.clear()               # before parsing, so a document that raises cannot stay at the front of the buffer
                                    try:
                                        frames_ = cap_sources(parse_metadata(doc), sources)
                                    finally:
                                        del doc                # up to META_MAX: not kept alive through a metadata silence
                                    if frames_ is not None:
                                        boxes.add(frames_, now)   # fed in every mode, so a flip to live or aligned has boxes at once
                                        if boxes_ok:
                                            self.pub.watch_feed(self, frames_, now, history)   # boxes_ok false = coordinates unusable
                            else:
                                r = None               # RTCP
                        except (ValueError, struct.error, IndexError):
                            bad += 1                   # one malformed packet: drop it, keep the stream
                            r = None
                            if ch == vch:
                                depack.drop()
                        if r is not None:
                            au, cap = r
                            boxes.frame_seen(cap, now)
                            pkt_ = av.Packet(au)
                            pkt_.pts = pkt_.dts = cap if cap is not None else 0
                            try:
                                frames = ctx.decode(pkt_)
                            except av.error.InvalidDataError:
                                frames = []
                            for f in frames:
                                history.offer(f, now)   # the decoder's own picture, before the tile conversion and the boxes
                                if rect is None or (f.width, f.height) != rect[4:]:
                                    rect = content_rect(f.width, f.height, w, h) + (f.width, f.height)
                                ox, oy, cw, ch_ = rect[:4]
                                pic = f.reformat(width=cw, height=ch_, format="rgb24")
                                plane = pic.planes[0]
                                if cw == w and ch_ == h and plane.line_size == w * 3:
                                    rgb = bytearray(plane)
                                else:
                                    rgb = bytearray(size)
                                    src = bytes(plane)
                                    ls = plane.line_size
                                    for y in range(ch_):
                                        o = ((oy + y) * w + ox) * 3
                                        rgb[o:o + cw * 3] = src[y * ls:y * ls + cw * 3]
                                last = now
                                if not live:
                                    live = True
                                    attempt = 0
                                    self.say(state="live")
                                    self.stats_due = True   # the header's watch part is from before the reconnect until the next stats line
                                if mode == "aligned" and boxes_ok:
                                    hold.append((rgb, f.pts if cap is not None else None, now))
                                    while len(hold) > 2 * a.fps:   # a hold past 2 s means the terminal or decoder is behind: drop the oldest
                                        hold.popleft()
                                else:
                                    publish(rgb, cap)
                    while hold and now >= hold[0][2] + boxes.hold_s():
                        rgb, cap, _ = hold.popleft()
                        publish(rgb, cap)       # Publisher drops what the terminal has not read
                    limit = STALL_S if live else CONNECT_S
                    if now - last > limit:
                        errors.append(f"no frame for {limit:.0f}s" + (f"; {depack.oversize} access units over {au_max} bytes dropped" if depack.oversize else ""))
                        break
                    rtsp.keepalive(url)
                    if live and (now >= stats_at or self.stats_due):
                        stats_at = now + STATS_S
                        self.stats_due = False
                        self.say(watch=boxes_ok, stats={"boxes": mode if boxes_ok else "off", "objects": objects, "box_age_ms": age,
                                        "held": boxes.held, "matched": boxes.matched, "unmatched": boxes.unmatched, "bad_packets": bad,
                                        "meta_lag_ms": int(max(l for _, l in boxes.lags) * 1000) if boxes.lags else None,
                                        "hold_ms": int(boxes.hold_s() * 1000) if mode == "aligned" and boxes_ok else 0,
                                        "size": f"{rect[4]}x{rect[5]}" if rect else None,
                                        **({"note": note} if note else {})})
            except Exception as e:   # RTSP, socket, decoder or a bug: the tile reconnects rather than dies
                errors.append(redact(f"{type(e).__name__}: {e}"))
            finally:
                history.keep(None, 0.0)   # nothing of this connection's is kept through the backoff
                if rtsp is not None:
                    rtsp.close()
                self.clear_ready()
            if self.stopping():
                break
            delay = BACKOFF[min(attempt, len(BACKOFF) - 1)]
            attempt += 1
            self.say(state="reconnecting", attempt=attempt, delay=delay, error=redact("; ".join(errors)))
            pause(delay, self.stopping)


# ---------------------------------------------------------------- main: control file + swaps

def main():
    global CTL
    ap = argparse.ArgumentParser()
    ap.add_argument("--camera", required=True)
    ap.add_argument("--tile", type=int, default=0)
    ap.add_argument("--size", default="640x360")
    ap.add_argument("--fps", type=int, default=15)
    ap.add_argument("--boxes", choices=MODES, default="off")
    a = ap.parse_args()
    w, h = (int(x) for x in a.size.lower().split("x"))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))   # the password lives in this process: never in a core file
    tmp = tempfile.mkdtemp(prefix="campub-")           # 0700 under the per-user TMPDIR; names never come from the registry
    CTL = os.path.join(tmp, "ctl.json")
    os.close(os.open(CTL, os.O_WRONLY | os.O_CREAT, 0o600))
    emit(tile=a.tile, camera=a.camera, state="starting", ctl=CTL, pid=os.getpid())   # first: where to write to it, and which process it is
    want = Want((a.boxes, w, h))
    pub = Publisher(a.tile, tmp)
    threads = []
    try:
        with open(REGISTRY) as f:
            cam = json.load(f)[a.camera]
        try:
            import av
        except ImportError:
            raise RuntimeError("PyAV not installed (pip3 install av)") from None

        def make(sw, sh):
            t = RtspStream(a, cam, want, pub, sw, sh, av=av)
            threads.append(t)
            return t

        owner = make(w, h)
        pub.owner = owner       # before start(): its first "connecting" must be a state line, not a swap line
        owner.start()
        control = Control(CTL, want)
        pending = None
        failed_size = None      # a size the camera would not serve: not tried again until the request changes
        last_want = want.v[1:]
        while not stopping():
            control.poll()
            pub.watch_set(want.watch)
            pub.watch_tick()
            want_size = want.v[1:]
            if want_size != last_want:
                last_want = want_size
                failed_size = None
            if pending is not None and pending.size != want_size:
                pending.stop()      # the request moved on before this one was ready
                emit(tile=a.tile, swap={"size": "%dx%d" % pending.size, "state": "cancelled"})
                pending = None
            if pending is None and want_size != owner.size and want_size != failed_size:
                pending = make(*want_size)
                pending.start()
                emit(tile=a.tile, swap={"size": "%dx%d" % want_size, "state": "starting"})
            if pending is not None and pending.done:
                emit(tile=a.tile, swap={"size": "%dx%d" % pending.size, "state": "error", "error": pending.error})
                failed_size = pending.size
                pending = None
            elif pending is not None and pending.ready is not None and pub.promote(pending):
                # promote() moved ownership under the lock; False means the frame vanished first (disconnect) and the newcomer waits on
                emit(tile=a.tile, swap={"size": "%dx%d" % pending.size, "state": "done"})
                owner.stop()
                owner = pending
                pending = None
                owner.say(state="live")
                owner.stats_due = True
            if owner.done:
                if owner.error:
                    emit(tile=a.tile, camera=a.camera, state="error", error=owner.error)   # no ctl: the directory is removed next
                break
            threads[:] = [t for t in threads if t.is_alive() or t is owner or t is pending]
            time.sleep(TICK_S)
    except Exception as e:  # bad registry entry, unreadable registry: say so, then clean up
        emit(tile=a.tile, camera=a.camera, state="error", error=redact(f"{type(e).__name__}: {e}"))
    finally:
        pub.look_end()   # first: from here no look frame is written or left, however long the streams take to stop
        for t in threads:
            t.stop()
        for t in threads:
            t.join(2 * TICK_S + TCP_CONNECT_S)   # a stream wakes every 0.25 s; a connect attempt within 3 s; daemon threads die with us past that
        pub.cleanup()
        if pub.look_worker is not None:
            pub.look_worker.join(2 * TICK_S + TCP_CONNECT_S)   # it sees look_void and removes its own temporary file
        try:
            for name in os.listdir(tmp):
                os.unlink(os.path.join(tmp, name))
            os.rmdir(tmp)
        except OSError:
            pass   # the OS reaps the rest
        emit(tile=a.tile, camera=a.camera, state="stopped")


if __name__ == "__main__":
    main()
