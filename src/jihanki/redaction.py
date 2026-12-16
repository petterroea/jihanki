"""Per-job literal masking for Docker output and failure reports."""

import codecs
import re


class Redactor:
    def __init__(self, values):
        # Docker's TTY translates LF to CRLF. Mask individual lines too so
        # multiline file credentials stay private even with a log prefix.
        lines = {
            line
            for value in values
            if value is not None
            for line in re.split(r"[\r\n]", str(value))
            if line
        }
        self.pattern = (
            re.compile("|".join(map(re.escape, sorted(lines, key=len, reverse=True))))
            if lines
            else None
        )

    def __call__(self, text: str) -> str:
        return self.pattern.sub("[REDACTED]", text) if self.pattern else text


def masked_lines(stream, redact):
    """Only emit complete lines, since bytes and secrets can span Docker chunks."""
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    pending = ""
    for chunk in stream:
        lines = (pending + decoder.decode(chunk)).split("\n")
        pending = lines.pop()
        for line in lines:
            yield redact(line)
    pending += decoder.decode(b"", final=True)
    if pending:
        yield redact(pending)
