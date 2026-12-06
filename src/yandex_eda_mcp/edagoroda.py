"""Еда Города (edagoroda.kz) — сеть кафе домашней кухни в Астане, свой сайт на Tilda.

Меню — публичный каталог Tilda Store (без входа). Корзина сайта живёт в localStorage браузера, поэтому
корзину мы не создаём на сервере, а отдаём JS-сниппет для консоли (как у Salawat). Заказ не отправляется:
оформление требует входа в аккаунт сайта, после отправки на номер приходит счёт Kaspi — это делает человек.
"""
from __future__ import annotations

import html
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from mcp.server.mcpserver.exceptions import ToolError

SITE = "https://www.edagoroda.kz"
STORE = "https://store.tildaapi.pro/api/getproductslist/"  # .com answers {"redirectto": "pro"}
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/142.0 Safari/537.36")
PARTS = {  # storepartuid, recid, page — from the site's HTML (Dec 2026)
    "main": ("977158589479", "258099048", "/"),
    "lunch": ("521835782941", "723228884", "/lunchmenu"),
}
# Delivery options of the site's order form (visible only after login; checked 2026-12-06)
DELIVERY = {
    "pickup": {"name": "Самовывоз", "price": 0, "note": "готово примерно через 25 минут"},
    "delivery": {"name": "Доставка обычных блюд", "price": 990, "note": "примерно 1 час; не для обедов"},
    "lunch": {"name": "Доставка обеда", "price": 1290, "note": "только по будням с 12 до 16"},
}
SITE_HOURS = (10, 22)  # site orders; 22–10 only via Yandex/Wolt/Glovo
TZ = timezone(timedelta(hours=5))
CACHE_TTL = 600
_cache: dict[str, tuple[float, dict]] = {}


class EdaGorodaError(ToolError):
    pass


def _get_part(kind: str) -> dict:
    hit = _cache.get(kind)
    if hit and time.time() - hit[0] < CACHE_TTL:
        return hit[1]
    part, rec, page = PARTS[kind]
    q = urllib.parse.urlencode({"storepartuid": part, "recid": rec, "c": int(time.time()), "getparts": "true",
                                "getoptions": "true", "slice": 1, "size": 500})
    req = urllib.request.Request(f"{STORE}?{q}", headers={"User-Agent": UA, "Referer": SITE + page,
                                                         "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            d = json.loads(r.read().decode())
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise EdaGorodaError(f"edagoroda.kz: каталог недоступен ({e})") from e
    if "products" not in d:
        raise EdaGorodaError(f"edagoroda.kz: неожиданный ответ каталога {str(d)[:200]}")
    _cache[kind] = (time.time(), d)
    return d


def _price(s) -> float:
    try:
        return float(str(s).replace(" ", "").replace(",", "."))
    except ValueError:
        return 0.0


def _text(s: str | None) -> str:
    s = re.sub(r"<br\s*/?>", "\n", s or "", flags=re.I)
    return re.sub(r"\n{3,}", "\n\n", html.unescape(re.sub(r"<[^>]+>", "", s))).strip()


def _img(p: dict) -> str | None:
    try:
        g = json.loads(p.get("gallery") or "[]")
        return g[0]["img"] if g else None
    except (ValueError, KeyError, IndexError, TypeError):
        return None


def _options(p: dict) -> list[dict]:
    try:
        return [{"option": o["title"], "values": o.get("values", [])} for o in json.loads(p.get("json_options") or "[]")]
    except (ValueError, TypeError, KeyError):
        return []


def products() -> list[dict]:
    """All products of both store parts, normalized."""
    out, seen = [], set()
    lunch_part = PARTS["lunch"][0]
    for kind in ("lunch", "main"):  # the main catalog also lists the lunches — keep the lunch copy
        d = _get_part(kind)
        parts = {str(x["uid"]): x["title"] for x in d.get("parts", [])}
        for p in d["products"]:
            uids = [str(u) for u in json.loads(p.get("partuids") or "[]")]
            if str(p["uid"]) in seen:
                continue
            seen.add(str(p["uid"]))
            pk = "lunch" if lunch_part in uids else kind
            cats = [parts[u] for u in uids if u in parts] or (["ОБЕДЫ"] if pk == "lunch" else [])
            out.append({"kind": pk, "uid": str(p["uid"]), "name": p["title"].strip(), "price": _price(p["price"]),
                        "category": ", ".join(c.capitalize() for c in cats), "part_uids": uids,
                        "descr": _text(p.get("descr")), "text": _text(p.get("text")), "img": _img(p),
                        "url": p.get("url"), "recid": PARTS[pk][1], "options": _options(p),
                        "editions": p.get("editions") or [], "available": p.get("quantity") not in ("0", 0)})
    return out


def _view(p: dict, full: bool) -> dict:
    v = {"name": p["name"], "price": p["price"], "category": p["category"]}
    if p["descr"]:
        v["descr"] = p["descr"] if full else p["descr"][:120]
    if p["options"]:
        prices = sorted({_price(e.get("price")) for e in p["editions"]} or {p["price"]})
        v["options"] = {o["option"]: o["values"] for o in p["options"]}
        if len(prices) > 1:
            v["price"] = f"{prices[0]:g}–{prices[-1]:g}"
            v["variant_prices"] = {" / ".join(str(e.get(o["option"])) for o in p["options"]): _price(e.get("price"))
                                   for e in p["editions"]}
    if full:
        if p["text"]:
            v["text"] = p["text"][:1500]
        v["photo"], v["url"] = p["img"], p["url"]
    if not p["available"]:
        v["available"] = False
    return {k: x for k, x in v.items() if x not in (None, "", [])}


def menu(grep: str | None = None, category: str | None = None, lunch: bool = False) -> dict:
    g = re.compile(grep, re.I) if grep else None
    c = re.compile(category, re.I) if category else None
    ps = [p for p in products() if (p["kind"] == "lunch") == lunch or g or c]
    cats: dict[str, int] = {}
    for p in ps:
        cats[p["category"]] = cats.get(p["category"], 0) + 1
    hits = [p for p in ps if (not g or g.search(p["name"]))
            and (not c or c.search(p["category"]))]
    full = bool(g or c or lunch) and len(hits) <= 40
    out = {"service": "Еда Города (edagoroda.kz) — не Яндекс",
           "prices_note": "в цену уже включено 10% за посуду и упаковку",
           "delivery": {k: f"{v['name']}: {v['price']} ₸ ({v['note']})" for k, v in DELIVERY.items()},
           "site_hours": f"заказ на сайте {SITE_HOURS[0]}:00–{SITE_HOURS[1]}:00; ночью — только Яндекс/Wolt/Glovo"}
    if not g and not c and not lunch:
        out.update({"categories": cats, "hint": "передай category (regex по категории) или grep; обеды — lunch=true"})
        return out
    out["items"] = [_view(p, full) for p in hits[:120]]
    if len(hits) > 120:
        out["truncated"] = f"{len(hits)} позиций, показано 120 — сузь grep/category"
    return out


def _resolve(name: str, ps: list[dict]) -> dict:
    n = name.strip().lower()
    exact = [p for p in ps if p["name"].lower() == n]
    if exact:
        return exact[0]
    part = [p for p in ps if n in p["name"].lower()]
    if len(part) == 1:
        return part[0]
    raise EdaGorodaError(f"«{name}»: " + ("нет такого блюда" if not part else
                         "подходит несколько: " + "; ".join(p["name"] for p in part[:8])) + " — возьми точное имя из menu")


def _edition(p: dict, options: list[str] | dict | None) -> dict | None:
    if not p["options"]:
        return None
    want = list(options.values()) if isinstance(options, dict) else list(options or [])
    want = [str(w).strip().lower() for w in want]
    eds = [e for e in p["editions"]
           if all(any(str(e.get(o["option"], "")).lower() == w for o in p["options"]) for w in want)]
    if not want or len(eds) != 1:
        choices = {o["option"]: o["values"] for o in p["options"]}
        if not want and len({_price(e.get("price")) for e in p["editions"]}) == 1 and len(p["editions"]) > 1:
            raise EdaGorodaError(f"«{p['name']}»: выбери варианты {choices}")
        if not want:
            raise EdaGorodaError(f"«{p['name']}»: нужен вариант, например {choices}")
        raise EdaGorodaError(f"«{p['name']}»: вариант {want} не найден или неоднозначен; есть {choices}")
    return eds[0]


def _line(it: dict, ps: list[dict]) -> dict:
    p = _resolve(it["name"], ps)
    qty = int(it.get("quantity") or 1)
    ed = _edition(p, it.get("options"))
    price = _price(ed["price"]) if ed else p["price"]
    line = {"name": p["name"], "price": price, "img": p["img"], "recid": p["recid"],
            "lid": str(ed["uid"]) if ed else p["uid"], "part_uids": p["part_uids"], "gen_uid": p["uid"],
            "url": p["url"], "sku": (ed or {}).get("sku", ""), "uid": str(ed["uid"]) if ed else p["uid"],
            "quantity": qty, "amount": price * qty}
    if ed:
        line["options"] = [{"option": o["option"], "variant": ed.get(o["option"])} for o in p["options"]]
    return {"line": line, "kind": p["kind"], "available": p["available"]}


def quote(items: list[dict], delivery: str | None = None, at: datetime | None = None) -> dict:
    q = _quote(items, delivery, at)
    q.pop("_lines")
    return {k: v for k, v in q.items() if v is not None}


def _quote(items: list[dict], delivery: str | None = None, at: datetime | None = None) -> dict:
    ps = products()
    lines = [_line(it, ps) for it in items]
    goods = sum(x["line"]["amount"] for x in lines)
    has_lunch = any(x["kind"] == "lunch" for x in lines)
    kind = delivery or ("lunch" if has_lunch else "delivery")
    if kind not in DELIVERY:
        raise EdaGorodaError(f"delivery: одно из {list(DELIVERY)}")
    now = at or datetime.now(TZ)
    notes = []
    if has_lunch and kind == "delivery":
        notes.append("в заказе обед — для него на сайте отдельный вариант доставки «для обеда» (1290 ₸)")
    if has_lunch and (now.weekday() >= 5 or not 12 <= now.hour < 16):
        notes.append("обеды заказываются только по будням с 12 до 16 — сейчас сайт их не примет")
    if has_lunch and len({x["kind"] for x in lines}) > 1:
        notes.append("в одной корзине обед и обычные блюда — уточни у кафе, как их доставят (вариант доставки один)")
    if not SITE_HOURS[0] <= now.hour < SITE_HOURS[1]:
        notes.append("сейчас сайт заказы не принимает (10–22); ночью — через Яндекс/Wolt/Glovo")
    for x in lines:
        if not x["available"]:
            notes.append(f"«{x['line']['name']}» помечено как недоступное")
    d = DELIVERY[kind]
    return {"service": "Еда Города (edagoroda.kz)",
            "items": [f"{x['line']['quantity']} × {x['line']['name']}"
                      + (f" ({', '.join(o['variant'] for o in x['line']['options'])})" if x['line'].get('options') else "")
                      + f" — {x['line']['amount']:g} ₸" for x in lines],
            "goods": goods, "delivery": {"type": d["name"], "price": d["price"], "note": d["note"]},
            "total": goods + d["price"],
            "payment": "после отправки заказа на номер приходит счёт Kaspi; готовить начинают после оплаты",
            "notes": notes or None,
            "compare_hint": ("в Яндексе те же блюда стоят столько же, но доставка 99–299 ₸ + сбор 8% (99–849 ₸) + "
                             "пакет; сайт выгоднее при самовывозе, на обедах и на крупных заказах"),
            "_lines": [x["line"] for x in lines]}


def cart_snippet(items: list[dict], delivery: str | None = None, clear: bool = False) -> dict:
    """JS for the browser console on edagoroda.kz that puts the items into the site's own cart (Tilda tcart)."""
    if clear or not items:
        js = ("(()=>{let t={};try{t=JSON.parse(localStorage.getItem('tcart')||'{}')}catch(e){}"
              "t.products=[];t.prodamount=0;t.amount=0;t.total=0;localStorage.setItem('tcart',JSON.stringify(t));"
              "location.reload()})()")
        return {"mode": "clear", "snippet": js,
                "how_to_use": "edagoroda.kz → F12 → Console → вставить → Enter: корзина сайта опустеет."}
    q = _quote(items, delivery)
    data = json.dumps(q.pop("_lines"), ensure_ascii=False, separators=(",", ":"))
    js = ("(()=>{if(typeof tcart__addProduct!=='function'){console.warn('Откройте главную страницу edagoroda.kz и повторите');return 'не та страница'}"
          "for(const p of " + data + "){p.ts=Math.floor(Date.now()/1e3);tcart__addProduct(p)}"
          "typeof tcart__openCart==='function'&&tcart__openCart();return 'в корзине'})()")
    return {"quote": q, "snippet": js,
            "how_to_use": ("Открыть https://www.edagoroda.kz (главную; вход в аккаунт сайта нужен для оформления) → "
                           "F12 → Console → вставить snippet → Enter. Блюда появятся в корзине сайта, корзина откроется. "
                           "Дальше человек сам выбирает доставку, вводит адрес и отправляет заказ, затем оплачивает "
                           "счёт Kaspi. Chrome может попросить сначала набрать «allow pasting». Если есть Claude in "
                           "Chrome — snippet можно выполнить в его вкладке, но кнопку «Заказать» жмёт человек.")}
