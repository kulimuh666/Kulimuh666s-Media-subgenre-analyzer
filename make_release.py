import os
import zipfile
from pathlib import Path

root = Path(__file__).resolve().parent
version = (root / "VERSION").read_text(encoding="utf-8").strip()
out = root / "release" / f"Kulimuh666's Media Subgenre Analyzer V.{version}.zip"
out.parent.mkdir(exist_ok=True)

exclude_dirs = {
    ".git", "release", "runtime", "__pycache__", "_GENRE fehlt", "models", "tools",
}
exclude_files = {
    "config.json", "state.json", "done.json", "analyze.log", "server_stdout.log",
    "test_final.py",
}
exclude_exts = {
    ".pyc", ".zip", ".log", ".mp3", ".flac", ".ogg", ".opus", ".m4a", ".aac",
    ".mkv", ".webm", ".mp4", ".db", ".sqlite", ".7z", ".part",
}

if out.exists():
    out.unlink()

with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in exclude_dirs]
        for fn in filenames:
            fp = Path(dirpath) / fn
            if fn in exclude_files or fp.suffix.lower() in exclude_exts:
                continue
            rel = fp.relative_to(root).as_posix()
            if rel.startswith("release/") or ".." in rel:
                continue
            zf.write(fp, rel)

print(f"Created: {out}")
print(f"Size: {out.stat().st_size / 1024 / 1024:.2f} MB")
print(f"Files: {len(zipfile.ZipFile(out).namelist())}")
