import zipfile
import os
from pathlib import Path

root = Path('.')
out = root / 'release' / "Kulimuh666's Media Subgenre Analyzer V.0056.zip"

exclude_dirs = {'release', 'runtime', '__pycache__', '_GENRE fehlt', 'models'}
exclude_files = {'config.json', 'state.json', 'analyze.log', 'server_stdout.log'}
exclude_exts = {'.pyc'}

with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as zf:
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in exclude_dirs]
        
        for fn in filenames:
            fp = Path(dirpath) / fn
            
            if fn in exclude_files:
                continue
            
            if fp.suffix in exclude_exts:
                continue
            
            zf.write(fp, fp.relative_to(root))

print(f'Created: {out}')
print(f'Size: {out.stat().st_size / 1024 / 1024:.2f} MB')
