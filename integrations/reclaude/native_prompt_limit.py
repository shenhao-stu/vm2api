"""A turn the provider refused because its input is longer than the model takes.

The provider says so in one sentence ("prompt is too long: 1154536 tokens >
1000000 maximum"). Claude Code compacts the conversation when it reads that
sentence, and takes from its two numbers how much to leave out. This relay
reported such a turn as a request that might have run ("do not resend"): one
conversation was sent again 28 times in 14 minutes and never continued
(2026-12-16). Nothing ran and nothing was counted, so the caller is given the
provider's own words.
"""

import collections
import re
import threading

CODE = "prompt_too_long"
WORDS = "prompt is too long"
# The refusal is followed in the log only by the CLI's own attempt to compact.
LOG_BYTES = 1024 * 1024
_SAID = re.compile(rb'"type":"invalid_request_error","message":"'
                   rb'(prompt is too long: [1-9][0-9]{0,8} tokens > [1-9][0-9]{0,8} maximum)"')


def prompt_refused(assistant):
    """Whether the CLI reports this turn as refused for its length, with nothing counted."""
    if not isinstance(assistant, dict) or assistant.get("type") != "assistant":
        return False
    message = assistant.get("message")
    if (assistant.get("is_api_error_message") is not True or assistant.get("error") != "invalid_request"
            or not isinstance(message, dict) or message.get("model") != "<synthetic>"):
        return False
    usage, content = message.get("usage"), message.get("content")
    if (not isinstance(usage, dict) or usage.get("input_tokens") != 0 or usage.get("output_tokens") != 0
            or not isinstance(content, list) or not content or not isinstance(content[0], dict)):
        return False
    text = content[0].get("text")
    return isinstance(text, str) and text.lower().startswith(WORDS)


def provider_words(log):
    """The provider's sentence from the CLI's own log, or the part of it every caller knows.

    The CLI's report leaves the two numbers out. Only the sentence itself is
    taken, never anything else of the log.
    """
    try:
        with open(log, "rb") as stream:
            stream.seek(max(0, stream.seek(0, 2) - LOG_BYTES))
            said = _SAID.findall(stream.read())
        return said[-1].decode() if said else WORDS
    except (OSError, TypeError, ValueError):
        return WORDS


class LongPrompts:
    """What the provider said about requests this relay sent it, for their repeats.

    A repeat is as long as the request was. It is told the same thing at once,
    and nothing is launched or dispatched for it. In memory only.
    """

    def __init__(self, limit=256):
        self.limit, self.lock, self.said = limit, threading.Lock(), collections.OrderedDict()

    def remember(self, scope, model, request, words):
        with self.lock:
            self.said[(scope, model, request)] = words
            self.said.move_to_end((scope, model, request))
            while len(self.said) > self.limit:
                self.said.popitem(last=False)

    def get(self, scope, model, request):
        with self.lock:
            return self.said.get((scope, model, request))
