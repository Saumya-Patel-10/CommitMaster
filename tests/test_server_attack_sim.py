"""Runs the simulated attacks in server_attack_sim.py against a throwaway server database.

Each attack prints VULNERABLE or blocked; every one must be blocked.
"""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TestServerAttackSimulation(unittest.TestCase):
    def test_every_simulated_attack_is_blocked(self):
        env = dict(os.environ)
        env.pop("TRUST_PROXY_HOPS", None)
        res = subprocess.run([sys.executable, os.path.join(ROOT, "tests", "server_attack_sim.py"), ROOT],
                             env=env, cwd=ROOT, capture_output=True, text=True, timeout=300)
        self.assertEqual(res.returncode, 0, res.stderr[-2000:])
        vulnerable = [l for l in res.stdout.splitlines() if l.startswith("VULNERABLE")]
        self.assertEqual(vulnerable, [])
        self.assertIn("SUMMARY: 0 vulnerable", res.stdout)


if __name__ == "__main__":
    unittest.main()
