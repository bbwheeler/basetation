#!/usr/bin/env python3
"""Deployment artifacts: the example systemd unit must keep its key directives.

The unit file is data, not code, so the guard is a text check: if a rename or
edit drops ExecStart, the restart policy, or the wfb-ng 14550 listen contract
note, this fails instead of shipping a broken install example.
"""

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import support  # noqa: F401  (keep the stub-first convention)

UNIT = Path(__file__).resolve().parent.parent / "scripts" / "systemd" / "gcs-gamepad.service"


class TestGcsGamepadUnit(unittest.TestCase):
    def setUp(self):
        self.assertTrue(UNIT.is_file(), f"missing unit file: {UNIT}")
        self.text = UNIT.read_text()

    def test_sections_present(self):
        for section in ("[Unit]", "[Service]", "[Install]"):
            self.assertIn(section, self.text)

    def test_execstart_runs_the_gcs_script_with_python3(self):
        self.assertRegex(self.text, r"(?m)^ExecStart=.*python3\s+\S*gcs_gamepad\.py")
        self.assertTrue(self.text.endswith("\n"), "unit file should end with a newline")

    def test_restart_policy(self):
        self.assertIn("Restart=on-failure", self.text)
        self.assertRegex(self.text, r"(?m)^RestartSec=\d+s")

    def test_working_directory_is_pinned(self):
        # --record defaults to a relative path, so the unit must pin it.
        self.assertRegex(self.text, r"(?m)^WorkingDirectory=\S")

    def test_mavlink_listen_contract_is_documented(self):
        # D2: the GS wfb-ng peer must listen on the port gcs_gamepad sends to.
        self.assertIn("listen://0.0.0.0:14550", self.text)
        self.assertIn("14550", self.text)

    def test_install_steps_are_documented(self):
        self.assertIn("systemctl --user daemon-reload", self.text)
        self.assertIn("journalctl --user -u gcs-gamepad.service", self.text)


if __name__ == "__main__":
    unittest.main()