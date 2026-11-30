"""Personal delivery-time history: what was promised vs how long it really took, per place.

Stored locally in <data dir>/deliveries.json (never sent anywhere). No background polling:
- cart_add remembers the ETA the catalog showed when the place was picked;
- track_orders records Yandex's promise for active orders (original deliveryTime + current window);
- delivery_stats backfills actual durations from order history (order created → receipt time).
"""
from __future__ import annotations

import json
import re
import statistics as st
import threading
from datetime import datetime, timedelta
from pathlib import Path

from . import api

_lock = threading.Lock()
_cache: dict = {}


def _file() -> Path:
    from .export import DATA_DIR
    return DATA_DIR / "deliveries.json"


def load() -> dict:
    f = _file()
    if not f.exists():
        return {"orders": {}, "carts": []}
    m = f.stat().st_mtime
    if _cache.get("mtime") != m:
        _cache.update(mtime=m, data=json.loads(f.read_text()))
    return _cache["data"]


def save(data: dict):
    f = _file()
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1))
    tmp.replace(f)


def _key(name: str | None) -> str:
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def _now() -> datetime:
    return datetime.now().astimezone()


# ---------------- recording ----------------

def remember_cart(place_slug: str, lat, lon):
    """Called by cart_add: remember which ETA the catalog showed for this place right now (cached, ~free)."""
    p = next((p for p in api.catalog(lat, lon, full=False) if p["place_slug"] == place_slug), None)
    with _lock:
        data = load()
        data.setdefault("carts", []).append({"at": _now().isoformat(timespec="seconds"), "place_slug": place_slug,
                                             "place": p["name"] if p else None,
                                             "eta_shown": p["eta"] if p else None,
                                             "eta_shown_max": p["eta_max"] if p else None})
        data["carts"] = data["carts"][-200:]
        save(data)


def _parse_ru(s: str | None) -> datetime | None:
    """'20.11.2026 в 22:53' → datetime (local)."""
    m = re.search(r"(\d{2})\.(\d{2})\.(\d{4})\D+(\d{1,2}):(\d{2})", s or "")
    if not m:
        return None
    d, mo, y, h, mi = map(int, m.groups())
    return datetime(y, mo, d, h, mi).astimezone()


def _iso(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        return datetime.fromisoformat(re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", s))
    except ValueError:
        return None


def _minutes(a: datetime | None, b: datetime | None) -> int | None:
    return round((b - a).total_seconds() / 60) if a and b else None


def track_orders() -> dict:
    """Active orders: status, Yandex's promise and current window; records the promise locally."""
    hdr = {"Cookie": api.load_cookie(), "Origin": api.HOST, "Referer": f"{api.HOST}/ru-kz/"}
    d = api.HTTP.request("GET", "/api/v2/orders/tracking", headers=hdr)
    tracked = (d.get("payload") or {}).get("trackedOrders") or []
    now = _now()
    out = []
    with _lock:
        data = load()
        for t in tracked:
            o = t.get("order") or {}
            nr = o.get("orderNr")
            if not nr:
                continue
            place = t.get("place") or {}
            created = _iso(t.get("createdAt"))
            promised = _iso(o.get("deliveryTime"))
            rec = data["orders"].setdefault(nr, {})
            rec.setdefault("place", place.get("name"))
            rec.setdefault("place_slug", place.get("placeSlug"))
            rec.setdefault("created_at", created.isoformat() if created else None)
            if promised and "promised_at" not in rec:
                rec["promised_at"] = promised.isoformat()
                rec["promised_min"] = _minutes(created, promised)
            rec.setdefault("windows", [])
            if t.get("title") and (not rec["windows"] or rec["windows"][-1]["text"] != t["title"]):
                rec["windows"].append({"seen_at": now.isoformat(timespec="seconds"), "text": t["title"]})
            _link_cart(data, nr, rec)
            out.append({"order_nr": nr, "place": place.get("name"), "status": t.get("status"),
                        "now_says": t.get("title"), "detail": t.get("description"),
                        "ordered_at": created.strftime("%H:%M") if created else None,
                        "originally_promised": promised.strftime("%H:%M") if promised else None,
                        "minutes_since_order": _minutes(created, now),
                        "catalog_eta_when_picked": rec.get("eta_shown")})
        save(data)
    return {"now": now.strftime("%H:%M"), "active": out,
            "note": None if out else "активных заказов нет"}


def _link_cart(data: dict, nr: str, rec: dict):
    """Attach the catalog ETA seen at cart time: same place, cart within 3 h before the order."""
    if rec.get("eta_shown") or not rec.get("created_at"):
        return
    created = datetime.fromisoformat(rec["created_at"])
    for c in reversed(data.get("carts", [])):
        at = datetime.fromisoformat(c["at"])
        same = (c.get("place_slug") and c["place_slug"] == rec.get("place_slug")) or \
               (c.get("place") and _key(c["place"]) == _key(rec.get("place")))
        if same and timedelta(0) <= created - at <= timedelta(hours=3):
            rec["eta_shown"], rec["eta_shown_max"] = c.get("eta_shown"), c.get("eta_shown_max")
            return


def backfill(pages: int = 3) -> dict:
    """Actual delivery durations for delivered orders not yet known (one request per new order)."""
    hdr = {"Cookie": api.load_cookie(), "Origin": api.HOST, "Referer": f"{api.HOST}/ru-kz/orders"}
    new = 0
    with _lock:
        data = load()
        for o in api.my_orders_raw(pages):
            nr = o.get("order_nr")
            g = (o.get("widgets") or {}).get("general") or {}
            status = ((g.get("status") or {}).get("text") or "").lower()
            rec = data["orders"].setdefault(nr, {})
            rec.setdefault("place", g.get("name"))
            if "доставлен" not in status or rec.get("actual_min") is not None:
                continue
            det = api.HTTP.request("POST", "/eats/v1/orders-info/v1/desktop/order-details", {"order_nr": nr},
                                   headers=hdr, cache=True)
            h = (det.get("order") or {}).get("header") or {}
            created = _parse_ru(h.get("created_at"))
            receipts = [_parse_ru(r.get("text")) for r in (h.get("receipts") or {}).get("receipts", [])]
            receipts = [r for r in receipts if r and created and r > created]
            if not created or not receipts:
                continue
            done = min(receipts)
            rec.setdefault("created_at", created.isoformat())
            rec["delivered_at"] = done.isoformat()
            rec["actual_min"] = _minutes(created, done)
            rec["actual_source"] = "receipt"
            _link_cart(data, nr, rec)
            new += 1
        save(data)
    return {"new_orders_measured": new, **stats()}


# ---------------- reading ----------------

def stats() -> dict:
    data = load()
    by_place: dict[str, list[dict]] = {}
    for nr, r in data["orders"].items():
        if r.get("actual_min") is not None and 5 <= r["actual_min"] <= 240:
            by_place.setdefault(r.get("place") or "?", []).append(r)
    places = []
    for name, rs in by_place.items():
        act = [r["actual_min"] for r in rs]
        late = [r["actual_min"] - r["eta_shown_max"] for r in rs if r.get("eta_shown_max")]
        late_p = [r["actual_min"] - r["promised_min"] for r in rs if r.get("promised_min")]
        places.append({"place": name, "orders": len(rs), "median_actual_min": round(st.median(act)),
                       "range_min": [min(act), max(act)],
                       "median_vs_catalog_max_min": round(st.median(late)) if late else None,
                       "median_vs_yandex_promise_min": round(st.median(late_p)) if late_p else None})
    places.sort(key=lambda p: -p["orders"])
    all_late = [r["actual_min"] - r["eta_shown_max"] for rs in by_place.values() for r in rs if r.get("eta_shown_max")]
    return {"places": places, "orders_measured": sum(p["orders"] for p in places),
            "overall_median_vs_catalog_max_min": round(st.median(all_late)) if all_late else None,
            "note": "фактическое время = от оформления до чека (чек пробивается при доставке)"}


def hint(place_name: str | None, eta_max: int | None = None) -> dict | None:
    """Personal ETA for a place, from local history only (no requests). None if no data."""
    try:
        s = stats()
    except Exception:  # noqa: BLE001 — history is optional
        return None
    p = next((p for p in s["places"] if _key(p["place"]) == _key(place_name)), None)
    if p:
        out = {"your_orders": p["orders"], "your_median_minutes": p["median_actual_min"],
               "your_range_minutes": p["range_min"]}
        if eta_max and p["median_vs_catalog_max_min"] is not None:
            out["expect_about_minutes"] = eta_max + p["median_vs_catalog_max_min"]
        return out
    if eta_max and s["overall_median_vs_catalog_max_min"] is not None and s["orders_measured"] >= 3:
        return {"expect_about_minutes": eta_max + s["overall_median_vs_catalog_max_min"],
                "basis": f"ваши заказы в среднем отличаются от каталога на "
                         f"{s['overall_median_vs_catalog_max_min']:+d} мин"}
    return None
