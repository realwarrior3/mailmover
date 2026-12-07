# MailMover

Самостійно розміщуваний веб-застосунок для архівування багатьох IMAP-акаунтів у
локальне сховище та перенесення вибраних листів і папок між поштовими серверами.

Проєкт орієнтований на Debian 13, але працює будь-де, де є Python 3.11+.
Інтерфейс — українською.

## Можливості

- Додавання необмеженої кількості IMAP-акаунтів через веб-інтерфейс.
- Повна синхронізація дерева папок, включно з невидимими батьківськими папками.
- Збереження кожного листа як оригінального RFC822 `.eml` плюс JSON-метаданих.
- Збереження `UID`, `UIDVALIDITY`, прапорців, `INTERNALDATE`, `Message-ID`
  і SHA-256 вмісту.
- Ідемпотентна повторна синхронізація: листи не дублюються.
- Якщо сервер змінив `UIDVALIDITY`, листи зіставляються за SHA-256 вмісту.
- Зниклі на сервері листи не видаляються з архіву, а позначаються як
  `remote_deleted`.
- Експорт вибраних папок або окремих листів в інший акаунт.
- Відтворення ієрархії папок, прапорців та `INTERNALDATE` під час експорту.
- Повторний експорт за замовчуванням пропускає вже перенесені листи
  (таблиця `export_map`).
- Фонові завдання з журналом, прогресом і скасуванням.
- Планувальник періодичної синхронізації.
- Явні режими TLS: `ssl`, `starttls`, `none`, а також окремі перемикачі
  «ігнорувати помилки TLS» і «дозволити застарілі версії TLS».
- Паролі IMAP шифруються Fernet-ключем, похідним від `MAILMOVER_SECRET_KEY`.

## Встановлення на Debian 13

Код, віртуальне середовище, `.env`, архів і SQLite лежать в одній теці
`/opt/mailmover`. Завантаження проєкту з GitHub і є встановленням; окремого
копіювання файлів не потрібно.

### 1. Системні пакети

```bash
sudo apt update
sudo apt install -y ca-certificates git curl python3 python3-venv python3-pip nginx sqlite3
```

### 2. Системний користувач

```bash
sudo useradd --system --no-create-home --home /opt/mailmover \
  --shell /usr/sbin/nologin mailmover
```

### 3. Клонування з GitHub

`git clone` без другого аргументу створює теку з назвою репозиторію —
`/opt/mailmover`, тобто назва теки збігається з назвою проєкту.

```bash
cd /opt
sudo git clone https://github.com/realwarrior3/mailmover.git
cd /opt/mailmover
```

### 4. Python-середовище

```bash
sudo python3 -m venv .venv
sudo .venv/bin/pip install --upgrade pip
sudo .venv/bin/pip install -r requirements.txt
```

### 5. Конфігурація та каталог даних

```bash
sudo cp deploy/mailmover.env.example .env
sudo install -d -o mailmover -g mailmover -m 0700 /opt/mailmover/data
sudo editor .env
# Після редагування відновіть права, якщо редактор їх змінив:
sudo chown root:mailmover .env
sudo chmod 0640 .env
```

Мінімально заповніть у `/opt/mailmover/.env`:

```ini
MAILMOVER_ADMIN_PASSWORD=довгий-унікальний-пароль
MAILMOVER_SECRET_KEY=довгий-випадковий-рядок
MAILMOVER_DATA_DIR=/opt/mailmover/data
MAILMOVER_COOKIE_SECURE=1
```

`MAILMOVER_SECRET_KEY` можна згенерувати так:

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(48))"
```

Якщо пароль містить пробіли, `#` або лапки, візьміть значення в подвійні
лапки. Файл `.env` і каталог `data/` додані до `.gitignore`, тому `git pull`
їх не перезапише.

## Конфігурація

Усі параметри читаються з `.env` у корені проєкту або зі змінних середовища.

| Змінна | Типове значення | Призначення |
| --- | --- | --- |
| `MAILMOVER_ADMIN_PASSWORD` | — | Пароль для входу в UI. Якщо не заданий, вхід заблокований. |
| `MAILMOVER_SECRET_KEY` | генерується | Ключ для шифрування паролів і підпису сесій. |
| `MAILMOVER_DATA_DIR` | `./data` | Каталог архіву, SQLite та `secret.key`. |
| `MAILMOVER_DB_PATH` | `<data>/mailmover.sqlite3` | Окремий шлях до бази SQLite. |
| `MAILMOVER_HOST` | `127.0.0.1` | Адреса прослуховування. |
| `MAILMOVER_PORT` | `8000` | Порт. |
| `MAILMOVER_COOKIE_SECURE` | `0` | `1` для HTTPS-only cookie (рекомендовано за nginx). |
| `MAILMOVER_SESSION_MAX_AGE` | `43200` | Час життя сесії в секундах. |
| `MAILMOVER_SCHEDULER` | `1` | Увімкнути планувальник. |
| `MAILMOVER_JOB_WORKERS` | `2` | Кількість фонових потоків. |
| `MAILMOVER_IMAP_TIMEOUT` | `120` | Таймаут IMAP у секундах. |
| `MAILMOVER_FETCH_BATCH` | `40` | Розмір пакета UID для `FETCH`. |
| `MAILMOVER_PAGE_SIZE` | `50` | Листів на сторінку в UI. |

Якщо `MAILMOVER_SECRET_KEY` не заданий, застосунок створює `data/secret.key`.
Не втрачайте цей файл: без нього збережені паролі акаунтів неможливо
розшифрувати. Сам архів `.eml` від цього не постраждає.

> Застосунок розрахований на **один процес Uvicorn** (один worker). Планувальник
> і черга завдань працюють у пам'яті процесу. Для кількох інстансів потрібна
> зовнішня черга (наприклад, Celery/RQ).

## systemd-сервіс (символьним посиланням)

Юніт лежить у проєкті, а в systemd підключається посиланням:

```bash
sudo ln -sfn /opt/mailmover/deploy/mailmover.service \
  /etc/systemd/system/mailmover.service
sudo systemctl daemon-reload
sudo systemctl enable --now mailmover
sudo systemctl status mailmover
journalctl -u mailmover -f
```

Еквівалентний варіант — `systemctl link`:

```bash
sudo systemctl link /opt/mailmover/deploy/mailmover.service
sudo systemctl enable --now mailmover
```

Сервіс працює від користувача `mailmover`, читає `/opt/mailmover/.env`,
використовує `/opt/mailmover/.venv` і має право запису лише в
`/opt/mailmover/data`. Після зміни `deploy/mailmover.service` достатньо
виконати:

```bash
sudo systemctl daemon-reload
sudo systemctl restart mailmover
```

## Nginx і HTTPS

```bash
sudo cp /opt/mailmover/deploy/nginx-mailmover.conf \
  /etc/nginx/sites-available/mailmover
sudo editor /etc/nginx/sites-available/mailmover
sudo ln -sfn /etc/nginx/sites-available/mailmover \
  /etc/nginx/sites-enabled/mailmover
sudo nginx -t
sudo systemctl reload nginx
```

Відредагуйте `server_name` і шляхи до сертифікатів. Для TLS-сертифіката
використайте Let's Encrypt:

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d mail.example.com
```

або власний сертифікат. Після переходу на HTTPS переконайтеся, що в `.env`
стоїть `MAILMOVER_COOKIE_SECURE=1`, і перезапустіть сервіс.

## Перевірка

```bash
curl -fsS http://127.0.0.1:8000/health
# {"status":"ok"}
```

Далі відкрийте `https://mail.example.com`, увійдіть паролем адміністратора
та додайте перший IMAP-акаунт. Якщо сервіс не стартує, подивіться
`journalctl -u mailmover -n 100 --no-pager` або запустіть вручну:

```bash
cd /opt/mailmover
sudo -u mailmover .venv/bin/python -m app
```

## Права доступу

- `/opt/mailmover` — код і `.venv`, власник `root:root`, `0755`; сервіс лише
  читає.
- `/opt/mailmover/.env` — `root:mailmover`, `0640`.
- `/opt/mailmover/data` — `mailmover:mailmover`, `0700`.
- Веб-застосунок не повинен бути доступний напряму ззовні; слухайте
  `127.0.0.1` і використовуйте nginx.

## Як працює архів

```
data/
  secret.key
  mailmover.sqlite3
  accounts/
    1/
      .mailmover-account.json
      mail/
        INBOX/
          <local-id>.eml
          <local-id>.json
          .mailmover-folder.json
        Archive/
          2024/
            ...
```

- `.eml` — байт-у-байт оригінал листа, придатний для повторного експорту.
- `.json` — побічні метадані: джерело, UID, UIDVALIDITY, прапорці, дати,
  SHA-256, прапорець `remote_deleted`.
- SQLite — індекс для швидкого пошуку, пагінації та ідемпотентності.
- Імена каталогів безпечні для Linux і Windows: небезпечні символи
  percent-екрануються, тому різні IMAP-назви не злипаються.

### Ідентичність листа

Ключ у межах папки — `(folder_id, uidvalidity, uid)`. Повторна синхронізація
оновлює прапорці та не створює дублікатів. Якщо сервер змінює `UIDVALIDITY`,
застосунок завантажує листи й зіставляє їх із наявними за SHA-256 вмісту,
оновлюючи UID/UIDVALIDITY замість створення копій.

Лист, якого більше немає на сервері, позначається `remote_deleted = 1`, але
файл і запис залишаються в архіві. Це захищає від втрати даних через помилки
сервера або тимчасові збої.

## Експорт

1. Виберіть акаунт-джерело і цільовий акаунт.
2. Виберіть папки або окремі листи.
3. За потреби задайте префікс цільових папок, наприклад `Imported`.
4. Запустіть експорт.

Під час експорту:

- цільові папки створюються за потреби, разом з батьківськими;
- лист додається через IMAP `APPEND` з оригінальним RFC822-вмістом;
- прапорці `\Seen`, `\Answered`, `\Flagged`, `\Draft` переносяться;
- `\Recent` не переноситься, бо це тимчасовий стан IMAP-сесії;
- `\Deleted` переноситься лише за явною опцією;
- `INTERNALDATE` передається з оригінальним моментом часу;
- якщо сервер повертає `APPENDUID`, він зберігається в `export_map`;
- листи, позначені в архіві як видалені на сервері-джерелі
  (`remote_deleted`), теж експортуються: архів зберігає їх навмисно. Якщо
  потрібно перенести лише актуальні, вибирайте конкретні папки/листи з
  урахуванням цього.

Повторний запуск експорту в ту саму цільову папку пропускає вже перенесені
листи. Опція «Повторно експортувати» ігнорує цю перевірку.

### Обмеження експорту

- Сервер-ціль може не приймати деякі custom keywords. Застосунок повторює
  `APPEND` лише із системними прапорцями, якщо перша спроба відхилена.
- Gmail мітки не є звичайними папками; під час експорту в Gmail ієрархія
  може відображатися як вкладені папки залежно від налаштувань акаунта.
- Дублікати, які вже фізично були на цільовому сервері до першого експорту,
  не виявляються; `export_map` знає лише про експорти, зроблені цим
  застосунком.
- Один процес і один worker. Для великих архівів збільшуйте
  `MAILMOVER_IMAP_TIMEOUT` та запускайте синхронізацію вночі.

## Старі сервери з поганими сертифікатами

Для сервера, доступного лише за IP-адресою, з простроченим або самопідписаним
сертифікатом:

1. Вкажіть `host` як IP-адресу або ім'я.
2. Виберіть правильний режим: `SSL/TLS` (зазвичай 993) або `STARTTLS`
   (зазвичай 143).
3. Увімкніть «Ігнорувати помилки TLS».
4. Для дуже старих серверів увімкніть «Дозволити застарілі версії TLS».

Попередження: ігнорування перевірки сертифіката робить з'єднання вразливим до
атаки «людина посередині». Використовуйте це лише для контрольованих застарілих
серверів і по можливості перенесіть пошту на захищений сервер.

## Резервне копіювання

Мінімальний набір для відновлення:

- каталог `/opt/mailmover/data` (`.eml`, `.json`, SQLite, `secret.key`);
- `/opt/mailmover/.env` або щонайменше `MAILMOVER_SECRET_KEY`;
- конфігурація nginx і symlink на systemd-юніт.

Приклад узгодженої копії SQLite без зупинки сервісу:

```bash
sudo sqlite3 /opt/mailmover/data/mailmover.sqlite3 \
  ".backup '/backup/mailmover-$(date +%F).sqlite3'"
```

Файли `.eml` можна копіювати звичайним `rsync`. Для повної цілісності краще
зупинити сервіс на час копіювання:

```bash
sudo systemctl stop mailmover
sudo rsync -a /opt/mailmover/data/ /backup/mailmover-data/
sudo systemctl start mailmover
```

## Оновлення

Оновлення — це `git pull` у тій самій теці. `.env` і `data/` не відстежуються
git, тому залишаються на місці.

```bash
cd /opt/mailmover
sudo git pull --ff-only
sudo .venv/bin/pip install -r requirements.txt
sudo systemctl daemon-reload   # якщо змінився deploy/mailmover.service
sudo systemctl restart mailmover
```

Якщо git скаржиться на «dubious ownership», одноразово виконайте:

```bash
sudo git config --global --add safe.directory /opt/mailmover
```

Схема SQLite мігрується автоматично під час старту. Перед оновленням зробіть
резервну копію каталогу даних.

> **Не запускайте `git clean -fdx` у `/opt/mailmover`**: оскільки `.env`,
> `.venv` і `data/` лежать у тій самій теці, ця команда їх видалить.

## Діагностика

- **Вхід заблокований** — не заданий `MAILMOVER_ADMIN_PASSWORD`.
- **Не вдалося розшифрувати пароль** — змінився `MAILMOVER_SECRET_KEY` або
  втрачено `data/secret.key`. Пароль акаунта потрібно ввести заново.
- **Сертифікат не пройшов перевірку** — увімкніть «Ігнорувати помилки TLS» або
  виправте сертифікат на сервері.
- **Сервер відхилив пароль** — перевірте логін/пароль; для Gmail, Outlook та
  інших великих провайдерів потрібен app password.
- **Завдання «Перервано під час зупинки сервера»** — так позначаються
  незавершені завдання після перезапуску. Просто запустіть синхронізацію ще раз;
  вона ідемпотентна.
- **Немає листів у папці** — перевірте журнал завдання; деякі сервери не
  дозволяють `SELECT` для папок із `\Noselect`.

## Тести

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
pytest
```

Тести не потребують реального IMAP-сервера: синхронізація й експорт
перевіряються на фейкових IMAP-клієнтах.

## Структура проєкту

```
app/
  main.py            FastAPI-застосунок, middleware, lifespan
  web.py             маршрути та шаблони UI
  jobs.py            пул потоків, планувальник, скасування
  sync_service.py    синхронізація IMAP -> локальний архів
  export_service.py  експорт локальний архів -> IMAP
  imap_conn.py       SSL/STARTTLS/legacy TLS з'єднання
  storage.py         .eml + JSON, безпечні шляхи
  mime.py            розбір листів, прапорці, текстовий preview
  repository.py      доступ до SQLite
  db.py              схема та міграції
  security.py        Fernet, пароль адміністратора, CSRF
  templates/         Jinja2-шаблони (українською)
  static/            CSS та JS
deploy/
  mailmover.service
  mailmover.env.example
  nginx-mailmover.conf
tests/
.env.example         шаблон конфігурації для розробки
requirements.txt
requirements-dev.txt
```

Робочі файли (`data/`, `.env`, `.venv/`, `__pycache__/`, логи, архіви)
перелічені в `.gitignore` і не потрапляють у GitHub.

## Безпека

- Увесь UI доступний лише після входу за паролем адміністратора.
- Сесія підписана `itsdangerous`; cookie `HttpOnly`, `SameSite=Strict`,
  за потреби `Secure`.
- Кожна змінювальна форма захищена CSRF-токеном.
- Паролі IMAP шифруються в SQLite; ключ не зберігається в базі.
- HTML-вміст листів не рендериться в браузері; показується лише текстовий
  preview, а оригінал доступний як `.eml`.
- Ставте застосунок за HTTPS reverse proxy. Не відкривайте порт Uvicorn
  напряму в інтернет.
