"""Whole-city export (CLI, slow on purpose) and analytics over it (fast MCP tools).

  yandex-eda-mcp export [--grid astana | --around] [--no-menus] [--out DIR]

Places: grid points × catalog sorts × quickfilters (one request shows only ~2/3 of places) → places.json.
Menus: one request per restaurant → menus/<slug>.json, then items.csv. Astana: ~1000 restaurants, ~20 min;
--around: only places that deliver to your address.
Resumable: menus younger than 24 h are skipped.
"""
from __future__ import annotations

import argparse
import csv
import difflib
import json
import os
import re
import statistics as st
import sys
import time
from datetime import datetime
from pathlib import Path

from . import api
from .rules import ACCESSORY, classify, matches_style, style_group

DATA_DIR = Path(os.environ.get("YANDEX_EDA_DATA_DIR", Path.home() / ".local" / "share" / "yandex-eda")).expanduser()

GRIDS = {"astana": [(lat, lon) for lat in (51.07, 51.11, 51.15, 51.19) for lon in (71.35, 71.42, 71.49, 71.56)]}
FIELDS = ["place_slug", "brand_slug", "place", "rating", "category", "name", "description", "price", "weight",
          "grams", "price_per_100g", "available", "group", "dish_like_pct", "dish_votes",
          "kcal", "protein", "fat", "carbs", "required_options"]


def _log(*a):
    print(*a, file=sys.stderr, flush=True)


def export(points, out: Path, menus: bool = True):
    out.mkdir(parents=True, exist_ok=True)
    places: dict[str, dict] = {}
    for i, (lat, lon) in enumerate(points, 1):
        before = len(places)
        # full union on purpose: one request shows ~2/3 of places (closed ones are cut), sorts and
        # quickfilters add the rest (~40 requests per point, measured 357 → 539)
        for p in api.catalog(lat, lon, full=True):
            rec = places.setdefault(p["place_slug"], {k: p[k] for k in ("place_slug", "name", "brand_slug",
                                                                          "business", "rating")})
            rec.setdefault("points", []).append([lat, lon])
        _log(f"точка {i}/{len(points)}: всего мест {len(places)} (+{len(places) - before})")
    (out / "places.json").write_text(json.dumps(places, ensure_ascii=False, indent=1))
    if not menus:
        return
    mdir = out / "menus"
    mdir.mkdir(exist_ok=True)
    rest = [p for p in places.values() if p["business"] == "restaurant"]
    for i, p in enumerate(rest, 1):
        f = mdir / f"{p['place_slug']}.json"
        if f.exists() and time.time() - f.stat().st_mtime < 86400:
            continue
        lat, lon = p["points"][0]
        try:
            f.write_text(json.dumps(api.menu_raw(p["place_slug"], lat, lon), ensure_ascii=False))
        except api.EdaError as e:
            _log(f"  ! {p['name']}: {e}")
        if i % 25 == 0:
            _log(f"меню {i}/{len(rest)}")
    build_items(out)


_STARCHY = re.compile(r"пицц|паст[аы]|спагет|ролл|маки|суши|булгур|\bрис|плов|киноа|лапш|удон|хлеб|лепеш|лаваш|"
                      r"кускус|греч|картоф|пюре|блин|пельмен|манты|вареник|бургер|сэндвич|шаурм|донер", re.I)


def _plausible(name: str, k: dict) -> bool:
    """Restaurants often fill nutrients per portion or by template; drop obviously wrong ones."""
    carbs, prot = k.get("carbs"), k.get("protein")
    if carbs is not None and carbs < 12 and _STARCHY.search(name):
        return False  # dough/grain dish with almost no carbs
    if prot is not None and prot > 35:
        return False  # more than dry chicken breast
    return True


def build_items(out: Path):
    places = json.loads((out / "places.json").read_text())
    n = 0
    with (out / "items.csv").open("w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        for f in sorted((out / "menus").glob("*.json")):
            p = places.get(f.stem, {})
            for cat in json.loads(f.read_text()).get("payload", {}).get("categories", []):
                for it in cat.get("items", []):
                    name = (it.get("name") or "").strip()
                    like, votes = api.dish_rating(it)
                    k = api.kbju(it) or {}
                    if k and not _plausible(name, k):
                        k = {}
                    w.writerow({"place_slug": f.stem, "brand_slug": p.get("brand_slug"), "place": p.get("name"),
                                "rating": p.get("rating"), "category": cat.get("name"), "name": name,
                                "description": (it.get("description") or "").strip().replace("\n", " ")[:300],
                                "price": api.num(it.get("price")), "weight": it.get("weight"),
                                "grams": api.grams(it.get("weight")),
                                "price_per_100g": api.per100(it.get("price"), it.get("weight")),
                                "available": it.get("available") is not False, "group": classify(name, cat.get("name")),
                                "dish_like_pct": like, "dish_votes": votes,
                                "kcal": k.get("kcal"), "protein": k.get("protein"), "fat": k.get("fat"),
                                "carbs": k.get("carbs"),
                                "required_options": "; ".join(g.get("name", "") for g in it.get("optionsGroups") or []
                                                              if g.get("required"))})
                    n += 1
    _log(f"{n} позиций → {out / 'items.csv'}")


# ---------------- analytics (MCP tools) ----------------

_cache: dict = {}


def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def load_items() -> list[dict]:
    f = DATA_DIR / "items.csv"
    if not f.exists():
        raise api.EdaError("выгрузки города нет. Запустите в терминале `yandex-eda-mcp export` "
                           "(~25 мин для Астаны), потом повторите.")
    mtime = f.stat().st_mtime
    if _cache.get("mtime") != mtime:
        rows = list(csv.DictReader(f.open()))
        for r in rows:
            for k in ("price", "grams", "price_per_100g", "dish_like_pct", "dish_votes", "kcal", "protein", "fat",
                      "carbs"):
                r[k] = _f(r[k])
            r["rating_f"] = _f(r["rating"]) or 0.0
        _cache.update(mtime=mtime, rows=rows)
    return _cache["rows"]


def status() -> dict:
    f = DATA_DIR / "items.csv"
    if not f.exists():
        return {"exported": False, "dir": str(DATA_DIR),
                "how": "в терминале: yandex-eda-mcp export (Астана ~25 мин; --no-menus — только список мест, ~5 мин)"}
    rows = load_items()
    return {"exported": True, "dir": str(DATA_DIR),
            "date": datetime.fromtimestamp(f.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
            "places": len({r["place_slug"] for r in rows}), "items": len(rows),
            "with_nutrients": sum(r["kcal"] is not None for r in rows),
            "groups": sorted({r["group"] for r in rows if r["group"]})}


def best_deals(pattern: str | None, exclude: str | None, group: str | None, style: str | None,
               min_rating: float, min_grams: float, max_kcal: float | None, min_protein: float | None,
               sort: str, limit: int, open_near_me: tuple[float, float] | None) -> dict:
    rows = load_items()
    inc = api.rx(pattern)
    exc = api.rx(exclude, "exclude")
    near = None
    if open_near_me:
        near = {p["place_slug"]: p for p in api.catalog_smart(*open_near_me) if p["open"]}
    sel = []
    for r in rows:
        if r["available"] == "False" or not r["price"]:
            continue
        if inc and not inc.search(r["name"]) or exc and exc.search(r["name"]):
            continue
        if group and r["group"] != group:
            continue
        if style and not matches_style(r["name"], style):
            continue
        if r["rating_f"] < min_rating:
            continue
        if max_kcal is not None and (r["kcal"] is None or r["kcal"] > max_kcal):
            continue
        if min_protein is not None and (r["protein"] is None or r["protein"] < min_protein
                                        or r["group"] in ("Напитки", "Десерты", "Соусы")):
            continue  # "20 g protein" smoothies are data errors from the place
        if sort == "price_per_100g" and (not r["grams"] or r["grams"] < min_grams or not r["price_per_100g"]):
            continue
        if near is not None and r["place_slug"] not in near:
            continue
        sel.append(r)
    keys = {"price_per_100g": lambda r: r["price_per_100g"], "price": lambda r: r["price"],
            "dish_rating": lambda r: -((r["dish_like_pct"] or 0) * min(r["dish_votes"] or 0, 20)),
            "protein_per_tenge": lambda r: -((r["protein"] or 0) * (r["grams"] or 0) / 100 / r["price"])}
    sel.sort(key=keys.get(sort, keys["price_per_100g"]))
    p100 = [r["price_per_100g"] for r in sel if r["price_per_100g"]]
    seen, uniq = set(), []
    for r in sel:  # chains have one row per branch
        key = ((r["place"] or "").lower(), r["name"].lower(), r["price"])
        if key not in seen:
            seen.add(key)
            uniq.append(r)
    out = []
    for r in uniq[:limit]:
        d = {k: r[k] for k in ("place", "place_slug", "brand_slug", "rating", "name", "price", "weight",
                               "price_per_100g", "group") if r[k] not in (None, "")}
        if r["dish_votes"]:
            d["dish_rating"] = f"{r['dish_like_pct']:.0f}% ({r['dish_votes']:.0f})"
        if r["kcal"] is not None:
            d["per_100g"] = {k: r[k] for k in ("kcal", "protein", "fat", "carbs")}
        if style in ("stolovaya", "healthy"):
            d["style_group"] = style_group(r["name"], style)
        if near is not None:
            d["eta"] = near[r["place_slug"]]["eta"]
        out.append(d)
    return {"export_date": status()["date"], "matched": len(sel),
            "median_price_per_100g": round(st.median(p100)) if p100 else None, "items": out,
            "note": "цены из выгрузки — перед заказом проверь живое меню (menu) и условия (place_terms)"}


def order_value(pages: int) -> dict:
    """Compare what the user paid per 100 g with the market for the same dish group (export)."""
    rows = load_items()
    by_place: dict[str, list[dict]] = {}
    for r in rows:
        by_place.setdefault((r["place"] or "").lower(), []).append(r)
    market: dict[str, list[float]] = {}
    for r in rows:
        if r["group"] and r["price_per_100g"] and r["grams"] and r["grams"] >= 80 and r["rating_f"] >= 4.6:
            market.setdefault(r["group"], []).append(r["price_per_100g"])
    for v in market.values():
        v.sort()
    out, spent = [], 0.0
    for o in api.my_orders_raw(pages):
        g = (o.get("widgets") or {}).get("general") or {}
        if "отмен" in ((g.get("status") or {}).get("text") or "").lower():
            continue
        place = g.get("name") or ""
        spent += api.num(g.get("cost_value"))
        menu = {m["name"]: m for m in by_place.get(place.lower(), [])}
        for it in api.order_items(o["order_nr"]):
            unit = it["paid"] / it["quantity"] if it["quantity"] > 1 else it["paid"]
            m = difflib.get_close_matches(it["name"], list(menu), n=1, cutoff=0.75)
            ref = menu[m[0]] if m else None
            grp = classify(it["name"], ref["category"] if ref else None)
            rec = {"date": g.get("date"), "place": place, "name": it["name"], "paid_each": unit}
            if ref and ref["grams"] and ref["grams"] >= 80:
                rec["price_per_100g"] = round(unit / ref["grams"] * 100)
                vals = market.get(grp)
                if vals:
                    rec["group"] = grp
                    rec["market_median_per_100g"] = round(st.median(vals))
                    rec["cheaper_than_pct_of_market"] = round(100 * sum(v > rec["price_per_100g"] for v in vals)
                                                              / len(vals))
            out.append(rec)
    return {"spent_total": spent, "items": out,
            "note": "рынок — места с рейтингом ≥4.6 из выгрузки по всему городу; блюда без веса не сравниваются"}


# ---------------- CLI ----------------

def _read_input(args) -> str:
    """Secret text from --file, stdin or the clipboard (never echoed)."""
    import subprocess
    if args.file:
        return Path(args.file).read_text()
    if not sys.stdin.isatty():
        return sys.stdin.read()
    for cmd in (["pbpaste"], ["wl-paste", "--no-newline"], ["xclip", "-selection", "clipboard", "-o"],
                ["xsel", "--clipboard", "--output"],
                ["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"]):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, check=True, encoding="utf-8").stdout
        except (OSError, subprocess.CalledProcessError):
            continue
    raise SystemExit("буфер обмена недоступен: передайте куку через stdin или --file") from None


def cookie_cmd(args):
    raw = _read_input(args)
    raw = raw.strip()
    if raw.lower().startswith("cookie:"):
        raw = raw[7:].strip()
    if "eda_web=" not in raw or "Session_id=" not in raw:
        raise SystemExit("это не похоже на куку eda.yandex.kz (нет eda_web или Session_id). "
                         "Скопируйте значение заголовка Cookie целиком — см. README. Ничего не сохранено.")
    api.COOKIE_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(api.COOKIE_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(raw + "\n")
    os.chmod(api.COOKIE_FILE, 0o600)
    print(f"сохранено в {api.COOKIE_FILE} (доступ только вам)")
    check_cmd(None)


def check_cmd(_args):
    try:
        app = api.cookie_app()
        orders = api.my_orders_raw(1)
    except api.EdaError as e:
        raise SystemExit(f"не работает: {e}") from None
    print(f"кука работает: адрес доставки выбран ({'да' if app.get('lat') else 'нет'}), "
          f"заказов на первой странице истории: {len(orders)}")


def cli(argv: list[str]):
    ap = argparse.ArgumentParser(prog="yandex-eda-mcp", description="MCP-сервер Яндекс Еды. Без команды — запуск сервера.")
    sub = ap.add_subparsers(dest="cmd")
    e = sub.add_parser("export", help="выгрузить рестораны и меню города (медленно)")
    e.add_argument("--grid", default="astana", choices=sorted(GRIDS))
    e.add_argument("--around", action="store_true", help="сетка 3×3 (~±4 км) вокруг адреса из куки вместо города")
    e.add_argument("--no-menus", action="store_true", help="только список мест (~5 мин)")
    e.add_argument("--out", type=Path, default=DATA_DIR)
    c = sub.add_parser("cookie", help="сохранить куку из буфера обмена (или stdin / --file)")
    c.add_argument("--file")
    sub.add_parser("check", help="проверить, что кука работает")
    sc = sub.add_parser("salawat-cookie", help="salawat.kz: сохранить куку входа из буфера обмена (или stdin / --file)")
    sc.add_argument("--file")
    sub.add_parser("salawat-check", help="salawat.kz: проверить вход")
    a = ap.parse_args(argv)
    if a.cmd == "export":
        if a.around:
            la, lo = api.resolve_location(None, None)
            pts = [(la + dy, lo + dx) for dy in (-0.04, 0, 0.04) for dx in (-0.06, 0, 0.06)]
        else:
            pts = GRIDS[a.grid]
        _log(f"выгрузка: {len(pts)} точек → {a.out}. Запросы идут раз в {api.DELAY} с, это надолго.")
        export(pts, a.out, menus=not a.no_menus)
    elif a.cmd == "cookie":
        cookie_cmd(a)
    elif a.cmd == "check":
        check_cmd(a)
    elif a.cmd == "salawat-cookie":
        from . import salawat
        salawat.cookie_cmd(_read_input(a))
    elif a.cmd == "salawat-check":
        from . import salawat
        salawat.check_cmd()
