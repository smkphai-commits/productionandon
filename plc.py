"""
plc.py — direct TCP socket communication with a Keyence KV-series PLC.
Same ASCII command protocol as the OEE system's plc.py (`RD DMxxx\\r` /
`WR MRxxx N\\r`), copied here as-is so both apps share one proven client.

NOTE ON PORTS: `plc_port` here (default 8501) is the Keyence unit's own
Ethernet interface port on the PLC itself (e.g. 192.168.0.10:8501) — every
line can have its own PLC/IP, since a factory floor typically has one
Keyence unit per line rather than one shared unit. This has nothing to do
with the Streamlit web server's own port.
"""

import re
import socket


class PLCError(Exception):
    pass


class PLCClient:
    def __init__(self, host: str, port: int, timeout: float = 1.5):
        self.host = host
        self.port = port
        self.timeout = timeout

    def _send_recv(self, command: str) -> str:
        try:
            with socket.create_connection((self.host, self.port), timeout=self.timeout) as sock:
                sock.settimeout(self.timeout)
                sock.sendall(command.encode("ascii"))
                chunks = []
                sock.settimeout(self.timeout)
                try:
                    while True:
                        data = sock.recv(1024)
                        if not data:
                            break
                        chunks.append(data)
                        if data.endswith(b"\r") or data.endswith(b"\n"):
                            break
                except socket.timeout:
                    pass
                return b"".join(chunks).decode("utf-8", errors="replace")
        except (OSError, socket.timeout) as e:
            raise PLCError(f"Could not reach PLC at {self.host}:{self.port} — {e}")

    @staticmethod
    def _clean_numeric(raw: str):
        """Decode Keyence ASCII numeric replies robustly.

        Depending on the PLC firmware/protocol settings the response may be
        just a value (``123``), an echoed command plus a value
        (``RD DM100 123``), or contain CR/LF. We intentionally take the
        final numeric token instead of stripping letters from the entire
        response, which could accidentally turn an address into the value.
        """
        text = (raw or "").replace("\r", " ").replace("\n", " ").strip()
        if not text:
            return None
        # Reject an echo-only response such as "RD DM100"; otherwise the
        # address itself would be mistaken for the counter value.
        if re.fullmatch(r"(?:RD\s+)?(?:DM|MR)\s*\d+", text, flags=re.IGNORECASE):
            return None
        # Last integer/decimal token in the response is the value.
        matches = re.findall(r"[-+]?\d+(?:\.\d+)?", text)
        if not matches:
            return None
        try:
            value = float(matches[-1])
        except ValueError:
            return None
        return value if value == value else None

    def read_raw(self, command: str) -> str:
        """Send an ASCII Keyence command and return the raw PLC response.
        Kept public so the Admin PLC Test page can show exactly what the
        PLC returned when an address cannot be decoded as a number."""
        return self._send_recv(command if command.endswith("\r") else command + "\r")

    def read_dm_raw(self, address: int):
        return self.read_raw(f"RD DM{int(address)}")

    def read_mr_raw(self, address: int):
        return self.read_raw(f"RD MR{int(address)}")

    def read_dm(self, address: int):
        """Reads a single DM register, returns a float or None on failure."""
        raw = self._send_recv(f"RD DM{address}\r")
        return self._clean_numeric(raw)

    def read_mr(self, address: int):
        """Reads a single MR relay/coil (e.g. MR0), returns 0/1 as a float,
        or None on failure. Same 'RD MRxxx\\r' read command as 'RD DMxxx\\r',
        just against the bit-memory area instead of the word-memory area —
        useful for confirming an MR address is wired/reachable at all before
        trusting a DM read that depends on it (e.g. a totalizer DM register
        that's driven off an MR-triggered ladder rung)."""
        raw = self._send_recv(f"RD MR{address}\r")
        return self._clean_numeric(raw)

    def read_address(self, area: str, address: int):
        """Generic dispatch used by the Admin Settings address tester —
        area is 'DM' or 'MR'."""
        area = area.upper().strip()
        if area == "DM":
            return self.read_dm(address)
        if area == "MR":
            return self.read_mr(address)
        raise PLCError(f"Unsupported area '{area}' — expected DM or MR.")

    def write_mr(self, address: int, value: int) -> bool:
        """Writes 0 or 1 to an MR relay coil (e.g. MR0), same 'WR MRxxx N\\r'
        command the Node-RED 'Clear Data' switch used to send. Used for
        momentary control signals such as the Model Settings Clear Data
        trigger. Returns True on success, raises PLCError if the PLC
        responds with an error token."""
        command = f"WR MR{address} {int(value)}\r"
        raw = self._send_recv(command)
        response = raw.strip().upper()
        if response.startswith("ER"):
            raise PLCError(f"PLC rejected command '{command.strip()}' — response: {raw.strip() or '(empty)'}")
        return True

    def read_dm_string(self, address: int, word_count: int):
        """Reads `word_count` consecutive DM words starting at `address` and
        decodes them as a packed ASCII string (2 chars/word), same decoding
        the Node-RED 'Funct: Req DM155 Model' flow used."""
        raw = self._send_recv(f"RDS DM{address} {word_count}\r")
        words = raw.strip().split()
        out = ""
        for word in words:
            try:
                decimal_value = int(word)
            except ValueError:
                continue
            if decimal_value <= 0:
                continue
            hex_string = format(decimal_value, "04X")
            try:
                out += bytes.fromhex(hex_string).decode("ascii", errors="ignore")
            except ValueError:
                continue
        out = out.strip()
        return out or None
