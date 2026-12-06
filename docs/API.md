# Яндекс Еда: справочник по неофициальному API

Хост `https://eda.yandex.kz`. Проверено в ноябре 2026 года в Астане.
Общие заголовки: браузерный `User-Agent`, `X-Platform: desktop_web`, `X-Device-Id: <любой uuid>`, `Accept: application/json`.
Эндпоинты взяты из JS-бандлов сайта (карта путей в `eats.desktop-*.js` на yastatic).

## Без авторизации

| Что | Запрос | Главное в ответе |
|---|---|---|
| Каталог «Все рестораны» | `POST /eats/v1/layout-constructor/v1/layout` `{location:{latitude,longitude}, sort?, filters_v2?}` | `data.places_v2_lists[].payload.places[]`: slug, brand.slug/business, ETA в `left_meta`, рейтинг. Блок с `CLOSED` в `template_name` — закрытые. **Не больше 300 мест на запрос**, поэтому полный список собирают объединением сортировок `default/high_rating/fast_delivery` и всех quickfilter (`data.filters_v3s[0].payload.list` → `quickfilter:<slug>`, передаются как `filters_v2:{filters:[{type:"quickfilter",slug}]}`). Без `X-Platform` и `X-Device-Id` не работает. |
| Поиск блюда | `POST /eats/v1/full-text-search/v1/search` `{text, location, pagination?:{context}}` | `blocks[type=places].payload`: по 20 мест на страницу, сначала реклама, у каждого места не больше 5 подходящих блюд. Следующая страница — `pagination.context`. Например, «шашлык» — около 6 страниц, 116 мест. Результат зависит от координат. |
| Меню | `GET /api/v2/menu/retrieve/{place_slug}?latitude&longitude` | `payload.categories[].items[]`: id, name, description, price, weight, `optionsGroups[]` (`required`, `options[]` с `id/name/price`), иногда `nutrients_detailed` (КБЖУ на 100 г, примерно у половины блюд, данные шумные) и `menu_feedback_rating` («88% (3)»). |
| Условия места | `GET /eats/v1/eats-catalog/v2/brand/place?brand_slug&latitude&longitude` | `payload.foundPlace.place`: rating, ratingCount, `deliveryThresholds[]` (orderPrice.decimalMin/decimalMax → decimalDeliveryCost), `service_fee.description`, `small_order_fee[]`, minimalOrderPrice. `foundPlace.locationParams`: `availableTo` (время закрытия, ISO), availableNow, deliveryTime{min,max}. |
| Отзывы | `GET /eats/v1/restaurant-advisor/v1/feedback/feedbacks?slug=<place_slug>` | Текстовые отзывы из Еды и Карт с оценкой и датой. Заголовок с рейтингами отдельно по Еде и по Картам: `.../feedback/rating?slug=`. |

Важно: `place_slug` (для меню, корзины и отзывов) и `brand_slug` (для условий) — разные идентификаторы. Оба есть в каталоге.

## С кукой браузера

| Что | Запрос |
|---|---|
| История заказов | `POST /eats/v1/orders-info/v1/orders` `{goods_items_limit:100, pagination_settings?}` → `orders[].widgets.general` (name, date, cost_value, status), `widgets.goods.items[].title` |
| Детали заказа | `POST /eats/v1/orders-info/v1/desktop/order-details {order_nr}` |
| Сохранённые адреса | `GET /api/v3/user/addresses` |
| Корзина | `GET /api/v1/cart`, `POST /api/v1/cart/add_bulk {items:[{item_id,quantity,item_options?}], place_slug, place_business}`, `DELETE /api/v1/cart/{id}` |

### Корзина, видимая в интерфейсе: нужны все три условия
1. query-параметры `soft_multi=true&placeSlug=..&shippingType=delivery&latitude=..&longitude=..&screen=menu`;
2. заголовок `X-Device-Id` = `xDeviceId` из куки `eda_web` (это url-encoded JSON `{"app":{lat,lon,xDeviceId,...}}`);
3. обязательные опции: `item_options:[{group_id, group_options:[option_id]}]` (id передаются строками).

Без них `add_bulk` отвечает 200, но кладёт товар в «старую» корзину, которую интерфейс не показывает.
Корзина, собранная правильно, видна и на сайте, и в мобильном приложении.
Итог в ответе корзины: `decimal_subtotal`, `decimal_delivery_fee`, `expenses_holding.holding_amount` (сервисный сбор), `decimal_total`.

### Оформление заказа не автоматизировано, и так задумано
В JS есть `POST /api/v2/cart/go-checkout`, но сам чекаут — отдельный микрофронтенд (`fastfood_checkout`) с оплатой, 3-D Secure и СМС. Платит человек.

## Наблюдения
- Сервисный сбор: в карточке места указано «7%, 99–749 ₸», а корзина фактически берёт 8%, 99–849 ₸. Верь корзине.
- У дальних мест доставка около 850 ₸, а со сбором 8% это примерно +20% к чеку. Мелкие заказы на ~4 000 ₸ дорожают из-за сборов на 15–25%.
- Суши: считай «суши-местом» ресторан, у которого в меню 10 и больше роллов, а не по доле роллов в меню. Цены сравнивай за кусочек: базовая цена часто за 4 шт.
- Корзина (`GET /api/v1/cart`): `subtotal` уже включает пакет (`additional_payments`, «Пакет», 100–200 ₸). `expenses_holding.holding_amount` («Работа сервиса» в приложении) = сервисный сбор 8% (99–849 ₸) + доплата за маленький заказ. Сколько добавить до бесплатной доставки — `requirements.decimal_sum_to_free_delivery`; до отмены доплаты — параметр `param_cart_remainder` в `place_to_cart_transition_deeplink`.
- Пороги доставки в карточке места (`deliveryThresholds`) могут не совпадать с корзиной: Frito, декабрь 2026 — карточка «бесплатно от 1000 ₸», корзина — 99 ₸ до 7500 ₸.
- Карточка места (`/eats/v1/eats-catalog/v2/brand/place`) отдаёт `ratingCount` (в каталоге его нет), часы работы в `footerDescription` («Режим работы: с 00:00 до 00:30; с 12:00 до 24:00» — интервалов бывает несколько) и `locationParams.deliveryTime`, даже когда место закрыто. В каталоге у закрытого места ETA «Закрыто».
- Фото блюда: `picture.uri` с шаблоном `{w}x{h}`, например `/images/…/…-{w}x{h}.jpeg` → подставить `600x450` и добавить хост.
- Яндекс Лавка тоже есть в каталоге (business ≠ restaurant), но меню по этому эндпоинту отдаёт 404.
- Не проверено: зависят ли пороги и сборы от загрузки (surge), рекомендации гарниров `/api/v2/upsell`, лимиты запросов (при 1 запросе в 1,2 с проблем не было), работа на eda.yandex.ru.

## Salawat (salawat.kz)

Отдельный сервис, не Яндекс: одна кухня в Астане. Сайт — React SPA поверх REST API `https://api.salawat.kz/api/v1`
(найдено в бандле сайта, декабрь 2026).

Без входа:
- `GET /organizations` → точки (сейчас одна): часы работы, шаг слотов.
- `GET /organizations/{id}/slots` → `readyAvailable` (можно ли «как можно скорее» сегодня) и дни со слотами.
- `GET /menus?organizationId&orderDeliveryType=DELIVERY_BY_COURIER&availabilityDate=ГГГГ-ММ-ДД` → меню **на дату**:
  наличие (`stopped`) от даты сильно зависит. Сеты двух видов: с `set.items` (цена = сумма позиций в наличии,
  недоступные выпадают молча) и с фиксированной ценой, где состав — обязательные бесплатные опции.
- `GET /menus/products?externalIds=…` — так сайт проверяет наличие товаров из корзины.
- `POST /orders/calculate/products` → сумма блюд.

С входом (`Authorization: Bearer <кука salawat_at_prod>`, JWT ~1 год):
- `GET/POST/DELETE /addresses`, `GET /addresses/suggests?query=` (редактирования адреса нет).
- `POST /orders/calculate/delivery {organizationId, addressId}` → цена, расстояние, время в пути.
- `POST /orders` → заказ + `paymentLink` (Kaspi); `GET /orders/{id}/payment/status` → `CREATED → IN_PROGRESS →
  PAYED | FAILED`, `expireDate` (~4 мин). До оплаты заказ `NOT_PAYED`, в кассу кухни не уходит и в `GET /orders`
  не возвращается.

Корзины на сервере нет: она в `localStorage['salawat_cart_v1']` браузера. Минимальный заказ 5000 ₸ зашит в JS сайта.

## Еда Города (edagoroda.kz)
- Сайт на Tilda. Меню — публичный каталог Tilda Store: `GET https://store.tildaapi.pro/api/getproductslist/?storepartuid=977158589479&recid=258099048&getparts=true&getoptions=true&slice=1&size=500` (домен `.com` отвечает `{"redirectto":"pro"}`). Обеды — `storepartuid=521835782941&recid=723228884`; основной каталог тоже их содержит. Варианты (кол-во штук, гарнир, первое/второе у обеда) — в `editions`, у каждого свой `uid`, `sku` и цена.
- Корзина живёт в `localStorage.tcart`; на странице есть глобальная `tcart__addProduct({name, price, uid, lid, gen_uid, sku, recid, part_uids, url, img, quantity, amount, options:[{option, variant}]})`.
- Оформление требует входа (Tilda Members; токен в `localStorage.tilda_members_profile<projectid>`). Варианты доставки в форме (декабрь 2026): самовывоз 0 ₸, обычные блюда 990 ₸, обед 1290 ₸. Отправка — `POST https://forms.tildaapi.pro/procces/`, после неё на номер приходит счёт Kaspi. Отправку MCP не делает.
