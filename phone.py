#!/usr/bin/env python3
import os
import sys
import socket
import urllib.request
import re
import shutil
import tempfile
import subprocess
import base64
import json
import mimetypes
import zipfile
from pathlib import Path, PurePosixPath
from typing import List, Dict, Any, Optional
import time
from datetime import datetime
import threading
import webbrowser

APP_NAME = "ADB File Manager"
APP_VERSION = "2.0.0"
BASE_DIR = Path(__file__).resolve().parent
VENDOR_DIR = BASE_DIR / ".vendor"

def _bootstrap_python_dependencies():
    required = {"flask": "flask>=3.0,<4", "PIL": "pillow>=10,<12", "qrcode": "qrcode[pil]>=7.4,<9"}
    missing = []
    for module, package in required.items():
        try: __import__(module)
        except ImportError: missing.append(package)
    if missing:
        print("Installing required Python packages: " + ", ".join(missing))
        cp = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--user", *missing])
        if cp.returncode: raise SystemExit("Automatic dependency installation failed.")

_bootstrap_python_dependencies()
from flask import Flask, jsonify, request, send_file, abort, Response

DEVICES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "devices.json")
_lock = threading.Lock()

STATE = {
    "active_serial": None,
    "active_label": None,
    "add_device": {
        "running": False,
        "phase": "idle",
        "message": "",
        "result": None,
        "cancel": False,
    },
}

def _set_add_status(phase=None, message=None, result=None):
    with _lock:
        if phase is not None:
            STATE["add_device"]["phase"] = phase
        if message is not None:
            STATE["add_device"]["message"] = message
        if result is not None:
            STATE["add_device"]["result"] = result

# Optional imports with fallbacks
try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False

try:
    import qrcode
    HAS_QR = True
except ImportError:
    HAS_QR = False

app = Flask(__name__)

# Configuration
CONFIG = {
    'MAX_THUMBNAIL_SIZE': (150, 150),
    'SUPPORTED_IMAGE_FORMATS': {'.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp'},
    'SUPPORTED_ARCHIVE_FORMATS': {'.zip', '.tar', '.gz'},
    'MAX_PREVIEW_SIZE': 1024 * 1024,  # 1MB
    'CACHE_DIR': tempfile.mkdtemp(prefix='adb_cache_')
}


# Enhanced ADB Operations

class ADBError(RuntimeError):
    pass

def _adb_executable():
    configured = os.environ.get("ADB_PATH", "").strip().strip('"')
    if configured and Path(configured).is_file(): return configured
    found = shutil.which("adb")
    if found: return found
    bundled = VENDOR_DIR / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb")
    if bundled.is_file(): return str(bundled)
    if os.name != "nt": raise ADBError("ADB not found. Install Android Platform-Tools or set ADB_PATH.")
    VENDOR_DIR.mkdir(parents=True, exist_ok=True)
    archive = VENDOR_DIR / "platform-tools.zip"
    try:
        print("Downloading official Android Platform-Tools from Google...")
        urllib.request.urlretrieve("https://dl.google.com/android/repository/platform-tools-latest-windows.zip", archive)
        with zipfile.ZipFile(archive) as zf:
            if any(".." in PurePosixPath(n).parts for n in zf.namelist()): raise ADBError("Unsafe archive received.")
            zf.extractall(VENDOR_DIR)
    except Exception as exc: raise ADBError(f"Automatic ADB installation failed: {exc}") from exc
    finally: archive.unlink(missing_ok=True)
    if not bundled.is_file(): raise ADBError("adb.exe was not found after installation.")
    return str(bundled)

ADB = _adb_executable()

def _run(cmd: List[str], timeout: int = 30, text: bool = True) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(cmd, capture_output=True, timeout=timeout, text=text, check=False, encoding='utf-8', errors='ignore')
    except FileNotFoundError:
        raise ADBError("ADB not found. Install Android Platform-Tools and ensure 'adb' is in PATH.")
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(cmd, returncode=-1, stdout="", stderr="Command timed out.")
    except OSError as e:
        return subprocess.CompletedProcess(cmd, returncode=-1, stdout="", stderr=f"Failed to run command: {e}")

def _adb_cmd(serial: Optional[str], *args: str) -> List[str]:
    cmd = [ADB]
    if serial:
        cmd += ["-s", serial]
    cmd += list(args)
    return cmd

def _shell_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"

def _is_public_external_path(path: str) -> bool:
    path = path.strip()
    return path.startswith("/sdcard/") or path.startswith("/storage/emulated/0/") or path == "/sdcard" or path == "/storage/emulated/0"

def _adb_media_scan(serial: Optional[str], remote_path: str) -> None:
    _ensure_device(serial)
    escaped = _shell_quote(remote_path)
    uri = _shell_quote(f"file://{remote_path}")

    # Cheap, best-effort legacy attempts first - harmless if they're no-ops,
    # and still useful on older/AOSP-ish skins where they do work.
    _run(_adb_cmd(serial, "shell", f"cmd media rescan {escaped}"), timeout=30)
    _run(_adb_cmd(serial, "shell",
                  f"am broadcast -a android.intent.action.MEDIA_SCANNER_SCAN_FILE -d {uri}"),
         timeout=30)

    # The reliable one: force MediaProvider to rescan the whole external
    # volume so the new file is actually indexed.
    cp = _run(_adb_cmd(serial, "shell",
                        "content call --method scan_volume --uri content://media --arg external_primary"),
              timeout=60)
    if cp.returncode != 0:
        err = cp.stderr.strip() or cp.stdout.strip()
        if err:
            raise ADBError(err)

def _ensure_device(serial: Optional[str]) -> None:
    cp = _run(_adb_cmd(serial, "get-state"))
    if cp.returncode != 0 or cp.stdout.strip() != "device":
        devices = devices_list()
        if not devices:
            raise ADBError("No devices found. Connect a device and enable USB debugging.")
        if serial and serial not in [d["serial"] for d in devices]:
            raise ADBError(f"Device '{serial}' not found. Connected: {[d['serial'] for d in devices]}")
        if cp.stdout.strip() == "unauthorized":
            raise ADBError("Device unauthorized. Please check your device to allow the connection.")
        raise ADBError(cp.stderr.strip() or cp.stdout.strip() or "Device not ready.")


# Known device persistence & auto-connect

def load_known_devices():
    with _lock:
        if not os.path.exists(DEVICES_FILE):
            return {}
        try:
            with open(DEVICES_FILE, "r") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            return {}

def save_known_device(ip, nickname=None):
    with _lock:
        data = {}
        if os.path.exists(DEVICES_FILE):
            try:
                with open(DEVICES_FILE, "r") as f:
                    data = json.load(f)
            except (json.JSONDecodeError, OSError):
                data = {}
        entry = data.get(ip, {})
        entry["ip"] = ip
        entry["nickname"] = nickname or entry.get("nickname") or ip
        entry["last_seen"] = time.time()
        data[ip] = entry
        with open(DEVICES_FILE, "w") as f:
            json.dump(data, f, indent=2)
        return data

def forget_device(ip):
    with _lock:
        if not os.path.exists(DEVICES_FILE):
            return {}
        try:
            with open(DEVICES_FILE, "r") as f:
                data = json.load(f)
            data.pop(ip, None)
            with open(DEVICES_FILE, "w") as f:
                json.dump(data, f, indent=2)
            return data
        except (json.JSONDecodeError, OSError):
            return {}

def get_live_devices():
    known = load_known_devices()
    live = []
    cp = _run([ADB, "devices", "-l"])
    if cp.returncode != 0:
        return live
    out = cp.stdout.strip().splitlines()[1:]
    for line in out:
        if not line.strip():
            continue
        parts = line.split()
        serial = parts[0]
        state = parts[1] if len(parts) > 1 else "unknown"
        if state != "device":
            continue
        model = None
        for p in parts[2:]:
            if p.startswith("model:"):
                model = p.split(":", 1)[1]
        
        is_wireless = bool(re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", serial))
        entry = {
            "serial": serial,
            "state": state,
            "is_wireless": is_wireless,
            "model": model or ""
        }
        if is_wireless:
            ip = serial.split(":")[0]
            nick = known.get(ip, {}).get("nickname")
            entry["nickname"] = nick or ip
        else:
            entry["nickname"] = model or serial
        live.append(entry)
    return live

def try_reconnect_known_devices(timeout_each=3):
    known = load_known_devices()
    cp = _run([ADB, "devices", "-l"])
    already_live_ips = set()
    if cp.returncode == 0:
        for line in cp.stdout.strip().splitlines()[1:]:
            parts = line.split()
            if parts and bool(re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", parts[0])):
                already_live_ips.add(parts[0].split(":")[0])
    
    to_try = [ip for ip in known if ip not in already_live_ips]
    if not to_try:
        return

    threads = []
    for ip in to_try:
        t = threading.Thread(
            target=_run,
            args=([ADB, "connect", f"{ip}:5555"],),
            kwargs={"timeout": timeout_each},
            daemon=True,
        )
        t.start()
        threads.append(t)
    for t in threads:
        t.join(timeout=timeout_each + 1)

def get_device_wifi_ip(serial):
    cmd_str = "ip route"
    cmd = _adb_cmd(serial, "shell", cmd_str)
    cp = _run(cmd, timeout=10)
    if cp.returncode != 0:
        return None
    matches = re.findall(r"src\s+(\d{1,3}(?:\.\d{1,3}){3})", cp.stdout)
    return matches[-1] if matches else None

def setup_wireless_for_usb_device(serial, nickname=None, on_status=None):
    def status(msg):
        if on_status:
            on_status(msg)

    status("Switching device to TCP/IP mode (port 5555)...")
    cp = _run(_adb_cmd(serial, "tcpip", "5555"), timeout=10)
    if cp.returncode != 0:
        return {"ok": False, "ip": None, "error": f"adb tcpip 5555 failed: {cp.stderr or cp.stdout}"}

    time.sleep(1.5)

    status("Reading device IP address...")
    ip = None
    for _ in range(5):
        ip = get_device_wifi_ip(serial)
        if ip:
            break
        time.sleep(1)
    if not ip:
        return {"ok": False, "ip": None, "error": "Could not read device IP (is it on Wi-Fi?)."}

    status(f"Connecting to {ip}:5555 ...")
    for attempt in range(3):
        cp = _run([ADB, "connect", f"{ip}:5555"], timeout=8)
        combined = (cp.stdout + cp.stderr).lower()
        if "connected" in combined and "unable" not in combined:
            break
        time.sleep(1)
    else:
        return {"ok": False, "ip": ip, "error": f"Could not connect wirelessly: {cp.stdout or cp.stderr}"}

    status("Verifying connection...")
    live_ips = {d["serial"].split(":")[0] for d in get_live_devices() if d["is_wireless"]}
    if ip not in live_ips:
        return {"ok": False, "ip": ip, "error": "Connected but device not listed as ready yet."}

    save_known_device(ip, nickname=nickname)
    status("Done.")
    return {"ok": True, "ip": ip, "error": None}

def devices_list() -> List[Dict[str, str]]:
    cp = _run([ADB, "devices", "-l"])
    if cp.returncode != 0:
        raise ADBError(cp.stderr.strip() or "Failed to list devices.")
    out = cp.stdout.strip().splitlines()[1:]
    res = []
    known = load_known_devices()
    for line in out:
        if not line.strip():
            continue
        parts = line.split()
        serial = parts[0]
        state = parts[1] if len(parts) > 1 else "unknown"
        model = None
        for p in parts[2:]:
            if p.startswith("model:"):
                model = p.split(":", 1)[1]
        
        is_wireless = bool(re.match(r"^\d+\.\d+\.\d+\.\d+:\d+$", serial))
        entry = {
            "serial": serial, 
            "state": state, 
            "model": model or "",
            "is_wireless": is_wireless
        }
        if is_wireless:
            ip = serial.split(":")[0]
            nick = known.get(ip, {}).get("nickname")
            entry["nickname"] = nick or ip
        else:
            entry["nickname"] = model or serial
            
        res.append(entry)
    return res

# Enhanced ls parsing with better file type detection
LS_REGEX = re.compile(
    r"^(?P<perms>[\-dlcbpsrwxSTt]{10})\s+"
    r"(?P<links>\d+)\s+"
    r"(?P<owner>\S+)\s+"
    r"(?P<group>\S+)\s+"
    r"(?P<size>\d+)\s+"
    r"(?P<datetime_str>[A-Za-z]{3}\s+\d{1,2}\s+[\d:]{4,5}|\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})\s+"
    r"(?P<name_and_link>.+)$"
)

def get_file_type(name: str, perms: str) -> Dict[str, Any]:
    """Enhanced file type detection with MIME types and categories"""
    if perms.startswith("d"):
        return {"type": "dir", "category": "directory", "mime": "inode/directory"}
    elif perms.startswith("l"):
        return {"type": "link", "category": "symlink", "mime": "inode/symlink"}
    
    ext = os.path.splitext(name.lower())[1]
    mime_type, _ = mimetypes.guess_type(name)
    
    # Categorize files
    if ext in CONFIG['SUPPORTED_IMAGE_FORMATS']:
        category = "image"
    elif ext in {'.mp4', '.avi', '.mkv', '.mov', '.wmv', '.flv', '.webm', '.m4v'}:
        category = "video"
    elif ext in {'.mp3', '.wav', '.flac', '.aac', '.ogg', '.m4a', '.wma'}:
        category = "audio"
    elif ext in {'.txt', '.log', '.md', '.json', '.xml', '.csv', '.ini', '.cfg'}:
        category = "text"
    elif ext in {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.ppt', '.pptx'}:
        category = "document"
    elif ext in {'.zip', '.rar', '.7z', '.tar', '.gz', '.bz2', '.xz'}:
        category = "archive"
    elif ext in {'.apk'}:
        category = "android"
    elif ext in {'.py', '.js', '.html', '.css', '.java', '.cpp', '.c', '.h'}:
        category = "code"
    else:
        category = "file"
    
    return {
        "type": "file",
        "category": category,
        "mime": mime_type or "application/octet-stream",
        "ext": ext
    }

def adb_ls(path: str, serial: Optional[str]) -> List[Dict[str, Any]]:
    """Enhanced directory listing with file type detection"""
    _ensure_device(serial)
    cmd_str = f"ls -al -- {_shell_quote(path)}"
    cmd = _adb_cmd(serial, "shell", cmd_str)
    cp = _run(cmd)
    if cp.returncode != 0:
        err = cp.stderr.strip() or cp.stdout.strip()
        if "No such file or directory" in err or "Permission denied" in err:
             raise ADBError(err)
        raise ADBError(err or f"Failed to list {path}")

    entries: List[Dict[str, Any]] = []
    for line in cp.stdout.splitlines():
        if not line.strip() or line.strip().startswith("total "):
            continue

        m = LS_REGEX.match(line.rstrip())
        if not m:
            continue

        d = m.groupdict()
        perms = d["perms"]
        name_and_link = d["name_and_link"].strip()
        name = name_and_link
        if perms.startswith("l") and " -> " in name_and_link:
            name, _, _ = name_and_link.partition(" -> ")

        if name in (".", ".."):
            continue

        file_info = get_file_type(name, perms)
        
        entries.append({
            "name": name,
            "path": str(PurePosixPath(path) / name),
            "size": int(d["size"]),
            "perms": perms,
            "owner": d["owner"],
            "group": d["group"],
            "date": d["datetime_str"],
            "modified": time.time(),  # Placeholder - would need stat for real mtime
            **file_info
        })
    return entries

def adb_search(pattern: str, path: str, serial: Optional[str], max_results: int = 100) -> List[Dict[str, Any]]:
    """Search files using find command with fuzzy matching"""
    _ensure_device(serial)
    # Use find command for searching
    cmd_str = f"find {_shell_quote(path)} -name '*{pattern}*' -type f 2>/dev/null | head -{max_results}"
    cmd = _adb_cmd(serial, "shell", cmd_str)
    cp = _run(cmd, timeout=60)
    
    results = []
    if cp.returncode == 0:
        for line in cp.stdout.strip().splitlines():
            if line.strip():
                file_path = line.strip()
                name = os.path.basename(file_path)
                results.append({
                    "name": name,
                    "path": file_path,
                    "dir": os.path.dirname(file_path),
                    **get_file_type(name, "-rw-r--r--")  # Default perms for found files
                })
    return results

def adb_get_file_info(path: str, serial: Optional[str]) -> Dict[str, Any]:
    """Get detailed file information using stat"""
    _ensure_device(serial)
    cmd_str = f"stat -c '%s %Y %n' {_shell_quote(path)} 2>/dev/null || ls -la {_shell_quote(path)}"
    cmd = _adb_cmd(serial, "shell", cmd_str)
    cp = _run(cmd)
    
    info = {"path": path, "name": os.path.basename(path)}
    if cp.returncode == 0 and cp.stdout.strip():
        # Try to parse stat output first
        lines = cp.stdout.strip().split('\n')
        if lines and not lines[0].startswith('total'):
            parts = lines[0].split()
            if len(parts) >= 3:
                try:
                    info["size"] = int(parts[0])
                    info["modified"] = int(parts[1])
                except (ValueError, IndexError):
                    pass
    
    return info

# Keep existing functions (adb_pull, adb_push, adb_rm, adb_mkdir, adb_mv) unchanged
def adb_pull(remote: str, local: str, serial: Optional[str]) -> None:
    _ensure_device(serial)
    cp = _run(_adb_cmd(serial, "pull", remote, local), timeout=600)
    if cp.returncode != 0:
        raise ADBError(cp.stderr.strip() or cp.stdout.strip() or f"Failed to pull {remote}")

def adb_push(local: str, remote: str, serial: Optional[str]) -> None:
    _ensure_device(serial)
    # Android 11 often updates the raw file but not the media index immediately.
    # For public external storage, stage the file in /data/local/tmp, copy it into
    # place on-device, then trigger media rescan so Files/Picker views notice it.
    if _is_public_external_path(remote):
        stage_name = f"adb_stage_{int(time.time() * 1000)}_{os.path.basename(remote) or 'file'}"
        stage_remote = f"/data/local/tmp/{stage_name}"
        cp = _run(_adb_cmd(serial, "push", local, stage_remote), timeout=600)
        if cp.returncode != 0:
            raise ADBError(cp.stderr.strip() or cp.stdout.strip() or f"Failed to push {local}")

        try:
            mkdir_remote = str(PurePosixPath(remote).parent)
            if mkdir_remote and mkdir_remote not in (".", "/"):
                _run(_adb_cmd(serial, "shell", f"mkdir -p -- {_shell_quote(mkdir_remote)}"), timeout=30)
            cp = _run(_adb_cmd(serial, "shell", f"cp -- {_shell_quote(stage_remote)} {_shell_quote(remote)}"), timeout=120)
            if cp.returncode != 0:
                raise ADBError(cp.stderr.strip() or cp.stdout.strip() or f"Failed to copy {local} to {remote}")
            _adb_media_scan(serial, remote)
        finally:
            _run(_adb_cmd(serial, "shell", f"rm -f -- {_shell_quote(stage_remote)}"), timeout=30)
        return

    cp = _run(_adb_cmd(serial, "push", local, remote), timeout=600)
    if cp.returncode != 0:
        raise ADBError(cp.stderr.strip() or cp.stdout.strip() or f"Failed to push {local}")

def adb_rm(remote: str, serial: Optional[str], recursive: bool = False) -> None:
    _ensure_device(serial)
    cmd_str = f"rm {'-r ' if recursive else ''}-- {_shell_quote(remote)}"
    cp = _run(_adb_cmd(serial, "shell", cmd_str))
    if cp.returncode != 0:
        raise ADBError(cp.stderr.strip() or cp.stdout.strip() or f"Failed to delete {remote}")

def adb_mkdir(remote: str, serial: Optional[str]) -> None:
    _ensure_device(serial)
    cmd_str = f"mkdir -p -- {_shell_quote(remote)}"
    cp = _run(_adb_cmd(serial, "shell", cmd_str))
    if cp.returncode != 0:
        raise ADBError(cp.stderr.strip() or cp.stdout.strip() or f"Failed to create {remote}")

def adb_mv(src: str, dst: str, serial: Optional[str]) -> None:
    _ensure_device(serial)
    cmd_str = f"mv -- {_shell_quote(src)} {_shell_quote(dst)}"
    cp = _run(_adb_cmd(serial, "shell", cmd_str))
    if cp.returncode != 0:
        raise ADBError(cp.stderr.strip() or cp.stdout.strip() or f"Failed to rename/move {src}")


def generate_thumbnail(file_path: str) -> Optional[str]:
    """Generate base64 thumbnail for images"""
    if not HAS_PIL:
        return None
    
    try:
        with Image.open(file_path) as img:
            img.thumbnail(CONFIG['MAX_THUMBNAIL_SIZE'], Image.Resampling.LANCZOS)
            # Convert to RGB if necessary
            if img.mode in ('RGBA', 'P'):
                img = img.convert('RGB')
            
            # Save to bytes
            import io
            buffer = io.BytesIO()
            img.save(buffer, format='JPEG', quality=85, optimize=True)
            buffer.seek(0)
            
            # Encode as base64
            return base64.b64encode(buffer.getvalue()).decode('utf-8')
    except Exception:
        return None

def create_zip_archive(files: List[str], output_path: str, serial: Optional[str]) -> None:
    """Create a zip archive from selected files"""
    temp_dir = tempfile.mkdtemp(prefix="adb_zip_")
    try:
        # Pull all files to temp directory
        local_files = []
        for remote_file in files:
            local_name = os.path.basename(remote_file)
            local_path = os.path.join(temp_dir, local_name)
            adb_pull(remote_file, local_path, serial)
            local_files.append((local_path, local_name))
        
        # Create zip file
        with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            for local_path, arc_name in local_files:
                zf.write(local_path, arc_name)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

def generate_qr_code(text: str) -> Optional[str]:
    """Generate QR code as base64 image"""
    if not HAS_QR:
        return None
    
    try:
        qr = qrcode.QRCode(version=1, box_size=10, border=5)
        qr.add_data(text)
        qr.make(fit=True)
        
        img = qr.make_image(fill_color="black", back_color="white")
        
        import io
        buffer = io.BytesIO()
        img.save(buffer, format='PNG')
        buffer.seek(0)
        
        return base64.b64encode(buffer.getvalue()).decode('utf-8')
    except Exception:
        return None


# Enhanced Flask Routes

@app.errorhandler(ADBError)
def handle_adb_error(err: ADBError):
    return jsonify({"ok": False, "error": str(err)}), 400

@app.get("/")
def index() -> Response:
    serial = request.args.get("serial") or ""
    start_path = request.args.get("path") or "/sdcard/"
    
    # Modern HTML with enhanced features
    html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>ADB File Manager</title>
  <style>
    /* CSS Variables for theming */
    :root {{
      --primary-hue: 220;
      --accent-hue: 270;
      
      /* Dark theme (default) */
      --bg-primary: hsl(var(--primary-hue), 15%, 8%);
      --bg-secondary: hsl(var(--primary-hue), 20%, 12%);
      --bg-tertiary: hsl(var(--primary-hue), 25%, 16%);
      --bg-glass: hsla(var(--primary-hue), 30%, 20%, 0.8);
      --bg-modal: hsla(var(--primary-hue), 35%, 25%, 0.95);
      
      --text-primary: hsl(var(--primary-hue), 20%, 95%);
      --text-secondary: hsl(var(--primary-hue), 15%, 75%);
      --text-muted: hsl(var(--primary-hue), 10%, 55%);
      
      --accent: hsl(var(--accent-hue), 70%, 65%);
      --accent-light: hsl(var(--accent-hue), 80%, 75%);
      --accent-dark: hsl(var(--accent-hue), 60%, 55%);
      
      --success: hsl(140, 60%, 55%);
      --warning: hsl(45, 90%, 65%);
      --error: hsl(0, 70%, 60%);
      --info: hsl(200, 80%, 60%);
      
      --border: hsla(var(--primary-hue), 20%, 30%, 0.3);
      --border-light: hsla(var(--primary-hue), 20%, 40%, 0.2);
      --shadow: hsla(var(--primary-hue), 50%, 5%, 0.3);
      
      --font-sans: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
      --font-mono: 'Fira Code', 'JetBrains Mono', Monaco, 'Cascadia Code', monospace;
    }}

    /* Light theme */
    [data-theme="light"] {{
      --bg-primary: hsl(var(--primary-hue), 25%, 97%);
      --bg-secondary: hsl(var(--primary-hue), 30%, 94%);
      --bg-tertiary: hsl(var(--primary-hue), 35%, 90%);
      --bg-glass: hsla(var(--primary-hue), 40%, 85%, 0.8);
      --bg-modal: hsla(var(--primary-hue), 45%, 80%, 0.95);
      
      --text-primary: hsl(var(--primary-hue), 30%, 15%);
      --text-secondary: hsl(var(--primary-hue), 25%, 35%);
      --text-muted: hsl(var(--primary-hue), 20%, 55%);
      
      --border: hsla(var(--primary-hue), 20%, 70%, 0.3);
      --border-light: hsla(var(--primary-hue), 20%, 60%, 0.2);
      --shadow: hsla(var(--primary-hue), 30%, 25%, 0.1);
    }}

    /* Base styles */
    * {{
      box-sizing: border-box;
      margin: 0;
      padding: 0;
    }}

    body {{
      font-family: var(--font-sans);
      background: linear-gradient(135deg, var(--bg-primary) 0%, var(--bg-secondary) 100%);
      color: var(--text-primary);
      min-height: 100vh;
      overflow-x: hidden;
    }}

    /* Custom scrollbar */
    ::-webkit-scrollbar {{
      width: 8px;
      height: 8px;
    }}
    ::-webkit-scrollbar-track {{
      background: var(--bg-secondary);
    }}
    ::-webkit-scrollbar-thumb {{
      background: var(--accent);
      border-radius: 4px;
    }}
    ::-webkit-scrollbar-thumb:hover {{
      background: var(--accent-light);
    }}

    /* Glass morphism utility */
    .glass {{
      background: var(--bg-glass);
      backdrop-filter: blur(12px);
      -webkit-backdrop-filter: blur(12px);
      border: 1px solid var(--border);
      box-shadow: 0 8px 32px var(--shadow);
    }}

    /* Animation utilities */
    .animate-in {{
      animation: slideInUp 0.3s cubic-bezier(0.34, 1.56, 0.64, 1);
    }}
    .animate-fade-in {{
      animation: fadeIn 0.3s ease-out;
    }}
    .animate-scale {{
      animation: scaleIn 0.2s cubic-bezier(0.34, 1.56, 0.64, 1);
    }}

    @keyframes slideInUp {{
      from {{
        opacity: 0;
        transform: translateY(20px);
      }}
      to {{
        opacity: 1;
        transform: translateY(0);
      }}
    }}
    @keyframes fadeIn {{
      from {{ opacity: 0; }}
      to {{ opacity: 1; }}
    }}
    @keyframes scaleIn {{
      from {{
        opacity: 0;
        transform: scale(0.9);
      }}
      to {{
        opacity: 1;
        transform: scale(1);
      }}
    }}

    /* Header */
    .header {{
      position: sticky;
      top: 0;
      z-index: 100;
      padding: 1rem 1.5rem;
      display: flex;
      flex-wrap: wrap;
      gap: 1rem;
      align-items: center;
      background: var(--bg-glass);
      backdrop-filter: blur(12px);
      border-bottom: 1px solid var(--border);
      box-shadow: 0 4px 20px var(--shadow);
    }}

    .logo {{
      display: flex;
      align-items: center;
      gap: 0.5rem;
      font-size: 1.25rem;
      font-weight: 700;
      color: var(--accent);
      text-decoration: none;
    }}

    .device-status {{
      display: flex;
      align-items: center;
      gap: 0.5rem;
      padding: 0.5rem 1rem;
      border-radius: 12px;
      font-size: 0.875rem;
      font-weight: 500;
      background: var(--bg-tertiary);
      border: 1px solid var(--border);
    }}
    .device-status.connected {{ 
      color: var(--success);
      border-color: var(--success);
      background: hsla(140, 60%, 55%, 0.1);
    }}
    .device-status.error {{ 
      color: var(--error);
      border-color: var(--error);
      background: hsla(0, 70%, 60%, 0.1);
    }}

    .search-container {{
      flex: 1;
      min-width: 300px;
      position: relative;
    }}

    .search-input {{
      width: 100%;
      padding: 0.75rem 1rem 0.75rem 2.5rem;
      border: 1px solid var(--border);
      border-radius: 12px;
      background: var(--bg-secondary);
      color: var(--text-primary);
      font-size: 0.875rem;
      transition: all 0.2s ease;
    }}
    .search-input:focus {{
      outline: none;
      border-color: var(--accent);
      box-shadow: 0 0 0 3px hsla(var(--accent-hue), 70%, 65%, 0.1);
    }}

    .search-icon {{
      position: absolute;
      left: 0.75rem;
      top: 50%;
      transform: translateY(-50%);
      color: var(--text-muted);
    }}

    .toolbar {{
      display: flex;
      gap: 0.5rem;
      align-items: center;
    }}

    .btn {{
      display: inline-flex;
      align-items: center;
      gap: 0.5rem;
      padding: 0.75rem 1.25rem;
      border: none;
      border-radius: 12px;
      background: var(--accent);
      color: white;
      font-size: 0.875rem;
      font-weight: 500;
      cursor: pointer;
      transition: all 0.2s ease;
      text-decoration: none;
    }}
    .btn:hover {{
      background: var(--accent-light);
      transform: translateY(-1px);
      box-shadow: 0 4px 12px hsla(var(--accent-hue), 70%, 65%, 0.3);
    }}
    .btn:active {{
      transform: translateY(0);
    }}

    .btn-secondary {{
      background: var(--bg-tertiary);
      color: var(--text-primary);
      border: 1px solid var(--border);
    }}
    .btn-secondary:hover {{
      background: var(--bg-glass);
      border-color: var(--accent);
      color: var(--accent);
      box-shadow: 0 4px 12px var(--shadow);
    }}

    .btn-icon {{
      padding: 0.75rem;
    }}

    .theme-toggle {{
      background: transparent;
      border: 1px solid var(--border);
      color: var(--text-secondary);
    }}

    /* Breadcrumbs */
    .breadcrumbs {{
      padding: 1rem 1.5rem;
      background: var(--bg-secondary);
      border-bottom: 1px solid var(--border);
      font-size: 0.875rem;
    }}
    .breadcrumbs a {{
      color: var(--text-secondary);
      text-decoration: none;
      transition: color 0.2s ease;
    }}
    .breadcrumbs a:hover {{
      color: var(--accent);
    }}
    .breadcrumb-separator {{
      margin: 0 0.5rem;
      color: var(--text-muted);
    }}

    /* Main content */
    .main {{
      display: grid;
      grid-template-columns: 1fr;
      gap: 1.5rem;
      padding: 1.5rem;
      min-height: calc(100vh - 200px);
    }}

    @media (min-width: 1024px) {{
      .main {{
        grid-template-columns: 1fr 300px;
      }}
    }}

    /* File list */
    .file-list {{
      background: var(--bg-secondary);
      border-radius: 16px;
      border: 1px solid var(--border);
      overflow: hidden;
      box-shadow: 0 4px 20px var(--shadow);
    }}

    .file-list-header {{
      display: grid;
      grid-template-columns: 2fr 80px 120px 120px 140px 80px;
      gap: 1rem;
      padding: 1rem 1.5rem;
      background: var(--bg-tertiary);
      border-bottom: 1px solid var(--border);
      font-size: 0.75rem;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.5px;
      color: var(--text-muted);
    }}

    .file-item {{
      display: grid;
      grid-template-columns: 2fr 80px 120px 120px 140px 80px;
      gap: 1rem;
      padding: 1rem 1.5rem;
      border-bottom: 1px solid var(--border-light);
      transition: all 0.2s ease;
      cursor: pointer;
    }}
    .file-item:hover {{
      background: var(--bg-glass);
      transform: translateX(4px);
    }}
    .file-item:last-child {{
      border-bottom: none;
    }}

    .file-name {{
      display: flex;
      align-items: center;
      gap: 0.75rem;
      font-weight: 500;
    }}

    .file-checkbox {{
      margin-right: 0.5rem;
      width: 16px;
      height: 16px;
      cursor: pointer;
      accent-color: var(--accent);
    }}

    .file-icon {{
      width: 20px;
      height: 20px;
      flex-shrink: 0;
    }}

    .file-size, .file-date, .file-perms {{
      font-family: var(--font-mono);
      font-size: 0.8rem;
      color: var(--text-secondary);
    }}

    .file-actions {{
      display: flex;
      gap: 0.25rem;
      justify-content: flex-end;
    }}

    .action-btn {{
      padding: 0.5rem;
      border: none;
      border-radius: 8px;
      background: transparent;
      color: var(--text-muted);
      cursor: pointer;
      transition: all 0.2s ease;
    }}
    .action-btn:hover {{
      background: var(--bg-glass);
      color: var(--accent);
      transform: scale(1.1);
    }}

    /* Sidebar */
    .sidebar {{
      background: var(--bg-secondary);
      border-radius: 16px;
      border: 1px solid var(--border);
      height: fit-content;
      box-shadow: 0 4px 20px var(--shadow);
    }}

    .sidebar-section {{
      padding: 1.5rem;
      border-bottom: 1px solid var(--border-light);
    }}
    .sidebar-section:last-child {{
      border-bottom: none;
    }}

    .sidebar-title {{
      font-size: 0.875rem;
      font-weight: 600;
      color: var(--text-secondary);
      text-transform: uppercase;
      letter-spacing: 0.5px;
      margin-bottom: 1rem;
    }}

    .filter-group {{
      margin-bottom: 1rem;
    }}

    .filter-label {{
      display: block;
      font-size: 0.8rem;
      color: var(--text-secondary);
      margin-bottom: 0.5rem;
    }}

    .filter-select {{
      width: 100%;
      padding: 0.5rem;
      border: 1px solid var(--border);
      border-radius: 8px;
      background: var(--bg-tertiary);
      color: var(--text-primary);
      font-size: 0.8rem;
    }}

    /* Search results */
    .search-results {{
      position: absolute;
      top: 100%;
      left: 0;
      right: 0;
      background: var(--bg-modal);
      backdrop-filter: blur(12px);
      border: 1px solid var(--border);
      border-radius: 12px;
      max-height: 300px;
      overflow-y: auto;
      z-index: 200;
      margin-top: 0.5rem;
    }}

    .search-result {{
      display: flex;
      align-items: center;
      gap: 0.75rem;
      padding: 0.75rem 1rem;
      cursor: pointer;
      transition: background 0.2s ease;
    }}
    .search-result:hover {{
      background: var(--bg-glass);
    }}
    .search-result:first-child {{
      border-top-left-radius: 12px;
      border-top-right-radius: 12px;
    }}
    .search-result:last-child {{
      border-bottom-left-radius: 12px;
      border-bottom-right-radius: 12px;
    }}

    .search-result-path {{
      font-size: 0.75rem;
      color: var(--text-muted);
    }}

    /* Empty state */
    .empty-state {{
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      padding: 4rem 2rem;
      text-align: center;
      color: var(--text-muted);
    }}

    .empty-icon {{
      width: 80px;
      height: 80px;
      margin-bottom: 1.5rem;
      opacity: 0.5;
    }}

    /* Modals and overlays */
    .modal-overlay {{
      position: fixed;
      top: 0;
      left: 0;
      right: 0;
      bottom: 0;
      background: hsla(var(--primary-hue), 20%, 10%, 0.8);
      backdrop-filter: blur(8px);
      display: flex;
      align-items: center;
      justify-content: center;
      z-index: 1000;
      padding: 1rem;
    }}

    .modal {{
      background: var(--bg-modal);
      border: 1px solid var(--border);
      border-radius: 20px;
      padding: 2rem;
      max-width: 500px;
      width: 100%;
      box-shadow: 0 20px 60px var(--shadow);
    }}

    .modal-header {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 1.5rem;
    }}

    .modal-title {{
      font-size: 1.25rem;
      font-weight: 600;
      color: var(--text-primary);
    }}

    .modal-close {{
      padding: 0.5rem;
      border: none;
      border-radius: 8px;
      background: transparent;
      color: var(--text-muted);
      cursor: pointer;
      transition: all 0.2s ease;
    }}
    .modal-close:hover {{
      background: var(--bg-glass);
      color: var(--text-primary);
    }}

    .modal-content {{
      margin-bottom: 2rem;
      color: var(--text-secondary);
      line-height: 1.6;
    }}

    .modal-actions {{
      display: flex;
      gap: 0.75rem;
      justify-content: flex-end;
    }}

    /* Form elements */
    .form-group {{
      margin-bottom: 1.5rem;
    }}

    .form-label {{
      display: block;
      font-size: 0.875rem;
      font-weight: 500;
      color: var(--text-primary);
      margin-bottom: 0.5rem;
    }}

    .form-input {{
      width: 100%;
      padding: 0.75rem 1rem;
      border: 1px solid var(--border);
      border-radius: 12px;
      background: var(--bg-tertiary);
      color: var(--text-primary);
      font-size: 0.875rem;
      transition: all 0.2s ease;
    }}
    .form-input:focus {{
      outline: none;
      border-color: var(--accent);
      box-shadow: 0 0 0 3px hsla(var(--accent-hue), 70%, 65%, 0.1);
    }}

    /* Toast notifications */
    .toast-container {{
      position: fixed;
      top: 1rem;
      right: 1rem;
      z-index: 2000;
      display: flex;
      flex-direction: column;
      gap: 0.5rem;
    }}

    .toast {{
      background: var(--bg-modal);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 1rem 1.5rem;
      color: var(--text-primary);
      font-weight: 500;
      box-shadow: 0 8px 32px var(--shadow);
      backdrop-filter: blur(12px);
      transform: translateX(calc(100% + 1rem));
      animation: slideInRight 0.3s forwards;
      max-width: 400px;
    }}

    .toast.success {{
      border-color: var(--success);
      background: hsla(140, 60%, 55%, 0.1);
    }}
    .toast.error {{
      border-color: var(--error);
      background: hsla(0, 70%, 60%, 0.1);
    }}
    .toast.warning {{
      border-color: var(--warning);
      background: hsla(45, 90%, 65%, 0.1);
    }}
    .toast.info {{
      border-color: var(--info);
      background: hsla(200, 80%, 60%, 0.1);
    }}

    @keyframes slideInRight {{
      to {{
        transform: translateX(0);
      }}
    }}

    /* Loading states */
    .loader {{
      position: fixed;
      top: 0;
      left: 0;
      right: 0;
      bottom: 0;
      background: hsla(var(--primary-hue), 20%, 10%, 0.8);
      backdrop-filter: blur(8px);
      display: flex;
      align-items: center;
      justify-content: center;
      z-index: 1500;
    }}

    .spinner {{
      width: 48px;
      height: 48px;
      border: 4px solid var(--border);
      border-top-color: var(--accent);
      border-radius: 50%;
      animation: spin 1s linear infinite;
    }}

    @keyframes spin {{
      to {{
        transform: rotate(360deg);
      }}
    }}

    /* Progress bar */
    .progress-bar {{
      width: 100%;
      height: 4px;
      background: var(--bg-tertiary);
      border-radius: 2px;
      overflow: hidden;
      margin: 1rem 0;
    }}

    .progress-fill {{
      height: 100%;
      background: linear-gradient(90deg, var(--accent), var(--accent-light));
      border-radius: 2px;
      transition: width 0.3s ease;
      width: 0%;
    }}

    /* File type icons */
    .icon-folder {{ color: #4A9EFF; }}
    .icon-image {{ color: #FF6B6B; }}
    .icon-video {{ color: #4ECDC4; }}
    .icon-audio {{ color: #FFE66D; }}
    .icon-document {{ color: #A8E6CF; }}
    .icon-archive {{ color: #FF8B94; }}
    .icon-code {{ color: #B4A7D6; }}
    .icon-android {{ color: #A4C639; }}
    .icon-text {{ color: #95E1D3; }}
    .icon-file {{ color: var(--text-muted); }}

    /* Drag and drop */
    .drop-zone {{
      border: 2px dashed var(--border);
      border-radius: 16px;
      padding: 3rem 2rem;
      text-align: center;
      color: var(--text-muted);
      transition: all 0.3s ease;
      margin-bottom: 1.5rem;
    }}
    .drop-zone.drag-over {{
      border-color: var(--accent);
      background: hsla(var(--accent-hue), 70%, 65%, 0.05);
      color: var(--accent);
    }}

    /* Context menu */
    .context-menu {{
      position: fixed;
      background: var(--bg-modal);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 0.5rem;
      min-width: 160px;
      box-shadow: 0 8px 32px var(--shadow);
      backdrop-filter: blur(12px);
      z-index: 1000;
    }}

    .context-menu-item {{
      display: flex;
      align-items: center;
      gap: 0.75rem;
      padding: 0.75rem;
      border-radius: 8px;
      cursor: pointer;
      font-size: 0.875rem;
      color: var(--text-primary);
      transition: background 0.2s ease;
    }}
    .context-menu-item:hover {{
      background: var(--bg-glass);
    }}
    .context-menu-item.danger {{
      color: var(--error);
    }}

    .context-menu-separator {{
      height: 1px;
      background: var(--border);
      margin: 0.5rem 0;
    }}

    /* Responsive design */
    @media (max-width: 768px) {{
      .header {{
        padding: 1rem;
        flex-direction: column;
        align-items: stretch;
      }}

      .search-container {{
        min-width: unset;
      }}

      .toolbar {{
        justify-content: center;
        flex-wrap: wrap;
      }}

      .main {{
        grid-template-columns: 1fr;
        padding: 1rem;
        gap: 1rem;
      }}

      .file-list-header {{
        display: none;
      }}

      .file-item {{
        grid-template-columns: 1fr auto;
        padding: 1rem;
      }}

      .file-item > :nth-child(2),
      .file-item > :nth-child(3),
      .file-item > :nth-child(4),
      .file-item > :nth-child(5) {{
        display: none;
      }}

      .modal {{
        margin: 1rem;
        padding: 1.5rem;
      }}
    }}

    /* Utility classes */
    .hidden {{ display: none !important; }}
    .text-center {{ text-align: center; }}
    .text-muted {{ color: var(--text-muted); }}
    .text-success {{ color: var(--success); }}
    .text-error {{ color: var(--error); }}
    .text-warning {{ color: var(--warning); }}
    .font-mono {{ font-family: var(--font-mono); }}
    .fw-500 {{ font-weight: 500; }}
    .fw-600 {{ font-weight: 600; }}
  </style>
</head>
<body data-theme="dark">
  <!-- Loading overlay -->
  <div id="loader" class="loader hidden">
    <div class="spinner"></div>
  </div>

  <!-- Toast notifications -->
  <div id="toastContainer" class="toast-container"></div>

  <!-- Context menu -->
  <div id="contextMenu" class="context-menu hidden"></div>

  <!-- Modal overlay -->
  <div id="modalOverlay" class="modal-overlay hidden"></div>

  <!-- Header -->
  <header class="header">
    <a href="#" class="logo">
      <svg width="24" height="24" viewBox="0 0 24 24" fill="currentColor">
        <path d="M20 6h-2.18c.11-.31.18-.65.18-1a2.996 2.996 0 0 0-5.5-1.65l-.5.67-.5-.68C10.96 2.54 10.05 2 9 2 7.34 2 6 3.34 6 5c0 .35.07.69.18 1H4c-1.11 0-1.99.89-1.99 2L2 19c0 1.11.89 2 2 2h16c1.11 0 2-.89 2-2V8c0-1.11-.89-2-2-2zm-5-2c.55 0 1 .45 1 1s-.45 1-1 1-1-.45-1-1 .45-1 1-1zM9 4c.55 0 1 .45 1 1s-.45 1-1 1-1-.45-1-1 .45-1 1-1z"/>
      </svg>
      ADB File Manager
    </a>
    
    <div style="display: flex; gap: 0.5rem; align-items: center;">
      <div id="deviceStatus" class="device-status">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
          <path d="M17 1.01L7 1c-1.1 0-2 .9-2 2v18c0 1.1.9 2 2 2h10c1.1 0 2-.9 2-2V3c0-1.1-.9-1.99-2-1.99zM17 19H7V5h10v14z"/>
        </svg>
        <span>Checking device...</span>
      </div>
      <button id="addDeviceBtn" class="btn btn-secondary btn-icon" title="Add Wireless Device">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
          <path d="M19 13h-6v6h-2v-6H5v-2h6V5h2v6h6v2z"/>
        </svg>
      </button>
      <button id="switchDeviceBtn" class="btn btn-secondary btn-icon hidden" title="Switch Device">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
          <path d="M16 11c1.66 0 2.99-1.34 2.99-3S17.66 5 16 5c-1.66 0-3 1.34-3 3s1.34 3 3 3zm-8 0c1.66 0 2.99-1.34 2.99-3S9.66 5 8 5C6.34 5 5 6.34 5 8s1.34 3 3 3zm0 2c-2.33 0-7 1.17-7 3.5V19h14v-2.5c0-2.33-4.67-3.5-7-3.5zm8 0c-.29 0-.62.02-.97.05 1.16.84 1.97 1.97 1.97 3.45V19h6v-2.5c0-2.33-4.67-3.5-7-3.5z"/>
        </svg>
      </button>
    </div>

    <div class="search-container">
      <svg class="search-icon" width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
        <path d="M15.5 14h-.79l-.28-.27A6.471 6.471 0 0 0 16 9.5 6.5 6.5 0 1 0 9.5 16c1.61 0 3.09-.59 4.23-1.57l.27.28v.79l5 4.99L20.49 19l-4.99-5zm-6 0C7.01 14 5 11.99 5 9.5S7.01 5 9.5 5 14 7.01 14 9.5 11.99 14 9.5 14z"/>
      </svg>
      <input 
        id="searchInput" 
        class="search-input" 
        type="text" 
        placeholder="Search files... (fuzzy search enabled)"
        autocomplete="off"
      />
      <div id="searchResults" class="search-results hidden"></div>
    </div>

    <div class="toolbar">
      <label class="btn btn-secondary">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
          <path d="M9 16h6v-6h4l-7-7-7 7h4zm-4 2h14v2H5z"/>
        </svg>
        Upload
        <input id="fileInput" type="file" multiple class="hidden">
      </label>
      
      <button id="newFolderBtn" class="btn btn-secondary">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
          <path d="M20 6h-8l-2-2H4c-1.11 0-1.99.89-1.99 2L2 18c0 1.11.89 2 2 2h16c1.11 0 2-.89 2-2V8c0-1.11-.89-2-2-2zm-1 8h-3v3h-2v-3h-3v-2h3V9h2v3h3v2z"/>
        </svg>
        New Folder
      </button>

      <button id="backBtn" class="btn btn-secondary btn-icon" title="Back">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
          <path d="M20 11H7.83l5.59-5.59L12 4l-8 8 8 8 1.41-1.41L7.83 13H20v-2z"/>
        </svg>
      </button>

      <button id="refreshBtn" class="btn btn-secondary btn-icon" title="Refresh">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
          <path d="M17.65 6.35A7.958 7.958 0 0 0 12 4c-4.42 0-7.99 3.58-7.99 8s3.57 8 7.99 8c3.73 0 6.84-2.55 7.73-6h-2.08A5.99 5.99 0 0 1 12 18c-3.31 0-6-2.69-6-6s2.69-6 6-6c1.66 0 3.14.69 4.22 1.78L13 11h7V4l-2.35 2.35z"/>
        </svg>
      </button>

      <button id="themeToggle" class="btn btn-secondary btn-icon theme-toggle" title="Toggle theme">
        <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
          <path d="M20 8.69V4h-4.69L12 .69 8.69 4H4v4.69L.69 12 4 15.31V20h4.69L12 23.31 15.31 20H20v-4.69L23.31 12 20 8.69zM12 18c-3.31 0-6-2.69-6-6s2.69-6 6-6 6 2.69 6 6-2.69 6-6 6zm0-10c-2.21 0-4 1.79-4 4s1.79 4 4 4 4-1.79 4-4-1.79-4-4-4z"/>
        </svg>
      </button>
    </div>
  </header>

  <!-- Breadcrumbs -->
  <nav class="breadcrumbs">
    <span id="breadcrumbsNav"></span>
  </nav>

  <!-- Main content -->
  <main class="main">
    <!-- File list -->
    <div class="file-list">
      <!-- Drop zone for file uploads -->
      <div id="dropZone" class="drop-zone hidden">
        <svg class="empty-icon" viewBox="0 0 24 24" fill="currentColor">
          <path d="M14,2H6A2,2 0 0,0 4,4V20A2,2 0 0,0 6,22H18A2,2 0 0,0 20,20V8L14,2M18,20H6V4H13V9H18V20Z"/>
        </svg>
        <h3>Drop files here to upload</h3>
        <p>or click the upload button</p>
      </div>

      <!-- File list header -->
      <div class="file-list-header">
        <div>Name</div>
        <div>Size</div>
        <div>Type</div>
        <div>Owner</div>
        <div>Modified</div>
        <div>Actions</div>
      </div>

      <!-- File items -->
      <div id="fileList"></div>

      <!-- Empty state -->
      <div id="emptyState" class="empty-state hidden">
        <svg class="empty-icon" viewBox="0 0 24 24" fill="currentColor">
          <path d="M10,4H4C2.89,4 2,4.89 2,6V18A2,2 0 0,0 4,20H20A2,2 0 0,0 22,18V8C22,6.89 21.1,6 20,6H12L10,4Z"/>
        </svg>
        <h3>This folder is empty</h3>
        <p>Upload files or create a new folder to get started</p>
      </div>
    </div>

    <!-- Sidebar -->
    <aside class="sidebar">
      <!-- Filters -->
      <div class="sidebar-section">
        <h3 class="sidebar-title">Filters</h3>
        <div class="filter-group">
          <label class="filter-label">File Type</label>
          <select id="typeFilter" class="filter-select">
            <option value="">All files</option>
            <option value="dir">Folders</option>
            <option value="image">Images</option>
            <option value="video">Videos</option>
            <option value="audio">Audio</option>
            <option value="document">Documents</option>
            <option value="archive">Archives</option>
            <option value="code">Code</option>
          </select>
        </div>
        <div class="filter-group">
          <label class="filter-label">Sort by</label>
          <select id="sortBy" class="filter-select">
            <option value="name">Name</option>
            <option value="size">Size</option>
            <option value="date">Modified</option>
            <option value="type">Type</option>
          </select>
        </div>
        <div class="filter-group">
          <label class="filter-label">Order</label>
          <select id="sortOrder" class="filter-select">
            <option value="asc">Ascending</option>
            <option value="desc">Descending</option>
          </select>
        </div>
      </div>

      <!-- Storage info -->
      <div class="sidebar-section">
        <h3 class="sidebar-title">Storage</h3>
        <div id="storageInfo" class="text-muted">Loading...</div>
      </div>

      <!-- Quick actions -->
      <div class="sidebar-section">
        <h3 class="sidebar-title">Quick Actions</h3>
        <div style="display: flex; flex-direction: column; gap: 0.75rem;">
          <button id="bulkSelectBtn" class="btn btn-secondary">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
              <path d="M19,3H5C3.9,3 3,3.9 3,5V19A2,2 0 0,0 5,21H19A2,2 0 0,0 21,19V5C21,3.9 20.1,3 19,3M10,17L5,12L6.41,10.59L10,14.17L17.59,6.58L19,8L10,17Z"/>
            </svg>
            Bulk Select
          </button>
          <button id="deleteSelectedBtn" class="btn btn-secondary" style="color: var(--error);" disabled>
            <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
              <path d="M9,3V4H4V6H5V19A2,2 0 0,0 7,21H17A2,2 0 0,0 19,19V6H20V4H15V3H9M7,6H17V19H7V6M9,8V17H11V8H9M13,8V17H15V8H13Z"/>
            </svg>
            Delete Selected
          </button>
          <button id="compressBtn" class="btn btn-secondary" disabled>
            <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
              <path d="M16,12V4H17V2H7V4H8V12L6,14V16H11.2V22H12.8V16H18V14L16,12Z"/>
            </svg>
            Compress
          </button>
          <button id="shareBtn" class="btn btn-secondary" disabled>
            <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
              <path d="M18,16.08C17.24,16.08 16.56,16.38 16.04,16.85L8.91,12.7C8.96,12.47 9,12.24 9,12C9,11.76 8.96,11.53 8.91,11.3L15.96,7.19C16.5,7.69 17.21,8 18,8A3,3 0 0,0 21,5A3,3 0 0,0 18,2A3,3 0 0,0 15,5C15,5.24 15.04,5.47 15.09,5.7L8.04,9.81C7.5,9.31 6.79,9 6,9A3,3 0 0,0 3,12A3,3 0 0,0 6,15C6.79,15 7.5,14.69 8.04,14.19L15.16,18.34C15.11,18.55 15.08,18.77 15.08,19C15.08,20.61 16.39,21.91 18,21.91C19.61,21.91 20.92,20.61 20.92,19A2.92,2.92 0 0,0 18,16.08Z"/>
            </svg>
            Share
          </button>
        </div>
      </div>
    </aside>
  </main>

  <script>
    // Global variables
    const API_BASE = '';
    let SERIAL = new URLSearchParams(location.search).get('serial') || '';
    let pollInterval = null;
    let currentPath = '{start_path}';
    let currentFiles = [];
    let selectedFiles = new Set();
    let isBulkMode = false;
    let searchTimeout = null;
    let currentTheme = localStorage.getItem('theme') || 'dark';

    // DOM elements
    const elements = {{
      loader: document.getElementById('loader'),
      toastContainer: document.getElementById('toastContainer'),
      contextMenu: document.getElementById('contextMenu'),
      modalOverlay: document.getElementById('modalOverlay'),
      deviceStatus: document.getElementById('deviceStatus'),
      addDeviceBtn: document.getElementById('addDeviceBtn'),
      switchDeviceBtn: document.getElementById('switchDeviceBtn'),
      searchInput: document.getElementById('searchInput'),
      searchResults: document.getElementById('searchResults'),
      fileInput: document.getElementById('fileInput'),
      newFolderBtn: document.getElementById('newFolderBtn'),
      backBtn: document.getElementById('backBtn'),
      refreshBtn: document.getElementById('refreshBtn'),
      themeToggle: document.getElementById('themeToggle'),
      breadcrumbsNav: document.getElementById('breadcrumbsNav'),
      dropZone: document.getElementById('dropZone'),
      fileList: document.getElementById('fileList'),
      emptyState: document.getElementById('emptyState'),
      typeFilter: document.getElementById('typeFilter'),
      sortBy: document.getElementById('sortBy'),
      sortOrder: document.getElementById('sortOrder'),
      storageInfo: document.getElementById('storageInfo'),
      bulkSelectBtn: document.getElementById('bulkSelectBtn'),
      deleteSelectedBtn: document.getElementById('deleteSelectedBtn'),
      compressBtn: document.getElementById('compressBtn'),
      shareBtn: document.getElementById('shareBtn')
    }};

    // File type icons
    const FILE_ICONS = {{
      dir: `<svg class="file-icon icon-folder" viewBox="0 0 24 24" fill="currentColor"><path d="M10,4H4C2.89,4 2,4.89 2,6V18A2,2 0 0,0 4,20H20A2,2 0 0,0 22,18V8C22,6.89 21.1,6 20,6H12L10,4Z"/></svg>`,
      image: `<svg class="file-icon icon-image" viewBox="0 0 24 24" fill="currentColor"><path d="M8.5,13.5L11,16.5L14.5,12L19,18H5M21,19V5C21,3.89 20.1,3 19,3H5A2,2 0 0,0 3,5V19A2,2 0 0,0 5,21H19A2,2 0 0,0 21,19Z"/></svg>`,
      video: `<svg class="file-icon icon-video" viewBox="0 0 24 24" fill="currentColor"><path d="M17,10.5V7A1,1 0 0,0 16,6H4A1,1 0 0,0 3,7V17A1,1 0 0,0 4,18H16A1,1 0 0,0 17,17V13.5L21,17.5V6.5L17,10.5Z"/></svg>`,
      audio: `<svg class="file-icon icon-audio" viewBox="0 0 24 24" fill="currentColor"><path d="M14,3.23V5.29C16.89,6.15 19,8.83 19,12C19,15.17 16.89,17.85 14,18.71V20.77C18,19.86 21,16.28 21,12C21,7.72 18,4.14 14,3.23M16.5,12C16.5,10.23 15.5,8.71 14,7.97V16C15.5,15.29 16.5,13.76 16.5,12M3,9V15H7L12,20V4L7,9H3Z"/></svg>`,
      document: `<svg class="file-icon icon-document" viewBox="0 0 24 24" fill="currentColor"><path d="M13,9V3.5L18.5,9M6,2C4.89,2 4,2.89 4,4V20A2,2 0 0,0 6,22H18A2,2 0 0,0 20,20V8L14,2H6Z"/></svg>`,
      archive: `<svg class="file-icon icon-archive" viewBox="0 0 24 24" fill="currentColor"><path d="M14,2H6A2,2 0 0,0 4,4V20A2,2 0 0,0 6,22H18A2,2 0 0,0 20,20V8L14,2M18,20H6V4H13V9H18V20Z"/></svg>`,
      code: `<svg class="file-icon icon-code" viewBox="0 0 24 24" fill="currentColor"><path d="M9.4,16.6L4.8,12L9.4,7.4L8,6L2,12L8,18L9.4,16.6M14.6,16.6L19.2,12L14.6,7.4L16,6L22,12L16,18L14.6,16.6Z"/></svg>`,
      android: `<svg class="file-icon icon-android" viewBox="0 0 24 24" fill="currentColor"><path d="M17.6,9.48L16.69,8.18C17.06,7.5 17.28,6.71 17.28,5.86C17.28,3.33 15.25,1.31 12.72,1.31C10.19,1.31 8.16,3.33 8.16,5.86C8.16,6.71 8.38,7.5 8.75,8.18L7.84,9.48C4.82,8.96 2.5,6.34 2.5,3.18C2.5,3.13 2.5,3.08 2.5,3.04C2.5,1.36 3.86,0 5.54,0C7.22,0 8.58,1.36 8.58,3.04C8.58,3.08 8.58,3.13 8.58,3.18C8.58,5.54 10.36,7.5 12.72,7.5C15.08,7.5 16.86,5.54 16.86,3.18C16.86,3.13 16.86,3.08 16.86,3.04C16.86,1.36 18.22,0 19.9,0C21.58,0 22.94,1.36 22.94,3.04C22.94,3.08 22.94,3.13 22.94,3.18C22.94,6.34 20.62,8.96 17.6,9.48Z"/></svg>`,
      text: `<svg class="file-icon icon-text" viewBox="0 0 24 24" fill="currentColor"><path d="M14,2H6A2,2 0 0,0 4,4V20A2,2 0 0,0 6,22H18A2,2 0 0,0 20,20V8L14,2M18,20H6V4H13V9H18V20Z"/></svg>`,
      file: `<svg class="file-icon icon-file" viewBox="0 0 24 24" fill="currentColor"><path d="M14,2H6A2,2 0 0,0 4,4V20A2,2 0 0,0 6,22H18A2,2 0 0,0 20,20V8L14,2M18,20H6V4H13V9H18V20Z"/></svg>`
    }};

    // Utility functions
    function formatFileSize(bytes) {{
      if (bytes === 0) return '0 B';
      const k = 1024;
      const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
      const i = Math.floor(Math.log(bytes) / Math.log(k));
      return parseFloat((bytes / Math.pow(k, i)).toFixed(1)) + ' ' + sizes[i];
    }}

    function formatDate(dateStr) {{
      try {{
        const date = new Date(dateStr);
        return date.toLocaleDateString() + ' ' + date.toLocaleTimeString([], {{hour: '2-digit', minute:'2-digit'}});
      }} catch {{
        return dateStr;
      }}
    }}

    function showLoader() {{
      elements.loader.classList.remove('hidden');
    }}

    function hideLoader() {{
      elements.loader.classList.add('hidden');
    }}

    function showToast(message, type = 'success', duration = 4000) {{
      const toast = document.createElement('div');
      toast.className = `toast ${{type}}`;
      toast.textContent = message;
      
      elements.toastContainer.appendChild(toast);
      
      setTimeout(() => {{
        toast.style.animation = 'slideOutRight 0.3s forwards';
        setTimeout(() => toast.remove(), 300);
      }}, duration);
    }}

    function showModal(title, content, actions = []) {{
      const modal = document.createElement('div');
      modal.className = 'modal animate-scale';
      
      modal.innerHTML = `
        <div class="modal-header">
          <h3 class="modal-title">${{title}}</h3>
          <button class="modal-close" onclick="hideModal()">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor">
              <path d="M19,6.41L17.59,5L12,10.59L6.41,5L5,6.41L10.59,12L5,17.59L6.41,19L12,13.41L17.59,19L19,17.59L13.41,12L19,6.41Z"/>
            </svg>
          </button>
        </div>
        <div class="modal-content">${{content}}</div>
        <div class="modal-actions">${{actions.join('')}}</div>
      `;
      
      elements.modalOverlay.innerHTML = '';
      elements.modalOverlay.appendChild(modal);
      elements.modalOverlay.classList.remove('hidden');
    }}

    function hideModal() {{
      elements.modalOverlay.classList.add('hidden');
    }}

    function showConfirm(title, message) {{
      return new Promise(resolve => {{
        const actions = [
          `<button class="btn btn-secondary" onclick="hideModal(); window.confirmResolve(false)">Cancel</button>`,
          `<button class="btn" onclick="hideModal(); window.confirmResolve(true)">Confirm</button>`
        ];
        
        window.confirmResolve = resolve;
        showModal(title, `<p>${{message}}</p>`, actions);
      }});
    }}

    function showPrompt(title, label, defaultValue = '') {{
      return new Promise(resolve => {{
        const content = `
          <div class="form-group">
            <label class="form-label">${{label}}</label>
            <input id="promptInput" class="form-input" type="text" value="${{defaultValue}}" autocomplete="off">
          </div>
        `;
        
        const actions = [
          `<button class="btn btn-secondary" onclick="hideModal(); window.promptResolve(null)">Cancel</button>`,
          `<button class="btn" onclick="submitPrompt()">Submit</button>`
        ];
        
        window.promptResolve = resolve;
        window.submitPrompt = () => {{
          const value = document.getElementById('promptInput').value.trim();
          hideModal();
          window.promptResolve(value || null);
        }};
        
        showModal(title, content, actions);
        
        setTimeout(() => {{
          const input = document.getElementById('promptInput');
          input.focus();
          input.select();
          input.addEventListener('keydown', e => {{
            if (e.key === 'Enter') window.submitPrompt();
          }});
        }}, 100);
      }});
    }}

    // Theme management
    function setTheme(theme) {{
      document.body.setAttribute('data-theme', theme);
      localStorage.setItem('theme', theme);
      currentTheme = theme;
    }}

    function toggleTheme() {{
      setTheme(currentTheme === 'dark' ? 'light' : 'dark');
    }}

    // API functions
    async function apiRequest(endpoint, options = {{}}) {{
      const url = API_BASE + endpoint + (endpoint.includes('?') ? '&' : '?') + `serial=${{encodeURIComponent(SERIAL)}}`;
      
      try {{
        const response = await fetch(url, options);
        const data = await response.json();
        
        if (!data.ok) {{
          throw new Error(data.error || 'Request failed');
        }}
        
        return data;
      }} catch (error) {{
        console.error('API Error:', error);
        throw error;
      }}
    }}

    async function loadDeviceInfo() {{
      try {{
        const response = await fetch('/api/state');
        const data = await response.json();
        
        if (data.no_device) {{
          elements.deviceStatus.querySelector('span').textContent = 'No device connected';
          elements.deviceStatus.className = 'device-status error';
          elements.switchDeviceBtn.classList.add('hidden');
          showAddDeviceModal();
          return;
        }}

        if (data.needs_selection) {{
          elements.deviceStatus.querySelector('span').textContent = 'Select a device';
          elements.deviceStatus.className = 'device-status warning';
          elements.switchDeviceBtn.classList.remove('hidden');
          showSelectDeviceModal(data.live_devices);
          return;
        }}

        // We have an active device
        SERIAL = data.active_serial;
        const statusText = data.active_label || data.active_serial;
        elements.deviceStatus.querySelector('span').textContent = statusText;
        elements.deviceStatus.className = 'device-status connected';
        
        if (data.live_devices.length > 1) {{
            elements.switchDeviceBtn.classList.remove('hidden');
        }} else {{
            elements.switchDeviceBtn.classList.add('hidden');
        }}

        // Once device is active, load directory if not loaded
        if (currentFiles.length === 0) {{
            loadDirectory();
        }}

      }} catch (error) {{
        elements.deviceStatus.querySelector('span').textContent = 'ADB Error';
        elements.deviceStatus.className = 'device-status error';
        showToast(error.message, 'error');
      }}
    }}

    function showAddDeviceModal() {{
        if (pollInterval) clearInterval(pollInterval);
        const content = `
          <div class="form-group">
            <p style="margin-bottom: 1rem;">Plug a phone in over USB with USB debugging enabled. Once added, it reconnects wirelessly on its own next time.</p>
            <label class="form-label">Nickname (Optional)</label>
            <input id="deviceNickname" class="form-input" type="text" placeholder="My Phone">
            <div id="addDeviceProgress" style="margin-top: 1rem; color: var(--accent); font-weight: 500;"></div>
          </div>
        `;
        const actions = [
          `<button class="btn btn-secondary" onclick="cancelAddDevice()">Cancel</button>`,
          `<button id="startAddBtn" class="btn" onclick="startAddDevice()">Connect Wireless</button>`
        ];
        showModal('Add Wireless Device', content, actions);
    }}

    async function startAddDevice() {{
        const nickname = document.getElementById('deviceNickname').value.trim();
        document.getElementById('startAddBtn').disabled = true;
        try {{
            await fetch('/api/add_device/start', {{
                method: 'POST',
                body: JSON.stringify({{nickname}})
            }});
            pollInterval = setInterval(pollAddDevice, 1000);
        }} catch (e) {{
            showToast("Failed to start add device", "error");
        }}
    }}

    async function pollAddDevice() {{
        try {{
            const res = await fetch('/api/add_device/poll');
            const data = await res.json();
            const prog = document.getElementById('addDeviceProgress');
            if (prog) prog.textContent = data.message;
            if (data.phase === 'done' || data.phase === 'error') {{
                clearInterval(pollInterval);
                if (data.phase === 'done') {{
                    showToast("Device connected!", "success");
                    hideModal();
                    loadDeviceInfo();
                }} else {{
                    showToast(data.message, "error");
                    document.getElementById('startAddBtn').disabled = false;
                }}
            }}
        }} catch (e) {{}}
    }}

    async function cancelAddDevice() {{
        if (pollInterval) clearInterval(pollInterval);
        await fetch('/api/add_device/cancel', {{method: 'POST'}});
        hideModal();
    }}

    function showSelectDeviceModal(devices) {{
        let listHtml = devices.map(d => `
            <div class="search-result" style="margin-bottom: 0.5rem; border: 1px solid var(--border); border-radius: 8px;" onclick="selectDevice('${{d.serial}}')">
                <svg width="24" height="24" viewBox="0 0 24 24" fill="currentColor" style="flex-shrink: 0;">
                    <path d="M17 1.01L7 1c-1.1 0-2 .9-2 2v18c0 1.1.9 2 2 2h10c1.1 0 2-.9 2-2V3c0-1.1-.9-1.99-2-1.99zM17 19H7V5h10v14z"/>
                </svg>
                <div style="flex: 1;">
                    <div style="font-weight: bold; font-size: 14px;">${{d.nickname}}</div>
                    <div class="search-result-path">${{d.serial}} ${{d.is_wireless ? '(Wireless)' : '(USB)'}}</div>
                </div>
            </div>
        `).join('');
        const content = `
            <p style="margin-bottom: 1rem;">Multiple devices found. Please select one:</p>
            <div style="max-height: 300px; overflow-y: auto;">
                ${{listHtml}}
            </div>
        `;
        showModal('Select Device', content, [`<button class="btn btn-secondary" onclick="hideModal()">Close</button>`]);
    }}

    async function selectDevice(serial) {{
        hideModal();
        try {{
            await fetch('/api/select_device', {{
                method: 'POST',
                body: JSON.stringify({{serial}})
            }});
            loadDeviceInfo();
        }} catch (e) {{
            showToast("Failed to select device", "error");
        }}
    }}

    async function loadDirectory(path = currentPath) {{
      showLoader();
      currentPath = path;
      
      try {{
        const data = await apiRequest(`/api/list?path=${{encodeURIComponent(path)}}`);
        currentFiles = data.entries || [];
        
        updateBreadcrumbs(path);
        renderFileList();
        updateStorageInfo();
        
      }} catch (error) {{
        showToast(error.message, 'error');
        showEmptyState('Error loading directory', error.message);
      }} finally {{
        hideLoader();
      }}
    }}

    async function searchFiles(query) {{
      if (!query.trim()) {{
        elements.searchResults.classList.add('hidden');
        return;
      }}
      
      try {{
        const data = await apiRequest(`/api/search?q=${{encodeURIComponent(query)}}&path=${{encodeURIComponent(currentPath)}}`);
        renderSearchResults(data.results || []);
      }} catch (error) {{
        console.error('Search error:', error);
        elements.searchResults.classList.add('hidden');
      }}
    }}

    function renderSearchResults(results) {{
      if (!results.length) {{
        elements.searchResults.classList.add('hidden');
        return;
      }}
      
      elements.searchResults.innerHTML = results.map(result => `
        <div class="search-result" data-path="${{result.path}}" data-type="${{result.type}}">
          ${{FILE_ICONS[result.category] || FILE_ICONS.file}}
          <div>
            <div>${{result.name}}</div>
            <div class="search-result-path">${{result.dir}}</div>
          </div>
        </div>
      `).join('');
      
      elements.searchResults.classList.remove('hidden');
    }}

    function updateBreadcrumbs(path) {{
      const parts = path.split('/').filter(Boolean);
      let acc = '/';
      
      const breadcrumbs = [`<a href="#" data-path="/">Root</a>`];
      
      for (const part of parts) {{
        acc += part + '/';
        breadcrumbs.push(`<a href="#" data-path="${{acc}}">${{part}}</a>`);
      }}
      
      elements.breadcrumbsNav.innerHTML = breadcrumbs.join('<span class="breadcrumb-separator">/</span>');
    }}

    function renderFileList() {{
      const filteredFiles = getFilteredFiles();
      
      if (!filteredFiles.length) {{
        showEmptyState();
        return;
      }}
      
      hideEmptyState();
      
      elements.fileList.innerHTML = filteredFiles.map(file => `
        <div class="file-item" data-path="${{file.path}}" data-type="${{file.type}}" data-name="${{file.name}}">
          <div class="file-name">
            <input type="checkbox" class="file-checkbox ${{isBulkMode ? '' : 'hidden'}}" value="${{file.path}}" ${{selectedFiles.has(file.path) ? 'checked' : ''}}>
            ${{FILE_ICONS[file.category] || FILE_ICONS.file}}
            <span>${{file.name}}</span>
          </div>
          <div class="file-size">${{file.type === 'dir' ? '-' : formatFileSize(file.size)}}</div>
          <div class="file-size">${{file.category}}</div>
          <div class="file-size">${{file.owner || ''}}</div>
          <div class="file-date">${{formatDate(file.date)}}</div>
          <div class="file-actions">
            ${{file.type !== 'dir' ? `
              <button class="action-btn" data-action="download" title="Download">
                <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
                  <path d="M5,20H19V18H5M19,9H15V3H9V9H5L12,16L19,9Z"/>
                </svg>
              </button>
            ` : ''}}
            <button class="action-btn" data-action="rename" title="Rename">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
                <path d="M20.71,7.04C21.1,6.65 21.1,6 20.71,5.63L18.37,3.29C18,2.9 17.35,2.9 16.96,3.29L15.12,5.12L18.87,8.87M3,17.25V21H6.75L17.81,9.93L14.06,6.18L3,17.25Z"/>
              </svg>
            </button>
            <button class="action-btn" data-action="delete" title="Delete">
              <svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">
                <path d="M9,3V4H4V6H5V19A2,2 0 0,0 7,21H17A2,2 0 0,0 19,19V6H20V4H15V3H9M7,6H17V19H7V6M9,8V17H11V8H9M13,8V17H15V8H13Z"/>
              </svg>
            </button>
          </div>
        </div>
      `).join('');
    }}

    function getFilteredFiles() {{
      let filtered = [...currentFiles];
      
      // Apply type filter
      const typeFilter = elements.typeFilter.value;
      if (typeFilter) {{
        filtered = filtered.filter(file => {{
          if (typeFilter === 'dir') return file.type === 'dir';
          return file.category === typeFilter;
        }});
      }}
      
      // Apply sorting
      const sortBy = elements.sortBy.value;
      const sortOrder = elements.sortOrder.value;
      
      filtered.sort((a, b) => {{
        let aVal, bVal;
        
        switch (sortBy) {{
          case 'size':
            aVal = a.size || 0;
            bVal = b.size || 0;
            break;
          case 'date':
            aVal = new Date(a.date || 0).getTime();
            bVal = new Date(b.date || 0).getTime();
            break;
          case 'type':
            aVal = a.category || '';
            bVal = b.category || '';
            break;
          default:
            aVal = a.name.toLowerCase();
            bVal = b.name.toLowerCase();
        }}
        
        if (aVal < bVal) return sortOrder === 'asc' ? -1 : 1;
        if (aVal > bVal) return sortOrder === 'asc' ? 1 : -1;
        return 0;
      }});
      
      // Always put directories first unless sorting by size
      if (sortBy !== 'size') {{
        filtered.sort((a, b) => {{
          if (a.type === 'dir' && b.type !== 'dir') return -1;
          if (a.type !== 'dir' && b.type === 'dir') return 1;
          return 0;
        }});
      }}
      
      return filtered;
    }}

    function showEmptyState(title = 'This folder is empty', message = 'Upload files or create a new folder to get started') {{
      elements.emptyState.querySelector('h3').textContent = title;
      elements.emptyState.querySelector('p').textContent = message;
      elements.emptyState.classList.remove('hidden');
      elements.fileList.classList.add('hidden');
    }}

    function hideEmptyState() {{
      elements.emptyState.classList.add('hidden');
      elements.fileList.classList.remove('hidden');
    }}

    function updateStorageInfo() {{
      elements.storageInfo.textContent = `${{currentFiles.length}} items`;
    }}

    async function downloadFile(path, name) {{
      try {{
        showToast(`Downloading ${{name}}...`, 'info');
        
        const response = await fetch(`/api/download?path=${{encodeURIComponent(path)}}&serial=${{encodeURIComponent(SERIAL)}}`);
        
        if (!response.ok) {{
          throw new Error('Download failed');
        }}
        
        const blob = await response.blob();
        const url = URL.createObjectURL(blob);
        
        const a = document.createElement('a');
        a.href = url;
        a.download = name;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        
        URL.revokeObjectURL(url);
        showToast(`Downloaded ${{name}}`, 'success');
        
      }} catch (error) {{
        showToast(`Failed to download ${{name}}: ${{error.message}}`, 'error');
      }}
    }}

    async function deleteItem(path, isDir) {{
      const name = path.split('/').pop();
      const confirmed = await showConfirm(
        'Confirm Deletion',
        `Are you sure you want to delete "${{name}}"? This action cannot be undone.`
      );
      
      if (!confirmed) return;
      
      showLoader();
      try {{
        await apiRequest(`/api/delete?path=${{encodeURIComponent(path)}}&recursive=${{isDir ? 1 : 0}}`, {{
          method: 'POST'
        }});
        
        showToast(`Deleted ${{name}}`, 'success');
        loadDirectory();
        
      }} catch (error) {{
        showToast(`Failed to delete ${{name}}: ${{error.message}}`, 'error');
      }} finally {{
        hideLoader();
      }}
    }}

    async function renameItem(path) {{
      const name = path.split('/').pop();
      const newName = await showPrompt('Rename Item', `Enter new name for "${{name}}":`, name);
      
      if (!newName || newName === name) return;
      
      const newPath = path.substring(0, path.length - name.length) + newName;
      
      showLoader();
      try {{
        await apiRequest('/api/rename', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ src: path, dst: newPath }})
        }});
        
        showToast(`Renamed to ${{newName}}`, 'success');
        loadDirectory();
        
      }} catch (error) {{
        showToast(`Failed to rename: ${{error.message}}`, 'error');
      }} finally {{
        hideLoader();
      }}
    }}

    async function createFolder() {{
      const name = await showPrompt('New Folder', 'Enter folder name:');
      
      if (!name) return;
      
      const folderPath = currentPath + (currentPath.endsWith('/') ? '' : '/') + name;
      
      showLoader();
      try {{
        await apiRequest('/api/mkdir', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ path: folderPath }})
        }});
        
        showToast(`Created folder ${{name}}`, 'success');
        loadDirectory();
        
      }} catch (error) {{
        showToast(`Failed to create folder: ${{error.message}}`, 'error');
      }} finally {{
        hideLoader();
      }}
    }}

    async function uploadFiles(files) {{
      if (!files.length) return;
      
      showLoader();
      let successCount = 0;
      
      for (const file of files) {{
        try {{
          const formData = new FormData();
          formData.append('file', file);
          formData.append('path', currentPath);
          
          await fetch(`/api/upload?serial=${{encodeURIComponent(SERIAL)}}`, {{
            method: 'POST',
            body: formData
          }});
          
          successCount++;
        }} catch (error) {{
          showToast(`Failed to upload ${{file.name}}: ${{error.message}}`, 'error');
        }}
      }}
      
      hideLoader();
      
      if (successCount > 0) {{
        showToast(`Uploaded ${{successCount}} file(s)`, 'success');
        loadDirectory();
      }}
    }}

    function navigateUp() {{
      if (currentPath === '/') return;
      
      const parentPath = currentPath.replace(/\/$/, '').split('/').slice(0, -1).join('/') || '/';
      loadDirectory(parentPath);
    }}

    function updateBulkActions() {{
      const count = selectedFiles.size;
      elements.deleteSelectedBtn.disabled = count === 0;
      elements.compressBtn.disabled = count === 0;
      elements.shareBtn.disabled = count !== 1;
    }}

    async function showImagePreview(path, name) {{
      showLoader();
      try {{
        const data = await apiRequest(`/api/thumbnail?path=${{encodeURIComponent(path)}}`);
        const content = `
          <div style="text-align: center;">
            <img src="${{data.thumbnail}}" alt="${{name}}" style="max-width: 100%; max-height: 50vh; border-radius: 8px; box-shadow: 0 4px 12px var(--shadow);">
          </div>
        `;
        showModal(name, content, [
          `<button class="btn btn-secondary" onclick="hideModal()">Close</button>`,
          `<button class="btn" onclick="downloadFile('${{path}}', '${{name}}')">Download</button>`
        ]);
      }} catch (error) {{
        downloadFile(path, name);
      }} finally {{
        hideLoader();
      }}
    }}

    // Event listeners
    elements.bulkSelectBtn.addEventListener('click', () => {{
      isBulkMode = !isBulkMode;
      if (!isBulkMode) selectedFiles.clear();
      elements.bulkSelectBtn.classList.toggle('btn-secondary');
      elements.bulkSelectBtn.classList.toggle('btn');
      renderFileList();
      updateBulkActions();
    }});

    elements.deleteSelectedBtn.addEventListener('click', async () => {{
      if (selectedFiles.size === 0) return;
      const count = selectedFiles.size;
      const confirmed = await showConfirm(
        'Delete Selected Items',
        `Are you sure you want to delete ${{count}} selected item(s)? This action cannot be undone.`
      );
      if (!confirmed) return;

      showLoader();
      try {{
        await apiRequest('/api/bulk', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ operation: 'delete', files: Array.from(selectedFiles) }})
        }});
        showToast(`Deleted ${{count}} item(s)`, 'success');
        isBulkMode = false;
        selectedFiles.clear();
        elements.bulkSelectBtn.classList.add('btn-secondary');
        elements.bulkSelectBtn.classList.remove('btn');
        updateBulkActions();
        loadDirectory();
      }} catch (error) {{
        showToast(`Failed to delete items: ${{error.message}}`, 'error');
      }} finally {{
        hideLoader();
      }}
    }});

    elements.compressBtn.addEventListener('click', async () => {{
      if (selectedFiles.size === 0) return;
      const zipName = await showPrompt('Compress Files', 'Enter archive name:', 'archive.zip');
      if (!zipName) return;

      showLoader();
      try {{
        await apiRequest('/api/compress', {{
          method: 'POST',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ files: Array.from(selectedFiles), name: zipName, path: currentPath }})
        }});
        showToast(`Created ${{zipName}}`, 'success');
        isBulkMode = false;
        selectedFiles.clear();
        elements.bulkSelectBtn.classList.add('btn-secondary');
        elements.bulkSelectBtn.classList.remove('btn');
        updateBulkActions();
        loadDirectory();
      }} catch (error) {{
        showToast(`Failed to compress: ${{error.message}}`, 'error');
      }} finally {{
        hideLoader();
      }}
    }});

    elements.shareBtn.addEventListener('click', async () => {{
      if (selectedFiles.size !== 1) return;
      const path = Array.from(selectedFiles)[0];
      const filename = path.split('/').pop();
      
      showLoader();
      try {{
        const data = await apiRequest(`/api/qrcode?text=${{encodeURIComponent(path)}}`);
        const content = `
          <div style="text-align: center;">
            <p style="margin-bottom: 1rem;">QR Code for: <strong>${{filename}}</strong></p>
            <p style="font-size: 0.8rem; margin-bottom: 1rem; word-break: break-all; color: var(--text-muted);">${{path}}</p>
            <img src="${{data.qrcode}}" alt="QR Code" style="max-width: 100%; border-radius: 8px; box-shadow: 0 4px 12px var(--shadow);">
          </div>
        `;
        showModal('Share File Path', content, [
          `<button class="btn btn-secondary" onclick="hideModal()">Close</button>`
        ]);
      }} catch (error) {{
        showToast(`Failed to generate QR: ${{error.message}}`, 'error');
      }} finally {{
        hideLoader();
      }}
    }});

    if (elements.addDeviceBtn) elements.addDeviceBtn.addEventListener('click', showAddDeviceModal);
    if (elements.switchDeviceBtn) elements.switchDeviceBtn.addEventListener('click', async () => {{
        try {{
            const response = await fetch('/api/state');
            const data = await response.json();
            showSelectDeviceModal(data.live_devices);
        }} catch(e) {{}}
    }});

    elements.themeToggle.addEventListener('click', toggleTheme);
    elements.refreshBtn.addEventListener('click', () => loadDirectory());
    elements.backBtn.addEventListener('click', navigateUp);
    elements.newFolderBtn.addEventListener('click', createFolder);

    elements.fileInput.addEventListener('change', (e) => {{
      uploadFiles(Array.from(e.target.files));
      e.target.value = ''; // Reset input
    }});

    elements.searchInput.addEventListener('input', (e) => {{
      clearTimeout(searchTimeout);
      searchTimeout = setTimeout(() => searchFiles(e.target.value), 300);
    }});

    elements.searchInput.addEventListener('blur', () => {{
      setTimeout(() => elements.searchResults.classList.add('hidden'), 200);
    }});

    elements.searchResults.addEventListener('click', (e) => {{
      const result = e.target.closest('.search-result');
      if (!result) return;
      
      const path = result.dataset.path;
      const type = result.dataset.type;
      
      if (type === 'dir') {{
        loadDirectory(path);
      }} else {{
        downloadFile(path, path.split('/').pop());
      }}
      
      elements.searchResults.classList.add('hidden');
      elements.searchInput.value = '';
    }});

    elements.breadcrumbsNav.addEventListener('click', (e) => {{
      const link = e.target.closest('a[data-path]');
      if (!link) return;
      
      e.preventDefault();
      loadDirectory(link.dataset.path);
    }});

    elements.fileList.addEventListener('change', (e) => {{
      if (e.target.classList.contains('file-checkbox')) {{
        const path = e.target.value;
        if (e.target.checked) {{
          selectedFiles.add(path);
        }} else {{
          selectedFiles.delete(path);
        }}
        updateBulkActions();
      }}
    }});

    elements.fileList.addEventListener('click', (e) => {{
      const item = e.target.closest('.file-item');
      if (!item) return;

      const checkbox = e.target.closest('.file-checkbox');
      if (checkbox) return; // Handled by change event

      if (isBulkMode) {{
        const checkboxInput = item.querySelector('.file-checkbox');
        if (checkboxInput) {{
          checkboxInput.checked = !checkboxInput.checked;
          const path = checkboxInput.value;
          if (checkboxInput.checked) {{
            selectedFiles.add(path);
          }} else {{
            selectedFiles.delete(path);
          }}
          updateBulkActions();
        }}
        return;
      }}

      const action = e.target.closest('.action-btn');
      
      if (action) {{
        e.stopPropagation();
        const path = item.dataset.path;
        const type = item.dataset.type;
        const actionType = action.dataset.action;
        
        switch (actionType) {{
          case 'download':
            downloadFile(path, item.dataset.name);
            break;
          case 'rename':
            renameItem(path);
            break;
          case 'delete':
            deleteItem(path, type === 'dir');
            break;
        }}
      }} else {{
        const path = item.dataset.path;
        const type = item.dataset.type;
        
        if (type === 'dir') {{
          loadDirectory(path);
        }} else {{
          if (item.querySelector('.icon-image')) {{
            showImagePreview(path, item.dataset.name);
          }} else {{
            downloadFile(path, item.dataset.name);
          }}
        }}
      }}
    }});

    // Filter change handlers
    [elements.typeFilter, elements.sortBy, elements.sortOrder].forEach(element => {{
      element.addEventListener('change', renderFileList);
    }});

    // Drag and drop
    let dragCounter = 0;

    document.addEventListener('dragenter', (e) => {{
      e.preventDefault();
      dragCounter++;
      elements.dropZone.classList.remove('hidden');
      elements.dropZone.classList.add('drag-over');
    }});

    document.addEventListener('dragleave', (e) => {{
      e.preventDefault();
      dragCounter--;
      if (dragCounter === 0) {{
        elements.dropZone.classList.add('hidden');
        elements.dropZone.classList.remove('drag-over');
      }}
    }});

    document.addEventListener('dragover', (e) => {{
      e.preventDefault();
    }});

    document.addEventListener('drop', (e) => {{
      e.preventDefault();
      dragCounter = 0;
      elements.dropZone.classList.add('hidden');
      elements.dropZone.classList.remove('drag-over');
      
      const files = Array.from(e.dataTransfer.files);
      if (files.length > 0) {{
        uploadFiles(files);
      }}
    }});

    // Keyboard shortcuts
    document.addEventListener('keydown', (e) => {{
      if (e.ctrlKey || e.metaKey) {{
        switch (e.key) {{
          case 'r':
            e.preventDefault();
            loadDirectory();
            break;
          case 'u':
            e.preventDefault();
            elements.fileInput.click();
            break;
          case 'f':
            e.preventDefault();
            elements.searchInput.focus();
            break;
          case 'n':
            e.preventDefault();
            createFolder();
            break;
        }}
      }} else {{
        switch (e.key) {{
          case 'Escape':
            hideModal();
            elements.searchResults.classList.add('hidden');
            break;
          case 'F5':
            e.preventDefault();
            loadDirectory();
            break;
        }}
      }}
    }});

    // Initialize theme
    setTheme(currentTheme);

    // Load initial data
    loadDeviceInfo();
  </script>
</body>
</html>"""
    return Response(html, mimetype="text/html")

# Enhanced API endpoints
@app.get("/api/devices")
def api_devices():
    try:
        return jsonify({"ok": True, "devices": devices_list()})
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)})

@app.get("/api/list")
def api_list():
    path = request.args.get("path") or "/"
    serial = request.args.get("serial")
    try:
        entries = adb_ls(path, serial)
        return jsonify({"ok": True, "entries": entries, "path": path})
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)})

@app.get("/api/search")
def api_search():
    query = request.args.get("q", "").strip()
    path = request.args.get("path") or "/"
    serial = request.args.get("serial")
    max_results = int(request.args.get("limit", 100))
    
    if not query:
        return jsonify({"ok": True, "results": []})
    
    try:
        results = adb_search(query, path, serial, max_results)
        return jsonify({"ok": True, "results": results})
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)})

@app.get("/api/info")
def api_file_info():
    path = request.args.get("path")
    serial = request.args.get("serial")
    if not path:
        return jsonify({"ok": False, "error": "Missing path"}), 400
    
    try:
        info = adb_get_file_info(path, serial)
        return jsonify({"ok": True, "info": info})
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)})

@app.get("/api/download")
def api_download():
    path = request.args.get("path")
    serial = request.args.get("serial")
    if not path:
        abort(400)

    tmpdir = tempfile.mkdtemp(prefix="adb_dl_")
    filename = os.path.basename(path.rstrip("/")) or "download"
    local_path = os.path.join(tmpdir, filename)

    try:
        adb_pull(path, local_path, serial)
    except ADBError as e:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return jsonify({"ok": False, "error": str(e)}), 400

    response = send_file(local_path, as_attachment=True, download_name=filename)
    
    @response.call_on_close
    def cleanup():
        shutil.rmtree(tmpdir, ignore_errors=True)

    return response

@app.post("/api/upload")
def api_upload():
    serial = request.args.get("serial")
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "No file uploaded"}), 400
    
    path = request.form.get("path") or "/sdcard/"
    f = request.files["file"]
    if not f or not f.filename:
        return jsonify({"ok": False, "error": "Invalid file uploaded"}), 400

    safe_name = os.path.basename(f.filename.replace("\\", "/"))
    if not safe_name or safe_name in (".", ".."):
        return jsonify({"ok": False, "error": "Invalid filename"}), 400
    tmpdir = tempfile.mkdtemp(prefix="adb_up_")
    local_path = os.path.join(tmpdir, safe_name)
    try:
        f.save(local_path)
        remote_path = str(PurePosixPath(path) / safe_name)
        adb_push(local_path, remote_path, serial)
        return jsonify({"ok": True, "path": remote_path})
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

@app.post("/api/delete")
def api_delete():
    path = request.args.get("path")
    recursive = request.args.get("recursive", "0") == "1"
    serial = request.args.get("serial")
    if not path:
        return jsonify({"ok": False, "error": "Missing path"}), 400
    try:
        adb_rm(path, serial, recursive=recursive)
        return jsonify({"ok": True})
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)})

@app.post("/api/mkdir")
def api_mkdir():
    serial = request.args.get("serial")
    data = request.get_json(silent=True) or {}
    path = data.get("path")
    if not path:
        return jsonify({"ok": False, "error": "Missing path"}), 400
    try:
        adb_mkdir(path, serial)
        return jsonify({"ok": True})
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)})

@app.post("/api/rename")
def api_rename():
    serial = request.args.get("serial")
    data = request.get_json(silent=True) or {}
    src = data.get("src")
    dst = data.get("dst")
    if not src or not dst:
        return jsonify({"ok": False, "error": "Missing src/dst"}), 400
    try:
        adb_mv(src, dst, serial)
        return jsonify({"ok": True})
    except ADBError as e:
        return jsonify({"ok": False, "error": str(e)})

@app.post("/api/compress")
def api_compress():
    """Create a zip archive from multiple files"""
    serial = request.args.get("serial")
    data = request.get_json(silent=True) or {}
    files = data.get("files", [])
    output_name = os.path.basename(data.get("name", "archive.zip"))
    destination = data.get("path", "/sdcard/")
    
    if not files:
        return jsonify({"ok": False, "error": "No files selected"}), 400
    
    tmpdir = tempfile.mkdtemp(prefix="adb_zip_")
    try:
        output_path = os.path.join(tmpdir, output_name)
        create_zip_archive(files, output_path, serial)
        
        # Upload the zip back to device
        remote_path = str(PurePosixPath(destination) / output_name)
        adb_push(output_path, remote_path, serial)
        
        return jsonify({"ok": True, "path": remote_path})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

@app.get("/api/thumbnail")
def api_thumbnail():
    """Generate thumbnail for image files"""
    if not HAS_PIL:
        return jsonify({"ok": False, "error": "PIL not available"}), 400
    
    path = request.args.get("path")
    serial = request.args.get("serial")
    
    if not path:
        return jsonify({"ok": False, "error": "Missing path"}), 400
    
    tmpdir = tempfile.mkdtemp(prefix="adb_thumb_")
    try:
        filename = os.path.basename(path)
        local_path = os.path.join(tmpdir, filename)
        
        # Pull the file
        adb_pull(path, local_path, serial)
        
        # Generate thumbnail
        thumbnail_b64 = generate_thumbnail(local_path)
        
        if thumbnail_b64:
            return jsonify({"ok": True, "thumbnail": f"data:image/jpeg;base64,{thumbnail_b64}"})
        else:
            return jsonify({"ok": False, "error": "Failed to generate thumbnail"}), 400
            
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

@app.get("/api/qrcode")
def api_qrcode():
    """Generate QR code for file sharing"""
    if not HAS_QR:
        return jsonify({"ok": False, "error": "QR code library not available"}), 400
    
    text = request.args.get("text", "")
    
    if not text:
        return jsonify({"ok": False, "error": "Missing text"}), 400
    
    try:
        qr_b64 = generate_qr_code(text)
        
        if qr_b64:
            return jsonify({"ok": True, "qrcode": f"data:image/png;base64,{qr_b64}"})
        else:
            return jsonify({"ok": False, "error": "Failed to generate QR code"}), 400
            
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.get("/api/stats")
def api_stats():
    """Get storage statistics"""
    serial = request.args.get("serial")
    path = request.args.get("path", "/sdcard/")
    
    try:
        _ensure_device(serial)
        
        # Get disk usage stats
        cmd_str = f"df -h {_shell_quote(path)} 2>/dev/null || df {_shell_quote(path)}"
        cmd = _adb_cmd(serial, "shell", cmd_str)
        cp = _run(cmd)
        
        stats = {
            "total": "Unknown",
            "used": "Unknown",
            "available": "Unknown",
            "usage_percent": 0
        }
        
        if cp.returncode == 0 and cp.stdout.strip():
            lines = cp.stdout.strip().split('\n')
            if len(lines) >= 2:
                parts = lines[1].split()
                if len(parts) >= 5:
                    stats["total"] = parts[1]
                    stats["used"] = parts[2]
                    stats["available"] = parts[3]
                    try:
                        stats["usage_percent"] = int(parts[4].rstrip('%'))
                    except (ValueError, IndexError):
                        pass
        
        return jsonify({"ok": True, "stats": stats})
        
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400

@app.post("/api/bulk")
def api_bulk_operation():
    """Perform bulk operations on multiple files"""
    serial = request.args.get("serial")
    data = request.get_json(silent=True) or {}
    
    operation = data.get("operation")
    files = data.get("files", [])
    
    if not operation or not files:
        return jsonify({"ok": False, "error": "Missing operation or files"}), 400
    
    results = []
    errors = []
    
    try:
        if operation == "delete":
            for file_path in files:
                try:
                    adb_rm(file_path, serial, recursive=True)
                    results.append(file_path)
                except ADBError as e:
                    errors.append({"path": file_path, "error": str(e)})
        
        elif operation == "download":
            # Create a zip of all files for bulk download
            tmpdir = tempfile.mkdtemp(prefix="adb_bulk_")
            try:
                zip_path = os.path.join(tmpdir, "download.zip")
                create_zip_archive(files, zip_path, serial)
                
                # Return the zip file
                response = send_file(zip_path, as_attachment=True, download_name="files.zip")
                
                @response.call_on_close
                def cleanup():
                    shutil.rmtree(tmpdir, ignore_errors=True)
                
                return response
            except Exception as e:
                shutil.rmtree(tmpdir, ignore_errors=True)
                raise e
        
        else:
            return jsonify({"ok": False, "error": f"Unknown operation: {operation}"}), 400
        
        return jsonify({
            "ok": True,
            "processed": len(results),
            "errors": errors
        })
        
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 400


# Device Management API Routes

@app.route("/api/state")
def api_state():
    try_reconnect_known_devices(timeout_each=2)
    live = [d for d in devices_list() if d["state"] == "device"]

    with _lock:
        active = STATE["active_serial"]
        # Drop selection if it went offline
        if active and not any(d["serial"] == active for d in live):
            STATE["active_serial"] = None
            STATE["active_label"] = None
            active = None

        if not active and len(live) == 1:
            STATE["active_serial"] = live[0]["serial"]
            STATE["active_label"] = live[0]["nickname"]
            active = live[0]["serial"]

        return jsonify({
            "live_devices": live,
            "active_serial": active,
            "active_label": STATE["active_label"],
            "needs_selection": active is None and len(live) > 1,
            "no_device": len(live) == 0,
        })

@app.route("/api/select_device", methods=["POST"])
def api_select_device():
    data = request.get_json(force=True, silent=True) or {}
    serial = data.get("serial")
    live = [d for d in devices_list() if d["state"] == "device"]
    match = next((d for d in live if d["serial"] == serial), None)
    if not match:
        return jsonify({"ok": False, "error": "Device is not currently live"}), 400
    with _lock:
        STATE["active_serial"] = serial
        STATE["active_label"] = match["nickname"]
    return jsonify({"ok": True})

@app.route("/api/known_devices")
def api_known_devices():
    return jsonify(load_known_devices())

@app.route("/api/forget_device", methods=["POST"])
def api_forget_device():
    data = request.get_json(force=True, silent=True) or {}
    ip = data.get("ip")
    return jsonify(forget_device(ip))

def _add_device_worker(nickname):
    _set_add_status(phase="waiting_usb",
                     message="Plug in your phone via USB (and enable USB debugging)...",
                     result=None)
    try:
        while True:
            with _lock:
                if STATE["add_device"]["cancel"]:
                    _set_add_status(phase="idle", message="Cancelled.")
                    return

            devices = devices_list()
            usb_devices = [d for d in devices if not d["is_wireless"]]
            ready = next((d for d in usb_devices if d["state"] == "device"), None)
            unauthorized = next((d for d in usb_devices if d["state"] == "unauthorized"), None)

            if ready:
                break
            elif unauthorized:
                _set_add_status(phase="authorizing",
                                 message="Check your phone and tap 'Allow' for USB debugging...")
            else:
                _set_add_status(phase="waiting_usb",
                                 message="Waiting for a phone to be plugged in via USB...")

            time.sleep(3)  # poll every 3s so we don't spin the CPU

        _set_add_status(phase="setting_up", message="Device detected, starting setup...")
        result = setup_wireless_for_usb_device(
            ready["serial"], nickname=nickname,
            on_status=lambda msg: _set_add_status(message=msg),
        )
        if result["ok"]:
            with _lock:
                STATE["active_serial"] = f'{result["ip"]}:5555'
                STATE["active_label"] = nickname or result["ip"]
            _set_add_status(phase="done", message="Connected wirelessly.", result=result)
        else:
            _set_add_status(phase="error", message=result["error"], result=result)
    finally:
        with _lock:
            STATE["add_device"]["running"] = False
            STATE["add_device"]["cancel"] = False

@app.route("/api/add_device/start", methods=["POST"])
def api_add_device_start():
    data = request.get_json(force=True, silent=True) or {}
    nickname = data.get("nickname")
    with _lock:
        if STATE["add_device"]["running"]:
            return jsonify({"ok": False, "error": "Already in progress"}), 400
        STATE["add_device"]["running"] = True
        STATE["add_device"]["cancel"] = False
    t = threading.Thread(target=_add_device_worker, args=(nickname,), daemon=True)
    t.start()
    return jsonify({"ok": True})

@app.route("/api/add_device/poll")
def api_add_device_poll():
    with _lock:
        return jsonify(STATE["add_device"])

@app.route("/api/add_device/cancel", methods=["POST"])
def api_add_device_cancel():
    with _lock:
        STATE["add_device"]["cancel"] = True
    return jsonify({"ok": True})

# Error handlers
@app.errorhandler(404)
def not_found(e):
    return jsonify({"ok": False, "error": "Not found"}), 404

@app.errorhandler(500)
def server_error(e):
    return jsonify({"ok": False, "error": "Internal server error"}), 500

# Cleanup on shutdown
import atexit

@atexit.register
def cleanup_cache():
    """Clean up cache directory on exit"""
    if os.path.exists(CONFIG['CACHE_DIR']):
        shutil.rmtree(CONFIG['CACHE_DIR'], ignore_errors=True)

if __name__ == "__main__":
    # Attempt to reconnect to known wireless devices silently in the background
    threading.Thread(target=try_reconnect_known_devices, kwargs={"timeout_each": 2}, daemon=True).start()
    
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "5000"))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        port_busy = probe.connect_ex((host, port)) == 0
    if port_busy:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as fallback:
            fallback.bind((host, 0))
            port = fallback.getsockname()[1]
    debug_str = os.environ.get("DEBUG", "0").lower()
    debug = debug_str in ("1", "true", "yes", "on")
    
    print("=" * 70)
    print("  ADB File Manager")
    print("=" * 70)
    print(f"  Server: http://{host}:{port}")
    print(f"  Debug:  {debug}")
    print()
    print("  Features:")
    print("  • Fuzzy file search (FZF-style)")
    print("  • Modern glassmorphism UI")
    print("  • Drag & drop file upload")
    print("  • Advanced filtering & sorting")
    print("  • Bulk operations")
    print("  • File compression")
    print("  • Dark/Light theme")
    print("  • Keyboard shortcuts")
    print()
    print("  Keyboard Shortcuts:")
    print("  • Ctrl/Cmd + R    : Refresh")
    print("  • Ctrl/Cmd + U    : Upload files")
    print("  • Ctrl/Cmd + F    : Focus search")
    print("  • Ctrl/Cmd + N    : New folder")
    print("  • F5              : Refresh")
    print("  • Esc             : Close modals")
    print()
    print("  Optional dependencies:")
    if HAS_PIL:
        print("  ✓ Pillow installed - Image thumbnails enabled")
    else:
        print("  ✗ Pillow not installed - Run: pip install pillow")
    
    if HAS_QR:
        print("  ✓ qrcode installed - QR code sharing enabled")
    else:
        print("  ✗ qrcode not installed - Run: pip install qrcode")
    
    print()
    print("=" * 70)
    print()
    if os.environ.get("NO_BROWSER", "0").lower() not in ("1", "true", "yes"):
        webbrowser.open(f"http://127.0.0.1:{port}/")
    app.run(host=host, port=port, debug=debug, use_reloader=False) 
