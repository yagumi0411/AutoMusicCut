import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from amc.runtime import _bind


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "server.json"
        self.command = [
            sys.executable, "-c",
            "import os, sys, threading; from pathlib import Path; from fastapi import FastAPI; "
            "from amc.runtime import main; root = Path(sys.argv.pop(1)); "
            # 停止逻辑回归时也要退出测试服务，避免 Popen 一直等待。
            "timer = threading.Timer(30, os._exit, args=(2,)); timer.daemon = True; timer.start(); "
            "sys.exit(main(FastAPI(), root))",
            temp.name, "--no-browser",
        ]

    def run_cli(self, *args, check=True):
        return subprocess.run(self.command + list(args), capture_output=True,
                              timeout=20, check=check)

    def test_reuse_and_stop(self):
        with subprocess.Popen(self.command + ["--port", "0"]) as server:
            try:
                for _ in range(150):
                    if self.state.exists() or server.poll() is not None:
                        break
                    time.sleep(0.1)
                info = json.loads(self.state.read_text())
                url = f"http://localhost:{info['port']}".encode()
                self.assertIn(url, self.run_cli("--status").stdout)
                self.assertIn(url, self.run_cli("--port", "0").stdout)
                self.assertEqual(info, json.loads(self.state.read_text()))
            finally:
                self.run_cli("--stop")
            self.assertEqual(server.wait(timeout=5), 0)
            self.assertFalse(self.state.exists())

    def test_stale_record_and_busy_port(self):
        with socket.socket() as other:
            other.bind(("127.0.0.1", 0))
            other.listen()
            port = other.getsockname()[1]
            self.state.write_text(json.dumps(dict(pid=os.getpid(), port=port, instance="a" * 32)))
            self.run_cli("--stop")
            self.assertFalse(self.state.exists())
            self.assertNotEqual(self.run_cli("--port", str(port), check=False).returncode, 0)
            self.assertFalse(self.state.exists())
            with socket.create_connection(other.getsockname(), timeout=2):
                pass

    def test_default_busy_saved_and_explicit_ports(self):
        saved = self.state.with_name("last-port")
        saved.write_text("broken", "ascii")
        with socket.socket() as other, socket.socket() as service:
            other.bind(("127.0.0.1", 0))
            other.listen()
            busy = other.getsockname()[1]
            with patch("amc.runtime.DEFAULT_PORT", busy):
                self.assertTrue(_bind(service, None, saved))
                chosen = service.getsockname()[1]
                self.assertNotIn(chosen, (0, busy))
                saved.write_text(str(chosen), "ascii")
                with socket.socket() as explicit:
                    self.assertFalse(_bind(explicit, busy, saved))
            with socket.create_connection(other.getsockname(), timeout=2):
                pass
        with socket.socket() as restart:
            self.assertTrue(_bind(restart, None, saved))
            self.assertEqual(restart.getsockname(), ("127.0.0.1", chosen))
