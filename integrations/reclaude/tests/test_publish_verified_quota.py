import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from management import official_quota, seat_quota
from publish_verified_quota import publish, scope


class VerifiedQuota(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = root = Path(temp.name)
        policy = dict(binding=11, sub_account=44, tier="max_5x", subscription="max")
        (root / "verified-swap.json").write_text(json.dumps(policy))
        (root / "swap-pending.json").write_text(json.dumps(dict(policy, before="a"*16)))
        self.dest = root / "quota"
        self.config = dict(policy, state_dir=str(root), runtime_command=["status"],
                           official_quota=dict(path=str(self.dest), org_id=22, account_id=33,
                                               follow_verified_swap=True))
        self.runtime = dict(account=dict(tier="max_5x", subscription="max", org="b"*16), revoked=False,
                            auth_latched=False, management_paused=False, failed_checks=[], container_running=True)
        call = patch("publish_verified_quota.command", return_value=self.runtime)
        self.call = call.start()
        self.addCleanup(call.stop)
        self.now = int(time.time()*1000)
        self.data = dict(org_id=22, binding=11, account_id=99, current_account_id=99, native_org="b"*16,
                         used_usd=35, quota_usd=100, observed_at_ms=self.now, resets_at_ms=self.now+300000)

    def test_pinned_reader_and_swapped_reader_are_isolated(self):
        self.assertEqual(scope(self.config), "b"*16)
        publish(self.config, self.data)
        self.assertEqual(seat_quota(self.config, native_org="b"*16)["remaining"], 0.65)
        self.assertIsNone(official_quota(self.config, native_org="a"*16))
        self.assertIsNone(official_quota(self.config))
        self.config["official_quota"].pop("follow_verified_swap")
        self.assertIsNone(official_quota(self.config, native_org="b"*16))
        for args, _ in self.call.call_args_list:
            self.assertEqual(args[1], "status")

    def test_failed_checks_and_stale_or_cross_account_samples_cannot_publish(self):
        for key, value in (("binding", 99), ("org_id", 12), ("current_account_id", 33),
                           ("account_id", True), ("quota_usd", 0), ("used_usd", float("nan")),
                           ("resets_at_ms", self.now), ("observed_at_ms", self.now-130000)):
            with self.assertRaises(ValueError):
                publish(self.config, dict(self.data, **{key: value}))
        for key, value in (("auth_latched", True), ("revoked", True), ("management_paused", True),
                           ("failed_checks", ["native_account_unavailable"])):
            with patch.dict(self.runtime, {key: value}), self.assertRaises(ValueError):
                publish(self.config, self.data)
        for org in ("a"*16, "c"*16):
            self.runtime["account"]["org"] = org
            with self.assertRaises(ValueError):
                publish(self.config, self.data)
        self.assertFalse(self.dest.exists())
