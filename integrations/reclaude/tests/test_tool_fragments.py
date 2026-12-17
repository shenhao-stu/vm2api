import json
import unittest

from native_bridge_session import Turn
from native_http import collect


class ToolFragments(unittest.TestCase):
    def test_streaming_and_history_share_the_same_complete_input(self):
        bridge, reply = Turn(["Patch"]), Turn([])

        def relay(event):
            converted = bridge.event(event)
            collect(reply, converted)
            return converted

        relay({"type": "message_start", "message": {"content": []}})
        for index, (kind, name, parts) in enumerate([
            ("tool_use", "mcp__caller__Patch", ['{"body":"'] + ["中🍀"] * 3000 + ['"}']),
            ("server_tool_use", "web_search", ['{"query":"a', 'b"}']),
            ("tool_use", "mcp__caller__Patch", []),
        ]):
            block = {"type": kind, "id": str(index), "name": name, "input": {}}
            relay({"type": "content_block_start", "index": index, "content_block": block})
            for part in parts:
                event = {"type": "content_block_delta", "index": index,
                         "delta": {"type": "input_json_delta", "partial_json": part}}
                self.assertEqual(relay(event), event)
            relay({"type": "content_block_stop", "index": index})
            self.assertEqual(reply.message, bridge.message)
            self.assertEqual(bridge.message["content"][index]["input"], json.loads("".join(parts) or "{}"))
            self.assertNotIn(index, bridge.inputs)
            self.assertNotIn(index, reply.inputs)

    def test_incomplete_input_still_fails_at_block_end(self):
        turn = Turn(["Patch"])
        turn.event({"type": "message_start", "message": {"content": []}})
        turn.event({"type": "content_block_start", "index": 0,
                    "content_block": {"type": "tool_use", "name": "mcp__caller__Patch", "input": {}}})
        turn.event({"type": "content_block_delta", "index": 0,
                    "delta": {"type": "input_json_delta", "partial_json": "{"}})
        with self.assertRaises(json.JSONDecodeError):
            turn.event({"type": "content_block_stop", "index": 0})
