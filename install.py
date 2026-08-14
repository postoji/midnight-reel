from __future__ import annotations

import shutil
import sys
from pathlib import Path


PLUGIN_ROOT = Path(__file__).resolve().parent

PAYLOAD_FILES = [
    "cinema_danmaku.py",
    "cinema_frames.py",
    "cinema_library.py",
    "cinema_store.py",
    "cinema_subtitles.py",
    "cinema_transcode.py",
    "routes/cinema.py",
    "static/cinema.html",
    "static/cinema_danmaku.js",
]

TEST_FILES = sorted(p.relative_to(PLUGIN_ROOT).as_posix() for p in (PLUGIN_ROOT / "tests").glob("test_cinema*.py"))


def copy_file(rel: str, target_root: Path) -> None:
    src = PLUGIN_ROOT / rel
    dst = target_root / rel
    if not src.is_file():
        raise FileNotFoundError(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    print(f"copied {rel}")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python install.py <path-to-aion-chat>")
        return 2

    target_root = Path(argv[1]).expanduser().resolve()
    if not (target_root / "main.py").is_file():
        print(f"target does not look like aion-chat: {target_root}")
        return 2

    for rel in PAYLOAD_FILES:
        copy_file(rel, target_root)
    for rel in TEST_FILES:
        copy_file(rel, target_root / Path(rel).parent.parent)

    print("")
    print("done. Confirm main.py imports routes.cinema and includes cinema_routes.router.")
    print("No data/, settings.json, API keys, databases, movies, or subtitles were copied.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
