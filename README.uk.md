<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/banner-dark.svg">
  <img alt="mail-mcp: лінія Claude розходиться на чотири лінії скриньок — main (Gmail), student (Google Workspace), work (Microsoft 365) і uni (IMAP / SMTP)" src="assets/banner-light.svg" width="100%">
</picture>

[English](README.md) &nbsp;|&nbsp; **Українська** &nbsp;|&nbsp; [Русский](README.ru.md)

[![tests](https://img.shields.io/github/actions/workflow/status/AlexMelanFromRingo/mail-mcp/ci.yml?branch=main&style=flat-square&label=tests&labelColor=17233F)](https://github.com/AlexMelanFromRingo/mail-mcp/actions/workflows/ci.yml)
[![python](https://img.shields.io/badge/python-3.13%2B-2D5BE3?style=flat-square&labelColor=17233F)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP_SDK-2.x-0C9B72?style=flat-square&labelColor=17233F)](https://modelcontextprotocol.io)
[![license](https://img.shields.io/badge/license-MIT-E3A008?style=flat-square&labelColor=17233F)](LICENSE)
[![mailboxes](https://img.shields.io/badge/Gmail_%7C_Workspace_%7C_M365_%7C_IMAP-9146C9?style=flat-square&labelColor=17233F&label=mailboxes)](#вхід)

Вбудований конектор Gmail у Claude бачить лише той Google-акаунт, під яким ти увійшов.
**mail-mcp** — локальний MCP-сервер, який тримає всі твої скриньки (особистий Gmail,
студентський Google Workspace, Microsoft 365, поштовий сервер університету) і дає Claude
обрати потрібну за назвою чи псевдонімом або шукати одразу в усіх.

> *«Що нового в студентській пошті за тиждень?»*\
> *«Знайди в усіх скриньках листи про сесію.»*\
> *«Відповідай викладачеві зі студентської, що прийду в четвер.»*

## Що вміє Claude

| Інструмент | Що робить |
|---|---|
| `list_accounts` | Показує скриньки, їхні псевдоніми, стан входу і скриньку за замовчуванням |
| `search_emails` | Шукає в одній скриньці або в усіх (`"all"`) паралельно, нові згори за часом отримання сервером (заголовок `Date` відправник може підробити). У Gmail розуміє його синтаксис: `from:dean has:attachment newer_than:7d` |
| `read_email` | Повертає лист таким, яким його побачив би ти: HTML у текст, прихований текст вирізано, тіло позначено як недовірене. Показує вкладення з номерами. Лист лишається непрочитаним |
| `read_attachment` | Читає вкладення: текст із PDF, Word, Excel, PowerPoint, HTML і текстових файлів без прихованого тексту або саму картинку. Вкладений лист відкривається як у `read_email` |
| `save_attachment` | Зберігає вкладення в теку завантажень (`~/Downloads/mail-mcp`) і ніколи не перезаписує файли. Попереджає про виконувані файли й замасковані імена |
| `send_email` | Надсилає новий лист або відповідь у гілку: з `reply_to_uid` адресат, тема `Re:`, цитата й підпис підставляються самі. Прикладає твої файли за абсолютним шляхом. Якщо клієнт уміє, просить підтвердити надсилання в діалозі. Якщо частину отримувачів відхилено, поверне `partially_sent` |
| `save_draft` | Те саме, що `send_email`, але кладе лист у «Чернетки», щоб ти надіслав його сам |
| `mark_emails` | Позначає листи прочитаними чи непрочитаними, ставить і знімає зірочку |
| `move_emails` | Переносить листи в іншу теку: `trash`, `spam`, `inbox` або будь-яку з `list_folders` |
| `archive_emails` | Прибирає листи з «Вхідних», не видаляючи: Gmail знімає мітку «Вхідні», інші сервери переносять їх у теку «Архів» |
| `list_folders` | Показує теки й мітки, позначаючи надіслані, чернетки, спам і кошик |
| `semantic_search` | Шукає листи за змістом в усіх скриньках, будь-якою мовою (див. [Пошук за змістом](#пошук-за-змістом)) |

Теки називаються по-людськи, `inbox`, `sent`, `drafts`, `spam`, `trash`, `archive`, `all`, `starred`
або українською («вхідні», «надіслані», «чернетки», «кошик»), а сервер знаходить справжні,
наприклад `[Gmail]/Надіслані` чи `Sent Items`.

## Швидкий старт

Потрібні [uv](https://docs.astral.sh/uv/) і Python 3.13+.

1. **Встанови**
   ```bash
   git clone https://github.com/AlexMelanFromRingo/mail-mcp.git ~/mail-mcp
   cd ~/mail-mcp && uv sync
   ```
2. **Опиши скриньки.** `uv run mail-mcp init` створить `~/.config/mail-mcp/accounts.toml`,
   впиши туди свої адреси:
   ```toml
   default = "main"

   [accounts.main]
   email = "you@gmail.com"
   provider = "gmail"          # gmail | microsoft | yandex | mailru | custom
   auth = "oauth"              # oauth | password (пароль застосунку)
   aliases = ["основна", "особиста"]

   [accounts.student]
   email = "you@student.university.edu"
   provider = "gmail"          # студентський Google Workspace — теж gmail
   auth = "password"
   aliases = ["студентська", "навчання"]
   signature = "--\nІм'я Прізвище, група КН-21"
   ```
3. **Увійди** в кожну скриньку і перевір їх. `check` входить по IMAP і SMTP і нічого не надсилає:
   ```bash
   uv run mail-mcp login main
   uv run mail-mcp login student
   uv run mail-mcp check
   ```
4. **Підключи до Claude Code**
   ```bash
   claude mcp add mail --scope user -- uv --directory ~/mail-mcp run mail-mcp serve
   ```

## Вхід

<details>
<summary><b>Пароль застосунку (Google)</b>: найшвидший спосіб</summary>

1. Увімкни двоетапну перевірку в Google-акаунті.
2. Створи пароль на <https://myaccount.google.com/apppasswords>.
3. Виконай `uv run mail-mcp login <скринька>` і встав його. Пробіли можна лишити.

Адміністратор університету може заборонити паролі застосунків у домені Workspace. Якщо
сторінка видає помилку, використовуй OAuth.
</details>

<details>
<summary><b>OAuth (Google)</b>: вхід через браузер, токени оновлюються самі</summary>

1. У <https://console.cloud.google.com/> створи проєкт і увімкни **Gmail API**.
2. **OAuth consent screen**: обери *External* і додай у **Test users** усі адреси, якими входитимеш.
3. **Credentials → Create credentials → OAuth client ID → Desktop app**. Завантаж JSON у
   `~/.config/mail-mcp/google_client_secret.json`.
4. Виконай `uv run mail-mcp login <скринька>` і увійди **саме цим** акаунтом.

Поки застосунок у статусі *Testing*, Google відкликає refresh-токени через **7 днів**.
Щоб не входити наново щотижня, натисни **Publish app** на consent screen.
Для особистого використання перевірка не потрібна: на екрані «Застосунок не перевірено»
натисни *Додатково → Перейти*.

У WSL посилання для входу друкується в терміналі. Відкрий його в браузері Windows:
редирект на `localhost` дійде до WSL.
</details>

<details>
<summary><b>OAuth (Microsoft 365 / Outlook)</b></summary>

> Реалізовано, але ще не перевірено на реальному тенанті. Звіти вітаються.

1. У <https://entra.microsoft.com/> відкрий **App registrations → New registration**.
2. В **Authentication** увімкни **Allow public client flows**.
3. **API permissions → APIs my organization uses → Office 365 Exchange Online → Delegated**:
   `IMAP.AccessAsUser.All`, `SMTP.Send`.
4. Додай клієнт до `accounts.toml`:
   ```toml
   [oauth.microsoft]
   client_id = "<Application (client) ID>"
   tenant = "organizations"
   ```
5. Виконай `uv run mail-mcp login <скринька>` і введи код на <https://microsoft.com/devicelogin>.

У багатьох університетських тенантах стороннім застосункам потрібна згода адміністратора.

**Надсилання може бути закрите, навіть коли читання працює.** `SMTP.Send` спирається на SMTP AUTH,
а його часто вимикають для всього тенанта чи скриньки (`SmtpClientAuthenticationDisabled`), в
університетах — майже завжди. Увімкнути може лише адміністратор:
`Set-CASMailbox -Identity <адреса> -SmtpClientAuthenticationDisabled $false`.
Доти перемкни скриньку на `api = "graph"` (нижче) або використовуй `save_draft` і надсилай з Outlook сам.
</details>

<details>
<summary><b>Gmail API або Microsoft Graph замість IMAP</b>: вужчі права, надсилання без SMTP AUTH</summary>

> Реалізовано й перевірено на підроблених серверах, але ще не на справжніх скриньках. Звіти вітаються.

За замовчуванням скринька читається по IMAP, а листи йдуть по SMTP. Обліковий запис з OAuth може натомість
працювати через API провайдера:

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

- **Вужчий доступ.** Для IMAP Google дає лише повний scope `https://mail.google.com/`. Обліковий запис на
  Gmail API просить `gmail.modify`, який нічого не може видалити назавжди, а з `read_only` — `gmail.readonly`.
  Graph просить `Mail.ReadWrite` і `Mail.Send`, а з `read_only` — лише `Mail.Read`.
- **Надсилання без SMTP AUTH.** Graph надсилає через `/me/sendMail`, тож вимкнений у тенанті SMTP AUTH
  не заважає.
- **Налаштування.** Google: досить Gmail API, який ти ввімкнув для OAuth. Microsoft: у реєстрації
  застосунку додай **Microsoft Graph → Delegated** дозволи `Mail.ReadWrite` і `Mail.Send` (або `Mail.Read`).
- **Увійди знову** після зміни `api` чи `read_only`: права інші, і `mail-mcp accounts` показує, що
  скриньці потрібен вхід, доки ти цього не зробиш.

У таких скриньок id листів — рядки, і під час перенесення вони не змінюються. Мітки Gmail видно як теки,
а архів знімає мітку «Вхідні». Graph приймає лист цілком одним запитом, а його межу Microsoft не
документує: за звітами це 3–4 МБ, тобто близько 2 МБ вкладень. Більші файли надсилай зі скриньки на
IMAP/SMTP.
</details>

<details>
<summary><b>Поштовий сервер університету, Ukr.net та інші</b></summary>

```toml
[accounts.uni-mail]
email = "ivanenko@mail.university.edu"
provider = "custom"
imap_host = "mail.university.edu"   # порт 993, TLS
smtp_host = "mail.university.edu"
smtp_port = 587                     # 465 — TLS, 587 — STARTTLS
auth = "password"
username = "ivanenko"               # якщо логін не збігається з адресою
```

Для таких серверів mail-mcp сам зберігає копію надісланого листа в «Надіслані».
Якщо з'являться дублікати, постав `append_to_sent = false`.
</details>

## Пошук за змістом

`search_emails` шукає слова. `semantic_search` шукає, про що лист: за запитом *«коли перескладання»*
знайдеться *«Іспит переноситься на понеділок»*, а за *«рахунок за грудень»* — англійський *Invoice for December*.

```bash
uv sync --extra semantic      # локальна модель, під час першого запуску близько 0.2 ГБ
uv run mail-mcp index         # вхідні й надіслані, до 2000 листів у теці
```

Час від часу запускай `mail-mcp index` знову або нехай Claude передає `refresh=true`, щоб підхопити
нові листи. Налаштування — в `accounts.toml`:

```toml
[semantic]
provider = "local"            # local | voyage
model = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
folders = ["inbox", "sent"]
max_per_folder = 2000
```

- **`local`** (за замовчуванням) запускає багатомовну модель на твоєму комп'ютері через
  [fastembed](https://github.com/qdrant/fastembed). Текст листів нікуди не йде. Якість вища, а
  завантажувати більше в `paraphrase-multilingual-mpnet-base-v2` (1 ГБ) та `intfloat/multilingual-e5-large` (2.2 ГБ).
- **`voyage`** використовує [Voyage AI](https://www.mongodb.com/docs/voyageai/) (за замовчуванням `voyage-4`):
  `uv sync --extra voyage`, потім передай серверу ключ через `claude mcp add … -e VOYAGE_API_KEY=…`.
  **Тема, відправник і перші 2000 символів кожного проіндексованого листа йдуть у Voyage AI.**

Індекс — це `~/.config/mail-mcp/index/semantic.db`, створюється з правами `0600`. Для кожного листа в
ньому скринька, тека, uid, дата, відправник, тема й вектор. Тексту листів там немає, але з векторів його
можна частково відновити (атаки інверсії ембедінгів), тому бережи файл як саму пошту: не синхронізуй і не
копіюй його туди, де не зберігав би скриньку. Видалиш файл — видалиться все. Після зміни моделі його треба
перебудувати: `mail-mcp index --rebuild`.

## Як це працює

```mermaid
sequenceDiagram
    autonumber
    participant C as Claude
    participant M as mail-mcp
    participant S as студентська скринька
    C->>M: search_emails(account="студентська", query="сесія")
    Note over M: маршрутизатор: псевдонім → student
    M->>S: вхід по IMAP (пароль застосунку або XOAUTH2), SEARCH
    S-->>M: UID і заголовки
    M-->>C: нові згори, у кожного листа скринька й тека
    C->>M: send_email(account="student", reply_to_uid=42, body="…")
    M->>S: SMTP: In-Reply-To, References, цитата, підпис
    M-->>C: надіслано: кому, тема
```

- **Один інтерфейс, три транспорти.** За замовчуванням з усіма провайдерами сервер працює по IMAP і SMTP,
  а OAuth-токени передаються через вхід `XOAUTH2`, тож Gmail, Microsoft 365 і сервер університету
  відрізняються лише налаштуваннями. Облікові записи з OAuth можна перемкнути на Gmail API чи Microsoft Graph через `api`.
- **Сувора маршрутизація.** Скринька знаходиться лише за точною назвою, псевдонімом чи адресою
  (без урахування регістру). Якщо скриньку не вказано, читання йде з `default`, а надсилання — ніколи.
- **`"all"` опитує всі скриньки паралельно.** Скринька, що зламалася, потрапляє в `errors`,
  решта все одно повертають результати.
- **UID прив'язаний до скриньки й теки.** Читаючи лист чи відповідаючи на нього, Claude передає назад і те, і те.

## Модель безпеки

Листи пишуть сторонні люди, і агента, який їх читає, можна вмовити на щось через лист
(indirect prompt injection). Повністю виключити це mail-mcp не може. Він відфільтровує що може, але
насправді захищають обмеження на те, що Claude може зробити з поштою:

- **Claude читає те, що побачив би ти.** Йому дістається HTML-версія листа, та, яку показує
  поштовий клієнт, а не текстова частина, яку ніхто не бачить. Невидиме вирізається: `display:none`,
  текст нульового розміру чи прозорий, біле на білому, обрізані блоки, символи нульової ширини.
  `hidden_text_removed_chars` показує, скільки вирізано: прихований текст — часта ознака фішингу.
  Фільтр — найкраще, що можна зробити, а не гарантія: новий трюк може його обійти, а текст на картинці
  доходить до Claude як є. Тому обмеження нижче діють незалежно від того, що Claude прочитав.
- **Листи позначено як недовірені.** Тіло стоїть між маркерами з випадковим суфіксом, який лист
  не може підробити, а інструкції сервера забороняють Claude виконувати прохання з листів.
- **Обмеження тримає сервер, а не промпт.** Для надсилання скринька завжди вказується явно.
  Скринька з `read_only` відмовляється надсилати, створювати чернетки, змінювати прапорці й
  переносити листи, хоч би що сказали Claude. `allowed_recipients` обмежує, кому скринька може
  писати: `"@university.edu"` пускає цей домен і його піддомени, повна адреса пускає рівно її.
  Листи й чернетки всім іншим, зокрема прихована копія, сервер не пропустить:
  ```toml
  [accounts.main]
  read_only = true

  [accounts.student]
  allowed_recipients = ["@university.edu", "mom@gmail.com"]
  ```
- **Кожен лист підтверджуєш ти, а не Claude.** Перед надсиланням сервер сам показує діалог
  (MCP elicitation, Claude Code його підтримує): скринька, тема, вкладення, справжня адреса кожного
  отримувача й **увесь текст, який написав Claude**, з його довжиною:
  - ім'я показується після адреси, а не замість неї, тож `"prof@uni.edu" <evil@x.com>` не видасть
    себе за викладача;
  - нічого не обрізається: порожні рядки, довгі пробіли й невидимі символи видно як мітки, а лист,
    який не вміщується у вікно (Claude показує до 4000 знаків), надіслати не пропонується взагалі —
    лише зберегти чернеткою;
  - для відповіді діалог називає лист, який цитується, і попереджає, якщо цитата піде тим, кого в цьому
    листуванні не було.

  Відмова — лист не йде. `confirm_send` задає це для кожної скриньки: `"auto"` (за замовчуванням)
  питає, коли клієнт уміє, а коли не вміє — в результаті сказано, що лист пішов без підтвердження;
  `"always"` відмовляється надсилати через клієнт, який не може спитати; `"never"` вимикає діалог.
- **Вкладення читаються як листи.** Текст документів теж стоїть між маркерами недовіреного, а
  приховане вирізається: білий текст, текст в 1 pt і приховані фрагменти у Word, приховані аркуші,
  рядки й стовпці в Excel, приховані слайди й фігури в PowerPoint, невидимий, закритий згори й винесений за
  сторінку текст у PDF. Скан у PDF читається за шаром розпізнавання (OCR) — невидимим текстом, який сканер кладе
  поверх картинки сторінки. Office-файли з DTD відхиляються (XML-бомби). Картинки йдуть до Claude як є.
- **Ідуть лише твої файли й лише з дозволених тек.** Вихідні вкладення мають лежати в
  `attachment_dirs` (за замовчуванням `~/Documents`, `~/Downloads`, `~/Desktop` і тека завантажень).
  Приховані файли й теки на кшталт `.ssh` і `.env`, симлінки назовні та власні налаштування й токени
  mail-mcp відхиляються: лист із проханням «приклади ~/.ssh/id_rsa» нічого не досягне.
- **Надсилання описується як є.** `send_email` повертає `sent`, лише якщо прийнято всіх
  отримувачів, а інакше `partially_sent` зі списком відхилених адрес.

Остання лінія захисту — ти: читай діалог підтвердження, перш ніж погодитися.

## Рекомендовані дозволи

Нехай Claude читає без питань, а кожен лист, який він надсилає, ти підтверджуєш. Додай у `~/.claude/settings.json`:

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

`send_email` і `save_draft` — окремі інструменти: чернетки можна дозволити назавжди й водночас підтверджувати кожне надсилання.
Навіть якщо в Claude Code вимкнено всі перевірки дозволів, `send_email` однаково покаже діалог
підтвердження самого сервера (див. `confirm_send` вище).

## Де зберігаються секрети

| Шлях | Що всередині |
|---|---|
| `~/.config/mail-mcp/accounts.toml` | Налаштування скриньок, без секретів |
| `~/.config/mail-mcp/credentials/<скринька>.json` | Пароль застосунку або OAuth-токени, права `0600` |
| `~/.config/mail-mcp/index/semantic.db` | Індекс пошуку за змістом: теми, відправники, дати й вектори, з яких текст частково відновний, права `0600` |
| `~/.config/mail-mcp/credentials/<скринька>.json.enc` | Те саме в зашифрованому вигляді, за `[secrets] backend = "keyring"` |

Видалити облікові дані скриньки: `mail-mcp logout <скринька>`. Відкликати доступ Google:
<https://myaccount.google.com/permissions>. Scope Google — `https://mail.google.com/`, повний
доступ до скриньки: вужчого scope для IMAP у Gmail немає.

Права `0600` закривають файли від інших користувачів, але це не шифрування: той, хто потрапить у
твій обліковий запис чи його резервні копії, прочитає токени. Щоб зашифрувати їх, установи доповнення
keyring, перемкни сховище в `accounts.toml` і перенеси вже збережені секрети:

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

Після цього файли зашифровано AES-256-GCM, а ключ лежить у системному keyring (Keychain у macOS,
диспетчер облікових даних Windows, Secret Service у Linux): сама копія теки нічого не дає. Під WSL
і на серверах без графічної сесії keyring зазвичай немає — там залиш `file` і зашифруй диск.

## Розробка

```bash
uv run pytest    # юніт-тести та інтеграційні на GreenMail у Docker
```

Без Docker інтеграційні тести пропускаються. З ним вони піднімають одноразовий IMAP/SMTP-сервер,
ганяють справжні листи між двома скриньками через MCP-клієнт і перевіряють пошук, гілки,
кирилицю, чернетки, вкладення, перенесення й архів, тексти помилок, підроблені дати й прихований HTML.

```
src/mail_mcp/
├── config.py       accounts.toml, пресети провайдерів
├── credentials.py  зберігання секретів, OAuth Google і Microsoft
├── router.py       яку скриньку мав на увазі Claude
├── backends/       спільний інтерфейс скриньки: IMAP + SMTP, Gmail API, Microsoft Graph
├── imap.py         теки, пошук, читання, прапорці, перенесення
├── smtp.py         надсилання
├── compose.py      розбір вхідних, збирання відповідей
├── attachments.py  читання, збереження й надсилання файлів
├── semantic.py     пошук за змістом: ембедінги й локальний індекс
├── htmltext.py     HTML у текст без прихованого тексту
├── server.py       MCP-інструменти
└── cli.py          mail-mcp init | login | check | index | secrets | serve
```

## Ліцензія

[MIT](LICENSE). У банері використано шрифт [Overpass](https://github.com/RedHatOfficial/Overpass)
за ліцензією [SIL Open Font License](assets/OFL-Overpass.txt).
