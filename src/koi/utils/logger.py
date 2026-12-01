from __future__ import annotations

import base64
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from koi.session import wire_settings
from koi.utils.constants import ANSI_RE
from koi.utils.ui import (
    RST, DIM, BOLD, PUMPKIN, WHITE, SILVER, CORAL,
    gradient_text, colored_text, notify,
)

if TYPE_CHECKING:
    from koi.session import Session

_LOG_DIR         = Path.home() / ".koi" / "logs"
_CTRL            = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f]")
_PROMPT_SUFFIXES = ("$", "#", "❯", "% ")
_PROMPT_FRAGMENTS = ("└─$", "└─#", "┌──(", "PS C:\\", "PS>")
_MAX_LOG_BYTES   = 50 * 1024 * 1024


def log_dir() -> Path:
    _LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        _LOG_DIR.chmod(0o700)
    except OSError:
        pass
    return _LOG_DIR


def _clean(raw: bytes, encoding: str) -> str:
    text = raw.decode(encoding, errors="replace")
    text = ANSI_RE.sub("", text)
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _printable(text: str) -> bool:
    return any(c.isprintable() and c != " " for c in text)


def _is_prompt(line: str) -> bool:
    s = line.strip()
    if any(s.endswith(sfx) for sfx in _PROMPT_SUFFIXES):
        return True
    return any(frag in s for frag in _PROMPT_FRAGMENTS)


def _dim_ts(entry: dict) -> str:
    ts = datetime.fromtimestamp(entry["ts"]).strftime("%H:%M:%S")
    return f"{DIM}{ts}{RST}"


class SessionLogger:
    def __init__(self, path: Path):
        self.path = path
        # 0600 at creation regardless of umask; chmod also tightens older logs.
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        self._f = open(fd, "a", buffering=1, encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        try:
            self._bytes = path.stat().st_size
        except OSError:
            self._bytes = 0
        self._capped = False

    def _write(self, entry: dict) -> None:
        if self._capped:
            return
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        if self._bytes + len(line.encode("utf-8", errors="replace")) > _MAX_LOG_BYTES:
            self._capped = True
            marker = json.dumps(
                {"ts": time.time(), "type": "event",
                 "msg": f"log capped at {_MAX_LOG_BYTES} bytes"},
                ensure_ascii=False,
            ) + "\n"
            self._f.write(marker)
            return
        self._bytes += len(line.encode("utf-8", errors="replace"))
        self._f.write(line)

    def log_meta(self, sess: "Session") -> None:
        self._write({
            "ts": time.time(), "type": "meta",
            "id": sess.id, "ip": sess.addr[0], "port": sess.addr[1],
            "os": sess.os_type, "upgraded": sess.upgraded,
        })

    def log_input(self, data: bytes) -> None:
        if data:
            self._write({"ts": time.time(), "type": "input",
                         "data": base64.b64encode(data).decode()})

    def log_output(self, data: bytes) -> None:
        if data:
            self._write({"ts": time.time(), "type": "output",
                         "data": base64.b64encode(data).decode()})

    def log_event(self, msg: str) -> None:
        self._write({"ts": time.time(), "type": "event", "msg": msg})

    def close(self) -> None:
        try:
            self._f.close()
        except OSError:
            pass


class NullLogger:
    """No-op stand-in for --no-log: callers call log_* unguarded, so None would crash."""

    path = None

    def log_meta(self, sess: "Session") -> None:
        pass

    def log_input(self, data: bytes) -> None:
        pass

    def log_output(self, data: bytes) -> None:
        pass

    def log_event(self, msg: str) -> None:
        pass

    def close(self) -> None:
        pass


def start_logger(sess: "Session") -> SessionLogger:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    lg    = SessionLogger(log_dir() / f"{stamp}-{sess.id}-{sess.addr[0]}.log")
    lg.log_meta(sess)
    return lg


def list_logs() -> list[Path]:
    return sorted(log_dir().glob("*.log"), reverse=True)


def resolve_log(name: str) -> Path | None:
    """Paths must resolve directly inside ~/.koi/logs; bare names are substring-matched, never globbed."""
    root = log_dir().resolve()
    if "/" in name or "\\" in name or Path(name).is_absolute():
        candidate = Path(name).resolve()
        if candidate.parent == root and candidate.is_file():
            return candidate
        return None
    matches = sorted((q for q in root.glob("*.log") if name in q.name), reverse=True)
    return matches[0] if matches else None


def clear_log(path: Path) -> None:
    try:
        path.unlink()
        notify("success", f"Log cleared: {path.name}")
    except OSError as exc:
        notify("error", f"Failed to clear log {path.name}: {exc}")


def print_log_list() -> None:
    logs = list_logs()
    if not logs:
        notify("status", f"No logs found in {log_dir()}")
        return
    print()
    for p in logs:
        size     = p.stat().st_size
        size_str = f"{size // 1024}K" if size >= 1024 else f"{size}B"
        print(f"  {colored_text(p.name, PUMPKIN)}  {colored_text(size_str, SILVER)}")
    print()


def _render_meta(entry: dict) -> None:
    sid     = entry["id"]
    sep     = colored_text("─" * 64, PUMPKIN)
    sess_id = BOLD + colored_text("Session #" + str(sid), WHITE) + RST
    target  = colored_text(entry["ip"] + ":" + str(entry["port"]), PUMPKIN)
    os_tag  = colored_text("[" + (entry.get("os") or "?") + "]", SILVER)
    print(sep + "\n  " + sess_id + "  " + target + "  " + os_tag + "\n" + sep + "\n")


def _render_cmd(ts_str: str, cmd: str) -> None:
    print(ts_str + "  " + colored_text("❯", PUMPKIN) + "  " + colored_text(cmd, WHITE))


def _render_output_line(ts_str: str, line: str) -> None:
    print(ts_str + "     " + colored_text(line, SILVER))


def _render_event(entry: dict) -> None:
    msg    = entry["msg"]
    ts_str = _dim_ts(entry)

    if msg.startswith("exec  "):
        cmd = msg[6:].strip()
        m   = re.match(r'\(\s*(.+?)\s*\)\s*>\s*/dev/tcp/\S+', cmd)
        _render_cmd(ts_str, m.group(1).strip() if m else cmd)

    elif msg.startswith("module_start  "):
        print("\n" + gradient_text("[+] module " + msg[14:].strip() + " started", PUMPKIN, WHITE))

    elif msg.startswith("module_end  "):
        print(gradient_text("[-] module " + msg[12:].strip() + " end", CORAL, SILVER) + "\n")

    elif msg == "upgrade_start":
        print("\n" + gradient_text("[+] Upgrading to interactive PTY", PUMPKIN, WHITE))

    elif msg == "upgrade_done":
        print(gradient_text("[✔] PTY upgrade done", CORAL, SILVER) + "\n")

    else:
        print("\n" + DIM + "/!\\  " + msg + "  /!\\" + RST + "\n")


def review(name: str) -> None:
    path = resolve_log(name)
    if path is None:
        notify("error", f"Log not found: {name}")
        sys.exit(1)

    encoding = "utf-8"
    input_buf = b""
    output_buf = ""
    accepting_output = False
    last_cmd = ""

    def _flush_output(ts_str: str) -> None:
        nonlocal output_buf
        for line in output_buf.splitlines():
            stripped = _CTRL.sub("", line).strip()
            if (not stripped or not _printable(stripped)
                    or stripped.lower() == last_cmd.lower()
                    or _is_prompt(stripped)
                    or "__KOI_" in stripped):
                continue
            _render_output_line(ts_str, stripped)
        output_buf = ""

    def _flush_all(ts_str: str) -> None:
        nonlocal input_buf, accepting_output, last_cmd
        _flush_output(ts_str)
        input_buf = b""
        accepting_output = False
        last_cmd = ""

    print()
    with open(path, encoding="utf-8") as f:
        for raw_line in f:
            raw_line = raw_line.strip()
            if not raw_line:
                continue
            try:
                entry = json.loads(raw_line)
            except json.JSONDecodeError:
                continue

            kind = entry.get("type")
            ts_str = _dim_ts(entry)

            if kind == "meta":
                encoding, _ = wire_settings(entry.get("os"))
                _render_meta(entry)

            elif kind == "input":
                chunk = base64.b64decode(entry["data"])
                if chunk in (b"\r", b"\n", b"\r\n"):
                    _flush_output(ts_str)
                    cmd = _CTRL.sub("", _clean(input_buf, encoding)).strip()
                    if cmd and _printable(cmd):
                        _render_cmd(ts_str, cmd)
                        last_cmd = cmd
                    input_buf = b""
                    accepting_output = True
                else:
                    input_buf += chunk

            elif kind == "output":
                if not accepting_output:
                    continue
                output_buf += _clean(base64.b64decode(entry["data"]), encoding)

            elif kind == "event":
                _flush_all(ts_str)
                accepting_output = True
                _render_event(entry)

    _flush_output(_dim_ts({"ts": time.time()}))
    print()