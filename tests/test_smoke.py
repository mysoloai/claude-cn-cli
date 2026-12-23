"""最小冒烟测试：骨架期即保证回归门禁真实可用（tests 非空、backend 可编译）。

开发期勿删除本文件；补充真实用例后本文件继续作为包级可编译性看门狗。
"""
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class SmokeTest(unittest.TestCase):
    def test_backend_dir_present(self):
        self.assertTrue(os.path.isdir(os.path.join(ROOT, "backend")), "backend/ 目录缺失")

    def test_backend_compiles(self):
        r = subprocess.run(
            [sys.executable, "-m", "compileall", "-q", os.path.join(ROOT, "backend")],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
