"""A Docker-free sandbox for macOS, using the system's built-in Seatbelt.

Each sample gets a throwaway directory. Commands run under `sandbox-exec` with a
deny-by-default profile: they can write only inside that directory, cannot read
your home folder (apart from the Python environment), and have no network. API keys are never passed in.

This shares your kernel, so it is weaker isolation than a VM. It is meant for
ordinary benchmark tasks, not for deliberately malicious code.
"""

import base64
import os
import shutil
import sys
import tempfile
from pathlib import Path

from inspect_ai.util import (
    ExecResult,
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    sandboxenv,
    subprocess,
)

PROFILE = """(version 1)
(deny default)
(import "system.sb")
(allow process-exec process-fork)
(allow signal (target same-sandbox))
(allow sysctl-read)
(allow file-read-metadata)
(allow file-read* (subpath "/usr") (subpath "/bin") (subpath "/sbin") (subpath "/System")
  (subpath "/Library/Developer/CommandLineTools") (subpath "/private/var/select")
  (subpath "/private/etc/ssl") (subpath (param "PYTHON")))
(allow file-read* file-write* (subpath (param "WORK")))
(allow file-read* file-write* (literal "/dev/null") (literal "/dev/tty"))
(deny network*)
"""


def available() -> bool:
    return sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").exists()


def wrap(work: Path, cmd: list[str], env: dict[str, str] | None = None) -> list[str]:
    python = Path(os.path.realpath(sys.base_prefix))
    clean = {
        "PATH": f"{python}/bin:/Library/Developer/CommandLineTools/usr/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(work),
        "TMPDIR": str(work / ".tmp"),
        "LANG": "en_US.UTF-8",
        "TERM": "xterm-256color",
        "PYTHONDONTWRITEBYTECODE": "1",
        **(env or {}),
    }
    return [
        "/usr/bin/env", "-i", *[f"{k}={v}" for k, v in clean.items()],
        "/usr/bin/sandbox-exec", "-D", f"WORK={work}", "-D", f"PYTHON={python}",
        "-p", PROFILE, *cmd,
    ]  # fmt: skip


def make_workdir() -> Path:
    work = Path(os.path.realpath(tempfile.mkdtemp(prefix="falcon-")))
    (work / ".tmp").mkdir()
    return work


@sandboxenv(name="seatbelt")
class SeatbeltSandbox(SandboxEnvironment):
    def __init__(self) -> None:
        super().__init__()
        self.work = make_workdir()

    @classmethod
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        if not available():
            raise RuntimeError("The seatbelt sandbox needs macOS. Use `sandbox: docker`.")
        return {"default": cls()}

    @classmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        for env in environments.values():
            shutil.rmtree(env.as_type(SeatbeltSandbox).work, ignore_errors=True)

    async def exec(
        self,
        cmd: list[str],
        input: str | bytes | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: int | None = None,
        timeout_retry: bool = True,
        concurrency: bool = True,
    ) -> ExecResult[str]:
        return await subprocess(
            wrap(self.work, cmd, env),
            input=input,
            cwd=self.work / (cwd or "."),
            timeout=timeout,
            output_limit=10 * 1024**2,
            concurrency=concurrency,
        )

    # File access also goes through the sandbox, so a symlink planted by the agent
    # cannot make the harness read or write anything outside the work directory.
    async def write_file(self, file: str, contents: str | bytes, **_) -> None:
        data = contents.encode() if isinstance(contents, str) else contents
        script = 'mkdir -p "$(dirname "$1")" && cat > "$1"'
        r = await self.exec(["/bin/bash", "-c", script, "_", file], input=data)
        if not r.success:
            raise PermissionError(f"write_file {file}: {r.stderr.strip()}")

    async def read_file(self, file: str, text: bool = True, **_) -> str | bytes:
        r = await self.exec(["/usr/bin/base64", "-i", file])
        if not r.success:
            err = PermissionError if "not permitted" in r.stderr else FileNotFoundError
            raise err(f"read_file {file}: {r.stderr.strip()}")
        data = base64.b64decode(r.stdout)
        return data.decode() if text else data
