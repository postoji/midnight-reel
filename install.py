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
    "tools/cinema_overlay.py",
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


def _ensure_item_in_frozenset(text: str, set_name: str, item: str, anchor_item: str) -> str:
    if item in text:
        return text
    anchor = f'"{anchor_item}",'
    if anchor not in text:
        return text
    return text.replace(anchor, anchor + f'\n    "{item}",', 1)


def patch_auth_middleware(target_root: Path) -> None:
    auth_path = target_root / "auth.py"
    if not auth_path.is_file():
        print("warn: auth.py not found; overlay local endpoints may need manual auth allow-list wiring")
        return

    text = auth_path.read_text(encoding="utf-8")
    original = text

    text = _ensure_item_in_frozenset(
        text,
        "LOCAL_PUBLIC_PATHS",
        "/api/cinema/overlay/danmaku",
        "/api/conversations",
    )

    if "LOCAL_PUBLIC_POST_PATHS" not in text:
        marker = 'LOCAL_PUBLIC_GET_PREFIXES = ("/aion-pet/",)\n'
        if marker in text:
            text = text.replace(
                marker,
                marker + 'LOCAL_PUBLIC_POST_PATHS = frozenset({"/api/cinema/overlay/send"})\n',
                1,
            )
    elif '"/api/cinema/overlay/send"' not in text:
        text = _ensure_item_in_frozenset(
            text,
            "LOCAL_PUBLIC_POST_PATHS",
            "/api/cinema/overlay/send",
            "",
        )
        if '"/api/cinema/overlay/send"' not in text:
            text = text.replace("LOCAL_PUBLIC_POST_PATHS = frozenset({", 'LOCAL_PUBLIC_POST_PATHS = frozenset({"/api/cinema/overlay/send", ', 1)

    if "path in LOCAL_PUBLIC_POST_PATHS" not in text:
        marker = (
            "                or (\n"
            "                    any(str(path or \"\").startswith(prefix) for prefix in LOCAL_PUBLIC_POST_PREFIXES)\n"
            "                    and scope.get(\"method\") in {\"POST\", \"OPTIONS\"}\n"
            "                )"
        )
        insert = (
            "                or (\n"
            "                    path in LOCAL_PUBLIC_POST_PATHS\n"
            "                    and scope.get(\"method\") in {\"POST\", \"OPTIONS\"}\n"
            "                )\n"
            "                or (\n"
            "                    any(str(path or \"\").startswith(prefix) for prefix in LOCAL_PUBLIC_POST_PREFIXES)\n"
            "                    and scope.get(\"method\") in {\"POST\", \"OPTIONS\"}\n"
            "                )"
        )
        if marker in text:
            text = text.replace(marker, insert, 1)

    if text != original:
        auth_path.write_text(text, encoding="utf-8", newline="\n")
        print("patched auth.py local overlay allow-list")
    else:
        print("auth.py overlay allow-list already current")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: python install.py <path-to-host-project>")
        return 2

    target_root = Path(argv[1]).expanduser().resolve()
    if not (target_root / "main.py").is_file():
        print(f"target does not look like a FastAPI host project: {target_root}")
        return 2

    for rel in PAYLOAD_FILES:
        copy_file(rel, target_root)
    for rel in TEST_FILES:
        copy_file(rel, target_root / Path(rel).parent.parent)
    patch_auth_middleware(target_root)

    print("")
    print("done. Confirm the host app imports routes.cinema and includes cinema_routes.router.")
    print("No data/, settings.json, API keys, databases, movies, or subtitles were copied.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
