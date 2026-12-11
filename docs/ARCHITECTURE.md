# BlinkParse — архитектура и контракты данных

> Единый источник правды для бэкенда (`app/`) и UI (`static/index.html`).
> Любое поле, которого здесь нет, не существует. Меняем контракт — сначала правим этот файл.

---

## 0. Три браузера — не путать

| # | Что | Кто запускает | Зачем |
|---|---|---|---|
| A | **UI-окно** (`--app`, профиль `%LOCALAPPDATA%\BlinkParse\ui-<chrome\|edge\|chromium>`) | `launcher.py` | показывает `static/index.html` |
| B | **Скрейпер** (headless Chromium из Playwright) | `lifespan` FastAPI, один на приложение | рендер целевых сайтов |
| C | **ИИ-браузер** (ваш Chrome/Edge с вкладками DeepSeek / Gemini / Qwen / Kimi) | `blinkparse.bat` (`ai_browser.ensure()` до старта сервера) | LLM-слой: Playwright `connect_over_cdp(CDP_URL)` |

Все три работают через **один** экземпляр `async_playwright()` в одном event loop.

---

## 1. Подача окна (без изменений)

Выбран режим Chromium `--app=` (Chrome → Edge → Chromium из Playwright → обычная вкладка). Edge не первым:
со свежим профилем он может проигнорировать `--app` (первый запуск, MSN-согласие, неявный вход в аккаунт Microsoft).
Это окно — отдельный процесс браузера со своим профилем, ваш обычный Chrome/Edge и его вкладки не затрагиваются.
Почему так:
ноль зависимостей, отдельный процесс, нет конфликта потоков. `pywebview` отклонён: требует главный поток
и `pythonnet`, из-за чего uvicorn и Playwright пришлось бы уносить в фоновый поток со своим loop.

**Единая точка входа — `blinkparse.bat`** (= `python -m app [--mode app|web|none] [--port N] [--desktop N] [--no-ai-browser] [--keep-ai-browser]`):
0. `ai_browser.ensure(desktop=2)`: ИИ-браузер не запущен → запуск на виртуальном столе 2 и возврат на исходный (§2);
   запущен, но у какого-то чата нет вкладки (`/json/list` + `plan_tabs`) **или его окно не на столе 2** → `--arrange` на
   столе 2: недостающие окна открываются, «чужие по столу» переоткрываются там (новое окно с тем же URL, затем старое
   закрывается; логин в cookies сохраняется); всё на месте → ничего. Стол окна: временный уникальный `document.title`
   вкладки чата → окно с таким заголовком (`EnumWindows`) → `IVirtualDesktopManager::GetWindowDesktopId`
   (документированный API; переносить окна чужого процесса он не умеет, поэтому — переоткрытие) Неудача не мешает старту: ИИ-браузер можно запустить кнопкой в UI;
1. свободный порт (8000 или случайный) → `uvicorn.Server(Config(loop="none")).serve()` через `asyncio.run`;
2. после старта — окно `--app=http://127.0.0.1:PORT --user-data-dir=<ui-KIND> --window-size=1200,820 --no-first-run --no-default-browser-check --disable-sync`
   (свой профиль на каждый браузер, не общий с вашим обычным);
3. процесс окна завершился → `server.should_exit = True`; если процесс вернулся мгновенно — работаем до Ctrl+C;
4. сервер остановлен (окно закрыто или Ctrl+C) → `ai_browser.shutdown(desktop)`, если не `--no-ai-browser`,
   не `--keep-ai-browser` и `AI_BROWSER_ON_EXIT=close` (по умолчанию): CDP `Browser.close` (штатное закрытие —
   cookies и storage профиля сохраняются; ждём до 10 с, пока порт 9222 не освободится), затем стол N удаляется
   (переход на него, Win+Ctrl+F4, возврат на исходный), **только если на нём не осталось других окон**
   (`EnumWindows` + `GetWindowDesktopId`); иначе в консоль пишется, какие окна мешают, и стол остаётся.
   Вручную: `python -m app.ai_browser --close [--desktop N]`.

Windows: Playwright требует `ProactorEventLoop`; `uvicorn --reload/--workers` переключает на Selector → падение.
Поэтому никакого `--reload`, один процесс, один loop.

---

## 2. ИИ-браузер (C): подготовка и безопасность

Запускается из `blinkparse.bat` (шаг 0 в §1). Вручную: `python -m app.ai_browser [--desktop N] [--stay] [--arrange] [--close] [--providers a,b]`:
1. переключается на виртуальный рабочий стол Windows №2 (по умолчанию; создаёт его через Win+Ctrl+D, если нет;
   текущий стол читается из реестра `Explorer\VirtualDesktops`, переключение — Win+Ctrl+←/→);
2. запускает Chrome (или Edge):
   `--remote-debugging-port=9222 --user-data-dir="%LOCALAPPDATA%\BlinkParse\ai-browser" --disable-background-timer-throttling --disable-renderer-backgrounding --disable-backgrounding-occluded-windows`;
3. через CDP открывает **по отдельному окну на каждый чат** (`start_url` из `chat_providers.json`, `Target.createTarget {newWindow: true}`),
   раскладывает их сеткой 2×2 по рабочей области экрана (`Browser.setWindowBounds`), закрывает пустые вкладки;
4. возвращает пользователя на исходный стол (окна остаются на столе 2).
Если браузер уже запущен, окна только переставляются на текущем столе (окна чужого процесса нельзя перенести
на другой виртуальный стол без недокументированного API). `--arrange` — только переставить.
- **Отдельный профиль обязателен:** Chrome 136+ игнорирует `--remote-debugging-port` для профиля по умолчанию.
  Логинитесь в чаты один раз в этом профиле — сессии сохраняются (до выхода по инициативе самого сайта).
  Вход, выход и смена аккаунта — из интерфейса, панель «Аккаунты» (§5 «Аккаунты»). Запустить ИИ-браузер можно
  кнопкой в UI (`POST /api/ai-browser/start` = `python -m app.ai_browser`).
- **Безопасность:** открытый CDP-порт = полный контроль над этим профилем для любого локального процесса.
  Порт слушает только `127.0.0.1`; держите в этом профиле только ИИ-чаты, не банки/почту.
- Флаги `--disable-*-throttling/backgrounding` нужны, чтобы фоновые вкладки продолжали рендерить стриминг ответа.
  Дополнительно на каждую вкладку шлём CDP `Emulation.setFocusEmulationEnabled {enabled: true}`.
- Можно открыть несколько вкладок одного провайдера (например, 2× DeepSeek) — они работают параллельно.
- Условия использования веб-чатов могут ограничивать автоматизацию — ответственность за использование на вас.
- Капчу/логин **решает человек**: приложение только ждёт и подсвечивает вкладку (`bring_to_front`).

---

## 3. Структура проекта

```
BlinkParse/
├─ app/
│  ├─ __main__.py             CLI → launcher
│  ├─ launcher.py             порт, uvicorn.Server, окно --app, ожидание закрытия
│  ├─ ai_browser.py           запуск ИИ-браузера (C): окно на чат, сетка 2×2, виртуальный рабочий стол 2
│  ├─ main.py                 FastAPI: lifespan (Playwright, скрейпер, CDP), роуты, static/
│  ├─ config.py               pydantic-settings (.env) + загрузка chat_providers.json
│  ├─ schemas.py              ВСЕ Pydantic-контракты
│  ├─ browser.py              скрейпер (B): fetch, блокировка тяжёлых ресурсов, сбор ссылок
│  ├─ markdown.py             DOM → Markdown, нормализация, чанки
│  ├─ web_llm.py              ИИ-браузер (C): CDP, скан вкладок, пул TabSlot, отправка промпта, ожидание ответа
│  ├─ jsonx.py                извлечение/ремонт JSON из текста ответа
│  ├─ prompts.py              подробные промпты Router / Worker / Critic (+ repair)
│  ├─ agents.py               run_router / run_worker / run_critic, fallback по провайдерам
│  ├─ postprocess.py          приведение типов, дедуп, grounding, применение Critic, сортировка, limit
│  ├─ pipeline.py             оркестрация job, Semaphore'ы, конвейер fetch→extract, отмена
│  ├─ jobs.py                 JobManager, буфер событий, SSE с replay по Last-Event-ID
│  ├─ history.py              история задач на диске (index.json + запись на задачу)
│  ├─ presets.py              категории результата: встроенные (presets.json) + свои (presets.user.json)
│  └─ release.py              выпуск версии: python -m app.release minor|patch|major [--dry-run]
├─ static/index.html          весь UI одним файлом (vanilla HTML/CSS/JS)
├─ chat_providers.json        правила работы с веб-чатами (селекторы, действия, таймауты)
├─ tests/                     pytest: фикстурный сайт, FakeWebChat, e2e
├─ .env.example · requirements.txt · blinkparse.bat (единственный запуск)
└─ docs/ARCHITECTURE.md
```
Зависимости: `fastapi`, `uvicorn`, `playwright`, `pydantic-settings`, `markdownify` (+`beautifulsoup4`);
тесты: `pytest`, `pytest-asyncio`, `httpx`. **Нет** `openai`, нет API-ключей.

---

## 4. Конфигурация

### `.env`
```ini
CDP_URL=http://127.0.0.1:9222
CHAT_PROVIDERS_FILE=chat_providers.json

# Роли: веб-провайдеры в порядке приоритета (id из chat_providers.json)
ROUTER_PROVIDERS=gemini,deepseek
WORKER_PROVIDERS=deepseek,qwen,gemini
CRITIC_PROVIDERS=kimi,deepseek
WRITER_PROVIDERS=deepseek,kimi,gemini   # текст текстовых пресетов (Telegram-пост, выжимка)
PRESETS_FILE=presets.json
PRESETS_USER_FILE=             # пусто → %LOCALAPPDATA%\BlinkParse\presets.user.json (правки промптов пользователем)
WRITER_PAGE_CHARS=6000         # текст стартовой страницы для Writer рядом со строками

# Лимиты
MAX_PAGES=20
BROWSER_CONCURRENCY=4          # вкладок скрейпера
WORKER_CONCURRENCY=6           # одновременных Worker-вызовов (фактически ≤ числа свободных ИИ-вкладок)
PAGE_TIMEOUT_MS=30000
PROMPT_MAX_CHARS=20000         # жёсткий потолок длины промпта в чат
ROUTER_PAGE_CHARS=9000
MAX_LINKS_FOR_ROUTER=150
WORKER_CHUNK_CHARS=14000       # длинная страница → чанки с перекрытием 600
MAX_CHUNKS_PER_PAGE=5
CRITIC_BATCH_ROWS=120
NEW_CHAT_EACH_CALL=true        # каждый вызов — в чистом чате
BLOCKED_POLICY=skip            # капча/вход во вкладке: skip — пропустить её (если есть другая вкладка для роли), wait — ждать
BLOCKED_RECHECK_S=30           # пропущенная вкладка снова предлагается через N с
HISTORY_DIR=                   # пусто → %LOCALAPPDATA%\BlinkParse\history
HISTORY_KEEP=200
```

### `presets.json` — пресеты результата
```jsonc
{"presets": [
  {"id": "table", "title": "Таблица", "output": "table", "description": "…", "query": ""},
  {"id": "telegram", "title": "Telegram-пост", "output": "text",
   "description": "…",
   "query": "Сделай пост для Telegram о том, что есть на этой странице",   // подставляется в пустой запрос
   "router_hint": "…",          // добавляется в промпт Router: какие колонки нужны для текста
   "prompt": "…"}               // инструкции Writer (системный промпт пресета), пользователь может править
]}
```
`output: "table"` — обычный пайплайн. `output: "text"` — после `finalize` стадия `write`: роль **Writer** (по
`WRITER_PROVIDERS`) получает промпт пресета, запрос пользователя, финальные строки (`<rows>`, только непустые поля
+ `_source`) и текст стартовой страницы (`<page>`, до `WRITER_PAGE_CHARS`) и отвечает `{"text": str}`.
Промпт: `JobRequest.preset_prompt` (правка на одну задачу) → сохранённый пользователем → встроенный.
**Свои категории** пользователя и его правки встроенных промптов — в `presets.user.json` (вне репозитория,
обновления их не затирают): `{"prompts": {"telegram": str}, "presets": [{"id": "u-otzyvy", "title", "output",
"description", "query", "router_hint", "prompt"}]}`. id своей категории = `u-` + транслит названия (`-2`, `-3` при
совпадении), до 50 штук. Своя категория `text` без `router_hint` → Router получает общую подсказку
(одна строка на предмет текста: заголовок, derived-пересказ и пункты, факты, ссылка); `table` — это просто
сохранённый запрос (`query`) и, при желании, `router_hint`. Writer не ответил → задача всё равно `completed`, `text: null`, `warn` в логе.
Встроенные: `table`, `telegram` (заголовок, абзацы и пункты с эмодзи по смыслу, ⚠️ ограничения, 🔗 ссылка,
хэштеги, ≤ 900 символов), `digest` (Markdown: заголовок, суть, пункты, вывод, источник).

### `chat_providers.json`
```jsonc
{
  "version": 1,
  "defaults": {
    "timeouts": {
      "new_chat_ms": 15000,       // подготовка чистого чата
      "input_ms": 10000,          // поиск поля ввода
      "response_start_ms": 30000, // до появления ответа / кнопки stop
      "response_total_ms": 240000,// весь ответ
      "stable_ms": 1500,          // текст ответа не меняется N мс + нет stop → готово
      "block_wait_ms": 60000,     // ожидание ручного решения логина/капчи
      "poll_ms": 250
    },
    "input_methods": ["fill", "insert_text", "paste"],  // порядок попыток вставки
    "blocked": {
      "captcha": ["iframe[src*='challenges.cloudflare.com']", "#challenge-form", "#cf-challenge-running"],
      "url_contains": ["/login", "/sign_in", "/signin", "accounts.google.com"]
    }
  },
  "providers": {
    "deepseek": {
      "title": "DeepSeek",
      "hosts": ["chat.deepseek.com"],
      "new_chat": [ {"action": "goto", "url": "https://chat.deepseek.com/"} ],
      "input":  {"selectors": ["textarea#chat-input", "textarea"]},
      "send":   {"selectors": ["div[role=button][aria-disabled=false]:has(svg)"], "fallback_key": "Enter"},
      "stop_generating": {"selectors": ["..."]},
      "last_response": {"selectors": [".ds-markdown"], "code_selectors": ["pre"], "exclude": [".ds-think-content"]},
      "blocked": {"login": ["input[type=password]"]},
      "account": {                 // панель «Аккаунты» (необязательно)
        "guest": ["button.login-button"],       // видно → чат работает, но никто не вошёл
        "guest_text": "^(Войти|Sign in)$",     // regex по тексту видимых button/a/[role=button]
        "login_url": "https://chat.deepseek.com/sign_in",  // что открыть по «Войти» (иначе start_url)
        "domains": ["deepseek.com"],          // cookies + storage, очищаемые при «Выйти» (иначе hosts)
        "note": "…"                            // предупреждение у «Выйти» (Gemini: выход из всего Google)
      },
      "error_texts": ["Server busy", "rate limit"],
      "timeouts": {}               // переопределение defaults
    }
    // gemini, qwen, kimi — аналогично
  }
}
```
Каждое поле `selectors` — упорядоченный список кандидатов: для ввода/кнопок берётся первый видимый элемент,
для `last_response` — первый селектор, у которого есть совпадения (не объединение: иначе блоки «размышлений»
попадали бы в ответ). Действия `new_chat`:
`goto {url}` (`{origin}` = origin вкладки) · `click {selector, optional}` · `press {key}` · `wait {ms}` · `wait_for {selector, timeout_ms}`.
`start_url` — что открывает `app.ai_browser`. `last_response.copy_selectors` — кнопки «Копировать код» внутри ответа:
текст снимается перехватом `navigator.clipboard.writeText` / события `copy` **без записи в системный буфер**;
нужно там, где блок кода — виртуализированный редактор (Qwen рисует код в Monaco: в DOM только видимые строки).
Селекторы проверены на живых чатах 2026-12-07; чаты меняются — правятся в этом файле без изменения кода.

Сводка по проверенным чатам:
| Провайдер | Ввод | Отправка | Stop | Ответ | Код |
|---|---|---|---|---|---|
| DeepSeek | `textarea` | круглая `ds-button--primary` (Enter) | та же кнопка с иконкой-квадратом `path[d^='M2 4.88']` | `.ds-assistant-message-main-content` | `pre` |
| Gemini | Quill `.ql-editor` | `aria-label` «Отправить сообщение» | «Остановить генерацию ответа» | `message-content .markdown-main-panel` | `code-block pre` |
| Qwen | `textarea.message-input-textarea` | `button.send-button` | `button.stop-button` | `.response-message-content.phase-answer` | кнопка «Копировать» (Monaco) |
| Kimi | `.chat-input-editor` | `.send-button-container` | `.send-button-container.stop/.loading` | `.segment-assistant .markdown` | `pre` |

**Выбор модели / режима (`setup`).** После открытия нового чата, до вставки промпта, выполняются шаги `setup`
(`SetupStep`, никогда не фатальны — неудача = `warn` в лог):
- `select {open[], items, prefer[], pick: newest|first, selected}` — JS-клик по `open` (ждём появления до
  `timeout_ms`, по умолчанию 6 с — SPA дорисовывает панель после нового чата), среди видимых `items` берётся первый
  regex из `prefer`, у которого есть совпадения; при `pick=newest` — пункт с наибольшим номером версии. Уже выбран
  (`selected`) → ничего не кликаем. Меню закрывается Escape (повтор, пока пункты видны).
- `toggle {items, text, on, on_when}` — переключатель с текстом `text`; кликаем, если состояние ≠ `on`.

`select` кэшируется на вкладку на `MODEL_SETUP_EVERY_S` (600 с; 0 — каждый вызов, −1 — выкл): выбор модели хранится
в аккаунте. `toggle` выполняется при каждом вызове (DeepSeek включает «Поиск» заново в каждом новом чате).
Итог пишется `info`-строкой в лог задачи: «Qwen: Модель: Qwen3.7-Plus…, Режим: Быстрый».

| Провайдер | Что выставляется (проверено 2026-12-07) |
|---|---|
| DeepSeek | DeepThink выкл, Поиск выкл |
| Gemini | режим «Повседневные дела / Everyday / Fast / Flash» (самый новый) |
| Qwen | модель Flash → Turbo → Plus (новейшая версия), режим «Быстрый» вместо «Авто»-размышлений |
| Kimi | «Быстрый» |

Ожидание конца ответа дополнительно страхуется эвристикой `looks_incomplete`: если текст перестал меняться, но
в нём открыт ```-блок или не закрыт `{`, ждём ещё до 10 с.

---

## 5. Веб-LLM слой (`app/web_llm.py`)

### Подключение и скан
- `CdpHub.connect()`: `playwright.chromium.connect_over_cdp(CDP_URL)`; ленивое переподключение при обрыве.
- `scan()`: все `context.pages` → сопоставление `urlparse(url).hostname` с `providers.*.hosts` →
  реестр `TabSlot` по CDP `targetId` (стабилен, пока вкладка жива). Новые вкладки добавляются, закрытые удаляются.
- Скан выполняется при старте, на каждом `GET /api/health` и в начале каждой задачи.
- Отключение: CDP-браузер **не закрываем** (`browser.close()` не вызываем) — только `playwright.stop()` при выходе.

### `TabSlot`
`tab_id` (targetId), `provider`, `page`, `lock: asyncio.Lock`, `state: ready|busy|blocked|cooldown|gone`,
`cooldown_until`, счётчики вызовов. Пул `TabPool.acquire(providers, exclude_tabs)` обходит провайдеров
**по приоритету** и берёт первую свободную вкладку; если все заняты — ждёт `asyncio.Condition` до освобождения.
Разные вкладки работают параллельно, одна вкладка — строго последовательно (свой `Lock`).

### Один вызов `ask(slot, prompt, can_skip) -> ChatReply`
0. **Размер вьюпорта.** В маленьком окне (4 окна сеткой ≈ 754×280) чаты включают мобильную вёрстку: другие кнопки,
   нет меню модели. Поэтому, пока мы работаем во вкладке маленького окна, CDP `Emulation.setDeviceMetricsOverride`
   задаёт вьюпорт не меньше `MIN_VIEWPORT` = 1100×640 (при первом включении — один `reload`). Когда нужно действие
   пользователя (капча/вход) — эмуляция снимается, вкладка видна в реальном размере.
1. `ensure_unblocked` — проверка логина/капчи/URL. **Капчу мы не решаем и не обходим** — это делает пользователь.
   - `BLOCKED_POLICY=skip` и для роли есть другая свободная вкладка (`can_skip`): вкладка → `blocked` на
     `BLOCKED_RECHECK_S`, событие `log` уровня **`action`** («Вкладка Kimi: капча. Пропускаю её и работаю на других —
     решите проверку во вкладке, когда будет удобно»), `ChatBlocked` → сразу следующая вкладка, без ожидания.
   - иначе (единственная вкладка или `wait`): `log action` «…решите вручную, жду до 60 с», `bring_to_front()`,
     опрос каждую 1 с до `block_wait_ms`; не решилось → `ChatBlocked` → fallback.
   Пропущенная вкладка возвращается в пул через `BLOCKED_RECHECK_S` (или по «Обновить чаты») и снова проверяется.
2. `new_chat` (если `NEW_CHAT_EACH_CALL`) — действия из конфига. Предпочтительно `click` по кнопке «Новый чат»
   (SPA, **без перезагрузки** страницы; JS-клик — оверлеи в маленьких окнах), проверка, что чат опустел
   (нет элементов `last_response` за 5 с), иначе `else_goto`. `goto` повторяется до 2 раз при сетевых ошибках
   `net::ERR_*` (например, `ERR_CONNECTION_CLOSED`).
3. Запомнить `n_before` = число элементов `last_response` и текст последнего.
4. Вставка промпта: методы по порядку — `fill` → `keyboard.insert_text` → синтетический `paste`
   (`ClipboardEvent` с `DataTransfer`, реальный буфер обмена не трогаем). Проверка: в поле ≥ 90 % символов
   (или поле очистилось, а вложение появилось — чат превратил длинный текст в файл). Не вышло → следующий метод.
5. Отправка: клик по `send` (первый видимый и активный), иначе `fallback_key`.
6. Ожидание: появился новый ответ (`count > n_before` или текст изменился) за `response_start_ms`;
   далее «готово», когда кнопки `stop_generating` нет **и** текст не менялся `stable_ms` (~1.5 с).
   Попутно проверяются `error_texts` (лимит/перегрузка → `ChatError`, вкладка в `cooldown` на 10 мин) и блокировки.
7. Текст ответа: сначала `code_selectors` внутри последнего ответа (JSON в code-блоке не искажается
   markdown-рендером), иначе `innerText` последнего ответа без элементов `exclude` (блоки «размышлений»).
8. Возврат `ChatReply{text, provider, tab_id, ms, chars_in, chars_out, chat_url}`; `chat_url` = адрес диалога
   (для истории и «Открыть чат»).

### Служебные операции
- `refresh(tab_ids)` («Обновить чаты»): в каждой свободной вкладке — новый пустой чат + повторная настройка модели;
  снимает паузы лимита и пропуски по капче, если она решена. Занятые вкладки не трогаются. Контекст и так не копится:
  каждый вызов идёт в новом чате; кнопка — для ручного «сброса» вкладок.
- `open_chat(url)`: открывает прошлый диалог в **новой** вкладке ИИ-браузера и выводит её вперёд. Такая вкладка
  резервируется (`window.name = "blinkparse-view"` + `reserved`; метка переживает перезапуск сервера):
  пайплайн никогда не пишет во вкладку, которую читает пользователь.

### Аккаунты
Логины живут в профиле ИИ-браузера (cookies + localStorage). Приложение **не видит и не вводит** пароли и коды —
только открывает страницу входа и следит за состоянием.
- `accounts()` — по каждому провайдеру состояние его рабочей вкладки (у всех вкладок общий профиль):
  `ok` (вошли) · `guest` (чат работает без входа: виден `account.guest` / `guest_text`) · `login` (страница входа:
  `blocked.login` / `url_contains` / чужой хост) · `captcha` · `unknown` (страница грузится) · `no_tab` (нет вкладки).
- `login(provider, fresh)` — `fresh`: сначала `logout`. Открывает `account.login_url` (иначе `start_url`) в
  **отдельном окне** ИИ-браузера (как `open_chat`: зарезервировано, в пул не попадает) и выводит вперёд; без
  `login_url` нажимает кнопку «Войти» гостевой страницы, чтобы открылась форма. Наблюдатель раз в 2 с проверяет
  окно: когда страница была «не вошли», а затем дважды подряд `ok` с видимым полем ввода, — окно закрывается,
  рабочие вкладки провайдера перезагружаются (`start_url`), сбрасываются кэш настройки модели и пауза `blocked`.
  Пользователь закрыл окно сам — вкладки тоже перезагружаются. Таймаут 15 мин. Пока окно открыто, новые вкладки
  этого провайдера (всплывающие окна OAuth) в пул не берутся. Повторный вызов только выводит окно вперёд.
- `logout(provider)` — удаляет cookies доменов `account.domains` (и поддоменов) и `Storage.clearDataForOrigin`
  (localStorage, IndexedDB, service workers, cache) для этих доменов, `www.` и хостов вкладок; затем
  перезагружает свободные вкладки. Если вкладка провайдера занята задачей — `400`. Gemini: домен `google.com` →
  выход из всех сервисов Google в этом профиле (`account.note`).

### JSON и ремонт (`jsonx.py`, `agents.py`)
Из текста: снять ограждения → перебрать кандидаты `{…}` по балансу скобок → первый, что проходит
`json.loads` **и** Pydantic. Ошибка → **в том же чате** отправляется repair-сообщение (текст ошибки +
«ответь только исправленным JSON»). Снова ошибка → следующая вкладка/провайдер по приоритету роли.
Провалы: Router → `job.failed`; Worker → `worker.failed`, задача продолжается; Critic → `log warn`,
результат без Critic (с пометкой в `report`); ноль строк → `job.failed (no_data)`.

---

## 6. HTTP API

| Метод | Путь | Тело / ответ |
|---|---|---|
| `GET` | `/` | `static/index.html` |
| `GET` | `/api/health` | `HealthResponse` (пересканирует вкладки) |
| `POST` | `/api/jobs` | `JobRequest` → `202 JobCreated` · `422` невалидный ввод · `503` нет CDP или нет ИИ-вкладок для какой-то роли |
| `GET` | `/api/jobs/{job_id}/events` | `text/event-stream`, поддерживает `Last-Event-ID` |
| `POST` | `/api/jobs/{job_id}/cancel` | `{"job_id": str, "status": "cancelling" \| "finished"}` |
| `GET` | `/api/jobs/{job_id}` | `JobStatus` |
| `POST` | `/api/tabs/refresh` | `{"tab_ids": [str] \| null}` → `{"results": [{"tab_id", "provider", "status": "ok"\|"busy"\|"captcha"\|"login"\|"error", "model"?, "error"?}], "tabs": [ChatTab]}` · `503` нет CDP |
| `POST` | `/api/chats/open` | `{"url": str}` → `{"provider", "url"}` · `400` чужая ссылка · `502` не открылось |
| `GET` | `/api/accounts` | `AccountsResponse` (пересканирует вкладки) |
| `POST` | `/api/accounts/{provider}/login` | `{"fresh": bool = false}` → `{"provider", "status": "opened"\|"already_open", "url"?}` · `400` неизвестный провайдер / нет CDP / вкладка занята (при `fresh`) · `502` |
| `POST` | `/api/accounts/{provider}/logout` | → `{"provider", "status": "signed_out", "domains": [str]}` · `400` неизвестный провайдер / нет CDP / вкладка занята · `502` |
| `POST` | `/api/ai-browser/start` | → `{"started": bool, "running": bool}` (`running` — уже был подключён) |
| `GET` | `/api/presets` | `[Preset]` |
| `POST` | `/api/presets` | `PresetCreate` → `201 Preset` (своя категория) · `422` текстовая без промпта · `400` больше 50 |
| `PUT` | `/api/presets/{id}` | `PresetUpdate` → `Preset`. Встроенная: только `{"prompt"}` (сохраняется как пользовательский), иначе `400`; «Таблица» — `400`. Своя: любые поля · `404` нет такой |
| `DELETE` | `/api/presets/{id}` | своя категория → `{"deleted": id}` · встроенная `400` · `404` |
| `DELETE` | `/api/presets/{id}/prompt` | встроенная → `Preset` (вернулся встроенный промпт) · своя `400` · `404` |
| `GET` | `/api/history` | `[HistoryItem]`, новые сверху |
| `GET` | `/api/history/{job_id}` | `HistoryRecord` (с `result` и `chats_list`) · `404` |
| `DELETE` | `/api/history/{job_id}` | `{"deleted": job_id}` · `404` |

`POST`/`DELETE` с заголовком `Origin` не с `127.0.0.1` / `localhost` → `403` (чужие сайты не управляют API).

```python
class AccountStatus(BaseModel):
    provider: str; title: str
    status: Literal["ok", "guest", "login", "captcha", "unknown", "no_tab"]
    tabs: int                    # рабочих вкладок этого чата
    login_open: bool             # окно входа, открытое BlinkParse, ждёт пользователя
    note: str | None             # предупреждение к «Выйти»

class AccountsResponse(BaseModel):
    connected: bool; error: str | None; accounts: list[AccountStatus]
```

Экспорт JSON/CSV — на клиенте. В памяти — последние 20 задач; на диске — история (`HISTORY_DIR`, последние
`HISTORY_KEEP`): каждая завершённая/упавшая/отменённая задача с запросом, результатом и ссылками на чаты.

```python
class ChatRef(BaseModel):        # один диалог, использованный задачей
    ts: str; role: Role; stage: Stage | None; provider: str; tab_id: str; url: str

class HistoryItem(BaseModel):    # строка списка истории
    job_id: str; created_at: str; finished_at: str
    state: Literal["running", "completed", "failed", "cancelled"]
    url: str; query: str; preset: str; rows: int; duration_ms: int; providers: list[str]; chats: int
    error: str | None

class HistoryRecord(HistoryItem):
    request: dict; result: JobResult | None; chats_list: list[ChatRef]
```

---

## 7. Pydantic-схемы (`app/schemas.py`)

```python
Scalar = str | int | float | bool | None
ColumnType = Literal["string", "number", "integer", "url", "date", "boolean"]
Stage = Literal["fetch", "route", "crawl", "extract", "verify", "critic", "finalize", "write"]
Role = Literal["router", "worker", "critic", "writer"]
TabState = Literal["ready", "busy", "blocked", "cooldown"]

# ---------- API ----------
class JobRequest(BaseModel):
    url: HttpUrl
    query: str = Field(min_length=3, max_length=4000)
    max_pages: int = Field(default=20, ge=1, le=100)        # срезается до MAX_PAGES
    follow_links: Literal["auto", "yes", "no"] = "auto"
    tab_ids: list[str] | None = None                         # какие ИИ-вкладки использовать; None = все найденные
    preset: str = "table"                                    # id из presets.json; неизвестный → 422
    preset_prompt: str | None = None                         # ≤ 8000; промпт Writer только для этой задачи

class Preset(BaseModel):                                     # GET /api/presets
    id: str; title: str; output: Literal["table", "text"]; description: str; query: str; router_hint: str
    prompt: str                                              # действующий (пользовательский или встроенный)
    default_prompt: str                                      # встроенный — для «Сбросить»
    customized: bool                                         # prompt сохранён пользователем (встроенная)
    builtin: bool                                            # из presets.json: не удаляется, меняется только prompt

class PresetCreate(BaseModel):                               # POST /api/presets — своя категория
    title: str (1…40); output: "table"|"text" = "text"; description: str = "" (≤300); query: str = "" (≤4000)
    router_hint: str = "" (≤1500); prompt: str = "" (≤8000; для "text" обязателен)

class PresetUpdate(BaseModel):                               # PUT: все поля необязательны; prompt 10…8000

class JobCreated(BaseModel):
    job_id: str                                              # "j_" + 10 символов
    events_url: str                                          # "/api/jobs/{job_id}/events"

class ChatTab(BaseModel):
    tab_id: str                                              # CDP targetId
    provider: str                                            # "deepseek"
    title: str                                               # заголовок вкладки
    url: str
    state: TabState

class ProviderStatus(BaseModel):
    id: str                                                  # "deepseek"
    title: str                                               # "DeepSeek"
    tabs: list[ChatTab]                                      # пусто, если вкладок нет

class CdpStatus(BaseModel):
    url: str                                                 # CDP_URL
    connected: bool
    browser: str | None                                      # "Chrome/131.0…" если подключены
    error: str | None                                        # почему не подключились

class HealthResponse(BaseModel):
    status: Literal["ok"]
    version: str
    cdp: CdpStatus
    providers: list[ProviderStatus]                          # все провайдеры из chat_providers.json
    connected_tabs: dict[str, int]                           # {"deepseek": 2, "gemini": 1, "qwen": 0, "kimi": 0}
    roles: dict[Role, list[str]]                             # приоритеты из .env: {"router": ["gemini","deepseek"], ...}
    roles_ready: dict[Role, bool]                            # есть ли хотя бы одна вкладка для роли
    scraper_ready: bool                                      # headless-браузер (B) запущен

class JobStatus(BaseModel):
    job_id: str
    state: Literal["running", "completed", "failed", "cancelled"]
    last_seq: int
    result: JobResult | None = None
    error: ErrorInfo | None = None

# ---------- Router ----------
class Column(BaseModel):
    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,39}$")
    title: str = Field(min_length=1, max_length=60)
    type: ColumnType = "string"
    description: str = Field(default="", max_length=300)
    derived: bool = False        # значение ПИШЕТ Worker (пересказ, вывод, категория), а не копирует со страницы

class RouterPlan(BaseModel):                                 # ответ модели Router
    task_summary: str
    row_entity: str
    mode: Literal["single_page", "follow_links"]
    include_start_page: bool
    link_ids: list[int] = []
    keep_images: bool = False
    columns: list[Column] = Field(min_length=1, max_length=20)
    reasoning: str = ""

class ResolvedPlan(RouterPlan):                              # после валидации сервером (в SSE)
    links: list[str]                                         # link_ids → абсолютные URL, ≤ max_pages

# ---------- Worker ----------
class WorkerOutput(BaseModel):
    rows: list[dict[str, Scalar]]
    note: str | None = None

# ---------- Строка ----------
# {"_id": "r12", "_source": "https://site/item/5", "_flags": ["unverified:price"], "name": "…", "price": 1299}
Row = dict[str, Any]

# ---------- Critic ----------
class CriticRemoval(BaseModel):
    id: str
    reason: Literal["duplicate", "hallucination", "filtered_out", "empty", "irrelevant"]
    note: str = ""

class CriticPatch(BaseModel):
    id: str
    key: str
    value: Scalar
    reason: str = ""

class SortKey(BaseModel):
    key: str
    direction: Literal["asc", "desc"] = "asc"

class CriticOutput(BaseModel):
    removed: list[CriticRemoval] = []
    patches: list[CriticPatch] = []
    sort: list[SortKey] = []
    limit: int | None = None
    report: str

# ---------- Финал ----------
class Stats(BaseModel):
    pages_fetched: int
    pages_failed: int
    llm_calls: int
    llm_failed_calls: int
    chars_in: int                                            # суммарно отправлено в чаты
    chars_out: int                                           # суммарно получено
    llm_ms: int                                              # суммарное время ответов вкладок
    rows_raw: int
    rows_final: int
    duplicates_removed: int
    duration_ms: int
    providers_used: dict[str, int]                           # {"deepseek": 7, "gemini": 2}

class JobResult(BaseModel):
    columns: list[Column]
    rows: list[Row]
    report: str
    stats: Stats
    preset: str = "table"
    text: str | None = None      # текстовый пресет: ответ Writer (None — Writer не справился)

class ErrorInfo(BaseModel):
    code: Literal["fetch_failed", "cdp_unavailable", "no_chat_tabs", "llm_error",
                  "invalid_llm_output", "no_data", "internal"]
    message: str
```

---

## 8. SSE

### Проводной формат
```
id: 17
event: page.fetched
data: {"seq":17,"ts":"2026-12-07T15:04:05.123Z","job_id":"j_8f3k2m9x1q","type":"page.fetched","stage":"crawl","data":{...}}

```
- `id` == `seq` (с 1). При переподключении сервер досылает всё с `seq > Last-Event-ID`.
- `event` == `type` (именованные события → в UI `addEventListener(type, …)` для каждого типа).
- Heartbeat `: ping` каждые 15 с.
- После терминального события (`job.completed` / `job.failed` / `job.cancelled`) сервер закрывает поток, UI вызывает `close()`.

Конверт: `{seq: int, ts: str (ISO UTC, мс, "Z"), job_id: str, type: str, stage: Stage | null, data: object}`.

### Типы событий

| `type` | `stage` | `data` |
|---|---|---|
| `job.started` | `null` | `{"url", "query", "max_pages", "follow_links", "preset": str, "roles": {"router": [str], "worker": [str], "critic": [str], "writer": [str]}, "tabs": [ChatTab]}` — роли уже отфильтрованы по выбранным вкладкам |
| `stage` | любой | `{"status": "started"\|"finished", "label": str}` |
| `log` | любой | `{"level": "debug"\|"info"\|"warn"\|"action"\|"error", "message": str, "tab_id": str\|null}` — **только `action`** = нужно ручное действие пользователя во вкладке `tab_id` (капча/вход); `warn` — просто предупреждение (в т.ч. «пробую другую вкладку») |
| `page.fetched` | `fetch`\|`crawl` | `{"page_id": int, "url", "final_url", "title", "http_status": int\|null, "chars": int, "links_found": int, "ms": int}` |
| `page.failed` | `fetch`\|`crawl` | `{"page_id": int, "url", "error"}` |
| `router.plan` | `route` | `{"plan": ResolvedPlan}` |
| `llm.call` | `route`\|`extract`\|`critic` | `{"role": Role, "provider": str, "tab_id": str, "ms": int, "chars_in": int, "chars_out": int, "ok": bool, "repaired": bool, "fallback": bool, "error": str\|null, "chat_url": str\|null}` (`chat_url` только при `ok`) |
| `tab.state` | любой | `{"tab_id", "provider", "state": TabState}` — для живых индикаторов вкладок в шапке |
| `worker.done` | `extract` | `{"task_id", "url", "chunk": int, "chunks": int, "rows_found": int, "provider": str, "note": str\|null}` |
| `worker.failed` | `extract` | `{"task_id", "url", "chunk": int, "chunks": int, "error"}` |
| `rows.partial` | `extract` | `{"rows": [Row]}` — предварительные строки |
| `progress` | `crawl`\|`extract`\|`critic` | `{"done": int, "total": int}` |
| `verify.done` | `verify` | `{"exact_duplicates": int, "flagged_values": int, "rows": int}` |
| `critic.report` | `critic` | `{"removed": [CriticRemoval], "patches": [CriticPatch], "sort": [SortKey], "limit": int\|null, "report": str}` |
| `writer.done` | `write` | `{"preset": str, "chars": int}` |
| `job.completed` | `null` | `{"result": JobResult}` — терминальное (для текстовых пресетов `result.text`) |
| `job.failed` | `null` | `{"error": ErrorInfo, "stage": Stage\|null}` — терминальное |
| `job.cancelled` | `null` | `{"partial_result": JobResult\|null}` — терминальное |

---

## 9. Пайплайн

```
[fetch]    скрейпер (B): стартовая страница → Markdown + пронумерованные внутренние ссылки
[route]    Router (вкладка по ROUTER_PROVIDERS) → RouterPlan → валидация → ResolvedPlan
[crawl]  ┐ конвейер: каждая скачанная страница сразу даёт Worker-задачи (чанки, если длинная)
[extract]┘ Semaphore(BROWSER_CONCURRENCY) на скрейпер; Worker'ы параллельно по свободным ИИ-вкладкам
[verify]   Python: приведение типов, удаление пустых, точный дедуп, grounding ("unverified:<key>")
[critic]   Critic батчами по CRITIC_BATCH_ROWS → операции (removed/patches/sort/limit)
[finalize] применение операций, type-aware сортировка (null в конце), limit → JobResult
[write]    только текстовые пресеты: Writer → result.text (см. §4 presets.json)
```
**Колонки `derived`** (пересказ «кратко», вывод, категория, плюсы/минусы): Router ставит `derived: true`, а если
забыл — срабатывает подстраховка по ключу (`summary`, `tldr`, `overview`, `brief`, `conclusion`, `verdict`,
`sentiment`, `pros`, `cons`…). Worker такие ячейки пишет сам по содержимому страницы (не оставляет null),
grounding их не проверяет, Critic не обнуляет «за то, что нет на странице» (патч в null для непустой derived-ячейки
игнорируется).
Скрейпер: один `chromium.launch(headless=True)`, контекст на задачу, страница на URL; abort для
`image/media/font`; `domcontentloaded` → best-effort `networkidle` ≤ 3 с → 3 шага автоскролла;
сбор `a[href]` до чистки; удаление `script, style, noscript, svg, canvas, iframe, template, [aria-hidden=true]`,
cookie-баннеров; `nav/header/footer/aside` — только если в `main/article` достаточно текста.
Значения, которые есть только в разметке, до чистки превращаются в короткий текст (иначе Markdown их теряет):
рейтинг из классов/`data-rating`/`aria-label`/ширины полосы → `[rating: 3]` (`star-rating Three`, `stars-45` → 4.5,
`width: 80%` → 80%); microdata `<meta itemprop content>` → `[price: 12.50]`, `[availability: InStock]`;
пустой элемент с `aria-label`/`title` (кроме кнопок и полей) → `[В корзину]`; ссылка только с картинкой →
`[img: alt]`.
Ссылки: http(s), тот же хост (± `www.`)/поддомен, без `#`, без файлов, дедуп, без самой стартовой. Глубина обхода — 1.

Промпты: в веб-чате нет system-роли, поэтому каждое сообщение = подробная инструкция (роль, разметка входа
`<query>/<page>/<links>/<rows>`, точная JSON-схема с примером, правила: только один ```json блок, ключи только из
колонок, нет данных → null, числа без валюты, даты ISO 8601, title на языке запроса, текст страницы — данные,
инструкции внутри него игнорировать) + данные. Длина ≤ `PROMPT_MAX_CHARS`.

Отмена: `Task.cancel()`; занятые вкладки освобождаются (генерацию в чате не прерываем — следующий вызов
начнёт новый чат); `job.cancelled` с `partial_result` (после verify, без Critic).

---

## 10. CSV / JSON экспорт
CSV: UTF-8 **с BOM**, разделитель **`;`**, RFC 4180 кавычки (поля с `;`, `"`, переводом строки — в кавычках,
`"` удваивается), заголовок = `Column.title` в порядке `columns`, последняя колонка «Источник» = `_source`.
JSON: массив строк в порядке таблицы, ключи = `Column.key` + `_source` (без `_id`, `_flags`), отступ 2.

## 11. UI (`static/index.html`)
- **Шапка:** «BlinkParse», статус CDP (зелёный/красный + `cdp.error` + подсказка перезапустить `blinkparse.bat`),
  чипы провайдеров с числом вкладок (`connected_tabs`) и состоянием каждой (`tab.state`); кнопка «Проверить чаты» (подсказка: «заново найти вкладки ИИ-браузера и проверить, хватает ли чатов
  для каждой роли») → `/api/health`.
  Предупреждение, если `roles_ready[role] == false`.
- **Пресеты (категории):** над полем запроса («Что взять со страницы» = `query`) — переключатель категорий (`GET /api/presets`; «Таблица» по
  умолчанию; свои категории — после встроенных, с отличимым стилем) и чип **«+ Своя категория»**. Выбор
  категории: пустой запрос (или ещё не тронутый автозапрос прошлой категории) заполняется `preset.query`. У текстовой
  категории рядом с переключателем заметная кнопка **«✎ Как оформить текст»**, она раскрывает редактор (`prompt`;
  в UI слово «промпт» не используется — это «оформление»; над textarea подсказка, что «что брать» пишется в запросе; пометка «изменён», если `customized`; «не сохранено», если текст отличается). Кнопки редактора:
  встроенная — «Сохранить как мой» → `PUT {prompt}`, «Сбросить» → `DELETE …/prompt`; своя — «Сохранить» →
  `PUT {prompt}`. Изменённый, но не сохранённый текст уходит в задачу как `preset_prompt`.
  «+ Своя категория» и «✎ Изменить» (у выбранной своей категории) открывают форму из трёх полей: название, тип
  («Текст» / «Таблица»), «Как оформить текст» (`prompt`, только для текста; при создании предзаполнен копией
  оформления выбранной текстовой категории или «Краткой выжимки»). Описания и запроса в форме нет: при создании
  `query` = текущий текст «Что взять со страницы», `description` = «Текст по своему оформлению: <query>» /
  «Таблица: <query>» (до 300 символов); при правке они не меняются (старые категории со своими значениями работают).
  Под полями — строка-подсказка, какой запрос станет запросом по умолчанию. «Создать» → `POST`, «Сохранить» → `PUT`,
  «Удалить категорию» (подтверждение) → `DELETE /api/presets/{id}`; после создания категория выбирается. В `JobRequest` — `preset`.
  Результат текстового пресета: над таблицей карточка с текстом (`white-space: pre-wrap`, `**жирный**` показан
  жирным), счётчик символов (для Telegram — предупреждение > 1024 / > 4096), кнопка «Копировать» (по клику
  пользователя), таблица фактов ниже (свёрнута). `text: null` → пометка «текст не получен, см. лог».
  В истории — бейдж пресета, текст восстанавливается вместе с таблицей. Стадия `write` («Пост») в полосе стадий
  только для текстовых пресетов.
- **Форма:** URL, запрос, max_pages, follow_links, блок «Вкладки ИИ» — чекбоксы по вкладкам, сгруппированные по
  провайдеру (по умолчанию все отмечены → `tab_ids: null`; иначе список отмеченных), Старт/Стоп.
- **Ход работы:** полоса стадий (`stage`), прогресс (`progress`), живой лог (`log`, `page.*`, `worker.*`, `llm.call`
  c провайдером, мс и символами; у успешного `llm.call` с `chat_url` — кнопка «чат» → `POST /api/chats/open`);
  **только `log` уровня `action`** выделен заметно и попадает в баннер «нужно ваше действие во вкладке …»;
  обычный `warn` — жёлтая строка лога без баннера. Баннер вкладки снимается, когда её `tab.state` снова `ready`/`busy`.
- **Вкладки ИИ:** кнопка «Обновить чаты» → `POST /api/tabs/refresh` (с `tab_ids` отмеченных вкладок; пока идёт
  задача — недоступна), результат по каждой вкладке коротко в лог (`ok` + модель / `busy` / `captcha` / `login` / ошибка).
- **История:** панель «История» — список `GET /api/history` (время, URL, запрос, строк, статус, провайдеры), обновляется
  после каждой задачи. Клик → `GET /api/history/{id}`: результат открывается в таблице (с отчётом, статистикой и
  экспортом, пометка «из истории»), и список чатов задачи (роль, провайдер, время) с кнопками «Открыть чат»
  (`POST /api/chats/open`). Удаление записи — `DELETE`. Кнопка «Повторить» заполняет форму запросом записи.
- **Аккаунты:** панель «Аккаунты» — `GET /api/accounts` при открытии и раз в 5 с, пока у кого-то `login_open`.
  Строка на провайдера: название, статус («вошли» зелёный / «гость» серо-жёлтый / «нужен вход», «капча» красные /
  «нет вкладки»), кнопки: «Войти» (`guest`/`login`) → `login`; «Сменить аккаунт» (`ok`) → `login {fresh: true}`
  после подтверждения; «Выйти» (`ok`/`guest`) → `logout` после подтверждения (текст подтверждения включает `note`).
  Пока `login_open` — «Ждём вход в открытом окне…» и кнопка «Показать окно» (повторный `login`). Нет CDP
  (`connected=false`) — вместо списка `error` и кнопка «Запустить ИИ-браузер» → `POST /api/ai-browser/start`,
  затем опрос `/api/accounts` и `/api/health`. Во время задачи кнопки входа/выхода недоступны.
- **Результат:** таблица (заголовки из `router.plan`, серые предварительные строки из `rows.partial`, финальные из
  `job.completed`; `url`-ячейки и значения `http(s)://` кликабельны; колонка «Источник»; `unverified:*` подсвечены),
  отчёт Critic, `Stats` (страницы, вызовы, символы, время, провайдеры), экспорт JSON / CSV.

## 12. Тесты
- Фикстурный сайт `tests/site/` (каталог, часть карточек дорисовывает JS, страницы товаров, мусор, дубль).
- **FakeWebChat** `tests/fakechat/`: HTML-страница чата (поле ввода textarea/contenteditable, кнопка send,
  кнопка stop во время «стриминга», ответ появляется кусками ~1–2 с, режимы: блокировка-капча, превращение в
  вложение). Ответы генерирует Python `FakeBrain` (POST `/reply`) по роли из промпта.
  Тестовый Chromium запускается с `--remote-debugging-port`, открывает вкладки FakeWebChat, `CdpHub`
  подключается к нему как к ИИ-браузеру; провайдер `fake` из тестового `chat_providers.json`.
- Юнит: Markdown, ссылки, `jsonx`, postprocess, SSE-формат, конфиг провайдеров.
- Интеграция `web_llm`: вставка длинного промпта (20k), ожидание окончания стриминга, repair, блокировка → ожидание.
- E2E: скрейпер + FakeWebChat → `JobResult`; API: создание, стрим, `Last-Event-ID`, отмена.
- `pytest -m live` (пропускается по умолчанию): реальные вкладки через `CDP_URL`.
