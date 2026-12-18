# Job Radar — MVP (Vercel production)

Статус: план затверджено 2026-12-18; хвилі 1–3 виконано 2026-12-18 (M1–M7
реалізовано й перевірено тестами/локально, деплою ще не було — див. розділ 8).
Цей файл — єдине джерело правди про обсяг MVP. Кожен пункт має критерій
приймання; пункт закритий лише коли критерій перевірено тестом або живим запуском і
зафіксовано в `docs/PROGRESS.md`.

## 1. Мета

Пасивний пошук роботи для студента CS у Відні: система **сама** щодня збирає
вакансії з кількох джерел, відсіює нерелевантне, оцінює відповідність профілю,
готує документи і надсилає в Telegram короткий digest. Власник витрачає ≤10 хвилин
на день: читає Telegram, подає заявки вручну, натискає **Applied / Skip**.

Цільовий профіль: Відень / hybrid Відень / remote Austria; working student,
internship, junior, entry level; backend, Python, Node.js/TypeScript, automation,
integrations, APIs, data engineering, AI automation. Не senior/lead/principal.

## 2. Незмінні принципи

1. Не втратити потенційно релевантну вакансію (сумнівне → review, не reject).
2. Спершу детермінований парсинг, LLM — лише там, де правила безсилі.
3. Жодних секретів, токенів, сирих листів і приватного профілю в Git.
4. Кожен етап тестується окремо; збій одного джерела/агента не валить решту.
5. Ніякої автоматичної подачі заявок і повідомлень роботодавцям.
6. Кожен платний AI-виклик має ліміт кількості та вартості за запуск і кеш.
7. Native source IDs — канонічні ключі дедуплікації; міграції лише additive.

## 3. Цільова архітектура на Vercel

```
Vercel Schedules ──► /api/cron/<stage>  (Python FastAPI, Fluid Compute, ≤300 s)
                         │
Telegram ──webhook──► /api/telegram      (secret_token, ідемпотентні callbacks)
                         │
                    job_radar (ядро: джерела, парсери, screening, agents)
                         │
                    Postgres (Neon via Vercel Marketplace)  ← єдиний стан
```

- **Runtime:** Python 3.12 на Vercel Functions (FastAPI, `api/index.py`).
- **Стан:** Postgres через `DATABASE_URL`. SQLite лишається для локальної
  розробки й тестів; один репозиторій-шар підтримує обидва бекенди.
- **Розклад:** Vercel Schedules у `vercel.json` (часовий пояс Europe/Vienna).
  Daily-цикл розбитий на короткі ідемпотентні стадії, кожна < 300 с і безпечна
  для повтору: `collect` → `screen` → `triage` → `score` → `crew` → `digest`.
- **Захист endpoint-ів:** cron — `Authorization: Bearer $CRON_SECRET`;
  Telegram — заголовок `X-Telegram-Bot-Api-Secret-Token`; дозволений лише
  налаштований `chat_id`.
- **Транспорт джерел на Vercel:** HTTP/JSON (без Playwright). Playwright
  лишається опцією для локального запуску.
- **Конфіг і приватні дані:** профіль кандидата, saved searches і watchlist
  компаній зберігаються в Postgres (таблиця конфігурації), завантажуються CLI
  (`config-push`); секрети — лише у Vercel env vars.
- **AI:** OpenAI-сумісний provider із `OPENAI_BASE_URL` (можна направити на
  Vercel AI Gateway); модель і ціни — env vars.

## 4. Обсяг MVP

### M1. Сховище Postgres + SQLite
- Репозиторій працює з `DATABASE_URL=postgres://…` і з SQLite-шляхом.
- Усі існуючі міграції/таблиці відтворені для Postgres; additive міграції.
- Жодного сирого SQL поза `storage.py` (агенти/daily використовують методи).
- Конфіг-таблиця для профілю, searches, companies; CLI `config-push/config-show`.
- **Приймання:** повний набір тестів проходить на SQLite **і** на реальному
  локальному Postgres; replay того самого вводу дає 0 inserted / 0 changed.

### M2. Нові джерела: ATS-борди компаній (офіційні публічні API)
- Greenhouse, Lever, Ashby, SmartRecruiters, Recruitee, Personio (XML).
- Watchlist компаній (`companies`: name, ats, slug, enabled) у конфігу.
- Повні описи без окремих detail-запитів; native IDs; канонічні публічні URL.
- Гео-префільтр: лишаються Відень/Австрія/remote/порожня локація; явно інші
  країни відкидаються до запису.
- Типізовані результати (success/empty/blocked/rate_limited/failed) — збій не
  означає «0 вакансій».
- CLI `ats-verify --ats greenhouse --slug X` перевіряє борд.
- **Приймання:** fixture-тест на кожен ATS (включно зі зміненим/порожнім
  форматом), інтеграція в daily, replay ідемпотентний.

### M3. AI Triage-агент
- Обробляє лише вакансії зі статусом screening `review` і з повним описом.
- Структурована відповідь: `junior_friendly`, `required_years`,
  `german_required` (none/nice/required), `hours` (full/part/student/unknown),
  `location_ok`, `verdict` (eligible/rejected/review), коротке `reason`.
- Кеш за (description_hash, profile_hash, model, prompt_version); ліміт
  кількості й вартості за запуск; збій → вакансія лишається review.
- **Приймання:** тести з фейковим provider: кеш, ліміти, невалідна відповідь,
  збій provider; рішення агента видно в Excel/JSON та digest.

### M4. Scout-агент (розширення джерел)
- Раз на тиждень пропонує нові компанії Відня для watchlist: генерує кандидатів,
  **детерміновано** перевіряє slug через ATS API, додає лише ті, де борд живий і
  має ≥1 вакансію в Австрії. Максимум N нових компаній на запуск.
- Coach-пропозиції пошукових фраз лишаються.
- **Приймання:** тести з фейковими provider і HTTP; невалідні slug не додаються.

### M5. Vercel-застосунок
- `api/index.py` (FastAPI): `/api/health`, `/api/cron/{stage}`,
  `/api/telegram` (webhook), `/api/status` (захищений JSON останніх запусків).
- `vercel.json`: functions (maxDuration), schedules, Python runtime.
- Стадійний пайплайн із lock-ом у БД (одночасно лише один запуск стадії),
  відновленням перерваних запусків і бюджетами часу < 300 с.
- Gmail: refresh token з env (`GMAIL_TOKEN_JSON`), без інтерактивного OAuth.
- Telegram: webhook замість long-polling; CLI `telegram-webhook-set`.
- **Приймання:** тести FastAPI TestClient: авторизація, кожна стадія, повторний
  виклик ідемпотентний, webhook-callback змінює ledger рівно один раз.

### M6. Надійність і моніторинг
- Outbox для всіх Telegram-повідомлень (уже є) — працює на Postgres.
- Алерт у Telegram, якщо стадія впала двічі поспіль або немає успішного
  `collect` > 36 год; `/api/health` повертає 503 у такому стані (для
  зовнішнього uptime-монітора).
- Бекап: Neon PITR (основний). Реалізовано опційний (opt-in,
  `JOB_RADAR_TELEGRAM_BACKUP=true`) щотижневий gzip-JSON у Telegram замість Vercel
  Blob; за замовчуванням вимкнено, бо містить приватний профіль і всю базу.
- Структуровані логи без PII; лічильник вартості AI за день з жорстким лімітом
  `AI_DAILY_BUDGET_USD`.
- **Приймання:** тести алертів, health 200/503, ліміт бюджету зупиняє AI-стадії.

### M7. Документація і деплой
- `docs/DEPLOY_VERCEL.md`: покроково — імпорт репо, Neon з Marketplace, env vars,
  `config-push`, `telegram-webhook-set`, перший ручний запуск, перевірка.
- `.env.example` з усіма змінними; README оновлено.
- **Приймання:** чистий checkout → тести + ruff зелені; `vercel.json` валідний;
  інструкція відтворювана без знань автора.

## 5. Поза MVP

Автоподача заявок; веб-дашборд з UI (Telegram + Excel — інтерфейс MVP);
StepStone/AMS/Adzuna; Playwright на Vercel; мультикористувацький режим.

## 6. Definition of Done для всього MVP

- `pytest` зелений на SQLite і Postgres; `ruff check .` зелений; CI це перевіряє.
- Деплой на Vercel production; health 200; один повний денний цикл на проді
  пройшов і надіслав digest у Telegram; Applied/Skip через webhook записані.
- 7 днів поспіль без ручного втручання (фіксується в `docs/PROGRESS.md`).

## 7. Етапи виконання

| Хвиля | Пункти | Паралельно |
| --- | --- | --- |
| 1 | M1 Postgres · M2 ATS · M3+M4 агенти | так, окремі гілки, потім злиття |
| 2 | M5 Vercel-застосунок + M6 надійність | після хвилі 1 |
| 3 | M7 документація, security review, фінальна перевірка | після хвилі 2 |
| 4 | Деплой (власник: Vercel + Neon + env), живий цикл, 7-денне приймання | власник + агент |

## 8. Стан виконання (2026-12-18, після хвилі 3)

Позначки: [x] — реалізовано й перевірено тестами/локально; [ ] — лише наживо.

| Пункт | Реалізація | Підтвердження |
| --- | --- | --- |
| M1 Postgres + SQLite | [x] | тести на SQLite і локальному PostgreSQL 16; replay 0/0 |
| M2 ATS-борди | [x] | fixture-тести 6 ATS, replay ідемпотентний; [ ] реальні борди з Vercel |
| M3 Triage | [x] | тести з фейковим provider; [ ] якість/вартість наживо |
| M4 Scout | [x] | тести з фейковими provider/HTTP; [ ] реальні пропозиції |
| M5 Vercel-застосунок | [x] | TestClient-тести, свіжий venv з `requirements.txt`, локальний uvicorn-smoke на Postgres; [ ] збірка і розклад на Vercel |
| M6 Надійність | [x] | тести алертів, health 200/503, бюджету, lease; [ ] реальні алерти/монітор |
| M7 Документація і деплой | [x] | [DEPLOY_VERCEL.md](DEPLOY_VERCEL.md), `.env.example`, README, security review у [PRODUCTION_AUDIT.md](PRODUCTION_AUDIT.md) |

Definition of Done (розділ 6), що лишається — хвиля 4, власник + агент:

- [ ] Деплой на Vercel production, `/api/health` = 200.
- [ ] Один повний денний цикл на проді з digest у Telegram.
- [ ] Applied/Skip через webhook записані в ledger.
- [ ] 7 днів поспіль без ручного втручання (журнал у `docs/PROGRESS.md`).
