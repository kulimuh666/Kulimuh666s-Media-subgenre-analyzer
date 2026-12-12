# Kulimuh666's Media Subgenre Analyzer

[Deutsch](#deutsch) · [English](#english)

---

## Deutsch

Schreibt Subgenres und das Jahr in Audio- und Videodateien (mp3, flac, m4a, mp4, aac, ogg, opus, mkv, webm). Die Dateien bleiben auf dem PC, der `start_gui.bat` startet. Hermes liefert nur die Einschätzung. Instrumente gehen nach Album Artist (TPE2), nicht nach User 1. YouTube-Kategorien bei MP4/MKV/WebM zählen nicht als Genre, damit die Dateien in der Query bleiben.

**V.0069**: „Nur wenn Genre und Subgenre unterschiedlich“ bleibt nach dem Neuladen an.

**V.0068**: „Markierte analysieren“ überspringt keine Datei, nur weil Komponist und Jahr schon stehen. Der Genre-Button nimmt angehakte Zeilen auch mit Status Übersprungen.

**V.0067**: Dateien mit Komponist und Jahr werden nicht mehr übersprungen. Welche Zeilen die Analyse sieht, bestimmt der Filter.

**V.0066**: „OK: Subgenres ins Genre“ überschreibt das Genre auch dann, wenn dort schon etwas steht. Welche Zeilen das sind, bestimmt der Filter.

**V.0065**: „OK: Subgenres ins Genre“ schreibt bei allen sichtbaren Zeilen mit Status OK die Subgenres ins Genre, wenn sie abweichen.

**V.0064**: Eine gesperrte state.json bricht die Analyse nicht mehr ab.

**V.0063**: Neben „Reihenfolge festhalten“ gibt es „Nur wenn Genre und Subgenre unterschiedlich“. Lauf, Filter und Konsole klappen über die Überschrift ein.

**V.0062**: Die Dateiliste scrollt in ihrem eigenen Bereich und springt nicht mehr. Das Log bleibt stehen, wenn man hochscrollt.

**V.0061**: Die Dateiliste kommt in Paketen. Eine große Bibliothek blockiert die Tabelle nicht mehr.

**V.0059**: ffmpeg und MKVToolNix liegen unter tools/ und werden beim Start nachgeladen. Einstellungen haben die Buttons ffmpeg laden und MKVToolNix laden.

**V.0058**: Fix:analyze_single_track ruft jetzt add_track auf, damit der Track im State existiert (nach /api/row). Artist und Titel werden korrekt in der GUI aktualisiert.

**V.0057**: Fix: GUI-Refresh aktualisiert die Datei-Spalte jetzt korrekt mit Artist und Titel nach der Analyse.

**V.0056**: MKV-Dateien behalten ihren ARTIST-Tag durch alle Schreiboperationen (Genre, Subgenres, Jahr, Instrumente, User 1). Die GUI aktualisiert die Datei-Spalte jetzt korrekt mit Artist und Titel nach der Analyse.

### Screenshots

**Werkzeug-Oberfläche (GUI)** — Screenshot auf Grundlage vereinfachter Demo-Daten (keine echten Tracks/Artists/Pfade: Ziel-Ordner und Log sind aus Platzgründen geleert; die drei Zeilen sind fiktive Demo-Tracks):

![GUI-Screenshot](Screenshots/gui.png)

**Einstellungen-Seite** — Screenshot mit maskierten Schlüsseln (hermes_url, api_key, pythonPath) und ohne Werte; nur Struktur und Buttons sind sichtbar:

![Einstellungs-Screenshot](Screenshots/settings.png)

### Was welcher Button macht

Die **ERGEBNISSE-Queryzeile = Row** (Filter- und Sortier-Leiste + Tabellenzeilen) beschreibt alles in der Ergebnis-Ansicht — den Filter-/Sortierkopf und die Ein-Zeile-pro-Track-Zeilen.

#### Kopfzeile
| Element | Funktion |
|---|---|
| Einstellungen | öffnet die Einstellungen (`settings.html`) |
| Hilfe (?) | öffnet die Hilfe (`hilfe.html`) |
| Versionen | öffnet die Versionshistorie (`versionen.html`) |
| GitHub | öffnet das Repository |
| DE / EN (Flags) | wechselt UI-Sprache (Deutsch ↔ English) |
| Versions- / Hermes-Bridge-Badge | zeigt Version und Verbindungsstatus der Hermes-Bridge (getrennt/verbunden) |

#### LAUF-Panel (links oben)
| Element | Funktion |
|---|---|
| Ziel-Ordner (Input) | der Ordner mit den Audio-Dateien |
| Ordner wählen | native Folder-Picker — setzt den Ordner und lädt die Dateien |
| Limit (max. Tracks) | max. Anzahl geladener Dateien |
| Alle analysieren | analysiert alle sichtbaren Tracks |
| Markierte analysieren | analysiert nur die markierten Zeilen (Checkbox) |
| Instrumentanalyse | hört alle sichtbaren Dateien und schreibt die Instrumente nach Album Artist (TPE2) |
| Stop | stoppt eine laufende Analyse |
| Aktualisieren | lädt Config neu und aktualisiert die Zeilen |
| Neue Daten laden | lädt Tracks mit leerem Genre und Komponist in Paketen nach |
| Log leeren | leert die Konsole |

#### Queryzeile = Row (Filter- und Sortier-Leiste + Tabellenzeilen)
| Element | Funktion |
|---|---|
| Filter Genre / Subgenres / Album Artist / Status | `*` zeigt alle, leeres Feld nur leere Zellen; Techno enthält, `-techno` schließt aus (inkl. Peak Time Techno / Driving Techno / Psytrance) |
| Sortierung | Keine / Datei / Genre / Subgenres / Album Artist / Jahr / Status |
| Richtung | A → Z (aufsteigend) / Z → A (absteigend) |
| Reihenfolge festhalten | friert die aktuelle Sortierung ein, statt sie bei jeder Auto-Aktualisierung neu zu mischen |
| Nur wenn Genre und Subgenre unterschiedlich | zeigt nur Zeilen, deren Genre- und Subgenre-Einträge sich unterscheiden |
| Checkbox | Auswahl für „Markierte analysieren" |
| # | Zeilennummer (sortiert) |
| DATEI | Dateiname (Hover: voller Pfad) |
| GENRE / SUBGENRES / ALBUM ARTIST / JAHR | ID3-Zellen — ✏️ Stift-Button öffnet das Bearbeiten-Modal für die Zelle |
| STATUS | Status-Badge (z. B. „Überspringen" = fertiger Track, „Wartend" = noch zu analysieren) |
| EffNet | analysiert den Track mit dem lokalen EffNet-Modell (Genre) |
| MAEST | analysiert mit dem lokalen MAEST-Modell (Genre) |
| Beide | EffNet + MAEST, zusammengefasst |
| API | sendet den Track an den Hermes-API (LLM-Einschätzung, schreibt Jahr/Subgenres) |
| Instrument | per-Track Instrumentanalyse → schreibt nach Album Artist (TPE2) |
| ▶ / Ordner / Genre | ▶️ Track abspielen · 📁 in Dateimanager zeigen · ✏️ Subgenre-Bearbeiten öffnen |

#### Konsole
Zeigt die Aktivität des Backends (Config-Load, Trackliste, Analyse).

#### Player-Leiste (unten)
| Element | Funktion |
|---|---|
| ▶️ | Play/Pause |
| Zeit + Fortschrittsbalken | Position anzeigen / springen |
| Lautsprecher | Mute/Lautstärke |
| ⋯ | Player-Optionen |

#### Einstellungen-Seite
| Element | Funktion |
|---|---|
| Hermes-API-Adresse + API-Key | Ziel des LLM |
| Worker | max. parallele Analysen (1/2/3/5) |
| Timeout | maximale Wartezeit auf die Hermes-Antwort |
| Modus | Websuche / Direkt (kleines LLM, nur Tags + Dateiname) / Audio (hört Datei) |
| Lokales Hör-Modell | EffNet / MAEST / Beide, zusammengefasst |
| Subgenres in Tag | Ziel-Tag für Subgenres (Composer TCOM / Genre TCON / Artist TPE1 / Album Artist TPE2 / Conductor TPE3 / Title TIT2 / TIT1 / Album TALB / Custom TXXX) |
| Instrumente in Tag | Ziel-Tag für Instrumente (identisch) |
| Instrumente ignorieren | Namen, die nicht geschrieben werden. Standard: Bass, Synthesizer, Drums. Leer = nichts ignorieren. |
| Python für Audio + Python suchen | Python-Interpreter mit mutagen (z. B. 3.11–3.14) |
| Direkte Analyse über + Modelle | Hermes (API) / lokale llama.cpp (NVIDIA→CUDA, AMD/sonstige→Vulkan, models/) + 3B / 1.5B / Audio-Modelle |
| Zweite LLM zum Kürzen (Checkbox) | separate Zusammenfassung |
| Media-Tools | ffmpeg liest MKV/WebM, MKVToolNix schreibt die Tags. Fehlt eins, lädt der Server es beim Start nach tools/ |
| ffmpeg laden | lädt ffmpeg nach tools/ffmpeg |
| MKVToolNix laden | lädt MKVToolNix nach tools/mkvtoolnix |
| Runtime laden | lädt die passende lokale llama.cpp-Engine (NVIDIA→CUDA, AMD/sonstige→Vulkan; GPU wird beim Start erkannt) |
| Audio-Modelle laden | lädt EffNet/MAEST (.npz) |
| 3B laden / 1.5B laden | lädt das jeweilige LLM-Modell |
| Lokal starten | startet den lokalen llama.cpp-Server |
| API testen | testet die Hermes-Verbindung |
| Speichern | speichert die Einstellungen |
| Hilfe (?) | öffnet die Hilfe |
| DE / EN (Flags) | UI-Sprache |

### Einrichten
`config.example.json` nach `config.json` kopieren und Key sowie Zielordner eintragen. Modelle liegen lokal in `models/` und sind nicht im Zip. ffmpeg und MKVToolNix liegen in `tools/` und werden beim Start oder über die Einstellungen geladen, nicht mit dem Zip ausgeliefert. Release-Zip und Git ohne Key, LAN-Adresse, Benutzerpfade, Modelle, Musik oder `config.json`.

## English

Writes subgenres and the year into audio and video files (mp3, flac, m4a, mp4, aac, ogg, opus, mkv, webm). Files stay on the PC that starts `start_gui.bat`. Hermes only returns the judgement. Instruments go to album artist (TPE2). YouTube categories on MP4/MKV/WebM do not count as a genre, so those files stay in the query.

**V.0069**: "Only when genre and subgenre differ" stays on after a reload.

**V.0068**: "Analyze marked" does not skip a file just because composer and year are already set. The genre button also takes checked rows whose status is skipped.

**V.0067**: Files that already have a composer and a year are no longer skipped. The filter decides which rows the analysis sees.

**V.0066**: "OK: subgenres into genre" overwrites the genre even when it already has text. The filter decides which rows.

**V.0065**: "OK: subgenres into genre" writes the subgenres into the genre for every visible OK row when they differ.

**V.0064**: A locked state.json no longer stops the analysis.

**V.0063**: Next to Freeze order there is "Only when genre and subgenre differ". Run, filter and console fold via their heading.

**V.0062**: The file list scrolls in its own area and no longer jumps. The log stays put when you scroll up.

**V.0061**: The file list arrives in batches. A large library no longer blocks the table.

**V.0059**: ffmpeg and MKVToolNix live under tools/ and are downloaded at startup if missing. Settings has the buttons ffmpeg laden and MKVToolNix laden.

**V.0056**: MKV files preserve their ARTIST tag through all write operations (genre, subgenres, year, instruments, user 1). The GUI now correctly updates the file column with artist and title after analysis.

### Screenshots
Same screenshots as the German section above — GUI screenshot uses fictional demo data (target folder and log are blanked), settings screenshot masks secrets.

### What each button does

The **results query row = Row** (filter/sort bar + per-track row table) describes everything in the results view — the filter/sort header and the one-row-per-track table.

#### Header
| Element | Function |
|---|---|
| Settings (Einstellungen) | opens the settings (`settings.html`) |
| Help (?) | opens the help (`hilfe.html`) |
| Versionen | opens the version history (`versionen.html`) |
| GitHub | opens the repository |
| DE / EN (Flags) | switches UI language (Deutsch ↔ English) |
| Version / Hermes-Bridge badge | shows version and connection status of the Hermes bridge (disconnected/connected) |

#### LAUF panel (top left)
| Element | Function |
|---|---|
| Ziel-Ordner (target folder, input) | the folder with audio files |
| Ordner wählen | native folder picker — sets the folder and loads the files |
| Limit (max. tracks) | max. number of loaded files |
| Alle analysieren | analyses all visible tracks |
| Markierte analysieren | analyses only the checked rows (checkbox) |
| Instrumentanalyse | listens to all visible files and writes the instruments to album artist (TPE2) |
| Stop | stops a running analysis |
| Aktualisieren | reloads the config and updates the rows |
| Neue Daten laden | loads tracks with empty genre and composer in batches |
| Log leeren | clears the console |

#### Query row = Row (filter/sort bar + per-track row table)
| Element | Function |
|---|---|
| Filter Genre / Subgenres / Album Artist / Status | `*` shows all, empty field only empty cells; `Techno` includes, `-techno` excludes (incl. Peak Time Techno / Driving Techno / Psytrance) |
| Sortierung | Keine / Datei / Genre / Subgenres / Album Artist / Jahr / Status |
| Richtung | A → Z (ascending) / Z → A (descending) |
| Reihenfolge festhalten | freezes the current sort instead of re-mixing it on every auto-update |
| Only when genre and subgenre differ | shows only rows whose genre and subgenre entries differ |
| Checkbox | selection for "Markierte analysieren" |
| # | row number (sorted) |
| DATEI | file name (hover: full path) |
| GENRE / SUBGENRES / ALBUM ARTIST / JAHR | ID3 cells — ✏️ pencil button opens the edit modal for the cell |
| STATUS | status badge (e.g. "Überspringen" = finished track, "Wartend" = still to analyze) |
| EffNet | analyzes the track with the local EffNet model (genre) |
| MAEST | analyzes with the local MAEST model (genre) |
| Beide | EffNet + MAEST, combined |
| API | sends the track to the Hermes API (LLM judgement, writes year/subgenres) |
| Instrument | per-track instrument analysis → writes to album artist (TPE2) |
| ▶ / Ordner / Genre | ▶️ play track · 📁 reveal in file manager · ✏️ open subgenre edit |

#### Console
Shows backend activity (config load, track list, analysis).

#### Player bar (bottom)
| Element | Function |
|---|---|
| ▶️ | Play/pause |
| Time + progress bar | shows/jumps position |
| Speaker | mute/volume |
| ⋯ | player options |

#### Settings page
| Element | Function |
|---|---|
| Hermes-API address + API key | destination of the LLM |
| Worker | max. parallel analyses (1/2/3/5) |
| Timeout | max. wait time for the Hermes response |
| Modus | Websuche / Direkt (small LLM, only tags + file name) / Audio (listens to the file) |
| Lokales Hör-Modell | EffNet / MAEST / Beide, combined |
| Subgenres in Tag | target tag for subgenres (Composer TCOM / Genre TCON / Artist TPE1 / Album Artist TPE2 / Conductor TPE3 / Title TIT2 / TIT1 / Album TALB / Custom TXXX) |
| Instrumente in Tag | target tag for instruments (identical) |
| Ignore instruments | names that are not written. Default: Bass, Synthesizer, Drums. Empty = ignore nothing. |
| Python für Audio + Python suchen | Python interpreter with mutagen (e.g. 3.11–3.14) |
| Direkte Analyse über + Modelle | Hermes (API) / local llama.cpp (NVIDIA→CUDA, AMD/other→Vulkan, models/) + 3B / 1.5B / Audio-Modelle |
| Zweite LLM zum Kürzen (Checkbox) | separate summarization |
| Media-Tools | ffmpeg reads MKV/WebM, MKVToolNix writes the tags. If one is missing, the server downloads it into tools/ at startup |
| ffmpeg laden | downloads ffmpeg into tools/ffmpeg |
| MKVToolNix laden | downloads MKVToolNix into tools/mkvtoolnix |
| Runtime laden | loads the matching local llama.cpp engine (NVIDIA→CUDA, AMD/other→Vulkan; GPU auto-detected at startup) |
| Audio-Modelle laden | loads EffNet/MAEST (.npz) |
| 3B laden / 1.5B laden | loads the respective LLM model |
| Lokal starten | starts the local llama.cpp server |
| API testen | tests the Hermes connection |
| Speichern | saves the settings |
| Hilfe (?) | opens the help |
| DE / EN (Flags) | UI language |

### Setup
Copy `config.example.json` to `config.json` and fill in the key and target folder. Models live locally in `models/` and are not in the zip. ffmpeg and MKVToolNix live in `tools/` and are downloaded at startup or from Settings, not shipped in the zip. Release zip and git without key, LAN address, user paths, models, music, or `config.json`.
