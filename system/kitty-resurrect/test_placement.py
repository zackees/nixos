"""RED -> GREEN tests for system/kitty-resurrect/placement.py (#103, #104)."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # pyright: ignore[reportSysPathMutation]  # deliberate: import placement from this directory, whatever the cwd
import placement as pl  # noqa: E402


DESKTOPS: list[pl.Desktop] = [
    {"id": "Desktop_1", "name": "Main"},
    {"id": "Desktop_2", "name": "NixOS & Hermes"},
    {"id": "Desktop_3", "name": "TWP"},
    {"id": "Desktop_4", "name": "Clud"},
    {"id": "Desktop_5", "name": "FastLED"},
    {"id": "Desktop_6", "name": "zach vorhies"},
    {"id": "Desktop_7", "name": "talos-hq"},
    {"id": "Desktop_9", "name": "obs-rust"},
    {"id": "d6a86b34-8044-4930-b559-afea20b8f7c3", "name": "forge-ci"},
    {"id": "ded11591-20df-4d2e-a09a-bf28be4b4a1b", "name": "Soldr/Zccache"},
    {"id": "e5104a9a-ca6e-435c-aed7-e0829f0b8ff1", "name": "Hermes"},
]


def sample_session(cwd, cmd=None, token="tok-abc"):
    if cmd is None:
        cmd = f"clud --antigravity --resurrect-token {token}" if token else "clud --antigravity"
    unser = json.dumps({"id": 1, "cmd_at_shell_startup": cmd})
    var = f" --var=clud_resurrect={token}" if token else ""
    return (
        f"new_tab\n"
        f"cd {cwd}\n"
        f"launch 'kitty-unserialize-data={unser}'{var}\n"
    )


class PlacementTests(unittest.TestCase):
    index_path: Path = Path()   # replaced per test in setUp

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.index_path = Path(tmp.name) / "last-known-placements.json"

    def test_extract_window_meta_tokens_and_cwd(self):
        win: pl.KittyWindow = {
            "id": 13,
            "title": "fastled · clud — ~/dev/fastled",
            "session": sample_session("/home/niteris/dev/fastled", token="tok-fastled-1"),
        }
        meta = pl.extract_window_meta(win)
        self.assertEqual(meta["tokens"], ["tok-fastled-1"])
        self.assertEqual(meta["primary_cwd"], "/home/niteris/dev/fastled")
        self.assertEqual(meta["repo_name"], "fastled")
        self.assertTrue(meta["has_clud"])

    def test_tier1_per_pid_wins(self):
        win: pl.KittyWindow = {"id": 5, "title": "fastled", "session": sample_session("/home/niteris/dev/fastled", token="tok-1")}
        per_pid: dict[str, pl.Place] = {"5": {"output": "HDMI-A-1", "desktops": ["Desktop_5"], "desktopNames": ["FastLED"]}}
        place, src = pl.resolve_window_placement(win, per_pid, pl.DurablePlacementIndex(self.index_path), {}, DESKTOPS)
        self.assertEqual(src, "per-pid")
        assert place is not None
        self.assertEqual(place.get("desktops"), ["Desktop_5"])

    def test_tier2_durable_index_fallback_when_per_pid_missing(self):
        idx = pl.DurablePlacementIndex(self.index_path)
        win: pl.KittyWindow = {"id": 24, "title": "nixos · clud", "session": sample_session("/home/niteris/dev/nixos", token="tok-nix")}
        idx.record(win, {"output": "HDMI-A-1", "desktops": ["Desktop_2"], "desktopNames": ["NixOS & Hermes"]})
        idx.save()

        reloaded = pl.DurablePlacementIndex(self.index_path)
        place, src = pl.resolve_window_placement(win, {}, reloaded, {}, DESKTOPS)
        self.assertEqual(src, "durable-index")
        assert place is not None
        self.assertEqual(place.get("desktops"), ["Desktop_2"])
        self.assertEqual(place.get("desktopNames"), ["NixOS & Hermes"])

    def test_tier3_clud_hint_fallback(self):
        win: pl.KittyWindow = {"id": 9, "title": "soldr2", "session": sample_session("/home/niteris/dev/forge-ci/soldr2", token="tok-s2")}
        clud_hints: dict[str, pl.CludHint] = {
            "tok-s2": {
                "desktop_id": "ded11591-20df-4d2e-a09a-bf28be4b4a1b",
                "desktop_name": "Soldr/Zccache",
                "output_name": "HDMI-A-1",
            }
        }
        place, src = pl.resolve_window_placement(win, {}, pl.DurablePlacementIndex(self.index_path), clud_hints, DESKTOPS)
        self.assertEqual(src, "clud-hint")
        assert place is not None
        self.assertEqual(place.get("desktops"), ["ded11591-20df-4d2e-a09a-bf28be4b4a1b"])
        self.assertEqual(place.get("desktopNames"), ["Soldr/Zccache"])
        self.assertEqual(place.get("output"), "HDMI-A-1")

    def test_tier4_cwd_to_existing_desktop_mapping(self):
        cases = [
            ("/home/niteris/dev/fastled", "Desktop_5", "FastLED"),
            ("/home/niteris/dev/nixos", "Desktop_2", "NixOS & Hermes"),
            ("/home/niteris/dev/twp2", "Desktop_3", "TWP"),
            ("/home/niteris/dev/clud5", "Desktop_4", "Clud"),
            ("/home/niteris/dev/forge-ci/soldr5", "ded11591-20df-4d2e-a09a-bf28be4b4a1b", "Soldr/Zccache"),
            ("/home/niteris/dev/forge-ci", "d6a86b34-8044-4930-b559-afea20b8f7c3", "forge-ci"),
            ("/home/niteris/dev/obs-rust", "Desktop_9", "obs-rust"),
            ("/home/niteris/dev/zachvorhies_com", "Desktop_6", "zach vorhies"),
            ("/home/niteris/dev/talos-hq/hermes-slim", "e5104a9a-ca6e-435c-aed7-e0829f0b8ff1", "Hermes"),
        ]
        idx = pl.DurablePlacementIndex(self.index_path)
        for cwd, expected_id, expected_name in cases:
            win: pl.KittyWindow = {"id": 1, "title": "x", "session": sample_session(cwd, token="tok-x")}
            place, src = pl.resolve_window_placement(win, {}, idx, {}, DESKTOPS)
            self.assertEqual(src, "cwd-map", cwd)
            assert place is not None, cwd
            self.assertEqual(place.get("desktops"), [expected_id], cwd)
            self.assertEqual(place.get("desktopNames"), [expected_name], cwd)

    def test_tier5_dedicated_desktop_for_unmapped_clud_repo(self):
        win: pl.KittyWindow = {"id": 30, "title": "brand-new-app", "session": sample_session("/home/niteris/dev/brand-new-app", token="tok-new")}
        place, src = pl.resolve_window_placement(win, {}, pl.DurablePlacementIndex(self.index_path), {}, DESKTOPS)
        self.assertEqual(src, "dedicated-desktop")
        assert place is not None
        self.assertEqual(place.get("createDesktopName"), "brand-new-app")

    def test_non_clud_home_shell_remains_unplaced_when_no_history(self):
        win: pl.KittyWindow = {"id": 1, "title": "~", "session": "new_tab\ncd /home/niteris\nlaunch 'kitty-unserialize-data={\"id\": 1}'\n"}
        place, src = pl.resolve_window_placement(win, {}, pl.DurablePlacementIndex(self.index_path), {}, DESKTOPS)
        self.assertIsNone(place)
        self.assertEqual(src, "unplaced")

    def test_build_clud_hint_updates(self):
        wins: list[pl.KittyWindow] = [{"id": 10, "title": "fastled", "session": sample_session("/home/niteris/dev/fastled", token="tok-f")}]
        places: dict[str, pl.Place] = {"10": {"output": "HDMI-A-1", "desktops": ["Desktop_5"], "desktopNames": ["FastLED"]}}
        updates = pl.build_clud_hint_updates(wins, places, {"Desktop_5": "FastLED"})
        self.assertEqual(len(updates), 1)
        self.assertEqual(updates[0]["token"], "tok-f")
        self.assertEqual(updates[0].get("desktop_id"), "Desktop_5")
        self.assertEqual(updates[0].get("desktop_name"), "FastLED")
        self.assertEqual(updates[0].get("output_name"), "HDMI-A-1")
        self.assertEqual(updates[0]["os_window_id"], "10")


if __name__ == "__main__":
    unittest.main()
