import asyncio
import json
import os
import pty
import shutil
import signal
import subprocess
import tempfile
import termios
import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Dict, Optional

from fastapi import FastAPI, Header, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import BaseModel

try:
    import firebase_admin
    from firebase_admin import auth as firebase_auth, credentials
except ImportError:
    firebase_admin = None
    firebase_auth = None
    credentials = None

app = FastAPI(title="Codevean Cloud Runner")

# --- Config ---
RUNNER_BEARER_TOKEN = os.getenv("RUNNER_BEARER_TOKEN", "").strip()
FIREBASE_SERVICE_ACCOUNT_JSON = os.getenv("FIREBASE_SERVICE_ACCOUNT_JSON", "").strip()
RATE_LIMIT_MAX_RUNS = int(os.getenv("RATE_LIMIT_MAX_RUNS", "20"))
RATE_LIMIT_WINDOW_SEC = int(os.getenv("RATE_LIMIT_WINDOW_SEC", "60"))
HTTP_RUN_TIMEOUT_SEC = int(os.getenv("HTTP_RUN_TIMEOUT_SEC", "15"))
WS_RUN_TIMEOUT_SEC = int(os.getenv("WS_RUN_TIMEOUT_SEC", "60"))
COMPILE_TIMEOUT_SEC = int(os.getenv("COMPILE_TIMEOUT_SEC", "15"))
MAX_FILES = 40
MAX_TOTAL_BYTES = 512 * 1024

_firebase_ready = False
if firebase_admin and FIREBASE_SERVICE_ACCOUNT_JSON:
    try:
        cred = credentials.Certificate(json.loads(FIREBASE_SERVICE_ACCOUNT_JSON))
        firebase_admin.initialize_app(cred)
        _firebase_ready = True
    except Exception:
        _firebase_ready = False

_rate_buckets: Dict[str, deque] = defaultdict(deque)


def _check_rate_limit(subject: str) -> None:
    now = time.monotonic()
    bucket = _rate_buckets[subject]
    while bucket and now - bucket[0] > RATE_LIMIT_WINDOW_SEC:
        bucket.popleft()
    if len(bucket) >= RATE_LIMIT_MAX_RUNS:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit reached ({RATE_LIMIT_MAX_RUNS} runs/min). Try again in a moment.",
        )
    bucket.append(now)


def _verify_bearer(auth_header: Optional[str]) -> str:
    if not RUNNER_BEARER_TOKEN and not _firebase_ready:
        return "anonymous"

    if not auth_header or not auth_header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Missing Bearer token.")
    token = auth_header[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Empty Bearer token.")

    if RUNNER_BEARER_TOKEN and token == RUNNER_BEARER_TOKEN:
        return "static_token"

    if _firebase_ready and firebase_auth:
        try:
            decoded = firebase_auth.verify_id_token(token)
            return f"uid:{decoded['uid']}"
        except Exception:
            raise HTTPException(status_code=401, detail="Invalid or expired Firebase ID token.")

    raise HTTPException(status_code=401, detail="Invalid Bearer token.")


def _safe_rel_path(raw: str) -> Optional[Path]:
    cleaned = raw.strip().replace("\\", "/").lstrip("/")
    if not cleaned:
        return None
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return None
    return Path(*parts)


def _materialize_workspace(
    workdir: Path,
    language: str,
    code: str,
    files: Optional[Dict[str, str]],
    entry: Optional[str],
) -> Path:
    default_entry = "main.c" if language == "c" else "main.py"
    written = 0
    total_bytes = 0
    if files:
        for raw_path, content in files.items():
            if written >= MAX_FILES:
                break
            rel = _safe_rel_path(raw_path)
            if not rel:
                continue
            data = (content or "").encode("utf-8")
            if total_bytes + len(data) > MAX_TOTAL_BYTES:
                continue
            dest = (workdir / rel).resolve()
            if not str(dest).startswith(str(workdir.resolve())):
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            written += 1
            total_bytes += len(data)

    entry_rel = _safe_rel_path(entry or "") or Path(default_entry)
    entry_path = (workdir / entry_rel).resolve()
    if not str(entry_path).startswith(str(workdir.resolve())):
        entry_path = (workdir / default_entry).resolve()
    if not entry_path.exists():
        entry_path.parent.mkdir(parents=True, exist_ok=True)
        entry_path.write_text(code or "", encoding="utf-8")
    return entry_path


def _compile_c(workdir: Path, entry_path: Path):
    c_files = sorted(str(p) for p in workdir.rglob("*.c"))
    if str(entry_path) not in c_files and entry_path.suffix.lower() == ".c":
        c_files.insert(0, str(entry_path))
    bin_path = workdir / "app_bin"
    cmd = ["gcc", "-O0", "-Wall", *c_files, "-lm", "-o", str(bin_path)]
    proc = subprocess.run(
        cmd,
        cwd=str(workdir),
        capture_output=True,
        text=True,
        timeout=COMPILE_TIMEOUT_SEC,
    )
    return bin_path, proc


class RunRequest(BaseModel):
    language: str
    code: str = ""
    stdin: str = ""
    files: Optional[Dict[str, str]] = None
    entry: Optional[str] = None


@app.get("/health")
def health():
    return {"status": "ok", "interactive": True}


@app.post("/run")
def run_code(req: RunRequest, authorization: Optional[str] = Header(default=None)):
    subject = _verify_bearer(authorization)
    _check_rate_limit(subject)

    lang = req.language.strip().lower()
    if lang not in ("c", "python"):
        raise HTTPException(status_code=400, detail=f"Unsupported language: {req.language}")

    tmpdir = Path(tempfile.mkdtemp(prefix="codevean_run_"))
    try:
        entry_path = _materialize_workspace(tmpdir, lang, req.code, req.files, req.entry)
        if lang == "c":
            bin_path, comp = _compile_c(tmpdir, entry_path)
            if comp.returncode != 0:
                return {"stdout": comp.stdout, "stderr": comp.stderr, "exitCode": comp.returncode}
            cmd = [str(bin_path)]
        else:
            cmd = ["python3", "-u", str(entry_path)]

        try:
            proc = subprocess.run(
                cmd,
                cwd=str(tmpdir),
                input=req.stdin or "",
                capture_output=True,
                text=True,
                timeout=HTTP_RUN_TIMEOUT_SEC,
            )
            return {"stdout": proc.stdout, "stderr": proc.stderr, "exitCode": proc.returncode}
        except subprocess.TimeoutExpired as exc:
            return {
                "stdout": exc.stdout or "",
                "stderr": (exc.stderr or "") + f"\nTimed out after {HTTP_RUN_TIMEOUT_SEC}s.",
                "exitCode": 124,
            }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


@app.websocket("/ws/run")
async def ws_run_code(websocket: WebSocket):
    auth_header = websocket.headers.get("authorization")
    try:
        subject = _verify_bearer(auth_header)
        _check_rate_limit(subject)
    except HTTPException as exc:
        await websocket.close(code=1008, reason=str(exc.detail))
        return

    await websocket.accept()
    tmpdir = Path(tempfile.mkdtemp(prefix="codevean_ws_"))
    master_fd: Optional[int] = None
    proc: Optional[subprocess.Popen] = None

    async def send_frame(payload: dict):
        try:
            await websocket.send_text(json.dumps(payload))
        except Exception:
            pass

    def kill_proc():
        nonlocal proc
        if proc and proc.poll() is None:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    try:
        raw_start = await asyncio.wait_for(websocket.receive_text(), timeout=15)
        start = json.loads(raw_start)
        if start.get("type") != "start":
            await send_frame({"type": "error", "message": "Expected start frame."})
            return

        lang = str(start.get("language", "")).strip().lower()
        if lang not in ("c", "python"):
            await send_frame({"type": "error", "message": f"Unsupported language: {lang}"})
            return

        entry_path = _materialize_workspace(
            tmpdir,
            lang,
            str(start.get("code", "")),
            start.get("files"),
            start.get("entry"),
        )

        if lang == "c":
            await send_frame({"type": "status", "message": "Compiling C workspace..."})
            try:
                bin_path, comp = await asyncio.to_thread(_compile_c, tmpdir, entry_path)
            except subprocess.TimeoutExpired:
                await send_frame({"type": "error", "message": "Compilation timed out."})
                return

            if comp.stderr:
                await send_frame({"type": "output", "stream": "stderr", "data": comp.stderr})
            if comp.returncode != 0:
                await send_frame({"type": "exit", "exitCode": comp.returncode, "timedOut": False})
                return
            cmd = [str(bin_path)]
        else:
            cmd = ["python3", "-u", str(entry_path)]

        # Open a real Linux PTY so glibc flushes printf() prompts before scanf() automatically,
        # and disable PTY ECHO so the Android client echoes user input cleanly once.
        master_fd, slave_fd = pty.openpty()
        attrs = termios.tcgetattr(slave_fd)
        attrs[3] &= ~termios.ECHO
        termios.tcsetattr(slave_fd, termios.TCSANOW, attrs)

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        env["TERM"] = "dumb"

        proc = subprocess.Popen(
            cmd,
            cwd=str(tmpdir),
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
        os.close(slave_fd)

        initial_stdin = str(start.get("initialStdin", ""))
        if initial_stdin:
            os.write(master_fd, initial_stdin.encode("utf-8"))

        loop = asyncio.get_running_loop()
        output_queue: asyncio.Queue = asyncio.Queue()

        def on_pty_readable():
            try:
                chunk = os.read(master_fd, 4096)
                if chunk:
                    output_queue.put_nowait(chunk.decode("utf-8", errors="replace"))
                else:
                    loop.remove_reader(master_fd)
                    output_queue.put_nowait(None)
            except OSError:
                try:
                    loop.remove_reader(master_fd)
                except Exception:
                    pass
                output_queue.put_nowait(None)

        loop.add_reader(master_fd, on_pty_readable)

        async def pump_output():
            while True:
                item = await output_queue.get()
                if item is None:
                    break
                await send_frame({"type": "output", "stream": "stdout", "data": item})

        async def pump_input():
            try:
                while True:
                    raw = await websocket.receive_text()
                    msg = json.loads(raw)
                    msg_type = msg.get("type")
                    if msg_type == "stdin":
                        data = str(msg.get("data", ""))
                        if data and master_fd is not None:
                            os.write(master_fd, data.encode("utf-8"))
                    elif msg_type == "eof":
                        if master_fd is not None:
                            os.write(master_fd, b"\x04")
                    elif msg_type == "kill":
                        kill_proc()
                        break
            except (WebSocketDisconnect, Exception):
                kill_proc()

        output_task = asyncio.create_task(pump_output())
        input_task = asyncio.create_task(pump_input())

        timed_out = False
        try:
            exit_code = await asyncio.wait_for(
                asyncio.to_thread(proc.wait),
                timeout=WS_RUN_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            timed_out = True
            kill_proc()
            exit_code = 124

        # Drain any trailing output briefly after exit
        try:
            await asyncio.wait_for(output_task, timeout=1.0)
        except asyncio.TimeoutError:
            output_task.cancel()
        input_task.cancel()

        await send_frame({"type": "exit", "exitCode": exit_code, "timedOut": timed_out})
    except WebSocketDisconnect:
        kill_proc()
    except Exception as exc:
        kill_proc()
        await send_frame({"type": "error", "message": f"Runner error: {exc}"})
    finally:
        kill_proc()
        if master_fd is not None:
            try:
                asyncio.get_running_loop().remove_reader(master_fd)
            except Exception:
                pass
            try:
                os.close(master_fd)
            except OSError:
                pass
        shutil.rmtree(tmpdir, ignore_errors=True)
