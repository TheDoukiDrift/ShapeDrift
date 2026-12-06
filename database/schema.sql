-- =============================================================================
-- ShapeDrift — основная схема базы данных
--
-- Тема проекта: продажа готовых 3D-печатных изделий и услуга печати по STL.
-- Товар — изделие (products), его варианты — сочетание «материал × цвет»
-- (product_variants), у каждого варианта свой остаток и необязательная цена.
--
-- Файл идемпотентен: все объекты создаются через IF NOT EXISTS, поэтому
-- повторный запуск не меняет уже существующие таблицы и данные.
-- Денежные суммы хранятся только в NUMERIC, никогда в FLOAT.
--
-- Схема приведена ко 2НФ; оставшиеся денормализации (снимки в order_items,
-- orders.total, users.points_balance) обоснованы в docs/normalization.md и
-- не являются нарушением 2НФ.
-- =============================================================================


-- -----------------------------------------------------------------------------
-- 1. users — покупатели
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS users (
    id             BIGINT      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    phone          TEXT        NOT NULL UNIQUE,
    points_balance INTEGER     NOT NULL DEFAULT 0,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Телефон в формате +7XXXXXXXXXX: код страны и ровно 10 цифр номера.
    CONSTRAINT users_phone_format   CHECK (phone ~ '^\+7[0-9]{10}$'),
    -- Баланс баллов не может уйти в минус: списание проверяется приложением.
    CONSTRAINT users_points_nonneg  CHECK (points_balance >= 0)
);

COMMENT ON TABLE  users IS 'Покупатели магазина: телефон и текущий баланс баллов';
COMMENT ON COLUMN users.phone IS 'Телефон в формате +7XXXXXXXXXX, служит логином';
COMMENT ON COLUMN users.points_balance IS 'Текущий баланс баллов, не может быть отрицательным';


-- -----------------------------------------------------------------------------
-- 2. products — карточки изделий
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS products (
    id             BIGINT        GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name           TEXT          NOT NULL,
    name_en        TEXT,
    description    TEXT,
    description_en TEXT,
    category       TEXT          NOT NULL,
    brand          TEXT,
    sku            TEXT          NOT NULL UNIQUE,
    price          NUMERIC(12,2) NOT NULL,
    photo          TEXT,
    is_published   BOOLEAN       NOT NULL DEFAULT TRUE,
    created_at     TIMESTAMPTZ   NOT NULL DEFAULT now(),

    CONSTRAINT products_name_not_blank CHECK (btrim(name) <> ''),
    CONSTRAINT products_sku_not_blank  CHECK (btrim(sku) <> ''),
    -- Базовая цена всегда положительная: нулевая цена — это ошибка ввода.
    CONSTRAINT products_price_positive CHECK (price > 0)
);

COMMENT ON TABLE  products IS 'Карточка 3D-печатного изделия и его базовая цена';
COMMENT ON COLUMN products.name IS 'Название изделия на русском языке';
COMMENT ON COLUMN products.name_en IS 'Название на английском, NULL — показывается русское';
COMMENT ON COLUMN products.category IS 'Категория изделия: ваза, подставка, декор и т. п.';
COMMENT ON COLUMN products.brand IS
    'Бренд или дизайнер изделия, NULL — автор не указан; форма товара в админке шлёт это поле';
COMMENT ON COLUMN products.sku IS 'Код модели, уникальный и используется в поиске';
COMMENT ON COLUMN products.price IS 'Базовая цена модели, если у варианта нет своей цены';
COMMENT ON COLUMN products.photo IS 'Имя файла фотографии в каталоге статики';
COMMENT ON COLUMN products.is_published IS
    'FALSE — товар скрыт: не показывается в каталоге и не добавляется в корзину';


-- -----------------------------------------------------------------------------
-- 3. product_variants — варианты «материал × цвет»
--
-- Подпись «материал / цвет» отдельным столбцом не хранится: label зависел
-- только от (material, color) — части потенциального ключа
-- UNIQUE (product_id, material, color), — и это нарушало 2НФ.
-- Приложение выводит подпись как material || ' / ' || color при чтении.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS product_variants (
    id         BIGINT        GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_id BIGINT        NOT NULL
                   REFERENCES products (id) ON DELETE CASCADE,
    material   TEXT          NOT NULL,
    color      TEXT          NOT NULL,
    stock      INTEGER       NOT NULL DEFAULT 0,
    price      NUMERIC(12,2),

    -- Одно сочетание материала и цвета встречается у модели только один раз.
    CONSTRAINT product_variants_unique_combo UNIQUE (product_id, material, color),
    CONSTRAINT product_variants_stock_nonneg CHECK (stock >= 0),
    -- NULL означает «действует базовая цена товара», а не бесплатный вариант.
    CONSTRAINT product_variants_price_positive
        CHECK (price IS NULL OR price > 0),
    -- Ассортимент материалов расширяется (TPU, смолы и пр.), поэтому список
    -- открыт: проверяется только, что материал указан, а не пустая строка.
    CONSTRAINT product_variants_material_not_blank
        CHECK (btrim(material) <> ''),
    CONSTRAINT product_variants_color_not_blank CHECK (btrim(color) <> '')
);

COMMENT ON TABLE  product_variants IS
    'Варианты изделия: материал, цвет, остаток и цена; подпись «материал / цвет» '
    'вычисляется приложением как material || '' / '' || color и не хранится';
COMMENT ON COLUMN product_variants.material IS
    'Материал печати: PLA, PETG, ABS, TPU, смолы — список не ограничен';
COMMENT ON COLUMN product_variants.stock IS 'Остаток на складе, не может быть отрицательным';
COMMENT ON COLUMN product_variants.price IS
    'Цена варианта, NULL — берётся products.price через COALESCE(v.price, p.price)';


-- -----------------------------------------------------------------------------
-- 4. cart_items — корзина авторизованного покупателя
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cart_items (
    user_id    BIGINT      NOT NULL
                   REFERENCES users (id) ON DELETE CASCADE,
    variant_id BIGINT      NOT NULL
                   REFERENCES product_variants (id) ON DELETE CASCADE,
    qty        INTEGER     NOT NULL DEFAULT 1,
    added_at   TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Один вариант встречается в корзине одной строкой, количество суммируется.
    PRIMARY KEY (user_id, variant_id),
    CONSTRAINT cart_items_qty_range CHECK (qty BETWEEN 1 AND 99)
);

COMMENT ON TABLE  cart_items IS 'Выбранные варианты в корзине аккаунта';
COMMENT ON COLUMN cart_items.qty IS 'Количество штук, от 1 до 99';


-- -----------------------------------------------------------------------------
-- 5. guest_carts — гостевая корзина до входа
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS guest_carts (
    id             UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    merged_user_id BIGINT      REFERENCES users (id) ON DELETE RESTRICT,
    expires_at     TIMESTAMPTZ NOT NULL DEFAULT (now() + INTERVAL '8 hours'),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),

    CONSTRAINT guest_carts_expiry_after_creation CHECK (expires_at > created_at)
);

COMMENT ON TABLE  guest_carts IS 'Гостевая корзина, привязанная к случайному идентификатору из cookie';
COMMENT ON COLUMN guest_carts.id IS 'Случайный токен корзины, попадает в подписанную cookie';
COMMENT ON COLUMN guest_carts.merged_user_id IS
    'Покупатель, к которому корзина уже перенесена, защищает от повторного слияния; '
    'ON DELETE RESTRICT — SET NULL стёр бы отметку и разрешил слить корзину повторно';
COMMENT ON COLUMN guest_carts.expires_at IS 'Срок действия: 8 часов с момента создания или изменения';


-- -----------------------------------------------------------------------------
-- 6. guest_cart_items — позиции гостевой корзины
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS guest_cart_items (
    cart_id    UUID    NOT NULL
                   REFERENCES guest_carts (id) ON DELETE CASCADE,
    variant_id BIGINT  NOT NULL
                   REFERENCES product_variants (id) ON DELETE CASCADE,
    qty        INTEGER NOT NULL DEFAULT 1,

    PRIMARY KEY (cart_id, variant_id),
    CONSTRAINT guest_cart_items_qty_range CHECK (qty BETWEEN 1 AND 99)
);

COMMENT ON TABLE  guest_cart_items IS 'Выбранные варианты в гостевой корзине';
COMMENT ON COLUMN guest_cart_items.qty IS 'Количество штук, от 1 до 99';


-- -----------------------------------------------------------------------------
-- 7. orders — заказы
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS orders (
    id             BIGINT        GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id        BIGINT        NOT NULL
                       REFERENCES users (id) ON DELETE RESTRICT,
    recipient_name TEXT          NOT NULL,
    address        TEXT          NOT NULL,
    status         TEXT          NOT NULL DEFAULT 'new',
    total          NUMERIC(12,2) NOT NULL,
    points_spent   INTEGER       NOT NULL DEFAULT 0,
    points_earned  INTEGER       NOT NULL DEFAULT 0,
    checkout_token UUID          NOT NULL UNIQUE,
    created_at     TIMESTAMPTZ   NOT NULL DEFAULT now(),

    CONSTRAINT orders_status_allowed
        CHECK (status IN ('new', 'accepted', 'completed', 'rejected', 'cancelled')),
    CONSTRAINT orders_total_nonneg    CHECK (total >= 0),
    CONSTRAINT orders_points_nonneg   CHECK (points_spent >= 0 AND points_earned >= 0),
    CONSTRAINT orders_recipient_not_blank CHECK (btrim(recipient_name) <> ''),
    CONSTRAINT orders_address_not_blank   CHECK (btrim(address) <> '')
);

COMMENT ON TABLE  orders IS 'Заказ покупателя: получатель, адрес, состояние, итоговая сумма и движение баллов';
COMMENT ON COLUMN orders.status IS 'new — новый, accepted — принят, completed — выполнен, rejected/cancelled — отказ';
COMMENT ON COLUMN orders.recipient_name IS 'Имя получателя заказа, введённое на форме оформления';
COMMENT ON COLUMN orders.address IS 'Адрес доставки заказа, введённый на форме оформления';
COMMENT ON COLUMN orders.total IS 'Итоговая сумма заказа в рублях, рассчитанная сервером';
COMMENT ON COLUMN orders.checkout_token IS
    'Токен формы оформления, UNIQUE не даёт создать второй заказ при повторной отправке';
COMMENT ON COLUMN orders.user_id IS
    'ON DELETE RESTRICT: покупателя с заказами удалить нельзя, история сохраняется';


-- -----------------------------------------------------------------------------
-- 8. order_items — снимок позиций заказа
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS order_items (
    id            BIGINT        GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id      BIGINT        NOT NULL
                      REFERENCES orders (id) ON DELETE CASCADE,
    variant_id    BIGINT        NOT NULL
                      REFERENCES product_variants (id) ON DELETE RESTRICT,
    product_name  TEXT          NOT NULL,
    variant_label TEXT          NOT NULL,
    photo         TEXT,
    price         NUMERIC(12,2) NOT NULL,
    qty           INTEGER       NOT NULL,

    CONSTRAINT order_items_price_nonneg CHECK (price >= 0),
    CONSTRAINT order_items_qty_range    CHECK (qty BETWEEN 1 AND 99)
);

COMMENT ON TABLE  order_items IS
    'Позиции заказа: ссылка на вариант и снимок названия, варианта, фото и цены на момент покупки';
COMMENT ON COLUMN order_items.variant_id IS
    'Вариант, который купили: по нему возвращается остаток при отмене или отклонении заказа; '
    'ON DELETE RESTRICT — вариант из истории заказов удалить нельзя';
COMMENT ON COLUMN order_items.product_name IS 'Название изделия на момент оформления';
COMMENT ON COLUMN order_items.variant_label IS 'Подпись варианта на момент оформления';
COMMENT ON COLUMN order_items.photo IS 'Фото изделия на момент оформления, NULL — фото не было';
COMMENT ON COLUMN order_items.price IS 'Цена одной штуки в рублях с учётом цены варианта';

-- Индивидуальная печать не расходует товарный остаток. При оформлении меняется
-- только владелец строки, без копирования файла и без пересчёта цены.
CREATE TABLE IF NOT EXISTS stl_prints (
    id             BIGINT        GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    guest_cart_id  UUID          REFERENCES guest_carts (id) ON DELETE CASCADE,
    user_id        BIGINT        REFERENCES users (id) ON DELETE CASCADE,
    order_id       BIGINT        REFERENCES orders (id) ON DELETE CASCADE,
    filename       TEXT          NOT NULL,
    material       TEXT          NOT NULL,
    scale_percent  INTEGER       NOT NULL CHECK (scale_percent BETWEEN 1 AND 1000),
    -- Те же диапазоны, что проверяет backend.stl_calc._validate_input.
    layer_height   NUMERIC       NOT NULL CHECK (layer_height BETWEEN 0.05 AND 0.8),
    infill         NUMERIC       NOT NULL CHECK (infill BETWEEN 0 AND 1),
    dimensions_mm  JSONB         NOT NULL,
    price          NUMERIC(12,2) NOT NULL CHECK (price > 0),
    data           BYTEA         NOT NULL CHECK (octet_length(data) BETWEEN 1 AND 20971520),

    CONSTRAINT stl_prints_one_owner CHECK (num_nonnulls(guest_cart_id, user_id, order_id) = 1)
);
CREATE INDEX IF NOT EXISTS stl_prints_guest_idx ON stl_prints (guest_cart_id) WHERE guest_cart_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS stl_prints_user_idx ON stl_prints (user_id) WHERE user_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS stl_prints_order_idx ON stl_prints (order_id) WHERE order_id IS NOT NULL;


-- -----------------------------------------------------------------------------
-- 9. points_ledger — история баллов
--
-- user_id в таблице не хранится: он зависел только от order_id — части
-- потенциального ключа UNIQUE (order_id, kind), — и это нарушало 2НФ.
-- Покупатель определяется JOIN'ом points_ledger.order_id → orders.user_id.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS points_ledger (
    id         BIGINT      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id   BIGINT      NOT NULL
                   REFERENCES orders (id) ON DELETE CASCADE,
    kind       TEXT        NOT NULL,
    amount     INTEGER     NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Одна операция каждого вида на заказ: повторное начисление невозможно.
    CONSTRAINT points_ledger_unique_kind UNIQUE (order_id, kind),
    CONSTRAINT points_ledger_kind_allowed
        CHECK (kind IN ('spend', 'earn', 'refund')),
    -- Списание хранится со знаком минус, начисление и возврат — с плюсом.
    CONSTRAINT points_ledger_amount_sign CHECK (
        (kind = 'spend'  AND amount < 0) OR
        (kind IN ('earn', 'refund') AND amount > 0)
    )
);

COMMENT ON TABLE  points_ledger IS
    'Операции с баллами: списание, начисление и возврат по заказу; '
    'покупатель определяется через JOIN orders ON orders.id = points_ledger.order_id';
COMMENT ON COLUMN points_ledger.order_id IS
    'Заказ, к которому относится операция; покупатель — orders.user_id через JOIN';
COMMENT ON COLUMN points_ledger.kind IS 'spend — списание, earn — начисление, refund — возврат';
COMMENT ON COLUMN points_ledger.amount IS 'Сумма со знаком: списание отрицательное, остальные положительные';


-- =============================================================================
-- Индексы
--
-- Индексы на внешние ключи нужны для быстрых проверок REFERENCES при удалении
-- и для соединений. Там, где внешний ключ уже является ведущим столбцом
-- первичного ключа или UNIQUE-ограничения, отдельный индекс не создаётся:
--   cart_items         — PK (user_id, variant_id) покрывает user_id
--   guest_cart_items   — PK (cart_id, variant_id) покрывает cart_id
--   product_variants   — UNIQUE (product_id, material, color) покрывает product_id
--   points_ledger      — UNIQUE (order_id, kind) покрывает order_id
-- =============================================================================

-- Поиск по названию и коду модели в каталоге.
-- Поиск в приложении идёт через ILIKE '%…%', а B-tree для такого шаблона не
-- используется: индекс оставлен для сортировки по name, точного равенства и
-- префиксного LIKE 'abc%'. Полнотекстовому поиску по подстроке нужен pg_trgm
-- (GIN/GiST по триграммам) — добавляется позже, если он понадобится.
-- UNIQUE(sku) уже создаёт индекс по products.sku, отдельный не нужен.
CREATE INDEX IF NOT EXISTS idx_products_name     ON products (name);
CREATE INDEX IF NOT EXISTS idx_products_category ON products (category);

-- Обратные ссылки на вариант из корзин.
CREATE INDEX IF NOT EXISTS idx_cart_items_variant       ON cart_items (variant_id);
CREATE INDEX IF NOT EXISTS idx_guest_cart_items_variant ON guest_cart_items (variant_id);

-- Уборка просроченных гостевых корзин и поиск по уже перенесённым.
CREATE INDEX IF NOT EXISTS idx_guest_carts_expires_at     ON guest_carts (expires_at);
CREATE INDEX IF NOT EXISTS idx_guest_carts_merged_user_id ON guest_carts (merged_user_id);

-- Личный кабинет: заказы покупателя от новых к старым, фильтр по статусу.
CREATE INDEX IF NOT EXISTS idx_orders_user_created ON orders (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_orders_status       ON orders (status);

-- Позиции заказа и история баллов покупателя.
CREATE INDEX IF NOT EXISTS idx_order_items_order_id   ON order_items (order_id);
-- Возврат остатка и запрет удаления варианта, который уже продавали.
CREATE INDEX IF NOT EXISTS idx_order_items_variant_id ON order_items (variant_id);

-- История баллов покупателя выбирается JOIN'ом points_ledger → orders по
-- order_id: отдельный индекс по покупателю в points_ledger не нужен, потому
-- что user_id в таблице не хранится (устранена частичная зависимость от
-- order_id). Для соединения работает idx_orders_user_created, для поиска
-- операций заказа — UNIQUE (order_id, kind).
