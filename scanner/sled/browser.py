"""Click through a scripted results page in a headless browser.

Talks to the browser's DevTools port on 127.0.0.1 with the standard library only. The
page's own text never picks what is clicked: only its results pager is used.
"""
import base64
import json
import os
import signal
import socket
import struct
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import httpx

POLL_SECONDS = 0.2
MAX_MESSAGE = 20_000_000

# Returns the whole page once the wanted page number is current and its rows are in.
# Rows marked by CLICK belong to the page before, so they never count as loaded.
LOADED = """(() => {
  const current = document.querySelector('.view-pagination li.active a[data-page="%d"]');
  const rows = [...document.querySelectorAll('.view-grid tbody tr')];
  const loading = document.querySelector('.entitylist .view-loading');
  if (!current || !rows.length || rows.some(r => r.hasAttribute('data-page-before'))
      || (loading && loading.offsetParent !== null)) return null;
  return document.documentElement.outerHTML;
})()"""
CLICK = """(() => {
  const link = [...document.querySelectorAll('.view-pagination a[data-page="%d"]')]
    .find(a => !a.closest('li.disabled'));
  if (!link) return false;
  document.querySelectorAll('.view-grid tbody tr').forEach(r => r.setAttribute('data-page-before', ''));
  link.click();
  return true;
})()"""


class DevTools:
    """A minimal WebSocket client: one request at a time, text messages only."""

    def __init__(self, url, deadline):
        self.deadline = deadline
        self.calls = 0
        parts = urlsplit(url)
        self.sock = socket.create_connection(("127.0.0.1", parts.port), timeout=self._left())
        try:
            self.stream = self.sock.makefile("rb")
            nonce = base64.b64encode(os.urandom(16)).decode()
            self.sock.sendall((f"GET {parts.path} HTTP/1.1\r\nHost: 127.0.0.1:{parts.port}\r\n"
                               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                               f"Sec-WebSocket-Key: {nonce}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
            if b" 101 " not in self.stream.readline(1024):
                raise ConnectionError("Browser refused the DevTools connection")
            while self.stream.readline(8192).strip():
                pass
        except BaseException:
            self.close()
            raise

    def _left(self):
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError("Out of time")
        return left

    def close(self):
        self.sock.close()

    def _exactly(self, size):
        data = self.stream.read(size)
        if len(data) != size:
            raise ConnectionError("Browser closed the DevTools connection")
        return data

    def _send(self, opcode, payload):
        size = len(payload)
        if size < 126:
            head = struct.pack("!BB", 0x80 | opcode, 0x80 | size)
        elif size < 65536:
            head = struct.pack("!BBH", 0x80 | opcode, 0x80 | 126, size)
        else:
            head = struct.pack("!BBQ", 0x80 | opcode, 0x80 | 127, size)
        mask = os.urandom(4)
        self.sock.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload)))

    def _receive(self):
        message = b""
        while True:
            self.sock.settimeout(self._left())
            first, size = self._exactly(2)
            if size == 126:
                size, = struct.unpack("!H", self._exactly(2))
            elif size == 127:
                size, = struct.unpack("!Q", self._exactly(8))
            if size + len(message) > MAX_MESSAGE:
                raise ConnectionError("Browser message too large")
            payload, opcode = self._exactly(size), first & 0x0F
            if opcode == 8:
                raise ConnectionError("Browser closed the DevTools connection")
            if opcode == 9:
                self._send(10, payload)
            elif opcode < 8:
                message += payload
                if first & 0x80:
                    return json.loads(message)

    def evaluate(self, expression):
        """Value of a JavaScript expression, or None if the page could not run it."""
        self.calls += 1
        self.sock.settimeout(self._left())
        self._send(1, json.dumps(dict(id=self.calls, method="Runtime.evaluate", params=dict(
            expression=expression, returnByValue=True))).encode())
        while True:
            reply = self._receive()
            if reply.get("id") == self.calls:
                return reply.get("result", {}).get("result", {}).get("value")


class Pager:
    def __init__(self, devtools):
        self.devtools = devtools

    def wait_for(self, number):
        """HTML of the page once that page number has loaded. TimeoutError at the deadline."""
        while True:
            html = self.devtools.evaluate(LOADED % number)
            if html:
                return html
            time.sleep(POLL_SECONDS)

    def go_to(self, number):
        """Click the pager and return the new page's HTML, or None if there is no such page."""
        clicked = self.devtools.evaluate(CLICK % number)
        if clicked is None:
            raise ConnectionError("Browser could not use the results pager")
        return self.wait_for(number) if clicked else None


def _devtools_url(process, profile, deadline):
    """Wait for the browser to write its port, then find its tab."""
    port_file = Path(profile) / "DevToolsActivePort"
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ConnectionError("Browser stopped early")
        lines = port_file.read_text().split() if port_file.exists() else []
        if len(lines) >= 2:  # port, then browser path: the file is complete
            tabs = httpx.get(f"http://127.0.0.1:{int(lines[0])}/json/list", timeout=5, trust_env=False).json()
            for tab in tabs:
                if tab.get("type") == "page" and tab.get("webSocketDebuggerUrl"):
                    return tab["webSocketDebuggerUrl"]
        time.sleep(POLL_SECONDS)
    raise TimeoutError("Out of time")


def _stop(process):
    """Ask first, so the browser cleans up its own helpers, then kill the whole group."""
    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=5)


@contextmanager
def open_pager(browser, url, agent, deadline):
    """Open the results page in its own browser with page 1 loaded. Always stops the browser."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        process = subprocess.Popen(
            [browser, "--headless", "--disable-background-networking", "--disable-dev-shm-usage",
             f"--user-data-dir={profile}", f"--user-agent={agent}", "--remote-debugging-port=0", url],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        try:
            devtools = DevTools(_devtools_url(process, profile, deadline), deadline)
            try:
                pager = Pager(devtools)
                pager.wait_for(1)
                yield pager
            finally:
                devtools.close()
        finally:
            _stop(process)
