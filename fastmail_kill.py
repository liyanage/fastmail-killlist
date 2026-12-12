#!/usr/bin/env python3
"""Manage two Fastmail contact-group kill lists using public JMAP Contacts.

Python 3.9+, standard library only. Run --help or see README.md.
This edits contacts, not filtering rules. Install the rules once in Fastmail.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid


CORE = "urn:ietf:params:jmap:core"
CONTACTS = "urn:ietf:params:jmap:contacts"
SESSION_URL = "https://api.fastmail.com/jmap/session"
GROUPS = {"sender": "Killlist Senders", "recipient": "Killlist Recipients"}
NAMESPACE = uuid.UUID("8589115d-a366-4b70-bfa1-ec979be55f62")
PROD_ID = "fastmail-killlist/1.0.2"
KEYCHAIN_SERVICE = "fastmail-killlist"
KEYCHAIN_ACCOUNT = "api-token"
PROPERTIES = ["id", "uid", "kind", "name", "members", "emails", "addressBookIds"]


class Error(Exception):
    """An actionable, credential-free error suitable for the terminal."""


class Conflict(Error):
    pass


def normalize_address(value):
    """Accept one plain address, never a display name, wildcard, or list.

    Intentionally supports ASCII dot-atom local parts and IDNA domains only.
    Case folding follows the intended Fastmail kill-list matching semantics.
    """
    value = value.strip()
    if value.count("@") != 1:
        raise Error("Supply one complete address, such as person@example.com.")
    local, domain = value.rsplit("@", 1)
    if (not re.fullmatch(r"[A-Za-z0-9!#$%&'+/=?^_`{|}~.-]+", local)
            or len(local) > 64 or local.startswith(".")
            or local.endswith(".") or ".." in local):
        raise Error("Use a plain email address; display names, wildcards and quoted local parts are unsupported.")
    try:
        domain = domain.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise Error("Invalid email domain.") from None
    labels = domain.split(".")
    if (len(labels) < 2 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", x)
                               for x in labels)):
        raise Error("Use a complete DNS domain, such as example.com.")
    address = local.lower() + "@" + domain
    if len(address) > 254:
        raise Error("Email address is too long.")
    return address


def check_url(url):
    """Allow Fastmail's advertised API hosts, including account-specific pods.

    The session is always fetched from the fixed SESSION_URL with TLS validation.
    A dot-delimited suffix prevents lookalikes such as evilapi.fastmail.com.
    Never echo the full URL: its userinfo, path or query may contain credentials.
    """
    if not isinstance(url, str) or not url or any(ord(c) < 33 or ord(c) == 127 for c in url):
        raise Error("Fastmail returned a missing or malformed API URL.")
    try:
        p = urllib.parse.urlsplit(url)
        host = p.hostname or ""
        port = p.port
    except ValueError:
        raise Error("Fastmail returned a malformed API URL.") from None
    valid_dns = bool(host) and len(host) <= 253 and all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in host.split("."))
    trusted_host = valid_dns and (host in ("api.fastmail.com", "jmap.fastmail.com")
                                 or host.endswith(".api.fastmail.com"))
    if (p.scheme != "https" or not trusted_host or port not in (None, 443)
            or p.username is not None or p.password is not None or p.fragment):
        # Only display a syntactically valid DNS name, never URL credentials.
        diagnostic_host = host if valid_dns else "(missing or invalid host)"
        raise Error("Refusing Fastmail API URL for host %s: expected HTTPS on port 443 at "
                    "api.fastmail.com, one of its subdomains, or jmap.fastmail.com, "
                    "without URL credentials or a fragment." % diagnostic_host)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class JMAP:
    def __init__(self, token, account_id=None, opener=None):
        self.token = token
        self.opener = opener or urllib.request.build_opener(NoRedirect())
        self.session = self.request(SESSION_URL)
        if CONTACTS not in self.session.get("capabilities", {}):
            raise Error("JMAP Contacts is not advertised for this token. Enable contacts read/write access; "
                        "this tool requires RFC 9610, not the old draft Contact API.")
        accounts = self.session.get("accounts", {})
        eligible = {k: v for k, v in accounts.items()
                    if CONTACTS in v.get("accountCapabilities", {})}
        chosen = account_id or self.session.get("primaryAccounts", {}).get(CONTACTS)
        if chosen is None and len(eligible) == 1:
            chosen = next(iter(eligible))
        if chosen not in eligible:
            raise Error("Choose a contacts account with --account-id. Available IDs: "
                        + ", ".join(sorted(eligible)))
        self.account_id = chosen
        self.read_only = bool(eligible[chosen].get("isReadOnly"))
        self.api_url = self.session.get("apiUrl", "")
        check_url(self.api_url)

    def request(self, url, payload=None):
        check_url(url)
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers={
            "Authorization": "Bearer " + self.token,
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": PROD_ID,
        })
        try:
            with self.opener.open(req, timeout=30) as response:
                raw = response.read(8 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                raise Error("Fastmail rejected the token (HTTP 401). Check or replace it.") from None
            if exc.code == 403:
                raise Error("Fastmail denied access (HTTP 403). Check contacts read/write permission.") from None
            raise Error("Fastmail HTTP error %s. No automatic retry was performed; "
                        "check list state before retrying a write." % exc.code) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise Error("Network request failed. A write may already have reached Fastmail; "
                        "check with 'list' and rerun the same command if needed.") from None
        if len(raw) > 8 * 1024 * 1024:
            raise Error("Unexpectedly large Fastmail response.")
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError):
            raise Error("Fastmail returned invalid JSON.") from None
        if not isinstance(result, dict):
            raise Error("Unexpected Fastmail response format.")
        return result

    def call(self, method, **arguments):
        args = {"accountId": self.account_id, **arguments}
        response = self.request(self.api_url, {
            "using": [CORE, CONTACTS], "methodCalls": [[method, args, "call"]],
        })
        replies = response.get("methodResponses", [])
        for name, body, tag in replies:
            if tag != "call":
                continue
            if name == "error":
                error_type = body.get("type", "unknown")
                if error_type == "stateMismatch":
                    raise Conflict("Contacts changed concurrently.")
                raise Error("%s failed: %s. Check token permissions and server capabilities."
                            % (method, error_type))
            if name == method:
                if body.get("accountId") != self.account_id:
                    raise Error("Unexpected account in Fastmail response.")
                return body
        raise Error("Missing %s response from Fastmail." % method)

    def set_cards(self, state, **changes):
        if self.read_only:
            raise Error("This contacts account is read-only.")
        response = self.call("ContactCard/set", ifInState=state, **changes)
        failures = []
        for key in ("notCreated", "notUpdated", "notDestroyed"):
            for item, error in (response.get(key) or {}).items():
                failures.append("%s %s: %s" % (key, item, error.get("type", "unknown")))
        if failures:
            raise Error("; ".join(failures) + ". Some operations may have succeeded. "
                        "Inspect 'list'; 'init' and repeated adds/removes are safe to rerun.")
        for operation, success in (("create", "created"), ("update", "updated")):
            if set(changes.get(operation, {})) != set(response.get(success) or {}):
                raise Error("Incomplete %s response. Inspect remote state before continuing." % success)
        return response


def record_uid(account, kind, role):
    return "urn:uuid:" + str(uuid.uuid5(NAMESPACE, account + ":" + kind + ":" + role))


class KillLists:
    """One private managed contact per group, with an email field per entry.

    Changing a single contact avoids orphan contacts and multi-object add/remove
    transactions. Neither pre-existing people nor their email fields are edited.
    """

    def __init__(self, api):
        self.api = api

    def snapshot(self, kind, required=True):
        uids = {role: record_uid(self.api.account_id, kind, role) for role in ("group", "entries")}
        query = self.api.call("ContactCard/query", filter={
            "operator": "OR", "conditions": [{"uid": uid} for uid in uids.values()],
        }, limit=3)
        ids = query.get("ids", [])
        if len(ids) > 2:
            raise Error("Unexpected duplicate managed records.")
        result = self.api.call("ContactCard/get", ids=ids, properties=PROPERTIES)
        if result.get("notFound"):
            raise Conflict("Managed records changed while reading.")
        by_uid = {card["uid"]: card for card in result["list"]}
        if len(by_uid) != len(result["list"]) or set(by_uid) - set(uids.values()):
            raise Error("Unexpected contacts returned for the managed UIDs.")
        cards = {role: by_uid.get(uid) for role, uid in uids.items()}
        group, entries = cards["group"], cards["entries"]
        if required and (group is None or entries is None):
            raise Error("%s is not initialized. Run 'init' first." % GROUPS[kind])
        if group is not None:
            if (group.get("kind") != "group"
                    or group.get("members") != {uids["entries"]: True}
                    or group.get("name", {}).get("full") != GROUPS[kind]):
                raise Error("Managed group was renamed or its membership changed. Restore its original "
                            "name and sole managed member; refusing to overwrite it.")
        if entries is not None:
            if entries.get("kind", "individual") != "individual" or entries.get("members"):
                raise Error("Managed address record has an unexpected kind or membership.")
            self.addresses(entries)  # Reject malformed external edits before any mutation.
        if not isinstance(result.get("state"), str):
            raise Error("Missing contacts state; cannot safely update.")
        return result["state"], cards

    @staticmethod
    def addresses(card):
        addresses = {}
        for key, entry in (card.get("emails") or {}).items():
            address = normalize_address(entry.get("address", ""))
            if address in addresses:
                raise Error("Duplicate email fields in a managed record; remove the duplicate in Fastmail.")
            addresses[address] = key
        return addresses

    def address_books(self):
        return self.api.call("AddressBook/get", ids=None)["list"]

    def initialize(self, book_id=None):
        books = self.address_books()
        writable = [b for b in books if b.get("myRights", {}).get("mayWrite")
                    and b.get("myRights", {}).get("mayRead")]
        if book_id:
            candidates = [b for b in writable if b["id"] == book_id]
        else:
            private = [b for b in writable if not b.get("shareWith")]
            candidates = [b for b in private if b.get("isDefault")]
            if not candidates and len(private) == 1:
                candidates = private
        if len(candidates) != 1:
            raise Error("Run 'books', then 'init --address-book ID' to choose a writable address book.")
        book_id = candidates[0]["id"]
        for kind in GROUPS:
            for attempt in range(3):
                try:
                    state, cards = self.snapshot(kind, required=False)
                    create = {}
                    for role in ("entries", "group"):
                        if cards[role] is not None:
                            continue
                        card = {"@type": "Card", "version": "1.0", "prodId": PROD_ID,
                                "uid": record_uid(self.api.account_id, kind, role),
                                "addressBookIds": {book_id: True},
                                "kind": "group" if role == "group" else "individual",
                                "name": {"full": GROUPS[kind] if role == "group"
                                         else GROUPS[kind] + " - managed addresses"}}
                        if role == "group":
                            card["members"] = {record_uid(self.api.account_id, kind, "entries"): True}
                        create[role] = card
                    if create:
                        self.api.set_cards(state, create=create)
                    self.snapshot(kind)
                    break
                except Conflict:
                    if attempt == 2:
                        raise Error("Contacts kept changing. Retry 'init'.") from None

    def change(self, kind, address, adding):
        address = normalize_address(address)
        for attempt in range(3):
            try:
                state, cards = self.snapshot(kind)
                card = cards["entries"]
                existing = self.addresses(card)
                if (address in existing) == adding:
                    return False
                emails = dict(card.get("emails") or {})
                if adding:
                    key = "e" + hashlib.sha256(address.encode("utf-8")).hexdigest()[:32]
                    if key in emails:
                        raise Error("Email field ID collision; refusing to overwrite another entry.")
                    emails[key] = {"address": address}
                else:
                    del emails[existing[address]]
                self.api.set_cards(state, update={card["id"]: {"emails": emails or None}})
                # Acknowledged server write, not merely a local queued operation.
                return True
            except Conflict:
                if attempt == 2:
                    raise Error("Contacts kept changing. Retry the command; no update was forced.") from None

    def list_all(self):
        output = {}
        for kind in GROUPS:
            _, cards = self.snapshot(kind)
            output[kind] = sorted(self.addresses(cards["entries"]))
        return output


def sieve_quote(value):
    if any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise Error("Control characters are not allowed in Sieve strings.")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def export_sieve(lists):
    """Produce a static fallback with exact original-delivery matching."""
    lines = ["# STATIC SNAPSHOT: paste again after every list change.",
             "# Merge this requirement into the script's top-level require list:",
             'require ["fileinto", "special-use"];', "",
             "# Install in the first custom Sieve block, before other delivery actions.",
             "# This snapshot does not consult contact groups at delivery time."]
    tests = []
    for kind, fields in (("sender", ["From"]),
                         ("recipient", ["To", "Cc", "Bcc", "X-Delivered-To"])):
        values = sorted({normalize_address(x) for x in lists[kind]})
        if values:
            fields_text = ", ".join(map(sieve_quote, fields))
            values_text = ", ".join(map(sieve_quote, values))
            tests.append("address :is [%s] [%s]" % (fields_text, values_text))
    if tests:
        lines += ["if anyof (", "    " + ",\n    ".join(tests), ") {",
                  '    fileinto :specialuse "\\\\Trash" "INBOX.Trash";', "    stop;", "}"]
    else:
        lines.append("# Both lists are empty; no filtering action.")
    return "\n".join(lines) + "\n"


def setup_text():
    return '''One-time Fastmail setup (the CLI cannot install or inspect filtering rules):

1. Run init to create Killlist Senders and Killlist Recipients.
2. In Fastmail search, enter fromin:"Killlist Senders". Choose Create rule.
   Set Move to -> Trash, and Stop processing / stop applying further rules.
3. Repeat with toin:"Killlist Recipients" and the same actions.
4. Put these rules before other ordinary rules that keep, move or forward mail.
5. Test with an address you control. Close your mail clients, send test mail,
   and verify the message arrives directly in Trash on Fastmail's website.

Group updates affect future deliveries only. 'add' confirms list storage;
it cannot confirm the filtering rule is installed or executing.

Recipient groups use recipient fields, NOT guaranteed original SMTP delivery
addresses. Bcc-only aliases/forwarding may be missed. 'export-sieve' includes
X-Delivered-To for exact delivery-address matching, but is a STATIC snapshot:
paste it into Fastmail again after EVERY list change.

Fastmail trusts addresses in contacts for spam scoring. These managed contacts
therefore require working kill rules. 'remove' removes the address from the
managed contact too. Do not add unrelated contacts to these groups or rename them.
'''


def keychain_token():
    """Read our generic-password item; None means unavailable or not stored.

    Capture security's output privately. Only item-not-found falls back to a
    prompt; access-denied/locked-keychain errors must not be silently ignored.
    """
    if sys.platform != "darwin":
        return None
    try:
        result = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", KEYCHAIN_ACCOUNT, "-w"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        raise Error("Could not read the Fastmail token from macOS Keychain. "
                    "Unlock your keychain and retry, or use --token-file.") from None
    if result.returncode == 44:  # errSecItemNotFound (-25300), as a shell exit status.
        return None
    if result.returncode != 0:
        raise Error("macOS Keychain access failed (security exit %s). "
                    "Unlock your keychain and allow access if prompted, then retry."
                    % result.returncode)
    return result.stdout.strip()


def read_token(token_file):
    if token_file:
        path = Path(token_file).expanduser()
        mode = path.stat().st_mode
        if not stat.S_ISREG(mode) or mode & 0o077:
            raise Error("Token file must be a regular file accessible only to you (chmod 600).")
        token = path.read_text(encoding="utf-8").strip()
    else:
        token = os.environ.get("FASTMAIL_API_TOKEN", "").strip()
        if not token:
            token = keychain_token()
            if token is None:
                if not sys.stdin.isatty():
                    raise Error("No API token found. Store it in macOS Keychain, set "
                                "FASTMAIL_API_TOKEN, or use --token-file; interactive input is unavailable.")
                token = getpass.getpass("Fastmail API token (hidden, not saved): ").strip()
    if not token or any(c.isspace() for c in token):
        raise Error("API token is empty or contains whitespace.")
    return token


def parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=PROD_ID)
    p.add_argument("--token-file", help="Override token lookup: file, env, macOS Keychain, then hidden prompt")
    p.add_argument("--account-id", help="Override the primary contacts account")
    commands = p.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init", help="Create empty managed contacts/groups; does not install mail rules")
    init.add_argument("--address-book", help="Address book ID from 'books'")
    commands.add_parser("books", help="List address books and write permissions (read-only)")
    commands.add_parser("setup", help="Print one-time rule setup instructions; no credentials needed")
    for action in ("add", "remove"):
        c = commands.add_parser(action, help=action.capitalize() + " an address in a server-side group")
        c.add_argument("kind", choices=tuple(GROUPS))
        c.add_argument("address", type=normalize_address)
        c.add_argument("--dry-run", action="store_true", help="Read current state and show intended change without writing")
    listing = commands.add_parser("list", help="Read both kill lists from Fastmail")
    listing.add_argument("--json", action="store_true", help="Machine-readable output")
    commands.add_parser("export-sieve", help="Print STATIC Sieve including delivery-address matching; does not upload")
    return p


def main(argv=None):
    try:
        args = parser().parse_args(argv)
        if args.command == "setup":
            print(setup_text())
            return 0
        api = JMAP(read_token(args.token_file), account_id=args.account_id)
        manager = KillLists(api)
        if args.command == "books":
            for book in manager.address_books():
                print("%s\t%s\twritable=%s\tdefault=%s" % (
                    book["id"], book["name"], book.get("myRights", {}).get("mayWrite", False),
                    book.get("isDefault", False)))
        elif args.command == "init":
            manager.initialize(args.address_book)
            print("Both server-side groups are ready. They do not filter mail until rules are installed.\n")
            print(setup_text())
        elif args.command in ("add", "remove"):
            adding = args.command == "add"
            if args.dry_run:
                _, cards = manager.snapshot(args.kind)
                present = args.address in manager.addresses(cards["entries"])
                print("DRY RUN: %s %s in %s; currently %s. No writes." % (
                    args.command, args.address, GROUPS[args.kind], "present" if present else "absent"))
            else:
                changed = manager.change(args.kind, args.address, adding)
                verb = ("Added" if adding else "Removed") if changed else ("Already present:" if adding else "Already absent:")
                print("%s %s %s %s." % (verb, args.address, "in" if adding else "from", GROUPS[args.kind]))
                print("Stored on Fastmail. Filtering depends on your installed rule; existing mail is unchanged.")
            if args.kind == "recipient":
                print("Recipient-group rules may miss Bcc-only / delivery-only aliases; see 'setup'.", file=sys.stderr)
        elif args.command == "list":
            lists = manager.list_all()
            if args.json:
                print(json.dumps(lists, indent=2))
            else:
                for kind, addresses in lists.items():
                    print("%s (%s):" % (GROUPS[kind], len(addresses)))
                    for address in addresses:
                        print("  " + address)
        elif args.command == "export-sieve":
            sys.stdout.write(export_sieve(manager.list_all()))
        return 0
    except (Error, OSError) as exc:
        print("Error: " + str(exc), file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        print("Cancelled.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
