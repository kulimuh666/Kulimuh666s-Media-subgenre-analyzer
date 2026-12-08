
## V.0057 Fix: GUI refresh artist/title display

**Problem**: After analysis, the GUI file column showed empty artist/title for MKV files.

**Root cause**: `updateResultRow` read the filename from `.file-line-name` class, but `fileCell` creates a div with class `.file-name`. The querySelector returned null, so the filename was empty, and `fileCell(name, artist, title)` was called with an empty name.

**Fix**: Changed `cells[2].querySelector('.file-line-name')` to `cells[2].querySelector('.file-name')` in `updateResultRow`.

**Files modified**:
- gui.html: Fixed selector in updateResultRow
- VERSION: 0056 → 0057
- server.py: Health endpoint version V.0056 → V.0057
- README.md: Added V.0057 entry (DE+EN)
- versionen.html: Added V.0057 changelog

**Commit**: b9210ed "V.0057: Fix GUI refresh artist/title display"
