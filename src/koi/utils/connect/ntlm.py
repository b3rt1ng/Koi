"""Pure-Python NTLMv2 with session security (sign + seal), MIC and key exchange.

No external dependencies: only hashlib (md4/md5), hmac, os, struct, time, plus an
inline RC4. This is enough to authenticate against a hardened Windows host and to
SPNEGO-seal WS-Man payloads, which modern WinRM requires over plain HTTP
(``AllowUnencrypted = false``).

Public surface:
    nt_hash(password)                         -> 16-byte NT hash
    negotiate()                               -> NTLM Type 1 message
    challenge_workstation(type2)              -> server NetBIOS name (for the WS field)
    authenticate(type1, type2, user, nt_h,    -> (type3_bytes, exported_session_key)
                 domain='', workstation='')
    SecurityContext(exported_session_key)     -> .wrap(data) / .unwrap(blob)
"""
from __future__ import annotations

import hashlib
import hmac
import os
import struct
import time

# --- NTLM negotiate flags ---------------------------------------------------
_NEG_UNICODE = 0x00000001
_REQUEST_TARGET = 0x00000004
_NEG_SIGN = 0x00000010
_NEG_SEAL = 0x00000020
_NEG_NTLM = 0x00000200
_NEG_ALWAYS_SIGN = 0x00008000
_NEG_EXTENDED_SESSIONSECURITY = 0x00080000
_NEG_TARGET_INFO = 0x00800000
_NEG_VERSION = 0x02000000
_NEG_128 = 0x20000000
_NEG_KEY_EXCH = 0x40000000
_NEG_56 = 0x80000000

# Advertise signing/sealing + key exchange so the server will let us seal the
# WS-Man payload. Without SEAL/KEY_EXCH a hardened DC rejects the handshake or
# refuses the (then-cleartext) body.
_FLAGS = (
    _NEG_UNICODE
    | _REQUEST_TARGET
    | _NEG_SIGN
    | _NEG_SEAL
    | _NEG_NTLM
    | _NEG_ALWAYS_SIGN
    | _NEG_EXTENDED_SESSIONSECURITY
    | _NEG_TARGET_INFO
    | _NEG_VERSION
    | _NEG_128
    | _NEG_KEY_EXCH
    | _NEG_56
)

_EPOCH_DELTA = 116_444_736_000_000_000
# Faked OS version block (major 10, minor 0, build 17763, NTLM revision 15).
_VERSION = b'\x0a\x00\x63\x45\x00\x00\x00\x0f'

# AV_PAIR ids used when toggling the MIC-present flag in the target info.
_AV_EOL = 0x0000
_AV_FLAGS = 0x0006
_AV_FLAG_MIC = 0x00000002


# --- small helpers ----------------------------------------------------------
def _rc4_init(key: bytes) -> list:
    s = list(range(256))
    j = 0
    for i in range(256):
        j = (j + s[i] + key[i % len(key)]) & 0xFF
        s[i], s[j] = s[j], s[i]
    return [s, 0, 0]


def _rc4(state: list, data: bytes) -> bytes:
    s, i, j = state
    out = bytearray(len(data))
    for n, b in enumerate(data):
        i = (i + 1) & 0xFF
        j = (j + s[i]) & 0xFF
        s[i], s[j] = s[j], s[i]
        out[n] = b ^ s[(s[i] + s[j]) & 0xFF]
    state[1], state[2] = i, j
    return bytes(out)


def _filetime() -> bytes:
    return struct.pack('<Q', int(time.time() * 10_000_000) + _EPOCH_DELTA)


def _sec_buf(length: int, offset: int) -> bytes:
    return struct.pack('<HHI', length, length, offset)


def nt_hash(password: str) -> bytes:
    return hashlib.new('md4', password.encode('utf-16-le')).digest()


def _response_key(nt_h: bytes, user: str, domain: str) -> bytes:
    return hmac.new(nt_h, (user.upper() + domain).encode('utf-16-le'), 'md5').digest()


def negotiate() -> bytes:
    return (
        b'NTLMSSP\x00'
        + struct.pack('<I', 1)
        + struct.pack('<I', _FLAGS)
        + _sec_buf(0, 0)
        + _sec_buf(0, 0)
        + _VERSION
    )


def _parse_challenge(data: bytes) -> tuple[bytes, int, bytes]:
    if data[:8] != b'NTLMSSP\x00' or struct.unpack_from('<I', data, 8)[0] != 2:
        raise ValueError('invalid NTLM Type 2 message')

    challenge = data[24:32]
    flags = struct.unpack_from('<I', data, 20)[0]

    target_info = b''
    if len(data) >= 48:
        info_len, _, info_off = struct.unpack_from('<HHI', data, 40)
        target_info = data[info_off:info_off + info_len]

    return challenge, flags, target_info


def challenge_workstation(type2: bytes) -> str:
    """Return the server NetBIOS computer name from the challenge target info.

    Windows is happier when the Type 3 Workstation field names the server (see
    NetExec issue #694); using the value the server just advertised is a safe
    default when the caller has nothing better.
    """
    _, _, target_info = _parse_challenge(type2)
    i = 0
    while i + 4 <= len(target_info):
        av_id, ln = struct.unpack_from('<HH', target_info, i)
        val = target_info[i + 4:i + 4 + ln]
        if av_id == _AV_EOL:
            break
        if av_id == 0x0001:  # MsvAvNbComputerName
            try:
                return val.decode('utf-16-le')
            except UnicodeDecodeError:
                return ''
        i += 4 + ln
    return ''


def _target_info_with_mic(target_info: bytes) -> bytes:
    """Return target info with MsvAvFlags bit 0x2 (MIC provided) set.

    The AV_PAIR order is preserved; a flags pair is inserted before EOL if the
    server did not send one.
    """
    out = bytearray()
    i = 0
    seen_flags = False
    while i + 4 <= len(target_info):
        av_id, ln = struct.unpack_from('<HH', target_info, i)
        val = target_info[i + 4:i + 4 + ln]
        if av_id == _AV_FLAGS and ln == 4:
            flags = struct.unpack('<I', val)[0] | _AV_FLAG_MIC
            val = struct.pack('<I', flags)
            seen_flags = True
        if av_id == _AV_EOL:
            if not seen_flags:
                out += struct.pack('<HH', _AV_FLAGS, 4) + struct.pack('<I', _AV_FLAG_MIC)
            out += struct.pack('<HH', _AV_EOL, 0)
            break
        out += struct.pack('<HH', av_id, len(val)) + val
        i += 4 + ln
    return bytes(out)


def authenticate(
    type1: bytes,
    type2: bytes,
    user: str,
    nt_h: bytes,
    domain: str = '',
    workstation: str = '',
) -> tuple[bytes, bytes]:
    """Build the NTLM Type 3 message and return (message, exported_session_key).

    The exported session key feeds SecurityContext for WS-Man message sealing.
    """
    server_challenge, _, target_info = _parse_challenge(type2)
    target_info = _target_info_with_mic(target_info)
    resp_key = _response_key(nt_h, user, domain)

    client_challenge = os.urandom(8)
    blob = (
        b'\x01\x01\x00\x00\x00\x00\x00\x00'
        + _filetime()
        + client_challenge
        + b'\x00\x00\x00\x00'
        + target_info
        + b'\x00\x00\x00\x00'
    )

    nt_proof = hmac.new(resp_key, server_challenge + blob, 'md5').digest()
    nt_response = nt_proof + blob
    lm_response = hmac.new(resp_key, server_challenge + client_challenge, 'md5').digest() + client_challenge

    # NTLMv2 session base key, then the key-exchange key (identical for v2),
    # then a random exported session key encrypted under it.
    session_base_key = hmac.new(resp_key, nt_proof, 'md5').digest()
    exported_session_key = os.urandom(16)
    encrypted_random_session_key = _rc4(_rc4_init(session_base_key), exported_session_key)

    domain_b = domain.encode('utf-16-le')
    user_b = user.encode('utf-16-le')
    ws_b = workstation.encode('utf-16-le')
    sk_b = encrypted_random_session_key

    # Header = signature(8) + type(4) + 6 security buffers(48) + flags(4)
    #        + version(8) + MIC(16) = 88 bytes, so the payload starts at 88.
    base = 88
    payload = [domain_b, user_b, ws_b, lm_response, nt_response, sk_b]
    offsets = []
    off = base
    for part in payload:
        offsets.append(off)
        off += len(part)

    def _build(mic: bytes) -> bytes:
        header = b'NTLMSSP\x00' + struct.pack('<I', 3)
        header += _sec_buf(len(lm_response), offsets[3])
        header += _sec_buf(len(nt_response), offsets[4])
        header += _sec_buf(len(domain_b), offsets[0])
        header += _sec_buf(len(user_b), offsets[1])
        header += _sec_buf(len(ws_b), offsets[2])
        header += _sec_buf(len(sk_b), offsets[5])
        header += struct.pack('<I', _FLAGS)
        header += _VERSION
        header += mic
        return header + b''.join(payload)

    # The MIC is HMAC-MD5 over the three messages with the MIC field zeroed.
    draft = _build(b'\x00' * 16)
    mic = hmac.new(exported_session_key, type1 + type2 + draft, 'md5').digest()
    return _build(mic), exported_session_key


class SecurityContext:
    """NTLM message sign + seal (Extended Session Security with key exchange).

    One context maps to one connection: the RC4 sealing streams are continuous
    across messages and each direction keeps its own sequence counter.
    """

    _C2S_SIGN = b'session key to client-to-server signing key magic constant\x00'
    _S2C_SIGN = b'session key to server-to-client signing key magic constant\x00'
    _C2S_SEAL = b'session key to client-to-server sealing key magic constant\x00'
    _S2C_SEAL = b'session key to server-to-client sealing key magic constant\x00'

    def __init__(self, exported_session_key: bytes) -> None:
        self._client_sign = hashlib.md5(exported_session_key + self._C2S_SIGN).digest()
        self._server_sign = hashlib.md5(exported_session_key + self._S2C_SIGN).digest()
        self._client_seal = _rc4_init(hashlib.md5(exported_session_key + self._C2S_SEAL).digest())
        self._server_seal = _rc4_init(hashlib.md5(exported_session_key + self._S2C_SEAL).digest())
        self._client_seq = 0
        self._server_seq = 0

    def wrap(self, data: bytes) -> bytes:
        """Seal a message. Returns signature(16) || sealed bytes."""
        seq = struct.pack('<I', self._client_seq)
        sealed = _rc4(self._client_seal, data)
        checksum = hmac.new(self._client_sign, seq + data, 'md5').digest()[:8]
        checksum = _rc4(self._client_seal, checksum)
        signature = struct.pack('<I', 1) + checksum + seq
        self._client_seq += 1
        return signature + sealed

    def unwrap(self, blob: bytes) -> bytes:
        """Unseal a server message of the form signature(16) || sealed bytes."""
        signature, sealed = blob[:16], blob[16:]
        data = _rc4(self._server_seal, sealed)
        # The server sealed the message then RC4'd its 8-byte checksum on the
        # same handle; consume those bytes so later messages stay in sync.
        _rc4(self._server_seal, signature[4:12])
        self._server_seq += 1
        return data
