"""
App Server Lifecycle
====================

Start the application when needed and stops it afterwards.

"""

import asyncio
import os
import signal
import socket
import subprocess
import time
from pathlib import Path
from typing import Optional


APP_PORTS = (3001, 5173)
START_TIMEOUT_SECONDS = 120


def port_open(port: int, host: str = "localhost", timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _tail(path: Path, lines: int = 15) -> str:
    try:
        return "\n".join(path.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return "(no log)"


class AppServer:
    def __init__(
        self,
        project_dir: Path,
        log_path: Path,
        ports: tuple = APP_PORTS,
        timeout: float = START_TIMEOUT_SECONDS,
        allow_reuse: bool = True,
    ):
        self.project_dir = Path(project_dir)
        self.log_path = Path(log_path)
        self.ports = tuple(ports)
        self.timeout = timeout
        self.allow_reuse = allow_reuse
        self.proc: Optional[subprocess.Popen] = None
        self.reused = False

    def _all_up(self) -> bool:
        return all(port_open(p) for p in self.ports)

    async def start(self) -> Optional[str]:
        if self._all_up():
            if not self.allow_reuse:
                return (f"ports {list(self.ports)} are already serving an app the harness did not start "
                        "(it may be running stale code). Stop it and re-run so the harness can start a fresh one.")
            self.reused = True
            return None

        busy = [p for p in self.ports if port_open(p)]
        if busy:
            return (f"ports {busy} are already in use but not all of {list(self.ports)} are serving. "
                    "Stop whatever is holding them (e.g. `lsof -i :PORT`) and re-run.")

        init = self.project_dir / "init.sh"
        if not init.exists():
            return "init.sh does not exist in the project"

        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        log = open(self.log_path, "wb")
        self.proc = subprocess.Popen(
            ["bash", str(init)],
            cwd=self.project_dir,
            stdout=log,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,  
        )
        log.close()

        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            if self._all_up():
                return None
            code = self.proc.poll()
            if code not in (None, 0): 
                await self.stop()
                return f"init.sh exited with code {code}:\n{_tail(self.log_path)}"
            await asyncio.sleep(1)

        await self.stop()
        return (f"app did not serve on ports {list(self.ports)} within {self.timeout:.0f}s "
                f"(log: {self.log_path}):\n{_tail(self.log_path)}")

    async def stop(self) -> None:
        if self.proc is None:
            return  
        if hasattr(os, "killpg"):
            for sig, wait in ((signal.SIGTERM, 3), (signal.SIGKILL, 2)):
                try:
                    os.killpg(self.proc.pid, sig)
                except (ProcessLookupError, PermissionError):
                    break
                end = time.monotonic() + wait
                while time.monotonic() < end and any(port_open(p) for p in self.ports):
                    await asyncio.sleep(0.2)
                if not any(port_open(p) for p in self.ports):
                    break
        else: 
            self.proc.terminate()
        self.proc = None
