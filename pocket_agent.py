#!/usr/bin/env python3
"""Pocket Terminal runner agent.

Runs on your own machine and executes what Pocket Terminal sends it, for real:
Python processes, pip installs and shell commands.

    export PT_TOKEN="$(openssl rand -hex 24)"
    export PT_WORKDIR="$HOME/pocket-workspace"
    python3 pocket_agent.py

Serve it over HTTPS (Caddy, nginx, or the URL your host gives you) before you
point the app at it. Every request must carry the token as a bearer token.
"""

import hmac
import json
import os
import platform
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

AGENT = "1.0"
TOKEN = os.environ.get("PT_TOKEN", "").strip()
ROOT = os.path.abspath(os.path.expanduser(os.environ.get("PT_WORKDIR", "~/pocket-workspace")))
PORT = int(os.environ.get("PORT", os.environ.get("PT_PORT", "8080")))
BIND = os.environ.get("PT_BIND", "0.0.0.0")
MAX_BODY = 8 * 1024 * 1024
RUNS = {}
LOCK = threading.Lock()

if not TOKEN:
    sys.exit("Set PT_TOKEN to a long random secret before starting the agent.")

os.makedirs(os.path.join(ROOT, ".pocket", "runs"), exist_ok=True)


def safe_path(relative):
    relative = str(relative or "").lstrip("/")
    target = os.path.abspath(os.path.join(ROOT, relative))
    if target != ROOT and not target.startswith(ROOT + os.sep):
        raise ValueError("path escapes the workspace")
    return target


def health():
    running = 0
    with LOCK:
        for run in RUNS.values():
            if run["proc"].poll() is None:
                running += 1
    return {
        "ok": True,
        "agent": AGENT,
        "python": platform.python_version(),
        "host": "%s %s" % (platform.system(), platform.release()),
        "workdir": ROOT,
        "pid": os.getpid(),
        "running": running,
    }


def sync(files):
    written = 0
    for item in files:
        target = safe_path(item.get("path"))
        if item.get("dir"):
            os.makedirs(target, exist_ok=True)
            continue
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(target, "w", encoding="utf-8") as handle:
            handle.write(item.get("content") or "")
        written += 1
    return {"written": written}


def start(spec):
    script = safe_path(spec.get("script"))
    if not os.path.isfile(script):
        raise ValueError("script not found on the host: %s" % spec.get("script"))
    cwd = safe_path(spec.get("cwd") or ".")
    if not os.path.isdir(cwd):
        cwd = ROOT
    env = dict(os.environ)
    for key, value in (spec.get("env") or {}).items():
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            env[key] = str(value)
    run_id = uuid.uuid4().hex[:12]
    log_path = os.path.join(ROOT, ".pocket", "runs", run_id + ".log")
    log = open(log_path, "w+b")
    args = [sys.executable, "-u", script] + [str(a) for a in (spec.get("args") or [])]
    proc = subprocess.Popen(
        args,
        cwd=cwd,
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        close_fds=True,
    )
    with LOCK:
        RUNS[run_id] = {
            "proc": proc,
            "log": log_path,
            "started": time.time(),
            "script": spec.get("script"),
        }
    return {"id": run_id, "pid": proc.pid}


def logs(run_id, offset):
    with LOCK:
        run = RUNS.get(run_id)
    if not run:
        raise ValueError("unknown run: %s" % run_id)
    proc = run["proc"]
    code = proc.poll()
    with open(run["log"], "rb") as handle:
        handle.seek(max(0, offset))
        chunk = handle.read(200000)
        position = handle.tell()
    return {
        "output": chunk.decode("utf-8", "replace"),
        "offset": position,
        "running": code is None,
        "exit_code": code,
    }


def stop(run_id):
    with LOCK:
        run = RUNS.get(run_id)
    if not run:
        raise ValueError("unknown run: %s" % run_id)
    proc = run["proc"]
    if proc.poll() is None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except Exception:
            proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except Exception:
                proc.kill()
    return {"stopped": True, "exit_code": proc.poll()}


def processes():
    items = []
    now = time.time()
    with LOCK:
        for run_id, run in RUNS.items():
            if run["proc"].poll() is not None:
                continue
            items.append({
                "id": run_id,
                "pid": run["proc"].pid,
                "script": run["script"],
                "uptime": int(now - run["started"]),
            })
    return {"processes": items}


def pip(packages):
    if not packages:
        raise ValueError("no packages given")
    proc = subprocess.run(
        [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input"] + list(packages),
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=600,
    )
    output = (proc.stdout or "") + (proc.stderr or "")
    return {"output": output[-8000:], "exit_code": proc.returncode}


def shell(command, cwd, timeout):
    base = safe_path(cwd or ".")
    if not os.path.isdir(base):
        base = ROOT
    marker = 'printf "__PT_PWD__%s" "$PWD"'
    wrapped = "cd %s 2>/dev/null || cd %s; %s; " % (json.dumps(base), json.dumps(ROOT), command) + marker
    proc = subprocess.run(["/bin/sh", "-lc", wrapped], capture_output=True, text=True, timeout=timeout)
    out = proc.stdout or ""
    position = out.rfind("__PT_PWD__")
    new_cwd = base
    if position >= 0:
        new_cwd = out[position + len("__PT_PWD__"):].strip() or base
        out = out[:position].rstrip()
    return {
        "stdout": out,
        "stderr": proc.stderr or "",
        "exit_code": proc.returncode,
        "cwd": new_cwd,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "PocketAgent/" + AGENT

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s" % (self.address_string(), fmt % args) + os.linesep)

    def authorized(self):
        header = self.headers.get("Authorization", "")
        return hmac.compare_digest(header, "Bearer " + TOKEN)

    def reply(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("request body too large")
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw or b"{}")

    def do_GET(self):
        if not self.authorized():
            return self.reply(401, {"error": "unauthorized"})
        path, _, query = self.path.partition("?")
        params = dict(part.split("=", 1) for part in query.split("&") if "=" in part)
        try:
            if path == "/health":
                return self.reply(200, health())
            if path == "/logs":
                return self.reply(200, logs(params.get("id", ""), int(params.get("offset") or 0)))
            if path == "/ps":
                return self.reply(200, processes())
            return self.reply(404, {"error": "unknown endpoint"})
        except Exception as error:
            return self.reply(400, {"error": str(error)})

    def do_POST(self):
        if not self.authorized():
            return self.reply(401, {"error": "unauthorized"})
        path = self.path.split("?")[0]
        try:
            data = self.read_body()
            if path == "/sync":
                return self.reply(200, sync(data.get("files") or []))
            if path == "/start":
                return self.reply(200, start(data))
            if path == "/stop":
                return self.reply(200, stop(data.get("id", "")))
            if path == "/pip":
                return self.reply(200, pip(data.get("packages") or []))
            if path == "/exec":
                return self.reply(200, shell(data.get("command", ""), data.get("cwd"), int(data.get("timeout") or 120)))
            return self.reply(404, {"error": "unknown endpoint"})
        except Exception as error:
            return self.reply(400, {"error": str(error)})


def main():
    server = ThreadingHTTPServer((BIND, PORT), Handler)
    print("Pocket Terminal agent %s" % AGENT)
    print("workspace: %s" % ROOT)
    print("python:    %s" % sys.version.split()[0])
    print("listening: http://%s:%d" % (BIND, PORT))
    print("Serve this over HTTPS, then paste that URL and the token into the app.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("stopped")


if __name__ == "__main__":
    main()
