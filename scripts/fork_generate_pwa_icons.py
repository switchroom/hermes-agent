#!/usr/bin/env python3
"""Fork-only: render the Webapp install manifest's two icons with Nous's icon generator.

    <Hermes runtime python> -I scripts/fork_generate_pwa_icons.py            # write both files
    <Hermes runtime python> -I scripts/fork_generate_pwa_icons.py --check    # verify, write nothing

``apps/desktop/public/manifest.webmanifest`` (fork-only) names ``pwa-192.png`` and
``pwa-512.png``. They are not targets of ``scripts/generate_icons.py``, which stays byte-identical
to Nous, so this file renders them from the same art with that module's own functions. The
results are committed; Fork CI regenerates them and fails when the committed files are stale.

Needs Pillow and resvg-py, like the generator: run it with a Hermes runtime interpreter.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
# (path, generator kind, size): squircles, the same kind as apple-touch-icon.png.
TARGETS = (
    ("apps/desktop/public/pwa-192.png", "png", 192),
    ("apps/desktop/public/pwa-512.png", "png", 512),
)


def _generator():
    # Loaded by path: under -I the script's directory is not on sys.path.
    spec = importlib.util.spec_from_file_location("hermes_generate_icons", HERE / "generate_icons.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _problems(gen, path: Path, size: int) -> list[str]:
    if not path.exists():
        return [f"{path.name}: MISSING (expected generated file)"]
    image = gen.Image.open(path)
    problems = []
    if image.format != "PNG" or image.size != (size, size):
        problems.append(f"{path.name}: got {image.format} {image.size}, expected PNG {(size, size)}")
    extrema = image.convert("RGBA").getchannel("A").getextrema()
    if extrema != (0, 255):
        problems.append(f"{path.name}: alpha extrema {extrema}, expected (0, 255) transparent corners")
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", type=Path, default=HERE.parent)
    parser.add_argument("--out", type=Path, help="Output root (defaults to source)")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    source = args.source.resolve()
    out = (args.out or source).resolve()
    gen = _generator()
    _, desktop_art = gen.build_art(source)
    problems: list[str] = []
    for rel, kind, size in TARGETS:
        path = out / rel
        data = gen.target_bytes(desktop_art, kind, size)
        if not args.check:
            path.parent.mkdir(parents=True, exist_ok=True)
            gen.write_target(path, kind, data)
        problems += _problems(gen, path, size)
    for line in problems:
        print(f"  - {line}")
    print(f"[{'check' if args.check else 'write'}] {len(TARGETS)} Webapp install icons, "
          f"{len(problems)} problem(s)")
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main())
