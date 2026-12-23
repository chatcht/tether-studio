import json
import tempfile
import unittest
from pathlib import Path

from app.image_pipeline.benchmark import SCENES, write_benchmark
from app.image_pipeline.batch import run_batch
from app.image_pipeline.classification import classify_image
from app.image_pipeline.errors import PipelineError
from app.image_pipeline.geometry import plan
from app.image_pipeline.paths import set_root
from app.image_pipeline.presets import get_preset
from app.image_pipeline.raster import draw_scene, magick, paint_white_ground, pixel, run
from app.image_pipeline.schema import directive_for, sanitize
from app.image_pipeline.settings import default_settings, load_settings, save_settings
from app.image_pipeline.pipeline import process_bytes
from app.image_pipeline.segmentation import measure
from app.normalize import decide, publish, reprocess


EXAMPLE = {
    "classification": {
        "category": "apparel_bottoms",
        "composition": "waist_down_model",
        "image_role": "primary",
        "has_person": True,
        "is_detail": False,
        "confidence": 0.97,
    },
    "background": {"type": "uniform_gray", "preserve": True},
    "normalization": {
        "action": "resize_reposition",
        "preset": "modeled_bottoms",
        "target_height_fraction": 0.86,
        "horizontal_anchor": "center",
        "vertical_anchor": "top",
        "preserve_crop": True,
    },
    "constraints": {
        "preserve_product_geometry": True,
        "preserve_product_color": True,
        "allow_subject_regeneration": False,
        "allow_outpainting": False,
    },
    "requires_review": False,
}


class NormalizeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._bench = tempfile.TemporaryDirectory()
        cls.bench = Path(cls._bench.name)
        write_benchmark(cls.bench)
        cls.files = {scene["name"]: cls.bench / f"{scene['name']}.png" for scene in SCENES}

    @classmethod
    def tearDownClass(cls):
        cls._bench.cleanup()

    def setUp(self):
        self._jobs = tempfile.TemporaryDirectory()
        set_root(self._jobs.name)
        self.settings = default_settings()
        self.settings["quality"] = 100

    def tearDown(self):
        set_root(None)
        self._jobs.cleanup()

    def test_the_example_directive_is_accepted(self):
        directive = sanitize(EXAMPLE, self.settings)
        self.assertEqual(directive["normalization"]["preset"], "waist_down_model")
        self.assertEqual(directive["normalization"]["target_height_fraction"], 0.86)
        self.assertFalse(directive["constraints"]["allow_subject_regeneration"])
        self.assertFalse(directive["requires_review"])
        self.assertEqual(directive["classification"]["composition"], "waist_down_model")

    def test_detail_and_regeneration_are_corrected(self):
        raw = directive_for("neck_down_tops", self.settings)
        raw["classification"]["is_detail"] = True
        raw["normalization"]["action"] = "resize_reposition"
        raw["constraints"]["allow_subject_regeneration"] = True
        raw["constraints"]["preserve_product_geometry"] = False
        fixed = sanitize(raw, self.settings)
        self.assertEqual(fixed["normalization"]["preset"], "detail_macro")
        self.assertEqual(fixed["normalization"]["action"], "preserve")
        self.assertFalse(fixed["constraints"]["allow_subject_regeneration"])
        self.assertTrue(fixed["constraints"]["preserve_product_geometry"])
        self.assertTrue(fixed["requires_review"])

    def test_a_neck_down_crop_fills_the_frame(self):
        preset = get_preset(self.settings, "neck_down_tops")
        placed = plan(1600, 1600, {"x": 435, "y": 68, "w": 730, "h": 1532}, preset, 1200, 1600, 2)
        self.assertEqual(placed["limited_by"], "frame")
        self.assertEqual(placed["offset_y"], 0)
        self.assertGreaterEqual(placed["offset_y"] + placed["scaled_h"], 1600)
        tall = plan(600, 900, {"x": 0, "y": 114, "w": 600, "h": 775}, preset, 1200, 1600, 2)
        self.assertEqual(tall["limited_by"], "frame")
        self.assertEqual(tall["offset_y"], 0)
        self.assertGreaterEqual(tall["offset_y"] + tall["scaled_h"], 1600)

    def test_a_wide_product_keeps_its_aspect_inside_the_margins(self):
        preset = get_preset(self.settings, "full_body_model")
        placed = plan(2000, 800, {"x": 50, "y": 40, "w": 1900, "h": 700}, preset, 1200, 1600, 4)
        self.assertEqual(placed["limited_by"], "margin")
        self.assertFalse(placed["clipped_subject"])
        source_aspect = 1900 / 700
        output = placed["subject_output"]
        self.assertAlmostEqual(source_aspect, output["w"] / output["h"], places=2)
        self.assertLess(placed["height_fraction"], 0.88)

    def test_benchmark_compositions_share_a_scale_inside_each_class(self):
        tight = self._run("full-body-tight")
        loose = self._run("full-body-loose")
        white = self._run("full-body-white")
        for job in (tight, loose, white):
            self.assertEqual(job["state"], "approved", job.get("qa"))
            self.assertAlmostEqual(job["qa"]["measured_fraction"], 0.88, delta=0.03, msg=job["filename"])
            self.assertAlmostEqual(job["qa"]["measurements"]["top_fraction"], 0.04, delta=0.02, msg=job["filename"])
            self.assertEqual(job["method"], "geometric")
        self.assertAlmostEqual(tight["qa"]["measured_fraction"], loose["qa"]["measured_fraction"], delta=0.02)

        pants = self._run("waist-down")
        self.assertAlmostEqual(pants["qa"]["measured_fraction"], 0.86, delta=0.03, msg=pants.get("qa"))
        top = self._run("neck-down-top")
        self.assertAlmostEqual(top["qa"]["measured_fraction"], 0.80, delta=0.03, msg=top.get("qa"))
        flat = self._run("flat-garment")
        self.assertAlmostEqual(flat["qa"]["measured_fraction"], 0.82, delta=0.03, msg=flat.get("qa"))
        bag = self._run("bag-with-strap")
        self.assertGreater(bag["qa"]["measured_fraction"], 0.68, bag.get("qa"))
        self.assertAlmostEqual(bag["qa"]["measured_fraction"], 0.72, delta=0.04)
        shoe = self._run("footwear")
        self.assertEqual(shoe["method"], "white")
        self.assertAlmostEqual(shoe["qa"]["measured_fraction"], 0.75, delta=0.03)
        self.assertGreater(min(pixel(self._output(shoe), 4, 4)), 250)
        ring = self._run("ring")
        self.assertAlmostEqual(ring["qa"]["measured_fraction"], 0.50, delta=0.03)
        necklace = self._run("necklace")
        self.assertAlmostEqual(necklace["qa"]["measured_fraction"], 0.75, delta=0.03)

        detail = self._run("detail-buckle")
        self.assertEqual(detail["state"], "approved", detail.get("qa"))
        self.assertEqual(detail["method"], "preserve")
        self.assertLess(detail["qa"]["measurements"]["width_fraction"], 0.35)
        editorial = self._run("editorial-left")
        self.assertEqual(editorial["state"], "approved", editorial.get("qa"))
        self.assertLess(editorial["qa"]["measurements"]["center_x_fraction"], 0.35)
        self.assertLess(editorial["qa"]["measurements"]["height_fraction"], 0.5)

        white_pixel = pixel(self._output(white), 1, 1)
        gray_pixel = pixel(self._output(tight), 1, 1)
        self.assertGreater(white_pixel[0], 230)
        self.assertLess(gray_pixel[0], 230)

    def test_a_transparent_png_keeps_a_light_ground(self):
        path = Path(self._jobs.name) / "clear.png"
        run(
            [
                magick(),
                "-size",
                "400x500",
                "xc:none",
                "-fill",
                "#111111",
                "-draw",
                "rectangle 120,80 280,400",
                str(path),
            ]
        )
        job = process_bytes(
            path.read_bytes(),
            "clear.png",
            {"title": "clear", "vendor": "Tether Studio"},
            self.settings,
            directive=directive_for("flat_garment", self.settings),
            offline=True,
        )
        self.assertNotEqual(job["state"], "failed", job.get("error"))
        ground = job["measurements"]["background_color"]
        self.assertGreater(min(ground), 200, ground)
        corner = pixel(self._output(job), 4, 4)
        self.assertGreater(min(corner), 200, corner)

    def test_a_thin_handle_does_not_set_the_bag_width(self):
        found = measure(self.files["bag-with-strap"], trim=True)
        self.assertLess(found["core_bbox"]["w"], found["bbox"]["w"] - 40)

    def test_the_same_photo_and_settings_are_not_rendered_twice(self):
        first = self._run("footwear")
        blob = self.files["footwear"].read_bytes()
        second = process_bytes(
            blob,
            "footwear.png",
            {"title": "footwear", "vendor": "Tether Studio"},
            self.settings,
            directive=directive_for("footwear", self.settings),
            offline=True,
        )
        self.assertEqual(first["id"], second["id"])
        outputs = list(Path(self._jobs.name).glob("outputs/*"))
        self.assertEqual(len(outputs), 1)

    def test_reprocess_updates_the_open_photo(self):
        original = self._run("flat-garment")
        again = reprocess(original["id"], "footwear")
        self.assertEqual(original["id"], again["id"])
        self.assertEqual(again["preset"], "footwear")

    def test_a_gradient_ground_stays_one_color_behind_the_shoes(self):
        path = Path(self._jobs.name) / "gradient-shoes.png"
        run(
            [
                magick(),
                "-size",
                "500x500",
                "gradient:#efece6-#c9c4ba",
                "-fill",
                "#1a1a1a",
                "-draw",
                "rectangle 80,140 210,380",
                "-draw",
                "rectangle 290,140 420,380",
                "-fill",
                "#b0a090",
                "-draw",
                "rectangle 100,150 150,190",
                str(path),
            ]
        )
        found = measure(path, trim=True)
        self.assertGreater(found["bbox"]["x"], 40)
        self.assertLess(found["bbox"]["x"] + found["bbox"]["w"], 460)
        self.assertTrue(found["background_separable"])
        preset = get_preset(self.settings, "footwear")
        placed = plan(
            found["source_width"],
            found["source_height"],
            found["core_bbox"],
            preset,
            1200,
            1600,
            2,
        )
        self.assertAlmostEqual(placed["center_x_fraction"], 0.5, delta=0.08)
        self.assertGreater(placed["width_fraction"], 0.45)
        painted = paint_white_ground(path)
        self.assertIsNotNone(painted)
        try:
            self.assertEqual(pixel(painted, 8, 8), (255, 255, 255))
            self.assertLess(max(pixel(painted, 160, 250)), 40)
            leather = pixel(painted, 120, 165)
            self.assertGreater(leather[0], 140)
            self.assertLess(leather[0], 210)
        finally:
            painted.unlink(missing_ok=True)

    def test_a_pair_of_shoes_stays_centered(self):
        path = Path(self._jobs.name) / "pair.png"
        run(
            [
                magick(),
                "-size",
                "1000x1000",
                "xc:white",
                "-fill",
                "#111111",
                "-draw",
                "rectangle 60,120 420,860",
                "-draw",
                "rectangle 560,120 920,860",
                str(path),
            ]
        )
        found = measure(path, trim=True)
        self.assertLess(found["bbox"]["x"], 80)
        self.assertGreater(found["bbox"]["w"], 800)
        preset = get_preset(self.settings, "footwear")
        placed = plan(
            found["source_width"],
            found["source_height"],
            found["core_bbox"],
            preset,
            1200,
            1600,
            2,
        )
        self.assertAlmostEqual(placed["center_x_fraction"], 0.5, delta=0.08)
        self.assertGreater(placed["width_fraction"], 0.65)
        self.assertGreater(placed["offset_x"], -20)

    def test_a_bad_photo_does_not_fail_the_batch(self):
        good = self.files["ring"].read_bytes()
        other = self.files["necklace"].read_bytes()

        def broken(_payload):
            return "not json", 0, 1

        results = run_batch(
            [
                {
                    "blob": good,
                    "filename": "ring.png",
                    "metadata": {"title": "Ring", "vendor": "Tether Studio"},
                    "directive": directive_for("ring_small_jewelry", self.settings),
                },
                {"blob": other, "filename": "necklace.png", "metadata": {"title": "Chain", "vendor": "Tether Studio"}},
            ],
            settings=self.settings,
            offline=True,
            chat=broken,
        )
        self.assertEqual(results[0]["state"], "approved")
        self.assertEqual(results[1]["state"], "failed")
        self.assertEqual(results[1]["error_code"], "invalid_json")

    def test_low_confidence_stays_for_a_person(self):
        job = self._run("full-body-tight", confidence=0.4)
        self.assertEqual(job["state"], "manual_review")
        self.assertTrue(job["directive"]["requires_review"])

    def test_a_rate_limit_is_retried_once(self):
        calls = {"n": 0}
        directive = directive_for("footwear", self.settings)

        def flaky(_payload):
            calls["n"] += 1
            if calls["n"] == 1:
                raise PipelineError("rate_limit", "slow down")
            return json.dumps(directive), 0, 1

        classify_image(self.files["footwear"], {"title": "Shoe"}, self.settings, flaky, retries=2, sleep=lambda _delay: None)
        self.assertEqual(calls["n"], 2)

    def test_rejected_generative_output_keeps_the_geometric_photo(self):
        path = self.bench / "noisy.png"
        draw_scene(
            path,
            900,
            1400,
            "#f4f4f4",
            [(0, 0, 900, 400, "#ffffff"), (0, 400, 900, 400, "#8d8d8d"), (0, 800, 900, 600, "#c8c8c8"), (300, 200, 300, 900, "#151515")],
        )
        directive = directive_for("full_body_model", self.settings, background="environmental")
        directive["normalization"]["action"] = "generative_extend"
        directive["constraints"]["allow_outpainting"] = True
        red = self.bench / "red.png"
        draw_scene(red, 1200, 1600, "#ff0000", [])

        def editor(_path, _settings):
            return red.read_bytes(), 0.2, 5

        def vision(*_args):
            return {"appearance_ok": False, "background_ok": True}

        job = process_bytes(path.read_bytes(), "noisy.png", {"title": "Coat", "vendor": "Tether Studio"}, self.settings, directive=directive, editor=editor, vision=vision, offline=True)
        corner = pixel(self._output(job), 2, 2)
        self.assertLess(corner[0], 220)
        self.assertIn("generative_rejected", job["reasons"])
        self.assertEqual(job["state"], "manual_review")
        self.assertNotEqual(job["method"], "generative")

    def test_publish_waits_for_approval(self):
        job = self._run("ring")
        decide(job["id"], "reject")
        with self.assertRaises(ValueError):
            publish(job["id"], uploader=lambda *_args: "gid")
        decide(job["id"], "approve")
        sent = {}

        def uploader(product_id, content, filename, media_id="", position=None):
            sent["product_id"] = product_id
            sent["size"] = len(content)
            sent["filename"] = filename
            sent["media_id"] = media_id
            sent["position"] = position
            return "gid://shopify/Media/1"

        # The ring scene has no product id, so approval alone is not enough.
        with self.assertRaises(ValueError):
            publish(job["id"], uploader=uploader)
        from app.image_pipeline.storage import update_job

        update_job(job["id"], product_id="gid://shopify/Product/99", state="approved", decision="approved")
        publish(job["id"], uploader=uploader)
        self.assertEqual(sent["product_id"], "gid://shopify/Product/99")
        self.assertGreater(sent["size"], 500)
        self.assertTrue(sent["filename"].endswith(".jpg"))
        self.assertEqual(sent["media_id"], "")

    def test_publish_replaces_the_photo_at_that_index(self):
        from unittest.mock import patch

        from app.image_pipeline.storage import get_job, update_job

        job = self._run("ring")
        update_job(job["id"], product_id="gid://shopify/Product/99", image_index=2, state="approved", decision="approved")
        sent = {}

        def uploader(product_id, content, filename, media_id="", position=None):
            sent["media_id"] = media_id
            sent["position"] = position
            return "gid://shopify/MediaImage/8"

        slots = [
            {"id": "gid://shopify/MediaImage/4", "image": True, "position": 0},
            {"id": "gid://shopify/MediaImage/5", "image": False, "position": 1},
            {"id": "gid://shopify/MediaImage/6", "image": True, "position": 2},
        ]
        with patch("app.normalize._media_slots", return_value=slots):
            publish(job["id"], uploader=uploader)
        self.assertEqual(sent["media_id"], "gid://shopify/MediaImage/6")
        self.assertEqual(sent["position"], 2)
        saved = get_job(job["id"])
        self.assertEqual(saved["shopify_status"], "replaced")
        self.assertEqual(saved["shopify_media_id"], "gid://shopify/MediaImage/8")
        self.assertIn(saved["shopify_url"], ("", "https://admin.shopify.com/store/kqk1uy-ee/products/99"))
        # Empty when SHOPIFY_* unset; enterprise deploys set SHOPIFY_ADMIN_STORE or SHOPIFY_STORE.

    def test_replace_moves_the_new_photo_and_deletes_the_old_one(self):
        from unittest.mock import patch

        from app.normalize import _shopify_replace

        calls = []
        slots = [
            [{"id": "gid://shopify/MediaImage/6", "image": True, "position": 2}],
            [
                {"id": "gid://shopify/MediaImage/6", "image": True, "position": 2},
                {"id": "gid://shopify/MediaImage/8", "image": True, "position": 3},
            ],
        ]

        def graphql(query, variables=None):
            calls.append((query, variables))
            if "productReorderMedia" in query:
                return {"productReorderMedia": {"mediaUserErrors": []}}
            if "productDeleteMedia" in query:
                return {"productDeleteMedia": {"deletedMediaIds": ["gid://shopify/MediaImage/6"], "mediaUserErrors": []}}
            return {"stagedUploadsCreate": {"stagedTargets": [{"url": "https://upload", "resourceUrl": "https://files/new.jpg", "parameters": []}], "userErrors": []}, "productUpdate": {"product": {"id": "gid://shopify/Product/99"}, "userErrors": []}}

        with patch("app.normalize._media_slots", side_effect=slots), patch("app.normalize._shopify_add"), patch("app.shopify.shopify_graphql", graphql):
            fresh = _shopify_replace("gid://shopify/Product/99", b"jpeg", "photo.jpg", "gid://shopify/MediaImage/6", 2)
        self.assertEqual(fresh, "gid://shopify/MediaImage/8")
        reorder = next(variables for query, variables in calls if "productReorderMedia" in query)
        deleted = next(variables for query, variables in calls if "productDeleteMedia" in query)
        self.assertEqual(reorder["moves"], [{"id": "gid://shopify/MediaImage/8", "newPosition": "2"}])
        self.assertEqual(deleted["media"], ["gid://shopify/MediaImage/6"])

    def test_settings_round_trip(self):
        current = load_settings()
        current["max_upscale"] = 1.6
        current["presets"]["bag"]["target_width_fraction"] = 0.7
        saved = save_settings(current)
        self.assertEqual(saved["max_upscale"], 1.6)
        self.assertEqual(load_settings()["presets"]["bag"]["target_width_fraction"], 0.7)
        self.assertEqual(load_settings()["vision_model"], "google/gemini-2.5-flash")

    def _run(self, name, **overrides):
        scene = next(item for item in SCENES if item["name"] == name)
        directive = directive_for(scene["composition"], self.settings, **overrides)
        return process_bytes(
            self.files[name].read_bytes(),
            f"{name}.png",
            {"title": name, "vendor": "Tether Studio"},
            self.settings,
            directive=directive,
            offline=True,
        )

    def _output(self, job):
        return Path(self._jobs.name) / job["output_file"]


if __name__ == "__main__":
    unittest.main()
