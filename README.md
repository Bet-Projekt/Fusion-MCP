# Fusion Routing MCP 0.2.1

Lokaler MCP für Autodesk Fusion Electronics unter Windows. Neue Leiterbahnen ausschließlich auf **Bottom (Layer 16)**, mit durchgehend angegebener Breite. Keine neuen Vias, kein automatisches Speichern, keine Änderungen an Schaltplan-Netzen oder Designregeln.

## Werkzeuge

| Werkzeug | Aufgabe |
| --- | --- |
| `board_context()` | Board, XML, Designname und geladene Serverversion lesen. |
| `check_board(design)` | Kupfergeometrie prüfen; Fehler mit Objekten, Netzen, Ort und gegebenenfalls gemessenem/erforderlichem Abstand melden. Bestehende Abzweigungen mit unbekannter Absicht auflisten. |
| `route_connection(design, from_pad, to_pad, width_mm, dry_run=true)` | Einzelverbindung zwischen physischen Pads desselben Netzes planen oder schreiben. |
| `move_parts(design, moves, dry_run=true)` | Freigegebene Bauteile absolut verschieben oder drehen; angeschlossene Bottom-Enden und bestehende Verbindungen prüfen. |
| `reroute_board(design, widths_mm, movable_parts, dry_run=true, plan_id=null)` | Vollständigen Bottom-Netzbaum auf einer internen Kopie planen; nur vollständige, geprüfte Kandidaten übernehmen. |

Zuerst `board_context` lesen und den exakten Namen aus `context.active_document.name` verwenden. `server_version` muss `0.2.1` anzeigen; `features` nennt den Funktionsstand. Pads heißen beispielsweise `U1.3` oder `R2.1`; logische Schaltplan-Pins werden nicht automatisch zugeordnet.

## Installation

Voraussetzungen: Windows, Python 3.12 oder neuer, Autodesk Fusion mit Electronics und geöffnetem 2D-Board. Dieses Paket enthält Quellcode und Anleitung, keine portable Python-Umgebung.

Repository klonen (bei privatem Repository ist GitHub-Zugriff erforderlich) oder als ZIP herunterladen und entpacken. In PowerShell:

```powershell
git clone https://github.com/Bet-Projekt/Fusion-MCP.git
cd Fusion-MCP
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
.\.venv\Scripts\fusion-routing-install-addin.exe
```

Danach in Fusion: Dienstprogramme → Zusatzmodule → Skripte und Zusatzmodule → Zusatzmodule → **FusionElectronicsMCP** → Ausführen. Optional „Beim Start ausführen“ aktivieren. Der Installer überschreibt kein bereits vorhandenes Add-in.

Im MCP-Client eine stdio-Verbindung einrichten; den Beispielpfad durch den eigenen absoluten Pfad ersetzen:

```json
{
  "mcpServers": {
    "fusion-routing": {
      "command": "C:\\Pfad\\Fusion-MCP\\.venv\\Scripts\\fusion-routing-mcp.exe",
      "env": {"FUSION_MCP_TRANSPORT": "addin"}
    }
  }
}
```

Ein direkter Start über `start.ps1` wartet auf einen MCP-Client; das ist kein interaktives Routing-Terminal. Nach einem Code- oder Abhängigkeitsupdate erneut `pip install -e .` ausführen und den MCP-Prozess/Client neu starten. Ein bereits laufender Prozess lädt den Code nicht automatisch neu.

Für den optionalen Codex-Aufruf `@fusion_mcp` liegt die Agent-Anleitung unter `plugin/skills/fusion-mcp/SKILL.md` bei. Die Metadaten stehen in `plugin/.codex-plugin/plugin.json`; vor der lokalen Plugin-Einrichtung muss eine `.mcp.json` mit dem eigenen absoluten EXE-Pfad ergänzt werden. Das Python-Paket allein registriert keinen Plugin-Namen.

## Einzelroute und Platzierung

```text
route_connection(design="Name aus board_context", from_pad="U1.3", to_pad="R2.1", width_mm=1.0, dry_run=true)
move_parts(design="Name aus board_context", moves=[{"ref":"R1","x_mm":10,"y_mm":20,"angle":90}], dry_run=true)
```

`dry_run=false` schreibt. Bei Einzelrouten wird unmittelbar vor dem Schreiben neu geplant; deren Vorschau reserviert keinen Verlauf. `angle=90` setzt den absoluten Winkel, ausgelassene Felder und die Bauteilseite bleiben erhalten. Die Standardbreite der Einzelroute ist 0,25 mm; für diese LED-Platine müssen die unten genannten Breiten ausdrücklich verwendet werden.

## Vollständiges Neu-Routing

`widths_mm` muss für jedes Netz mit mehreren Pads eine exakte Breite enthalten, beispielsweise `{"GND":1.778,"DATA":1.0}` für ein Board mit genau diesen zwei Netzen. `movable_parts` ist die ausdrückliche Freigabeliste; `[]` hält alle Bauteile fest.

1. `reroute_board(..., dry_run=true)` berechnet einen Kandidaten auf einer Kopie.
2. Nur `complete=true` mit `plan_id` ist übernehmbar. Bei Fehlschlag bleiben Board und Platzierung unverändert; Diagnose und offene Verbindungen werden zurückgegeben.
3. Zum Schreiben denselben Designnamen, dieselben Breiten und dieselbe Freigabeliste mit `dry_run=false, plan_id="erhaltene ID"` verwenden.

Die ID ist an Board-Zustand und Optionen gebunden. Änderungen am Board, Serverneustart oder ein bereits verwendeter Plan erfordern eine neue Vorschau. Höchstens 16 vollständige Vorschauen werden im Prozess gehalten.

Für `LED-Streifen…` sind nur **X2, R1, R2 und JP1** freigegeben; JP2 und JP3 bleiben fest. N$5, N$6, N$13 und N$14 müssen durchgehend **1,778 mm** breit sein, die übrigen Netze mit mehreren Pads **1 mm**. Im API-Aufruf Dezimalpunkte verwenden.

## Geometrie und Absicherung

Planung, Vorschau und Rücklesen verwenden gemeinsame Schnitt- und Abstandstests auf Kupferflächen. Tatsächliche Breiten, gedrehte Pads/SMDs, Langpads, Durchkontaktierungen, Bohrungen, Sperrflächen, Fräsgeometrie und Konturausschnitte werden berücksichtigt. Nicht gewählte Pads bleiben auch im selben Netz Hindernisse. Ihre projizierte Fläche samt Mindestabstand ist auf allen Lagen gesperrt, einschließlich reiner Top-SMD-Pads über Bottom-Bahnen. Verstöße auf gegenüberliegenden Lagen werden als `pad_projection_clearance` gemeldet. Elektrische Padlagen und zulässige Anschlüsse bleiben unverändert. Vorhandene Leiterbahnen dürfen nur an ausdrücklich geplanten Endpunkten oder T-Knoten angeschlossen werden; zufällige Kreuzungen, längere Überlagerungen, Selbstüberschneidungen und Schleifen werden abgelehnt.

Die Suche verwendet objektbezogene Designabstände plus 0,01 mm Reserve. Kurven werden konservativ mit begrenztem Geometriefehler angenähert (Basisschranke 0,001 mm; die Prüfung meldet ihre Fehlerschranke). Nicht unterstützte Geometrie wird ausdrücklich gemeldet und blockiert sichere Schreibpfade. Gefüllte Kupferpolygone ohne autoritative Flächengeometrie werden nicht als sicher auswertbar behandelt.

Vor Übernahme eines kompletten Neuplans wird ein Board-XML-Backup unter `%LOCALAPPDATA%\fusion-electronics-mcp\backups` angelegt. Vor jedem Schreibvorgang ist ein erfolgreicher Fusion-DRC-Ausgangszustand erforderlich. Danach werden Geometrie, Verbindungen, Breiten, Lagen und Bestandsschutz sowie erneut Fusion-DRC geprüft. Neue Verstöße oder fehlgeschlagene Prüfungen lösen ein gruppiertes Undo mit geprüftem Rücklesen aus. Fusions Aufteilung gerader Segmente ist erlaubt, wenn Kupferfläche und Verbindungen erhalten bleiben.

Während einer Transaktion Fusion nicht manuell bearbeiten und das Dokument nicht wechseln. Bei Verbindungsabbruch oder Fusion-Absturz kann eine Wiederherstellung nicht garantiert werden; eine entsprechende Fehlermeldung verlangt manuelle Kontrolle. Änderungen bleiben ungespeichert.

## Grenzen und spätere Prüfung

Der Router verwendet die bestehende begrenzte Raster-/A*-Suche und vorhandene Platzierungsvorschläge. Er garantiert keinen legalen vollständigen Weg und kein globales Längenoptimum. Bestehende Vias in neu zu routenden Netzen und nicht unterstützte Kupferflächen können die Neuplanung verhindern. Ein erfolgloser Plan ersetzt niemals das vorhandene Board. Bestehende Fehler werden berichtet; DRC und Geometrieprüfung ersetzen keine elektrische oder mechanische Freigabe.

Regressionstests liegen unter `tests/`. Die bisherige MCP-Verbindung wurde vom Benutzer live bestätigt. Die zusätzliche Pad-Sperre wird lokal geprüft; ihre Live-Prüfung auf einer Board-Kopie steht noch aus. Lokale Regressionstests ausführen mit:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

## Herkunft

Enthält `server/` und `offline/` aus [groundplane-studio/fusion-electronics-mcp](https://github.com/groundplane-studio/fusion-electronics-mcp), Upstream-Version 0.3.0, Commit `84e53b12ad11ba24d7421c1890009daca448ee06`, MIT-Lizenz in `UPSTREAM-LICENSE`. Die lokale Routing-Ausgabe hat Version **0.2.1**, Einstiegspunkt `server/fusion_mcp/routing_only.py`. Nur die fünf oben genannten Werkzeuge werden registriert. Kommunikation mit Fusion erfolgt lokal; Board-Inhalte werden an den gewählten MCP-/KI-Client übergeben.

Prüfstand 23. November 2026: 60 lokale Geometrie-, Routing-, Platzierungs- und Transaktionstests bestanden; MCP-Start-/Schematest nach Korrektur seines Quellpfads ebenfalls bestanden (Version 0.2.1). Keine Live-Änderung an einer Platine für diese Erweiterung.
