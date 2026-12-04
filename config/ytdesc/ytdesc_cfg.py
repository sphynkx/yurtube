from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import List, Optional


@dataclass(frozen=True)
class YTDescServer:
    host: str
    port: int
    token: Optional[str] = None
    tls: bool = False

    @property
    def target(self) -> str:
        # a remote server behind an nginx TLS grpc proxy keeps the "grpcs://" scheme in the address string
        return f"{'grpcs://' if self.tls else ''}{self.host}:{self.port}"


_log = logging.getLogger("yurtube.config")
_warned: set = set()


def _parse_int(val: str, default_int: int) -> int:
    s = str(val).strip()
    try:
        n = int(s)
        if n > 0:
            return n
    except Exception:
        pass
    if s and s not in _warned:      # a typo in a port silently turned into the default one: say it in the log (once)
        _warned.add(s)
        _log.warning("config: %r is not a valid port, the default %s is used (check the server list: host:port@token)", s, default_int)
    return default_int


def _parse_addr(raw: str, default_port: int) -> tuple[str, int]:
    """host:port | [ipv6]:port | host"""
    s = (raw or "").strip()
    if s.startswith("["):
        rb = s.find("]")
        if rb > 0:
            host = s[1:rb].strip()
            rest = s[rb + 1:].strip()
            if rest.startswith(":"):
                return host, _parse_int(rest[1:], default_port)
            return host, default_port
    if ":" in s:
        host, port_s = s.rsplit(":", 1)
        return host.strip(), _parse_int(port_s, default_port)
    return s, default_port


def parse_ytdesc_servers_env(val: Optional[str]) -> List[YTDescServer]:
    """
    YTDESC_SERVERS format (same as YTTRANS_SERVERS):
      host:port@token,grpcs://veda.wiki:8445@token2
    Empty value = the "Ask question" feature is disabled.
    """
    raw = (val or "").strip()
    if not raw:
        return []
    out: List[YTDescServer] = []
    for p in [x.strip() for x in raw.split(",") if x.strip()]:
        addr, token = p, None
        if "@" in p:
            addr, tok = p.split("@", 1)
            token = tok.strip() or None
        addr = addr.strip()
        tls = False
        low = addr.lower()
        if low.startswith("grpcs://"):
            tls, addr = True, addr[8:]
        elif low.startswith("grpc://"):
            addr = addr[7:]
        host, port = _parse_addr(addr, 9097)
        if host:
            out.append(YTDescServer(host=host, port=port, token=token, tls=tls))
    return out


@dataclass
class YTDescConfig:
    servers: List[YTDescServer]

    @property
    def enabled(self) -> bool:
        return bool(self.servers)


def load_ytdesc_config() -> YTDescConfig:
    return YTDescConfig(servers=parse_ytdesc_servers_env(os.getenv("YTDESC_SERVERS")))
