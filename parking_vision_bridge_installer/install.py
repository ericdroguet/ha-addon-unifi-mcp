"""One-shot installer. No access to existing HA settings or credentials."""
from pathlib import Path
import shutil
import tempfile
import os

source=Path("/payload/parking_vision_bridge")
root=Path("/homeassistant")
parent=root/"custom_components"
if not root.is_dir() or parent.is_symlink():
    raise SystemExit("Unexpected Home Assistant configuration path")
parent.mkdir(exist_ok=True)
target=parent/"parking_vision_bridge"
if target.exists() or target.is_symlink():
    if target.is_symlink() or not target.is_dir() or any(
        not (target/p.name).is_file() or (target/p.name).is_symlink() or (target/p.name).read_bytes()!=p.read_bytes()
        for p in source.iterdir() if p.is_file()
    ):
        raise SystemExit("Existing bridge differs; not overwriting")
    print("Bridge already installed")
else:
    stage=Path(tempfile.mkdtemp(prefix=".parking_vision_bridge-",dir=parent))
    try:
        for p in source.iterdir():
            if p.is_file():
                shutil.copyfile(p, stage/p.name)
                (stage/p.name).chmod(0o644)
        stage.chmod(0o755)
        os.rename(stage,target)
    finally:
        if stage.exists():
            shutil.rmtree(stage)
    print("Parking Vision Protect Bridge installed successfully")
