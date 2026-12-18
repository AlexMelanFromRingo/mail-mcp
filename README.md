<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/banner-dark.svg">
  <img alt="mail-mcp: the Claude line splits into four mailbox lines — main (Gmail), student (Google Workspace), work (Microsoft 365) and uni (IMAP / SMTP)" src="assets/banner-light.svg" width="100%">
</picture>

**English** &nbsp;|&nbsp; [Українська](README.uk.md) &nbsp;|&nbsp; [Русский](README.ru.md)

[![tests](https://img.shields.io/github/actions/workflow/status/AlexMelanFromRingo/mail-mcp/ci.yml?branch=main&style=flat-square&label=tests&labelColor=17233F)](https://github.com/AlexMelanFromRingo/mail-mcp/actions/workflows/ci.yml)
[![python](https://img.shields.io/badge/python-3.13%2B-2D5BE3?style=flat-square&labelColor=17233F)](pyproject.toml)
[![MCP](https://img.shields.io/badge/MCP_SDK-2.x-0C9B72?style=flat-square&labelColor=17233F)](https://modelcontextprotocol.io)
[![license](https://img.shields.io/badge/license-MIT-E3A008?style=flat-square&labelColor=17233F)](LICENSE)
[![mailboxes](https://img.shields.io/badge/Gmail_%7C_Workspace_%7C_M365_%7C_IMAP-9146C9?style=flat-square&labelColor=17233F&label=mailboxes)](#sign-in)

Claude's built-in Gmail connector only sees the Google account you signed in with.
**mail-mcp** is a local MCP server that holds all of your mailboxes (personal Gmail,
a student Google Workspace account, Microsoft 365, your university's own mail server)
and lets Claude pick one by name or alias, or search every one of them at once.

> *"What's new in my student mail this week?"*\
> *"Find the emails about the exam in all my mailboxes."*\
> *"Reply to the professor from my student address that I'll come on Thursday."*

## What Claude can do

| Tool | What it does |
|---|---|
| `list_accounts` | Shows your mailboxes, their aliases, sign-in status and the default one |
| `search_emails` | Searches one mailbox or `"all"` of them in parallel, newest first by the time the server received them (a sender can forge the `Date` header). Gmail accounts accept Gmail syntax: `from:dean has:attachment newer_than:7d` |
| `read_email` | Returns the message as you would see it: HTML turned into text, hidden text removed, body marked as untrusted. Lists attachments by index. The message stays unread |
| `read_attachment` | Reads an attachment: text from PDF, Word, Excel, PowerPoint, HTML and plain-text files with hidden text removed, or the image itself. An attached e-mail opens like `read_email` |
| `save_attachment` | Saves an attachment to your download folder (`~/Downloads/mail-mcp`) and never overwrites a file. Flags executables and disguised names |
| `send_email` | Sends a new message or a threaded reply: with `reply_to_uid`, the recipient, `Re:` subject, quote and your signature are filled in. Attaches your files by absolute path. Asks you to confirm in a dialog when the client supports it. Says `partially_sent` if some recipients were refused |
| `save_draft` | Same as `send_email`, but puts the message into Drafts so you can send it yourself |
| `mark_emails` | Marks messages read or unread, starred or unstarred |
| `move_emails` | Moves messages to another folder: `trash`, `spam`, `inbox` or any folder from `list_folders` |
| `archive_emails` | Takes messages out of the inbox without deleting them: Gmail drops the Inbox label, other servers move them to the Archive folder |
| `list_folders` | Lists folders and labels, with sent, drafts, spam and trash marked |
| `semantic_search` | Finds messages by meaning across mailboxes, in any language (see [Search by meaning](#search-by-meaning)) |

Folders have plain names, `inbox`, `sent`, `drafts`, `spam`, `trash`, `archive`, `all`, `starred`,
which the server maps to the provider's real ones, like `[Gmail]/Sent Mail` or `Sent Items`,
in any interface language.

## Quick start

You need [uv](https://docs.astral.sh/uv/) and Python 3.13+.

1. **Install**
   ```bash
   git clone https://github.com/AlexMelanFromRingo/mail-mcp.git ~/mail-mcp
   cd ~/mail-mcp && uv sync
   ```
2. **Describe your mailboxes.** `uv run mail-mcp init` creates
   `~/.config/mail-mcp/accounts.toml`; replace the example addresses with yours:
   ```toml
   default = "main"

   [accounts.main]
   email = "you@gmail.com"
   provider = "gmail"          # gmail | microsoft | yandex | mailru | custom
   auth = "oauth"              # oauth | password (app password)
   aliases = ["personal"]

   [accounts.student]
   email = "you@student.university.edu"
   provider = "gmail"          # a Google Workspace school account is "gmail" too
   auth = "password"
   aliases = ["student", "uni"]
   signature = "--\nYour Name, group CS-21"
   ```
3. **Sign in** to each mailbox, then check them. `check` logs in over IMAP and SMTP and sends nothing:
   ```bash
   uv run mail-mcp login main
   uv run mail-mcp login student
   uv run mail-mcp check
   ```
4. **Connect it to Claude Code**
   ```bash
   claude mcp add mail --scope user -- uv --directory ~/mail-mcp run mail-mcp serve
   ```

## Sign in

<details>
<summary><b>App password (Google)</b>: the fastest way</summary>

1. Turn on 2-Step Verification for the Google account.
2. Create a password at <https://myaccount.google.com/apppasswords>.
3. Run `uv run mail-mcp login <account>` and paste it. Spaces are fine.

A university administrator can disable app passwords for a Workspace domain. If the page refuses, use OAuth.
</details>

<details>
<summary><b>OAuth (Google)</b>: sign in through the browser, tokens refresh themselves</summary>

1. In <https://console.cloud.google.com/>, create a project and enable the **Gmail API**.
2. **OAuth consent screen**: choose *External* and add every address you will sign in with as a **test user**.
3. **Credentials → Create credentials → OAuth client ID → Desktop app**. Download the JSON to
   `~/.config/mail-mcp/google_client_secret.json`.
4. Run `uv run mail-mcp login <account>` and sign in as **that** account.

While the app is in *Testing*, Google revokes refresh tokens after **7 days**. Press
**Publish app** on the consent screen to avoid weekly sign-ins. Personal use needs no
verification: click *Advanced → Go to …* on the "unverified app" screen.

On WSL the sign-in link is printed in the terminal. Open it in your Windows browser:
the redirect to `localhost` reaches WSL.
</details>

<details>
<summary><b>OAuth (Microsoft 365 / Outlook)</b></summary>

> Implemented but not yet tested against a real tenant. Reports are welcome.

1. In <https://entra.microsoft.com/>, go to **App registrations → New registration**.
2. Under **Authentication**, set **Allow public client flows** to *Yes*.
3. **API permissions → APIs my organization uses → Office 365 Exchange Online → Delegated**:
   `IMAP.AccessAsUser.All`, `SMTP.Send`.
4. Add the client to `accounts.toml`:
   ```toml
   [oauth.microsoft]
   client_id = "<Application (client) ID>"
   tenant = "organizations"
   ```
5. Run `uv run mail-mcp login <account>` and enter the code at <https://microsoft.com/devicelogin>.

Many university tenants require admin consent for third-party apps.

**Sending can be blocked even when reading works.** `SMTP.Send` relies on SMTP AUTH, which is often
disabled for the whole tenant or the mailbox (`SmtpClientAuthenticationDisabled`), at universities
almost always. Only an administrator can turn it on:
`Set-CASMailbox -Identity <address> -SmtpClientAuthenticationDisabled $false`.
Until then, switch the account to `api = "graph"` (below) or use `save_draft` and send from Outlook yourself.
</details>

<details>
<summary><b>Gmail API or Microsoft Graph instead of IMAP</b>: narrower permissions, sending without SMTP AUTH</summary>

> Implemented and tested against fake servers, not yet against real accounts. Reports are welcome.

By default a mailbox is read over IMAP and written over SMTP. An OAuth account can use the provider's own API instead:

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

- **Narrower access.** For IMAP, Google only offers the full `https://mail.google.com/` scope. A Gmail API
  account asks for `gmail.modify`, which cannot delete anything permanently, and a `read_only` one for
  `gmail.readonly`. Graph asks for `Mail.ReadWrite` and `Mail.Send`, or only `Mail.Read` when `read_only`.
- **Sending without SMTP AUTH.** Graph sends through `/me/sendMail`, so a tenant that disabled SMTP AUTH
  is no obstacle.
- **Setup.** Google: the Gmail API you enabled for OAuth is enough. Microsoft: in the app registration add
  **Microsoft Graph → Delegated** permissions `Mail.ReadWrite` and `Mail.Send` (or `Mail.Read`).
- **Sign in again** after changing `api` or `read_only`: the permissions differ, and `mail-mcp accounts`
  marks the mailbox as needing a login until you do.

On these accounts message ids are strings and survive moves. Gmail labels appear as folders, and archiving
removes the Inbox label. Graph takes a whole message in one request, and Microsoft does not document how
large it may be: reports put it at 3–4 MB, which is about 2 MB of attachments. Send larger files from an
IMAP/SMTP account.
</details>

<details>
<summary><b>University mail server, Yandex, Mail.ru</b></summary>

```toml
[accounts.uni-mail]
email = "ivanov@mail.university.edu"
provider = "custom"
imap_host = "mail.university.edu"   # port 993, TLS
smtp_host = "mail.university.edu"
smtp_port = 587                     # 465 means TLS, 587 means STARTTLS
auth = "password"
username = "ivanov"                 # when the login differs from the address
```

For these servers mail-mcp saves a copy of each sent message to Sent itself. If you see
duplicates, set `append_to_sent = false`.
</details>

## Search by meaning

`search_emails` finds words. `semantic_search` finds what a message is about: *"when is the exam retake"*
finds *"Пересдача назначена на понедельник"*, and *"December invoice"* finds a Russian «счёт за декабрь».

```bash
uv sync --extra semantic      # local model, about 0.2 GB on first run
uv run mail-mcp index         # inbox and sent, up to 2000 messages per folder
```

Run `mail-mcp index` again now and then, or let Claude pass `refresh=true` to pick up new mail.
The settings live in `accounts.toml`:

```toml
[semantic]
provider = "local"            # local | voyage
model = "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2"
folders = ["inbox", "sent"]
max_per_folder = 2000
```

- **`local`** (the default) runs a multilingual model on your machine through
  [fastembed](https://github.com/qdrant/fastembed). Mail text never leaves the computer.
  For better quality at a larger download, try `paraphrase-multilingual-mpnet-base-v2` (1 GB) or
  `intfloat/multilingual-e5-large` (2.2 GB).
- **`voyage`** uses [Voyage AI](https://www.mongodb.com/docs/voyageai/) (`voyage-4` by default):
  `uv sync --extra voyage`, then give the server a key with
  `claude mcp add … -e VOYAGE_API_KEY=…`. **The subject, sender and first 2000 characters of every
  indexed message are sent to Voyage AI.**

The index is `~/.config/mail-mcp/index/semantic.db`, created with mode `0600`. For each message it keeps
the mailbox, folder, uid, date, sender, subject and vector. There is no message text in it, yet the text
can be partly recovered from the vectors (embedding inversion), so treat the file like the mail itself:
don't sync it or back it up anywhere you would not keep your mailbox. Deleting it removes everything.
After changing the model, rebuild it: `mail-mcp index --rebuild`.

## How it works

```mermaid
sequenceDiagram
    autonumber
    participant C as Claude
    participant M as mail-mcp
    participant S as student mailbox
    C->>M: search_emails(account="uni", query="exam")
    Note over M: router: alias "uni" → student
    M->>S: IMAP login (app password or XOAUTH2), SEARCH
    S-->>M: UIDs and headers
    M-->>C: newest first, each tagged with account and folder
    C->>M: send_email(account="student", reply_to_uid=42, body="…")
    M->>S: SMTP: In-Reply-To, References, quote, signature
    M-->>C: sent: to, subject
```

- **One interface, three transports.** By default every provider is spoken to over IMAP and SMTP, with
  OAuth tokens going in through the `XOAUTH2` login, so Gmail, Microsoft 365 and a university server differ
  only in configuration. OAuth accounts can switch to the Gmail API or Microsoft Graph with `api`.
- **Strict routing.** A mailbox matches only by its exact name, alias or address (case-insensitive).
  With no mailbox given, reading falls back to `default`. Sending never does.
- **`"all"` fans out** to every mailbox in parallel. A mailbox that fails shows up in `errors`
  and the others still return results.
- **A UID belongs to an account and a folder.** Claude passes both back when it reads or answers a message.

## Security model

Mail is written by strangers, and an agent that reads it can be talked into things by a message
(indirect prompt injection). mail-mcp cannot rule that out. It filters what it can, but what actually
protects you are the limits on what Claude can do with your mail:

- **Claude reads what you would see.** It gets the HTML version of a message, the one your mail client
  shows, rather than a plain-text part nobody looks at. Text you would not see is removed: `display:none`,
  zero-size or transparent text, white on white, clipped blocks, zero-width characters.
  `hidden_text_removed_chars` tells how much was cut; hidden text is a common sign of phishing.
  The filter is a best effort, not a guarantee: a new trick can get past it, and text in a picture
  reaches Claude as it is. That is why the limits below are enforced no matter what Claude has read.
- **Mail is marked as untrusted.** The body sits between markers with a random suffix that a message
  cannot forge, and the server tells Claude never to act on requests found in mail.
- **Limits are enforced by the server, not the prompt.** Sending always needs an explicit mailbox.
  A mailbox marked `read_only` refuses to send, draft, change flags or move messages, whatever Claude
  is told. `allowed_recipients` limits who a mailbox may write to: `"@university.edu"` allows that domain
  and its subdomains, a full address allows exactly that address. Messages and drafts to anyone else,
  Bcc included, are refused:
  ```toml
  [accounts.main]
  read_only = true

  [accounts.student]
  allowed_recipients = ["@university.edu", "mom@gmail.com"]
  ```
- **You confirm each message, not Claude.** Before a message leaves, the server itself shows you a dialog
  (MCP elicitation, which Claude Code supports) with the mailbox, the subject, the attachments, the real
  address of every recipient and **the whole text Claude wrote**, with its length:
  - a display name is shown after the address, not instead of it, so `"prof@uni.edu" <evil@x.com>`
    cannot pass for your professor;
  - nothing is cut off: blank lines, long runs of spaces and invisible characters show up as markers,
    and a message whose dialog would not fit (Claude shows up to 4,000 characters of it) is not offered
    for sending at all, only as a draft;
  - for a reply, the dialog names the message being quoted and warns when the quote would go to people
    who were not in that conversation.

  Declining means nothing is sent. `confirm_send` sets this per mailbox: `"auto"`, the default, asks
  whenever the client can, and when it cannot, the result says the message went out unconfirmed;
  `"always"` refuses to send through a client that cannot ask; `"never"` turns the dialog off.
- **Attachments are read like mail.** Text taken from documents sits between the same untrusted markers,
  and hidden text is removed: white, 1-pt and hidden runs in Word, hidden sheets, rows and columns in Excel,
  hidden slides and shapes in PowerPoint, invisible, covered and off-page text in PDF. A scanned PDF is read
  through its OCR layer, the invisible text a scanner puts over the page image. Office files with a DTD
  are refused (XML bombs). Pictures go to Claude as they are.
- **Only your files leave, and only from allowed folders.** Outgoing attachments must sit in
  `attachment_dirs` (by default `~/Documents`, `~/Downloads`, `~/Desktop` and the download folder).
  Hidden files and folders such as `.ssh` or `.env`, symlinks that lead outside, and mail-mcp's own
  settings and tokens are refused, so a message asking to "attach ~/.ssh/id_rsa" gets nowhere.
- **Delivery is reported as it happened.** `send_email` returns `sent` only when every recipient
  was accepted, and `partially_sent` with the refused addresses otherwise.

The last line of defense is you: read the confirmation dialog before you accept it.

## Recommended permissions

Let Claude read without asking, but confirm every message it sends. Add to `~/.claude/settings.json`:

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

`send_email` and `save_draft` are separate tools, so you can also auto-allow drafts and still approve each send.
Even with every permission bypassed, `send_email` still shows the server's own confirmation dialog
(see `confirm_send` above).

## Where your secrets live

| Path | Contents |
|---|---|
| `~/.config/mail-mcp/accounts.toml` | Mailbox settings, no secrets |
| `~/.config/mail-mcp/credentials/<account>.json` | App password or OAuth tokens, file mode `0600` |
| `~/.config/mail-mcp/index/semantic.db` | Semantic search index: subjects, senders, dates and vectors that text can partly be recovered from, mode `0600` |
| `~/.config/mail-mcp/credentials/<account>.json.enc` | The same, encrypted, with `[secrets] backend = "keyring"` |

Delete a mailbox's credentials with `mail-mcp logout <account>`. Revoke Google access at
<https://myaccount.google.com/permissions>. The Google scope is `https://mail.google.com/`,
full mailbox access: Gmail offers no narrower scope for IMAP.

File mode `0600` keeps other users out, but it is not encryption: anyone who gets into your account
or its backups can read the tokens. To encrypt them, install the keyring extra, switch the backend
in `accounts.toml` and move the existing secrets over:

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

The files are then encrypted with AES-256-GCM, and the key lives in the OS keyring (macOS Keychain,
Windows Credential Manager, Secret Service on Linux), so a copy of the folder alone is useless.
WSL and headless servers usually have no keyring: keep `file` there and encrypt the disk.

## Development

```bash
uv run pytest    # unit tests, plus integration tests against GreenMail in Docker
```

Without Docker, the integration tests are skipped. With it, they start a throwaway IMAP/SMTP server,
send real messages between two mailboxes through the MCP client, and check search, threading,
Cyrillic text, drafts, attachments, moving and archiving, error messages, forged dates and hidden HTML.

```
src/mail_mcp/
├── config.py       accounts.toml, provider presets
├── credentials.py  secret storage, Google and Microsoft OAuth
├── router.py       which mailbox Claude meant
├── backends/       one mailbox interface: IMAP + SMTP, Gmail API, Microsoft Graph
├── imap.py         folders, search, fetch, flags, move
├── smtp.py         sending
├── compose.py      parsing incoming mail, building replies
├── attachments.py  reading, saving and attaching files
├── semantic.py     search by meaning: embeddings and the local index
├── htmltext.py     HTML to text, with hidden text removed
├── server.py       MCP tools
└── cli.py          mail-mcp init | login | check | index | secrets | serve
```

## License

[MIT](LICENSE). The banner uses [Overpass](https://github.com/RedHatOfficial/Overpass),
licensed under the [SIL Open Font License](assets/OFL-Overpass.txt).
