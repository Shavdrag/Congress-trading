#!/usr/bin/env python3
"""Selbsttest: wertet die letzten echten Meldungen wichtiger Personen aus,
ohne Pushes zu senden und ohne state.json zu ändern. Schreibt selftest_report.md."""
import io
import os

os.environ["NTFY_TOPIC"] = ""  # niemals pushen

import pdfplumber
import monitor as m

N_HOUSE = int(os.environ.get("N_HOUSE", "6"))
N_SENATE = int(os.environ.get("N_SENATE", "4"))
out = ["# Selbsttest", ""]


def section(f, p, txs, raw=""):
    out.append(f"## {f.uid} · {p.label if p else f.first + ' ' + f.last} · gemeldet {f.filed}")
    out.append(f"[Original]({f.url})  ")
    if p:
        out.append(f"Rollen: {p.roles_text() or '-'}")
    if txs is None:
        out.append("\n**Nicht lesbar (Scan/Papier)**")
    else:
        out.append(f"\n**{len(txs)} Aktien/Options-Trades erkannt**\n")
        out.append("| Ticker | Typ | Art | Trade | Mindestbetrag | Name |")
        out.append("|---|---|---|---|---|---|")
        for t in txs:
            out.append(f"| {t.ticker} | {'KAUF' if t.kind == 'P' else 'VERKAUF'} | {t.asset} | "
                       f"{t.trade_date} | {m.fmt_usd(t.min_amount)} | {t.name} |")
        pushes = m.build_pushes(f, p, txs, sec)
        out.append(f"\nWürde {len(pushes)} Push(es) senden:")
        for pp in pushes:
            out.append(f"- `{pp['title']}` (Prio {pp['priority']})")
    if raw:
        out.append("\n<details><summary>PDF-Rohtext</summary>\n\n```\n" + raw[:4000] + "\n```\n</details>")
    out.append("")


people = m.load_people()
idx = m.PeopleIndex(people)
sec = m.SecLookup({})
out.append(f"{len(people)} Abgeordnete, {sum(p.is_key for p in people)} mit Rolle\n")

# --- House ---
house = []
for y in (m.TODAY.year, m.TODAY.year - 1):
    try:
        house += m.fetch_house_index(y)
    except Exception as e:
        out.append(f"House {y}: Fehler {e}")
house.sort(key=lambda f: m.to_date(f.filed) or m.TODAY, reverse=True)
done = 0
for f in house:
    p = idx.match_house(f.last, f.first, f.state)
    if not m.is_relevant(p, f.last):
        continue
    try:
        r = m.http_get(f.url)
        with pdfplumber.open(io.BytesIO(r.content)) as pdf:
            raw = "\n".join((pg.extract_text() or "") for pg in pdf.pages)
        txs = None if len(raw.strip()) < 80 else m.parse_house_text(raw)
        section(f, p, txs, raw)
    except Exception as e:
        out.append(f"## {f.uid} Fehler: {e}\n")
    done += 1
    if done >= N_HOUSE:
        break

# --- Senat ---
try:
    sen = m.Senate()
    m.SENATE_LOOKBACK_DAYS = 120
    lst = sen.list_filings()
    lst.sort(key=lambda f: m.to_date(f.filed) or m.TODAY, reverse=True)
    done = 0
    for f in lst:
        p = idx.match_senate(f.last, f.first)
        if not m.is_relevant(p, f.last):
            continue
        txs = None if f.paper else sen.transactions(f)
        section(f, p, txs)
        done += 1
        if done >= N_SENATE:
            break
    if not done:
        out.append(f"Senat: {len(lst)} Meldungen, keine von wichtigen Personen")
except Exception as e:
    out.append(f"Senat: Fehler {e}")

with open("selftest_report.md", "w", encoding="utf-8") as fh:
    fh.write("\n".join(out) + "\n")
print("\n".join(out))
