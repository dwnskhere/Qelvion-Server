import logging
import re
from collections import deque

_SECRETS = (
    (re.compile(r"(/a/)[\w-]{20,}"), r"\1***"),
    (re.compile(r"([?&](?:sig|t|s|p)=)[^&\s\"']+"), r"\1***"),
    (re.compile(r"\b\d{6,}:[\w-]{30,}"), "***bot-token***"),
    (re.compile(r"(\w+(?:\+srv)?://)[^@/\s]+@"), r"\1***@"),
)
BUFFER: deque = deque(maxlen=500)


def redact(text: str) -> str:
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


class _Redacting(logging.Formatter):
    def format(self, record):
        return redact(super().format(record))


class _Memory(logging.Handler):
    def emit(self, record):
        BUFFER.append(self.format(record))


_format = _Redacting("[%(asctime)s] [%(levelname)s] %(message)s")
_handlers = [logging.StreamHandler(), _Memory()]
for _h in _handlers:
    _h.setFormatter(_format)
logging.basicConfig(level=logging.INFO, handlers=_handlers)
logging.getLogger("pyrogram").setLevel(logging.ERROR)
logging.getLogger("httpx").setLevel(logging.ERROR)
LOGGER = logging.getLogger("qelvion")
