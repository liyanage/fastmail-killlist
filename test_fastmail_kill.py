"""Offline contract tests: no Fastmail account or credentials are used."""
import contextlib
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.error

import fastmail_kill as app


class FakeFastmail:
    """Small JMAP server fixture with state guards and partial-write behavior."""
    def __init__(self):
        self.account_id = "account-A"
        self.read_only = False
        self.cards = {}
        self.state = 1
        self.requests = []
        self.writes = 0
        self.before_set = None
        self.fail_create = None
        self.books = [{"id": "book-A", "name": "Personal", "isDefault": True,
                       "shareWith": None, "myRights": {"mayRead": True, "mayWrite": True}}]

    def call(self, method, **args):
        self.requests.append((method, copy.deepcopy(args)))
        if method == "AddressBook/get":
            return {"list": copy.deepcopy(self.books)}
        if method == "ContactCard/query":
            uids = {x["uid"] for x in args["filter"]["conditions"]}
            return {"ids": [k for k, v in self.cards.items() if v.get("uid") in uids]}
        if method == "ContactCard/get":
            return {"state": str(self.state), "list": [copy.deepcopy(self.cards[k]) for k in args["ids"]
                                                       if k in self.cards],
                    "notFound": [k for k in args["ids"] if k not in self.cards]}
        if method == "ContactCard/set":
            if self.before_set:
                callback, self.before_set = self.before_set, None
                callback()
            if args["ifInState"] != str(self.state):
                raise app.Conflict("stateMismatch")
            result = {"created": {}, "updated": {}, "notCreated": {}}
            for key, card in args.get("create", {}).items():
                if key == self.fail_create:
                    result["notCreated"][key] = {"type": "invalidProperties"}
                    continue
                if any(c.get("uid") == card["uid"] for c in self.cards.values()):
                    result["notCreated"][key] = {"type": "invalidProperties"}
                    continue
                # Server IDs deliberately differ from contact UIDs.
                server_id = "server-id-%d" % (len(self.cards) + 1)
                self.cards[server_id] = {"id": server_id, **copy.deepcopy(card)}
                result["created"][key] = {"id": server_id}
            for key, patch_data in args.get("update", {}).items():
                self.cards[key].update(copy.deepcopy(patch_data))
                result["updated"][key] = None
            self.state += 1
            self.writes += 1
            return result
        raise AssertionError(method)

    set_cards = app.JMAP.set_cards


class ListTests(unittest.TestCase):
    def setUp(self):
        self.server = FakeFastmail()
        self.manager = app.KillLists(self.server)
        self.manager.initialize()

    def record(self, kind, role):
        uid = app.record_uid(self.server.account_id, kind, role)
        return next(c for c in self.server.cards.values() if c["uid"] == uid)

    def test_init_is_idempotent_and_groups_reference_uids_not_server_ids(self):
        before = copy.deepcopy(self.server.cards)
        writes = self.server.writes
        self.manager.initialize()
        self.assertEqual(self.server.cards, before)
        self.assertEqual(self.server.writes, writes)
        for kind in app.GROUPS:
            self.assertEqual(self.record(kind, "group")["members"],
                             {self.record(kind, "entries")["uid"]: True})
            self.assertNotIn(self.record(kind, "entries")["id"], self.record(kind, "group")["members"])

    def test_sender_and_recipient_lists_are_independent_and_persist_between_runs(self):
        self.manager.change("sender", "Spam@EXAMPLE.com", True)
        self.manager.change("recipient", "leaked+shop@example.net", True)
        fresh = app.KillLists(self.server)
        self.assertEqual(fresh.list_all(), {"sender": ["spam@example.com"],
                                           "recipient": ["leaked+shop@example.net"]})

    def test_duplicate_add_and_absent_remove_do_not_write(self):
        self.manager.change("sender", "spam@example.com", True)
        writes = self.server.writes
        self.assertFalse(self.manager.change("sender", "SPAM@example.com", True))
        self.assertFalse(self.manager.change("sender", "absent@example.com", False))
        self.assertEqual(writes, self.server.writes)

    def test_remove_clears_managed_contact_email_not_just_group_membership(self):
        self.manager.change("sender", "spam@example.com", True)
        self.manager.change("sender", "spam@example.com", False)
        self.assertFalse(self.record("sender", "entries").get("emails"))
        self.assertEqual(self.manager.list_all()["sender"], [])
        self.assertEqual(len(self.record("sender", "group")["members"]), 1)

    def test_concurrent_writer_does_not_lose_either_address(self):
        def other_writer():
            self.record("sender", "entries")["emails"] = {"external": {"address": "other@example.org"}}
            self.server.state += 1
        self.server.before_set = other_writer
        self.manager.change("sender", "mine@example.org", True)
        self.assertEqual(self.manager.list_all()["sender"], ["mine@example.org", "other@example.org"])

    def test_other_person_contact_is_never_modified(self):
        person = {"id": "personal", "uid": "personal-uid", "name": {"full": "A Person"},
                  "emails": {"home": {"address": "spam@example.com"},
                             "work": {"address": "good@example.com"}}}
        self.server.cards["personal"] = copy.deepcopy(person)
        self.manager.change("sender", "spam@example.com", True)
        self.manager.change("sender", "spam@example.com", False)
        self.assertEqual(self.server.cards["personal"], person)

    def test_tampered_group_refuses_write(self):
        self.record("sender", "group")["members"]["some-person-uid"] = True
        writes = self.server.writes
        with self.assertRaisesRegex(app.Error, "membership changed"):
            self.manager.change("sender", "spam@example.com", True)
        self.assertEqual(self.server.writes, writes)

    def test_partial_init_can_be_resumed_without_duplicate_records(self):
        server = FakeFastmail()
        server.fail_create = "group"
        with self.assertRaisesRegex(app.Error, "Some operations may have succeeded"):
            app.KillLists(server).initialize()
        self.assertEqual(len(server.cards), 1)
        server.fail_create = None
        app.KillLists(server).initialize()
        self.assertEqual(len(server.cards), 4)
        self.assertEqual(app.KillLists(server).list_all(), {"sender": [], "recipient": []})

    def test_shared_book_is_not_silently_selected(self):
        server = FakeFastmail()
        server.books[0]["shareWith"] = {"other-person": {"mayRead": True}}
        with self.assertRaisesRegex(app.Error, "choose a writable"):
            app.KillLists(server).initialize()
        self.assertEqual(server.writes, 0)

    def test_missing_initialization_does_not_create_records_on_add(self):
        server = FakeFastmail()
        with self.assertRaisesRegex(app.Error, "not initialized"):
            app.KillLists(server).change("sender", "spam@example.com", True)
        self.assertEqual(server.writes, 0)

    def test_dry_run_never_writes(self):
        writes = self.server.writes
        with patch.object(app, "JMAP", return_value=self.server), patch.object(app, "read_token", return_value="test"):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(app.main(["add", "sender", "spam@example.com", "--dry-run"]), 0)
        self.assertEqual(self.server.writes, writes)
        self.assertEqual(self.manager.list_all()["sender"], [])

    def test_account_read_only_rejected(self):
        self.server.read_only = True
        with self.assertRaisesRegex(app.Error, "read-only"):
            self.manager.change("sender", "spam@example.com", True)

    def test_set_rejects_incomplete_success_response(self):
        api = app.JMAP.__new__(app.JMAP)
        api.read_only = False
        api.call = lambda *a, **kw: {"updated": {}}
        with self.assertRaisesRegex(app.Error, "Incomplete"):
            api.set_cards("1", update={"one": {"emails": None}})


class WireTests(unittest.TestCase):
    def session(self):
        return {"capabilities": {app.CORE: {}, app.CONTACTS: {}},
                "apiUrl": "https://api.fastmail.com/jmap/api/",
                "accounts": {"a": {"accountCapabilities": {app.CONTACTS: {}}, "isReadOnly": False}},
                "primaryAccounts": {app.CONTACTS: "a"}}

    def opener(self, replies):
        class Opener:
            def __init__(self):
                self.requests = []

            def open(inner, request, timeout):
                inner.requests.append(request)
                reply = replies.pop(0)
                if isinstance(reply, Exception):
                    raise reply
                return io.BytesIO(json.dumps(reply).encode())
        return Opener()

    def test_session_discovery_and_scoped_jmap_wire_format(self):
        opener = self.opener([self.session(), {"methodResponses": [
            ["ContactCard/get", {"accountId": "a", "list": [], "state": "1"}, "call"]]}])
        api = app.JMAP("test-token", opener=opener)
        api.call("ContactCard/get", ids=[])
        self.assertEqual(opener.requests[0].full_url, app.SESSION_URL)
        request = opener.requests[1]
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        payload = json.loads(request.data)
        self.assertEqual(payload["using"], [app.CORE, app.CONTACTS])
        self.assertEqual(payload["methodCalls"], [["ContactCard/get", {"accountId": "a", "ids": []}, "call"]])

    def test_missing_contacts_capability_fails_before_any_write(self):
        session = self.session()
        del session["capabilities"][app.CONTACTS]
        opener = self.opener([session])
        with self.assertRaisesRegex(app.Error, "RFC 9610"):
            app.JMAP("test-token", opener=opener)
        self.assertEqual(len(opener.requests), 1)

    def test_untrusted_api_url_rejected_before_token_forwarding(self):
        session = self.session()
        session["apiUrl"] = "https://other.example/jmap"
        opener = self.opener([session])
        with self.assertRaisesRegex(app.Error, "Refusing"):
            app.JMAP("test-token", opener=opener)
        self.assertEqual(len(opener.requests), 1)

    def test_http_auth_error_does_not_expose_token_or_response_body(self):
        error = urllib.error.HTTPError(app.SESSION_URL, 401, "secret-token", {}, io.BytesIO(b"private"))
        with self.assertRaises(app.Error) as caught:
            app.JMAP("secret-token", opener=self.opener([error]))
        self.assertNotIn("secret", str(caught.exception))
        self.assertIn("401", str(caught.exception))

    def test_state_mismatch_decoded_as_retryable_conflict(self):
        opener = self.opener([self.session(), {"methodResponses": [
            ["error", {"type": "stateMismatch"}, "call"]]}])
        api = app.JMAP("test-token", opener=opener)
        with self.assertRaises(app.Conflict):
            api.set_cards("old", update={"one": {"emails": None}})

    def test_redirect_handler_does_not_forward_authentication(self):
        self.assertIsNone(app.NoRedirect().redirect_request(None, None, 302, "", {}, "https://other.example"))


class InputAndExportTests(unittest.TestCase):
    def test_address_validation(self):
        self.assertEqual(app.normalize_address(" User+Shop@EXAMPLE.COM "), "user+shop@example.com")
        self.assertEqual(app.normalize_address("a@bücher.example"), "a@xn--bcher-kva.example")
        for bad in ["*@example.com", "a@example.com,b@example.com", "Name <a@example.com>",
                    "a@example.com\r\nBcc:x@example.com", "a..b@example.com", "a@localhost", "a@-bad.com"]:
            with self.subTest(bad=bad), self.assertRaises(app.Error):
                app.normalize_address(bad)

    def test_sieve_snapshot_exact_addresses_and_delivery_header(self):
        output = app.export_sieve({"sender": ["spam@example.com"], "recipient": ["leaked@example.org"]})
        self.assertIn('address :is ["From"] ["spam@example.com"]', output)
        self.assertIn('"X-Delivered-To"', output)
        self.assertIn('"leaked@example.org"', output)
        self.assertIn('fileinto :specialuse "\\\\Trash" "INBOX.Trash";', output)
        self.assertIn("STATIC SNAPSHOT", output)
        self.assertNotIn("discard;", output)

    def test_empty_snapshot_does_not_match_every_message(self):
        output = app.export_sieve({"sender": [], "recipient": []})
        self.assertNotIn("if anyof", output)
        self.assertNotIn("fileinto :", output)

    def test_setup_works_without_token_or_network(self):
        with patch.object(app, "JMAP", side_effect=AssertionError("network")):
            with contextlib.redirect_stdout(io.StringIO()) as capture:
                self.assertEqual(app.main(["setup"]), 0)
        self.assertIn('toin:"Killlist Recipients"', capture.getvalue())

    def test_insecure_token_file_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "token"
            path.write_text("secret-token")
            path.chmod(0o644)
            with self.assertRaisesRegex(app.Error, "chmod 600"):
                app.read_token(str(path))
            path.chmod(0o600)
            self.assertEqual(app.read_token(str(path)), "secret-token")


if __name__ == "__main__":
    unittest.main()
