"""EventSource framing adapted from httpx-sse 0.4.3, httpx_sse/_decoders.py.

Source: https://pypi.org/project/httpx-sse/0.4.3/#files
httpx-sse derives its line decoder from HTTPX (https://github.com/encode/httpx).
This adaptation operates on bytes, strips the initial BOM, emits CR-terminated
lines immediately, and leaves reconnection policy and UTF-8 validation to the
model transport. An event still awaiting its blank line at EOF is discarded.
"""

# MIT License
#
# Copyright (c) 2022 Florimond Manca
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

# HTTPX license (BSD-3-Clause)
# Copyright © 2019, Encode OSS Ltd (https://www.encode.io/).
# All rights reserved.
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# * Redistributions of source code must retain the above copyright notice, this
#   list of conditions and the following disclaimer.
# * Redistributions in binary form must reproduce the above copyright notice,
#   this list of conditions and the following disclaimer in the documentation
#   and/or other materials provided with the distribution.
# * Neither the name of the copyright holder nor the names of its contributors
#   may be used to endorse or promote products derived from this software without
#   specific prior written permission.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
# ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE
# LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR
# CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF
# SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS
# INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN
# CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE)
# ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE
# POSSIBILITY OF SUCH DAMAGE.

from codecs import BOM_UTF8


def _splitlines_sse(data: bytes) -> list[bytes]:
    """Split on CRLF, CR, or LF only."""
    if not data:
        return []
    if b"\r" not in data:
        lines = data.split(b"\n")
    else:
        normalized = data.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        lines = normalized.split(b"\n")
    if data[-1] in b"\r\n":
        lines.pop()
    return lines


class _SSELineDecoder:
    def __init__(self):
        self.buffer: list[bytes] = []
        self.trailing_cr = False

    def decode(self, data: bytes) -> list[bytes]:
        if not data:
            return []
        if self.trailing_cr:
            # A CR already ended the line. An immediately following LF belongs to it.
            data = data.removeprefix(b"\n")
        self.trailing_cr = data.endswith(b"\r")
        if not data:
            return []

        trailing_newline = data[-1] in b"\r\n"
        lines = _splitlines_sse(data)
        if len(lines) == 1 and not trailing_newline:
            self.buffer.append(lines[0])
            return []
        if self.buffer:
            lines[0] = b"".join(self.buffer) + lines[0]
            self.buffer.clear()
        if not trailing_newline:
            self.buffer = [lines.pop()]
        return lines


class _SSEDecoder:
    def __init__(self):
        self._event = b""
        self._data: list[bytes] = []

    def decode(self, line: bytes) -> tuple[bytes, bytes] | None:
        if not line:
            event = (self._event, b"\n".join(self._data)) if self._data else None
            self._event = b""
            self._data.clear()
            return event
        if line.startswith(b":"):
            return None
        field, _, value = line.partition(b":")
        value = value.removeprefix(b" ")
        if field == b"event":
            self._event = value
        elif field == b"data":
            self._data.append(value)
        return None


def event_data(chunks):
    """Yield each event name and its data after the frame's blank line."""
    lines, events = _SSELineDecoder(), _SSEDecoder()
    first_line = True
    for chunk in chunks:
        for line in lines.decode(chunk):
            if first_line:
                line = line.removeprefix(BOM_UTF8)
                first_line = False
            if (event := events.decode(line)) is not None:
                yield event
