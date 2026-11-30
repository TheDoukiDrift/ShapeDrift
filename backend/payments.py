"""Тестовая оплата через API ЮKassa (дополнительная глава 4 методички).

Модуль описывает один платёж заказа и подтверждение оплаты вебхуком.

Контракт (имя — назначение):

    create_payment(order, *, description="") -> dict
        Создать платёж для заказа. В учебном режиме (PAYMENTS_ENABLED=false
        или не заданы YOOKASSA_SHOP_ID / YOOKASSA_SECRET_KEY) сеть не
        используется и возвращается demo-результат:
        ``{"status": "demo", "payment_id": ..., "confirmation_url": None}``.
        При включённой оплате — POST https://api.yookassa.ru/v3/payments
        с Basic-авторизацией магазина и заголовком ``Idempotence-Key``,
        равным checkout_token заказа: повторная отправка формы не создаёт
        второй платёж. Ошибка API — ValueError с читаемым текстом; секреты
        в сообщение не попадают.
    handle_webhook(payload, conn) -> bool
        Обработать уведомление ЮKassa. Подтверждает оплату только событие
        ``payment.succeeded`` для известного платежа; ``payment.canceled``
        помечает платёж отменённым и заказ не трогает. Возврат покупателя
        по return_url ничего не подтверждает — статус меняется здесь.
        Неизвестное событие или платёж — False. Повторное уведомление
        идемпотентно: второй раз те же данные не меняют.
    get_payment_status(conn, order_id) -> dict | None
        Последний платёж заказа или None, если платежа ещё не было.

Сумма берётся из orders.total (после скидки баллами), как требует
методичка: клиент не присылает её в платёжном запросе. Ключ идемпотентности —
checkout_token заказа: он уже UNIQUE в orders и переживает повторную отправку
формы оформления.

Модуль выполняет только SQL и HTTP; commit/rollback остаётся за вызывающим
(backend.database.connection делает это на границе запроса), а handle_webhook
оборачивает свою работу в conn.transaction(), поэтому ошибка откатывает
только изменения вебхука.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import httpx
from psycopg import Connection
from psycopg.rows import dict_row

from backend import config, shop

# Адрес API платежей ЮKassa и таймаут одного HTTPS-запроса.
API_URL = "https://api.yookassa.ru/v3/payments"
REQUEST_TIMEOUT = 15.0

# Файл схемы таблицы payments; scripts/init_db.py применяет его, когда
# PAYMENTS_ENABLED=true. Путь от самого файла, а не от текущего каталога.
PAYMENTS_TABLE_SQL: Path = (
    Path(__file__).resolve().parent.parent / "database" / "payments_schema.sql"
)

# События ЮKassa, которые модуль умеет обрабатывать.
SUCCEEDED_EVENT = "payment.succeeded"
CANCELED_EVENT = "payment.canceled"
SUPPORTED_EVENTS = frozenset({SUCCEEDED_EVENT, CANCELED_EVENT})

# Тестовый шов: подставной транспорт httpx (MockTransport) для тестов.
# В обычной работе None — запрос уходит в сеть.
TRANSPORT: httpx.BaseTransport | None = None

# Колонки платежа, которые возвращает get_payment_status.
_PAYMENT_COLUMNS = """
    payment_id, status, amount, idempotency_key, created_at, paid_at
"""


def _return_url(order_id: Any) -> str:
    """Адрес возврата покупателя после оплаты.

    Учебный сайт слушает HOST:PORT, страница заказа — /orders/{id}. Схема
    зависит от COOKIE_SECURE: на HTTPS-хостинге адрес тоже https.
    """
    scheme = "https" if config.COOKIE_SECURE else "http"
    return f"{scheme}://{config.HOST}:{config.PORT}/orders/{order_id}"


def _error_text(response: httpx.Response) -> str:
    """Короткое описание ошибки ЮKassa без лишнего текста ответа."""
    try:
        data = response.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        description = data.get("description") or data.get("code")
        if description:
            return str(description)[:300]
    return (response.text or "").strip()[:300] or "без описания"


def create_payment(order: dict[str, Any], *, description: str = "") -> dict[str, Any]:
    """Создать платёж заказа через API ЮKassa.

    ``order`` — словарь заказа из backend.shop: нужны ``id``, ``total`` и
    ``checkout_token``. В demo-режиме (оплата выключена или нет ключей)
    возвращается результат без сети, чтобы учебный сценарий работал.

    Возвращает ``{"status", "payment_id", "confirmation_url"}``. Ошибки
    сети и ответа API поднимаются как ValueError с читаемым текстом.
    """
    token = order.get("checkout_token")
    if token is None:
        raise ValueError("У заказа нет checkout_token — нечем защитить платёж от повтора")

    shop_id = config.YOOKASSA_SHOP_ID
    secret_key = config.YOOKASSA_SECRET_KEY

    if not config.PAYMENTS_ENABLED or not shop_id or not secret_key:
        # Учебный режим: ни ключей, ни сети. payment_id детерминирован по
        # токену заказа, поэтому повторный вызов вернёт тот же платёж.
        return {
            "status": "demo",
            "payment_id": f"demo-{token}",
            "confirmation_url": None,
        }

    try:
        total = Decimal(str(order["total"]))
    except (KeyError, InvalidOperation, TypeError):
        raise ValueError("У заказа некорректная итоговая сумма") from None

    body = {
        "amount": {"value": f"{total:.2f}", "currency": "RUB"},
        "capture": True,
        "confirmation": {
            "type": "redirect",
            "return_url": _return_url(order.get("id")),
        },
        "description": description or f"Заказ №{order.get('id')}",
    }
    headers = {"Idempotence-Key": str(token)}

    try:
        with httpx.Client(timeout=REQUEST_TIMEOUT, transport=TRANSPORT) as client:
            response = client.post(
                API_URL,
                json=body,
                auth=(shop_id, secret_key),
                headers=headers,
            )
    except httpx.HTTPError as exc:
        # Текст ошибки httpx содержит адрес запроса, но не секрет: ключ
        # передаётся в заголовке Authorization, а не в URL.
        raise ValueError(f"ЮKassa недоступна: {exc}") from None

    if response.status_code >= 400:
        raise ValueError(
            "ЮKassa отклонила платёж "
            f"(HTTP {response.status_code}): {_error_text(response)}"
        )

    try:
        data = response.json()
    except ValueError:
        raise ValueError("ЮKassa вернула ответ, который не является JSON") from None

    payment_id = data.get("id")
    if not payment_id:
        raise ValueError("В ответе ЮKassa нет идентификатора платежа")

    confirmation = data.get("confirmation") or {}
    return {
        "status": data.get("status", "pending"),
        "payment_id": payment_id,
        "confirmation_url": confirmation.get("confirmation_url"),
    }


def _amount_matches(obj: dict[str, Any], stored: Decimal) -> bool:
    """Совпадают ли сумма и валюта уведомления с сохранённым платежом.

    Сумма в уведомлении есть всегда, но если её нет — не отвергаем событие
    только из-за отсутствия поля; несовпадение валюты или суммы — отвергаем.
    """
    amount = obj.get("amount")
    if not isinstance(amount, dict):
        return True
    if amount.get("currency") != "RUB":
        return False
    try:
        value = Decimal(str(amount.get("value")))
    except (InvalidOperation, TypeError):
        return False
    return value == Decimal(stored)


def handle_webhook(payload: dict[str, Any], conn: Connection) -> bool:
    """Обработать уведомление ЮKassa и подтвердить оплату.

    ``payment.succeeded`` переводит платёж в succeeded и заказ из new в
    accepted (только допустимый переход; повтор уведомления ничего не
    меняет). ``payment.canceled`` помечает платёж отменённым и заказ не
    трогает. Возврат покупателя по return_url не участвует: доверяем только
    уведомлению провайдера.

    Возвращает True, если событие распознано и платёж найден; иначе False.
    """
    event = payload.get("event")
    if event not in SUPPORTED_EVENTS:
        return False

    obj = payload.get("object") or {}
    payment_id = obj.get("id")
    if not isinstance(payment_id, str) or not payment_id:
        return False

    # Явный paid=false в событии succeeded — противоречие, оплату не
    # подтверждаем. Отсутствие поля не мешает: у ЮKassa оно есть всегда.
    if event == SUCCEEDED_EVENT and obj.get("paid") is False:
        return False

    with conn.transaction():
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"SELECT order_id, amount FROM payments "
                f"WHERE payment_id = %s FOR UPDATE",
                (payment_id,),
            )
            row = cur.fetchone()
        if row is None:
            return False

        if event == SUCCEEDED_EVENT:
            if not _amount_matches(obj, row["amount"]):
                return False
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE payments "
                    "SET status = 'succeeded', "
                    "    paid_at = COALESCE(paid_at, now()) "
                    "WHERE payment_id = %s",
                    (payment_id,),
                )
            # Только переход new → accepted; повторный вебхук и заказ в
            # другом статусе ничего не меняют (admin_set_status вернёт False).
            shop.admin_set_status(conn, row["order_id"], "accepted")
        else:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE payments SET status = 'canceled' "
                    "WHERE payment_id = %s",
                    (payment_id,),
                )

    return True


def get_payment_status(
    conn: Connection, order_id: int
) -> dict[str, Any] | None:
    """Платёж заказа (один на заказ) или None, если его ещё не создавали."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT {_PAYMENT_COLUMNS} FROM payments WHERE order_id = %s",
            (order_id,),
        )
        row = cur.fetchone()
    return dict(row) if row is not None else None
