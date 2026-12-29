"""Make the checkout importable as dissect3d without installing it in Blender."""

from pathlib import Path
import sys

extension = str(Path(__file__).resolve().parents[2] / "extension")
if extension not in sys.path:
    sys.path.insert(0, extension)
