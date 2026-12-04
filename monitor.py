#!/usr/bin/env python3
"""
Congress Trade Monitor
======================
Holt neue STOCK-Act-Meldungen (Periodic Transaction Reports) von House und Senat,
filtert nach Kongress-Führung und Ausschussvorsitzenden, bewertet sie und sendet
Push-Nachrichten über ntfy.sh. Kein automatisches Handeln, keine Anlageberatung.

Umgebungsvariablen:
  NTFY_TOPIC   geheimes ntfy-Thema (fehlt es, werden Pushes nur ausgegeben)
  USER_AGENT   "Name email@domain" (von der SEC verlangt)
  MIN_SCORE    Mindest-Score für Kauf-Pushes (Standard 3)
  NTFY_SERVER  Standard https://ntfy.sh
  STATE_FILE   Standard state.json
"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import re
import sys
import time
import traceback
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field

import pdfplumber
import requests
import yaml
from bs4 import BeautifulSoup

# --------------------------------------------------------------------------- #
# Konfiguration
# --------------------------------------------------------------------------- #
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
USER_AGENT = os.environ.get("USER_AGENT", "").strip() or "CongressTradeMonitor contact@example.com"
MIN_SCORE = int(os.environ.get("MIN_SCORE", "3") or 3)
STATE_FILE = os.environ.get("STATE_FILE", "state.json")

EXTRA_WATCH = {"pelosi"}          # diese Nachnamen immer melden
SENATE_LOOKBACK_DAYS = 14
MAX_PUSH_PER_FILING = 5           # darüber: Sammel-Push
MAX_RETRIES = 3                   # Download-Versuche pro Meldung
SEEN_KEEP_DAYS = 420              # alte IDs danach aus state.json entfernen
ERROR_ALERT_AFTER = 6             # Fehler-Push nach 6 Fehlläufen in Folge (= 3 h)
TIMEOUT = 60

HOUSE_ZIP = "https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip"
HOUSE_PDF = "https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{year}/{doc_id}.pdf"
SENATE_BASE = "https://efdsearch.senate.gov"
LEG_BASES = [
    "https://raw.githubusercontent.com/unitedstates/congress-legislators/main/",
    "https://unitedstates.github.io/congress-legislators/",
]
SEC_TICKERS = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik:010d}.json"

TODAY = dt.date.today()

session = requests.Session()
session.headers.update({"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"})


def log(*a):
    print(*a, flush=True)


def http_get(url: str, **kw) -> requests.Response:
    kw.setdefault("timeout", TIMEOUT)
    r = session.get(url, **kw)
    r.raise_for_status()
    return r


# --------------------------------------------------------------------------- #
# Hilfsfunktionen
# --------------------------------------------------------------------------- #
def norm(s: str | None) -> str:
    """Akzente entfernen, klein, nur Buchstaben/Ziffern."""
    if not s:
        return ""
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]", "", s.lower())


SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "md", "phd"}


def norm_last(s: str | None) -> str:
    parts = [p for p in re.split(r"[\s,]+", str(s or "")) if p]
    while parts and norm(parts[-1]) in SUFFIXES:
        parts.pop()
    return norm(" ".join(parts))


def to_date(v) -> dt.date | None:
    """YAML liefert date-Objekte, manchmal Strings."""
    if v is None:
        return None
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%Y %H:%M:%S"):
        try:
            return dt.datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def fmt_date(v) -> str:
    d = to_date(v)
    return d.strftime("%d.%m.%Y") if d else (str(v) if v else "?")


def fmt_usd(n: int | None) -> str:
    return "?" if n is None else f"{n:,} $".replace(",", ".")


# --------------------------------------------------------------------------- #
# Personen (congress-legislators)
# --------------------------------------------------------------------------- #
@dataclass
class Person:
    bioguide: str
    first: str
    last: str
    full: str
    chamber: str            # "house" / "senate"
    state: str
    party: str              # "D" / "R" / "I"
    caucus: str             # "D" / "R" für Mehrheitsberechnung
    initials: set = field(default_factory=set)
    leadership: list = field(default_factory=list)
    chairs: list = field(default_factory=list)
    rankings: list = field(default_factory=list)
    majority: bool = False

    @property
    def label(self) -> str:
        return f"{self.full} ({self.party}-{self.state})"

    @property
    def is_key(self) -> bool:
        return bool(self.leadership or self.chairs or self.rankings)

    def roles_text(self) -> str:
        out = []
        if self.leadership:
            out.append("Führung: " + ", ".join(self.leadership))
        if self.chairs:
            out.append("Vorsitz: " + ", ".join(self.chairs))
        if self.rankings:
            out.append("Ranking Member: " + ", ".join(self.rankings))
        if self.majority:
            out.append("Mehrheitspartei")
        return " · ".join(out)


PARTY = {"Democrat": "D", "Republican": "R", "Independent": "I"}


def fetch_yaml(name: str):
    last_err = None
    for base in LEG_BASES:
        try:
            return yaml.safe_load(http_get(base + name).content)
        except Exception as e:  # nächste Quelle probieren
            last_err = e
    raise RuntimeError(f"{name} nicht ladbar: {last_err}")


def load_people() -> list[Person]:
    legislators = fetch_yaml("legislators-current.yaml")
    membership = fetch_yaml("committee-membership-current.yaml") or {}
    try:
        committees = fetch_yaml("committees-current.yaml") or []
        cnames = {c.get("thomas_id"): c.get("name") for c in committees if c.get("thomas_id")}
    except Exception:
        cnames = {}

    people: dict[str, Person] = {}
    for leg in legislators:
        terms = leg.get("terms") or []
        if not terms:
            continue
        t = terms[-1]
        end = to_date(t.get("end"))
        if end and end < TODAY:
            continue
        n = leg.get("name", {})
        party = PARTY.get(t.get("party"), (t.get("party") or "?")[:1])
        caucus = PARTY.get(t.get("caucus") or t.get("party"), party)
        p = Person(
            bioguide=leg["id"]["bioguide"],
            first=n.get("first", ""),
            last=n.get("last", ""),
            full=n.get("official_full") or f"{n.get('first', '')} {n.get('last', '')}",
            chamber="house" if t.get("type") == "rep" else "senate",
            state=t.get("state", ""),
            party=party,
            caucus=caucus,
            initials={norm(x)[:1] for x in (n.get("first"), n.get("nickname"), n.get("middle")) if x},
        )
        for role in leg.get("leadership_roles") or []:
            s, e = to_date(role.get("start")), to_date(role.get("end"))
            if (s is None or s <= TODAY) and (e is None or e >= TODAY):
                p.leadership.append(role.get("title", "Leadership"))
        people[p.bioguide] = p

    # Hauptausschüsse: 4-stelliger Code (z. B. HSAG), Unterausschüsse haben Ziffern
    for code, members in membership.items():
        if not re.fullmatch(r"[A-Z]{4}", str(code)):
            continue
        cname = cnames.get(code, code)
        for m in members or []:
            p = people.get(m.get("bioguide"))
            title = str(m.get("title") or "").lower().strip()
            if not p or not title:
                continue
            if title.startswith("chair") or title == "co-chairman":
                p.chairs.append(cname)
            elif title.startswith("ranking"):
                p.rankings.append(cname)

    # Mehrheitspartei je Kammer aus Sitzverteilung
    for chamber in ("house", "senate"):
        cnt = {"D": 0, "R": 0}
        for p in people.values():
            if p.chamber == chamber and p.caucus in cnt:
                cnt[p.caucus] += 1
        if cnt["D"] == cnt["R"]:
            continue  # Patt (z. B. Senat 50:50) -> kein Bonus
        maj = max(cnt, key=cnt.get)
        log(f"Sitze {chamber}: D={cnt['D']} R={cnt['R']} -> Mehrheit {maj}")
        for p in people.values():
            if p.chamber == chamber:
                p.majority = p.caucus == maj
    return list(people.values())


class PeopleIndex:
    def __init__(self, people: list[Person]):
        self.people = people
        self.by_chamber = {"house": [], "senate": []}
        for p in people:
            self.by_chamber[p.chamber].append(p)

    def _cands(self, chamber: str, last: str) -> list[Person]:
        nl = norm_last(last)
        if not nl:
            return []
        pool = self.by_chamber[chamber]
        exact = [p for p in pool if norm_last(p.last) == nl]
        if exact:
            return exact
        # Mehrteilige Namen: letztes Wort oder Teilstring
        return [p for p in pool if nl and (nl in norm_last(p.last) or norm_last(p.last) in nl)
                and min(len(nl), len(norm_last(p.last))) >= 4]

    def match_house(self, last: str, first: str, state: str) -> Person | None:
        c = [p for p in self._cands("house", last) if p.state == state]
        if len(c) > 1:
            fi = norm(first)[:1]
            c = [p for p in c if fi in p.initials] or c
        return c[0] if c else None

    def match_senate(self, last: str, first: str) -> Person | None:
        c = self._cands("senate", last)
        fi = norm(first)[:1]
        c2 = [p for p in c if fi in p.initials]
        if c2:
            return c2[0]
        return c[0] if len(c) == 1 else None


# --------------------------------------------------------------------------- #
# Datenmodell Meldung/Transaktion
# --------------------------------------------------------------------------- #
@dataclass
class Tx:
    ticker: str
    asset: str          # "Aktie" / "Option"
    kind: str           # "P" / "S"
    trade_date: str
    min_amount: int | None
    name: str = ""


@dataclass
class Filing:
    uid: str            # z. B. H:20012345 / S:<uuid>
    chamber: str
    first: str
    last: str
    state: str
    filed: str
    url: str
    paper: bool = False


# --------------------------------------------------------------------------- #
# House
# --------------------------------------------------------------------------- #
def house_years() -> list[int]:
    return [TODAY.year - 1, TODAY.year] if TODAY.month <= 2 else [TODAY.year]


def fetch_house_index(year: int) -> list[Filing]:
    r = http_get(HOUSE_ZIP.format(year=year))
    out = []
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        xml_name = next(n for n in z.namelist() if n.lower().endswith(".xml"))
        root = ET.fromstring(z.read(xml_name))
    for m in root.iter("Member"):
        g = lambda k: (m.findtext(k) or "").strip()
        if g("FilingType") != "P" or not g("DocID"):
            continue
        doc = g("DocID")
        out.append(Filing(
            uid=f"H:{doc}", chamber="house", first=g("First"), last=g("Last"),
            state=g("StateDst")[:2].upper(), filed=g("FilingDate"),
            url=HOUSE_PDF.format(year=g("Year") or year, doc_id=doc),
        ))
    return out


TX_RE = re.compile(
    r"(?<![A-Za-z])(P|S \(partial\)|S|E)\s+(\d{1,2}/\d{1,2}/\d{4})\s+(\d{1,2}/\d{1,2}/\d{4})\s+\$\s?([\d,]+)"
)
TICKER_RE = re.compile(r"\(([A-Z][A-Z0-9.\-/]{0,9})\)\s*\[([A-Z]{2})\]")
TYPE_ONLY_RE = re.compile(r"\[([A-Z]{2})\]")


def parse_house_text(text: str) -> list[Tx]:
    """Zeilenbasiert: Transaktionsdaten stehen in der ersten Zeile einer Zeile der Tabelle,
    der Ticker in derselben oder einer der folgenden Zeilen."""
    text = text.replace("\x00", "")
    lines = [l.strip() for l in text.splitlines()]
    tx_idx = [(i, TX_RE.search(l)) for i, l in enumerate(lines)]
    tx_idx = [(i, m) for i, m in tx_idx if m]
    out = []
    for k, (i, m) in enumerate(tx_idx):
        nxt = tx_idx[k + 1][0] if k + 1 < len(tx_idx) else len(lines)
        block = " ".join(lines[i: min(nxt, i + 5)])
        tm = TICKER_RE.search(block)
        if not tm:
            # Ticker kann auch in der Zeile vor den Daten stehen (seltener Umbruch)
            if i > 0 and (k == 0 or tx_idx[k - 1][0] < i - 1):
                tm = TICKER_RE.search(lines[i - 1] + " " + block)
        if not tm:
            continue
        code = tm.group(2)
        if code not in ("ST", "OP"):
            continue
        kind_raw = m.group(1)
        if kind_raw == "E":
            continue
        name = lines[i][: m.start()].strip()
        name = re.sub(r"^(SP|JT|DC)\s+", "", name)
        name = re.split(r"\s*\([A-Z][A-Z0-9.\-/]{0,9}\)\s*\[", name)[0].strip()
        out.append(Tx(
            ticker=tm.group(1).upper(),
            asset="Aktie" if code == "ST" else "Option",
            kind="P" if kind_raw == "P" else "S",
            trade_date=m.group(2),
            min_amount=int(m.group(4).replace(",", "")),
            name=name[:60],
        ))
    return out


def fetch_house_transactions(f: Filing) -> list[Tx] | None:
    """None = nicht lesbar (Scan)."""
    r = http_get(f.url)
    with pdfplumber.open(io.BytesIO(r.content)) as pdf:
        text = "\n".join((pg.extract_text() or "") for pg in pdf.pages)
    if len(text.strip()) < 80:
        return None
    return parse_house_text(text)


# --------------------------------------------------------------------------- #
# Senat
# --------------------------------------------------------------------------- #
class Senate:
    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": USER_AGENT})
        self.ready = False

    def _connect(self):
        home = f"{SENATE_BASE}/search/home/"
        r = self.s.get(home, timeout=TIMEOUT)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        tok = soup.find("input", {"name": "csrfmiddlewaretoken"})
        if not tok:
            raise RuntimeError("Senat: kein CSRF-Token (evtl. Bot-Sperre)")
        r = self.s.post(home, data={"prohibition_agreement": "1",
                                    "csrfmiddlewaretoken": tok["value"]},
                        headers={"Referer": home}, timeout=TIMEOUT)
        r.raise_for_status()
        self.ready = True

    def _csrf(self) -> str:
        return self.s.cookies.get("csrftoken") or self.s.cookies.get("csrf") or ""

    def list_filings(self) -> list[Filing]:
        if not self.ready:
            self._connect()
        start = (TODAY - dt.timedelta(days=SENATE_LOOKBACK_DAYS)).strftime("%m/%d/%Y 00:00:00")
        out, offset = [], 0
        while True:
            data = {
                "start": str(offset), "length": "100",
                "report_types": "[11]", "filer_types": "[]",
                "submitted_start_date": start, "submitted_end_date": "",
                "candidate_state": "", "senator_state": "", "office_id": "",
                "first_name": "", "last_name": "",
                "csrfmiddlewaretoken": self._csrf(),
            }
            r = self.s.post(f"{SENATE_BASE}/search/report/data/", data=data, timeout=TIMEOUT,
                            headers={"Referer": f"{SENATE_BASE}/search/",
                                     "X-CSRFToken": self._csrf()})
            r.raise_for_status()
            j = r.json()
            rows = j.get("data") or []
            for row in rows:
                first, last, _office, link_html, filed = (list(row) + [""] * 5)[:5]
                a = BeautifulSoup(link_html, "html.parser").find("a")
                href = a.get("href", "") if a else ""
                mm = re.search(r"/search/view/(ptr|paper)/([^/]+)/", href)
                if not mm:
                    continue
                out.append(Filing(
                    uid=f"S:{mm.group(2)}", chamber="senate",
                    first=str(first).strip(), last=str(last).strip(), state="",
                    filed=str(filed).strip(), url=SENATE_BASE + href,
                    paper=mm.group(1) == "paper",
                ))
            offset += len(rows)
            if not rows or offset >= int(j.get("recordsTotal") or 0) or offset > 2000:
                break
        return out

    def transactions(self, f: Filing) -> list[Tx]:
        if not self.ready:
            self._connect()
        r = self.s.get(f.url, timeout=TIMEOUT, headers={"Referer": f"{SENATE_BASE}/search/"})
        r.raise_for_status()
        if "prohibition_agreement" in r.text:
            raise RuntimeError("Senat: Session abgelaufen")
        return parse_senate_html(r.text)


def parse_senate_html(html: str) -> list[Tx]:
    soup = BeautifulSoup(html, "html.parser")
    table = soup.find("table")
    if not table:
        return []
    headers = [th.get_text(" ", strip=True).lower() for th in table.find_all("th")]

    def col(*keys):
        for i, h in enumerate(headers):
            if any(h == k for k in keys):
                return i
        for i, h in enumerate(headers):
            if any(k in h for k in keys):
                return i
        return None

    c_date = col("transaction date")
    c_tick = col("ticker")
    c_name = col("asset name")
    c_atype = col("asset type")
    c_type = col("type")
    c_amt = col("amount")
    out = []
    body = table.find("tbody") or table
    for tr in body.find_all("tr"):
        tds = [td.get_text(" ", strip=True) for td in tr.find_all("td")]
        if len(tds) < len(headers) - 1 or not tds:
            continue
        get = lambda i: tds[i] if i is not None and i < len(tds) else ""
        ticker = get(c_tick).replace("--", "").strip().upper()
        atype = get(c_atype).lower()
        ttype = get(c_type).lower()
        if not ticker or re.search(r"\bETF\b", get(c_name), re.I):
            continue
        if "option" in atype:
            asset = "Option"
        elif atype.startswith("stock"):
            asset = "Aktie"
        else:
            continue
        if ttype.startswith("purchase"):
            kind = "P"
        elif ttype.startswith("sale"):
            kind = "S"
        else:
            continue
        am = re.search(r"\$\s?([\d,]+)", get(c_amt))
        out.append(Tx(ticker=ticker, asset=asset, kind=kind, trade_date=get(c_date),
                      min_amount=int(am.group(1).replace(",", "")) if am else None,
                      name=get(c_name)[:60]))
    return out


# --------------------------------------------------------------------------- #
# SEC: Firmensitz
# --------------------------------------------------------------------------- #
class SecLookup:
    def __init__(self, cache: dict):
        self.cache = cache          # ticker -> Staat ("" = unbekannt)
        self.map: dict[str, int] | None = None

    def _load_map(self):
        j = http_get(SEC_TICKERS).json()
        self.map = {str(v["ticker"]).upper(): int(v["cik_str"]) for v in j.values()}

    def state(self, ticker: str) -> str:
        t = ticker.upper().replace(".", "-").replace("/", "-")
        if t in self.cache:
            return self.cache[t]
        st = ""
        try:
            if self.map is None:
                self._load_map()
            cik = self.map.get(t)
            if cik:
                time.sleep(0.15)  # SEC: max. 10 Anfragen/s
                j = http_get(SEC_SUBMISSIONS.format(cik=cik)).json()
                st = ((j.get("addresses") or {}).get("business") or {}).get("stateOrCountry") or ""
        except Exception as e:
            log(f"SEC-Abfrage {t} fehlgeschlagen: {e}")
            return ""  # nicht cachen, später neu versuchen
        self.cache[t] = st
        return st


# --------------------------------------------------------------------------- #
# Bewertung
# --------------------------------------------------------------------------- #
def score(p: Person | None, tx: Tx, company_state: str) -> int:
    s = 0
    if p:
        if p.leadership:
            s += 3
        if p.chairs:
            s += 2
        elif p.rankings:
            s += 1
        if p.majority:
            s += 1
        if company_state and company_state == p.state:
            s += 1
    if tx.min_amount is not None:
        if tx.min_amount >= 250_001:
            s += 2
        elif tx.min_amount >= 50_001:
            s += 1
    return s


def is_relevant(p: Person | None, last: str) -> bool:
    return (p is not None and p.is_key) or norm_last(last) in EXTRA_WATCH


def merge_txs(txs: list[Tx]) -> list[Tx]:
    """Mehrere Trades gleicher Aktie/Richtung in einer Meldung zusammenfassen."""
    groups: dict[tuple, list[Tx]] = {}
    for t in txs:
        groups.setdefault((t.ticker, t.kind, t.asset), []).append(t)
    out = []
    for g in groups.values():
        if len(g) == 1:
            out.append(g[0])
            continue
        dates = sorted({x.trade_date for x in g}, key=lambda d: to_date(d) or TODAY)
        amts = [x.min_amount for x in g if x.min_amount is not None]
        out.append(Tx(ticker=g[0].ticker, asset=g[0].asset, kind=g[0].kind,
                      trade_date=dates[0] if len(dates) == 1 else f"{fmt_date(dates[0])}–{fmt_date(dates[-1])}",
                      min_amount=sum(amts) if amts else None,
                      name=f"{g[0].name} ({len(g)} Trades)".strip()))
    return out


def build_pushes(f: Filing, p: Person | None, txs: list[Tx], sec: SecLookup) -> list[dict]:
    txs = merge_txs(txs)
    label = p.label if p else f"{f.first} {f.last}".strip() + (f" ({f.state})" if f.state else "")
    extra = norm_last(f.last) in EXTRA_WATCH
    roles = p.roles_text() if p else ""
    pushes = []
    for tx in txs:
        cstate = sec.state(tx.ticker) if p else ""
        sc = score(p, tx, cstate)
        if tx.kind == "P":
            if not (sc >= MIN_SCORE or extra):
                continue
            title = f"KAUF {tx.ticker} | Score {sc} | {label}"
            prio, tags = (4 if sc >= MIN_SCORE + 3 else 3), ["chart_with_upwards_trend"]
        else:
            if not ((p and (p.leadership or p.chairs)) or extra):
                continue
            title = f"VERKAUF {tx.ticker} | Score {sc} | {label}"
            prio, tags = 5 if (p and p.leadership) else 4, ["warning"]
        lines = [
            f"{tx.asset}{' – ' + tx.name if tx.name else ''}",
            f"Mindestbetrag: {fmt_usd(tx.min_amount)}",
            f"Trade: {fmt_date(tx.trade_date)} · Gemeldet: {fmt_date(f.filed)}",
        ]
        if cstate:
            lines.append(f"Firmensitz: {cstate}" + (" (Heimatstaat)" if p and cstate == p.state else ""))
        if roles:
            lines.append(roles)
        if tx.kind == "S":
            lines.append("Warnsignal: Verkauf durch Führung/Vorsitz")
        pushes.append(dict(title=title, message="\n".join(lines), click=f.url,
                           priority=prio, tags=tags))

    if len(pushes) > MAX_PUSH_PER_FILING:
        keep = pushes[:MAX_PUSH_PER_FILING - 1]
        rest = pushes[MAX_PUSH_PER_FILING - 1:]
        keep.append(dict(
            title=f"+{len(rest)} weitere Trades | {label}",
            message="\n".join(r["title"].split(" | ")[0] + " · " + r["title"].split(" | ")[1]
                              for r in rest),
            click=f.url, priority=max(r["priority"] for r in rest), tags=["page_facing_up"]))
        pushes = keep
    return pushes


def unreadable_push(f: Filing, p: Person | None) -> dict:
    label = p.label if p else f"{f.first} {f.last}"
    msg = [f"Meldung vom {fmt_date(f.filed)} ist ein Scan/Papierformular.",
           "Bitte manuell prüfen (Link antippen)."]
    if p and p.roles_text():
        msg.append(p.roles_text())
    return dict(title=f"MANUELL PRÜFEN | {label}", message="\n".join(msg),
                click=f.url, priority=3, tags=["mag"])


# --------------------------------------------------------------------------- #
# Push
# --------------------------------------------------------------------------- #
def push(title: str, message: str, click: str | None = None, priority: int = 3,
         tags: list | None = None) -> bool:
    payload = {"topic": NTFY_TOPIC, "title": title, "message": message, "priority": priority}
    if click:
        payload["click"] = click
    if tags:
        payload["tags"] = tags
    if not NTFY_TOPIC:
        log("[DRY-RUN PUSH]", json.dumps(payload, ensure_ascii=False))
        return True
    for attempt in range(3):
        try:
            r = requests.post(NTFY_SERVER, json=payload, timeout=30)
            if r.status_code == 429:
                time.sleep(6)
                continue
            r.raise_for_status()
            time.sleep(0.5)
            return True
        except Exception as e:
            log(f"Push fehlgeschlagen ({attempt + 1}/3): {e}")
            time.sleep(2)
    return False


# --------------------------------------------------------------------------- #
# Zustand
# --------------------------------------------------------------------------- #
def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as fh:
            st = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        st = {}
    st.setdefault("seen", {})
    st.setdefault("init", {})
    st.setdefault("retries", {})
    st.setdefault("errors", {})
    st.setdefault("sec_state", {})
    if isinstance(st["seen"], list):  # Abwärtskompatibilität
        st["seen"] = {k: TODAY.isoformat() for k in st["seen"]}
    return st


def save_state(st: dict) -> None:
    cutoff = (TODAY - dt.timedelta(days=SEEN_KEEP_DAYS)).isoformat()
    st["seen"] = {k: v for k, v in sorted(st["seen"].items()) if v >= cutoff}
    st["sec_state"] = dict(sorted(st["sec_state"].items()))
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(st, fh, indent=1, ensure_ascii=False, sort_keys=True)
        fh.write("\n")


def note_error(st: dict, source: str, ok: bool, err: str = "") -> None:
    cur = st["errors"].get(source, 0)
    if ok:
        if cur:
            st["errors"].pop(source, None)
        return
    if cur >= ERROR_ALERT_AFTER:
        return  # bereits gemeldet, Zähler nicht weiter ändern (weniger Commits)
    cur += 1
    st["errors"][source] = cur
    if cur == ERROR_ALERT_AFTER:
        push(f"Monitor-Problem: {source}",
             f"{source} schlägt seit {cur} Läufen fehl.\n{err[:300]}", priority=2, tags=["construction"])


# --------------------------------------------------------------------------- #
# Hauptablauf
# --------------------------------------------------------------------------- #
def process(f: Filing, st: dict, idx: PeopleIndex, sec: SecLookup, senate: Senate | None) -> None:
    """Verarbeitet eine neue Meldung. Markiert sie als gesehen, außer bei Fehlern (Retry)."""
    p = idx.match_house(f.last, f.first, f.state) if f.chamber == "house" \
        else idx.match_senate(f.last, f.first)
    if p and not f.state:
        f.state = p.state
    if not is_relevant(p, f.last):
        st["seen"][f.uid] = TODAY.isoformat()
        return

    log(f"Relevante Meldung: {f.uid} {f.first} {f.last} ({f.filed})")
    pushes: list[dict]
    try:
        if f.paper:
            txs = None
        elif f.chamber == "house":
            txs = fetch_house_transactions(f)
        else:
            txs = senate.transactions(f)
    except Exception as e:
        n = st["retries"].get(f.uid, 0) + 1
        log(f"  Abruf fehlgeschlagen ({n}/{MAX_RETRIES}): {e}")
        if n < MAX_RETRIES:
            st["retries"][f.uid] = n
            return
        txs = None  # nach mehreren Fehlversuchen: als nicht lesbar melden

    pushes = [unreadable_push(f, p)] if txs is None else build_pushes(f, p, txs, sec)
    log(f"  {0 if txs is None else len(txs)} Aktien/Options-Trades, {len(pushes)} Push(es)")
    if all(push(**pp) for pp in pushes):
        st["seen"][f.uid] = TODAY.isoformat()
        st["retries"].pop(f.uid, None)
    else:
        st["retries"][f.uid] = st["retries"].get(f.uid, 0) + 1


def main() -> int:
    st = load_state()
    before = json.dumps(st, sort_keys=True)

    try:
        people = load_people()
    except Exception as e:
        log(f"Personendaten nicht ladbar: {e}")
        note_error(st, "Personendaten", False, str(e))
        if json.dumps(st, sort_keys=True) != before:
            save_state(st)
        return 1
    note_error(st, "Personendaten", True)
    idx = PeopleIndex(people)
    key = [p for p in people if p.is_key]
    log(f"{len(people)} Abgeordnete geladen, {len(key)} mit Führungs-/Ausschussrolle")
    sec = SecLookup(st["sec_state"])

    # --- House ---
    house: list[Filing] = []
    house_ok = True
    for y in house_years():
        try:
            fs = fetch_house_index(y)
            log(f"House {y}: {len(fs)} PTR-Meldungen im Index")
            house += fs
        except Exception as e:
            log(f"House {y} fehlgeschlagen: {e}")
            # Im Januar fehlt die neue Jahresdatei oft noch -> kein Fehler
            if not (y == TODAY.year and TODAY.month == 1):
                house_ok = False
                note_error(st, "House", False, str(e))
    if house_ok:
        note_error(st, "House", True)

    # --- Senat (Fehler dürfen House nicht stoppen) ---
    senate = Senate()
    senate_list: list[Filing] = []
    senate_ok = False
    try:
        senate_list = senate.list_filings()
        senate_ok = True
        log(f"Senat: {len(senate_list)} PTR-Meldungen (letzte {SENATE_LOOKBACK_DAYS} Tage)")
        note_error(st, "Senat", True)
    except Exception as e:
        log(f"Senat fehlgeschlagen: {e}")
        note_error(st, "Senat", False, str(e))

    first_run = not st["init"]
    for src, ok, items in (("house", house_ok and bool(house), house),
                           ("senate", senate_ok, senate_list)):
        if not ok:
            continue
        if not st["init"].get(src):
            # Erster Lauf dieser Quelle: alles still als gesehen markieren
            for f in items:
                st["seen"][f.uid] = TODAY.isoformat()
            st["init"][src] = TODAY.isoformat()
            log(f"{src}: Erstlauf, {len(items)} Meldungen still markiert")
            continue
        new = [f for f in items if f.uid not in st["seen"]]
        log(f"{src}: {len(new)} neue Meldungen")
        for f in new:
            try:
                process(f, st, idx, sec, senate)
            except Exception:
                log(f"Fehler bei {f.uid}:\n{traceback.format_exc()}")

    if first_run and st["init"]:
        push("Monitor aktiv",
             f"Beobachte {len(key)} Personen mit Führungs-/Ausschussrolle + {', '.join(sorted(EXTRA_WATCH))}.\n"
             f"House: {'ok' if house_ok else 'Fehler'} ({len(house)} Meldungen), "
             f"Senat: {'ok' if senate_ok else 'Fehler'} ({len(senate_list)} Meldungen).\n"
             f"Vorhandene Meldungen wurden still übernommen. Min. Score Kauf: {MIN_SCORE}.",
             priority=2, tags=["white_check_mark"])

    if json.dumps(st, sort_keys=True) != before:
        save_state(st)
        log("state.json aktualisiert")
    else:
        log("state.json unverändert")
    return 0


if __name__ == "__main__":
    sys.exit(main())
