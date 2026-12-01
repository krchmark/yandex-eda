"""Client for Salawat (salawat.kz): one kitchen in Astana, home-style Kazakh/Uzbek food and party sets.

The site is a React SPA over a plain REST API (https://api.salawat.kz/api/v1), found in its JS bundle (Dec 2026).
Menu, delivery slots and the products sum work without login. Delivery price, saved addresses and order history need
the login token: the `salawat_at_prod` cookie of salawat.kz (a JWT, sent as `Authorization: Bearer`).
The token file (~/.config/salawat/cookie) is read only when needed and never returned or logged.
The site keeps the cart in the browser. Creating an order (`salawat_order`) is OFF unless SALAWAT_ALLOW_ORDERS=1:
it then needs a preview and a confirmation with the exact total; the person pays by the payment link themselves.
"""
from __future__ import annotations

import base64
import difflib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

API = "https://api.salawat.kz/api/v1"  # fixed: the token is only ever sent here
SITE = "https://salawat.kz"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")
COOKIE_FILE = Path(os.environ.get("SALAWAT_COOKIE_FILE", Path.home() / ".config" / "salawat" / "cookie")).expanduser()
DELAY = float(os.environ.get("SALAWAT_DELAY", "1.0"))
DELIVERY = "DELIVERY_BY_COURIER"
ALLOW_ORDERS = os.environ.get("SALAWAT_ALLOW_ORDERS") == "1"
MIN_ORDER = 5000  # ₸, hardcoded in the site's JS (Dec 2026); the API does not return it
TZ = timezone(timedelta(hours=5))  # Astana
CACHE_TTL = 120
_PERSONS = re.compile(r"на\s*(\d+)(?:\s*[-–]\s*(\d+))?\s*перс", re.I)


class SalawatError(ToolError):
    """User-facing error (never contains the token)."""


# ---------------- HTTP ----------------

_lock = threading.Lock()
_last = 0.0
_cache: dict[str, tuple[float, Any]] = {}


def _request(method: str, path: str, params: dict | None = None, body: Any = None,
             auth: bool = False, cache: bool = False, retries: int = 3) -> Any:
    global _last
    url = API + path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
    key = f"{method} {url} {json.dumps(body, sort_keys=True) if body is not None else ''}"
    if cache and key in _cache and time.time() - _cache[key][0] < CACHE_TTL:
        return _cache[key][1]
    h = {"User-Agent": UA, "Accept": "application/json", "Accept-Language": "ru", "Origin": SITE, "Referer": SITE + "/"}
    if auth:
        h["Authorization"] = "Bearer " + load_token()
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h["Content-Type"] = "application/json"
    err: Exception | None = None
    for attempt in range(retries):
        with _lock:
            wait = DELAY - (time.time() - _last)
            if wait > 0:
                time.sleep(wait)
            _last = time.time()
            try:
                with urllib.request.urlopen(urllib.request.Request(url, data, h, method=method), timeout=30) as r:
                    raw = r.read()
                out = json.loads(raw) if raw else {}
                if cache:
                    _cache[key] = (time.time(), out)
                return out
            except urllib.error.HTTPError as e:
                if e.code in (429, 500, 502, 503, 504) and attempt < retries - 1:
                    err = e
                else:
                    msg = e.read()[:300].decode(errors="replace")
                    if e.code in (401, 403):
                        raise SalawatError(f"HTTP {e.code}: нет входа на salawat.kz или токен устарел. Человеку нужно "
                                           "войти на сайте и выполнить в терминале `yandex-eda-mcp salawat-cookie` "
                                           "(см. README)") from None
                    raise SalawatError(f"HTTP {e.code} на {path}: {msg}") from None
            except (urllib.error.URLError, OSError) as e:
                if attempt == retries - 1:
                    raise SalawatError(f"сеть: {e}") from None
                err = e
        time.sleep(3 * (attempt + 1))
    raise SalawatError(f"не удалось: {err}")


# ---------------- token ----------------

def parse_token(raw: str) -> str | None:
    """Accepts the Cookie header, `authTokens` JSON from localStorage, `Bearer …` or a bare JWT."""
    s = raw.strip()
    for prefix in ("cookie:", "authorization:"):
        if s.lower().startswith(prefix):
            s = s[len(prefix):].strip()
    if s.startswith("{"):
        try:
            return json.loads(s).get("accessToken") or None
        except ValueError:
            return None
    if s.lower().startswith("bearer "):
        s = s[7:].strip()
    m = re.search(r"(?:^|;\s*)salawat_at_prod=([^;\s]+)", s)
    if m:
        return urllib.parse.unquote(m.group(1))
    return s if re.fullmatch(r"[\w-]+\.[\w-]+\.[\w-]+", s) else None


def token_expiry(tok: str) -> datetime | None:
    try:
        payload = tok.split(".")[1]
        exp = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))).get("exp")
        return datetime.fromtimestamp(exp, TZ) if exp else None
    except (IndexError, ValueError):
        return None


def load_token() -> str:
    if not COOKIE_FILE.exists():
        raise SalawatError(f"нет файла {COOKIE_FILE}: без входа доступны меню, слоты и сумма блюд, а стоимость "
                           "доставки и заказы — нет. Человеку нужно войти на salawat.kz и выполнить "
                           "`yandex-eda-mcp salawat-cookie` (см. README)")
    tok = parse_token(COOKIE_FILE.read_text())
    if not tok:
        raise SalawatError(f"в {COOKIE_FILE} нет токена salawat_at_prod — сохраните куку заново: "
                           "`yandex-eda-mcp salawat-cookie`")
    exp = token_expiry(tok)
    if exp and exp < datetime.now(TZ):
        raise SalawatError("токен salawat.kz истёк — войдите на сайте заново и выполните `yandex-eda-mcp salawat-cookie`")
    return tok


def has_token() -> bool:
    try:
        load_token()
        return True
    except SalawatError:
        return False


# ---------------- raw endpoints ----------------

def organization() -> dict:
    orgs = _request("GET", "/organizations", cache=True)
    if not orgs:
        raise SalawatError("salawat.kz не вернул ни одной точки")
    return orgs[0]  # one kitchen as of Dec 2026


def slots(org_id: str) -> dict:
    return _request("GET", f"/organizations/{org_id}/slots", cache=True)


def menu_raw(org_id: str, date: str) -> dict:
    return _request("GET", "/menus", {"organizationId": org_id, "orderDeliveryType": DELIVERY,
                                      "availabilityDate": date}, cache=True)


# ---------------- helpers ----------------

def _now() -> datetime:
    return datetime.now(TZ)


def _order_day(org_id: str, date: str | None) -> tuple[str, dict]:
    """Which day to show the menu for: the asked one, today if it can still be delivered, else the first open day."""
    s = slots(org_id)
    days = [d["date"] for d in s.get("days") or [] if d.get("slots")]
    today = _now().date().isoformat()
    if date:
        if not re.fullmatch(r"\d{4}-\d\d-\d\d", date):
            raise SalawatError("date нужен в формате ГГГГ-ММ-ДД")
        return date, s
    if s.get("readyAvailable") or today in days:
        return today, s
    return (days[0] if days else today), s


def _terms(org: dict, s: dict, day: str) -> dict:
    today = _now().date().isoformat()
    days = {d["date"]: d["slots"] for d in s.get("days") or [] if d.get("slots")}
    out = {
        "kitchen": f"{org.get('name')} — {(org.get('address') or '').strip()}",
        "hours": f"{org.get('startWorkTime')}–{org.get('endWorkTime')}",
        "now": _now().strftime("%Y-%m-%d %H:%M +05"),
        "menu_for_date": day,
        "can_deliver_today": bool(s.get("readyAvailable") or today in days),
        "asap_available": bool(s.get("readyAvailable")),
        "delivery_days": {d: f"{v[0]}–{v[-1]}, шаг {org.get('intervalMin', 30)} мин" for d, v in days.items()},
        "min_order": MIN_ORDER,
        "delivery_price": "зависит от адреса; точную сумму даёт salawat_quote (нужен вход)",
    }
    if not out["can_deliver_today"]:
        out["note"] = "сегодня доставки уже нет: меню показано на ближайший день доставки"
    return out


def _grams(p: dict) -> int | None:
    g = (p.get("sizes") or [{}])[0].get("portionWeightGrams")
    return g if g and g > 1 else None  # 1 g is a placeholder on this site


def _options(p: dict) -> list[dict]:
    mods = (p.get("sizes") or [{}])[0].get("modifiers") or p.get("modifiers") or []
    return [{"name": m["name"], "price": m.get("price", 0), "default": bool(m.get("byDefault")),
             "required": (m.get("minQuantity") or 0) > 0} for m in mods]


def _persons(name: str) -> tuple[int, int] | None:
    m = _PERSONS.search(name)
    return (int(m.group(1)), int(m.group(2) or m.group(1))) if m else None


def set_analysis(p: dict, by_id: dict[str, dict]) -> dict:
    """A set's price on this site = sum of its in-stock lines; stopped lines are dropped silently (price falls)."""
    lines = p["set"]["items"]
    full = sum(l["price"] for l in lines)
    missing, other_portion, not_separate = [], [], []
    manual = 0.0
    for l in lines:
        if l.get("stopped"):
            missing.append(f"{l['amount']} × {l['name']} ({l['price']:.0f} ₸)")
            continue
        mp = by_id.get(l["externalProductId"])
        if not mp or mp.get("stopped"):
            not_separate.append(l["name"])
            manual += l["price"]
            continue
        sep = mp["price"] * l["amount"]
        manual += sep
        if abs(sep - l["price"]) >= 1:
            other_portion.append({"item": f"{l['amount']} × {l['name']}", "in_set": l["price"], "separately": sep,
                                  "separate_portion_g": _grams(mp)})
    price = p["price"]
    out = {
        "name": p["name"],
        "price_now": price,
        "full_price": full,
        "complete": not missing,
        "missing_now": missing,
        "removable_lines": [l["name"] for l in lines if l.get("removable")],
        "contents": [f"{l['amount']} × {l['name']}" + (" (нет)" if l.get("stopped") else "") for l in lines],
        "description": (p.get("description") or "").strip()[:400],
        "manual_same_items": round(manual),
        "set_minus_manual": round(price - manual),
    }
    if other_portion:
        out["lines_priced_differently"] = other_portion
        out["portion_note"] = ("часть позиций в сете стоит иначе, чем в меню: обычно это другая порция "
                               "(в описании сета бывает «500 гр»). Сравнивай с учётом веса")
    if not_separate:
        out["not_sold_separately_now"] = not_separate
    pp = _persons(p["name"])
    if pp:
        out["persons"] = f"{pp[0]}–{pp[1]}" if pp[0] != pp[1] else str(pp[0])
        out["per_person"] = round(price / ((pp[0] + pp[1]) / 2))
    return out


_QTY = re.compile(r"(\d+(?:[.,]\d+)?)\s*(шт|штук|гр|г|кг|мл|л)\b\.?", re.I)
_STOP = {"с", "и", "из", "на", "в", "шт", "гр", "г", "кг", "л", "мл", "п", "ф", "порция", "новинка", "акция"}


def _qty(text: str) -> tuple[float, str] | None:
    """«30шт» → (30,'pcs'), «500гр» → (500,'g'), «1,5 кг» → (1500,'g'), «1л» → (1000,'ml')."""
    m = _QTY.search(text)
    if not m:
        return None
    v, u = float(m.group(1).replace(",", ".")), m.group(2).lower()
    if u in ("шт", "штук"):
        return v, "pcs"
    if u == "кг":
        return v * 1000, "g"
    if u == "л":
        return v * 1000, "ml"
    return v, "ml" if u == "мл" else "g"


def _stems(text: str) -> set[str]:
    words = re.findall(r"[a-zа-яё]+", _QTY.sub(" ", text.lower().replace("ё", "е")))
    return {w[:5] for w in words if w not in _STOP and len(w) > 1}


def _product_qty(p: dict) -> tuple[float, str] | None:
    q = _qty(p["name"])
    if q:
        return q
    g = _grams(p)
    return (g, "g") if g else None


def _match_component(name: str, prods: list[tuple[str, dict]]) -> dict | None:
    """Best à-la-carte product for a bundle component, price scaled to the component's pieces/grams/litres."""
    want, q = _stems(name), _qty(name)
    best, best_score = None, 0.0
    for cat, p in prods:
        if p.get("set") or cat == "Акции" or re.search(r"п/ф|полуфабр", cat + p["name"], re.I):
            continue
        have = _stems(p["name"])
        if not want or not have:
            continue
        score = len(want & have) / len(want | have)
        if score > best_score:
            best, best_score = p, score
    if not best or best_score < 0.3:
        return None
    pq = _product_qty(best)
    price, how = best["price"], "1 порция"
    if q and pq and q[1] == pq[1] and pq[0] > 0:
        price, how = best["price"] * q[0] / pq[0], f"{q[0]:g} из {pq[0]:g}"
    elif q and q[1] == "pcs" and not pq:
        how = "кол-во не сравнить"
    return {"component": name, "as": best["name"], "menu_price": best["price"], "scaled": round(price), "scale": how,
            "match": round(best_score, 2), **({"stopped": True} if best.get("stopped") else {})}


def bundle_analysis(p: dict, prods: list[tuple[str, dict]]) -> dict:
    """Fixed-price bundle whose contents are required free options (the «Семейный сет» kind): estimate vs à la carte."""
    mods = (p.get("sizes") or [{}])[0].get("modifiers") or p.get("modifiers") or []
    comps = [re.sub(r"^[\s-]+", "", m["name"]).strip() for m in mods]
    fixed = all((m.get("minQuantity") or 0) >= 1 and (m.get("maxQuantity") or 0) == 1 for m in mods)
    out: dict[str, Any] = {"name": p["name"], "price_now": p["price"], "kind": "fixed bundle" if fixed else "choose",
                           "contents": comps, "description": (p.get("description") or "").strip()[:400]}
    if not fixed:  # e.g. «4 любых позиции на выбор» — the model compares by itself
        out["options_min_max"] = [p.get("minQuantity"), p.get("maxQuantity")]
        return out
    matched = [_match_component(c, prods) for c in comps]
    total = sum(m["scaled"] for m in matched if m)
    out["manual_estimate"] = round(total)
    out["set_minus_manual"] = round(p["price"] - total)
    out["matched"] = [m for m in matched if m]
    if unmatched := [c for c, m in zip(comps, matched) if not m]:
        out["unmatched"] = unmatched
        out["set_minus_manual"] = None
        out["note"] = ("часть состава не продаётся отдельно (или не нашлась) — выгодность не посчитать; "
                       "сравни сам по описанию")
    else:
        out["note"] = "оценка: состав сопоставлен с меню по названию и пересчитан по шт/г/л; проверь matched"
    pp = _persons(p["name"]) or (lambda m: (int(m.group(1)), int(m.group(2) or m.group(1))) if m else None)(
        re.search(r"на\s*(\d+)(?:\s*[-–]\s*(\d+))?", p["name"]))
    if pp:
        out["persons"] = f"{pp[0]}–{pp[1]}" if pp[0] != pp[1] else str(pp[0])
        out["per_person"] = round(p["price"] / ((pp[0] + pp[1]) / 2))
    return out


def _load_menu(date: str | None):
    org = organization()
    day, s = _order_day(org["id"], date)
    m = menu_raw(org["id"], day)
    prods = [(c["name"], p) for c in m.get("categories") or [] for p in c.get("products") or []]
    by_id = {p["externalId"]: p for _, p in prods}
    return org, s, day, prods, by_id


# ---------------- tools ----------------

def menu(grep: str | None = None, category: str | None = None, date: str | None = None,
         include_stopped: bool = False) -> dict:
    org, s, day, prods, by_id = _load_menu(date)
    try:
        g = re.compile(grep, re.I) if grep else None
        c = re.compile(category, re.I) if category else None
    except re.error as e:
        raise SalawatError(f"плохой regex: {e}") from None
    items, stopped = [], 0
    for cat, p in prods:
        if c and not c.search(cat) or g and not g.search(p["name"]):
            continue
        if p.get("stopped"):
            stopped += 1
            if not include_stopped:
                continue
        it = {"name": p["name"], "category": cat, "price": p["price"]}
        if (gr := _grams(p)):
            it["grams"] = gr
            it["price_per_100g"] = round(p["price"] / gr * 100)
        if p.get("description"):
            it["description"] = p["description"].strip()[:200]
        if (opts := _options(p)):
            it["options"] = opts
        if p.get("set"):
            sa = set_analysis(p, by_id)
            it["set"] = {k: sa[k] for k in ("full_price", "complete", "missing_now", "set_minus_manual")}
        if p.get("stopped"):
            it["stopped"] = True
        items.append(it)
    return {"terms": _terms(org, s, day),
            "categories": sorted({cat for cat, _ in prods}),
            "items": items,
            "stopped_not_shown": 0 if include_stopped else stopped}


def sets(date: str | None = None, persons: int | None = None) -> dict:
    org, s, day, prods, by_id = _load_menu(date)
    out = []
    for _, p in prods:
        if not p.get("set") or p.get("stopped"):
            continue
        sa = set_analysis(p, by_id)
        pp = _persons(p["name"])
        if persons and pp and not (pp[0] <= persons <= pp[1] or abs(persons - pp[1]) <= 2):
            continue
        out.append(sa)
    out.sort(key=lambda x: x["price_now"])
    bundles = []
    for cat, p in prods:
        if p.get("set") or p.get("stopped") or not re.search(r"сет|комбо", p["name"], re.I):
            continue
        b = bundle_analysis(p, prods)
        pp = _persons(p["name"]) or _persons(p["name"] + " перс")
        if persons and pp and not (pp[0] <= persons <= pp[1] or abs(persons - pp[1]) <= 2):
            continue
        bundles.append(b)
    unavailable = [p["name"] for _, p in prods if p.get("stopped") and (p.get("set") or re.search(r"сет|комбо", p["name"], re.I))]
    return {"terms": _terms(org, s, day), "sets": out, "bundles": bundles,
            "unavailable_on_this_date": unavailable,
            "how_to_read": "sets: price_now — цена сейчас (позиций, которых нет, в ней нет); full_price — полный сет; "
                           "manual_same_items — те же позиции по меню. bundles — сеты с фиксированной ценой: "
                           "manual_estimate — оценка тех же позиций по меню. set_minus_manual < 0 — сет выгоднее "
                           "ручной сборки, > 0 — дороже"}


def _resolve(name: str, prods: list[tuple[str, dict]]) -> dict:
    want = name.strip().casefold()
    for _, p in prods:
        if p["name"].strip().casefold() == want:
            return p
    close = difflib.get_close_matches(name, [p["name"] for _, p in prods], n=5, cutoff=0.4)
    raise SalawatError(f"нет блюда «{name}» в меню. Похожие: {close or 'нет'} — название должно совпадать точно")


def _choose_options(p: dict, options: list[str]) -> list[dict]:
    """Option names → one {id,name,price} per unit, as the site's cart stores them; empty → the site's defaults."""
    size = (p.get("sizes") or [{}])[0]
    mods = size.get("modifiers") or p.get("modifiers") or []
    out = []
    for o in options:
        m = next((m for m in mods if m["name"].strip().casefold() == o.strip().casefold()), None)
        if not m:
            raise SalawatError(f"у «{p['name']}» нет опции «{o}». Есть: {[m['name'] for m in mods]}")
        out.append(m)
    if not options:
        for m in mods:
            out += [m] * max(int(m.get("byDefault") or 0), int(m.get("minQuantity") or 0))
    return [{"id": m["externalId"], "name": m["name"], "price": float(m.get("price") or 0)} for m in out]


def _line(p: dict, qty: int, options: list[str]) -> dict:
    """One line for /orders/calculate/products."""
    if p.get("set"):
        return {"externalProductId": p["externalId"], "externalSizeId": None, "amount": qty, "modifiers": [],
                "removedSetItemIds": []}
    counts: dict[str, int] = {}
    for o in _choose_options(p, options):
        counts[o["id"]] = counts.get(o["id"], 0) + 1
    return {"externalProductId": p["externalId"], "externalSizeId": (p.get("sizes") or [{}])[0].get("externalSizeId"),
            "amount": qty, "modifiers": [{"externalModifierItemId": k, "amount": v} for k, v in counts.items()]}


def _cart_line(p: dict, qty: int, options: list[str]) -> dict:
    """One line of the site's browser cart (localStorage `salawat_cart_v1`), same shape the site writes."""
    size = (p.get("sizes") or [{}])[0]
    base = {"productId": p["externalId"], "productName": p["name"], "productImageUrl": p.get("imageUrl"),
            "quantity": qty, "quantityStep": max(1, int(p.get("quantityStep") or 1)), "maxOrderableAmount": None,
            "externalSizeId": None, "sizeName": None, "selectedOptions": []}
    if p.get("set"):
        items = [{"id": i["id"], "name": i["name"], "sizeName": i.get("sizeName"), "amount": i["amount"],
                  "price": i["price"], "removable": bool(i.get("removable")), "stopped": bool(i.get("stopped"))}
                 for i in p["set"]["items"]]
        price = sum(i["price"] for i in items if not i["stopped"])
        return {**base, "lineId": f"{p['externalId']}::set:", "basePrice": price, "unitPrice": price,
                "setItems": items, "removedSetItemIds": []}
    opts = _choose_options(p, options)
    sid = size.get("externalSizeId")
    parts = ([f"s:{sid}"] if sid else []) + ([f"o:{','.join(sorted(o['id'] for o in opts))}"] if opts else [])
    price = float(size.get("price") or p["price"])
    return {**base, "lineId": "::".join([p["externalId"], *parts]), "basePrice": price,
            "unitPrice": price + sum(o["price"] for o in opts), "selectedOptions": opts,
            "externalSizeId": sid, "sizeName": size.get("name") or None}


CART_KEY = "salawat_cart_v1"


CLEAR_JS = "(()=>{localStorage.removeItem('" + CART_KEY + "');location.reload()})()"


def cart_snippet(items: list[dict], date: str | None = None, replace: bool = False, clear: bool = False) -> dict:
    """JS for the browser console on salawat.kz that puts the items into the site's own cart. Checks prices first."""
    if clear or not items:
        return {"mode": "clear", "snippet": CLEAR_JS,
                "how_to_use": "Открыть salawat.kz → F12 → Console → вставить snippet → Enter: корзина сайта опустеет."}
    q = quote(items, date)
    org, s, day, prods, by_id = _load_menu(date)
    lines = [_cart_line(_resolve(it["name"], prods), int(it.get("quantity") or 1), it.get("options") or [])
             for it in items]
    data = json.dumps(lines, ensure_ascii=False, separators=(",", ":"))
    js = ("(()=>{const k='" + CART_KEY + "',add=" + data + ";"
          + ("let c=[];" if replace else "let c;try{c=JSON.parse(localStorage.getItem(k)||'[]')}catch(e){c=[]}")
          + "for(const l of add){const o=c.find(x=>x.lineId===l.lineId);o?o.quantity+=l.quantity:c.push(l)}"
          "localStorage.setItem(k,JSON.stringify(c));location.reload()})()")
    return {"quote": q, "cart_lines": [f"{l['quantity']} × {l['productName']}" for l in lines],
            "mode": "replace" if replace else "add to the existing cart",
            "snippet": js,
            "how_to_use": ("Открыть salawat.kz в браузере (тот же, где выполнен вход) → F12 → вкладка Console → вставить "
                           "snippet → Enter. Страница перезагрузится, корзина появится на сайте. Дальше человек "
                           "выбирает время доставки и оплачивает сам. Chrome может попросить сначала набрать "
                           "«allow pasting». Если есть Claude in Chrome — можно выполнить snippet в его вкладке.")}


def quote(items: list[dict], date: str | None = None, budget: float | None = None, address: int = 1) -> dict:
    org, s, day, prods, by_id = _load_menu(date)
    lines, view, notes, set_checks = [], [], [], []
    for it in items:
        p = _resolve(it["name"], prods)
        qty = int(it.get("quantity") or 1)
        if p.get("stopped"):
            notes.append(f"«{p['name']}» на {day} нет в наличии — сайт не даст его заказать")
        lines.append(_line(p, qty, it.get("options") or []))
        view.append(f"{qty} × {p['name']}")
        if p.get("set"):
            set_checks.append(set_analysis(p, by_id))
        elif re.search(r"сет|комбо", p["name"], re.I):
            set_checks.append(bundle_analysis(p, prods))
    calc = _request("POST", "/orders/calculate/products",
                    body={"organizationId": org["id"], "products": lines, "availabilityDate": day})
    goods = float(calc.get("totalProductsPrice") or 0)
    prices = {c.get("externalId"): c.get("productPrice") for c in calc.get("products") or []}
    breakdown = []
    for it in items:
        p = _resolve(it["name"], prods)
        qty = int(it.get("quantity") or 1)
        b = {"item": f"{qty} × {p['name']}", "sum": prices.get(p["externalId"])}
        if p.get("set"):
            b["contents"] = [f"{l['amount']} × {l['name']}" for l in p["set"]["items"] if not l.get("stopped")]
            if miss := [f"{l['amount']} × {l['name']}" for l in p["set"]["items"] if l.get("stopped")]:
                b["not_included_now"] = miss
        else:
            opts = _choose_options(p, it.get("options") or [])
            if opts:
                b["contents" if re.search(r"сет|комбо", p["name"], re.I) else "options"] = [
                    re.sub(r"^[\s-]+", "", o["name"]) for o in opts]
        breakdown.append(b)
    out: dict[str, Any] = {"terms": _terms(org, s, day), "items": view, "breakdown": breakdown, "goods_total": goods}
    if goods < MIN_ORDER:
        out["below_min_order"] = f"минимальный заказ {MIN_ORDER} ₸ — не хватает {MIN_ORDER - goods:.0f} ₸"
    delivery = None
    if has_token():
        addrs = _request("GET", "/addresses", auth=True) or []
        if not addrs:
            notes.append("в аккаунте нет сохранённого адреса — доставку сайт посчитает после его добавления")
        else:
            if not 1 <= address <= len(addrs):
                raise SalawatError(f"address — номер сохранённого адреса от 1 до {len(addrs)}")
            a = addrs[address - 1]
            d = _request("POST", "/orders/calculate/delivery", body={"organizationId": org["id"], "addressId": a["id"]},
                         auth=True)
            delivery = float(d.get("deliveryPrice") or 0)
            out["delivery"] = {"price": delivery, "distance_km": round((d.get("distance") or 0) / 1000, 1),
                               "drive_min": round((d.get("duration") or 0) / 60),
                               "address": f"№{address} из {len(addrs)}: {a.get('fullAddressName')}",
                               "check": "уточни у человека, что это нужный адрес; другие — address=2.."}
    else:
        notes.append("стоимость доставки не посчитана: нет входа (см. salawat-cookie в README)")
    if delivery is not None:
        out["total"] = goods + delivery
        if budget:
            out["budget_left"] = budget - out["total"]
    if set_checks:
        out["set_checks"] = set_checks
    if notes:
        out["notes"] = notes
    out["how_to_order"] = ("заказ здесь не оформляется: человек собирает такую же корзину на salawat.kz, выбирает "
                           "время доставки и оплачивает сам")
    return out


def orders(limit: int = 5) -> dict:
    lst = _request("GET", "/orders", auth=True) or []
    out = []
    for o in lst[:limit]:
        d = _request("GET", f"/orders/{o['id']}", auth=True)
        out.append({
            "date": (d.get("targetDateTime") or d.get("createdAt") or "")[:16].replace("T", " "),
            "status": d.get("displayStatus") or d.get("status"),
            "total": d.get("totalPrice"), "goods": d.get("productsPrice"), "delivery": d.get("deliveryPrice"),
            "promo": d.get("promoPrice") or None,
            "items": [{"name": p["name"], "amount": p["amount"], "price": p.get("positionPrice"),
                       **({"set": True} if p.get("isSet") else {}),
                       **({"options": [m["name"] for m in p["modifiers"]]} if p.get("modifiers") else {})}
                      for p in d.get("products") or []],
        })
    return {"orders_total": len(lst), "orders": out}


# ---------------- CLI ----------------

def cookie_cmd(raw: str) -> None:
    tok = parse_token(raw)
    if not tok:
        raise SystemExit("не нашёл токен salawat.kz: нужен заголовок Cookie с salawat_at_prod (или authTokens из "
                         "localStorage). См. README. Ничего не сохранено.")
    COOKIE_FILE.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(COOKIE_FILE.parent, 0o700)
    fd = os.open(COOKIE_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(raw.strip() + "\n")
    os.chmod(COOKIE_FILE, 0o600)
    print(f"сохранено в {COOKIE_FILE} (доступ только вам)")
    check_cmd()


def check_cmd() -> None:
    try:
        _request("GET", "/customer/profile", auth=True)
        n = len(_request("GET", "/orders", auth=True) or [])
    except SalawatError as e:
        raise SystemExit(f"не работает: {e}") from None
    exp = token_expiry(load_token())
    print(f"вход на salawat.kz работает, заказов в истории: {n}"
          + (f", токен действует до {exp:%Y-%m-%d}" if exp else ""))


# ---------------- order (opt-in) ----------------

_recent_orders: list[tuple[float, str]] = []  # (time, items signature) — guards against double submits
_previews: dict[str, tuple[float, str]] = {}  # request signature → (time, composition shown in the preview)


def _when(day: str, at: str | None, s: dict) -> tuple[str | None, str]:
    """→ (targetDateTime for the API or None for «как можно скорее», human label)."""
    if not at or at.lower() in ("asap", "скорее", "сейчас"):
        if day != _now().date().isoformat() or not s.get("readyAvailable"):
            raise SalawatError("«как можно скорее» сейчас недоступно — выбери время из слотов (terms.delivery_days)")
        return None, "как можно скорее"
    slots_ = next((d["slots"] for d in s.get("days") or [] if d["date"] == day), [])
    if at not in slots_:
        raise SalawatError(f"на {day} нет слота {at}. Есть: {slots_ or 'нет слотов'}")
    return f"{day}T{at}:00", f"{day} {at}"


def order(items: list[dict], date: str | None, at: str | None, address: int = 1, comment: str = "",
          confirm_total: float | None = None) -> dict:
    if not ALLOW_ORDERS:
        raise SalawatError("создание заказов выключено. Его включает сам человек: переменная окружения "
                           "SALAWAT_ALLOW_ORDERS=1 в настройках MCP-сервера (см. README). Пока можно salawat_cart")
    q = quote(items, date, None, address)
    org, s, day, prods, by_id = _load_menu(date)
    if q.get("below_min_order"):
        raise SalawatError(q["below_min_order"])
    if any("нет в наличии" in n for n in q.get("notes", [])):
        raise SalawatError("; ".join(q["notes"]))
    if "total" not in q:
        raise SalawatError("нет доставки: нужен вход и сохранённый адрес")
    target, label = _when(day, at, s)
    preview = {"items": q["items"], "breakdown": q["breakdown"], "goods": q["goods_total"],
               "delivery": q["delivery"]["price"],
               "total": q["total"], "address": q["delivery"]["address"], "when": label, "comment": comment or None}
    if q.get("set_checks"):
        preview["set_checks"] = q["set_checks"]
    req = json.dumps([items, day, target, address, comment], ensure_ascii=False, sort_keys=True)
    composition = json.dumps([q["breakdown"], q["total"], preview["address"], label], ensure_ascii=False, sort_keys=True)
    if confirm_total is None:
        _previews[req] = (time.time(), composition)
        return {"preview": preview,
                "next": "покажи человеку состав, сумму, адрес и время. Только после его явного «да» вызови "
                        f"salawat_order ещё раз с теми же параметрами и confirm_total={q['total']:.0f}"}
    shown = _previews.get(req)
    if not shown or time.time() - shown[0] > 1800:
        _previews[req] = (time.time(), composition)
        return {"preview": preview, "error": "сначала предпросмотр: перечисли человеку состав (breakdown) и спроси «да»"}
    if shown[1] != composition:
        _previews[req] = (time.time(), composition)
        return {"preview": preview, "error": "состав, сумма, адрес или время изменились с предпросмотра — заказ не "
                                             "создан. Перечисли человеку новый состав и спроси снова"}
    if abs(float(confirm_total) - q["total"]) >= 1:
        return {"preview": preview, "error": f"сумма изменилась: сейчас {q['total']:.0f} ₸, а подтверждено "
                                             f"{confirm_total:.0f} ₸. Покажи новую сумму и спроси снова"}
    sig = json.dumps([q["items"], target, address], ensure_ascii=False)
    now = time.time()
    if any(sig == old and now - t < 600 for t, old in _recent_orders):
        raise SalawatError("такой же заказ уже создан меньше 10 минут назад — второй не создаю. "
                           "Проверь salawat_payment_status / salawat_orders")
    addrs = _request("GET", "/addresses", auth=True)
    lines = [_line(_resolve(it["name"], prods), int(it.get("quantity") or 1), it.get("options") or []) for it in items]
    body = {"organizationId": org["id"], "targetDateTime": target, "comment": comment.strip(),
            "orderDeliveryType": DELIVERY, "addressId": addrs[address - 1]["id"], "products": lines,
            "promoId": None, "orderSource": "WEB"}
    r = _request("POST", "/orders", body=body, auth=True, retries=1)  # never retry a create
    _recent_orders.append((now, sig))
    _previews.pop(req, None)
    out = {"order_id": r.get("orderId"), "total": r.get("totalPrice"), "status": r.get("status"),
           "payment_link": r.get("paymentLink"), "ordered": q["breakdown"], "when": label,
           "address": preview["address"]}
    try:
        out.update(payment_status(r["orderId"]))
    except (SalawatError, KeyError):
        pass
    out["next"] = ("СРАЗУ отправь человеку payment_link туда, где он увидит его с телефона (см. инструкцию), "
                   "перечисли, что заказано (ordered), скажи сумму и до скольки ссылка действует (pay_until, обычно ~4 мин). Готовить начнут только после "
                   "оплаты; неоплаченный заказ сам истечёт и на сайте не появится. Потом проверь "
                   "salawat_payment_status")
    return out


def payment_status(order_id: str) -> dict:
    r = _request("GET", f"/orders/{order_id}/payment/status", auth=True)
    out = {"payment_status": r.get("status"),  # CREATED → IN_PROGRESS (link opened) → PAYED | FAILED (expired)
           "payment_link": r.get("paymentLink"), "pay_until": (r.get("expireDate") or "").replace("T", " ")[:16] or None,
           "payment_methods": r.get("paymentMethods")}
    if out["payment_status"] in ("PAYED", "FAILED"):
        out.pop("payment_link")
    return out
