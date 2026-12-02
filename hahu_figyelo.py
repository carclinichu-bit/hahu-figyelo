#!/usr/bin/env python3
"""
Használtautó.hu figyelő – 5 percenként ellenőrzi a keresési linkjeidet,
és CSAK az új hirdetésekről küld push értesítést a telefonodra (ntfy).

Nincs szükség külső csomagra, elég a Python 3.8+.

Használat:
    python3 hahu_figyelo.py            # folyamatosan fut, 5 percenként néz
    python3 hahu_figyelo.py --once     # egyszer lefut (cron / Feladatütemező)
    python3 hahu_figyelo.py --test     # próba-értesítést küld a telefonra
"""

import hashlib
import json
import os
import random
import re
import sys
import time
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

# ======================== BEÁLLÍTÁSOK ========================

# 1) Az ntfy témád neve. Legyen hosszú és egyedi (aki tudja, az olvashatja!).
#    Ugyanezt írd be a telefonos ntfy appban a "Subscribe to topic" résznél.
NTFY_TOPIC = "hahu-IRD-AT-EZT-x7k29q"
NTFY_SERVER = "https://ntfy.sh"

# 2) A figyelt keresések. A linket a használtautó.hu-n a mentett keresés
#    megnyitása után a böngésző címsorából másold ki – úgy, hogy előtte a
#    rendezést "Legújabb hirdetés elöl"-re állítottad.
KERESESEK = [
    {"nev": "Pl. Octavia kombi", "url": "https://www.hasznaltauto.hu/talalatilista/IDE_JON_A_LINK"},
    # {"nev": "Második keresés", "url": "https://www.hasznaltauto.hu/talalatilista/..."},
]

# 3) Ellenőrzési időköz másodpercben (300 = 5 perc).
IDOKOZ = 300

# GitHubon a fenti két beállítást a "Secrets" adja (NTFY_TOPIC, KERESESEK),
# így azok nem látszanak a nyilvános tárolóban.
if os.environ.get("NTFY_TOPIC"):
    NTFY_TOPIC = os.environ["NTFY_TOPIC"].strip()
if os.environ.get("KERESESEK"):
    # Soronként egy keresés:  Név | link   (a név elhagyható)
    KERESESEK = []
    for i, sor in enumerate(os.environ["KERESESEK"].splitlines(), 1):
        sor = sor.strip()
        if not sor:
            continue
        nev, _, url = sor.rpartition("|")
        KERESESEK.append({"nev": nev.strip() or f"Keresés {i}", "url": url.strip()})

# Ide menti, mely hirdetéseket látta már (a szkript mellé).
ALLAPOT_FAJL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hahu_latott.json")

# =============================================================

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

# Hirdetés-link: pl. /szemelyauto/skoda/octavia/skoda_octavia_2.0_tdi-21345678
HIRDETES_UTVONAL = re.compile(r"^/(?:[a-z0-9_\-]+/){2,}[^/]*-(\d{6,9})/?$", re.I)
AR_MINTA = re.compile(r"(\d{1,3}(?:[ .  ]\d{3})+)\s*(?:Ft|HUF)", re.I)


def naplo(uzenet):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {uzenet}", flush=True)


class LinkGyujto(HTMLParser):
    """Összegyűjti a hirdetés-linkeket és a hozzájuk tartozó szöveget."""

    def __init__(self, alap_url):
        super().__init__(convert_charrefs=True)
        self.alap = alap_url
        self.hirdetesek = {}  # id -> {"url", "cim", "pozicio"}
        self._aktualis = None
        self._szoveg = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        href = dict(attrs).get("href") or ""
        teljes = urljoin(self.alap, href)
        p = urlparse(teljes)
        if "hasznaltauto.hu" not in p.netloc:
            return
        m = HIRDETES_UTVONAL.match(p.path)
        if not m:
            return
        hid = m.group(1)
        self._aktualis = hid
        self._szoveg = []
        if hid not in self.hirdetesek:
            self.hirdetesek[hid] = {
                "url": f"{p.scheme}://{p.netloc}{p.path}",
                "cim": "",
                "pozicio": self.getpos(),
            }

    def handle_data(self, data):
        if self._aktualis:
            self._szoveg.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._aktualis:
            szoveg = " ".join(" ".join(self._szoveg).split())
            h = self.hirdetesek[self._aktualis]
            if len(szoveg) > len(h["cim"]):
                h["cim"] = szoveg
            self._aktualis = None


def letolt(url):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "hu-HU,hu;q=0.9",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode(r.headers.get_content_charset() or "utf-8", "replace")


def hirdetesek_kinyerese(html, alap_url):
    gy = LinkGyujto(alap_url)
    gy.feed(html)
    sorok = html.splitlines()
    eredmeny = {}
    for hid, h in gy.hirdetesek.items():
        # Ár keresése a link utáni kb. 40 sorban (heurisztika – ha nincs meg, nem baj)
        sor = h["pozicio"][0] - 1
        kornyezet = "\n".join(sorok[sor:sor + 40])
        ar = AR_MINTA.search(kornyezet)
        eredmeny[hid] = {
            "url": h["url"],
            "cim": h["cim"] or "Új hirdetés",
            "ar": (ar.group(1).replace(" ", " ").replace(" ", " ") + " Ft") if ar else "",
        }
    return eredmeny


def ertesites(cim, uzenet, link=None, prioritas=4, cimkek=("car",)):
    adat = {
        "topic": NTFY_TOPIC,
        "title": cim,
        "message": uzenet,
        "priority": prioritas,
        "tags": list(cimkek),
    }
    if link:
        adat["click"] = link
        adat["actions"] = [{"action": "view", "label": "Megnyitás", "url": link}]
    req = urllib.request.Request(
        NTFY_SERVER.rstrip("/") + "/",
        data=json.dumps(adat).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        naplo(f"HIBA: nem sikerült értesítést küldeni: {e}")


def allapot_betolt():
    try:
        with open(ALLAPOT_FAJL, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def allapot_ment(allapot):
    tmp = ALLAPOT_FAJL + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(allapot, f, ensure_ascii=False)
    os.replace(tmp, ALLAPOT_FAJL)


def egy_kor(allapot):
    for k in KERESESEK:
        nev, url = k["nev"], k["url"]
        # A link helyett annak "ujjlenyomatát" mentjük, hogy a nyilvános
        # állapotfájlból ne derüljön ki, mit keresel.
        kulcs = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        bejegyzes = allapot.setdefault(kulcs, {"latott": [], "hibak": 0})
        try:
            html = letolt(url)
            talalatok = hirdetesek_kinyerese(html, url)
        except Exception as e:
            talalatok, hiba = {}, str(e)
        else:
            hiba = "0 hirdetést találtam az oldalon (változott az oldal, vagy letiltott?)" if not talalatok else None

        if hiba:
            bejegyzes["hibak"] += 1
            naplo(f"[{nev}] hiba: {hiba}")
            if bejegyzes["hibak"] == 6:  # kb. fél óra folyamatos hiba után egyszer szól
                ertesites("Figyelő hiba", f"{nev}: {hiba}", url, prioritas=3, cimkek=("warning",))
            continue
        bejegyzes["hibak"] = 0

        latott = set(bejegyzes["latott"])
        elso_futas = not latott
        ujak = [hid for hid in talalatok if hid not in latott]

        if elso_futas:
            naplo(f"[{nev}] első futás: {len(talalatok)} meglévő hirdetés elmentve, ezekről nem jön értesítés.")
            ertesites("Figyelő elindult", f"{nev}: {len(talalatok)} meglévő hirdetés rögzítve. "
                      "Mostantól csak az újakról szólok.", url, prioritas=2, cimkek=("white_check_mark",))
        else:
            for hid in ujak:
                h = talalatok[hid]
                szoveg = h["cim"] + (f"\n{h['ar']}" if h["ar"] else "")
                naplo(f"[{nev}] ÚJ: {h['cim']} {h['ar']} {h['url']}")
                ertesites(f"Új hirdetés – {nev}", szoveg, h["url"])
            if not ujak:
                naplo(f"[{nev}] nincs új ({len(talalatok)} hirdetés az oldalon).")

        # A látott listát megtartjuk (max. 5000 db / keresés), így a visszatérő
        # vagy kiemelt hirdetések sem jönnek újra.
        bejegyzes["latott"] = (bejegyzes["latott"] + ujak)[-5000:]
        allapot_ment(allapot)
        time.sleep(random.uniform(2, 6))  # ne egyszerre kérjük le az összeset


def main():
    if "IRD-AT-EZT" in NTFY_TOPIC or not KERESESEK or any("IDE_JON_A_LINK" in k["url"] for k in KERESESEK):
        print("Hiányzik a beállítás: add meg az NTFY_TOPIC és KERESESEK értékét "
              "(GitHubon: Settings → Secrets and variables → Actions).")
        sys.exit(1)

    if "--test" in sys.argv or os.environ.get("CSAK_PROBA") == "true":
        ertesites("Próba", "Ha ezt látod, működik az értesítés. 🚗", "https://www.hasznaltauto.hu")
        naplo("Próba-értesítés elküldve.")
        return

    allapot = allapot_betolt()
    if "--once" in sys.argv:
        egy_kor(allapot)
        return

    naplo(f"Figyelő indul: {len(KERESESEK)} keresés, {IDOKOZ // 60} percenként.")
    while True:
        try:
            egy_kor(allapot)
        except Exception as e:
            naplo(f"Váratlan hiba: {e}")
        time.sleep(IDOKOZ + random.uniform(-20, 20))


if __name__ == "__main__":
    main()
