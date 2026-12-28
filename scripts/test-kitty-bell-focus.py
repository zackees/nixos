# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Regression checks for zackees/nixos#98: Kitty bell alert and KWin null-focus guard."""

from pathlib import Path
import unittest

REPO = Path(__file__).resolve().parent.parent
KITTY_CONF = REPO / "home/kitty/kitty.conf"
KWIN_PATCH = REPO / "system/patches/kwin-kitty-activation.patch"


class TestKittyBellConfig(unittest.TestCase):
    def test_window_alert_on_bell_disabled_while_keeping_visual_bell(self):
        conf = KITTY_CONF.read_text()
        self.assertRegex(conf, r"(?m)^\s*enable_audio_bell\s+no\s*$")
        self.assertRegex(conf, r"(?m)^\s*visual_bell_duration\s+0\.1\s*$")
        self.assertRegex(conf, r"(?m)^\s*window_alert_on_bell\s+no\s*$")
        self.assertIn("{bell_symbol}", conf)


class TestKwinKittyActivationPatch(unittest.TestCase):
    def test_patch_closes_null_active_window_off_desktop_bypass(self):
        patch = KWIN_PATCH.read_text()
        # Must preserve SwitchToOtherDesktop for explicit Kitty activation.
        self.assertIn("Options::ActivationDesktopPolicy::SwitchToOtherDesktop", patch)
        # Must close the m_activeWindow == nullptr bypass for off-desktop windows
        # in Workspace::mayActivate and XdgActivationV1Integration::requestToken.
        self.assertRegex(patch, r"\+.*!m_activeWindow\s*&&\s*window->isOnCurrentDesktop\(\)")
        self.assertRegex(patch, r"\+.*!workspace\(\)->activeWindow\(\)\s*&&\s*window\s*&&\s*window->isOnCurrentDesktop\(\)")
        # Must document why background/attention requests cannot trigger desktop switch.
        self.assertIn("demandAttention", patch)


if __name__ == "__main__":
    unittest.main()
