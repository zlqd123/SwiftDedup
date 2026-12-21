# -*- coding: utf-8 -*-
"""运行时配置路径解析（config/ 布局与旧根路径兼容）。"""

import tempfile
import unittest
from pathlib import Path

from monitor.hub_config import HubConfig, resolve_config_path, resolve_sources_path


class ConfigPathTests(unittest.TestCase):
    def test_prefers_config_dir_then_legacy_root(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(resolve_config_path(root=root), root / "config/config.yaml")
            (root / "config.yaml").write_text("api: {}\n", encoding="utf-8")
            self.assertEqual(resolve_config_path(root=root), root / "config.yaml")
            (root / "config").mkdir()
            (root / "config/config.yaml").write_text("api: {}\n", encoding="utf-8")
            self.assertEqual(resolve_config_path(root=root), root / "config/config.yaml")

    def test_explicit_config_path(self):
        self.assertEqual(resolve_config_path("custom/c.yaml"), Path("custom/c.yaml"))

    def test_hub_config_default_and_custom(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config").mkdir()
            cfg_path = root / "config/config.yaml"
            cfg_path.write_text("api:\n  port: 28802\ndedup:\n  enabled: false\n", encoding="utf-8")
            cfg = HubConfig(cfg_path)
            self.assertEqual(cfg.config_path, cfg_path)
            self.assertEqual(cfg.api["port"], 28802)
            self.assertFalse(cfg.dedup["enabled"])

    def test_sources_defaults_to_config_dir(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config").mkdir()
            expected = root / "config/sources.yaml"
            expected.write_text("sources: []\n", encoding="utf-8")
            self.assertEqual(resolve_sources_path(None, None, root=root), expected)

    def test_sources_relative_to_config_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "config").mkdir()
            src = root / "config/sources.yaml"
            src.write_text("sources: []\n", encoding="utf-8")
            fake_cfg = type("C", (), {"config_path": root / "config/config.yaml"})()
            self.assertEqual(resolve_sources_path(fake_cfg, "sources.yaml", root=root), src)

    def test_sources_legacy_root_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            legacy = root / "sources.yaml"
            legacy.write_text("sources: []\n", encoding="utf-8")
            fake_cfg = type("C", (), {"config_path": root / "config.yaml"})()
            self.assertEqual(resolve_sources_path(fake_cfg, "sources.yaml", root=root), legacy)


if __name__ == "__main__":
    unittest.main()
