import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import stream_metrics as m


class StreamMetrics(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "audit.jsonl"

    def row(self, **changed):
        data = dict(at=6000, operation="messages", complete=True, status=200, stream=True,
                    first_event_ms=1300, first_delta_ms=41000, first_delta_field="partial_json",
                    usage={"output_tokens_details": {"thinking_tokens": 3000}})
        return json.dumps({**data, **changed}).encode() + b"\n"

    def test_positive_only_and_missing_text_stays_missing(self):
        self.path.write_bytes(self.row() + self.row(first_delta_ms=None) + self.row(stream=False)
                              + self.row(at=2400) + self.row(at=6100) + self.row(operation="prepare"))
        result = m.sample(self.path, 6001)
        self.assertEqual(result["completed"], 2)
        self.assertEqual(result["first_event_ms"]["n"], 2)
        self.assertEqual(result["first_nonblank_ms"]["p95"], 41000)
        self.assertIsNone(result["first_text_ms"]["p95"])
        self.assertEqual(result["over_20s"], 1)
        self.assertEqual(result["slow_positive_thinking_tokens"]["p50"], 3000)

    def test_partial_tail_unknown_keys_and_bad_records(self):
        self.path.write_bytes(b"oops\n" + self.row(first_delta_field="private_value", first_content_ms=51000)
                              + self.row(status=426) + self.row()[:-1])
        result = m.sample(self.path, 6001)
        self.assertEqual(result["invalid"], 1)
        self.assertEqual(result["upgrade_required"], 1)
        self.assertEqual(result["first_fields"]["other"], 1)
        self.assertNotIn("private_value", json.dumps(result))
        self.assertEqual(result["first_text_ms"]["n"], 1)

    def test_bounded_tail_and_nearest_rank(self):
        self.path.write_bytes(self.row()*4)
        with patch.object(m, "MAX_BYTES", len(self.row())*2+1):
            result = m.sample(self.path, 6001)
        self.assertTrue(result["truncated"])
        self.assertEqual(result["completed"], 2)
        self.assertEqual(m.distribution([None, False, 0, *range(1, 21)])["p95"], 19)
