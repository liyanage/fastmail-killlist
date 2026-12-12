# Fastmail kill-list CLI

A Python 3.9+ command-line tool, with no third-party dependencies, for maintaining
sender and recipient kill lists in Fastmail contact groups. It uses the public
JMAP Contacts API (RFC 9610). No web-session cookies, private API or background
process are required.

**Status:** implemented and tested offline. No authenticated Fastmail account or
live delivery test was available. The CLI checks the account's advertised JMAP
Contacts capability and fails clearly if the token/server doesn't expose it.

## What it does

```sh
python3 fastmail_kill.py add sender spammer@example.com
python3 fastmail_kill.py add recipient leaked_alias@yourdomain.com
python3 fastmail_kill.py list
python3 fastmail_kill.py remove sender spammer@example.com
```

Each successful change is stored in Fastmail. Your computers can be off when
later messages arrive: Fastmail runs the filtering rule itself.

**One-time rule installation is necessary.** The CLI updates contacts, not mail
rules. It cannot check whether your rule is installed, enabled or ordered
correctly, and an “Added” result does not establish that filtering is active.
It does not move or delete existing mail. The suggested rule sends new matches
to Trash rather than permanently discarding them.

## Setup

1. In Fastmail, create a personal API token with **contacts read/write** access.
   The required capabilities are `urn:ietf:params:jmap:core` and
   `urn:ietf:params:jmap:contacts`. Mail-reading or mail-sending access is not
   needed. If your token screen does not offer contacts, or the capability is
   absent from the session, this implementation cannot operate with that token.
2. Open Terminal in this directory and run:

   ```sh
   python3 fastmail_kill.py init
   ```

   If prompted, paste the token for this run. To reuse it across runs, see
   [Authentication without repeated prompts](#authentication-without-repeated-prompts).
   Initialization creates two groups, `Killlist Senders` and `Killlist Recipients`,
   each with one empty managed contact holding the list's email fields. Re-running
   `init` is safe.
3. In Fastmail's search box, enter:

   ```text
   fromin:"Killlist Senders"
   ```

   Choose **Create rule**, set **Move to → Trash**, and enable the action to stop
   applying further rules. Place this rule before other ordinary rules that
   move, retain or forward mail. If the UI won't create a rule for an empty group,
   temporarily add a test sender you control using the CLI, then create the rule.
4. Repeat for:

   ```text
   toin:"Killlist Recipients"
   ```

5. Send controlled test messages and verify delivery into Trash on Fastmail's
   website with desktop clients closed. Check both the sender and recipient
   rules. Remove your test addresses afterward. A rule preview alone is not a
   live incoming-delivery test.

To print the instructions again without connecting:

```sh
python3 fastmail_kill.py setup
```

If your account has several address books, inspect and explicitly select one:

```sh
python3 fastmail_kill.py books
python3 fastmail_kill.py init --address-book BOOK_ID
```

The default selection prefers a writable private default address book. It will
not silently choose a shared address book. `--account-id ID` selects a contacts
account when the session's primary account is not the desired one.

## Authentication without repeated prompts

The CLI uses these token sources in order:

1. The file specified by `--token-file`, if supplied.
2. The `FASTMAIL_API_TOKEN` environment variable, if nonempty.
3. On macOS, the Keychain generic password for service `fastmail-killlist` and account `api-token`.
4. A hidden prompt in an interactive terminal. In a noninteractive run, a missing token is an error.

### macOS Keychain

Run this command to store the token or replace it after rotation. Leave `-w`
last so `security` prompts for the token and keeps it out of shell history.

```sh
/usr/bin/security add-generic-password -U -s fastmail-killlist -a api-token -w
```

The CLI reads the saved token automatically. To check access, run
`python3 fastmail_kill.py books`. If Keychain is locked or denies access,
unlock it and allow access when prompted, then retry.

### Private token file

To create a local token file without putting its contents in shell history:

```sh
python3 - <<'PY'
import getpass, os
fd = os.open('.fastmail-token', os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, 'w') as f:
    f.write(getpass.getpass('Fastmail API token: ').strip() + '\n')
PY
python3 fastmail_kill.py --token-file .fastmail-token list
```

Keep that file private and out of version control. The CLI rejects token files
with group/other permission bits. It never accepts a token as a command-line
argument, prints one, or writes one to a log. Requests use HTTPS and are limited
to `api.fastmail.com`; HTTP redirects are not followed.

Global options (`--token-file`, `--account-id`) go **before** the command.

## Commands

| Command | Effect |
|---|---|
| `init [--address-book ID]` | Creates any missing managed groups/contacts; preserves existing entries |
| `books` | Lists address-book IDs and permissions |
| `add sender ADDRESS` | Adds one exact sender address to the sender list |
| `add recipient ADDRESS` | Adds one exact address to the recipient list |
| `remove sender ADDRESS` | Removes it from the managed sender contact |
| `remove recipient ADDRESS` | Removes it from the managed recipient contact |
| `list [--json]` | Fetches both lists from Fastmail |
| `setup` | Prints rule-installation instructions offline |
| `export-sieve` | Prints a static fallback script; does not upload anything |

`add` and `remove` accept `--dry-run`, which fetches current state without writing.
Repeated adds/removes are idempotent. Addresses are case-folded, plus tags are
preserved, and international domain names are converted to IDNA. Use plain
addresses; display names, wildcards, quoted local parts and internationalized
local parts are deliberately unsupported.

## Recipient matching limitation

The dynamic `toin:` rule matches message recipient fields. It is **not a promise
to match the SMTP envelope recipient**. When an address is used only for Bcc,
forwarding or catch-all delivery, it may be absent from those fields and escape
this rule. Fastmail distinguishes `toin:` from its `deliveredto:` search.

If you need exact original-delivery matching, the export command reads the
current server-side lists and generates Sieve that matches `From` for senders,
and `To`, `Cc`, `Bcc` or Fastmail's `X-Delivered-To` for recipients:

```sh
python3 fastmail_kill.py export-sieve > killlist.sieve
```

Paste this into Fastmail's custom Sieve editor, in the first custom block before
other delivery actions; merge its `require` capabilities into the script's
top-level requirement list. Preserve all unrelated generated/custom code.
It uses the Trash special-use mailbox, with `INBOX.Trash` as fallback. Test it
with controlled deliveries, including a Bcc message and any forwarding path you
actually use.

**This is a static snapshot, not dynamic group lookup. You must export and paste
it again after EVERY add/remove.** In particular, removing an address from the
group does not remove that address from an older pasted snapshot. If you need
automatic envelope-recipient updates, this contact-group implementation does not
provide them. Fastmail does not document a public general rule-editing API.

## Contacts and spam scoring

Fastmail treats contacts as trusted senders for spam scoring. That includes
addresses in these managed contacts. Install and test the kill rules before
adding real blocked senders. Other earlier address actions or rules can affect
delivery. If you disable/delete the rules, also clear the lists using `remove`.

Each group contains **one managed contact with multiple email fields**. The tool
never adds a personal contact to a group or edits another person's record.
Removing an entry also removes its email field, so that entry isn't left behind
in an orphaned contact. If the same address exists elsewhere in your contacts,
that separate record is preserved and may still confer trusted-sender status.

Don't rename the two groups or change their membership. The tool detects that
and refuses mutations rather than silently filtering the wrong set. Stored UIDs
are deterministic per account, so no local database is required. Address updates
use JMAP state guards and retry conflicts; concurrent CLI changes won't blindly
overwrite one another. The server may impose contact-size or quota limits; such
errors are reported rather than bypassed.

## Tests

```sh
python3 -m unittest -v
```

These tests run entirely offline against fake JMAP responses and a stateful
server fixture. They cover authentication routing, capability discovery,
concurrent edits, partial initialization, repeat operations, sender/recipient
separation, dry runs, address validation, preservation of personal contacts and
the Sieve export. They do not establish Fastmail account compatibility or live
rule execution.

## References

- [Fastmail public API and authentication](https://www.fastmail.com/dev/)
- [JMAP Contacts data model](https://www.rfc-editor.org/rfc/rfc9610.html)
- [JSContact groups and email fields](https://www.rfc-editor.org/rfc/rfc9553.html)
- [Fastmail group searches and creating rules](https://www.fastmail.help/hc/en-us/articles/360060591213-Searching-your-mail)
- [Fastmail's group-based blocking example](https://www.fastmail.com/blog/cleaning-up-your-inbox/)
- [Contacts and spam scoring](https://www.fastmail.help/hc/en-us/articles/1500000278142-Improving-spam-protection)
- [Original delivery address headers](https://www.fastmail.help/hc/en-us/articles/1500000278262-The-email-delivery-process)
- [Custom Sieve setup](https://www.fastmail.help/hc/en-us/articles/1500000280481-Using-Sieve-scripts-in-Fastmail)
