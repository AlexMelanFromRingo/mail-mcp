<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/banner-dark.svg">
  <img alt="mail-mcp: линия Claude расходится на четыре линии ящиков — main (Gmail), student (Google Workspace), work (Microsoft 365) и uni (IMAP / SMTP)" src="assets/banner-light.svg" width="100%">
</picture>

[English](README.md) &nbsp;|&nbsp; [Українська](README.uk.md) &nbsp;|&nbsp; **Русский**

[![tests](https://img.shields.io/github/actions/workflow/status/AlexMelanFromRingo/mail-mcp/ci.yml?branch=main&style=flat-square&label=tests&labelColor=17233F)](https://github.com/AlexMelanFromRingo/mail-mcp/actions/workflows/ci.yml)
[![python](https://img.shields.io/badge/python-3.13%2B-2D5BE3?style=flat-square&labelColor=17233F)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP_SDK-2.x-0C9B72?style=flat-square&labelColor=17233F)](https://modelcontextprotocol.io)
[![license](https://img.shields.io/badge/license-MIT-E3A008?style=flat-square&labelColor=17233F)](LICENSE)
[![mailboxes](https://img.shields.io/badge/Gmail_%7C_Workspace_%7C_M365_%7C_IMAP-9146C9?style=flat-square&labelColor=17233F&label=mailboxes)](#вход)

Встроенный коннектор Gmail в Claude видит только тот Google-аккаунт, под которым ты вошёл.
**mail-mcp** — локальный MCP-сервер, который держит все твои ящики (личный Gmail,
студенческий Google Workspace, Microsoft 365, почтовый сервер вуза) и даёт Claude
выбрать нужный по имени или алиасу либо искать сразу во всех.

> *«Что нового в студенческой почте за неделю?»*\
> *«Найди во всех ящиках письма про сессию.»*\
> *«Ответь преподавателю со студенческой, что приду в четверг.»*

## Что умеет Claude

| Инструмент | Что делает |
|---|---|
| `list_accounts` | Показывает ящики, их алиасы, статус входа и ящик по умолчанию |
| `search_emails` | Ищет в одном ящике или во всех (`"all"`) параллельно, новые сверху по времени получения сервером (заголовок `Date` отправитель может подделать). В Gmail понимает его синтаксис: `from:dean has:attachment newer_than:7d` |
| `read_email` | Возвращает письмо таким, каким его увидел бы ты: HTML в текст, скрытый текст вырезан, тело помечено как недоверенное. Показывает вложения с номерами. Письмо остаётся непрочитанным |
| `read_attachment` | Читает вложение: текст из PDF, Word, Excel, PowerPoint, HTML и текстовых файлов без скрытого текста или саму картинку. Вложенное письмо открывается как в `read_email` |
| `save_attachment` | Сохраняет вложение в папку загрузок (`~/Downloads/mail-mcp`) и никогда не перезаписывает файлы. Предупреждает об исполняемых файлах и замаскированных именах |
| `send_email` | Отправляет новое письмо или ответ в ветку: с `reply_to_uid` адресат, тема `Re:`, цитата и подпись подставляются сами. Прикладывает твои файлы по абсолютному пути. Если клиент умеет, просит подтвердить отправку в диалоге. Если часть получателей отклонена, вернёт `partially_sent` |
| `save_draft` | То же, что `send_email`, но кладёт письмо в «Черновики», чтобы ты отправил его сам |
| `mark_emails` | Помечает письма прочитанными или непрочитанными, ставит и снимает звёздочку |
| `move_emails` | Переносит письма в другую папку: `trash`, `spam`, `inbox` или любую из `list_folders` |
| `archive_emails` | Убирает письма из «Входящих», не удаляя: Gmail снимает ярлык «Входящие», остальные серверы переносят их в папку «Архив» |
| `list_folders` | Показывает папки и ярлыки, отмечая отправленные, черновики, спам и корзину |
| `semantic_search` | Ищет письма по смыслу во всех ящиках, на любом языке (см. [Поиск по смыслу](#поиск-по-смыслу)) |

Папки называются по-человечески, `inbox`, `sent`, `drafts`, `spam`, `trash`, `archive`, `all`, `starred`
или по-русски («отправленные», «черновики»), а сервер находит настоящие,
например `[Gmail]/Отправленные` или `Sent Items`.

## Быстрый старт

Нужны [uv](https://docs.astral.sh/uv/) и Python 3.13+.

1. **Установи**
   ```bash
   git clone https://github.com/AlexMelanFromRingo/mail-mcp.git ~/mail-mcp
   cd ~/mail-mcp && uv sync
   ```
2. **Опиши ящики.** `uv run mail-mcp init` создаст `~/.config/mail-mcp/accounts.toml`,
   впиши туда свои адреса:
   ```toml
   default = "main"

   [accounts.main]
   email = "you@gmail.com"
   provider = "gmail"          # gmail | microsoft | yandex | mailru | custom
   auth = "oauth"              # oauth | password (пароль приложения)
   aliases = ["основная", "личная"]

   [accounts.student]
   email = "you@student.university.edu"
   provider = "gmail"          # студенческий Google Workspace — тоже gmail
   auth = "password"
   aliases = ["студенческая", "учёба"]
   signature = "--\nИмя Фамилия, группа ИВТ-21"
   ```
3. **Войди** в каждый ящик и проверь их. `check` входит по IMAP и SMTP и ничего не отправляет:
   ```bash
   uv run mail-mcp login main
   uv run mail-mcp login student
   uv run mail-mcp check
   ```
4. **Подключи к Claude Code**
   ```bash
   claude mcp add mail --scope user -- uv --directory ~/mail-mcp run mail-mcp serve
   ```

## Вход

<details>
<summary><b>Пароль приложения (Google)</b>: самый быстрый способ</summary>

1. Включи двухэтапную аутентификацию в Google-аккаунте.
2. Создай пароль на <https://myaccount.google.com/apppasswords>.
3. Выполни `uv run mail-mcp login <ящик>` и вставь его. Пробелы можно оставить.

Администратор вуза может запретить пароли приложений в домене Workspace. Если страница
выдаёт ошибку, используй OAuth.
</details>

<details>
<summary><b>OAuth (Google)</b>: вход через браузер, токены обновляются сами</summary>

1. В <https://console.cloud.google.com/> создай проект и включи **Gmail API**.
2. **OAuth consent screen**: выбери *External* и добавь в **Test users** все адреса, которыми будешь входить.
3. **Credentials → Create credentials → OAuth client ID → Desktop app**. Скачай JSON в
   `~/.config/mail-mcp/google_client_secret.json`.
4. Выполни `uv run mail-mcp login <ящик>` и войди **именно этим** аккаунтом.

Пока приложение в статусе *Testing*, Google отзывает refresh-токены через **7 дней**.
Чтобы не входить заново каждую неделю, нажми **Publish app** на consent screen.
Для личного использования проверка не нужна: на экране «Приложение не проверено» нажми
*Дополнительно → Перейти*.

Под WSL ссылка для входа печатается в терминал. Открой её в браузере Windows:
редирект на `localhost` дойдёт до WSL.
</details>

<details>
<summary><b>OAuth (Microsoft 365 / Outlook)</b></summary>

> Реализовано, но ещё не проверено на реальном тенанте. Отчёты приветствуются.

1. В <https://entra.microsoft.com/> открой **App registrations → New registration**.
2. В **Authentication** включи **Allow public client flows**.
3. **API permissions → APIs my organization uses → Office 365 Exchange Online → Delegated**:
   `IMAP.AccessAsUser.All`, `SMTP.Send`.
4. Добавь клиент в `accounts.toml`:
   ```toml
   [oauth.microsoft]
   client_id = "<Application (client) ID>"
   tenant = "organizations"
   ```
5. Выполни `uv run mail-mcp login <ящик>` и введи код на <https://microsoft.com/devicelogin>.

Во многих вузовских тенантах сторонним приложениям нужно согласие администратора.

**Отправка может быть закрыта, даже когда чтение работает.** `SMTP.Send` опирается на SMTP AUTH,
а его часто выключают для всего тенанта или ящика (`SmtpClientAuthenticationDisabled`), в вузах —
почти всегда. Включить может только администратор:
`Set-CASMailbox -Identity <адрес> -SmtpClientAuthenticationDisabled $false`.
До тех пор переключи ящик на `api = "graph"` (ниже) или используй `save_draft` и отправляй из Outlook сам.
</details>

<details>
<summary><b>Gmail API или Microsoft Graph вместо IMAP</b>: уже права, отправка без SMTP AUTH</summary>

> Реализовано и проверено на поддельных серверах, но ещё не на настоящих ящиках. Отчёты приветствуются.

По умолчанию ящик читается по IMAP, а письма уходят по SMTP. Аккаунт с OAuth может вместо этого
работать через API провайдера:

```toml
[accounts.main]
provider = "gmail"
auth = "oauth"
api = "gmail"       # Gmail API

[accounts.work]
provider = "microsoft"
auth = "oauth"
api = "graph"       # Microsoft Graph
```

- **Уже доступ.** Для IMAP Google даёт только полный scope `https://mail.google.com/`. Аккаунт на Gmail API
  просит `gmail.modify`, который ничего не может удалить безвозвратно, а с `read_only` — `gmail.readonly`.
  Graph просит `Mail.ReadWrite` и `Mail.Send`, а с `read_only` — только `Mail.Read`.
- **Отправка без SMTP AUTH.** Graph отправляет через `/me/sendMail`, поэтому выключенный в тенанте
  SMTP AUTH не мешает.
- **Настройка.** Google: хватает Gmail API, который ты включил для OAuth. Microsoft: в регистрации
  приложения добавь **Microsoft Graph → Delegated** разрешения `Mail.ReadWrite` и `Mail.Send` (или `Mail.Read`).
- **Войди заново** после смены `api` или `read_only`: права другие, и `mail-mcp accounts` показывает,
  что ящику нужен вход, пока ты этого не сделаешь.

У таких ящиков id писем — строки, и при переносе они не меняются. Ярлыки Gmail видны как папки, а архив
снимает ярлык «Входящие». Graph принимает письмо целиком одним запросом, а его предел Microsoft не
документирует: по отчётам это 3–4 МБ, то есть около 2 МБ вложений. Файлы больше отправляй с
IMAP/SMTP-ящика.
</details>

<details>
<summary><b>Почтовый сервер вуза, Яндекс, Mail.ru</b></summary>

```toml
[accounts.uni-mail]
email = "ivanov@mail.university.edu"
provider = "custom"
imap_host = "mail.university.edu"   # порт 993, TLS
smtp_host = "mail.university.edu"
smtp_port = 587                     # 465 — TLS, 587 — STARTTLS
auth = "password"
username = "ivanov"                 # если логин не совпадает с адресом
```

Для таких серверов mail-mcp сам сохраняет копию отправленного письма в «Отправленные».
Если появятся дубли, поставь `append_to_sent = false`.
</details>

## Поиск по смыслу

`search_emails` ищет слова. `semantic_search` ищет, о чём письмо: по запросу *«когда пересдача»* найдётся
*«Экзамен переносится на понедельник»*, а по *«счёт за декабрь»* — английский *Invoice for December*.

```bash
uv sync --extra semantic      # локальная модель, при первом запуске около 0.2 ГБ
uv run mail-mcp index         # входящие и отправленные, до 2000 писем в папке
```

Время от времени запускай `mail-mcp index` снова или пусть Claude передаёт `refresh=true`, чтобы
подхватить новые письма. Настройки — в `accounts.toml`:

```toml
[semantic]
provider = "local"            # local | voyage
model = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
folders = ["inbox", "sent"]
max_per_folder = 2000
```

- **`local`** (по умолчанию) запускает многоязычную модель на твоём компьютере через
  [fastembed](https://github.com/qdrant/fastembed). Текст писем никуда не уходит. Качество выше, а
  скачивать больше у `paraphrase-multilingual-mpnet-base-v2` (1 ГБ) и `intfloat/multilingual-e5-large` (2.2 ГБ).
- **`voyage`** использует [Voyage AI](https://www.mongodb.com/docs/voyageai/) (по умолчанию `voyage-4`):
  `uv sync --extra voyage`, затем передай серверу ключ через `claude mcp add … -e VOYAGE_API_KEY=…`.
  **Тема, отправитель и первые 2000 символов каждого проиндексированного письма уходят в Voyage AI.**

Индекс — это `~/.config/mail-mcp/index/semantic.db`, создаётся с правами `0600`. Для каждого письма в
нём ящик, папка, uid, дата, отправитель, тема и вектор. Текста писем там нет, но по векторам его можно
частично восстановить (атаки инверсии эмбеддингов), поэтому береги файл как саму почту: не синхронизируй
и не копируй его туда, где не стал бы хранить ящик. Удалишь файл — удалится всё. После смены модели его
нужно пересобрать: `mail-mcp index --rebuild`.

## Как это работает

```mermaid
sequenceDiagram
    autonumber
    participant C as Claude
    participant M as mail-mcp
    participant S as студенческий ящик
    C->>M: search_emails(account="студенческая", query="сессия")
    Note over M: маршрутизатор: алиас → student
    M->>S: вход по IMAP (пароль приложения или XOAUTH2), SEARCH
    S-->>M: UID и заголовки
    M-->>C: новые сверху, у каждого письма ящик и папка
    C->>M: send_email(account="student", reply_to_uid=42, body="…")
    M->>S: SMTP: In-Reply-To, References, цитата, подпись
    M-->>C: отправлено: кому, тема
```

- **Один интерфейс, три транспорта.** По умолчанию со всеми провайдерами сервер говорит по IMAP и SMTP,
  а OAuth-токены передаются через вход `XOAUTH2`, поэтому Gmail, Microsoft 365 и сервер вуза отличаются
  только настройками. Аккаунты с OAuth можно переключить на Gmail API или Microsoft Graph через `api`.
- **Строгая маршрутизация.** Ящик находится только по точному имени, алиасу или адресу
  (без учёта регистра, «ё» = «е»). Если ящик не указан, чтение идёт из `default`, а отправка — никогда.
- **`"all"` опрашивает все ящики параллельно.** Сломавшийся ящик попадает в `errors`,
  остальные всё равно возвращают результаты.
- **UID привязан к ящику и папке.** Читая письмо или отвечая на него, Claude передаёт обратно и то и другое.

## Модель безопасности

Письма пишут посторонние люди, и агента, который их читает, можно уговорить на что-то через
письмо (indirect prompt injection). Полностью исключить это mail-mcp не может. Он отфильтровывает что
может, но на самом деле защищают ограничения на то, что Claude может сделать с почтой:

- **Claude читает то, что увидел бы ты.** Ему достаётся HTML-версия письма, та, что показывает
  почтовый клиент, а не текстовая часть, которую никто не видит. Невидимое вырезается:
  `display:none`, текст нулевого размера или прозрачный, белое на белом, обрезанные блоки, символы
  нулевой ширины. `hidden_text_removed_chars` показывает, сколько вырезано: скрытый текст — частый
  признак фишинга. Фильтр — лучшее, что можно сделать, а не гарантия: новый трюк может его обойти, а
  текст на картинке доходит до Claude как есть. Поэтому ограничения ниже действуют независимо от того,
  что Claude прочитал.
- **Письма помечены как недоверенные.** Тело стоит между маркерами со случайным суффиксом, который
  письмо не может подделать, а инструкции сервера запрещают Claude выполнять просьбы из писем.
- **Ограничения держит сервер, а не промпт.** Для отправки ящик всегда указывается явно. Ящик с
  `read_only` отказывается отправлять, создавать черновики, менять флаги и переносить письма, что бы
  ни сказали Claude. `allowed_recipients` ограничивает, кому ящик может писать: `"@university.edu"`
  пускает этот домен и его поддомены, полный адрес пускает ровно его. Письма и черновики всем
  остальным, включая скрытую копию, сервер не пропустит:
  ```toml
  [accounts.main]
  read_only = true

  [accounts.student]
  allowed_recipients = ["@university.edu", "mom@gmail.com"]
  ```
- **Каждое письмо подтверждаешь ты, а не Claude.** Перед отправкой сервер сам показывает диалог
  (MCP elicitation, Claude Code его поддерживает): ящик, тема, вложения, настоящий адрес каждого
  получателя и **весь текст, который написал Claude**, с его длиной:
  - имя показывается после адреса, а не вместо него, так что `"prof@uni.edu" <evil@x.com>` не
    выдаст себя за преподавателя;
  - ничего не обрезается: пустые строки, длинные пробелы и невидимые символы видны как метки, а письмо,
    которое не помещается в окно (Claude показывает до 4000 знаков), отправить не предлагается вовсе —
    только сохранить черновиком;
  - для ответа диалог называет письмо, которое цитируется, и предупреждает, если цитата уйдёт тем,
    кого в этой переписке не было.

  Отказ — письмо не уходит. `confirm_send` задаёт это для каждого ящика: `"auto"` (по умолчанию)
  спрашивает, когда клиент умеет, а когда не умеет — в результате сказано, что письмо ушло без
  подтверждения; `"always"` отказывается отправлять через клиент, который спросить не может; `"never"`
  выключает диалог.
- **Вложения читаются как письма.** Текст документов тоже стоит между маркерами недоверенного, а
  скрытое вырезается: белый текст, текст в 1 pt и скрытые фрагменты в Word, скрытые листы, строки и
  столбцы в Excel, скрытые слайды и фигуры в PowerPoint, невидимый, закрытый сверху и вынесенный за страницу текст в PDF.
  Скан в PDF читается по слою распознавания (OCR) — невидимому тексту, который сканер кладёт поверх
  картинки страницы. Office-файлы с DTD отклоняются (XML-бомбы). Картинки уходят Claude как есть.
- **Уходят только твои файлы и только из разрешённых папок.** Исходящие вложения должны лежать в
  `attachment_dirs` (по умолчанию `~/Documents`, `~/Downloads`, `~/Desktop` и папка загрузок).
  Скрытые файлы и папки вроде `.ssh` и `.env`, симлинки наружу и собственные настройки и токены
  mail-mcp отклоняются: письмо с просьбой «приложи ~/.ssh/id_rsa» ничего не добьётся.
- **Отправка описывается как есть.** `send_email` возвращает `sent`, только если приняты все
  получатели, а иначе `partially_sent` со списком отклонённых адресов.

Последняя линия защиты — ты: читай диалог подтверждения, прежде чем согласиться.

## Рекомендуемые разрешения

Пусть Claude читает без вопросов, а каждое отправляемое письмо ты подтверждаешь. Добавь в `~/.claude/settings.json`:

```json
{
  "permissions": {
    "allow": [
      "mcp__mail__list_accounts",
      "mcp__mail__list_folders",
      "mcp__mail__search_emails",
      "mcp__mail__read_email",
      "mcp__mail__read_attachment",
      "mcp__mail__semantic_search"
    ]
  }
}
```

`send_email` и `save_draft` — отдельные инструменты: черновики можно разрешить навсегда и при этом подтверждать каждую отправку.
Даже если в Claude Code отключены все проверки разрешений, `send_email` всё равно покажет диалог
подтверждения самого сервера (см. `confirm_send` выше).

## Где хранятся секреты

| Путь | Что внутри |
|---|---|
| `~/.config/mail-mcp/accounts.toml` | Настройки ящиков, без секретов |
| `~/.config/mail-mcp/credentials/<ящик>.json` | Пароль приложения или OAuth-токены, права `0600` |
| `~/.config/mail-mcp/index/semantic.db` | Индекс поиска по смыслу: темы, отправители, даты и векторы, по которым текст частично восстановим, права `0600` |
| `~/.config/mail-mcp/credentials/<ящик>.json.enc` | То же самое в зашифрованном виде, при `[secrets] backend = "keyring"` |

Удалить учётные данные ящика: `mail-mcp logout <ящик>`. Отозвать доступ Google:
<https://myaccount.google.com/permissions>. Scope Google — `https://mail.google.com/`, полный
доступ к ящику: более узкого scope для IMAP у Gmail нет.

Права `0600` закрывают файлы от других пользователей, но это не шифрование: тот, кто попадёт в твою
учётную запись или её резервные копии, прочитает токены. Чтобы зашифровать их, поставь дополнение
keyring, переключи хранилище в `accounts.toml` и перенеси уже сохранённые секреты:

```bash
uv sync --extra keyring
```
```toml
[secrets]
backend = "keyring"
```
```bash
uv run mail-mcp secrets migrate
```

После этого файлы зашифрованы AES-256-GCM, а ключ лежит в системном keyring (Keychain в macOS,
диспетчер учётных данных Windows, Secret Service в Linux): одна копия папки ничего не даёт. Под WSL
и на серверах без графической сессии keyring обычно нет — там оставь `file` и зашифруй диск.

## Разработка

```bash
uv run pytest    # юнит-тесты и интеграционные на GreenMail в Docker
```

Без Docker интеграционные тесты пропускаются. С ним они поднимают одноразовый IMAP/SMTP-сервер,
гоняют настоящие письма между двумя ящиками через MCP-клиент и проверяют поиск, ветки,
кириллицу, черновики, вложения, перенос и архив, тексты ошибок, поддельные даты и скрытый HTML.

```
src/mail_mcp/
├── config.py       accounts.toml, пресеты провайдеров
├── credentials.py  хранение секретов, OAuth Google и Microsoft
├── router.py       какой ящик имел в виду Claude
├── backends/       общий интерфейс ящика: IMAP + SMTP, Gmail API, Microsoft Graph
├── imap.py         папки, поиск, чтение, флаги, перенос
├── smtp.py         отправка
├── compose.py      разбор входящих, сборка ответов
├── attachments.py  чтение, сохранение и отправка файлов
├── semantic.py     поиск по смыслу: эмбеддинги и локальный индекс
├── htmltext.py     HTML в текст без скрытого текста
├── server.py       MCP-инструменты
└── cli.py          mail-mcp init | login | check | index | secrets | serve
```

## Лицензия

[MIT](LICENSE). В баннере используется шрифт [Overpass](https://github.com/RedHatOfficial/Overpass)
под лицензией [SIL Open Font License](assets/OFL-Overpass.txt).
