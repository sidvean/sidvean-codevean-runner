import hmac
import os
import subprocess
import tempfile
from typing import Dict
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="Codevean Runner")
RUNNER_SECRET = os.environ.get("RUNNER_SECRET", "")
MAX_OUTPUT_CHARS = 65_536
MAX_FILES = 40
MAX_TOTAL_BYTES = 512 * 1024
SAFE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"


class RunRequest(BaseModel):
    language: str = Field(..., max_length=16)  # "c" or "python"
    code: str = Field(default="", max_length=200_000)
    files: Dict[str, str] = Field(default_factory=dict)
    entry: str = Field(default="", max_length=256)
    stdin: str = Field(default="", max_length=65_536)


def _truncate(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[:MAX_OUTPUT_CHARS] + "\n... [output truncated at 64 KB]"


def _safe_rel_path(raw: str) -> str:
    cleaned = raw.replace("\\", "/").strip().lstrip("/")
    if not cleaned or "\x00" in cleaned:
        raise HTTPException(status_code=400, detail="Invalid file path")
    parts = [p for p in cleaned.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        raise HTTPException(status_code=400, detail=f"Unsafe file path: {raw}")
    return "/".join(parts)


def _write_workspace(tmp: str, files: Dict[str, str]) -> list[str]:
    if len(files) > MAX_FILES:
        raise HTTPException(status_code=400, detail=f"Too many files (max {MAX_FILES})")
    total_bytes = 0
    written: list[str] = []
    real_tmp = os.path.realpath(tmp)
    for raw_path, content in files.items():
        rel = _safe_rel_path(raw_path)
        encoded = content.encode("utf-8")
        total_bytes += len(encoded)
        if total_bytes > MAX_TOTAL_BYTES:
            raise HTTPException(status_code=400, detail="Workspace exceeds 512 KB limit")
        dest = os.path.realpath(os.path.join(real_tmp, rel))
        if not dest.startswith(real_tmp + os.sep):
            raise HTTPException(status_code=400, detail="Path escapes workspace")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, "wb") as f:
            f.write(encoded)
        written.append(rel)
    return written


@app.get("/")
def root():
    return {"service": "codevean-runner", "status": "ok"}


@app.get("/health")
def health():
    return {"status": "ok", "languages": ["c", "python"], "multiFile": True}


@app.post("/run")
def run_code(req: RunRequest, authorization: str = Header(default="")):
    expected = f"Bearer {RUNNER_SECRET}"
    if not RUNNER_SECRET or not hmac.compare_digest(authorization, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")

    lang = req.language.strip().lower()
    with tempfile.TemporaryDirectory(prefix="codevean_") as tmp:
        safe_env = {"PATH": SAFE_PATH, "HOME": tmp, "TMPDIR": tmp}
        try:
            if lang == "c":
                workspace = dict(req.files) if req.files else {"main.c": req.code}
                written = _write_workspace(tmp, workspace)
                c_sources = [p for p in written if p.lower().endswith(".c")]
                if not c_sources:
                    raise HTTPException(status_code=400, detail="No .c source files provided")
                out = os.path.join(tmp, "a.out")
                comp = subprocess.run(
                    ["gcc", *c_sources, "-I.", "-O1", "-o", out, "-lm"],
                    cwd=tmp,
                    env=safe_env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if comp.returncode != 0:
                    return {
                        "stdout": "",
                        "stderr": _truncate(comp.stderr),
                        "exitCode": comp.returncode,
                    }
                res = subprocess.run(
                    [out],
                    input=req.stdin,
                    cwd=tmp,
                    env=safe_env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            elif lang == "python":
                workspace = dict(req.files) if req.files else {"main.py": req.code}
                written = _write_workspace(tmp, workspace)
                entry = _safe_rel_path(req.entry) if req.entry.strip() else (
                    "main.py" if "main.py" in written else next(
                        (p for p in written if p.lower().endswith(".py")), written[0]
                    )
                )
                if entry not in written:
                    raise HTTPException(status_code=400, detail=f"Entry file not found: {entry}")
                py_env = {**safe_env, "PYTHONPATH": tmp}
                res = subprocess.run(
                    ["python3", "-I", entry],
                    input=req.stdin,
                    cwd=tmp,
                    env=py_env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
            else:
                raise HTTPException(status_code=400, detail="Unsupported language (use 'c' or 'python')")

            return {
                "stdout": _truncate(res.stdout),
                "stderr": _truncate(res.stderr),
                "exitCode": res.returncode,
            }
        except subprocess.TimeoutExpired:
            return {
                "stdout": "",
                "stderr": "Execution timed out (5s limit).",
                "exitCode": 124,
            }
