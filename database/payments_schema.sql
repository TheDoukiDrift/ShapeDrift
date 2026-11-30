-- =============================================================================
-- ShapeDrift — таблица платежей ЮKassa (дополнительная глава 4 методички)
--
-- Одна строка — одна попытка оплаты заказа. Заказ ссылается на платёж через
-- payments.order_id; UNIQUE (order_id) держит «один платёж на заказ», а
-- UNIQUE (idempotency_key) и UNIQUE (payment_id) не дают создать дубль при
-- повторной отправке формы или повторном уведомлении провайдера.
--
-- Сумма хранится снимком на момент платежа (NUMERIC, не FLOAT): возврат и
-- сверка вебхука сравнивают именно её, а не текущий orders.total.
--
-- Файл идемпотентен: все объекты создаются через IF NOT EXISTS, поэтому
-- повторный запуск не меняет существующую таблицу и данные.
-- =============================================================================


-- -----------------------------------------------------------------------------
-- payments — платёж заказа
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS payments (
    id              BIGINT        GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id        BIGINT        NOT NULL
                        REFERENCES orders (id) ON DELETE CASCADE,
    -- Идентификатор платежа в ЮKassa; NULL, пока провайдер не ответил.
    payment_id      TEXT          UNIQUE,
    status          TEXT          NOT NULL DEFAULT 'pending',
    amount          NUMERIC(12,2) NOT NULL,
    -- Ключ идемпотентности запроса (checkout_token заказа): повтор с тем же
    -- ключом не создаёт второй платёж, поэтому он UNIQUE и NOT NULL.
    idempotency_key TEXT          NOT NULL UNIQUE,
    created_at      TIMESTAMPTZ   NOT NULL DEFAULT now(),
    paid_at         TIMESTAMPTZ,

    -- У заказа ровно один платёж: повторное оформление не плодит записи.
    CONSTRAINT payments_order_unique UNIQUE (order_id),
    -- demo — учебный режим без сети; остальные — статусы ЮKassa.
    CONSTRAINT payments_status_allowed CHECK (
        status IN ('demo', 'pending', 'waiting_for_capture', 'succeeded', 'canceled')
    ),
    -- Платёж всегда на положительную сумму: нулевой заказ оплачивать нечем.
    CONSTRAINT payments_amount_positive CHECK (amount > 0),
    -- Отметка оплаты появляется только вместе со статусом succeeded.
    CONSTRAINT payments_paid_at_only_when_succeeded CHECK (
        paid_at IS NULL OR status = 'succeeded'
    )
);

COMMENT ON TABLE  payments IS
    'Попытки оплаты заказа через ЮKassa: ключ идемпотентности, сумма и статус';
COMMENT ON COLUMN payments.order_id IS
    'Заказ, который оплачивается; UNIQUE — один платёж на заказ';
COMMENT ON COLUMN payments.payment_id IS
    'Идентификатор платежа в ЮKassa, NULL пока провайдер не ответил; UNIQUE против дублей';
COMMENT ON COLUMN payments.status IS
    'demo — учебный режим, pending/waiting_for_capture/succeeded/canceled — статусы ЮKassa';
COMMENT ON COLUMN payments.amount IS
    'Сумма платежа на момент создания, снимок orders.total после скидки';
COMMENT ON COLUMN payments.idempotency_key IS
    'Значение заголовка Idempotence-Key (checkout_token заказа); UNIQUE не даёт создать второй платёж';
COMMENT ON COLUMN payments.paid_at IS
    'Момент подтверждения оплаты вебхуком payment.succeeded, иначе NULL';


-- -----------------------------------------------------------------------------
-- Индексы
--
-- UNIQUE (order_id), UNIQUE (payment_id) и UNIQUE (idempotency_key) уже
-- создают индексы: поиск платежа вебхуком по payment_id и заказа по
-- order_id работают через них. Отдельный индекс нужен только для выборки
-- по статусу (сверка «сколько оплачено»).
-- -----------------------------------------------------------------------------
CREATE INDEX IF NOT EXISTS idx_payments_status ON payments (status);
