"""gphoto2 USB link, capture trigger, and camera log."""
from __future__ import annotations

import os
import re
import select
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .config import TETHER_DIR, TETHER_INBOX

_tether_status = {
    "installed": False,
    "running": False,
    "ready": False,
    "message": "Camera tether is starting.",
}

_tether_proc: subprocess.Popen | None = None

_tether_lock = threading.Lock()

_camera_lock = threading.Lock()

_camera_controls: dict[str, dict] = {}

_camera_queue: list[tuple[str, str]] = []

_release_choices: list[str] = []

_needs_reset = False

_last_reset = 0.0

_session_started = 0.0

_reconnect_after = 0.0

_fast_drops = 0

_canon_since = 0.0

_await_frame = False

_trigger_state = "idle"

CAMERA_LOG = TETHER_DIR / "camera.log"

# The first name that answers is the one this camera uses.
CAMERA_FIELDS = (
    ("aperture", "Aperture", ("aperture", "f-number")),
    ("shutter", "Shutter speed", ("shutterspeed", "shutter-speed")),
    ("iso", "ISO", ("iso",)),
    ("compensation", "Exposure", ("exposurecompensation",)),
    ("whitebalance", "White balance", ("whitebalance",)),
)

_camera_log_lock = threading.Lock()

_camera_log_state = {"key": "", "at": 0.0}

def camera_log(event: str, detail: str = "", *, once: bool = False) -> None:
    """Append one camera-link line. Repeated idle states stay quiet."""
    detail = " ".join(str(detail or "").split())
    if len(detail) > 360:
        detail = detail[:360]
    key = f"{event}|{detail}"
    now = time.time()
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"{stamp}  {event}" + (f"  {detail}" if detail else "") + "\n"
    with _camera_log_lock:
        if once and key == _camera_log_state.get("key") and now - float(_camera_log_state.get("at") or 0) < 120:
            return
        _camera_log_state["key"] = key
        _camera_log_state["at"] = now
        try:
            TETHER_DIR.mkdir(parents=True, exist_ok=True)
            with CAMERA_LOG.open("a", encoding="utf-8") as handle:
                handle.write(line)
            if CAMERA_LOG.stat().st_size > 400_000:
                kept = CAMERA_LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-1500:]
                CAMERA_LOG.write_text("\n".join(kept) + "\n", encoding="utf-8")
        except OSError:
            return

def camera_log_tail(limit: int = 14) -> list[str]:
    if not CAMERA_LOG.is_file():
        return []
    try:
        lines = CAMERA_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return lines[-limit:]

def gphoto_snippet(text: str) -> str:
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.endswith("/>") or stripped.startswith("gphoto2:"):
            continue
        lines.append(stripped)
    return " | ".join(lines[-4:])[:360]

class CameraLinkError(RuntimeError):
    pass

def camera_status() -> dict:
    with _camera_lock:
        controls = [
            {
                "id": item["id"],
                "label": item["label"],
                "current": item["current"],
                "choices": item["choices"],
                "readonly": item["readonly"],
            }
            for item in _camera_controls.values()
        ]
    status = dict(_tether_status)
    status["controls"] = controls
    status["trigger"] = _trigger_state
    status["log"] = camera_log_tail()
    return status

def queue_camera_setting(control_id: str, value: str) -> None:
    value = str(value or "").strip()
    if not value or "\n" in value or "\r" in value:
        raise ValueError("Pick one of the camera's values.")
    with _camera_lock:
        item = _camera_controls.get(control_id)
        if not item:
            raise ValueError("That control is not on this camera.")
        if item.get("readonly"):
            raise ValueError("The camera has that control locked.")
        if value not in item.get("choices", []):
            raise ValueError("That value is not one the camera offered.")
        key = item["key"]
        item["current"] = value
        _camera_queue.append((key, value))

def queue_camera_trigger() -> None:
    global _trigger_state
    if not _tether_status.get("running"):
        raise ValueError("The camera is not tethered.")
    with _camera_lock:
        if _trigger_state == "firing":
            return
        _trigger_state = "firing"
        _camera_queue.append(("__trigger__", ""))

def read_shell_until_prompt(proc: subprocess.Popen, timeout: float) -> str:
    data = bytearray()
    deadline = time.time() + timeout
    stream = proc.stdout
    if stream is None:
        raise CameraLinkError("The camera stopped answering.")
    while time.time() < deadline:
        if proc.poll() is not None and not data:
            break
        ready, _, _ = select.select([stream], [], [], 0.2)
        if not ready:
            continue
        chunk = os.read(stream.fileno(), 8192)
        if not chunk:
            break
        data.extend(chunk)
        if data.endswith(b"/> ") or data.endswith(b"/>"):
            return data.decode("utf-8", errors="replace")
    text = data.decode("utf-8", errors="replace")
    if text.rstrip().endswith("/>"):
        return text
    snippet = " ".join(text.split())[:180]
    raise CameraLinkError("The camera stopped answering." + (f" {snippet}" if snippet else ""))

def link_error(text: str) -> str | None:
    """busy means the port is claimed. dropped means this session died and a new one can open."""
    lowered = text.lower()
    if "could not claim" in lowered or "device busy" in lowered or "i/o in progress" in lowered:
        return "busy"
    if (
        "0x02f9" in lowered
        or "ptp no device" in lowered
        or "could not find the requested device" in lowered
        or "no camera found" in lowered
    ):
        return "dropped"
    return None

def link_message(kind: str) -> str:
    if kind == "busy":
        return "The camera is busy. Reconnecting it."
    return "The camera dropped the tether. Reconnecting."

def shell_command(proc: subprocess.Popen, command: str, timeout: float) -> str:
    if proc.stdin is None or proc.poll() is not None:
        raise CameraLinkError("The camera stopped answering.")
    try:
        proc.stdin.write((command + "\n").encode())
        proc.stdin.flush()
    except (BrokenPipeError, OSError) as err:
        raise CameraLinkError("The camera stopped answering.") from err
    try:
        text = read_shell_until_prompt(proc, timeout)
    except CameraLinkError as err:
        camera_log("silent", f"{command}: {err}")
        raise
    failure = link_error(text)
    if failure:
        camera_log(failure, f"{command}: {gphoto_snippet(text) or failure}")
        raise CameraLinkError(link_message(failure))
    return text

def parse_camera_config(text: str) -> dict | None:
    if "*** Error" in text or "Could not claim" in text:
        return None
    current = ""
    choices: list[str] = []
    readonly = False
    label = ""
    kind = ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Label:"):
            label = line.split(":", 1)[1].strip()
        elif line.startswith("Readonly:"):
            readonly = line.split(":", 1)[1].strip() == "1"
        elif line.startswith("Type:"):
            kind = line.split(":", 1)[1].strip().upper()
        elif line.startswith("Current:"):
            current = line.split(":", 1)[1].strip()
        elif line.startswith("Choice:"):
            rest = line.split(":", 1)[1].strip()
            parts = rest.split(" ", 1)
            if len(parts) == 2 and parts[1].strip():
                choices.append(parts[1].strip())
    if kind not in {"RADIO", "MENU"} or not choices or not current:
        return None
    if current not in choices:
        choices.insert(0, current)
    return {"label": label, "current": current, "choices": choices, "readonly": readonly}

def discover_camera_controls(proc: subprocess.Popen) -> None:
    found: dict[str, dict] = {}
    for control_id, label, keys in CAMERA_FIELDS:
        for key in keys:
            text = shell_command(proc, f"get-config {key}", 12)
            parsed = parse_camera_config(text)
            if not parsed:
                continue
            found[control_id] = {
                "id": control_id,
                "key": key,
                "label": label,
                "current": parsed["current"],
                "choices": parsed["choices"],
                "readonly": parsed["readonly"],
            }
            break
    with _camera_lock:
        _camera_controls.clear()
        _camera_controls.update(found)

def mark_trigger(state: str, message: str) -> None:
    global _trigger_state
    _trigger_state = state
    _tether_status["message"] = message

def fire_camera(proc: subprocess.Popen) -> None:
    global _await_frame
    # Live choices on this R7 are Press Full AF and Release Full. Immediate is
    # not one of them, and that call sits on Firing until it times out.
    try:
        text = shell_command(proc, "set-config eosremoterelease=Press Full AF", 12)
        if "*** Error" not in text and "Timeout" not in text:
            text += "\n" + shell_command(proc, "set-config eosremoterelease=Release Full", 8)
    except CameraLinkError:
        mark_trigger("failed", "The shutter did not fire.")
        camera_log("trigger", "The shutter did not fire.")
        raise
    if "*** Error" in text or "Could not claim" in text or "Timeout" in text:
        mark_trigger("failed", "The shutter did not fire.")
        camera_log("trigger", gphoto_snippet(text) or "The shutter did not fire.")
        return
    _await_frame = True
    mark_trigger("fired", "Triggered.")

def apply_camera_queue(proc: subprocess.Popen) -> None:
    with _camera_lock:
        job = _camera_queue.pop(0) if _camera_queue else None
    if not job:
        return
    key, value = job
    if key == "__trigger__":
        fire_camera(proc)
        return
    text = shell_command(proc, f"set-config {key}={value}", 12)
    if "*** Error" in text or "Could not claim" in text:
        _tether_status["message"] = "The camera did not take that setting."
        camera_log("setting", f"{key}={value}: {gphoto_snippet(text) or 'rejected'}")
        return
    # Read it back so a rejected value does not stay on the page.
    checked = parse_camera_config(shell_command(proc, f"get-config {key}", 12))
    if not checked:
        return
    with _camera_lock:
        for item in _camera_controls.values():
            if item.get("key") == key:
                item["current"] = checked["current"]
                item["choices"] = checked["choices"]
                item["readonly"] = checked["readonly"]

def canon_present_seconds() -> float:
    """How long the Canon has stayed on the bus. Zero gphoto calls, so a starting body is left alone."""
    global _canon_since
    present = False
    root = Path("/sys/bus/usb/devices")
    if root.is_dir():
        for node in root.iterdir():
            try:
                if (node / "idVendor").read_text().strip().lower() != "04a9":
                    continue
                present = True
                control = node / "power" / "control"
                if control.is_file() and control.read_text().strip() != "on":
                    control.write_text("on")
            except OSError:
                continue
    now = time.time()
    if not present:
        _canon_since = 0.0
        return 0.0
    if not _canon_since:
        _canon_since = now
        camera_log("settle", "Camera is on USB. Waiting until it finishes starting.")
    return now - _canon_since

def mark_camera_down(proc: subprocess.Popen, message: str, reset: bool) -> None:
    global _needs_reset, _reconnect_after, _fast_drops
    if proc is not _tether_proc:
        return
    if reset:
        _needs_reset = True
    held = time.time() - _session_started if _session_started else 999.0
    if held < 15:
        _fast_drops += 1
        delay = min(30, 8 * _fast_drops)
    else:
        _fast_drops = 0
        delay = 2
    _reconnect_after = time.time() + delay
    _tether_status["running"] = False
    _tether_status["ready"] = False
    _tether_status["message"] = "The camera left USB. Waiting for it to finish starting."
    extra = " Will reset the USB link." if reset else ""
    camera_log("down", f"{message[:200]}{extra} Waiting {delay}s before another connect.")
    stop_tether_proc()

def camera_shell_loop(proc: subprocess.Popen, summary: str) -> None:
    try:
        try:
            hello = read_shell_until_prompt(proc, 15)
        except CameraLinkError as err:
            camera_log("silent", f"open: {err}")
            raise
        failure = link_error(hello)
        if failure:
            camera_log(failure, f"open: {gphoto_snippet(hello) or failure}")
            raise CameraLinkError(link_message(failure))
        global _session_started, _fast_drops, _await_frame
        _session_started = time.time()
        _tether_status["running"] = True
        _tether_status["ready"] = True
        _tether_status["message"] = summary
        camera_log("tethered", summary)
        _fast_drops = 0
        # One event at a time returns immediately on a Canon and keeps the body
        # on Busy until it drops USB. An exact two-second wait still downloads
        # a new frame and leaves room for Trigger.
        next_discover = time.time() + 30
        while proc.poll() is None and proc is _tether_proc:
            apply_camera_queue(proc)
            if proc.poll() is not None or proc is not _tether_proc:
                break
            if time.time() >= next_discover and not _camera_queue:
                discover_camera_controls(proc)
                if not _camera_controls:
                    camera_log("controls", "Aperture is not available in this mode.", once=True)
                next_discover = time.time() + 180
            if _await_frame:
                _await_frame = False
                shell_command(proc, "wait-event-and-download 8s", 16)
            else:
                shell_command(proc, "wait-event-and-download 2s", 8)
    except CameraLinkError as err:
        # A dropped session can open again. Resetting USB is what puts Busy
        # and the charge screen on the Canon, so that stays for a real claim fight.
        mark_camera_down(proc, str(err), reset="busy" in str(err).lower())
    except Exception as err:
        mark_camera_down(proc, str(err)[:240], reset=False)
    else:
        if proc is _tether_proc:
            mark_camera_down(proc, "The camera disconnected.", reset=False)

def stop_tether_proc() -> None:
    global _tether_proc
    proc = _tether_proc
    _tether_proc = None
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()

def usb_camera_line(gphoto: str) -> str:
    try:
        detect = subprocess.run(
            [gphoto, "--auto-detect"],
            capture_output=True,
            text=True,
            timeout=8,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    summary = (detect.stdout or "") + "\n" + (detect.stderr or "")
    for line in summary.splitlines():
        if "usb:" in line.lower():
            return line.strip()
    return ""

def release_stuck_camera(reset: bool, force: bool = False) -> None:
    global _last_reset
    stop_tether_proc()
    if not reset:
        return
    gphoto = shutil.which("gphoto2")
    if not gphoto:
        return
    now = time.time()
    if not force and now - _last_reset < 45:
        camera_log("reset", "Busy again within 45s, so the USB reset waits.")
        return
    _last_reset = now
    camera_log("reset", "Resetting the USB link after a busy camera.")
    try:
        subprocess.run([gphoto, "--reset"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=8)
    except (OSError, subprocess.TimeoutExpired) as err:
        camera_log("reset", f"USB reset did not finish. {err}")
        return
    deadline = time.time() + 10
    appeared = ""
    while time.time() < deadline:
        appeared = usb_camera_line(gphoto)
        if appeared:
            break
        time.sleep(0.4)
    camera_log("reset", f"Camera returned. {appeared}" if appeared else "USB reset finished and the camera was still missing.")

def start_tether(force: bool = False) -> None:
    global _needs_reset
    with _tether_lock:
        if _tether_proc and _tether_proc.poll() is None and _tether_status.get("running"):
            if force:
                camera_log("connect", "Already tethered, so Connect left the USB link alone.")
            return
        if time.time() < _reconnect_after:
            if force:
                camera_log("connect", "Connect pressed during the wait, so it was left alone.")
            return
        present = canon_present_seconds()
        if present < 12:
            _tether_status["running"] = False
            _tether_status["ready"] = False
            if present <= 0:
                _tether_status["message"] = "No camera on USB. Plug it in, set USB to PTP, and connect again."
                camera_log("missing", "No camera on USB.", once=True)
            else:
                _tether_status["message"] = "The camera is starting. The tether opens when it is ready."
                if force:
                    camera_log("connect", "Connect pressed while the camera was still starting, so it was left alone.")
            return
        if _needs_reset:
            _needs_reset = False
            release_stuck_camera(reset=True, force=False)
        _start_tether_locked()

def _start_tether_locked() -> None:
    global _tether_proc
    TETHER_INBOX.mkdir(parents=True, exist_ok=True)
    if _tether_proc and _tether_proc.poll() is None:
        return
    gphoto = shutil.which("gphoto2")
    _tether_status["installed"] = bool(gphoto)
    _tether_status["ready"] = False
    if not gphoto:
        _tether_status["running"] = False
        _tether_status["message"] = "gphoto2 is not installed, so the camera cannot tether yet."
        camera_log("missing", "gphoto2 is not installed.", once=True)
        return
    try:
        detect = subprocess.run(
            [gphoto, "--auto-detect"],
            capture_output=True,
            text=True,
            timeout=12,
        )
        summary = (detect.stdout or detect.stderr or "").strip()
    except (OSError, subprocess.TimeoutExpired) as err:
        _tether_status["running"] = False
        _tether_status["message"] = f"Could not look for a camera. {err}"
        camera_log("detect", str(err), once=True)
        return
    lines = [line.strip() for line in summary.splitlines() if line.strip()]
    cameras = [line for line in lines if "usb:" in line.lower()]
    if not cameras:
        _tether_status["running"] = False
        _tether_status["message"] = "No camera on USB. Plug it in, set USB to PTP, and connect again."
        camera_log("missing", "No camera on USB.", once=True)
        return
    camera_log("connect", cameras[0])
    filename = str(TETHER_INBOX / "shot-%Y%m%d-%H%M%S.%C")
    _tether_proc = subprocess.Popen(
        [gphoto, "--force-overwrite", f"--filename={filename}", "--shell"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        bufsize=0,
    )
    _tether_status["running"] = False
    _tether_status["ready"] = False
    _tether_status["message"] = "Connecting the camera."
    threading.Thread(
        target=camera_shell_loop,
        args=(_tether_proc, f"Tethered. {cameras[0]}"),
        daemon=True,
    ).start()

def tether_supervisor() -> None:
    while True:
        try:
            if _tether_proc is None or _tether_proc.poll() is not None:
                start_tether()
        except Exception as err:
            _tether_status["running"] = False
            _tether_status["ready"] = False
            _tether_status["message"] = str(err)[:240]
            camera_log("supervisor", str(err)[:240])
        time.sleep(2)
