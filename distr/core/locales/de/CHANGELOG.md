# DecisionsAI Changelog

## Was ist DecisionsAI?

DecisionsAI ist eine kostenlose, quelloffene, lokal zuerst arbeitende Kommandozentrale für deine KI-Tools, Coding-Agenten und deine Arbeit am Desktop. Steuere es per Sprache am Schreibtisch oder live vom Handy aus.

**Sprechen & Sehen**: Sprich mit deinem schwebenden Desktop-Assistenten, diktiere in jede App oder aktiviere Basejump Live für einen Echtzeit-Bildschirm-Copiloten mit lokaler OCR und kontrastreichen Overlays.

**Bauen & Ausliefern**: Plane Projekte, verwalte Tickets und Boards, lass deine Coding-Agenten parallel mit gemeinsamem lokalem Gedächtnis und Diff-Reviews laufen oder schneide KI-Videos mit 60 fps in Cutroom.

**Von überall steuern**: Koppele Telegram, um deinen Desktop live über WebRTC zu sehen und zu steuern, Freigaben für sensible Aktionen direkt zu erteilen und laufende Coding-Läufe vom Handy aus zu lenken.

### Erste Schritte

- [Installiere DecisionsAI](https://github.com/tensology/decisionsai#install) und öffne das schwebende Oracle, Agents oder Development.
- Verbinde lokale Modelle, Cloud-Anbieter oder Coding-Harnesses in den **Einstellungen**.
- Halte unter macOS `Option + Command`, um mit DecisionsAI zu sprechen, oder `Control + Command`, um in jede App zu diktieren.
- Verknüpfe Telegram unter **Einstellungen -> Erweitert** und sende dann `remote` an deinen Bot für die Live-Steuerung per Handy.

## [2.10.1] - 2026-12-23

### Neue Funktionen
- **Basejump Live (Echtzeit-Copilot für Bildschirm & Sprache)**: Aktiviere Basejump Live im Oracle-Menü für einen Copiloten, der deinen Bildschirm sieht und live mit dir spricht. Die OCR auf dem Gerät über die Apple Neural Engine liest Bildschirmtext in unter 5 ms, kombiniert mit der macOS-Bedienungshilfen-Zielerfassung und Prüfung vor dem Klick.
- **Grüner Ring-Cursor im Hintergrund, Overlays & Live-Sprachrouting**: Basejump Live nutzt einen eigenen grünen Ring-Cursor, ohne deine Maus zu kapern, zeichnet kontrastreiche Overlays und Live-Mermaid-Diagramme, verwirft Leerlauf-Frames, um Kosten zu sparen, übernimmt lokale Sprachreflexe, lässt dich Stimmen im laufenden Betrieb wechseln und spricht beim Beenden eine Zusammenfassung zu Zeit und Kosten.
- **Mehrsprachige Unterstützung (Englisch, Spanisch, Französisch & Arabisch mit RTL)**: Internationalisierung in DecisionsAI (Web-Oberfläche, Agenten-Prompts und Spracherkennung), in der Remote-App und auf der Website, einschließlich Rechts-nach-links-Layout für Arabisch und konfigurierbarer Seite der Remote-Steuerung (`left`/`right`).
- **Live-LLM-Rangliste, Kosten-vs-Qualität-Diagramme & Kie.ai-Katalog**: Die Rangliste bietet jetzt Pareto-Diagramme zu Kosten vs. Qualität, 4 Live-Vergleichsdiagramme, Best-by-Use-Case-Leitfäden und klügere Standardwerte (Parakeet v3 für Sprache, Vision-fähige Modelle für Computernutzung). Ruft dynamisch alle 272 Kie.ai-Modelle ab, die in die Bild- und Videotools eingebunden sind.
- **Klügere Initiative & stille Hintergrundrecherche**: Stille Hintergrundrecherche und Eingangsmeldungen unter Einstellungen -> Initiative, der Assistenten-Feed liegt jetzt unter den Sicherheitsprüfungen, und Ticket-Sperren des Arbeitsscanners lassen eingehende Elemente sauber auf Prüfung warten.
- **Einheitlicher MCP-Server-Tab & vereinheitlichte Einstellungen**: MCP-Server haben einen eigenen Tab, Drittanbieter und Agent-Tools wurden aufgeräumt, und die Dialoge für Einstellungen, MCP und Ollama-Downloads nutzen jetzt die gemeinsame `DecisionsUI`-Bibliothek.
- **Kombiniertes Startintro mit Überspringen-Option**: Die Intros von Tensology und DecisionsAI sind zu einem Startclip verschmolzen, mit einer Schließen-Schaltfläche beim Hovern, die fragt, ob das Intro beim nächsten Mal weiterlaufen soll, und deine Wahl speichert.

### Behoben
- **Anbieter- & Modelltrennung unter Einstellungen -> LLMs**: Modelllisten vermischen sich nicht mehr zwischen Anbietern, korrekte Modalitäts- und Preisangaben für OpenAI, Anthropic, Groq, NVIDIA, Kilo und Gemini, Kie.ai-Medientools erst mit aktivem Schlüssel verfügbar, und das Aktualisieren von Tool-Einstellungen übernimmt nicht mehr den aktiven Agenten.
- **Vollständige Telegram-Sprachantworten & Remote-Reload**: Vollständigkeit der Telegram-Sprachantworten korrigiert und zuverlässiges Live-Neuladen der Remote-App ergänzt.
- **Absturz bei Mehrmonitor-Aufnahme**: Ein Qt-Initialisierungsabsturz außerhalb des Hauptthreads bei der Aufnahme mehrerer Bildschirme (`capture_all_screens`) wurde behoben.
- **Flackern beim Rendern von Kalender & Nicht-Chat-Routen**: Das kurze Aufblitzen des Thread-Composers beim ersten Zeichnen im Kalender und in anderen Nicht-Chat-Ansichten von Development wurde beseitigt.
- **Drittanbieter & Anbieter-Logos**: Die Behandlung des Kilo-API-Schlüssels und die Logos von Groq und Grok Build in den Einstellungen wurden korrigiert.

## [2.10.0] - 2026-12-16

### Neue Funktionen
- **Schlankere Installation & integrierte lokale Spracherkennung**: Die Standardinstallation wurde auf Kernpakete reduziert, optionale Zusatzpakete werden bei Bedarf geladen. Lokale Spracherkennung ohne API-Schlüssel (Parakeet, Canary und Whisper) läuft privat auf deinem Rechner.
- **Geführte Ersteinrichtung & Gesundheitsdiagnose**: Ein 4-stufiger Onboarding-Ablauf erkennt lokale Tools automatisch und empfiehlt kostenlose lokale Ollama-Modelle direkt zum Start. `python -m distr.core.doctor` prüft Sprache, Modelle, Berechtigungen und Gedächtnis, ohne Schlüssel preiszugeben.
- **Schnellere Sprachreaktion & Geräuschbehandlung**: Gängige Sprachbefehle reagieren sofort, ohne auf die Cloud zu warten. Die Hintergrundgeräusch-Filterung deckt gleichbleibendes Raumrauschen ab, die Transkription startet früh in Sprechpausen, und Push-to-Talk wärmt dein Modell vorab auf.
- **Desktop-Sicherheit, Datenschutzmaskierung & Sofort-Stopp**: Mehrstufige Sicherheitsprüfungen vor sensiblen Aktionen, automatische Maskierung privater Fenster bei Bildschirmaufnahmen und ein Doppel-Escape-Notaus, der jeden Desktop-Lauf sofort stoppt.
- **Cutroom-Videostudio-Upgrade**: Cutroom wurde für 60-fps-Timeline-Schnitt mit `J`/`K`/`L`-Kürzeln, Wellenformen, Voiceovers, automatischer Transkription, WYSIWYG-Export mit Untertiteln und Lautheitsausgleich, Blender-3D-Overlays und agentengestütztem Videoschnitt neu gebaut.

### Behoben
- **Coding-Agent- & CLI-Integrationen**: Bessere Kompatibilität mit Pi, Codex, Hermes, OpenCode, Cline, Antigravity und Warp, damit Sitzungen ohne defekte Flags oder fehlende Pfade starten.
- **Aktualisierte Modelle, Vision, Sprache & Kostenerfassung**: Veraltete Standardmodelle bei OpenAI, Anthropic, Gemini, Groq und OpenRouter aktualisiert. Randfälle bei Vision und Sprach-Streaming (AssemblyAI, Fish Audio, KiloCode) behoben und Anbieter-Kostensätze aktualisiert.

## [2.9.8] - 2026-12-05

### Hinzugefügt
- **Fixierte Übersichtskarte, Live-Schrittliste & Aufgabenaufteilung**: Das obere Thread-Banner wurde durch eine schwebende Übersichtskarte am rechten Rand ersetzt (`Review +N -N`, Dateien, Terminal, Plugins, Subagenten, Aufgaben, Artefakte). Außerdem gibt es jetzt eine Inline-Schrittliste in Echtzeit, die mit `update_steps` und der CLI-Plan-Synchronisierung verbunden ist.
- **Diff-Viewer-Schublade für Threads**: Ein Klick auf eine geänderte Datei in der Arbeitstabelle eines Threads oder in der Übersichtskarte öffnet einen seitlich einblendbaren Diff-Viewer mit Unified- und Split-Ansicht, Dateinavigation und Kopierfunktion.
- **Visual-Plan-Editor im Photoshop-Stil**: Das Visual-Plan-Fenster wurde zu einem Ebeneneditor mit schwebenden Werkzeugen, Canvas-Größenänderung, Farben, Rückgängig/Wiederholen, Ebenenpanel und PNG/PSD-Export ausgebaut.
- **Native macOS-Musik- & Maschinensteuerung**: AppleScript-Wiedergabe für Spotify und Apple Music, exakte prozentuale Lautstärkeregelung und `machine_control` (Helligkeit, Dunkelmodus, Akku, WLAN, Bluetooth, App-Steuerung, Sperren/Ruhezustand und schreibgeschützte Festplattenscans) hinzugefügt.
- **Proaktiver Wert- & Hygiene-Monitor**: Schreibgeschützte Hintergrundprüfungen auf Website-Ausfälle, veraltete Downloads (Bereinigung immer erst nach Bestätigung) und fehlerhafte Automatisierungen, mit Ruhezeiten und einem interaktiven Tab **Development -> Incoming -> Proactive**.
- **Battlefield-Evaluierungs-Framework & Trust-Gate vor dem Release**: Sandbox-basierte deterministische und Live-LLM-Evaluierungssuiten (`scripts/battlefield_eval.py`), die 134 aktive Tools ohne veraltete oder leere Schemas abdecken, sowie ein Sammler für Fehler aus dem jüngsten Verlauf.
- **Überschreiben des Inhabernamens & saisonale Themes**: Ein konfigurierbarer Anzeigename für den Inhaber in den Einstellungen und überarbeitete saisonale Composer-Themes.
- **Dateibasierte Planung (`<project>/planning/`)**: Speicherung von `sitemap.json`, `pages/*.wire` und `tickets/*.md` auf der Festplatte, mit Schaltflächen zum Abrufen der Sitemap, zum Leeren und zum deduplizierten Import von Markdown-Tickets.
- **Sitemap-Diffing, Design-Gate & Projekt-Watchdog**: Gelbe/grüne Rahmen für Sitemap-Unterschiede, deterministische Regeln zur Design-Konformität, begrenztes Ticket-Building und ein Kanban-Watchdog, der jeweils 3 Tickets gleichzeitig bearbeitet (`Backlog -> In Progress -> QA`).
- **Kanban „Alle archivieren“ & Berichte-Upgrades**: Eine Schaltfläche „Alle archivieren“ für die Spalten „Complete“. Berichte wurden mit SWR-Caching, Sammlern für Claude-Code- und Antigravity-Sitzungen, per Ziehen verschiebbaren und skalierbaren Kalenderblöcken, Zoomsteuerung und Abgleich der Tensology-Zeiteinträge aufgewertet.
- **Remote-WebRTC & virtuelles Mikrofon-Routing**: Standard-WebRTC-Auflösung (1920x1200 bei 15 FPS) für geringere CPU- und Uplink-Last abgestimmt, einen Schalter **Soundstreaming aktivieren** hinzugefügt und die automatische Umschaltung des virtuellen macOS-Mikrofons für Remote-Push-to-Talk angebunden.

### Behoben
- **Whisper-Stilllen-Filter & Normalisierung von Gedankenstrichen**: Whisper-Halluzinationen bei Stille (`"Thanks for watching."`, `"Subtitles by..."`) werden gefiltert, ohne echte kurze Befehle zu verwerfen. Unicode-Gedankenstriche (Em/En-Dash) werden in Live-Streams, gespeicherten Chats, TTS und ausgehenden Telegram-Nachrichten normalisiert.
- **Laufzuverlässigkeit, Wiederherstellung bei Blockaden & Begrenzung von Werten**: Sprach-Unterbrechungen werden sauber als `turn_cancelled` statt als fehlgeschlagene Läufe eingestuft. Fortschrittstimer werden nach langen Tools aktualisiert, außerhalb des Bereichs liegende numerische Pydantic-Argumente werden begrenzt, und veraltete 30-Minuten-Schreibsperren laufen ab.
- **12 falsch-positive Tool-Blocker beseitigt & Inline-Freigaben ergänzt**: Falsche Blockaden bei eingegrenzten Vorgaben, Anfragen mit mehreren Punkten, umgangssprachlichem `"no"` und neuen E-Mail-Entwürfen behoben. 90 Sekunden lang gültige Inline-Schaltflächen „Genehmigen/Ablehnen“ in Telegram und vollständige Testabdeckung der isolierten Ausführung aller 134 Tools hinzugefügt.
- **Reflexive Sprache löst keine Tools mehr aus & Gmail-Threading korrigiert**: Persönliche Überlegungen, Hypothesen und Verneinungen lösen Tools nicht mehr automatisch aus. Das Reply-Threading von `draft_email` funktioniert jetzt beim ersten Versuch, und ein Deadlock bei E-Mail-Abfragen nach einem Neustart wurde entfernt.
- **Stille leere Antworten & erfundene Aktionen beseitigt**: Begrenzte Wiederholungen mit ehrlichem Fallback bei leeren LLM-Antworten, ein anbieterübergreifender Schutz gegen Aktionsbehauptungen ohne Tool-Aufruf und das Entfernen roher interner Fehlerbanner vor der Telegram-Zustellung.
- **Veraltete Legacy-Tools entfernt & Tool-Schemas repariert**: 13 veraltete Legacy-Workflow-Tools entfernt, alle 23 Tools mit Parametern, die leere Schemas ausgaben, repariert und `/docs/`-API-Endpunkte auf `/api/agents` und `/api/development` bereinigt.
- **Feinschliff bei Sprache, Remote & Berichten**: Push-to-Talk-Aufwärmphase gehärtet, Pausentoleranz im Dauermodus auf 1,5 s verlängert, den Automatisierungs-Bereich der Seitenleiste gefiltert und die Zeiteintrags-Dialoge der Berichte aufgeräumt (mit einer Mindestblockgröße von 18 Minuten).

## [2.9.7] - 2026-12-03

### Hinzugefügt

- **Live-Visualisierungen im Player.** Der Visualizer reagiert auf das Audio, während DecisionsAI spricht. Ein Klick darauf wechselt zwischen den Stilen. Um ihn für einen Skin ein- oder auszuschalten, öffnen Sie den Skin unter **Preferences → Skins** und verwenden Sie den Schalter **Voice player**.
- Unterhalb von **Hands-Free Mode** im Oracle- und im Tray-Menü wurde ein Schalter **Echo Cancellation (AEC)** hinzugefügt. Der Schalter überschreibt den aktuellen Zuhörmodus.
- **[MailShot](https://github.com/tensology/mailshot)** ist eine Gmail-ähnliche Webmail-App, die Sie auf Ihrem eigenen Server betreiben können. Sie synchronisiert eingehende E-Mails aus einem IMAP-Postfach, versendet über SMTP und bietet eine Browseroberfläche zum Lesen, Verfassen, Suchen und Organisieren von E-Mails. Mit dem DecisionsAI-Connector können Sie E-Mails suchen, Nachrichten oder ganze Threads lesen, Anhänge herunterladen, Entwürfe erstellen und auflisten, nach Ihrer Freigabe senden und Nachrichten löschen.
- Development kann für ein älteres Ticket neue Validierungen vorbereiten, wenn die ursprünglichen Nachweise fehlen, und verlinkt Reviewer auf den Ausführungs-Thread.

### Geändert

- Neuinstallationen starten mit dem Oracle bei 100 px und einer Breite des Sprach-Players vom 2,4-Fachen der Oracle-Größe. Das Verhältnis ist anfangs gesperrt, sodass der Player mit dem Oracle skaliert.
- Unter macOS wählt der Wechsel zu Push-to-Talk Standard-Audio aus. Der Wechsel in den Dauermodus wählt Apple Voice Processing. Sowohl die Mikrofonaufnahme als auch die Lautsprecherwiedergabe wechseln live, auch während einer gesprochenen Antwort.
- Die Ticket-Zuweisung prüft das gewählte Backend und Modell anhand der gespeicherten Ausführungsqualifikation, bevor die Arbeit gestartet wird. Workflow-Validierung und Abschluss bewahren die Nachweise für das geprüfte Ticket auf.

### Behoben

- Beim Start der Sprachausgabe bleibt der aktuelle Audiopfad ausgewählt. Der Desktop streamt Fish-Audio-Antworten außerdem mit verbesserter Satzverarbeitung.
- Anfragen zum Löschen von E-Mails verwenden jetzt den Mail-Connector, und MailShot-Fehler werden dem Benutzer angezeigt.
- Eingehende Folgenachrichten bleiben dem zugehörigen Ticket-Thread zugeordnet, und abgeschlossene Workflows aktualisieren den Verlauf der verknüpften Automatisierung.
- Automatisierungspläne lassen sich auf schmalen Bildschirmen leichter bearbeiten.

## [2.9.6] - 2026-11-24

### Neue Funktionen

- **WebRTC-Remote-Desktop.** Die Computer-Ansicht streamt standardmäßig über WebRTC. Das überarbeitete Layout gibt dem Desktop-Feed mehr Platz, die Tastatursteuerung bleibt bis zum Bedarf ausgeblendet. Monitor-Schaltflächen wechseln zwischen Bildschirmen, und **All screens** fasst sie zu einem Desktop zusammen.
- **Gestreamte Sprachantworten in Remote.** Fish Audio, OpenAI und ElevenLabs streamen Audio bereits während der Synthese. Kokoro streamt jeweils einen Satz. Remote spielt PCM ab, sobald es eintrifft, und behält einen Ogg-Fallback bei. ([Audio-Streaming-Änderung](https://github.com/tensology/decisionsai/commit/b5493b4c166c84221865b49887da13fda554437e))
- **Visueller Seiten-Designer.** Planning kann ein bestehendes Projekt in eine Seitenübersicht einlesen, aus gerenderten Seiten bearbeitbare Stencils erzeugen und Änderungen in Desktop- und Mobilgrößen in der Vorschau zeigen. Der Designer bietet Rückgängig, Wiederholen und das Löschen von Seiten.
- **Ticketgesteuerte Entwicklung.** Freigegebene Programmierarbeit läuft im verknüpften Thread des Tickets. Wird ein Ticket auf **In Progress** verschoben, startet sein Timer; bei **QA** pausiert er. Reviewer können die Arbeit zurück auf **In Progress** setzen oder als **Complete** markieren.

### Hinzugefügt

- Gemeinsame Skills zum Auffrischen generischer Oberflächen, zum Extrahieren von Design-Tokens aus Referenzseiten und zum Testen gerenderter Abläufe mit der Playwright CLI hinzugefügt. Der UI/UX-Skill leitet Agenten zum passenden Spezialisten für die jeweilige Anfrage.
- Trackpad-ähnliche Touch-Eingabe in der Remote-Computeransicht hinzugefügt. Doppeltippen führt einen Doppelklick aus, ein Zwei-Finger-Tipp einen Rechtsklick, ein Zwei-Finger-Wischen scrollt, und Zusammen-/Auseinanderziehen zoomt. Gedrückt halten zum Ziehen.
- Eine Planning-Bibliothek für wiederverwendbare Widgets, Layouts und Vorlagen hinzugefügt. Pläne werden im Planning-Ordner des Projekts gespeichert.
- Test-Renderings, die außerhalb des Projekts geschrieben werden, und Build-Ticket-Vorschauen für Agenten hinzugefügt. Stencils bewahren Spalten, Abstände, geerbte Komponenten und Verknüpfungen zwischen Steuerelementen und Anwendungslogik.
- Unterstützung für das Erstellen mehrerer Tickets aus einer Unterhaltung hinzugefügt, wobei die Verknüpfungen zu Board und Development-Thread erhalten bleiben.
- Fortsetzen von Workflows in der Development-Review hinzugefügt. Tool-Aktivität, geänderte Dateien und Hinweise bleiben im ursprünglichen Thread.
- Ticketspezifische Freigaben für im Chat angeforderte Code-Änderungen hinzugefügt. Freigabekarten sind auf dem Desktop, in Telegram und in Remote verfügbar. Untersuchungen unterscheiden zwischen lokalen Änderungen und schreibgeschütztem Produktionszugriff.
- Inbox-Triage hinzugefügt, die Quellnachrichten und Anhänge aufbewahrt und einen Lösungsplan sowie eine Antwort zur Prüfung entwirft. Unterstützte Korrekturen können an einer Kopie getestet und nach der Freigabe verifiziert werden. Antwortentwürfe akzeptieren getipptes oder gesprochenes Feedback.
- Agent-, Modell-, Stimm- und Oracle-Skin-Einstellungen pro Chat hinzugefügt, mit Agentenauswahl für Chat-Gruppen.
- Echounterdrückung und die Möglichkeit, gesprochene Antworten in kontinuierlichen Sprachunterhaltungen zu unterbrechen, auf unterstützten Setups hinzugefügt.
- Hayley-Animationen und einen Llama-Skin mit Kopfhörern hinzugefügt.
- Gemeinsamer lokaler Speicher-Hub: MemPalace auf 3.11.0 festgelegt, mit einem einzigen, nur über Loopback erreichbaren `mempalace serve`-LaunchAgent (Port 8766, Token 0600). Der Speicheradapter von Decisions läuft nun über MCP/HTTP durch den Hub, mit lokalem Journal als Fallback, und öffnet Chroma nie, solange der Hub läuft.
- `distr.core.mempalace.installer` (install/uninstall/status) und der Bootstrap beim ersten Start (`firstrun.maybe_bootstrap`). `installer/install.sh` führt ihn standardmäßig aus.
- Harness-Anbindung für Claude Code, Codex, Cursor, Kilo (stdio-Forwarder) und Pi (Skill). Sie gilt nur für installierte Harnesses, sichert Konfigurationen, ist idempotent und entfernbar.
- Erfassung von Frustration (Laya mit Regex-Fallback, standardmäßig mit Schwärzung) und eine nächtliche Überprüfung jede zweite Nacht, die Vorschläge zur Freigabe einreiht und nie automatisch anwendet. Reihenfolge der Reviewer: codex, dann claude, dann Decisions LLM (OpenRouter `minimax/minimax-m3.1-flash`, danach kostenlos `thinkingmachines/inkling-small:free`).
- Ausschalter: die Einstellung `frustration_capture`, `DECISIONS_FRUSTRATION_CAPTURE`, `DECISIONS_MEMPALACE_HUB` und `DECISIONS_MEMPALACE_HARNESS_WIRING`.
- Im Entwickler-Debug-Modus kann eine tägliche Selbstüberprüfung wiederkehrende Probleme aus der jüngsten Aktivität erkennen und Verbesserungen zur Prüfung vorschlagen. Sie ändert keine Projektdateien.
- Der Orchestrator kann Mailshot auf Kundenprobleme überwachen (zum Beispiel einen falschen Rechnungssatz), einen Vorschlag in Telegram und Incoming mit Lösungsplan und entworfener Antwort erstellen und vor jedem Schreibzugriff auf die Freigabe warten. Er sendet keine E-Mails an den Kunden und wendet den eigenen Tensology-Satz nicht an, wenn dieser nicht der vereinbarte Satz des Kunden ist.
- Planning kann den Blueprint und die Seiten-Stencils eines Projekts in einer festen Reihenfolge in Backlog-Tickets umwandeln: zuerst die Basisvorlage, dann die Seiten in Abhängigkeitsreihenfolge, jeweils mit Seiten-Stencil, Akzeptanzkriterien und Planungsnotizen.

### Geändert

- Das WebRTC-Aufnahmelimit auf 2560 × 1600 angehoben und den Bitratenbereich erweitert, um Details auf hochauflösenden Displays zu erhalten. ([WebRTC-Änderungen](https://github.com/tensology/decisionsai/commit/a97503d439ff531c91dfff47a74ef545d2adc90c))
- Planning-Scans erkennen jetzt serverseitig gerenderte Seiten und im Anwendungscode deklarierte React-Routen. Scans überspringen generierte Bundles und verwenden das letzte Ergebnis wieder, wenn sich Projektdateien nicht geändert haben.
- Seiten-Vorschaubilder und gespeicherte Knotenpositionen zur Planning-Karte hinzugefügt. Der Tab „Data“ kombiniert nun Projektdateien und das Datenbankdiagramm.
- Die Development-Seitenleiste zeigt jetzt Projekte, Boards, Workflows und aktive Arbeit mit Lesesteuerung. Planning verlinkt auf das jeweilige Ticket, und Development markiert überfällige Tickets.
- Blockierte Workflow-Läufe suchen fehlenden Kontext, etwa einen Repository-Pfad, selbst heraus und versuchen es einmal erneut, bevor sie Eingaben anfordern.
- Den Job-Fortschritt in eine einzige, sich aktualisierende Telegram-Nachricht verlegt und eine Statuszeile in Remote hinzugefügt.
- Den „Zum Abbrechen wischen“-Streifen in Remote an die gehaltene Sprachtaste ausgerichtet, Zähler für Boards und Incoming ergänzt und die Sprachtaste an den Agenten des aktiven Threads gebunden.
- Der Vorlese-Player bleibt zwischen Antworten geöffnet, verarbeitet längere Sätze und liest auf Anfrage den Inhalt der Zwischenablage oder markierten Text vor.
- Bildanfragen verwenden jetzt das gewählte Modell und melden, wenn Bildeingabe nicht unterstützt wird. Websuche-Ergebnisse enthalten Titel und Quellenlinks.
- Der MemPalace-Bootstrap bevorzugt das installierte Paket gegenüber dem Referenz-Klon. Das Seed-Mining wird übersprungen, solange der Hub den Palace verwaltet.
- Planning kann eine gespeicherte lokale Testsitzung wiederverwenden, um Seiten hinter einer Anmeldung zu erfassen, und eine erfasste Seite einer Route mit variablem Pfad zuordnen.
- Aus Gmail oder einem Ticket gestartete Arbeit meldet ihre Schritte fortlaufend: eine sich aktualisierende Telegram-Nachricht oder eine Statuszeile in der Remote-App, wenn eine Live-Remote-Sitzung offen ist. Die Timer der Development-Threads starten weiterhin mit dem Lauf und pausieren, wenn er endet.
- Die PMC-Verifizierung verweigert jetzt auch Datenbank-Dump-Tools (`pg_dump`, `pg_dumpall`, `mysqldump` und `sqlite3`), nicht nur die bisherigen Befehle für Commit, Push, Deploy und Migrate.

### Behoben

- Jira-Links behoben, die das falsche Projekt oder Board anzeigten, sowie Board-Aktualisierungen, die Änderungen innerhalb derselben Spalte verpassten.
- Freigabe-Wettläufe zwischen Telegram und Incoming behoben. Beide Kanäle aktualisieren dieselbe Entscheidung, und ein gemeinsamer Dispatch-Schlüssel verhindert, dass das Ticket doppelt gestartet wird. Abgelehnte und erledigte Initiative-Vorschläge bleiben verworfen.
- Die Ablaufprüfung auf dem Desktop behoben, die verhinderte, dass reguläre Incoming-Vorschläge gestartet oder zusammengeführt werden konnten. Abgelaufene Initiative-Aktionen erfordern eine neue Freigabe.
- Telegram-Nachrichten und Tastendrücke behoben, die bei kurzen Desktop-Verbindungsabbrüchen verloren gingen. Das Relay puffert sie bis zu 15 Minuten und spielt sie bei der Wiederverbindung ab. Callback-IDs bleiben über Neustarts erhalten, um wiederholte Ausführung zu verhindern.
- Die Remote-Tastatur und Anzeigesteuerung behoben, die beim Neuverbinden des WebRTC-Feeds verschwanden.
- Remote-Antworten behoben, die bei Relay-Neuverbindungen verloren gingen. Wiederholte Zustellversuche bewahren die ursprüngliche Anfrage, sodass eine gesprochene Folgefrage denselben Lauf fortsetzt.
- Doppeltes Audio behoben, wenn mehrere Remote-Seiten geöffnet waren. Nur die Seite, die die Anfrage gestellt hat, spielt die Antwort ab.
- Den scheinbar stehenden Chat behoben, während `message_agent` auf die Antwort eines anderen Agenten wartete. Der Chat zeigt, welcher Agent antwortet, und löscht den Status, wenn der Aufruf endet. ([Fix für den Agenten-Fortschritt](https://github.com/tensology/decisionsai/commit/7ec850a849c19b4a8feaf6dbd6fe60a0845cb59b))
- Workflow-Läufe behoben, die als fehlgeschlagen markiert wurden, während das konfigurierte Fallback-Modell noch arbeitete.
- Überholte Antworten behoben, die im Vorlese-Player erneut abgespielt wurden.
- Hayley-Animationen behoben, die in Safari nicht abgespielt wurden, indem sie als VP9 Profil 0 kodiert werden. ([Safari-Animations-Fix](https://github.com/tensology/decisionsai/commit/8867ffcdb946066a18c4c46b80cee0196bb783d1))
- Hintergrundaufrufe von LiteLLM behoben, die den in den Einstellungen gespeicherten Anbieterschlüssel ignorierten. Die Startprüfung fordert zur Einrichtung auf, wenn kein nutzbarer Anbieter konfiguriert ist.

### Sicherheit

- Projekt-Tools am Lesen von Zugangsdaten-Dateien gehindert und erkannte Zugangsdaten in Tool- und Chat-Ausgaben geschwärzt.
- Das Token in der URL für Live-Updates durch ein einmal verwendbares Stream-Ticket ersetzt.
- Planning-Vorschau-Aufnahmen auf `GET`-Anfragen beschränkt, sodass das Rendern einer Seite kein Formular absenden kann.

## [2.9.5] - 2026-11-07

### Hinzugefügt

- Die portable Apple-Silicon-App als DMG verpackt.
- Auswahl der lokalen Sprach-Engine und Stimme während der Einrichtung hinzugefügt, zusätzlich zur Einrichtung von Cloud-Anbietern.
- Update-Prüfung und -Installation über die Einstellungen für Git-Installationen hinzugefügt.
- Eigenständigen Pi-CLI-Zugriff in Development hinzugefügt und die Seitenleiste leichter einklappbar gemacht.
- Das Apple-Silicon-DMG enthält Python und native Abhängigkeiten, sodass die App ohne separate Python-Installation läuft. Einstellungen und Downloads werden in macOS Application Support gespeichert.
- Optionale Vosk- und Whisper-Sprachdownloads sowie ein separates Avatar-Medienpaket hinzugefügt. Modell-Downloads melden ihren Fortschritt und werden vor der Aktivierung geprüft.
- Eine Update-Prüfung im Hintergrund zur gebündelten macOS-App hinzugefügt. Ist eine neuere stabile Version verfügbar, bietet die App einen Link zur Download-Seite für die manuelle Installation an.
- Eine Auswahl für Benachrichtigungstöne und gemeinsam genutzte Workflow-Threads hinzugefügt.
- Eine Incoming-Vorschlagsansicht mit getrennten Tabs „Details“, „Tasks“, „Files“ und „Source“ hinzugefügt.
- Ziehen zum Zusammenführen für Incoming-Vorschläge, die zum selben Projekt gehören, hinzugefügt.
- Cron-Zeitfenster, Benachrichtigungsregeln und schreibgeschützte Ausführung für geplante Automatisierungen hinzugefügt.
- Quick Reply für E-Mails in Incoming und schreibgeschützte Gmail-Suche für geplante Workflows hinzugefügt.
- Geplantes Veröffentlichen einzelner Medien im WhatsApp-Status und eigene Meldung für Testläufe hinzugefügt.
- Verwaltete Workflow-Klassen und einen Ticket-Router hinzugefügt, der festhält, warum er einen Workflow gewählt hat.

### Geändert

- Unterbrechungen bei Push-to-Talk zuverlässiger gemacht, und wartende Sprachausgaben stauen sich nicht mehr hinter neueren Aufgaben.
- Workflow-Berichte unterscheiden jetzt zwischen abgeschlossenen und gestoppten Läufen und zeigen die vom Coding-Tool gemeldeten Token-Zahlen an.
- Profilbilder verknüpfter WhatsApp-Unterhaltungen werden 24 Stunden lokal zwischengespeichert.
- Die Liste der Incoming-Vorschläge wird zwischengespeichert, sodass Aktualisierungen sie ersetzen können, ohne die sichtbare Ansicht zu leeren.
- Layouts von Actions, Snippets und Einstellungen für kleinere Bildschirme angepasst.
- Verwaltete Workflow-Verträge werden beim Start an Ort und Stelle aktualisiert, sodass bestehende Workflows Phasenänderungen übernehmen.

### Behoben

- Die Suche nach benutzerdefinierten Stimm-Persönlichkeiten behoben, und die konfigurierte Stimme bleibt beim Öffnen der Chat-Einstellungen erhalten.
- Neue Workflow-Läufe behoben, die veraltete Links verwendeten und Schritte als abgeschlossen markierten, obwohl das Ergebnis nicht eindeutig war.
- Abstürze der macOS-Menüleiste behoben, die durch Starten oder Stoppen von Push-to-Talk und Diktat ausgelöst wurden. Tray-Aktualisierungen laufen jetzt im nächsten Tick der Ereignisschleife.
- Die Absturzschleife von Whisper beim Start behoben, verursacht durch einen falschen Pfad der nativen Bibliothek in `pywhispercpp`.
- Den Verlust früher Tokens im Live-Chat behoben, auch bei diktierten Antworten. Das erste Token kann die Antwortblase erzeugen, und Ereignisse verwenden die Konversations-ID, die der Browser abonniert.
- Live-Chat-Aktualisierungen behoben, die nach einer WebSocket-Neuverbindung stoppten. Der Browser abonniert ohne Seitenaktualisierung neu.
- Chat-Tokens behoben, die erst erschienen, wenn der Browser-Tab aktiv wurde. Eingehende Tokens hängen für die Darstellung nicht mehr von einem Animation-Frame ab.
- Fish-Audio-Antworten behoben, die zu schnell abgespielt wurden, weil Synthese und Wiedergabe beide die gewählte Geschwindigkeit anwandten.
- Das Vorlesen behoben, das Sätze verlor oder mehrere Lesevorgänge der Seite „About“ einreihte. Stopp funktioniert nun auch ohne aktiven Chat.
- Veraltete WhatsApp-Unterhaltungen nach einem Neustart behoben. Beim Wiederverbinden werden verpasste Nachrichten abgerufen, und Incoming ordnet verknüpfte WhatsApp-Konversations-IDs zuverlässiger zu.
- Langsame Geräteerkennung behoben, die den Sprachagenten blockierte. Abfragen speichern Ergebnisse jetzt zwischen, pausieren nach Fehlern und aktualisieren das Standardgerät bei Änderungen.
- E-Mail-Antworten behoben, die eine Thread-ID als Empfängeradresse verwendeten.
- Verschachtelte Tool-Schemas behoben, die von strengen Anbietern wie Gemini abgelehnt wurden.
- Das Zeitlimit der Speicherabfrage begrenzt, damit ein langsamer lokaler Speicherdienst nicht jeden Chat-Zug blockieren kann.
- Initiative behoben, die wiederholt Arbeit vorschlug, die nicht vorankommen konnte.
- Der geroutete Workflow bleibt erhalten, wenn die Aktualisierung des zugehörigen Development-Threads fehlschlug.
