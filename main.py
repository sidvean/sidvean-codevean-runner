import hmac
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

app = FastAPI()
MAX_OUTPUT_CHARS = 65_536
RUN_ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "LANG": "C.UTF-8",
}


class RunRequest(BaseModel):
    language: Literal["c", "python"]
    code: str
    stdin: str = ""


def _text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _result(returncode: int | None, stdout: str | bytes | None, stderr: str | bytes | None, timed_out: bool = False) -> dict:
    return {
        "returncode": returncode,
        "stdout": _text(stdout)[:MAX_OUTPUT_CHARS],
        "stderr": _text(stderr)[:MAX_OUTPUT_CHARS],
        "timed_out": timed_out,
    }


def _run(command: list[str], cwd: Path, stdin: str, timeout: int) -> dict:
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            env=RUN_ENV,
            input=stdin,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return _result(None, exc.stdout, exc.stderr, timed_out=True)
    return _result(completed.returncode, completed.stdout, completed.stderr)


@app.get("/")
def root():
    return {"service": "codevean-runner", "status": "ok"}

@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/run")
def run_code(payload: RunRequest, authorization: str | None = Header(default=None)) -> dict:
    secret = os.environ.get("RUNNER_SECRET")
    if not secret:
        raise HTTPException(status_code=503, detail="Runner secret is not configured")

    scheme, separator, supplied_secret = (authorization or "").partition(" ")
    if (
        not separator
        or scheme.lower() != "bearer"
        or not hmac.compare_digest(supplied_secret.encode("utf-8"), secret.encode("utf-8"))
    ):
        raise HTTPException(status_code=401, detail="Invalid bearer token")

    with tempfile.TemporaryDirectory(prefix="runner-") as temp_dir:
        workdir = Path(temp_dir)
        if payload.language == "c":
            source = workdir / "main.c"
            source.write_text(payload.code, encoding="utf-8")
            compiled = _run(["gcc", "main.c", "-O1", "-o", "a.out", "-lm"], workdir, "", 10)
            if compiled["timed_out"] or compiled["returncode"] != 0:
                return {"stage": "compile", **compiled}
            result = _run([str(workdir / "a.out")], workdir, payload.stdin, 5)
        else:
            source = workdir / "main.py"
            source.write_text(payload.code, encoding="utf-8")
            result = _run(["python3", "-I", str(source)], workdir, payload.stdin, 5)

    return {"stage": "run", **result}
