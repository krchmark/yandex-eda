"""MCP server for Yandex Eda (eda.yandex.kz): find a dish nearby, compare, build the cart. Never pays."""
from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from . import api, edagoroda, export, history, salawat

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
   По каждому месту приходят до max_items самых дешёвых блюд (по умолчанию 6) и matching_items — сколько всего.
   Остальные — menu(place_slug, grep=...). «На завтра к 13:00» → at="завтра 13:00": тогда ищет и среди закрытых
   сейчас мест по их часам работы (hours) и показывает unavailable_now — долю блюд в стоп-листе.
3. Покажи 3–5 вариантов таблицей: место, блюдо, вес, цена, ₸/100 г, рейтинг (число оценок), сколько везут,
   до скольки открыто, доставка. Смотри на описание: вес шашлыка часто указан сырым, цена роллов бывает за 4 шт.
   Рейтинг по десяткам оценок ненадёжен. Дай одну рекомендацию с причиной и спроси, что брать.
4. menu(place_slug, category="Салаты|Гарниры") — гарниры и детали: что входит в блюдо (соус, лаваш), обязательные опции.
   Предложи уместный гарнир без навязывания.
   Перед корзиной можно вызвать quote: он покажет полную сумму и подскажет, если выгодно добавить что-то
   до порога доставки или доплаты за маленький заказ.
5. cart_add(place_slug, items=[{name, quantity, options}]) — имя блюда должно совпадать точно.
   Ответ cart_add содержит реальную сумму с разбивкой: блюда, пакет (входит в «товары»), доставку, сервисный
   сбор (8%, 99–849 ₸) и доплату за маленький заказ (в приложении обе прячутся в «Работа сервиса»).
   Назови итог; если есть hints («добавьте ещё N ₸ — доставка/доплата исчезнет»), скажи о них.
   Напомни, что оплатить нужно самому и до закрытия.
   Пороги доставки в find_dish/place_terms/quote — по карточке места; корзина иногда считает иначе
   (карточка «бесплатно от 1000», корзина — от 7500). Если сумма важна, сверяйся с корзиной.

Другие сценарии:
- «Что поесть сегодня?» → meal_ideas (style: stolovaya / healthy / no_fastfood), а «как обычно» → my_orders.
- «Где поесть по-домашнему / как в столовой: борщ, уха, котлеты, голубцы, пюре» → home_places: ранжирует
  места по числу «столовских» групп блюд, даёт цены супов и вторых и типичный обед (суп + второе).
  Смотри oriental_share (доля плова/мантов): если человек не хочет восточную кухню, не предлагай такие места
  или исключи их через exclude_places. Можно at="завтра 13:00" для обеда на завтра.
  yandex_shows_closed — по часам место работает, но Яндекс сейчас пишет «Закрыто»: предлагай с этой оговоркой.
- Рейтинг: в find_dish, home_places, meal_ideas и quote есть rating_count; в nearby — только с with_counts=N.
  Рейтинг 4.8 по 15 оценкам называй с оговоркой.
- Фото блюда: menu отдаёт photo (ссылка 600×450) — можно показать человеку или вставить в HTML.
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

Salawat (salawat.kz) — отдельный сервис, не Яндекс: одна кухня в Астане, домашняя казахская и узбекская еда
(манты, плов, куырдак, баурсаки, салаты) и сеты на компанию. Инструменты salawat_*.
- Здесь обычно имеет смысл брать сеты: это основной продукт. Начинай с salawat_sets (можно persons=N), но
  ВСЕГДА проверяй выгодность против ручной сборки тех же позиций: set_minus_manual < 0 — сет выгоднее,
  > 0 — дороже. Выгодность разная: семейные сеты с фиксированной ценой обычно дешевле позиций по отдельности,
  а праздничные часто не дешевле, а то и дороже (позиции в них по цене меню или выше).
- Цена праздничного сета = сумма позиций, которые есть в наличии. Чего нет, выпадает молча, и цена падает
  (missing_now). Называй человеку и полную цену, и то, чего в сете не будет. Если без главного блюда (плова)
  сет теряет смысл, предложи собрать набор вручную или другой день.
- Меню и наличие зависят от даты доставки. Сегодня можно заказать, только если can_deliver_today; иначе
  меню показано на ближайший день доставки (menu_for_date). Минимальный заказ 5000 ₸.
- salawat_quote считает точную сумму блюд (как сайт) и доставку до сохранённого в аккаунте адреса (нужен
  вход). Доставка зависит от адреса, а не от суммы. Уточни у человека, что адрес тот, и назови итог.
- Корзина Salawat хранится только в браузере. salawat_cart выдаёт сниппет, который человек вставляет в консоль
  на salawat.kz (или его выполняет Claude in Chrome). Оформляет и оплачивает заказ человек.
- salawat_order (если человек включил заказы): первый вызов без confirm_total даёт только предпросмотр.
  ПЕРЕЧИСЛИ человеку списком весь состав из breakdown: каждую позицию с количеством и ценой, у сетов —
  что внутри (contents) и чего сейчас нет (not_included_now); затем доставку, итог, адрес и время — и спроси.
  Инструмент перед созданием сам сверяет состав с предпросмотром; если он изменился, покажи новый список. Заказ создаётся вторым вызовом с confirm_total, и только
  после явного «да» человека на ЭТОТ заказ. Не создавай заказ сам по общей просьбе и не повторяй при ошибке:
  сначала salawat_orders / salawat_payment_status.
- Ссылка на оплату (Kaspi) живёт ~4 минуты (pay_until). Сразу после создания заказа ОПУБЛИКУЙ её туда, где
  человек увидит её с телефона: если у тебя есть инструмент уведомлений или мессенджера (push-уведомление,
  Telegram и т. п.), отправь через него сообщение «Salawat: оплатить <сумма> ₸ до <время> — <ссылка>»;
  и в любом случае первой строкой ответа. Не жди, пока человек спросит. Неоплаченный заказ сам истекает,
  на кухню не уходит и в истории на сайте не виден; если человек не успел, предложи создать заказ заново
  (снова через предпросмотр и «да»). После оплаты проверь salawat_payment_status (PAYED).
- Нет входа или токен истёк → человеку нужно войти на salawat.kz, скопировать заголовок Cookie и выполнить
  `yandex-eda-mcp salawat-cookie`. Не читай и не выводи файл ~/.config/salawat/cookie.

Еда Города (edagoroda.kz) — сеть кафе домашней кухни в Астане со своим сайтом, не Яндекс. Инструменты edagoroda_*.
- Меню то же, что у них в Яндексе, и цены те же (10% за посуду и упаковку уже внутри). Доставка с сайта: обычные
  блюда 990 ₸ (~1 ч), обеды 1290 ₸, самовывоз 0 ₸ (~25 мин). Сайт принимает заказы 10–22.
- Главное отличие — обеды только на сайте: «Мамин обед» (салат, суп, горячее, компот) 2990 ₸ и «Восточный обед»
  3090 ₸, по будням 12–16. Состав на день — edagoroda_menu(lunch=true) (поле text).
- Сравнивая с Яндексом: там доставка дешевле (99–299 ₸), но +8% сбора и пакет. Сайт выгоднее при самовывозе,
  на обедах и на крупных заказах; маленький заказ обычно дешевле через Яндекс. Посчитай обе суммы.
- Заказ на сайте не отправляется из MCP. edagoroda_cart даёт сниппет для консоли: блюда появляются в корзине
  сайта, а доставку, адрес, отправку (нужен вход в аккаунт сайта) и оплату счёта Kaspi делает человек.
  Кнопку «Заказать» не нажимай сам, даже через Claude in Chrome.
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
    at: Annotated[str | None, Field(description="на когда: «13:00», «завтра 13:00», «2026-12-08 13:00». "
                                                "Тогда смотрит и закрытые сейчас места по их часам работы")] = None,
    max_items: Annotated[int, Field(ge=1, le=20, description="сколько самых дешёвых подходящих блюд "
                                                             "показать по каждому месту")] = 6,
    lat: Lat = None, lon: Lon = None,
) -> dict:
    """Найти блюдо в ресторанах, которые открыты сейчас (или в момент at) и везут на адрес не дольше max_eta.
    По живым меню возвращает цену, вес, ₸/100 г и обязательные опции, а по каждому месту — рейтинг с числом оценок,
    время доставки, время закрытия и доставку по карточке. Ответ компактный (до ~50 тыс. символов). Обычно 15–40 с."""
    la, lo = api.resolve_location(lat, lon)
    return api.find_dish(query, pattern, exclude, max_eta, la, lo, thorough, min_matches=min_matches,
                         at=at, max_items=max_items)


@mcp.tool(annotations=RO)
def home_places(
    max_eta: Annotated[int, Field(description="макс. время доставки, мин; домашние места часто дальше, "
                                              "поэтому по умолчанию 90")] = 90,
    at: Annotated[str | None, Field(description="на когда: «13:00», «завтра 13:00»; по умолчанию — сейчас")] = None,
    exclude_places: Annotated[str | None, Field(description="regex по названию места, например «тандыр|плов»")] = None,
    min_rating: float = 4.3,
    max_places: Annotated[int, Field(ge=5, le=60, description="сколько меню просмотреть (по ~1 с на меню)")] = 30,
    lat: Lat = None, lon: Lon = None,
) -> dict:
    """Места с домашней едой «как в столовой» (борщ, уха, солянка, котлеты, голубцы, пюре, гречка, пельмени…):
    рейтинг по числу таких групп в меню, цены супов и вторых, типичный обед суп + второе, примеры,
    доля восточной кухни, часы работы и доставка. ~30–60 с."""
    la, lo = api.resolve_location(lat, lon)
    return api.home_places(la, lo, max_eta, at, max_places, exclude_places, min_rating)


@mcp.tool(annotations=RO)
def nearby(max_eta: Annotated[int, Field(description="макс. время доставки, мин")] = 60,
           with_counts: Annotated[int, Field(ge=0, le=30, description="для первых N мест узнать число оценок "
                                                                     "(по запросу на место)")] = 0,
           lat: Lat = None, lon: Lon = None) -> dict:
    """Рестораны, которые открыты сейчас и везут на адрес не дольше max_eta (рейтинг, ETA, slug).
    Обычно 1–2 с; днём, когда открыто больше 300 мест, до ~40 с."""
    la, lo = api.resolve_location(lat, lon)
    return api.nearby(la, lo, max_eta, with_counts)


@mcp.tool(annotations=RO)
def menu(place_slug: str,
         grep: Annotated[str | None, Field(description="regex по названию блюда")] = None,
         category: Annotated[str | None, Field(description="regex по категории, например «Салаты|Гарниры|Соусы»")] = None,
         lat: Lat = None, lon: Lon = None) -> dict:
    """Живое меню места: описания (что входит в блюдо), цены, вес, ₸/100 г, группы опций, фото (photo).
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
    """Корзина этого места: позиции, блюда, пакет, доставка, сервисный сбор, доплата за маленький заказ, итог
    и подсказки, сколько добавить до бесплатной доставки или до отмены доплаты."""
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


class EdaGorodaItem(BaseModel):
    name: str = Field(description="точное название из edagoroda_menu")
    quantity: int = Field(1, ge=1, le=20)
    options: list[str] = Field(default_factory=list,
                               description="значения вариантов, например «20 шт.» или «Лагман», «Манты»")


EGDelivery = Annotated[str | None, Field(description="pickup (самовывоз) | delivery (обычные блюда, 990 ₸) | "
                                                     "lunch (обед, 1290 ₸); по умолчанию — по составу заказа")]


@mcp.tool(annotations=RO)
def edagoroda_menu(grep: Annotated[str | None, Field(description="regex по названию блюда, «борщ|уха»")] = None,
                   category: Annotated[str | None, Field(description="regex по категории, «Супы|Вторые»")] = None,
                   lunch: Annotated[bool, Field(description="обеды (только на сайте, будни 12–16)")] = False) -> dict:
    """Еда Города (edagoroda.kz, кафе домашней кухни, не Яндекс): меню сайта с ценами, составом, вариантами и фото.
    Без grep/category — список категорий; lunch=true — обеды с составом по дням."""
    return edagoroda.menu(grep, category, lunch)


@mcp.tool(annotations=RO)
def edagoroda_quote(items: list[EdaGorodaItem], delivery: EGDelivery = None) -> dict:
    """Еда Города: сумма заказа с сайта — блюда + доставка (самовывоз 0, обычная 990, обед 1290 ₸) и предупреждения
    (обеды только по будням 12–16, сайт принимает заказы 10–22)."""
    return edagoroda.quote([i.model_dump() for i in items], delivery)


@mcp.tool(annotations=RO)
def edagoroda_cart(items: list[EdaGorodaItem], delivery: EGDelivery = None,
                   clear: Annotated[bool, Field(description="только очистить корзину сайта")] = False) -> dict:
    """Еда Города: корзина сайта живёт в браузере, поэтому инструмент считает сумму и возвращает JS-сниппет для
    консоли на edagoroda.kz — после него блюда в корзине сайта. Оформляет (нужен вход) и оплачивает человек."""
    return edagoroda.cart_snippet([i.model_dump() for i in items], delivery, clear)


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


Date = Annotated[str | None, Field(description="дата доставки ГГГГ-ММ-ДД; по умолчанию сегодня, если ещё можно, "
                                                "иначе ближайший день доставки")]


@mcp.tool(annotations=RO)
def salawat_sets(date: Date = None,
                 persons: Annotated[int | None, Field(description="на сколько человек; пусто — все сеты")] = None) -> dict:
    """Salawat: сеты на дату с проверкой выгодности. По каждому: цена сейчас, полная цена, чего сейчас нет,
    состав, цена на человека и сравнение с теми же позициями по меню (set_minus_manual < 0 — сет выгоднее).
    Плюс срок доставки: можно ли сегодня, ближайшие дни и слоты."""
    return salawat.sets(date, persons)


@mcp.tool(annotations=RO)
def salawat_menu(grep: Annotated[str | None, Field(description="regex по названию, «мант|плов»")] = None,
                 category: Annotated[str | None, Field(description="regex по категории, «Салаты|Напитки»")] = None,
                 date: Date = None,
                 include_stopped: Annotated[bool, Field(description="показать и то, чего нет в наличии")] = False) -> dict:
    """Salawat: меню на дату доставки — цены, вес, ₸/100 г, описания, опции; часы работы, слоты, можно ли сегодня."""
    return salawat.menu(grep, category, date, include_stopped)


class SalawatItem(BaseModel):
    name: str = Field(description="точное название из salawat_menu / salawat_sets")
    quantity: int = Field(1, ge=1, le=50)
    options: list[str] = Field(default_factory=list, description="названия опций; пусто — как предлагает сайт")


@mcp.tool(annotations=RO)
def salawat_quote(items: list[SalawatItem], date: Date = None,
                  budget: Annotated[float | None, Field(description="предел суммы с доставкой, ₸")] = None,
                  address: Annotated[int, Field(ge=1, description="номер сохранённого адреса в аккаунте")] = 1) -> dict:
    """Salawat: точная сумма блюд (считает сам сайт), доставка до сохранённого адреса (нужен вход), итог,
    минимальный заказ и проверка выгодности сетов в заказе. Заказ не создаётся."""
    return salawat.quote([i.model_dump() for i in items], date, budget, address)


@mcp.tool(annotations=RO)
def salawat_cart(items: list[SalawatItem], date: Date = None,
                 replace: Annotated[bool, Field(description="заменить корзину, а не добавить")] = False,
                 clear: Annotated[bool, Field(description="только очистить корзину (items можно пустым)")] = False) -> dict:
    """Salawat: корзина сайта живёт только в браузере, поэтому инструмент проверяет сумму и возвращает
    JS-сниппет. Человек вставляет его в консоль на salawat.kz (или его выполняет Claude in Chrome), и блюда
    появляются в корзине сайта. Оформляет и оплачивает человек."""
    return salawat.cart_snippet([i.model_dump() for i in items], date, replace, clear)


@mcp.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False,
                                      open_world_hint=True))
def salawat_order(items: list[SalawatItem],
                  at: Annotated[str | None, Field(description="время доставки «ЧЧ:ММ» из слотов; «asap» — как можно "
                                                              "скорее, если сегодня это доступно")],
                  date: Date = None,
                  address: Annotated[int, Field(ge=1, description="номер сохранённого адреса")] = 1,
                  comment: str = "",
                  confirm_total: Annotated[float | None, Field(description="итог из предпросмотра; передавай ТОЛЬКО "
                                                                          "после явного «да» человека")] = None) -> dict:
    """Salawat: оформить заказ (если человек включил SALAWAT_ALLOW_ORDERS=1). Без confirm_total — только
    предпросмотр. С confirm_total — создаёт заказ и возвращает ссылку на оплату; оплачивает человек сам."""
    return salawat.order([i.model_dump() for i in items], date, at, address, comment, confirm_total)


@mcp.tool(annotations=RO)
def salawat_payment_status(order_id: str) -> dict:
    """Salawat: оплачен ли заказ (CREATED / IN_PROGRESS / PAYED / FAILED)."""
    return salawat.payment_status(order_id)


@mcp.tool(annotations=RO)
def salawat_orders(limit: Annotated[int, Field(ge=1, le=20)] = 5) -> dict:
    """Salawat: история заказов (дата, сумма, доставка, состав). Нужен вход. Один запрос на заказ."""
    return salawat.orders(limit)


def main():
    import sys
    if len(sys.argv) > 1:
        export.cli(sys.argv[1:])
    else:
        mcp.run()


if __name__ == "__main__":
    main()
