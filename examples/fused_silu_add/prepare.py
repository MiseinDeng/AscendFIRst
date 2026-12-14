"""Copy the native sample into a new project, optionally with an empty kernel."""

import argparse
import shutil
import tempfile
from pathlib import Path


FILES = ("ascendfirst.json", "CMakeLists.txt", "launch.asc", "kernel.asc", "reference.py", "device.py",
         "measure.py", "prepare.py", "README.md")


def prepare(destination, *, empty=False):
    destination = destination.absolute()
    if destination.exists():
        raise FileExistsError(f"Choose a new project directory: {destination}")
    root = Path(__file__).resolve().parent
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".fused-silu-add-") as temporary:
        ready = Path(temporary) / "project"
        ready.mkdir()
        for name in FILES:
            if empty and name == "kernel.asc":
                (ready / name).touch()
            else:
                shutil.copyfile(root / name, ready / name)
        ready.rename(destination)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--empty", action="store_true", help="Start from an empty kernel.asc")
    options = parser.parse_args()
    try:
        print(prepare(options.destination, empty=options.empty))
    except OSError as exc:
        parser.exit(1, f"{exc}\n")
