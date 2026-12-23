#!/usr/bin/env python3
"""
Шукає квитки на потяги Олександрія -> Львів на сайті booking.uz.gov.ua:
прямі, «далі за Львів» (Стрий, Перемишль...), від раніших станцій і з пересадками.

Встановлення (один раз):
    pip install playwright
    playwright install chromium

Запуск:
    python uz_tickets.py                 # 27 грудня, 2 людини, у Львові до кінця 28 грудня
    python uz_tickets.py --coupe-only    # лише варіанти, де всі разом (купе / відсік / сидіння поруч)
    python uz_tickets.py --no-coupe      # швидше: без перегляду схем вагонів
    python uz_tickets.py --watch 15      # повторювати кожні 15 хв, показувати нові варіанти
    python uz_tickets.py --show          # показати вікно браузера
    python uz_tickets.py --watch 10 --email   # ще й надсилати листи про нові варіанти

Для --email потрібні змінні середовища: SMTP_USER (адреса), SMTP_PASS (пароль
застосунку, не звичайний пароль), за бажання MAIL_TO, SMTP_HOST, SMTP_PORT.

Скрипт лише читає публічні сторінки пошуку. Він нічого не бронює і не купує.
"""
from __future__ import annotations

import argparse
import os
import re
import smtplib
import ssl
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from email.message import EmailMessage

from playwright.sync_api import Error as PWError
from playwright.sync_api import TimeoutError as PWTimeout
from playwright.sync_api import sync_playwright

BASE = os.environ.get("UZ_BASE", "https://booking.uz.gov.ua").rstrip("/")

# ---------------------------------------------------------------- станції ---
STATIONS = {
    "Олександрія": "2208380",
    "Львів": "2218000",
    "Київ": "2200001",
    "Знам'янка": "2208390",
    "Сміла (ім. Т. Шевченка)": "2208350",
    "Біла Церква": "2200180",
    "Одеса": "2208001",
    "Вінниця": "2200200",
    "Тернопіль": "2218300",
    "Шепетівка": "2200220",
    "Ковель": "2218020",
    "Дніпро": "2210700",
    "Кам'янське": "2210720",
    "П'ятихатки": "2210810",
    "Стрий": "2218090",
    "Трускавець": "2218240",
    "Івано-Франківськ": "2218200",
    "Мукачево": "2218070",
    "Ужгород": "uzhhorod",
    "Перемишль": "5100096",
}
START, FINISH = "Олександрія", "Львів"
KYIV, ZNAM, SMILA = "Київ", "Знам'янка", "Сміла (ім. Т. Шевченка)"

# Через які станції їхати. Пізніші відрізки скрипт перевіряє, лише якщо
# до станції пересадки взагалі є квитки.
ROUTES = [
    [START, FINISH],
    [START, KYIV, FINISH],
    [START, ZNAM, FINISH],
    [START, SMILA, FINISH],
    [START, "Біла Церква", FINISH],
    [START, "Вінниця", FINISH],
    [START, "Тернопіль", FINISH],
    [START, "Шепетівка", FINISH],
    [START, "Ковель", FINISH],
    [START, "Одеса", FINISH],
    [START, ZNAM, KYIV, FINISH],
    [START, SMILA, KYIV, FINISH],
    [START, ZNAM, SMILA, FINISH],
]
# Квиток далі за Львів, а вийти у Львові.
BEYOND = ["Стрий", "Трускавець", "Івано-Франківськ", "Мукачево", "Ужгород", "Перемишль"]
BEYOND_FROM = {START, KYIV, ZNAM, SMILA}
# Квиток від ранішої станції, а сісти в Олександрії.
EARLIER = ["П'ятихатки", "Кам'янське", "Дніпро"]
ABROAD = {"Перемишль"}

MONTHS = {m: i for i, m in enumerate(
    "січня лютого березня квітня травня червня липня серпня вересня жовтня листопада грудня".split(), 1)}

# ------------------------------------------------ читання сторінок (JS) ---
JS_READY = r"""() => {
  if (document.querySelector('.TripUnitInfo p')) return 'cards';
  const t = document.querySelector('main')?.innerText || '';
  if (/рейсів не знайшлося|немає квитків у продажу/i.test(t)) return 'empty';
  return false;
}"""

JS_SHOW_SOLD_OUT = r"""() => {
  const b = [...document.querySelectorAll('main button')]
    .find(x => /без вільних місць/i.test(x.textContent));
  if (!b || !b.className.includes('Button--secondary')) return false;
  b.click();
  return true;
}"""

JS_TRIPS = r"""() => [...document.querySelectorAll('.TripUnitInfo')].map(info => {
  const card = info.closest('li');
  const f = {};
  info.querySelectorAll('.sr-only').forEach(s => {
    const key = s.textContent.replace(':', '').trim();
    if (!(key in f)) f[key] = s.parentElement.textContent.replace(s.textContent, '').trim();
  });
  return {
    train: card.querySelector('h3')?.textContent.trim() || '',
    route: card.querySelector('.BadgeTrainRoute')?.textContent.trim() || '',
    fields: f,
    classes: [...card.querySelectorAll('.TripUnitWagon')].map(w => ({
      name: w.querySelector('p')?.textContent.trim() || '',
      seats: w.querySelector('.Typography--caption')?.textContent.trim() || '',
      price: w.querySelector('.Typography--h3')?.textContent.trim() || '',
    })),
  };
})"""

JS_CLICK_CLASS = r"""([train, dep, cls]) => {
  for (const info of document.querySelectorAll('.TripUnitInfo')) {
    const card = info.closest('li');
    if (card.querySelector('h3')?.textContent.trim() !== train) continue;
    if (!info.textContent.includes(dep)) continue;
    for (const w of card.querySelectorAll('.TripUnitWagon'))
      if (w.querySelector('p')?.textContent.trim() === cls) { w.click(); return true; }
  }
  return false;
}"""

JS_CLICK_TAB = r"""(cls) => {
  const b = [...document.querySelectorAll('.Tabs li button')]
    .find(x => (x.querySelector('h4')?.textContent || '').split(':')[0].trim() === cls);
  if (b) b.click();
  return !!b;
}"""

# Купе (відсіки) на схемі відділені елементами .WagonUnitDivider.
JS_WAGONS = r"""() => {
  const tab = document.querySelector('.Tabs__item.active h4')?.textContent.trim() || '';
  const wagons = [...document.querySelectorAll('.Wagon')].map(w => {
    const groups = []; let cur = null; let col = null;
    const flush = () => { if (cur && cur.length) groups.push(cur); cur = null; col = null; };
    w.querySelectorAll('.Wagon__row, .WagonUnitDivider, button').forEach(e => {
      if (e.matches('.Wagon__row, .WagonUnitDivider')) { flush(); return; }
      const seated = e.className.includes('WagonUnitSeat');
      const c = e.closest('.Wagon__column');
      if (seated && c !== col) flush();       // сидячий вагон: група = сидіння поруч
      col = c;
      const label = e.getAttribute('aria-label') || '';
      const num = (label.match(/^\s*(\d+)/) || e.textContent.match(/(\d+)/) || [])[1] || '?';
      (cur = cur || []).push({
        num, seated, free: !e.disabled,
        pos: /Верхнє/.test(label) ? 'верхнє' : /Нижнє/.test(label) ? 'нижнє' : '',
      });
    });
    flush();
    return { name: w.closest('li')?.querySelector('label')?.textContent.trim() || 'Вагон ?', groups };
  });
  return { tab, wagons };
}"""


# ------------------------------------------------------------------ дані ---
@dataclass
class SeatClass:
    name: str
    seats: int
    price: int


@dataclass
class Trip:
    train: str
    route: str
    dep: datetime
    arr: datetime
    classes: list[SeatClass]


@dataclass
class Offer:
    """Конкретний квиток, який треба купити."""
    cls: str
    seats: int
    price: int
    src: str
    dst: str
    day: date
    dep: datetime            # відправлення зі станції, вказаної у квитку
    together: list[str] | None = None   # None = не перевірено


@dataclass
class Leg:
    """Поїздка одним потягом: де сісти та де вийти."""
    train: str
    route: str
    a: str
    b: str
    dep: datetime
    arr: datetime
    offers: list[Offer] = field(default_factory=list)

    @property
    def best(self) -> Offer:
        return min(self.offers, key=lambda o: o.price)


@dataclass
class Journey:
    legs: list[Leg]

    @property
    def dep(self): return self.legs[0].dep
    @property
    def arr(self): return self.legs[-1].arr
    @property
    def price(self): return sum(l.best.price for l in self.legs)
    @property
    def key(self): return tuple((l.train, l.a, l.b, l.dep) for l in self.legs)
    @property
    def alerts(self):
        """Про що варто повідомити: сам варіант, а для потяга без пересадок ще й
        кожен новий вид квитка (наприклад, з'явився квиток просто до Львова)."""
        if len(self.legs) > 1:
            return {self.key}
        return {(self.key, o.cls, o.src, o.dst) for o in self.legs[0].offers}
    @property
    def all_together(self): return all(any(o.together for o in l.offers) for l in self.legs)


class Blocked(RuntimeError):
    """Сайт просить підтвердження, що це не робот."""


class SiteDown(RuntimeError):
    """Кілька сторінок поспіль не відкрилися."""


def number(text: str) -> int:
    """'2 925.08 ₴' -> 2925, '88 місць' -> 88."""
    m = re.search(r"\d[\d\s\u00a0\u202f]*", text)
    return int(re.sub(r"\D", "", m.group())) if m else 0


def parse_dt(day_text: str, time_text: str, ref: date) -> datetime:
    d, month = day_text.lower().split()[:2]
    h, m = map(int, time_text.split(":"))
    dt = datetime(ref.year, MONTHS[month], int(d), h, m)
    return dt.replace(year=ref.year + 1) if dt.date() < ref - timedelta(days=60) else dt


def plural_seats(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} місце"
    return f"{n} місця" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else f"{n} місць"


# ------------------------------------------------------------------ сайт ---
class Site:
    def __init__(self, page, opts):
        self.page, self.opts = page, opts
        self.reset()

    def reset(self):
        self.cache: dict[tuple, list[Trip]] = {}
        self.errors: list[str] = []
        self.failed_in_row = 0

    def log(self, msg):
        if not self.opts.quiet:
            print(f"  … {msg}", file=sys.stderr, flush=True)

    def _check_block(self):
        text = (self.page.title() + " " + self.page.inner_text("body")[:3000]).lower()
        if re.search(r"captcha|капча|just a moment|verify you are human|не робот|access denied|too many requests"
                     r"|перевірка безпеки|трохи зачекайте|що ви не бот", text):
            raise Blocked

    def _open(self, src, dst, day):
        url = f"{BASE}/search-trips/{STATIONS[src]}/{STATIONS[dst]}/list?startDate={day}"
        resp = self.page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        # Сторінка захисту сама не зникає, тож чекати на рейси немає сенсу.
        if resp and (resp.status in (403, 429) or resp.headers.get("cf-mitigated") == "challenge"):
            raise Blocked
        if resp and resp.status >= 500:
            raise PWError(f"сервер відповів помилкою {resp.status}")
        try:
            state = self.page.wait_for_function(JS_READY, timeout=60_000).json_value()
        except PWTimeout:
            self._check_block()
            raise
        if self.page.evaluate(JS_SHOW_SOLD_OUT):
            self.page.wait_for_timeout(700)
            state = self.page.evaluate(JS_READY) or state
        return state

    def search(self, src: str, dst: str, day: date) -> list[Trip]:
        """Усі прямі потяги src -> dst за день, разом із розпроданими."""
        key = (src, dst, day)
        if key in self.cache:
            return self.cache[key]
        self.log(f"{src} → {dst}, {day:%d.%m}")
        raw = None
        for attempt in (1, 2):
            time.sleep(self.opts.pause if attempt == 1 else max(15, self.opts.pause))
            try:
                raw = self.page.evaluate(JS_TRIPS) if self._open(src, dst, day) else []
                self.failed_in_row = 0
                break
            except PWError as e:
                if attempt == 2:
                    self.errors.append(f"{src} → {dst}, {day:%d.%m}: {str(e).splitlines()[0]}")
                    self.failed_in_row += 1
                    if self.failed_in_row >= 3:
                        raise SiteDown(str(e).splitlines()[0]) from None
        trips = []
        for r in raw or []:
            f = r["fields"]
            try:
                dep = parse_dt(f["Дата відправлення"], f["Час відправлення"], day)
                arr = parse_dt(f["Дата прибуття"], f["Час прибуття"], day)
            except (KeyError, ValueError):
                self.errors.append(f"{src} → {dst}, {day:%d.%m}: не вдалося прочитати потяг {r['train']}")
                continue
            if dep.date() == day:
                trips.append(Trip(r["train"], r["route"], dep, arr, [
                    SeatClass(c["name"], number(c["seats"]), number(c["price"])) for c in r["classes"]]))
        self.cache[key] = trips
        return trips

    def together(self, src, dst, day, train, dep, classes) -> dict[str, list[str] | None]:
        """Для кожного класу: де на схемі є стільки вільних місць разом, скільки треба."""
        found: dict[str, list[str] | None] = {c: None for c in classes}
        self.log(f"схема місць {train}, {src} → {dst}: {', '.join(classes)}")
        time.sleep(self.opts.pause)
        try:
            self._open(src, dst, day)
            if not self.page.evaluate(JS_CLICK_CLASS, [train, f"{dep:%H:%M}", classes[0]]):
                raise PWError("потяг або клас уже зник із видачі")
            for i, cls in enumerate(classes):
                if i:
                    self.page.wait_for_timeout(500)
                    if not self.page.evaluate(JS_CLICK_TAB, cls):
                        continue
                found[cls] = self._read_wagons(cls)
        except PWTimeout:
            self._check_block()
            self.errors.append(f"схема місць {train} {src} → {dst}: сторінка не відкрилася")
        except PWError as e:
            self.errors.append(f"схема місць {train} {src} → {dst}: {str(e).splitlines()[0]}")
        return found

    def _read_wagons(self, cls) -> list[str] | None:
        self.page.wait_for_selector(".Wagon button", timeout=30_000)
        for _ in range(20):
            data = self.page.evaluate(JS_WAGONS)
            name, _, total = data["tab"].partition(":")
            free = sum(s["free"] for w in data["wagons"] for g in w["groups"] for s in g)
            # Кількість на вкладці має збігтися зі схемою, інакше вона ще вантажиться.
            if name.strip() == cls and free == number(total):
                return self._groups(data["wagons"])
            self.page.wait_for_timeout(500)
        self.errors.append(f"схема місць ({cls}): кількість на схемі не збіглася з указаною")
        return None

    def _groups(self, wagons) -> list[str]:
        need, res = self.opts.people, []
        for w in wagons:
            for g in w["groups"]:
                if g[0]["seated"]:
                    runs, run = [], []
                    for s in g:
                        run = run + [s] if s["free"] else []
                        if len(run) == need:
                            runs.append(run)
                            run = []
                else:
                    free = [s for s in g if s["free"]]
                    runs = [free] if len(free) >= need else []
                for r in runs:
                    lower = sum(s["pos"] == "нижнє" for s in r)
                    seats = ", ".join(s["num"] + (f" {s['pos'][:4]}." if s["pos"] else "") for s in r)
                    res.append((-lower, f"{w['name'].lower()}: {seats}"))
        return [text for _, text in sorted(res, key=lambda x: x[0])]


# ----------------------------------------------------------------- пошук ---
class Finder:
    def __init__(self, site: Site, opts):
        self.site, self.opts = site, opts
        self.late: dict[str, datetime] = {}
        self._legs: dict[tuple, list[Leg]] = {}

    def _ok(self, c: SeatClass) -> bool:
        n = c.name.lower()
        return (c.seats >= self.opts.people
                and (self.opts.women or "жіноч" not in n)
                and (self.opts.child or "дитяч" not in n))

    def legs(self, a: str, b: str, day: date) -> list[Leg]:
        key = (a, b, day)
        if key not in self._legs:
            self._legs[key] = self._find_legs(a, b, day)
        return self._legs[key]

    def _find_legs(self, a, b, day) -> list[Leg]:
        base = self.site.search(a, b, day)
        legs = {t.train: Leg(t.train, t.route, a, b, t.dep, t.arr) for t in base}

        def add(train, trip: Trip, src, dst):
            leg = legs[train]
            for c in filter(self._ok, trip.classes):
                same = next((o for o in leg.offers if o.cls == c.name), None)
                if same and same.price <= c.price:
                    continue
                if same:
                    leg.offers.remove(same)
                leg.offers.append(Offer(c.name, c.seats, c.price, src, dst, day, trip.dep))

        for t in base:
            add(t.train, t, a, b)
        if b == FINISH and base:
            if a in BEYOND_FROM:
                for dst in BEYOND:
                    for t in self.site.search(a, dst, day):
                        if t.train in legs and t.dep == legs[t.train].dep:
                            add(t.train, t, a, dst)
            if a == START:
                pairs = [(s, FINISH) for s in EARLIER] + [(EARLIER[-1], d) for d in BEYOND]
                for src, dst in pairs:
                    for t in self.site.search(src, dst, day):
                        leg = legs.get(t.train)
                        if leg and timedelta(0) < leg.dep - t.dep < timedelta(hours=12):
                            add(t.train, t, src, dst)
        return [l for l in legs.values() if l.offers]

    def journeys(self) -> list[Journey]:
        found: dict[tuple, Journey] = {}
        for route in ROUTES:
            for legs in self._extend(route, 0, []):
                j = Journey(legs)
                if j.dep <= datetime.now():
                    continue            # цей потяг уже поїхав
                if j.arr <= self.opts.deadline:
                    found[j.key] = j
                else:
                    via = " → ".join(route)
                    self.late[via] = min(j.arr, self.late.get(via, j.arr))
        return self._prune(list(found.values()))

    def _extend(self, route, i, done):
        if i == len(route) - 1:
            yield done
            return
        if not done:
            days = [self.opts.date]
        else:
            first, last = done[-1].arr.date(), self.opts.deadline.date()
            days = [first + timedelta(d) for d in range((last - first).days + 1)]
        for day in days:
            for leg in self.legs(route[i], route[i + 1], day):
                if done:
                    wait = leg.dep - done[-1].arr
                    same_train = leg.train == done[-1].train and timedelta(0) <= wait <= timedelta(hours=1)
                    if not same_train and not (timedelta(minutes=self.opts.min_transfer) <= wait
                                               <= timedelta(hours=self.opts.max_transfer)):
                        continue
                yield from self._extend(route, i + 1, done + [leg])

    @staticmethod
    def _prune(js: list[Journey]) -> list[Journey]:
        """Прибирає складні маршрути (3 квитки або той самий потяг двома
        квитками), якщо є простіший не гірший і за часом, і за ціною."""
        def is_complex(j):
            return len(j.legs) > 2 or any(x.train == y.train for x, y in zip(j.legs, j.legs[1:]))

        def beats(k, j):
            better = (k.dep >= j.dep, k.arr <= j.arr, k.price <= j.price, len(k.legs) <= len(j.legs))
            strict = (k.dep, -k.arr.timestamp(), -k.price, -len(k.legs)) != \
                     (j.dep, -j.arr.timestamp(), -j.price, -len(j.legs))
            return all(better) and strict
        return [j for j in js if not (is_complex(j) and any(beats(k, j) for k in js))]

    def check_together(self, js: list[Journey]):
        groups: dict[tuple, list[Offer]] = {}
        for o in {id(o): (l, o) for j in js for l in j.legs for o in l.offers}.values():
            leg, offer = o
            groups.setdefault((offer.src, offer.dst, offer.day, leg.train, offer.dep), []).append(offer)
        for (src, dst, day, train, dep), offers in groups.items():
            res = self.site.together(src, dst, day, train, dep, [o.cls for o in offers])
            for o in offers:
                o.together = res[o.cls]


# ---------------------------------------------------------------- вивід ---
def describe(j: Journey, n: int, opts, links=False) -> str:
    changes = len(j.legs) - 1
    head = "без пересадок" if not changes else f"пересадок: {changes}"
    out = [f"✅ {n}. ТАК, Є КВИТКИ НА {opts.people} — {head}, від {j.price * opts.people} ₴ за всіх",
           f"   {START} {j.dep:%d.%m %H:%M}  →  {FINISH} {j.arr:%d.%m %H:%M}"]
    for i, leg in enumerate(j.legs):
        if i:
            prev = j.legs[i - 1]
            mins = int((leg.dep - prev.arr).total_seconds() // 60)
            what = "той самий потяг, інше місце" if prev.train == leg.train else "пересадка"
            risk = "  ⚠️ мало часу" if prev.train != leg.train and mins < 45 else ""
            out.append(f"      ↳ {leg.a}: {what}, {mins // 60} год {mins % 60:02d} хв{risk}")
        out.append(f"   • {leg.train} ({leg.route})")
        out.append(f"     {leg.a} {leg.dep:%d.%m %H:%M} → {leg.b} {leg.arr:%d.%m %H:%M}")
        for o in sorted(leg.offers, key=lambda o: o.price):
            note = []
            if o.src != leg.a:
                note.append(f"сідати на ст. {leg.a}")
            if o.dst != leg.b:
                note.append(f"виходити на ст. {leg.b}")
            if o.dst in ABROAD:
                note.append("⚠️ міжнародний рейс, можуть вимагати закордонний паспорт")
            out.append(f"     – {o.cls}: {plural_seats(o.seats)}, {o.price} ₴ | квиток {o.src} → {o.dst}"
                       + (f" ({'; '.join(note)})" if note else ""))
            if links:
                out.append(f"       {BASE}/search-trips/{STATIONS[o.src]}/{STATIONS[o.dst]}/list?startDate={o.day}")
            word = "поруч" if "клас" in o.cls.lower() else \
                   "в одному відсіку" if "плацкарт" in o.cls.lower() else "в одному купе"
            if o.together:
                more = f"  (ще {len(o.together) - 3})" if len(o.together) > 3 else ""
                out.append(f"       👥 {word}: " + " | ".join(o.together[:3]) + more)
            elif o.together is not None:
                out.append(f"       ✖ {word} місць на {opts.people} немає")
            elif opts.coupe:
                out.append("       ? схему місць прочитати не вдалося")
    return "\n".join(out)


def run_once(site: Site, opts) -> list[Journey]:
    site.reset()
    finder = Finder(site, opts)
    js = finder.journeys()
    if opts.coupe and js:
        finder.check_together(js)
    if opts.coupe_only:
        js = [j for j in js if j.all_together]
    js.sort(key=lambda j: (j.price, j.arr) if opts.sort == "price" else (j.arr, j.price))
    opts.late = finder.late
    return js


def summary(js, fresh, opts, later) -> str:
    out = [f"КОРОТКО (найнижча ціна за {opts.people}"
           + ("; 👥 = хоча б в одному класі є місця разом)" if opts.coupe else ")")]
    for n, j in enumerate(js, 1):
        out.append(f"{n:>3}. {j.dep:%d.%m %H:%M} → {j.arr:%d.%m %H:%M}  {j.price * opts.people:>6} ₴  "
                   + " + ".join(l.train for l in j.legs)
                   + ("  👥 разом" if opts.coupe and j.all_together else "")
                   + ("  🆕" if later and j in fresh else ""))
    return "\n".join(out)


def footer(js, site, opts) -> str:
    out, done = [], {j.legs[-1].a for j in js}
    for via, arr in opts.late.items():
        if via.split(" → ")[-2] not in done:
            out.append(f"⏰ {via}: квитки є, але найраніше прибуття {arr:%d.%m %H:%M}, запізно.")
    if site.errors:
        out.append(f"\n⚠️ Не вдалося перевірити ({len(site.errors)}), тож список може бути неповним:")
        out += [f"   - {e}" for e in site.errors]
    return "\n".join(out)


def report(js, fresh, site, opts, later):
    print(f"\n{'=' * 72}\n{START} → {FINISH}, виїзд {opts.date:%d.%m.%Y}, прибуття до "
          f"{opts.deadline:%d.%m %H:%M}, людей: {opts.people}\n"
          f"Перевірено: {datetime.now():%d.%m.%Y %H:%M}\n{'=' * 72}")
    if later:
        print(f"Усього варіантів: {len(js)}, нових: {len(fresh)}")
    for n, j in enumerate(js, 1):
        if j in fresh:
            print("\n" + describe(j, n, opts))
    print(f"\n{'-' * 72}\n" + summary(js, fresh, opts, later) if js else "\n❌ Варіантів не знайдено.")
    print(footer(js, site, opts), flush=True)


# ---------------------------------------------------------------- пошта ---
class Mailer:
    def __init__(self):
        env = os.environ
        self.user, self.password = env.get("SMTP_USER", "").strip(), env.get("SMTP_PASS", "").replace(" ", "").strip()
        self.to = env.get("MAIL_TO", "").strip() or self.user
        self.host = env.get("SMTP_HOST", "").strip() or "smtp.gmail.com"
        self.port = int(env.get("SMTP_PORT", "").strip() or 465)
        if not (self.user and self.password):
            sys.exit("Для --email задайте SMTP_USER і SMTP_PASS (пароль застосунку).")

    def _connect(self):
        ctx = ssl.create_default_context()
        if self.port == 465:
            smtp = smtplib.SMTP_SSL(self.host, self.port, timeout=30, context=ctx)
        else:
            smtp = smtplib.SMTP(self.host, self.port, timeout=30)
            smtp.starttls(context=ctx)
        smtp.login(self.user, self.password)
        return smtp

    def check(self):
        """Перевіряє пошту ще до пошуку, щоб помилка не випливла пізніше."""
        try:
            self._connect().quit()
        except smtplib.SMTPAuthenticationError:
            sys.exit("Пошта не прийняла логін. Перевірте SMTP_USER і SMTP_PASS (потрібен пароль застосунку).")
        except (OSError, smtplib.SMTPException) as e:
            sys.exit(f"Не вдалося під'єднатися до пошти {self.host}:{self.port}: {type(e).__name__}")

    def send(self, subject, body) -> bool:
        msg = EmailMessage()
        msg["Subject"], msg["From"], msg["To"] = subject, self.user, self.to
        msg.set_content(body)
        try:
            with self._connect() as smtp:
                smtp.send_message(msg)
            print("📧 Лист надіслано.", flush=True)
            return True
        except (OSError, smtplib.SMTPException) as e:
            print(f"⚠️ Лист не надіслано: {type(e).__name__}. Спробую після наступної перевірки.", file=sys.stderr)
            return False


def letter(js, fresh, site, opts, later) -> tuple[str, str]:
    direct = any(len(j.legs) == 1 and any(o.dst == FINISH for o in j.legs[0].offers) for j in fresh)
    if direct:
        subject = f"🚆 Є ПРЯМИЙ квиток {START} → {FINISH} на {opts.date:%d.%m}"
    elif later:
        subject = f"🚆 Нові варіанти до Львова: {len(fresh)}, від {min(j.price for j in fresh) * opts.people} ₴"
    else:
        subject = f"🚆 Квитки до Львова зараз: {len(js)}, від {min(j.price for j in js) * opts.people} ₴"
    details = "\n\n".join(describe(j, n, opts, links=True) for n, j in enumerate(js, 1) if j in fresh)
    body = (f"Перевірено {datetime.now():%d.%m.%Y %H:%M}. Людей: {opts.people}. Місця швидко розкуповують, "
            f"перед оплатою перевірте всі відрізки.\n\n{summary(js, fresh, opts, later)}\n\n"
            f"{'НОВЕ' if later else 'ДОКЛАДНО'}\n\n{details}\n\n{footer(js, site, opts)}")
    return subject, body


def parse_args():
    p = argparse.ArgumentParser(description="Квитки Олександрія → Львів на booking.uz.gov.ua")
    p.add_argument("--date", type=date.fromisoformat, default=date(2026, 12, 27), help="день виїзду, РРРР-ММ-ДД")
    p.add_argument("--arrive-by", type=date.fromisoformat, help="останній день прибуття (типово наступний після виїзду)")
    p.add_argument("--people", type=int, default=2, choices=range(1, 5), help="скільки людей (1–4)")
    p.add_argument("--min-transfer", type=int, default=20, help="мінімум хвилин на пересадку")
    p.add_argument("--max-transfer", type=int, default=18, help="максимум годин на пересадку")
    p.add_argument("--sort", choices=["price", "time"], default="price", help="порядок: ціна або час прибуття")
    p.add_argument("--no-coupe", dest="coupe", action="store_false", help="не перевіряти місця в одному купе")
    p.add_argument("--coupe-only", action="store_true", help="лише варіанти, де всі разом на кожному відрізку")
    p.add_argument("--women", action="store_true", help="враховувати жіночі купе")
    p.add_argument("--child", action="store_true", help="враховувати дитячі купе")
    p.add_argument("--watch", type=int, metavar="ХВ", help="повторювати кожні ХВ хвилин (мінімум 5)")
    p.add_argument("--max-hours", type=float, help="з --watch: завершити роботу через стільки годин")
    p.add_argument("--email", action="store_true", help="надсилати листи про нові варіанти")
    p.add_argument("--show", action="store_true", help="показувати вікно браузера")
    p.add_argument("--pause", type=float, default=1.5, help="пауза між сторінками, секунд")
    p.add_argument("--quiet", action="store_true", help="не показувати хід роботи")
    o = p.parse_args()
    if o.coupe_only and not o.coupe:
        p.error("--coupe-only і --no-coupe не поєднуються")
    last = o.arrive_by or o.date + timedelta(days=1)
    if last < o.date:
        p.error("--arrive-by раніше за день виїзду")
    o.deadline = datetime(last.year, last.month, last.day, 23, 59)
    if o.watch:
        o.watch = max(5, o.watch)
    return o


def watch_loop(site, opts, mailer) -> int:
    begin, downs, first = time.monotonic(), 0, True
    seen: dict = {}       # про що вже повідомили -> коли востаннє бачили
    while True:
        started = time.monotonic()
        try:
            js, downs = run_once(site, opts), 0
        except SiteDown as e:
            downs += 1
            print(f"\n⛔ {datetime.now():%H:%M}: сайт не відповідає, перевірку перервано. {e}", file=sys.stderr)
            if not opts.watch or downs >= 3:
                return 2
        else:
            now = datetime.now()
            # Варіант, який зник менш як на годину, новим не вважаємо, щоб не засипати листами.
            keep = timedelta(minutes=max(60, 3 * (opts.watch or 0)))
            known = {k for k, t in seen.items() if now - t < keep}
            fresh = [j for j in js if j.alerts - known]
            report(js, fresh, site, opts, later=not first)
            sent = True
            if fresh and mailer:
                sent = mailer.send(*letter(js, fresh, site, opts, later=not first))
            if not opts.watch:
                return 0 if js else (2 if site.errors else 1)
            if fresh and not first:
                print("\a", end="")        # звуковий сигнал
            for j in js:
                if sent or j not in fresh:
                    seen.update(dict.fromkeys(j.alerts, now))
            first = first and not sent
        if date.today() > opts.date:
            print("День виїзду минув, роботу завершено.")
            return 0
        wait = max(60, opts.watch * 60 - (time.monotonic() - started))
        if opts.max_hours and time.monotonic() - begin + wait > opts.max_hours * 3600:
            print("Час роботи вичерпано, завершую.")
            return 0
        print(f"\nНаступна перевірка через {round(wait / 60)} хв. Зупинити: Ctrl+C", flush=True)
        time.sleep(wait)


def main() -> int:
    for stream in (sys.stdout, sys.stderr):     # щоб Windows не спіткнувся об емодзі
        stream.reconfigure(encoding="utf-8", errors="replace")
    opts = parse_args()
    mailer = Mailer() if opts.email else None
    if mailer:
        mailer.check()
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not opts.show)
        page = browser.new_context(locale="uk-UA", timezone_id="Europe/Kyiv",
                                   viewport={"width": 1500, "height": 900}).new_page()
        try:
            return watch_loop(Site(page, opts), opts, mailer)
        except Blocked:
            print("\n⛔ Сайт просить підтвердити, що ви не робот, або обмежив доступ. Скрипт зупинено.\n"
                  "   Відкрийте booking.uz.gov.ua у звичайному браузері та спробуйте пізніше.", file=sys.stderr)
            if mailer:
                mailer.send("⛔ Стеження за квитками зупинено",
                            f"{datetime.now():%d.%m.%Y %H:%M}: сайт УЗ увімкнув перевірку «я не робот» і не пускає скрипт.\n"
                            f"Нових листів про квитки не буде. Перевіряйте вручну: {BASE}")
            return 2
        except KeyboardInterrupt:
            return 0
        finally:
            try:
                browser.close()
            except Exception:       # після Ctrl+C браузер може бути вже закритий
                pass


if __name__ == "__main__":
    sys.exit(main())
