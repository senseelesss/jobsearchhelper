# Деплой Job Radar на Vercel — покрокова інструкція

Для людини, яка ніколи не працювала з Vercel. Команди, назви змінних і кнопок
інтерфейсу Vercel/Neon залишені англійською, бо саме так вони виглядають на екрані.
Інтерфейс сервісів час від часу змінюється: якщо кнопка називається трохи інакше,
шукайте найближчий за змістом пункт.

Що вийде в кінці: Vercel щодня за розкладом (Europe/Vienna) викликає стадії
`maintenance → collect ×3 → screen → score → crew → digest` (і вечірній раунд),
стан лежить у Neon Postgres, digest приходить у Telegram, кнопки **Applied / Skip**
працюють через webhook, а зовнішній монітор стежить за `/api/health`.

> Статус на 2026-12-18: усе нижче перевірено тестами, на локальному Postgres і
> локальним запуском застосунку через uvicorn. Справжній деплой на Vercel ще не
> виконувався — пункти, які можна перевірити лише наживо, позначені **[live]**.

Зміст: [1. Що потрібно](#1-що-потрібно-заздалегідь) ·
[2. Імпорт репозиторію](#2-імпорт-github-репозиторію-у-vercel) ·
[3. Neon Postgres](#3-neon-postgres-через-vercel-marketplace) ·
[4. Змінні середовища](#4-змінні-середовища) ·
[5. Локальне налаштування](#5-одноразове-локальне-налаштування-проти-neon) ·
[6. Деплой і перший запуск](#6-деплой-і-перший-запуск) ·
[7. Telegram webhook](#7-telegram-webhook) ·
[8. Uptime-монітор](#8-uptime-монітор) ·
[9. Приймання, відкат, вартість](#9-семиденне-приймання-відкат-і-вартість) ·
[10. Проблеми](#10-типові-проблеми)

---

## 1. Що потрібно заздалегідь

| Що | Навіщо | Де взяти |
| --- | --- | --- |
| Акаунт Vercel | хостинг функції і розклад | <https://vercel.com/signup> → **Continue with GitHub** (Hobby — безкоштовний, для особистого некомерційного використання) |
| Доступ до GitHub-репозиторію `jobsearchhelper` | Vercel деплоїть з GitHub | ваш GitHub-акаунт; під час імпорту Vercel попросить встановити **Vercel GitHub App** на цей репозиторій |
| Telegram-бот і його токен | digest, алерти, кнопки | у Telegram напишіть [@BotFather](https://t.me/BotFather) → `/newbot` → збережіть токен вигляду `123456789:AA...` |
| Ваш Telegram chat ID | бот пише лише вам | напишіть своєму боту `/start`, потім відкрийте в браузері `https://api.telegram.org/bot<ТОКЕН>/getUpdates` і знайдіть `"chat":{"id":...}` (робіть це **до** кроку 7: після встановлення webhook `getUpdates` не працює). Використовуйте **приватний** чат із ботом, не групу |
| Gmail OAuth-токен локально | читання листів-алертів LinkedIn/Indeed | Google Cloud OAuth-клієнт типу **Desktop app** → `secrets/credentials.json` (див. README, «1. Setup»); токен створимо на кроці 5 |
| Python 3.12 локально | `config-push`, `gmail-token-export`, `telegram-webhook-set` | <https://www.python.org/downloads/> або `brew install python@3.12` |
| OpenAI API key (необов'язково) | AI-triage/scoring/листи | <https://platform.openai.com/api-keys>; без ключа система працює лише на правилах |
| Vercel CLI (необов'язково) | `vercel --prod`, `vercel env add` з термінала | `npm i -g vercel` → `vercel login` |

**Важливо про Gmail:** якщо OAuth consent screen у Google Cloud має статус
**Testing**, Google анулює refresh token через **7 днів** — продакшн отримає
`invalid_grant` рівно через тиждень. Перед кроком 5 відкрийте Google Cloud Console →
**APIs & Services → OAuth consent screen** (або **Google Auth Platform → Audience**)
і натисніть **Publish app** (статус **In production**). Для особистого використання
верифікація не потрібна: при авторизації Google покаже попередження «unverified app»
→ **Advanced → Go to … (unsafe)**. **[live]**

---

## 2. Імпорт GitHub-репозиторію у Vercel

1. Переконайтеся, що потрібний код є в гілці за замовчуванням (`main`): злийте
   pull request з робочої гілки. Vercel вважає production саме гілку за
   замовчуванням (змінити: **Project → Settings → Environments → Production →
   Branch Tracking**).
2. <https://vercel.com/new> → **Import Git Repository** → оберіть
   `jobsearchhelper` (якщо його немає в списку: **Adjust GitHub App Permissions** →
   дозволити доступ до цього репозиторію).
3. Екран **Configure Project**:
   - **Project Name:** наприклад `job-radar` (від нього залежить адреса
     `https://job-radar.vercel.app` або схожа).
   - **Framework Preset / Application Preset:** залиште те, що Vercel визначив
     (FastAPI або **Other**). Якщо збірка падає з повідомленням про відсутній
     FastAPI entrypoint — поставте **Other**: `api/index.py` і `vercel.json`
     самі описують функцію. **[live]**
   - **Root Directory:** `./` (корінь репозиторію, нічого не міняти).
   - **Build and Output Settings:** нічого не міняти.
   - **Environment Variables:** поки можна пропустити — додамо на кроці 4.
   - Python: версію задає файл `.python-version` (`3.12`); залежності Vercel
     ставить з `requirements.txt` (тест гарантує, що він збігається з
     `pyproject.toml`).
4. Натисніть **Deploy**. Перший деплой може завершитися успішно, але функції
   поки повертатимуть 503/500, бо немає бази і секретів — це нормально.
5. Запишіть production-адресу: **Project → Settings → Domains** (наприклад
   `job-radar.vercel.app`). Далі вона позначається як `<HOST>`.

Про захист деплоїв: за замовчуванням **Vercel Authentication** закриває лише
preview-деплої; production-домен `<HOST>` має бути публічним, інакше Telegram і
розклад отримають сторінку входу Vercel. Не вмикайте захист **All Deployments**
для цього проєкту (**Settings → Deployment Protection**).

---

## 3. Neon Postgres через Vercel Marketplace

1. **Project → Storage → Create Database** (або **Connect Store**) → у Marketplace
   оберіть **Neon** (Serverless Postgres) → **Continue**.
2. Регіон: **Frankfurt (eu-central-1)** — найближчий до Відня; план **Free** для
   старту. Назва бази — будь-яка (`job-radar`).
3. Під'єднайте базу до проєкту, середовища: лише **Production** (галочки Preview і
   Development можна зняти — preview-деплої не повинні писати в бойову базу).
4. Інтеграція сама додасть змінні середовища. Перевірте **Settings → Environment
   Variables**: має з'явитися `DATABASE_URL` (і зазвичай `DATABASE_URL_UNPOOLED`,
   `PGHOST` тощо). Якщо Vercel створив їх із префіксом (наприклад
   `STORAGE_DATABASE_URL`), створіть вручну змінну **`DATABASE_URL`** з тим самим
   значенням — код читає лише `DATABASE_URL`.

**Pooled чи direct URL?**

| URL | Як виглядає | Де використовувати |
| --- | --- | --- |
| Pooled (PgBouncer) | хост містить `-pooler`, напр. `ep-xxx-pooler.eu-central-1.aws.neon.tech` | **Vercel** (`DATABASE_URL`): багато коротких з'єднань із серверлес-функцій |
| Direct (unpooled) | хост без `-pooler` | локальні адмін-команди, якщо pooled чомусь не працює; відновлення/дампи |

Код вимикає server-side prepared statements і використовує лише транзакційні
advisory-локи, тому сумісний із pooled-режимом. URL має містити
`sslmode=require` (Neon додає його сам). Якщо в pooled-режимі на Vercel трапиться
помилка з'єднання — тимчасово поставте direct URL у `DATABASE_URL` і
повідомте розробнику. **[live]**

Таблиці створюються автоматично під час першого з'єднання (additive-міграції,
паралельні холодні старти серіалізуються advisory-локом).

---

## 4. Змінні середовища

Де: **Project → Settings → Environment Variables → Add New**. Для кожної змінної:
**Key**, **Value**, **Environments = Production**, для секретів увімкніть
**Sensitive** (значення більше не показуватиметься). **Після будь-якої зміни змінних
потрібен новий деплой** (**Deployments → … → Redeploy**), інакше функція бачить
старі значення.

Згенерувати випадковий секрет (кожен — окремим запуском):

```bash
python3 -c "import secrets;print(secrets.token_urlsafe(32))"
```

### Обов'язкові

| Змінна | Значення | Примітка |
| --- | --- | --- |
| `DATABASE_URL` | pooled URL Neon (крок 3) | без неї функція на Vercel відмовляється працювати |
| `CRON_SECRET` | згенерований секрет | Vercel сам додає `Authorization: Bearer $CRON_SECRET` до запитів розкладу; також захищає `/api/status`, `/api/cron/*` і детальний `/api/health` |
| `TELEGRAM_BOT_TOKEN` | токен від BotFather | **Sensitive** |
| `TELEGRAM_CHAT_ID` | ваш chat ID (число) | бот обробляє лише цей чат |
| `TELEGRAM_WEBHOOK_SECRET` | згенерований секрет (лише `A-Z a-z 0-9 _ -`, ≥16 символів; `token_urlsafe` підходить) | той самий секрет передається Telegram на кроці 7 |
| `PUBLIC_BASE_URL` | `https://<HOST>` без `/` в кінці | потрібен для посилання на Excel у digest і команди `/export` |

### Рекомендовані

| Змінна | Значення | Примітка |
| --- | --- | --- |
| `GMAIL_TOKEN_JSON` | вивід `job-radar gmail-token-export` (крок 5) | без неї Gmail-алерти не збираються (решта джерел працює); **Sensitive** |
| `EXPORT_SIGNING_KEY` | окремий згенерований секрет | ключ підпису Excel-посилань; без нього ключ виводиться з `CRON_SECRET`. Зміна ключа анулює всі видані посилання |
| `AI_DAILY_BUDGET_USD` | напр. `0.20` | жорсткий денний ліміт AI-витрат; **обов'язково**, якщо задано `OPENAI_API_KEY` |

### Необов'язкові

| Змінна | За замовчуванням | Навіщо |
| --- | --- | --- |
| `OPENAI_API_KEY` | — | AI-triage, scoring, листи, coach/scout; **Sensitive** |
| `OPENAI_MODEL` | `gpt-5.4-nano` | модель |
| `OPENAI_BASE_URL` | api.openai.com | OpenAI-сумісний endpoint, напр. Vercel AI Gateway `https://ai-gateway.vercel.sh/v1` |
| `OPENAI_INPUT_COST_PER_MILLION` / `OPENAI_OUTPUT_COST_PER_MILLION` | `0.20` / `1.25` | ціни для обліку бюджету; оновіть під свою модель |
| `JOB_RADAR_TRIAGE_LIMIT` | `0` (вимкнено) | скільки `review`-вакансій за запуск оцінює AI-triage (напр. `10`) |
| `JOB_RADAR_SCORE_LIMIT` | `0` (вимкнено) | скільки вакансій за запуск оцінює AI-scoring (напр. `5`) |
| `JOB_RADAR_WRITER_LIMIT` | `3` | скільки чернеток листів за запуск |
| `JOB_RADAR_EVENING_DIGEST` | `true` | вечірній digest лише з новими вакансіями |
| `JOB_RADAR_SCOUT_AUTO_ADD` / `JOB_RADAR_COACH_AUTO_ADD` | `false` | автододавання перевірених компаній / пошуків у конфіг |
| `JOB_RADAR_TELEGRAM_BACKUP` | **`false`** | щотижневий gzip-JSON **усієї бази, включно з приватним профілем**, документом у Telegram. Основний бекап — Neon PITR; вмикайте лише свідомо |
| `JOB_RADAR_BUDGET_SECONDS` | `240` | бюджет часу стадії (30–280, ліміт функції 300 с) |
| Інші `JOB_RADAR_*` | див. `.env.example` | тонке налаштування стадій |

Повний перелік із коментарями — у [`.env.example`](../.env.example). Нічого з
цього не комітьте в Git.

---

## 5. Одноразове локальне налаштування проти Neon

Робиться на вашому комп'ютері один раз (і повторно — коли змінюєте профіль,
пошуки чи компанії). Direct або pooled URL Neon візьміть у **Vercel → Storage →
ваша база → .env.local / Connection string** або в консолі Neon (**Connect**).

```bash
git clone https://github.com/<owner>/jobsearchhelper.git
cd jobsearchhelper
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e .

# Приватні файли (ігноруються Git): заповніть своїми правдивими даними
cp candidate_profile.example.yaml data/candidate_profile.yaml
cp searches.example.yaml data/searches.yaml        # 1–8 пошуків
cp companies.example.yaml data/companies.yaml      # компанії з ATS-бордами
# перевірити борд перед додаванням (одна мережева перевірка публічного API):
job-radar ats-verify --ats greenhouse --slug <slug>

# Підключення до Neon лише в цій сесії термінала (не записуйте в історію/файли Git)
export DATABASE_URL='postgresql://...neon.tech/neondb?sslmode=require'

job-radar config-push --kind profile   --file data/candidate_profile.yaml
job-radar config-push --kind searches  --file data/searches.yaml
job-radar config-push --kind companies --file data/companies.yaml
job-radar config-show --kind searches      # лише ключі й кількість, без значень
```

Gmail-токен:

```bash
# secrets/credentials.json — OAuth-клієнт Desktop app (README, «1. Setup»)
job-radar backfill --days 2 --limit 3 --dry-run   # відкриє браузер, створить secrets/token.json
job-radar gmail-token-export                       # друкує JSON-рядок для GMAIL_TOKEN_JSON
```

Скопіюйте **останній рядок** виводу (JSON з `refresh_token`, `client_id`,
`client_secret`) у змінну `GMAIL_TOKEN_JSON` у Vercel (Sensitive, Production) або
одразу через CLI:

```bash
vercel link                                    # один раз, обрати проєкт
job-radar gmail-token-export | vercel env add GMAIL_TOKEN_JSON production
```

Це пароль до вашої пошти (лише читання): не вставляйте його в чати, issues чи
файли репозиторію.

---

## 6. Деплой і перший запуск

1. Після додавання змінних зробіть новий деплой: **Deployments → останній →
   ⋯ → Redeploy**, або `git push` у `main`, або з термінала `vercel --prod`.
2. Перевірте health (публічна відповідь містить лише статус і назви проблемних
   перевірок):

   ```bash
   export HOST=job-radar.vercel.app          # ваш домен
   export CRON_SECRET='...'                  # те саме значення, що у Vercel
   curl -s https://$HOST/api/health
   # до першого успішного collect очікувано: {"status":"ok","failing":[]} або 503 з "collect"
   curl -s -H "Authorization: Bearer $CRON_SECRET" https://$HOST/api/health   # детально
   ```

   `{"status":"unavailable","failing":["database"]}` означає проблему з
   `DATABASE_URL` (див. розділ 10).
3. Запустіть перший збір вручну (може тривати до 5 хвилин):

   ```bash
   curl -s --max-time 310 -X POST -H "Authorization: Bearer $CRON_SECRET" \
     https://$HOST/api/cron/collect
   ```

   У відповіді: `status` (`success`/`partial`/`failed`), `complete`
   (`false` = частина джерел ще в черзі — повторіть той самий запит), `results` по
   джерелах. Повтор після завершення повертає `noop`.
4. Далі вручну (необов'язково, розклад зробить це сам):

   ```bash
   for stage in screen score crew digest; do
     curl -s --max-time 310 -X POST -H "Authorization: Bearer $CRON_SECRET" \
       https://$HOST/api/cron/$stage; echo
   done
   ```

   `digest` надішле перший digest у Telegram (разом із посиланням на Excel на 7
   днів). Повторний виклик у тому ж вікні нічого не надсилає повторно.
5. Подивіться стан:

   ```bash
   curl -s -H "Authorization: Bearer $CRON_SECRET" https://$HOST/api/status
   ```

   Там останні запуски стадій, прогрес збору поточного вікна і health.
6. Розклад: **Project → Schedules** (або `vercel schedules list`) — має бути 13
   записів, усі **Active** у production. Тут же історія виконань і кнопка
   **Run Schedule** для ручного запуску. **[live]**

Коди відповідей `/api/cron/<stage>`: `200` — успіх/частково/нічого робити,
`409` — інша стадія ще працює (це нормально, наступний запуск продовжить),
`500` — стадія впала (деталі в тілі відповіді і в `/api/status`), `401` — не той
`CRON_SECRET`, `503` — `CRON_SECRET` не задано.

---

## 7. Telegram webhook

Локально (потрібні лише токен бота і секрет webhook, база не потрібна):

```bash
export TELEGRAM_BOT_TOKEN='123456789:AA...'
export TELEGRAM_WEBHOOK_SECRET='...'   # те саме значення, що у Vercel
job-radar telegram-webhook-set --url https://$HOST/api/telegram
job-radar telegram-webhook-info
```

`telegram-webhook-info` має показати `Webhook host: <HOST>`, `Pending updates: 0`
і без `Last error`. Перевірка:

1. Напишіть боту `/status` → відповідь `Job Radar: ok` (або перелік проблем).
2. `/export` → посилання на Excel (діє 7 днів).
3. У digest натисніть **Applied** або **Skip** біля вакансії → Telegram покаже
   «Applied»/«Skipped»; повторне натискання нічого не дублює. **[live]**

Повідомлення з інших чатів ігноруються; без правильного секрету endpoint
відповідає `401`. Поки webhook встановлено, локальна команда `telegram-poll`
нічого не отримує — це очікувано.

---

## 8. Uptime-монітор

Будь-який безкоштовний зовнішній монітор (UptimeRobot, Better Stack, Healthchecks
тощо):

- тип **HTTP(s)**, URL `https://<HOST>/api/health`, метод `GET`, без заголовків;
- «down», якщо код ≠ `200` (сервіс повертає `503`, коли щось не так);
- інтервал **30–60 хвилин**: стан оновлюється раз на кілька годин, а кожна
  перевірка будить Neon (часті перевірки не дають базі засинати і з'їдають
  безкоштовні compute-години);
- сповіщення: email або Telegram самого монітора.

Що означає `503` (`failing` у відповіді):

| Назва | Причина | Що робити |
| --- | --- | --- |
| `collect` | немає успішного `collect` понад 36 год | Schedules → історія; `/api/status`; запустити collect вручну |
| `stages` | якась стадія впала двічі поспіль | `/api/status` → `error` останніх запусків |
| `telegram_outbox` | доставка в Telegram у стані «unknown» (обрив під час надсилання) | перевірити, чи дійшло повідомлення; див. розділ 10 |
| `gmail` | Gmail `invalid_grant` | перевипустити токен (розділ 10) |
| `database` | немає з'єднання з базою | `DATABASE_URL`, статус Neon |

Незалежно від монітора, після кожної стадії бот сам надсилає алерт (не частіше
одного разу на добу для кожної умови): стадія впала двічі, немає збору 36 год,
Gmail `invalid_grant`, вичерпано AI-бюджет. Якщо Vercel або Telegram недоступні,
ці алерти не дійдуть — для цього і потрібен зовнішній монітор.

---

## 9. Семиденне приймання, відкат і вартість

### Що перевіряти щодня (≈5 хвилин)

| Де | Що має бути |
| --- | --- |
| Telegram | ранковий digest приблизно 07:30–07:45 (Hobby додає до 15 хв випадкової затримки); вечірній — лише якщо є нове |
| Telegram `/status` | `Job Radar: ok` |
| Vercel → Schedules → executions | ранкові і вечірні запуски з кодом 200; поодинокі `409` допустимі; `500` — розібратися |
| `/api/status` (з Bearer) | `collect` має `complete: true` у ранковому вікні; без помилок, що повторюються |
| Uptime-монітор | без інцидентів або з поясненими |
| Кнопки | хоча б раз за тиждень натиснути Applied/Skip і перевірити Excel (`/export`) |

Запишіть результати кожного дня в `docs/PROGRESS.md` (дата, digest отримано так/ні,
кількість нових вакансій, помилки, ручні втручання). Приймання пройдене, коли **7
днів поспіль** система працювала без ручного втручання.

На 7-й день додатково: розмір бази в Neon, сума AI-витрат (рядок «Estimated API
cost» у digest), пробне відновлення Neon у тимчасову гілку (нижче).

### Відкат

- **Код:** Vercel → **Deployments** → попередній робочий production-деплой →
  **⋯ → Instant Rollback** (на Hobby — до попереднього production-деплою; на Pro —
  до будь-якого). Розклад теж повертається до версії з того деплою. Міграції бази
  лише додають таблиці/колонки, тож стара версія коду працює з новою схемою.
- **Дані:** Neon → проєкт → **Branches** / **Restore**: відновлення гілки на момент
  часу (point-in-time) або створення нової гілки з минулого моменту для
  перевірки. Якщо відновлюєте в нову гілку, оновіть `DATABASE_URL` у Vercel і
  зробіть Redeploy. Вікно історії залежить від плану Neon (на Free — короткий
  період, на платних — до кількох тижнів); перевірте у налаштуваннях проєкту Neon.
  **[live]**
- **Telegram:** якщо webhook зламався — `job-radar telegram-webhook-set` ще раз;
  Telegram зберігає невидані оновлення до 24 год.

### Розклад і план Vercel (Hobby vs Pro)

`vercel.json` містить 13 статичних розкладів (Europe/Vienna) з інтервалом 20 хв:

| Час | Стадія | | Час | Стадія |
| --- | --- | --- | --- | --- |
| 05:10 | maintenance | | 07:10 | crew |
| 05:30, 05:50, 06:10 | collect ×3 | | 07:30 | digest |
| 06:30 | screen | | 17:30, 17:50 | collect ×2 (вечір) |
| 06:50 | score | | 18:10 / 18:30 / 18:50 | screen / score / digest |

| | Hobby (безкоштовно) | Pro (≈ $20/міс за учасника) |
| --- | --- | --- |
| Кількість статичних розкладів | до 100 на деплой — 13 вміщаються, згортати стадії не потрібно | до 10 000 на команду |
| Точність запуску | jitter завжди до 15 хв | jitter 1–15 хв (за замовчуванням 1) |
| Тривалість функції | 300 с (максимум) | 300 с за замовчуванням, до 800 с |
| Використання | особисте некомерційне | будь-яке |

Рішення: **починати з Hobby, `vercel.json` без змін.** Компроміс Hobby — кожна
стадія стартує із затримкою до 15 хв. Інтервал 20 хв гарантує порядок: стадія
триває не довше 5 хв, тож навіть при максимальній різниці затримок наступна
стартує не раніше, ніж закінчиться попередня; рідкісний збіг дає `409 busy`, а
стадії ідемпотентні й продовжують роботу наступним запуском (`collect` має три
спроби вранці). Розклади використовують `path`-цілі (публічний маршрут, захищений
`CRON_SECRET`), бо одна FastAPI-функція обслуговує і розклад, і webhook, і health;
приватні `function`-цілі потребують окремої функції з єдиним тригером. Path-цілі
Vercel не повторює при помилці — повтор забезпечують додаткові слоти `collect` і
наступне вікно. Нові статичні розклади активні лише в production.

### Очікувана вартість на місяць

| Сервіс | Оцінка |
| --- | --- |
| Vercel Hobby | $0 (≈ 400 викликів функції на місяць + health-перевірки — далеко в межах лімітів) |
| Neon Free | $0 (база невелика; монітор раз на 30–60 хв, щоб compute засинав) |
| OpenAI | ≤ `AI_DAILY_BUDGET_USD` × 30 (напр. $0.20/день → ≤ $6/міс; без ключа — $0) |
| Telegram, uptime-монітор | $0 |

---

## 10. Типові проблеми

| Симптом | Причина | Рішення |
| --- | --- | --- |
| Алерт «Gmail authorization expired (invalid_grant)», health `gmail` | refresh token відкликано або consent screen у статусі **Testing** (7-денний термін) | опублікувати OAuth-застосунок (**In production**, розділ 1); локально видалити `secrets/token.json`, `job-radar backfill --days 1 --limit 1 --dry-run`, потім `job-radar gmail-token-export` → оновити `GMAIL_TOKEN_JSON` → Redeploy. Сигнал зникне після наступного успішного збору |
| `401` на `/api/cron/...` | інший `CRON_SECRET` у запиті, або змінну змінили без Redeploy | порівняти значення; Redeploy. Для розкладу Vercel підставляє заголовок сам |
| `401`/сторінка входу Vercel замість JSON | увімкнено Deployment Protection для production | Settings → Deployment Protection: захищати лише Preview |
| `503 {"error":"CRON_SECRET is not configured"}` | змінна відсутня в Production | додати, Redeploy |
| `409 {"status":"busy"}` | інша стадія ще тримає lease (до 330 с) | нічого: наступний запуск продовжить; якщо постійно — дивитися `/api/status` |
| `500` на стадії | стадія завершилася `failed` | тіло відповіді і `/api/status` → `errors`; `No sources configured` → зробити `config-push` searches/companies або задати `GMAIL_TOKEN_JSON` |
| `504 FUNCTION_INVOCATION_TIMEOUT` | стадія перевищила 300 с | зменшити `JOB_RADAR_BUDGET_SECONDS` (напр. 200); повідомити розробнику, яке джерело повільне |
| Health `503`, `failing: ["database"]`; `DATABASE_URL is required on Vercel` | немає/неправильний `DATABASE_URL`, Neon недоступний | перевірити змінну (має починатися з `postgres://` або `postgresql://`), статус Neon; спробувати direct URL |
| Health `503`, `collect` | розклад не запускається або всі джерела падають | Schedules активні? `curl` collect вручну; LinkedIn часто блокує дата-центрові IP (`blocked`), ATS-борди й Gmail від цього не залежать |
| Health `503`, `telegram_outbox` | надсилання обірвалося, стан доставки невідомий | автоматично не надсилається повторно (щоб не було дублів). Neon → **SQL Editor**: `SELECT notification_key, status FROM notification_outbox WHERE status = 'unknown';`. Якщо повідомлення в Telegram **є** — `UPDATE notification_outbox SET status = 'sent' WHERE notification_key = '<ключ>';`; якщо **немає** — `... SET status = 'pending' ...` і того ж дня ще раз викликати відповідну стадію (`digest`). Ніколи не видаляйте рядки outbox |
| Webhook не отримує оновлень, кнопки «крутяться» | не встановлено webhook, інший секрет, захист деплою, `TELEGRAM_BOT_TOKEN` відсутній (endpoint дає 503) | `job-radar telegram-webhook-info` → `Last error`; повторити `telegram-webhook-set`; перевірити змінні і Redeploy |
| `/status` у Telegram не відповідає, а кнопки працюють | повідомлення з іншого чату або з групи | писати боту в особистому чаті з `TELEGRAM_CHAT_ID` |
| Алерт «AI budget is spent» | досягнуто `AI_DAILY_BUDGET_USD` | очікувано: AI-стадії продовжать завтра; підняти ліміт за потреби |
| Excel-посилання дає `403` | минуло 7 днів, посилання пошкоджене або змінено ключ підпису | надіслати боту `/export` для нового посилання |
| Збірка Vercel падає на залежностях | невідповідність Python-версії або resolver | перевірити, що `.python-version` = `3.12`; логи збірки; локально: свіжий venv `pip install -r requirements.txt` |

Безпека в експлуатації: Excel-посилання — це «ключ на 7 днів» (його не можна
відкликати поштучно; змініть `EXPORT_SIGNING_KEY`, щоб анулювати всі). Посилання з
підписом може потрапити в журнали запитів Vercel, доступні учасникам проєкту.
Ніколи не публікуйте `CRON_SECRET`, токени і `GMAIL_TOKEN_JSON`; при підозрі на
витік — згенеруйте нові значення, Redeploy, повторіть `telegram-webhook-set`, а для
Gmail відкличте доступ у <https://myaccount.google.com/permissions>.
