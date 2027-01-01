"""Offline mainnet TON address normalization; never contacts a wallet."""

from __future__ import annotations

import base64
import binascii
import re
from typing import Optional


def normalize_ton_address(value: str) -> Optional[str]:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if re.fullmatch(r"(?:0|-1):[a-fA-F0-9]{64}", value):
        return value.lower()
    if len(value) != 48:
        return None
    try:
        raw = base64.b64decode(value, altchars=b"-_", validate=True)
    except (ValueError, binascii.Error):
        return None
    if len(raw) != 36 or raw[0] not in (0x11, 0x51) or raw[1] not in (0, 255):
        return None
    if binascii.crc_hqx(raw[:34], 0).to_bytes(2, "big") != raw[34:]:
        return None
    workchain = -1 if raw[1] == 255 else 0
    return f"{workchain}:{raw[2:34].hex()}"
