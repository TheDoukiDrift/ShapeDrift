-- =============================================================================
-- ShapeDrift — служебные таблицы входа администратора
--
-- Три таблицы обслуживают панель управления и не связаны внешними ключами
-- с таблицами магазина:
--   admin_auth_state        — логин и хеш пароля администратора (одна строка)
--   admin_login_challenges  — одноразовые попытки входа с кодом подтверждения
--   admin_sessions          — действующие сеансы панели
--
-- Файл идемпотентен: повторный запуск не меняет существующие таблицы.
-- =============================================================================


-- -----------------------------------------------------------------------------
-- 1. admin_auth_state — состояние входа администратора
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS admin_auth_state (
    id            SMALLINT    PRIMARY KEY DEFAULT 1,
    login         TEXT        NOT NULL UNIQUE,
    password_hash TEXT        NOT NULL,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Таблица хранит ровно одну строку с учётными данными администратора.
    CONSTRAINT admin_auth_state_singleton   CHECK (id = 1),
    CONSTRAINT admin_auth_state_login_not_blank CHECK (btrim(login) <> ''),
    CONSTRAINT admin_auth_state_hash_not_blank  CHECK (btrim(password_hash) <> '')
);

COMMENT ON TABLE  admin_auth_state IS 'Логин и хеш пароля администратора, одна строка';
COMMENT ON COLUMN admin_auth_state.id IS 'Всегда 1: таблица рассчитана на одного администратора';
COMMENT ON COLUMN admin_auth_state.password_hash IS 'Хеш пароля, открытый пароль не хранится';
COMMENT ON COLUMN admin_auth_state.updated_at IS 'Когда последний раз менялись учётные данные';


-- -----------------------------------------------------------------------------
-- 2. admin_login_challenges — одноразовые попытки входа
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS admin_login_challenges (
    id            BIGINT      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    code          TEXT        NOT NULL,
    attempts      SMALLINT    NOT NULL DEFAULT 0,
    expires_at    TIMESTAMPTZ NOT NULL DEFAULT (now() + INTERVAL '5 minutes'),
    blocked_until TIMESTAMPTZ,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Код подтверждения — шесть цифр.
    CONSTRAINT admin_login_challenges_code_format CHECK (code ~ '^[0-9]{6}$'),
    -- После пятой ошибки попытки исчерпаны и ставится блокировка.
    CONSTRAINT admin_login_challenges_attempts_range CHECK (attempts BETWEEN 0 AND 5),
    CONSTRAINT admin_login_challenges_expiry_after_creation CHECK (expires_at > created_at)
);

COMMENT ON TABLE  admin_login_challenges IS
    'Одноразовые попытки входа: код подтверждения, счётчик ошибок и блокировка';
COMMENT ON COLUMN admin_login_challenges.code IS 'Одноразовый код подтверждения из шести цифр';
COMMENT ON COLUMN admin_login_challenges.attempts IS 'Число неудачных попыток, от 0 до 5';
COMMENT ON COLUMN admin_login_challenges.expires_at IS 'Код действует 5 минут с момента создания';
COMMENT ON COLUMN admin_login_challenges.blocked_until IS
    'Блокировка входа на 5 минут после 5 ошибок, NULL — блокировки нет';


-- -----------------------------------------------------------------------------
-- 3. admin_sessions — действующие сеансы панели
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS admin_sessions (
    id         UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL DEFAULT (now() + INTERVAL '8 hours'),

    CONSTRAINT admin_sessions_expiry_after_creation CHECK (expires_at > created_at)
);

COMMENT ON TABLE  admin_sessions IS 'Действующие сеансы администратора';
COMMENT ON COLUMN admin_sessions.id IS 'Токен сеанса, хранится в подписанной cookie';
COMMENT ON COLUMN admin_sessions.expires_at IS 'Срок действия сеанса, по умолчанию 8 часов';


-- =============================================================================
-- Индексы: уборка просроченных записей при входе и проверке сеанса.
-- =============================================================================
CREATE INDEX IF NOT EXISTS idx_admin_login_challenges_expires_at
    ON admin_login_challenges (expires_at);
CREATE INDEX IF NOT EXISTS idx_admin_login_challenges_blocked_until
    ON admin_login_challenges (blocked_until);

CREATE INDEX IF NOT EXISTS idx_admin_sessions_expires_at
    ON admin_sessions (expires_at);
