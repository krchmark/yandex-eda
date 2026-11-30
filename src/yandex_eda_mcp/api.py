"""Client for Yandex Eda (eda.yandex.kz) unofficial web JSON API.

Endpoints come from the site's JS bundles (verified Nov 2026, Astana) and can change at any time.
Polite by design: requests are serialized, one per ~1.2 s.
The browser cookie (~/.config/eda/cookie) is read only when needed and never returned or logged.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from mcp.server.mcpserver.exceptions import ToolError

HOST = os.environ.get("YANDEX_EDA_HOST", "https://eda.yandex.kz").rstrip("/")
# the cookie is sent to HOST, so never allow anything but Yandex Eda itself
if HOST not in ("https://eda.yandex.kz", "https://eda.yandex.ru"):
    raise SystemExit(f"YANDEX_EDA_HOST must be https://eda.yandex.kz or https://eda.yandex.ru, got {HOST!r}")
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
COOKIE_FILE = Path(os.environ.get("YANDEX_EDA_COOKIE_FILE", Path.home() / ".config" / "eda" / "cookie")).expanduser()
DELAY = float(os.environ.get("YANDEX_EDA_DELAY", "1.2"))
SORTS = ["default", "high_rating", "fast_delivery"]
CACHE_TTL = 300  # seconds
CUTOFF_MIN = 30  # Yandex stops accepting orders ~30 min before closing ("Ресторан недоступен")


class EdaError(ToolError):
    """Error with a user-facing message (never contains the cookie); shown to the model as a tool error."""


# ---------------- HTTP ----------------

class Http:
    def __init__(self, delay: float = DELAY):
        self.delay = delay
        self._last = 0.0
        self._lock = threading.Lock()
        self.device_id = uuid.uuid4().hex
        self._cache: dict[str, tuple[float, Any]] = {}

    def request(self, method: str, path: str, body: Any = None, params: dict | None = None,
                headers: dict | None = None, cache: bool = False, retries: int = 3) -> Any:
        url = HOST + path + ("?" + urllib.parse.urlencode(params) if params else "")
        key = f"{method} {url} {json.dumps(body, sort_keys=True) if body is not None else ''}"
        if cache and key in self._cache and time.time() - self._cache[key][0] < CACHE_TTL:
            return self._cache[key][1]
        h = {"User-Agent": UA, "X-Device-Id": self.device_id, "X-Platform": "desktop_web",
             "Accept": "application/json"}
        h.update(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        for attempt in range(retries):
            with self._lock:
                wait = self.delay - (time.time() - self._last)
                if wait > 0:
                    time.sleep(wait)
                self._last = time.time()
                try:
                    req = urllib.request.Request(url, data, h, method=method)
                    with urllib.request.urlopen(req, timeout=30) as r:
                        raw = r.read()
                    out = json.loads(raw) if raw else {}
                    if cache:
                        self._cache[key] = (time.time(), out)
                    return out
                except urllib.error.HTTPError as e:
                    if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                        err = e
                    else:
                        # status + short server message only; request headers hold the cookie
                        msg = e.read()[:300].decode(errors="replace")
                        if e.code in (401, 403):
                            raise EdaError(f"HTTP {e.code}: кука устарела или нет входа — скопируйте куку заново "
                                           f"({COOKIE_FILE})") from None
                        if e.code == 404:
                            raise EdaError(f"не найдено (404) на {path}: {msg[:150]}. Проверь slug: place_slug и "
                                           "brand_slug — разные, бери их из find_dish/nearby") from None
                        if '"code":48' in msg.replace(" ", "") or "недоступен" in msg:
                            raise EdaError("ресторан сейчас не принимает заказы: обычно так бывает за ~30 мин до "
                                           "закрытия или на перерыве. Выбери другое место") from None
                        raise EdaError(f"HTTP {e.code} на {path}: {msg}") from None
                except (urllib.error.URLError, OSError) as e:
                    if attempt == retries - 1:
                        raise EdaError(f"сеть: {e}") from None
                    err = e
            time.sleep(5 * (attempt + 1))
        raise EdaError(f"не удалось: {err}")


HTTP = Http()


# ---------------- cookie / location ----------------

def load_cookie() -> str:
    if not COOKIE_FILE.exists():
        raise EdaError(f"нет файла с кукой {COOKIE_FILE}. Нужен для корзины, истории и адреса по умолчанию — "
                       "см. README «Кука». Для поиска можно передать lat/lon.")
    s = COOKIE_FILE.read_text().strip()
    if s.lower().startswith("cookie:"):
        s = s[7:].strip()
    return s


def cookie_app(cookie: str | None = None) -> dict:
    """`eda_web` cookie → {"lat","lon","xDeviceId",...}: the address currently chosen on the site."""
    cookie = cookie or load_cookie()
    parts = {p.split("=", 1)[0].strip(): p.split("=", 1)[1] for p in cookie.split(";") if "=" in p}
    if "eda_web" not in parts:
        raise EdaError("в куке нет eda_web — откройте сайт, выберите адрес доставки и скопируйте куку заново")
    return json.loads(urllib.parse.unquote(parts["eda_web"]))["app"]


# Address chosen for this session with set_address (e.g. "I'm visiting friends"); lives only in memory.
SESSION: dict = {"loc": None}


def resolve_location(lat: float | None, lon: float | None) -> tuple[float, float]:
    if lat is not None and lon is not None:
        return float(lat), float(lon)
    if SESSION["loc"]:
        return SESSION["loc"]["lat"], SESSION["loc"]["lon"]
    app = cookie_app()
    return float(app["lat"]), float(app["lon"])


def _bias_point() -> list | None:
    """[lon, lat] to bias address search to the right city: session address, else cookie address, else none."""
    if SESSION["loc"]:
        return [SESSION["loc"]["lon"], SESSION["loc"]["lat"]]
    try:
        app = cookie_app()
        return [float(app["lon"]), float(app["lat"])]
    except EdaError:
        return None


def geosuggest(query: str, limit: int = 6) -> list[dict]:
    """Address/place search the site itself uses (works without cookie): «Кабанбай батыра 53», «Хан Шатыр»."""
    state: dict = {"current_mode": "eats"}
    if (b := _bias_point()):
        state["location"] = b
    r = HTTP.request("POST", "/eats/v1/persuggest/v1/suggest",
                     {"action": "user_input", "type": "a", "part": query, "state": state})
    out = []
    for x in (r.get("results") or [])[:limit]:
        pos = x.get("position") or []
        if len(pos) == 2:
            out.append({"title": (x.get("title") or {}).get("text"), "subtitle": (x.get("subtitle") or {}).get("text"),
                        "lat": pos[1], "lon": pos[0], "_log": x.get("log")})
    return out


def _finalize(c: dict) -> dict:
    """Snap a suggestion to the exact building, like the site does after a click."""
    if not c.get("_log"):
        return c
    try:
        f = HTTP.request("POST", "/eats/v1/persuggest/v1/finalsuggest",
                         {"action": "finalize", "type": "a", "prev_log": c["_log"], "position": [c["lon"], c["lat"]],
                          "state": {"current_mode": "eats"}})
        k = (f.get("results") or [{}])[0]
        if k.get("position"):
            return {**c, "full": k.get("text"), "lat": k["position"][1], "lon": k["position"][0]}
    except EdaError:
        pass
    return c


def saved_addresses() -> list[dict]:
    hdr = {"Cookie": load_cookie(), "Origin": HOST, "Referer": f"{HOST}/ru-kz/"}
    d = HTTP.request("GET", "/api/v3/user/addresses", headers=hdr, cache=True)
    out = []
    for a in d if isinstance(d, list) else []:
        loc = a.get("location") or {}
        if loc.get("latitude") is not None:
            out.append({"title": a.get("title") or a.get("short_text"), "full": a.get("full_text"),
                        "lat": float(loc["latitude"]), "lon": float(loc["longitude"])})
    return out


def set_address(query: str | None, pick: int | None = None) -> dict:
    """Session delivery address by free text / place name / saved address. None → back to the cookie address."""
    if not query:
        SESSION["loc"] = None
        try:
            cookie_app()
            return {"address": "адрес из куки (выбранный на сайте)", "session_address": None}
        except EdaError as e:
            return {"address": None, "note": str(e)}
    q = query.strip().lower()
    try:
        saved = [a for a in saved_addresses() if q in (a["full"] or "").lower() or q in (a["title"] or "").lower()]
    except EdaError:
        saved = []
    if len(saved) == 1 and pick is None:
        a = saved[0]
        SESSION["loc"] = {"lat": a["lat"], "lon": a["lon"], "label": a["full"] or a["title"], "source": "saved"}
        return {"address": SESSION["loc"]["label"], "source": "сохранённый адрес", **_cart_note()}
    cands = geosuggest(query)
    if not cands:
        raise EdaError(f"адрес не найден: {query!r}. Уточните улицу и дом или название места")
    if pick is None and len(cands) > 1 and not _clear_winner(query, cands):
        return {"address": None, "ambiguous": True,
                "candidates": [{"pick": i, "title": c["title"], "subtitle": c["subtitle"]} for i, c in enumerate(cands)],
                "note": "уточни у человека и вызови set_address(query, pick=N)"}
    c = _finalize(cands[pick or 0])
    SESSION["loc"] = {"lat": c["lat"], "lon": c["lon"], "label": c.get("full") or f"{c['title']}, {c['subtitle']}",
                      "source": "search"}
    return {"address": SESSION["loc"]["label"], "source": "поиск адреса", **_cart_note()}


def _clear_winner(query: str, cands: list[dict]) -> bool:
    """First suggestion is good enough when its title contains every word/number the user typed."""
    words = [w for w in re.findall(r"\w+", query.lower()) if len(w) > 1 or w.isdigit()]
    title = (cands[0]["title"] or "").lower().replace("ё", "е")
    for w in words:
        w = w.replace("ё", "е")
        if w.isdigit():
            if not re.search(rf"(?<![\w/]){w}(?![\w/])", title):  # "55" must not silently become "55В" or "55/1"
                return False
        elif w not in title:
            return False
    return True


def _cart_note() -> dict:
    return {"cart_note": "поиск, меню, доставка и время теперь считаются для этого адреса. Корзина соберётся с "
                         "ценами и доставкой сюда, но при оплате в приложении выберите/добавьте этот же адрес"}


def current_address() -> dict:
    if SESSION["loc"]:
        return {"address": SESSION["loc"]["label"], "source": SESSION["loc"]["source"]}
    return {"address": "адрес из куки (выбранный на сайте)", "source": "cookie"}


# ---------------- raw endpoints ----------------

def layout(lat, lon, sort=None, quickfilter=None):
    body: dict = {"location": {"latitude": lat, "longitude": lon}}
    if sort:
        body["sort"] = sort
    if quickfilter:
        body["filters_v2"] = {"filters": [{"type": "quickfilter", "slug": quickfilter}]}
    return HTTP.request("POST", "/eats/v1/layout-constructor/v1/layout", body, cache=True)


def search_page(text, lat, lon, context=None):
    body: dict = {"text": text, "location": {"latitude": lat, "longitude": lon}}
    if context:
        body["pagination"] = {"context": context}
    return HTTP.request("POST", "/eats/v1/full-text-search/v1/search", body, cache=True)


def menu_raw(place_slug, lat, lon):
    return HTTP.request("GET", f"/api/v2/menu/retrieve/{place_slug}",
                        params={"latitude": lat, "longitude": lon}, cache=True)


def place_raw(brand_slug, lat, lon):
    return HTTP.request("GET", "/eats/v1/eats-catalog/v2/brand/place",
                        params={"brand_slug": brand_slug, "latitude": lat, "longitude": lon}, cache=True)


def feedbacks_raw(place_slug):
    return HTTP.request("GET", "/eats/v1/restaurant-advisor/v1/feedback/feedbacks",
                        params={"slug": place_slug}, cache=True)


# ---------------- parsing ----------------

def rx(pattern: str | None, what: str = "pattern"):
    """Compile a user/model-supplied regex, case-insensitive; a bad one becomes a readable tool error."""
    if not pattern:
        return None
    try:
        return re.compile(pattern, re.I)
    except re.error as e:
        raise EdaError(f"{what}: неправильная регулярка {pattern!r} ({e}). Пример: «шашл|люля|кебаб»") from None

def num(s) -> float:
    try:
        return float(re.sub(r"[^\d.]", "", str(s).replace(",", ".")))
    except ValueError:
        return 0.0


def eta_range(eta: str | None):
    nums = [int(x) for x in re.findall(r"\d+", eta or "")]
    return (nums[0], nums[-1]) if nums else (None, None)


def grams(weight: str | None) -> float | None:
    """'350 г' → 350, '1,2 кг' → 1200, '500 мл' → 500; None if unknown."""
    if not weight:
        return None
    m = re.search(r"([\d.,]+)\s*(кг|г|мл|л)\b", weight)
    if not m:
        return None
    v = num(m.group(1))
    return v * 1000 if m.group(2) in ("кг", "л") else v


def per100(price, weight) -> int | None:
    g = grams(weight)
    p = num(price)
    return round(p / g * 100) if g and p else None


def _extract_places(lay) -> Iterator[dict]:
    for block in lay.get("data", {}).get("places_v2_lists", []):
        closed = "CLOSED" in block.get("template_name", "")
        for p in block["payload"]["places"]:
            eta = None
            for m in p.get("left_meta", []):
                if m.get("payload", {}).get("semantic_type") == "eta":
                    eta = m["payload"]["text"]["value"]
            rating = (p.get("features", {}).get("rating") or {}).get("text", {}).get("value")
            lo, hi = eta_range(eta)
            yield {"place_slug": p["slug"], "name": p["name"]["value"],
                   "brand_slug": p.get("brand", {}).get("slug"),
                   "business": p.get("brand", {}).get("business"),
                   "rating": rating, "open": not closed, "eta": eta, "eta_max": hi}


def _quickfilters(lay):
    for f in lay.get("data", {}).get("filters_v3s", []):
        return [x.split(":", 1)[1] for x in f["payload"]["list"] if x.startswith("quickfilter:")]
    return []


def catalog(lat, lon, full=True) -> list[dict]:
    """Places the catalog shows for this address. The catalog caps at 300 per request, so full=True
    unions all sorts and quickfilters (~20 requests, ~30 s, cached 5 min)."""
    first = layout(lat, lon)
    lays = [first]
    if full:
        lays += [layout(lat, lon, sort=s) for s in SORTS[1:]]
        lays += [layout(lat, lon, quickfilter=q) for q in _quickfilters(first)]
    here: dict[str, dict] = {}
    for lay in lays:
        for p in _extract_places(lay):
            here.setdefault(p["place_slug"], p)
    return list(here.values())


def _rating_float(r) -> float:
    try:
        return float(r)
    except (TypeError, ValueError):
        return 0.0


def menu_items(place_slug, lat, lon) -> Iterator[tuple[str, dict]]:
    for c in menu_raw(place_slug, lat, lon).get("payload", {}).get("categories", []):
        for it in c.get("items", []):
            yield c.get("name", ""), it


def dish_rating(it: dict):
    """menu_feedback_rating '88% (3)' → (88, 3) or (None, None)."""
    m = re.match(r"(\d+)%\s*\((\d+)\)", (it.get("menu_feedback_rating") or {}).get("text") or "")
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


def kbju(it: dict) -> dict | None:
    """Nutrients per 100 g when the place provides them (~half of items; noisy)."""
    nd = it.get("nutrients_detailed") or {}
    if "100" not in ((nd.get("description") or {}).get("value") or ""):
        return None
    out = {}
    for k, col in (("calories", "kcal"), ("proteins", "protein"), ("fats", "fat"), ("carbohydrates", "carbs")):
        v = (nd.get(k) or {}).get("value")
        try:
            out[col] = float(str(v).replace(",", ".")) if v is not None else None
        except ValueError:
            out[col] = None
    if all(out.get(k) is not None for k in ("kcal", "protein", "fat", "carbs")) and out["kcal"]:
        calc = out["protein"] * 4 + out["fat"] * 9 + out["carbs"] * 4
        if abs(calc - out["kcal"]) > max(30, 0.25 * out["kcal"]):
            return None  # inconsistent numbers from the place — better none than wrong
    return out if any(v is not None for v in out.values()) else None


_PCS = re.compile(r"(\d+)\s*(?:шт|pcs|кус)", re.I)


def pieces_variants(it: dict) -> list[dict] | None:
    """For rolls/dumplings: price per piece, per portion option ('4 шт' / '8 шт').
    Option prices are added to the base price."""
    base = num(it.get("price"))
    out = []
    for g in it.get("optionsGroups") or []:
        for o in g.get("options", []):
            m = _PCS.search(o.get("name", ""))
            if m and int(m.group(1)) > 0:
                total = base + num(o.get("price", 0))
                out.append({"option": o["name"], "pieces": int(m.group(1)), "price": total,
                            "price_per_piece": round(total / int(m.group(1)))})
    if not out:
        m = _PCS.search(f"{it.get('name', '')} {it.get('weight') or ''} {it.get('description') or ''}")
        if m and int(m.group(1)) > 0 and base:
            out.append({"pieces": int(m.group(1)), "price": base, "price_per_piece": round(base / int(m.group(1)))})
    return out or None


def item_view(cat: str, it: dict, full: bool = False) -> dict:
    d = {"name": it.get("name", "").strip(), "price": num(it.get("price")), "weight": it.get("weight"),
         "price_per_100g": per100(it.get("price"), it.get("weight")), "category": cat}
    like, votes = dish_rating(it)
    if votes:
        d["dish_rating"] = f"{like}% liked ({votes} votes)"
    pv = pieces_variants(it)
    if pv:
        d["per_piece"] = pv
    if full and kbju(it):
        d["per_100g_nutrients"] = kbju(it)
    desc = (it.get("description") or "").strip()
    if desc:
        d["description"] = desc if full else desc[:200]
    groups = []
    for g in it.get("optionsGroups") or []:
        groups.append({"group": g.get("name"), "required": bool(g.get("required")),
                       "options": [{"name": o.get("name"), "price": num(o.get("price", 0))}
                                   for o in g.get("options", [])]})
    if groups:
        d["option_groups"] = groups if full else [g for g in groups if g["required"]] or None
        if d["option_groups"] is None:
            del d["option_groups"]
    if it.get("available") is False:
        d["available"] = False
    return d


def _minutes_until(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        return int((datetime.fromisoformat(iso) - datetime.now().astimezone()).total_seconds() // 60)
    except ValueError:
        return None


def _closes_label(iso: str | None) -> str | None:
    """'01:30', or '00:00 (02.12)' when it is not today — '00:00' alone reads as 'already closed'."""
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return iso
    today = datetime.now().astimezone().date()
    return dt.strftime("%H:%M") if dt.date() == today else dt.strftime("%H:%M (%d.%m)")


def place_terms(brand_slug, lat, lon) -> dict:
    fp = place_raw(brand_slug, lat, lon)["payload"]["foundPlace"]
    pl, loc = fp["place"], fp.get("locationParams") or {}
    thresholds = []
    for t in pl.get("deliveryThresholds") or []:
        op = t["orderPrice"]
        thresholds.append({"order_from": num(op.get("decimalMin", op.get("min"))),
                           "order_to": num(op["decimalMax"]) if op.get("decimalMax") else None,
                           "delivery_cost": num(t.get("decimalDeliveryCost", t.get("deliveryCost")))})
    eta = loc.get("deliveryTime") or {}
    closes = loc.get("availableTo")
    return {"name": pl.get("name"), "rating": pl.get("rating"), "rating_count": pl.get("ratingCount"),
            "open_now": loc.get("availableNow"),
            "closes_at": _closes_label(closes), "closes_at_iso": closes,
            "minutes_until_close": _minutes_until(closes),
            "eta_min": f"{eta.get('min')}–{eta.get('max')}" if eta else None,
            "delivery_thresholds": thresholds,
            "small_order_fee": pl.get("small_order_fee") or None,
            "service_fee": (pl.get("service_fee") or {}).get("description"),
            "minimal_order": pl.get("minimalOrderPrice")}


# ---------------- high level ----------------

def quote(brand_slug: str, place_slug: str, goods: float, lat, lon) -> dict:
    """Full price without touching the cart: delivery by threshold, small-order fee, service fee
    (cart charges 8%, 99–849 ₸ — the place card says less), and how much to add to hit the next cheaper tier."""
    t = place_terms(brand_slug, lat, lon)
    delivery = None
    for th in t["delivery_thresholds"]:
        if goods >= th["order_from"] and (th["order_to"] is None or goods <= th["order_to"]):
            delivery = th["delivery_cost"]
    small = 0.0
    small_next = None
    for x in t["small_order_fee"] or []:
        thr = num(x.get("threshold"))
        if goods < thr:
            small += num(x.get("amount"))
            small_next = thr if small_next is None else min(small_next, thr)
    service = min(max(round(goods * 0.08), 99), 849) if goods else 0
    hints = []
    if small_next:
        hints.append({"add_at_least": round(small_next - goods), "saves": small, "why": "доплата за маленький заказ"})
    cheaper = [th for th in t["delivery_thresholds"] if th["order_from"] > goods
               and delivery is not None and th["delivery_cost"] < delivery]
    if cheaper:
        th = min(cheaper, key=lambda th: th["order_from"])
        hints.append({"add_at_least": round(th["order_from"] - goods), "saves": delivery - th["delivery_cost"],
                      "why": "порог дешёвой доставки"})
    total = goods + (delivery or 0) + small + service
    return {"goods": goods, "delivery": delivery, "small_order_fee": small, "service_fee_est": service,
            "total_est": round(total), "closes_at": t["closes_at"],
            "minutes_until_close": t["minutes_until_close"], "open_now": t["open_now"],
            "top_up_hints": [h for h in hints if h["add_at_least"] < h["saves"] * 3] or None,
            "note": None if t["delivery_thresholds"] else "пороги доставки пусты (бывает ночью) — точно покажет корзина"}


def top_up_candidates(place_slug, lat, lon, need: float, limit: int = 6) -> list[dict]:
    """Cheapest sensible extras (bread, drinks, salads, sides) costing at least `need`."""
    from .rules import ACCESSORY, classify
    out = []
    for cat_name, it in menu_items(place_slug, lat, lon):
        g = classify(it.get("name", ""), cat_name)
        p = num(it.get("price"))
        if g in ACCESSORY and g != "Соусы" and p >= need and it.get("available") is not False:
            out.append({"name": it["name"].strip(), "price": p, "weight": it.get("weight"), "group": g})
    return sorted(out, key=lambda x: x["price"])[:limit]


def find_dish(query: str, pattern: str | None, exclude: str | None, max_eta: int,
              lat: float, lon: float, thorough: bool, max_places: int = 25, min_matches: int = 1) -> dict:
    """Search → open restaurants within max_eta → live menu matches → place terms."""
    inc = rx(pattern) or re.compile(re.escape(query.strip()[:max(4, len(query.strip()) - 2)]), re.I)
    exc = rx(exclude, "exclude")

    candidates: dict[str, dict] = {}
    # 1) full-text search (fast, ~6 pages)
    ctx, pages = None, 0
    while pages < 8:
        r = search_page(query, lat, lon, ctx)
        pages += 1
        for b in r.get("blocks", []):
            if b.get("type") != "places":
                continue
            for p in b.get("payload", []):
                if p.get("business") != "restaurant" or not p.get("available"):
                    continue
                candidates.setdefault(p["slug"], {"place_slug": p["slug"], "name": p.get("title"),
                                                  "brand_slug": (p.get("brand") or {}).get("slug")})
        ctx = (r.get("pagination") or {}).get("context")
        if not ctx:
            break
    # 2) catalog gives ETA/rating and is the source of truth for "open + delivers here"
    #    one request usually suffices; the union of sorts/filters is only needed when the 300 cap is hit
    cat = {p["place_slug"]: p for p in (catalog(lat, lon, full=True) if thorough else catalog_smart(lat, lon))}
    if thorough:
        for slug, p in cat.items():
            candidates.setdefault(slug, {"place_slug": slug, "name": p["name"], "brand_slug": p["brand_slug"]})
    pool = []
    for slug, c in candidates.items():
        p = cat.get(slug)
        if not p or not p["open"] or p["business"] != "restaurant" or not p["eta_max"] or p["eta_max"] > max_eta:
            continue
        pool.append({**c, "rating": p["rating"], "eta": p["eta"]})
    pool.sort(key=lambda p: -_rating_float(p["rating"]))
    pool = pool[:max_places if not thorough else max(max_places, 80)]

    results, skipped, seen_names = [], [], set()
    for p in pool:
        try:
            hits = [item_view(cat_name, it) for cat_name, it in menu_items(p["place_slug"], lat, lon)
                    if inc.search(it.get("name", "")) and not (exc and exc.search(it.get("name", "")))
                    and it.get("available") is not False]
        except EdaError:
            continue
        if len(hits) < max(1, min_matches):
            continue
        terms = place_terms(p["brand_slug"], lat, lon)
        mins = terms["minutes_until_close"]
        if terms["open_now"] is False or (mins is not None and mins < CUTOFF_MIN):
            skipped.append(f"{p['name']}: закрывается {terms['closes_at']}")
            continue
        key = (p["name"] or "").lower()
        if key in seen_names:
            continue  # another branch of the same place — first one is higher rated
        seen_names.add(key)
        hits.sort(key=lambda h: h["price"])
        n_hits = len(hits)
        if n_hits > 15:
            hits = hits[:15]
        results.append({"place": p["name"], "place_slug": p["place_slug"], "brand_slug": p["brand_slug"],
                        "rating": terms["rating"] or p["rating"], "rating_count": terms["rating_count"],
                        "eta": p["eta"], "closes_at": terms["closes_at"],
                        "minutes_until_close": terms["minutes_until_close"],
                        "delivery_thresholds": terms["delivery_thresholds"],
                        "matching_items": n_hits, "your_delivery_history": _hist_hint(p["name"], p.get("eta")),
                        "items": hits})
    now = datetime.now().astimezone()
    return {"now": now.strftime("%Y-%m-%d %H:%M %Z"), "query": query, "pattern": inc.pattern,
            "max_eta": max_eta, "places_checked": len(pool), "results": results, "skipped": skipped or None,
            "note": ("weight is as written by the restaurant (shashlik is often raw weight); "
                     "service fee ≈8% (99–849 ₸) is added on top — the exact total is in the cart")}


def _hist_hint(name, eta):
    from . import history
    return history.hint(name, eta_range(eta)[1] if isinstance(eta, str) else eta)


def catalog_smart(lat, lon) -> list[dict]:
    """One catalog request; the union of sorts/quickfilters (~30 requests) only when the 300 cap is hit (daytime)."""
    places = catalog(lat, lon, full=False)
    if sum(p["open"] for p in places) >= 290:
        places = catalog(lat, lon, full=True)
    return places


def nearby(lat, lon, max_eta: int) -> dict:
    places = catalog_smart(lat, lon)
    ok = sorted((p for p in places if p["open"] and p["business"] == "restaurant"
                 and p["eta_max"] and p["eta_max"] <= max_eta),
                key=lambda p: (p["eta_max"], -_rating_float(p["rating"])))
    return {"now": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z"),
            "in_catalog": len(places), "open": sum(p["open"] for p in places),
            "restaurants": [{**{k: p[k] for k in ("name", "rating", "eta", "place_slug", "brand_slug")},
                             **({"your_delivery_history": h} if (h := _hist_hint(p["name"], p["eta_max"])) else {})}
                            for p in ok]}


def menu(place_slug, lat, lon, grep=None, category=None) -> dict:
    g = rx(grep, "grep")
    c = rx(category, "category")
    items, cats = [], []
    for cat_name, it in menu_items(place_slug, lat, lon):
        if cat_name not in cats:
            cats.append(cat_name)
        if (g and not g.search(it.get("name", ""))) or (c and not c.search(cat_name)):
            continue
        items.append(item_view(cat_name, it, full=True))
    out: dict = {"place_slug": place_slug, "items": items[:150]}
    if len(items) > 150:
        out["truncated"] = f"{len(items)} items, showing 150 — narrow with grep/category"
    if not g and not c:
        out = {"place_slug": place_slug, "categories": cats, "items_total": len(items),
               "hint": "pass category or grep to see items", **({"items": items} if len(items) <= 60 else {})}
    return out


def reviews(place_slug, limit=20, with_text_only=True) -> dict:
    """Latest reviews (newest first). Reviewer names are not returned."""
    d = feedbacks_raw(place_slug)
    box = d.get("feedbacks") or {}
    fbs = box.get("feedbacks", []) if isinstance(box, dict) else box
    ratings = [f["rating"] for f in fbs if isinstance(f.get("rating"), (int, float))]
    out = []
    for f in fbs:
        text = ((f.get("comment") or {}).get("eater_comment") or "").strip()
        if with_text_only and not text:
            continue
        out.append({"date": (f.get("created_at") or "")[:10], "rating": f.get("rating"),
                    "source": {"eats": "Еда", "maps": "Карты"}.get(f.get("source_code"), f.get("source_code")),
                    "text": text[:500]})
        if len(out) >= limit:
            break
    return {"place_slug": place_slug, "loaded": len(fbs),
            "avg_rating_of_loaded": round(sum(ratings) / len(ratings), 2) if ratings else None,
            "share_low_1_3": round(sum(r <= 3 for r in ratings) / len(ratings), 2) if ratings else None,
            "reviews": out,
            "note": "отзывы пишут чаще недовольные, поэтому средняя по ним ниже рейтинга места; смотри на свежие "
                    "жалобы на конкретные блюда, а не на среднее"}


# ---------------- cart (needs cookie) ----------------

class Cart:
    def __init__(self, place_slug: str):
        self.cookie = load_cookie()
        app = cookie_app(self.cookie)
        self.lat, self.lon, self.device = app["lat"], app["lon"], app["xDeviceId"]
        if SESSION["loc"]:  # set_address: prices/delivery for the guest address
            self.lat, self.lon = SESSION["loc"]["lat"], SESSION["loc"]["lon"]
        self.slug = place_slug
        self.q = {"soft_multi": "true", "latitude": self.lat, "longitude": self.lon,
                  "screen": "menu", "shippingType": "delivery", "placeSlug": place_slug}

    def _req(self, method, path, body=None):
        return HTTP.request(method, path, body, params=self.q, headers={
            "Cookie": self.cookie, "X-Device-Id": self.device, "Origin": HOST, "Referer": f"{HOST}/ru-kz/"})

    def view(self) -> dict:
        c = self._req("GET", "/api/v1/cart")
        items = [{"name": i["name"], "options": [o["name"] for g in i.get("item_options", [])
                                                 for o in g.get("group_options", [])],
                  "quantity": i["quantity"], "price": num(i.get("decimal_price"))} for i in c.get("items", [])]
        if not items:
            return {"place_slug": self.slug, "items": [], "total": 0}
        return {"place_slug": self.slug, "place": (c.get("place") or {}).get("name"), "items": items,
                "subtotal": num(c.get("decimal_subtotal")), "delivery": num(c.get("decimal_delivery_fee")),
                "service_fee": num((c.get("expenses_holding") or {}).get("holding_amount")),
                "total": num(c.get("decimal_total")),
                "note": "Корзина видна в приложении и на сайте. Оформление и оплату делает пользователь сам."}

    def clear(self):
        for it in self._req("GET", "/api/v1/cart").get("items", []):
            self._req("DELETE", f"/api/v1/cart/{it['id']}")

    def add(self, items: list[dict]):
        """items: [{"name": exact name, "quantity": 1, "options": ["8 шт", ...]}]"""
        by_name = {it["name"].strip(): it for _, it in menu_items(self.slug, self.lat, self.lon)}
        payload = []
        for spec in items:
            name = spec["name"].strip()
            it = by_name.get(name)
            if not it:
                close = [n for n in by_name if name.lower() in n.lower() or n.lower() in name.lower()][:8]
                raise EdaError(f"нет в меню: {name!r}. Похожие: {close or '—'} (имя нужно точное)")
            wanted = [o.strip().lower() for o in spec.get("options") or []]
            options = []
            for g in it.get("optionsGroups") or []:
                chosen = [o for o in g["options"] if o["name"].strip().lower() in wanted]
                if not chosen and g.get("required"):
                    raise EdaError(f"{name}: обязательная опция '{g['name']}', варианты: "
                                   f"{[o['name'] for o in g['options']]}")
                if chosen:
                    options.append({"group_id": str(g["id"]), "group_options": [str(o["id"]) for o in chosen]})
            entry: dict = {"item_id": it["id"], "quantity": int(spec.get("quantity") or 1)}
            if options:
                entry["item_options"] = options
            payload.append(entry)
        self._req("POST", "/api/v1/cart/add_bulk",
                  {"items": payload, "place_slug": self.slug, "place_business": "restaurant"})


def my_orders(pages: int = 5) -> dict:
    cookie = load_cookie()
    hdr = {"Cookie": cookie, "Origin": HOST, "Referer": f"{HOST}/ru-kz/orders"}
    orders, body = [], {"goods_items_limit": 100}
    for _ in range(pages):
        d = HTTP.request("POST", "/eats/v1/orders-info/v1/orders", body, headers=hdr)
        batch = d.get("orders") or []
        for o in batch:
            g = (o.get("widgets") or {}).get("general") or {}
            orders.append({"date": g.get("date"), "place": g.get("name"), "total": num(g.get("cost_value")),
                           "status": (g.get("status") or {}).get("text"),
                           "items": [i.get("title") for i in ((o.get("widgets") or {}).get("goods") or {}).get("items", [])]})
        pag = d.get("pagination_settings") or {}
        if not pag.get("has_more") or not batch:
            break
        body = {"pagination_settings": pag, "goods_items_limit": 100}
    return {"count": len(orders), "orders": orders}


# ---------------- evening ideas ----------------

_NOT_MAIN_CAT = re.compile(r"закуск|детск|соус|десерт|напит|добав|снэк|снек|к пиву|выпечк|завтрак|бар\b|сет", re.I)
_SNACK = re.compile(r"фреш|смузи|\bсок\b|коктейл|лимонад|спринг|креп|наггет|стрипс|фри\b|чипс|сет\b|комбо|ассорти|на компанию|бургер-сет|суши-бургер")
_FRIES = re.compile(r"фри\b|fries|по-деревенски|айдахо|дольк")
_MEATY_SIDE = re.compile(r"котлет|бефстроган|гуляш|печен|отбивн|шницел|тефтел|курин|куриц|рыб|мяс|говяд|свин|баран")


def is_main(name: str, category: str | None = None) -> bool:
    from .rules import NOT_MAIN, classify
    g = classify(name, category)
    if g == "Гарниры/фри" and _MEATY_SIDE.search(name.lower()):
        return True  # "Котлета с пюре"
    return g not in NOT_MAIN


def meal_ideas(lat, lon, max_eta: int, count: int, style: str | None, exclude: str | None) -> dict:
    """One main + one side per place from different open places, diverse dish groups, full price each."""
    from .rules import SIDE_FOR, classify, matches_style
    exc = rx(exclude, "exclude")
    places = [p for p in catalog_smart(lat, lon) if p["open"] and p["business"] == "restaurant"
              and p["eta_max"] and p["eta_max"] <= max_eta and _rating_float(p["rating"]) >= 4.5]
    places.sort(key=lambda p: -_rating_float(p["rating"]))
    ideas, used_groups = [], {}
    from .rules import FF_PLACE, is_fastfood
    now = datetime.now().astimezone()
    skipped = []
    for p in places[:max(count * 3, 15)]:
        if len(ideas) >= count:
            break
        # the catalog's "open" flag lags; trust closing time from the place card
        t = place_terms(p["brand_slug"], lat, lon)
        if t["open_now"] is False or _closes_within(t["closes_at_iso"], now, minutes=CUTOFF_MIN):
            skipped.append(f"{p['name']}: закрывается {t['closes_at'] or '?'}")
            continue
        try:
            items = [(c, it) for c, it in menu_items(p["place_slug"], lat, lon)
                     if it.get("available") is not False and num(it.get("price")) > 0]
        except EdaError:
            continue
        if style in ("no_fastfood", "stolovaya", "healthy") and FF_PLACE.search(p["name"]):
            skipped.append(f"{p['name']}: фастфуд по названию места")
            continue
        if style == "no_fastfood":
            mains_all = [it for c3, it in items if is_main(it.get("name", ""), c3)]
            ff = sum(is_fastfood(it.get("name", "")) for it in mains_all)
            if mains_all and ff / len(mains_all) > 0.3:
                skipped.append(f"{p['name']}: фастфуд-место ({ff}/{len(mains_all)} основных блюд)")
                continue
        mains = []
        for c, it in items:
            n = it.get("name", "")
            if not is_main(n, c) or not matches_style(n, style) or (exc and exc.search(n)):
                continue
            if _NOT_MAIN_CAT.search(c or "") or _SNACK.search(n.lower()) or num(it.get("price")) < 1200:
                continue
            g = classify(n, c) or "Другое"
            if used_groups.get(g, 0) >= (1 if count <= 8 else 2):
                continue
            like, votes = dish_rating(it)
            score = (like or 0) * min(votes or 0, 20) / 20 + (5 if votes else 0)
            mains.append((score, g, c, it))
        if not mains:
            continue
        mains.sort(key=lambda x: -x[0])
        _, g, c, main = mains[0]
        side = None
        for want in SIDE_FOR.get(g, ()):  # soup → bread, hot dish → side/salad, rolls/wok/pizza → nothing
            cand = [(c2, it) for c2, it in items if classify(it.get("name", ""), c2) == want
                    and 0 < num(it.get("price")) < 3500
                    and not (style and style != "any" and _FRIES.search(it.get("name", "").lower()))]
            if cand:
                cand.sort(key=lambda x: (-((dish_rating(x[1])[0] or 0) * min(dish_rating(x[1])[1] or 0, 20)),
                                         num(x[1].get("price"))))
                side = cand[0]
                break
        goods = num(main.get("price")) + (num(side[1].get("price")) if side else 0)
        q = quote(p["brand_slug"], p["place_slug"], goods, lat, lon)
        used_groups[g] = used_groups.get(g, 0) + 1
        ideas.append({"place": p["name"], "place_slug": p["place_slug"], "rating": p["rating"], "eta": p["eta"],
                      "your_delivery_history": _hist_hint(p["name"], p["eta_max"]),
                      "main": item_view(c, main), "group": g,
                      "side": item_view(side[0], side[1]) if side else None, "price": q})
    return {"now": now.strftime("%Y-%m-%d %H:%M %Z"), "style": style or "any",
            "ideas": ideas, "skipped": skipped or None}


def _closes_within(closes_iso: str | None, now: datetime, minutes: int) -> bool:
    if not closes_iso:
        return False
    try:
        closes = datetime.fromisoformat(closes_iso)
    except ValueError:
        return False
    return (closes - now).total_seconds() < minutes * 60


# ---------------- order details ----------------

def _texts(x):
    if isinstance(x, dict):
        for k, v in x.items():
            if k in ("value", "price_value", "price_formatted") and isinstance(v, str):
                yield v
            else:
                yield from _texts(v)
    elif isinstance(x, list):
        for v in x:
            yield from _texts(v)


def order_items(order_nr: str) -> list[dict]:
    """Dishes with paid prices for one past order (address rows are skipped on purpose)."""
    hdr = {"Cookie": load_cookie(), "Origin": HOST, "Referer": f"{HOST}/ru-kz/orders"}
    d = HTTP.request("POST", "/eats/v1/orders-info/v1/desktop/order-details", {"order_nr": order_nr},
                     headers=hdr, cache=True)
    out = []
    for s in (d.get("order") or {}).get("sections", []):
        if s.get("type") != "products":
            continue
        for b in s["payload"].get("blocks", []):
            for r in b["payload"].get("rows", []):
                pr = r["payload"]["product"]
                qty = (pr.get("actual_measurement") or {}).get("value")
                m = re.match(r"(\d+)", qty or "")
                out.append({"name": pr["name"]["value"], "quantity": int(m.group(1)) if m else 1,
                            "paid": num(pr["price"]["actual_price"]["price_value"])})
    return out


def my_orders_raw(pages: int) -> list[dict]:
    hdr = {"Cookie": load_cookie(), "Origin": HOST, "Referer": f"{HOST}/ru-kz/orders"}
    res, body = [], {"goods_items_limit": 100}
    for _ in range(pages):
        d = HTTP.request("POST", "/eats/v1/orders-info/v1/orders", body, headers=hdr)
        batch = d.get("orders") or []
        res.extend(batch)
        pag = d.get("pagination_settings") or {}
        if not pag.get("has_more") or not batch:
            break
        body = {"pagination_settings": pag, "goods_items_limit": 100}
    return res
