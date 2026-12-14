import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from native_bridge_session import confirmed_personal_max, Session, ContractError


class TestPersonalMax(unittest.TestCase):
    def test_verified_binding(self):
        with tempfile.TemporaryDirectory() as d:
            r = Path(d)
            p = r / "accounts/17/config"
            p.mkdir(parents=True)
            current = r / "current"
            current.write_text("17")
            cred = p / ".credentials.json"
            good = {
                "subscriptionType": "max",
                "scopes": ["user:inference", "user:profile"],
            }
            cred.write_text(json.dumps({"claudeAiOauth": good}))
            init = {
                "subtype": "success",
                "response": {
                    "account": {
                        "apiProvider": "firstParty",
                        "subscriptionType": "Claude Max",
                    }
                },
            }
            self.assertTrue(confirmed_personal_max(p, init))
            for item in ("policy-limits.json", "remote-settings.json"):
                (p / item).touch()
                self.assertFalse(confirmed_personal_max(p, init))
                (p / item).unlink()
            # A file the CLI recorded for the organization logged in now is this account's policy.
            ours, theirs = "0B5A1C7E-0000-4000-8000-00000000000A", "1c6b2d8f-0000-4000-8000-00000000000b"
            (p / ".claude.json").write_text(json.dumps({"oauthAccount": {"organizationUuid": ours}}))
            for item in ("policy-limits.json", "remote-settings.json"):
                (p / item).write_text("{}")
                record = p / (item + ".signature-iat.json")
                record.write_text(json.dumps({"typ": "policy-limits", "aud": ours.lower(), "iat": 1}))
                self.assertFalse(confirmed_personal_max(p, init))
                # One recorded for another organization is what the account before this one left.
                record.write_text(json.dumps({"typ": "policy-limits", "aud": theirs, "iat": 1}))
                self.assertTrue(confirmed_personal_max(p, init))
                for unreadable in ("", "{", "[]", json.dumps({"aud": None}), json.dumps({"aud": ""}),
                                   json.dumps({"aud": 7}), json.dumps({"typ": "policy-limits"})):
                    record.write_text(unreadable)
                    self.assertFalse(confirmed_personal_max(p, init), unreadable)
                record.write_text(json.dumps({"aud": theirs}))
                self.assertTrue(confirmed_personal_max(p, init))
                (p / item).unlink()
                record.unlink()
            # Both files have to be someone else's, and the current organization has to be known.
            for item, owner in (("policy-limits.json", theirs), ("remote-settings.json", ours)):
                (p / item).write_text("{}")
                (p / (item + ".signature-iat.json")).write_text(json.dumps({"aud": owner}))
            self.assertFalse(confirmed_personal_max(p, init))
            (p / "remote-settings.json.signature-iat.json").write_text(json.dumps({"aud": theirs}))
            self.assertTrue(confirmed_personal_max(p, init))
            for unknown in ("{", json.dumps({}), json.dumps({"oauthAccount": {"organizationUuid": ""}})):
                (p / ".claude.json").write_text(unknown)
                self.assertFalse(confirmed_personal_max(p, init), unknown)
            (p / ".claude.json").unlink()
            self.assertFalse(confirmed_personal_max(p, init))
            for item in ("policy-limits.json", "remote-settings.json"):
                (p / item).unlink()
                (p / (item + ".signature-iat.json")).unlink()
            self.assertTrue(confirmed_personal_max(p, init))
            for account in [
                {},
                {"apiProvider": "firstParty", "subscriptionType": "Claude Team"},
                {"apiProvider": "bedrock", "subscriptionType": "Claude Max"},
            ]:
                self.assertFalse(
                    confirmed_personal_max(
                        p, {"subtype": "success", "response": {"account": account}}
                    )
                )
            current.write_text("18")
            self.assertFalse(confirmed_personal_max(p, init))
            current.write_text("17")
            for field, value in [
                ("subscriptionType", "team"),
                ("subscriptionType", None),
                ("scopes", []),
            ]:
                cred.write_text(
                    json.dumps({"claudeAiOauth": dict(good, **{field: value})})
                )
                self.assertFalse(confirmed_personal_max(p, init))
            cred.unlink()
            self.assertFalse(confirmed_personal_max(p, init))
            actor = Mock()
            actor.process.poll.return_value = None
            actor.failed = False
            actor.personal_max_confirmed = True
            actor.personal_max_profile = p
            actor.initialize_response = init
            with self.assertRaisesRegex(ContractError, "scope_changed"):
                Session.prepare(actor)


if __name__ == "__main__":
    unittest.main()
