# hub-kit

Общие детали для приложений The Hub: Postbox, roll, cockpit и тех, что появятся.

Код, который уже живёт в нескольких приложениях в виде копий, переезжает сюда.
Каждая тяжёлая часть ставится отдельным extra, поэтому приложение тянет только то, чем пользуется.

## Модули

| Модуль | Extra | Что делает |
|---|---|---|
| `hub_kit.auth.telegram` | `telegram` | Вход через Telegram: OpenID Connect с PKCE и проверкой ID token |
| `hub_kit.auth.google` | `google` | Вход через Google: OAuth с PKCE, возвращает ID, имя и подтверждённую почту |
| `hub_kit.auth.sessions` | не нужен | Правила серверных сессий: токен, его хеш и сроки. [Дизайн и требования к хранилищу](docs/design-sessions.md) |
| `hub_kit.admin` | `admin` | Админский API для cockpit: режим регистрации, приглашения, пользователи |
| `hub_kit.logs` | не нужен | Логи в JSON с маскированием секретов и `request_id`: [стандарт и подключение](docs/logging.md) |

## Подключение

Нужен Python 3.15 или новее. Приложение на более старом Python остаётся на последней версии `1.x`, пока не перейдёт.

Пакет не публикуется в PyPI, его ставят из git по тегу релиза:

```toml
# pyproject.toml приложения (Poetry)
[tool.poetry.dependencies]
hub-kit = { git = "https://github.com/katrinio/hub-kit.git", tag = "v1.0.1", extras = ["telegram"] }
```

```toml
# pyproject.toml приложения (PEP 621)
dependencies = ["hub-kit[telegram] @ https://github.com/katrinio/hub-kit/archive/refs/tags/v1.0.1.tar.gz"]
```

Архив тега ставится без `git`, поэтому подходит для образов `python:*-slim`.
Репозиторий публичный, так что ключи сборке Docker не нужны.

## Вход через Telegram

```python
from hub_kit.auth import telegram

# /auth/telegram
state, nonce, verifier = telegram.login_secrets()
# сохранить f"{state}.{nonce}.{verifier}" в короткоживущую httponly-cookie
redirect_to(telegram.authorization_url(client_id, redirect_uri, state, nonce, verifier))

# /auth/telegram/callback?state=...&code=...
# сначала сравнить state из запроса и из cookie через hmac.compare_digest
claims = await telegram.async_identity(client_id, client_secret, redirect_uri, code, verifier, nonce)
telegram_id = claims["id"]  # всегда int
```

Для синхронного кода есть `telegram.identity(...)` с теми же параметрами.

Ошибки:

- `httpx.HTTPError`: Telegram недоступен или отклонил code;
- `jwt.PyJWTError`: неверная подпись, `aud`, `iss` или срок действия токена;
- `telegram.TelegramIdentityError`: всё остальное (нет ключа, неверный `nonce`, неверный ID пользователя).

## Вход через Google

```python
from hub_kit.auth import google

# /auth/google: сохранить случайные state и verifier в короткоживущую httponly-cookie
redirect_to(google.authorization_url(client_id, redirect_uri, state, verifier))

# /auth/google/callback?state=...&code=...
# сначала сравнить state из запроса и из cookie через hmac.compare_digest
sub, name, email = await google.async_identity(client_id, client_secret, redirect_uri, code, verifier)
```

Пользователя узнавать по `sub`: имя и почта могут измениться. `name` и `email` могут быть `None`,
`email` заполнен, только если Google его подтвердил.

Ошибки:

- `httpx.HTTPError`: Google недоступен или отклонил code;
- `google.GoogleIdentityError`: в ответе нет нужных данных.

## Сессии

Модуль не хранит сессии и не знает о базе, cookie и фреймворке. Он отвечает за токен, его хеш и сроки:

```python
from datetime import timedelta
from hub_kit.auth import sessions

POLICY = sessions.Policy(idle=timedelta(days=14), absolute=timedelta(days=30))  # сроки задаёт приложение

# вход: токен в cookie, в базу только хеш
token = sessions.new_token()
save(digest=sessions.digest(token), created_at=now, last_seen_at=now)

# запрос
row = find(sessions.digest(cookie))
if row is None or POLICY.refusal(row.created_at, row.last_seen_at, now):
    ...  # войти снова
elif POLICY.stale(row.last_seen_at, now):
    ...  # записать last_seen_at = now
```

Отзыв, блокировку пользователя и одновременные запросы обеспечивает хранилище приложения. Что оно обязано соблюдать,
с готовым SQL и правилами для cookie: [docs/design-sessions.md](docs/design-sessions.md).

## Админский API

Адреса и формат ответов: это договор с cockpit, он одинаковый у всех сервисов. Сервис передаёт свои
функции для работы с базой, обычные или `async`.

```python
from hub_kit import admin

backend = admin.Backend(
    registration=...,  # -> "open" | "invite" | "closed"
    set_registration=...,  # (режим)
    issue_invitation=...,  # -> (код, срок действия)
    users=...,  # -> список admin.User
    approve=...,  # (id из адреса) -> admin.User или None, если такого нет
    disable=...,
    enable=...,
    analytics_enabled=...,  # необязательно: -> bool, собирает ли сервис аналитику вообще
)
app.include_router(admin.create_router(token, backend, "https://app.example"))
```

Если в сервисе есть аналитика с согласием пользователей, он заполняет `admin.User.analytics`: `on` (согласие),
`off` (отказ), `ask` (ещё не ответил) или `excluded` (исключён из сбора, что бы он ни ответил). Глобальное состояние
сбора на это поле не влияет, его отдаёт `analytics_enabled` в `GET /admin-api/settings`. Остальным сервисам ничего
менять не нужно: поле будет `null`, а в настройках `analytics_enabled` не появится.

Без токена все адреса отвечают 404. `/admin-api/` нужно закрыть от интернета в nginx.

## Что остаётся в приложениях

Таблица сессий и её транзакции, cookie, CSRF, пользователи и инвайты.

## Разработка

```bash
poetry install
poetry run pre-commit install
poetry run ruff check . && poetry run mypy src && poetry run pytest
```

Версии выпускает semantic-release при пуше в `main`, по префиксам Conventional Commits:
`fix:` даёт patch, `feat:` даёт minor, `feat!:` или `BREAKING CHANGE:` даёт major.
