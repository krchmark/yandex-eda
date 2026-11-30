"""MCP server for Yandex Eda (eda.yandex.kz): find a dish nearby, compare, build the cart. Never pays."""
from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from . import api, export, history

INSTRUCTIONS = """\
Яндекс Еда (eda.yandex.kz, Казахстан) через неофициальный веб-API. Работает только локально: кука лежит на этом компьютере.

Жёсткие правила:
- Заказ НЕ оформляется и НЕ оплачивается: инструмента для этого нет, и обходных путей не ищи. Ты собираешь корзину,
  а оформляет и оплачивает заказ человек в приложении или на сайте (там 3-D Secure и СМС).
- Никогда не читай, не выводи и не пересылай файл с кукой (~/.config/eda/cookie). Сервер читает его сам.
- Адрес и история заказов пользователя — личные данные: никуда их не отправляй.

Сценарий «хочу X»:
1. Время закрытия: смотри minutes_until_close (минут до закрытия), а не только closes_at. «00:00 (02.12)» значит
   «до полуночи завтра», то есть место открыто. Яндекс перестаёт принимать заказы примерно за 30 минут до закрытия,
   поэтому такие места не предлагай.
2. find_dish(query="шашлык", pattern="шашл|люля|кебаб|корейк", exclude="донер|шаурм"). Подбирай синонимы в pattern.
   Если результатов мало, повтори с thorough=true: это медленнее, зато просматривает весь каталог.
3. Покажи 3–5 вариантов таблицей: место, блюдо, вес, цена, ₸/100 г, рейтинг (число оценок), сколько везут,
   до скольки открыто, доставка. Смотри на описание: вес шашлыка часто указан сырым, цена роллов бывает за 4 шт.
   Рейтинг по десяткам оценок ненадёжен. Дай одну рекомендацию с причиной и спроси, что брать.
4. menu(place_slug, category="Салаты|Гарниры") — гарниры и детали: что входит в блюдо (соус, лаваш), обязательные опции.
   Предложи уместный гарнир без навязывания.
   Перед корзиной можно вызвать quote: он покажет полную сумму и подскажет, если выгодно добавить что-то
   до порога доставки или доплаты за маленький заказ.
5. cart_add(place_slug, items=[{name, quantity, options}]) — имя блюда должно совпадать точно.
   Ответ cart_add содержит реальную сумму: товары, доставку и сервисный сбор (~8%, 99–849 ₸). Назови её
   и напомни, что оплатить нужно самому и до закрытия.

Другие сценарии:
- «Что поесть сегодня?» → meal_ideas (style: stolovaya / healthy / no_fastfood), а «как обычно» → my_orders.
- «Где хороший выбор X рядом» (места, которые специализируются на блюде: суши, хинкали, манты, пиццерии…) →
  find_dish с min_matches=8–10 и thorough=true. Пример для суши: pattern="ролл|маки|филадельф|калифорн|нигири",
  exclude="спринг|креп|блин".
- То, что продаётся штуками (роллы, манты, хинкали, пельмени), сравнивай по per_piece (цене за штуку), а не по цене
  позиции: бывают опции «4/8 шт», и ₸/100 г тогда врёт.
- «Где дешевле всего X по городу», ПП/КБЖУ, «как в столовой» → best_deals. Нужна выгрузка: проверь
  city_export_status. Если выгрузки нет, скажи человеку запустить `yandex-eda-mcp export` в терминале.
  Сам выгрузку не запускай.
- «Выгодно ли я заказываю?» → order_value (нужны выгрузка и кука).
- «Я в гостях / закажи на работу / на адрес X» → set_address("улица, дом" или название места) до поиска.
  Если адрес неоднозначный, покажи варианты и уточни. Напоминай, что при оплате в приложении нужно выбрать
  этот же адрес. your_delivery_history считается по домашним заказам — для другого адреса не опирайся на неё.
- Время доставки: если в результате есть your_delivery_history, называй и время Яндекса, и реальное по истории
  («Яндекс пишет 40–50, вам отсюда обычно везут ~58»). «Где мой заказ?» → track_orders.
  Если статистики ещё нет, один раз предложи delivery_stats.
- Если инструмент говорит, что кука устарела или её нет, объясни человеку: нужно скопировать заголовок Cookie
  с eda.yandex.kz и выполнить в терминале `yandex-eda-mcp cookie` (подробно в README).
"""

mcp = MCPServer("yandex-eda", instructions=INSTRUCTIONS)

RO = ToolAnnotations(read_only_hint=True, open_world_hint=True)
Lat = Annotated[float | None, Field(description="широта; обычно не нужна — адрес задаётся через set_address, "
                                                       "по умолчанию адрес с сайта (из куки)")]
Lon = Annotated[float | None, Field(description="долгота адреса")]


@mcp.tool(annotations=RO)
def find_dish(
    query: Annotated[str, Field(description="что ищем, как в поиске Яндекс Еды: «шашлык», «плов», «том ям». "
                                            "Именно query выбирает места (поиск Яндекса), а pattern только фильтрует "
                                            "блюда в них. Если ищешь несколько блюд, запускай по одному query на каждое "
                                            "или используй thorough=true")],
    pattern: Annotated[str | None, Field(description="regex по названиям блюд, например «шашл|люля|кебаб»; "
                                                     "по умолчанию — основа слова из query")] = None,
    exclude: Annotated[str | None, Field(description="regex: выкинуть блюда, например «донер|шаурм|соус»")] = None,
    max_eta: Annotated[int, Field(description="максимальное время доставки, мин")] = 60,
    thorough: Annotated[bool, Field(description="смотреть меню всех открытых мест, а не только найденных "
                                                "поиском (медленнее, 1–2 мин)")] = False,
    min_matches: Annotated[int, Field(description="оставить места, где подходящих блюд не меньше N; "
                                                   "для «суши-ресторанов» ставь 10 и thorough=true")] = 1,
    lat: Lat = None, lon: Lon = None,
) -> dict:
    """Найти блюдо в ресторанах, которые ОТКРЫТЫ сейчас и везут на адрес не дольше max_eta.
    По живым меню возвращает цену, вес, ₸/100 г и обязательные опции, а по каждому месту — рейтинг,
    время доставки, время закрытия и пороги доставки. Обычно 15–40 с."""
    la, lo = api.resolve_location(lat, lon)
    return api.find_dish(query, pattern, exclude, max_eta, la, lo, thorough, min_matches=min_matches)


@mcp.tool(annotations=RO)
def nearby(max_eta: Annotated[int, Field(description="макс. время доставки, мин")] = 60,
           lat: Lat = None, lon: Lon = None) -> dict:
    """Рестораны, которые открыты сейчас и везут на адрес не дольше max_eta (рейтинг, ETA, slug).
    Обычно 1–2 с; днём, когда открыто больше 300 мест, до ~40 с."""
    la, lo = api.resolve_location(lat, lon)
    return api.nearby(la, lo, max_eta)


@mcp.tool(annotations=RO)
def menu(place_slug: str,
         grep: Annotated[str | None, Field(description="regex по названию блюда")] = None,
         category: Annotated[str | None, Field(description="regex по категории, например «Салаты|Гарниры|Соусы»")] = None,
         lat: Lat = None, lon: Lon = None) -> dict:
    """Живое меню места: описания (что входит в блюдо), цены, вес, ₸/100 г, группы опций.
    Без grep и category возвращает список категорий (и все блюда, если меню маленькое)."""
    la, lo = api.resolve_location(lat, lon)
    return api.menu(place_slug, la, lo, grep, category)


@mcp.tool(annotations=RO)
def place_terms(brand_slug: str, lat: Lat = None, lon: Lon = None) -> dict:
    """Условия места на этот адрес: открыто ли, до скольки, время доставки, стоимость доставки по порогам суммы,
    сервисный сбор, доплата за маленький заказ, рейтинг. Нужен brand_slug (есть в find_dish и nearby)."""
    la, lo = api.resolve_location(lat, lon)
    return api.place_terms(brand_slug, la, lo)


@mcp.tool(annotations=RO)
def reviews(place_slug: str, limit: Annotated[int, Field(ge=1, le=50)] = 15) -> dict:
    """Свежие текстовые отзывы о месте (из Еды и Яндекс Карт) и средняя оценка по последним ~150 отзывам.
    Полезно, когда рейтинг места высокий, а свежие отзывы плохие: качество недавно просело."""
    return api.reviews(place_slug, limit)


class CartItem(BaseModel):
    name: str = Field(description="точное название блюда из меню")
    quantity: int = Field(1, ge=1, le=20)
    options: list[str] = Field(default_factory=list,
                               description="названия опций, обязательные — обязательно, например «8 шт»")


@mcp.tool(annotations=RO)
def cart_view(place_slug: str) -> dict:
    """Корзина этого места: позиции, товары, доставка, сервисный сбор, итог."""
    return api.Cart(place_slug).view()


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, open_world_hint=True))
def cart_add(place_slug: str, items: list[CartItem]) -> dict:
    """Добавить блюда в корзину места; заказ не оформляется. Корзина видна в приложении и на сайте.
    Доставка — на адрес, выбранный на сайте. Возвращает корзину с реальной суммой."""
    c = api.Cart(place_slug)
    c.add([i.model_dump() for i in items])
    try:
        history.remember_cart(place_slug, c.lat, c.lon)  # catalog ETA at pick time, for later comparison
    except Exception:  # noqa: BLE001 — history must never break the cart
        pass
    return c.view()


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=True,
                                      open_world_hint=True))
def cart_clear(place_slug: str) -> dict:
    """Очистить корзину места (удалить одну позицию нельзя — очистить и собрать заново)."""
    c = api.Cart(place_slug)
    c.clear()
    return c.view()


@mcp.tool(annotations=RO)
def my_orders(pages: Annotated[int, Field(ge=1, le=20, description="страниц истории (примерно по 10–20 заказов)")] = 3) -> dict:
    """История заказов пользователя: дата, место, сумма, статус, блюда. Подходит для «как обычно» и анализа трат."""
    return api.my_orders(pages)


@mcp.tool(annotations=RO)
def quote(place_slug: str, brand_slug: str,
          goods_total: Annotated[float, Field(description="сумма блюд, ₸")],
          lat: Lat = None, lon: Lon = None) -> dict:
    """Полная сумма без корзины: доставка по порогу, доплата за маленький заказ, сервисный сбор (оценка 8%, 99–849 ₸).
    Если выгоднее добавить что-то до порога, отдаёт top_up_hints и дешёвые подходящие добавки
    (хлеб, напиток, салат, гарнир). Не набирай добавки, если экономия копеечная."""
    la, lo = api.resolve_location(lat, lon)
    q = api.quote(brand_slug, place_slug, goods_total, la, lo)
    if q["top_up_hints"]:
        need = min(h["add_at_least"] for h in q["top_up_hints"])
        q["top_up_candidates"] = api.top_up_candidates(place_slug, la, lo, need)
    return q


@mcp.tool(annotations=RO)
def meal_ideas(count: Annotated[int, Field(ge=1, le=12)] = 8,
               max_eta: int = 60,
               style: Annotated[str, Field(description="any | stolovaya (как в столовой, домашнее) | healthy (ПП) | "
                                                       "no_fastfood")] = "any",
               exclude: Annotated[str | None, Field(description="regex: чего не предлагать")] = None,
               lat: Lat = None, lon: Lon = None) -> dict:
    """Разнообразные идеи «что поесть сегодня»: из разных открытых мест рядом по основному блюду и гарниру
    (опираясь на рейтинг блюда) с полной суммой и подсказкой, что добавить до порога доставки. ~30–60 с.
    Для «как обычно» сначала посмотри my_orders."""
    la, lo = api.resolve_location(lat, lon)
    return api.meal_ideas(la, lo, max_eta, count, None if style == "any" else style, exclude)


@mcp.tool(annotations=RO)
def city_export_status() -> dict:
    """Есть ли выгрузка всех ресторанов города (нужна best_deals и order_value), её дата и размер.
    Выгрузку человек запускает сам в терминале: `yandex-eda-mcp export` (~25 мин)."""
    return export.status()


@mcp.tool(annotations=RO)
def best_deals(pattern: Annotated[str | None, Field(description="regex по названию блюда, «шашл|люля»")] = None,
               exclude: Annotated[str | None, Field(description="regex: исключить")] = None,
               group: Annotated[str | None, Field(description="группа блюд из city_export_status.groups, "
                                                              "например «Плов», «Супы»")] = None,
               style: Annotated[str | None, Field(description="stolovaya | healthy | no_fastfood")] = None,
               min_rating: float = 4.5,
               min_grams: Annotated[float, Field(description="мин. вес для сравнения по ₸/100 г")] = 150,
               max_kcal: Annotated[float | None, Field(description="ккал на 100 г, не больше (КБЖУ есть "
                                                                    "примерно у половины блюд)")] = None,
               min_protein: Annotated[float | None, Field(description="белок на 100 г, не меньше")] = None,
               sort: Annotated[str, Field(description="price_per_100g | price | dish_rating | "
                                                      "protein_per_tenge")] = "price_per_100g",
               limit: Annotated[int, Field(ge=1, le=60)] = 20,
               open_near_me: Annotated[bool, Field(description="только места, открытые сейчас и везущие на адрес")] = False,
               lat: Lat = None, lon: Lon = None) -> dict:
    """Самое выгодное по всему городу из выгрузки: «где плов дешевле всего за 100 г», «ПП-блюда с большим
    количеством белка», «блюда как в столовой у хороших мест». Мгновенно, но цены на дату выгрузки."""
    loc = api.resolve_location(lat, lon) if open_near_me else None
    return export.best_deals(pattern, exclude, group, style, min_rating, min_grams, max_kcal, min_protein,
                             sort, limit, loc)


@mcp.tool(annotations=RO)
def order_value(pages: Annotated[int, Field(ge=1, le=10)] = 3) -> dict:
    """Насколько выгодны мои заказы: по каждому блюду из истории — ₸/100 г против медианы рынка по городу
    в той же группе блюд. Нужны кука и выгрузка города. Медленно: один запрос на заказ."""
    return export.order_value(pages)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True,
                                      open_world_hint=True))
def set_address(query: Annotated[str | None, Field(description="адрес словами («Кабанбай батыра 53», «Хан Шатыр», "
                                                               "«ЖК Highvill, блок C»), часть сохранённого адреса; "
                                                               "пусто — вернуть адрес из куки")] = None,
                pick: Annotated[int | None, Field(description="номер варианта из candidates, если адрес был "
                                                              "неоднозначным")] = None) -> dict:
    """Сменить адрес доставки на эту сессию (например, человек в гостях). Дальше все инструменты считают
    рестораны, доставку и время для этого адреса. Если вариантов несколько, вернёт candidates: уточни у человека
    и вызови снова с pick. Адрес хранится только в памяти сервера до конца сессии."""
    return api.set_address(query, pick)


@mcp.tool(annotations=RO)
def current_address() -> dict:
    """Для какого адреса сейчас ищутся рестораны и считается доставка."""
    return api.current_address()


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
def track_orders() -> dict:
    """Активные заказы: статус, что Яндекс пишет сейчас («Будет в 00:45−00:55»), что обещал при оформлении,
    сколько прошло минут. Заодно запоминает обещание локально, чтобы потом сравнить с фактом."""
    return history.track_orders()


@mcp.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
def delivery_stats(pages: Annotated[int, Field(ge=1, le=10, description="страниц истории для досчёта")] = 3) -> dict:
    """Сколько на самом деле везут вам из каждого места (по вашей истории: от оформления до чека) и насколько
    это расходится с временем, которое показывал каталог. Первый запуск досчитывает старые заказы
    (1 запрос на заказ), дальше только новые. Эти же данные подставляются в find_dish/nearby/meal_ideas
    как your_delivery_history."""
    return history.backfill(pages)


def main():
    import sys
    if len(sys.argv) > 1:
        export.cli(sys.argv[1:])
    else:
        mcp.run()


if __name__ == "__main__":
    main()
