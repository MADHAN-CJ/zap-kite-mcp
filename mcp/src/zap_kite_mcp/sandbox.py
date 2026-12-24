"""Linux execution boundary. No host execution fallback is permitted."""

from __future__ import annotations

import shutil
import socketserver
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import ModuleType, TracebackType
from urllib.parse import unquote, urlsplit

import httpx

import zapkite
from zapkite.http import _timeout_for

from . import nse_gateway
from .gateway import MARKET_STATUS_PATH, _allowed


@dataclass(frozen=True)
class GatewayKind:
    """Which gateway a run's socket forwards to: its path prefix, allow-list and timeouts."""

    prefix: str
    label: str
    allowed: Callable[[str], bool]
    timeout_s: Callable[[str], float]


KITE = GatewayKind("/kite/", "Kite", _allowed, lambda path: _timeout_for(path, 15))
NSE = GatewayKind(
    nse_gateway.PREFIX, "NSE data", nse_gateway.allowed, lambda _: nse_gateway.UPSTREAM_TIMEOUT_S
)


class SandboxUnavailable(RuntimeError):
    pass


def _executable_links(executable: Path) -> list[tuple[Path, Path]]:
    """Every symlink hop from ``executable`` to the real interpreter, outermost first.

    A uv virtualenv's ``bin/python`` points into an unversioned alias directory
    (``cpython-3.12-linux-x86_64-gnu -> cpython-3.12.15-linux-x86_64-gnu``). Only the
    resolved interpreter tree is mounted in the sandbox, so each hop outside a mounted
    tree has to be recreated or ``execvp`` fails with ENOENT.
    """
    hops: list[tuple[Path, Path]] = []
    path = executable
    for _ in range(32):
        for ancestor in (*reversed(path.parents), path):
            if not ancestor.is_symlink():
                continue
            target = ancestor.readlink()
            if not target.is_absolute():
                target = ancestor.parent / target
            hops.append((ancestor, target))
            path = target / path.relative_to(ancestor)
            break
        else:
            return hops
    raise SandboxUnavailable("Interpreter symlink chain is too deep")


# Room for scripts that keep no files. Both folders live in memory, so they are capped.
TEMP_WORKSPACE_BYTES = 128 * 1024 * 1024
TEMP_TMP_BYTES = 64 * 1024 * 1024
MEMORY_BYTES = 512 * 1024 * 1024
TEMP_PROCESSES = 64


class Sandbox:
    def check_available(self) -> str:
        binary = shutil.which("bwrap") if sys.platform == "linux" else None
        if not binary:
            raise SandboxUnavailable(
                "Script execution requires Linux and bubblewrap; host execution is disabled."
            )
        return binary

    def command(
        self,
        workspace: Path | None,
        job: Path,
        env: dict[str, str],
        libraries: Sequence[ModuleType] = (zapkite,),
        shared: Path | None = None,
    ) -> list[str]:
        """The command line for one run. Without a `workspace` the script gets an empty folder
        in memory that ends with the run. `shared` is mounted read-only at /shared."""
        binary = self.check_available()
        # Mount only interpreter trees and the public data library, never the repository,
        # service HOME, environment file, state root, or another customer's directory.
        roots = {Path(sys.prefix).resolve(), Path(sys.base_prefix).resolve()}
        if any(
            root == Path("/") or (workspace is not None and workspace.is_relative_to(root))
            for root in roots
        ):
            raise SandboxUnavailable("Interpreter prefix overlaps customer storage")
        command = [
            binary,
            "--unshare-all",
            "--unshare-user",
            "--disable-userns",
            "--die-with-parent",
            "--new-session",
            "--cap-drop",
            "ALL",
            "--clearenv",
        ]
        for root in sorted(roots):
            command += ["--ro-bind", str(root), str(root)]
        for link, target in _executable_links(Path(sys.executable)):
            if not any(link.is_relative_to(root) for root in roots):
                command += ["--symlink", str(target), str(link)]
        for directory in ("/lib", "/lib64", "/usr/lib"):
            if Path(directory).exists():
                command += ["--ro-bind", directory, directory]
        for module in libraries:
            package = Path(str(module.__file__)).resolve().parent
            command += ["--ro-bind", str(package), f"/library/{package.name}"]
        command += ["--proc", "/proc", "--dev", "/dev"]
        if workspace is None:
            command += ["--size", str(TEMP_TMP_BYTES), "--tmpfs", "/tmp"]
            command += ["--size", str(TEMP_WORKSPACE_BYTES), "--tmpfs", "/workspace"]
            command += ["--size", str(TEMP_TMP_BYTES), "--tmpfs", "/dev/shm"]
            command += ["--remount-ro", "/dev"]
        else:
            command += ["--tmpfs", "/tmp", "--bind", str(workspace.resolve()), "/workspace"]
        if shared is not None:
            command += ["--ro-bind", str(shared.resolve()), "/shared"]
        command += [
            "--ro-bind",
            str(job.resolve()),
            "/job",
            "--chdir",
            "/workspace",
            "--remount-ro",
            "/",
        ]
        for key, value in env.items():
            command += ["--setenv", key, value]
        # If the service runs out of memory, the kernel should pick the script, not the server.
        own_limits = (
            f"resource.setrlimit(resource.RLIMIT_NPROC,({TEMP_PROCESSES},{TEMP_PROCESSES}));"
            "open('/proc/self/oom_score_adj','w').write('1000');"
            if workspace is None
            else ""
        )
        # Hard resource limits cannot be raised by the submitted program.
        bootstrap = (
            "import resource,runpy,sys;"
            f"resource.setrlimit(resource.RLIMIT_AS,({MEMORY_BYTES},{MEMORY_BYTES}));"
            "resource.setrlimit(resource.RLIMIT_FSIZE,(67108864,67108864));"
            "resource.setrlimit(resource.RLIMIT_NOFILE,(128,128));"
            f"{own_limits}"
            "sys.path.insert(0,'/library');runpy.run_path('/job/code.py',run_name='__main__')"
        )
        return [*command, "--", sys.executable, "-I", "-u", "-c", bootstrap]


def budget_exempt(target: str) -> bool:
    """Requests served by this server itself (the exchange calendar) cost no Kite budget."""
    return unquote(urlsplit(target).path) == f"{KITE.prefix}{MARKET_STATUS_PATH}"


def allowed_gateway_target(target: str, kind: GatewayKind = KITE) -> bool:
    parsed = urlsplit(target)
    path = unquote(parsed.path)
    return (
        not parsed.scheme
        and not parsed.netloc
        and not parsed.fragment
        and path.startswith(kind.prefix)
        and "\\" not in path
        and "%" not in path
        and all(part not in (".", "..", "") for part in path[1:].split("/"))
        and kind.allowed(path.removeprefix(kind.prefix))
    )


class _BridgeServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    block_on_close = False


class GatewayBridge:
    """A per-job socket, bound to one run token, with no general-purpose proxying.

    Only this socket is mounted in the sandbox. The process cannot reach TCP,
    public OAuth endpoints, the database, or other jobs' gateway sockets.
    """

    def __init__(
        self, path: Path, gateway_url: str, token: str, budget: int, kind: GatewayKind = KITE
    ) -> None:
        self.path = path
        self.kind = kind
        self.gateway_url = gateway_url.rstrip("/")
        self.token = token
        self.remaining = budget
        self.lock = threading.Lock()
        self.client = httpx.Client(trust_env=False, follow_redirects=False, timeout=10)
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            def setup(self) -> None:
                self.request.settimeout(2)
                super().setup()

            def log_message(self, format: str, *args: object) -> None:
                pass

            def do_GET(self) -> None:
                if not allowed_gateway_target(self.path, bridge.kind):
                    self.send_error(403, f"Only {bridge.kind.label} read endpoints are allowed")
                    return
                if not budget_exempt(self.path):
                    with bridge.lock:
                        if bridge.remaining <= 0:
                            self.send_error(429, "Run request budget exceeded")
                            return
                        bridge.remaining -= 1
                try:
                    response = bridge.client.get(
                        bridge.gateway_url + self.path,
                        headers={"Authorization": f"Bearer {bridge.token}"},
                        timeout=bridge.kind.timeout_s(
                            urlsplit(self.path).path.removeprefix(bridge.kind.prefix)
                        )
                        + 5,
                    )
                except httpx.HTTPError:
                    self.send_error(502, f"{bridge.kind.label} gateway unavailable")
                    return
                self.send_response(response.status_code)
                self.send_header(
                    "Content-Type", response.headers.get("content-type", "application/json")
                )
                self.send_header("Content-Length", str(len(response.content)))
                self.end_headers()
                self.wfile.write(response.content)

        self.server = _BridgeServer(str(path), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> GatewayBridge:
        self.thread.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.client.close()


def preflight() -> None:
    """Exercise the actual namespace policy under the service's systemd restrictions."""
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory(prefix="kite-preflight-") as temporary:
        root = Path(temporary)
        workspace, job = root / "workspace", root / "job"
        workspace.mkdir()
        job.mkdir()
        sentinel = root / "host-secret"
        sentinel.write_text("synthetic-only")
        script = (
            "import pathlib,socket,zapkite\n"
            f"assert not pathlib.Path({str(sentinel)!r}).exists()\n"
            "p=pathlib.Path('/workspace/probe');p.write_text('ok');p.unlink()\n"
            "try:\n"
            " pathlib.Path(zapkite.__file__).write_text('changed')\n"
            " raise AssertionError('runtime is writable')\n"
            "except OSError: pass\n"
            "try:\n"
            " socket.create_connection(('1.1.1.1',443),timeout=1)\n"
            " raise AssertionError('network is reachable')\n"
            "except OSError: pass\n"
            "print('sandbox preflight passed')\n"
        )
        (job / "code.py").write_text(script)
        command = Sandbox().command(workspace, job, {"HOME": "/workspace"})
        subprocess.run(command, check=True, timeout=15, env={"PATH": "/usr/bin:/bin"})


if __name__ == "__main__":
    preflight()
