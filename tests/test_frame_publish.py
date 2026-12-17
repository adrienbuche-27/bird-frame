"""A station renders the frame for a frame Pi without a browser (Pi Zero W):
publish_dir on the station, image_url + image_signature_url on the frame Pi."""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import stat
import tempfile
import unittest
from unittest import mock

from PIL import Image

ROOT = pathlib.Path(__file__).resolve().parents[1]
CROW = {"sci": "Corvus brachyrhynchos", "com": "American Crow", "n": 20}


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.display = load("publish_display", "frame/display.py")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = pathlib.Path(temp.name)
        self.folder = self.tmp / "Extracted" / "frame"

    def station_cfg(self, **extra):
        return dict(self.display.DEFAULTS, shoot=True, base_url="http://localhost",
                    publish_dir=str(self.folder), state=str(self.tmp / "state.json"),
                    cache=str(self.tmp), **extra)

    def test_publish_writes_image_then_signature(self):
        order = []
        real_replace = os.replace

        def replace(src, dst):
            order.append(os.path.basename(dst))
            return real_replace(src, dst)

        img = Image.new("RGB", (600, 800), (240, 236, 225))
        with mock.patch.object(self.display.os, "replace", side_effect=replace):
            sig = self.display.publish_frame(str(self.folder), img, "abc123", 1_700_000_000)
        self.assertEqual(sig, "abc123")
        self.assertEqual(order, ["frame.png", "frame.json"])  # a new signature always finds its image
        meta = json.loads((self.folder / "frame.json").read_text())
        self.assertEqual(meta["signature"], "abc123")
        self.assertEqual((meta["width"], meta["height"]), (600, 800))
        with Image.open(self.folder / "frame.png") as png:
            self.assertEqual(png.size, (600, 800))
        for name in ("frame.png", "frame.json"):
            self.assertEqual(stat.S_IMODE((self.folder / name).stat().st_mode), 0o644)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["frame.json", "frame.png"])

    def test_publish_without_species_signs_the_pixels(self):
        a = self.display.publish_frame(str(self.folder), Image.new("RGB", (4, 4), "white"), None, 0)
        b = self.display.publish_frame(str(self.folder), Image.new("RGB", (4, 4), "black"), None, 0)
        self.assertTrue(a.startswith("png:"))
        self.assertNotEqual(a, b)

    def test_station_run_publishes_instead_of_driving_a_panel(self):
        d = self.display
        shot = Image.new("RGB", (600, 800), (240, 236, 225))

        def obtain(cfg, species, *, capture=None, dims=None):
            capture["species"] = [CROW]
            return shot

        with mock.patch.object(d, "art_index", return_value=None), \
                mock.patch.object(d, "fetch_species", return_value=[CROW]), \
                mock.patch.object(d, "obtain_image", side_effect=obtain), \
                mock.patch.object(d, "mat_and_center") as layout, \
                mock.patch.object(d, "push_panel") as push, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            d.run(self.station_cfg())
        push.assert_not_called()
        layout.assert_not_called()  # layout belongs to the frame Pi and its panel
        self.assertIn("frame published", out.getvalue())
        sig = d.signature([CROW], d.signature_scope(self.station_cfg(), [CROW], None))
        self.assertEqual(json.loads((self.folder / "frame.json").read_text())["signature"], sig)
        self.assertEqual(d.load_state(str(self.tmp / "state.json"))["signature"], sig)

        # Same birds next time: nothing is captured or rewritten.
        before = (self.folder / "frame.png").stat().st_mtime_ns
        with mock.patch.object(d, "art_index", return_value=None), \
                mock.patch.object(d, "fetch_species", return_value=[CROW]), \
                mock.patch.object(d, "obtain_image") as obtain_again, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            d.run(self.station_cfg())
        obtain_again.assert_not_called()
        self.assertIn("no change", out.getvalue())
        self.assertEqual((self.folder / "frame.png").stat().st_mtime_ns, before)

    def test_missing_publication_is_rendered_again(self):
        d = self.display
        d.save_state(str(self.tmp / "state.json"), d.signature([CROW], ""), 10**10)  # same birds, no heal due
        with mock.patch.object(d, "art_index", return_value=None), \
                mock.patch.object(d, "fetch_species", return_value=[CROW]), \
                mock.patch.object(d, "obtain_image", return_value=Image.new("RGB", (4, 4))) as obtain, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            d.run(self.station_cfg())
        obtain.assert_called_once()
        self.assertIn("frame published", out.getvalue())
        self.assertTrue((self.folder / "frame.json").exists())

    def test_failed_publish_keeps_the_previous_state(self):
        d = self.display
        with mock.patch.object(d, "art_index", return_value=None), \
                mock.patch.object(d, "fetch_species", return_value=[CROW]), \
                mock.patch.object(d, "obtain_image", return_value=Image.new("RGB", (4, 4))), \
                mock.patch.object(d, "publish_frame", side_effect=OSError("disk full")), \
                contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
            d.run(self.station_cfg())
        self.assertIn("could not publish", err.getvalue())
        self.assertFalse((self.tmp / "state.json").exists())

    def test_capture_scale_reaches_the_browser(self):
        d = self.display
        calls = []
        fake = mock.Mock(shoot=lambda *a, **kw: calls.append(kw))
        with mock.patch.dict("sys.modules", {"shoot": fake}), mock.patch.object(d.Image, "open"):
            d.obtain_image(self.station_cfg(shoot_dsf=1), [CROW], capture={})
            d.obtain_image(self.station_cfg(), [CROW], capture={})
        self.assertEqual([c["dsf"] for c in calls], [1, 2])


class FollowStationTests(unittest.TestCase):
    def setUp(self):
        self.display = load("follow_display", "frame/display.py")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = pathlib.Path(temp.name)
        self.cfg = dict(self.display.DEFAULTS, shoot=False, base_url="http://station.local",
                        image_url="http://station.local/frame/frame.png",
                        image_signature_url="http://station.local/frame/frame.json",
                        state=str(self.tmp / "state.json"), cache=str(self.tmp))

    def body(self, payload):
        return contextlib.nullcontext(io.BytesIO(json.dumps(payload).encode()))

    def test_published_signature_is_validated(self):
        d = self.display
        with mock.patch.object(d.urllib.request, "urlopen", return_value=self.body({"signature": "ab12|x"})) as get:
            self.assertEqual(d.fetch_published_signature("http://s/frame/frame.json", 5, "Basic a"), "ab12|x")
        self.assertEqual(get.call_args.args[0].get_header("Authorization"), "Basic a")
        for bad in ({}, {"signature": ""}, {"signature": 7}, {"signature": "a b"}, ["x"]):
            with self.subTest(bad=bad), \
                    mock.patch.object(d.urllib.request, "urlopen", return_value=self.body(bad)), \
                    self.assertRaises(ValueError):
                d.fetch_published_signature("http://s/frame/frame.json", 5)

    def run_frame(self, sig, push=None):
        d = self.display
        push = push or mock.Mock()
        with mock.patch.object(d, "fetch_published_signature", return_value=sig) as fetch_sig, \
                mock.patch.object(d, "fetch_species") as fetch_species, \
                mock.patch.object(d, "get_image", return_value=Image.new("RGB", (600, 800), "white")) as get, \
                mock.patch.object(d, "push_panel", push), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            d.run(self.cfg)
        fetch_species.assert_not_called()  # the station's window, not this Pi's
        fetch_sig.assert_called_once_with("http://station.local/frame/frame.json", self.cfg["timeout"], None)
        return get, push, out.getvalue()

    def test_frame_redraws_only_when_the_station_signature_changes(self):
        get, push, out = self.run_frame("one")
        self.assertEqual(get.call_count, 1)
        self.assertEqual(push.call_count, 1)
        self.assertIn("panel updated", out)
        # The image was laid out for this frame's panel, as for any image_url.
        self.assertEqual(push.call_args.args[0].size, (self.display.PANEL_W, self.display.PANEL_H))

        get, push, out = self.run_frame("one")
        get.assert_not_called()
        push.assert_not_called()
        self.assertIn("no change", out)

        get, push, _ = self.run_frame("two")
        self.assertEqual(push.call_count, 1)
        self.assertEqual(self.display.load_state(self.cfg["state"])["signature"], "two")

    def test_unreachable_station_keeps_the_panel(self):
        d = self.display
        self.run_frame("one")
        with mock.patch.object(d, "fetch_published_signature", side_effect=OSError("down")), \
                mock.patch.object(d, "push_panel") as push, \
                contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()) as out:
            d.run(self.cfg)
        push.assert_not_called()
        self.assertIn("no change", out.getvalue())


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.contract = load("publish_contract", "frame/config_contract.py")
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = pathlib.Path(temp.name) / "config.toml"

    def verify(self, text, mode, **kw):
        self.path.write_text(text, encoding="utf-8")
        return self.contract.verify(self.path, mode, **kw)

    def test_publish_config(self):
        good = 'base_url = "http://localhost"\nshoot = true\npublish_dir = "/home/x/BirdSongs/Extracted/frame"\n'
        self.assertTrue(self.verify(good, "publish"))
        self.assertFalse(self.verify(good, "local"))
        self.assertFalse(self.verify(good.replace("shoot = true", "shoot = false"), "publish"))
        self.assertFalse(self.verify('base_url = "http://localhost"\nshoot = true\n', "publish"))
        self.assertFalse(self.verify(good + 'image_url = "http://x/f.png"\n', "publish"))


if __name__ == "__main__":
    unittest.main()
