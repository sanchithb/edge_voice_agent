"""Download speech models into models/ (git-ignored). Text mode needs none of this.

  python tools/fetch_models.py vosk-small      # 40 MB, Apache-2.0
"""
from __future__ import annotations

import sys
import urllib.request
import zipfile
from pathlib import Path

MODELS = {
    "vosk-small": ("https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip", "vosk-model-small-en-us-0.15"),
}
ROOT = Path(__file__).resolve().parent.parent / "models"


def main(name: str) -> int:
    if name not in MODELS:
        print(f"unknown model {name}; choose from {sorted(MODELS)}")
        return 2
    url, folder = MODELS[name]
    target = ROOT / folder
    if target.is_dir():
        print(f"already present: {target}")
        return 0
    ROOT.mkdir(exist_ok=True)
    archive = ROOT / (folder + ".zip")
    print(f"downloading {url}")
    urllib.request.urlretrieve(url, archive)
    with zipfile.ZipFile(archive) as zf:
        for member in zf.namelist():   # refuse paths that escape models/
            if member.startswith("/") or ".." in Path(member).parts:
                raise SystemExit(f"unsafe path in archive: {member}")
        zf.extractall(ROOT)
    archive.unlink()
    print(f"ready: {target}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "vosk-small"))
