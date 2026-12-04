# Congress Trade Monitor

Kostenloser Monitor für Aktien-Trades von US-Kongressmitgliedern (STOCK Act, Periodic Transaction Reports).
Er läuft alle 30 Minuten auf GitHub Actions, filtert nach **Führung und Ausschussvorsitzenden**, bewertet die Trades und sendet einen **Push aufs Handy** (ntfy). Er handelt **nicht** automatisch.

## Was er tut

| Schritt | Quelle |
|---|---|
| Neue Meldungen House | `disclosures-clerk.house.gov` (Jahres-ZIP + PTR-PDFs) |
| Neue Meldungen Senat | `efdsearch.senate.gov` (letzte 14 Tage) |
| Rollen, Partei, Staat | `unitedstates/congress-legislators` (GitHub) |
| Firmensitz | SEC `company_tickers.json` + `data.sec.gov/submissions` |
| Push | `ntfy.sh` |

**Filter:** Nur Personen mit Führungsrolle, Vorsitz oder Ranking Member in einem Hauptausschuss (keine Unterausschüsse). Dazu `EXTRA_WATCH` (Standard: `pelosi`), diese Namen werden immer gemeldet.

**Bewertung**

| Merkmal | Punkte |
|---|---|
| Führungsrolle (z. B. Speaker, Majority Leader, Whip) | +3 |
| Vorsitz Hauptausschuss | +2 |
| Ranking Member (ohne Vorsitz) | +1 |
| Mehrheitspartei der Kammer | +1 |
| Mindestbetrag ab 50.001 $ / ab 250.001 $ | +1 / +2 |
| Firmensitz im Heimatstaat | +1 |

- **Kauf:** Push ab `MIN_SCORE` (Standard 3).
- **Verkauf:** Push nur bei Führung oder Vorsitz, als Warnung mit höherer Priorität.
- **Scan/Papiermeldung** einer beobachteten Person: Push „MANUELL PRÜFEN“ mit Link.
- Nur Aktien `[ST]` und Optionen `[OP]`. Anleihen, Fonds usw. werden ignoriert.
- Mehr als 5 Treffer in einer Meldung: die restlichen kommen als ein Sammel-Push.

Beispiel: `KAUF NVDA | Score 6 | Mike Johnson (R-LA)` → Aktie, ab 250.001 $, Trade-Datum, Meldedatum, Rollen. Ein Tipp auf den Push öffnet die Original-Meldung.

## Einrichtung (ca. 10 Minuten)

1. **ntfy-App installieren** (iOS/Android, kostenlos). Mit „+“ ein Thema abonnieren. Wähle einen langen, geheimen Namen, z. B. `kongress-7f3k9q2m1x`. Jeder, der den Namen kennt, kann mitlesen.
2. **Öffentliches GitHub-Repo anlegen** und alle Dateien aus diesem ZIP hochladen (inkl. Ordner `.github`).
   Öffentliche Repos haben unbegrenzte Actions-Minuten. **Bei privatem Repo** in `.github/workflows/monitor.yml` den Cron auf `0 * * * *` (stündlich) ändern, sonst reichen die 2.000 Freiminuten nicht.
   Das Thema steht nur im Secret, nicht im Code. `state.json` enthält nur Meldungs-IDs.
3. **Secrets anlegen:** Repo → *Settings → Secrets and variables → Actions → New repository secret*
   - `NTFY_TOPIC` = dein geheimes Thema
   - `USER_AGENT` = Name und E-Mail, z. B. `Max Muster max@example.com` (verlangt die SEC)
   - Optional unter *Variables*: `MIN_SCORE` (Standard 3)
4. **Schreibrechte prüfen:** *Settings → Actions → General → Workflow permissions* → „Read and write permissions“ (falls die Organisation das sperrt).
5. **Workflow einmal manuell starten:** Tab *Actions* → „Congress Trade Monitor“ → *Run workflow*.
   Der erste Lauf markiert alle vorhandenen Meldungen still als gesehen und schickt nur **„Monitor aktiv“**. Danach kommen nur neue Meldungen.

Lokal testen (ohne Push, nur Ausgabe): `pip install -r requirements.txt` und `python monitor.py` ohne `NTFY_TOPIC`.

## Hinweise

- **Senat blockiert teils Bots** (auch IPs von GitHub). Dann fehlen Senats-Meldungen, der House-Teil läuft weiter. Nach 6 Fehlläufen in Folge (3 h) kommt einmal ein Hinweis-Push.
- **Meldeverzug:** Trades werden bis zu 45 Tage später gemeldet. Der Monitor ist für Filter und Warnsignale gedacht, nicht für Tempo.
- **Pelosis Amtszeit endet am 3. Januar 2027.** Danach verschwindet sie aus den Personendaten. Späte Meldungen von ihr werden über `EXTRA_WATCH` weiter erkannt. Du kannst den Namen in `monitor.py` ändern.
- **Rollen** kommen aus `congress-legislators`. Das Projekt aktualisiert Ausschuss-Daten mit Verzögerung, vor allem am Anfang eines neuen Kongresses (Januar 2027).
- **PDF-Erkennung** per Regex. Ungewöhnliche Layouts können einzelne Trades verpassen. Im Zweifel den Link öffnen.
- GitHub pausiert geplante Workflows nach 60 Tagen ohne Repo-Aktivität. Die Commits von `state.json` halten das Repo meist aktiv. Sonst im Tab *Actions* wieder aktivieren.
- Cron-Läufe auf GitHub starten oft einige Minuten zu spät. Das ist normal.

## Später geplant

- Backtest ab **Meldedatum** (nicht Trade-Datum), Haltedauer 6–12 Monate
- FEC-Spenderdaten (Spenden der Firma an die Person) als weiterer Score-Punkt

---

**Keine Anlageberatung.** Dieses Werkzeug zeigt nur öffentliche Meldungen an. Entscheidungen und Risiken liegen allein bei dir.
