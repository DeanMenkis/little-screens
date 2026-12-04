# PlatformIO pre-build script: bakes `git describe --always --dirty` into the
# firmware as FW_VERSION. The board reports it in its remote-link status and
# compares it with the "ver" of a firmware-update command (tools/fw-release.py).
import subprocess

Import("env")  # noqa: F821  (provided by PlatformIO/SCons)

try:
    ver = subprocess.check_output(
        ["git", "describe", "--always", "--dirty"],
        cwd=env["PROJECT_DIR"], stderr=subprocess.DEVNULL,  # noqa: F821
    ).decode().strip()
except Exception:
    ver = "unknown"

env.Append(CPPDEFINES=[("FW_VERSION", env.StringifyMacro(ver))])  # noqa: F821
print("FW_VERSION =", ver)
