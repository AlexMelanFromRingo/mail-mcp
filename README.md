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
| `read_email` | Returns the message as you would see it: HTML turned into text, hidden text removed, body marked as untrusted. Lists attachments. The message stays unread |
| `send_email` | Sends a new message or a threaded reply: with `reply_to_uid`, the recipient, `Re:` subject, quote and your signature are filled in. Says `partially_sent` if some recipients were refused |
| `save_draft` | Same as `send_email`, but puts the message into Drafts so you can send it yourself |
| `mark_emails` | Marks messages read or unread, starred or unstarred |
| `list_folders` | Lists folders and labels, with sent, drafts, spam and trash marked |

Folders have plain names, `inbox`, `sent`, `drafts`, `spam`, `trash`, `all`, `starred`,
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
Until then, use `save_draft` and send from Outlook yourself.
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

- **One transport.** Every provider is spoken to over IMAP and SMTP. OAuth tokens go in through
  the `XOAUTH2` login, so Gmail, Microsoft 365 and a university server differ only in configuration.
- **Strict routing.** A mailbox matches only by its exact name, alias or address (case-insensitive).
  With no mailbox given, reading falls back to `default`. Sending never does.
- **`"all"` fans out** to every mailbox in parallel. A mailbox that fails shows up in `errors`
  and the others still return results.
- **A UID belongs to an account and a folder.** Claude passes both back when it reads or answers a message.

## Security model

Mail is written by strangers, and an agent that reads it can be talked into things by a message
(indirect prompt injection). mail-mcp cannot rule that out, but it narrows the attack down:

- **Claude reads what you would see.** It gets the HTML version of a message, the one your mail client
  shows, rather than a plain-text part nobody looks at. Text you would not see is removed: `display:none`,
  zero-size or transparent text, white on white, clipped blocks, zero-width characters.
  `hidden_text_removed_chars` tells how much was cut; hidden text is a common sign of phishing.
- **Mail is marked as untrusted.** The body sits between markers with a random suffix that a message
  cannot forge, and the server tells Claude never to act on requests found in mail.
- **Limits are enforced by the server, not the prompt.** Sending always needs an explicit mailbox.
  A mailbox marked `read_only` refuses to send, draft or change flags, whatever Claude is told:
  ```toml
  [accounts.student]
  read_only = true
  ```
- **Delivery is reported as it happened.** `send_email` returns `sent` only when every recipient
  was accepted, and `partially_sent` with the refused addresses otherwise.

The last line of defense is you: keep `send_email` on manual approval.

## Recommended permissions

Let Claude read without asking, but confirm every message it sends. Add to `~/.claude/settings.json`:

```json
{
  "permissions": {
    "allow": [
      "mcp__mail__list_accounts",
      "mcp__mail__list_folders",
      "mcp__mail__search_emails",
      "mcp__mail__read_email"
    ]
  }
}
```

`send_email` and `save_draft` are separate tools, so you can also auto-allow drafts and still approve each send.

## Where your secrets live

| Path | Contents |
|---|---|
| `~/.config/mail-mcp/accounts.toml` | Mailbox settings, no secrets |
| `~/.config/mail-mcp/credentials/<account>.json` | App password or OAuth tokens, file mode `0600` |

Delete a mailbox's credentials with `mail-mcp logout <account>`. Revoke Google access at
<https://myaccount.google.com/permissions>. The Google scope is `https://mail.google.com/`,
full mailbox access: Gmail offers no narrower scope for IMAP.

File mode `0600` keeps other users out, but it is not encryption: anyone who gets into your account
or its backups can read the tokens. Use full-disk encryption; OS keyring support is not there yet.

## Development

```bash
uv run pytest    # unit tests, plus integration tests against GreenMail in Docker
```

Without Docker, the integration tests are skipped. With it, they start a throwaway IMAP/SMTP server,
send real messages between two mailboxes through the MCP client, and check search, threading,
Cyrillic text, drafts, error messages, forged dates and hidden HTML.

```
src/mail_mcp/
├── config.py       accounts.toml, provider presets
├── credentials.py  secret storage, Google and Microsoft OAuth
├── router.py       which mailbox Claude meant
├── imap.py         folders, search, fetch, flags
├── smtp.py         sending
├── compose.py      parsing incoming mail, building replies
├── htmltext.py     HTML to text, with hidden text removed
├── server.py       MCP tools
└── cli.py          mail-mcp init | login | check | serve
```

## License

[MIT](LICENSE). The banner uses [Overpass](https://github.com/RedHatOfficial/Overpass),
licensed under the [SIL Open Font License](assets/OFL-Overpass.txt).
