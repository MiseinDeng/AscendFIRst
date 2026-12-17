"""Verify and stage a previously reproduced workspace-private launcher script."""

import re
import tempfile
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path


MAX_LAUNCHER_BYTES = 64 * 1024


def validate_launcher_artifact(target):
    if "method_script" not in target:
        return
    script = target["method_script"]
    command = target.get("command")
    if (target.get("type") != "custom" or not isinstance(script, dict) or set(script) != {"path", "sha256"}
            or not isinstance(script["path"], str) or "\0" in script["path"] or not Path(script["path"]).is_absolute()
            or not isinstance(script["sha256"], str) or not re.fullmatch(r"[a-f0-9]{64}", script["sha256"])
            or not isinstance(command, list) or command.count(script["path"]) != 1):
        raise ValueError("The reproduced launcher script must be a pinned local file in the custom launcher arguments.")


def verify_launcher_artifact(target):
    validate_launcher_artifact(target)
    script = target.get("method_script")
    if script is None:
        return None
    path = Path(script["path"])
    try:
        if path.resolve(strict=True) != path or not path.is_file():
            raise OSError
        with path.open("rb") as stream:
            content = stream.read(MAX_LAUNCHER_BYTES + 1)
    except (OSError, RuntimeError):
        raise OSError("The reproduced launcher script is unavailable. Verify the environment method again.") from None
    if len(content) > MAX_LAUNCHER_BYTES or sha256(content).hexdigest() != script["sha256"]:
        raise OSError("The reproduced launcher script changed. Verify the new version before use.")
    return content


@contextmanager
def stage_launcher_artifact(target, command, directory):
    content = verify_launcher_artifact(target)
    if content is None:
        yield command
        return
    original = target["method_script"]["path"]
    if not isinstance(command, list) or command.count(original) != 1:
        raise OSError("The approved launcher no longer invokes the reproduced script.")
    with tempfile.TemporaryDirectory(prefix="launcher-", dir=directory) as temporary:
        staged = Path(temporary) / Path(original).name
        staged.write_bytes(content)
        staged.chmod(0o500)
        yield [str(staged) if arg == original else arg for arg in command]
