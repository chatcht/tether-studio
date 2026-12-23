import subprocess
import unittest

from app.retouch import (
    PRIMARY_EDITOR,
    apply_deterministic,
    apply_fidelity_gate,
    blank_qc,
    build_edit_prompt,
    decode_message_image,
    generative_needed,
    normalize_settings,
    pipeline_public,
    review_status,
    route_editors,
    settings_key,
    validate_plan,
    validate_qc,
)


def _jpeg(color: str, size: str = "64x64") -> bytes:
    result = subprocess.run(
        ["magick", "-size", size, f"xc:{color}", "jpeg:-"],
        capture_output=True,
        check=True,
        timeout=20,
    )
    return result.stdout


PLAN = {
    "needs_editing": True,
    "overall_severity": "minor",
    "exposure": {"action": "adjust", "notes": "A little dark."},
    "white_balance": {"action": "adjust", "notes": ""},
    "skin_retouch": {"needed": False, "notes": ""},
    "garment_cleanup": {"needed": True, "notes": "Lint on the sleeve."},
    "background_cleanup": {"needed": False, "notes": ""},
    "texture_protection": ["velour pile"],
    "protected_details": ["the hem"],
    "recommended_edits": ["Lift the exposure.", "Pick the lint off the sleeve."],
    "requires_human_review": False,
}


class RetouchPlanTests(unittest.TestCase):
    def test_plan_accepts_the_schema(self):
        plan = validate_plan(PLAN)
        self.assertTrue(plan["garment_cleanup"]["needed"])
        self.assertEqual(plan["exposure"]["action"], "adjust")

    def test_plan_rejects_a_missing_severity(self):
        broken = dict(PLAN)
        broken["overall_severity"] = ""
        with self.assertRaises(ValueError):
            validate_plan(broken)

    def test_exposure_only_skips_the_image_model(self):
        plan = validate_plan(PLAN)
        plan["garment_cleanup"]["needed"] = False
        plan["recommended_edits"] = ["Lift the exposure."]
        settings = normalize_settings({})
        self.assertFalse(generative_needed(plan, settings))

    def test_lint_uses_the_image_model(self):
        self.assertTrue(generative_needed(validate_plan(PLAN), normalize_settings({})))

    def test_a_studio_note_is_required_even_when_the_plan_is_quiet(self):
        plan = validate_plan(PLAN)
        plan["needs_editing"] = False
        plan["garment_cleanup"]["needed"] = False
        plan["exposure"]["action"] = "none"
        plan["white_balance"]["action"] = "none"
        plan["recommended_edits"] = []
        settings = normalize_settings({"notes": "remove glasses"})
        self.assertTrue(generative_needed(plan, settings))
        prompt = build_edit_prompt(plan, settings, reference=False)
        self.assertTrue(prompt.startswith("Required change: remove glasses"))
        self.assertIn("The edit is wrong if this change is missing.", prompt)
        self.assertTrue(prompt.rstrip().endswith("The edit is wrong if this change is missing. Change nothing beyond this instruction and the retouch below."))

    def test_prompt_adds_garment_work_and_leaves_the_background(self):
        prompt = build_edit_prompt(validate_plan(PLAN), normalize_settings({}), reference=False)
        self.assertIn("Do not create a reimagined version.", prompt)
        self.assertIn("loose lint", prompt)
        self.assertNotIn("#FFFFFF", prompt)
        self.assertIn("Leave these untouched: the hem", prompt)

    def test_background_instruction_is_added_only_when_needed(self):
        plan = validate_plan(PLAN)
        quiet = build_edit_prompt(plan, normalize_settings({}), reference=False)
        plan["background_cleanup"]["needed"] = True
        loud = build_edit_prompt(plan, normalize_settings({}), reference=False)
        self.assertNotIn("Do not replace the background.", quiet)
        self.assertIn("Do not replace the background.", loud)

    def test_catalog_consistency_matches_the_finished_frame(self):
        plan = validate_plan(PLAN)
        plan["needs_editing"] = False
        plan["garment_cleanup"]["needed"] = False
        plan["exposure"]["action"] = "none"
        plan["white_balance"]["action"] = "none"
        plan["recommended_edits"] = []
        settings = normalize_settings({"catalog": True, "referenceKind": "oneshot", "referenceId": "a" * 16})
        self.assertTrue(generative_needed(plan, settings))
        prompt = build_edit_prompt(plan, settings, reference=True)
        self.assertIn("Fit this model's posture, pose, and facial expression", prompt)
        self.assertIn("Remove accessories that are not the garment", prompt)
        self.assertTrue(prompt.rstrip().endswith("or if one of those accessories is still on."))
        first = build_edit_prompt(plan, normalize_settings({"catalog": True}), reference=False)
        self.assertIn("This frame sets the catalog.", first)
        self.assertTrue(generative_needed(plan, normalize_settings({"catalog": True})))

    def test_model_estimates_use_the_catalog_rates(self):
        public = pipeline_public()
        estimates = public["estimates"]
        self.assertEqual(estimates["automatic"], estimates["google/gemini-3.1-flash-image"])
        self.assertGreater(estimates["google/gemini-3-pro-image"], estimates["automatic"])
        self.assertEqual([item["id"] for item in public["editors"]], ["automatic", "google/gemini-3.1-flash-image", "openai/gpt-5.4-image-2", "google/gemini-3-pro-image"])
        self.assertIn("about $", public["editors"][0]["name"])

    def test_automatic_route_starts_with_nano_banana(self):
        self.assertEqual(route_editors("automatic")[0], PRIMARY_EDITOR)

    def test_missing_catalog_models_are_refused(self):
        with self.assertRaises(ValueError):
            normalize_settings({"editor": "krea/k3-edit"})

    def test_same_settings_share_a_key(self):
        settings = normalize_settings({"notes": "Keep the hem."})
        self.assertEqual(settings_key("abc", settings), settings_key("abc", settings))
        other = normalize_settings({"notes": "Change the hem."})
        self.assertNotEqual(settings_key("abc", settings), settings_key("abc", other))

    def test_dark_cast_gets_a_repeatable_correction(self):
        blob = _jpeg("rgb(30,30,80)")
        corrected, applied = apply_deterministic(blob, validate_plan(PLAN), normalize_settings({}))
        self.assertIn("exposure", applied)
        self.assertIn("white balance", applied)
        self.assertTrue(corrected.startswith(b"\xff\xd8\xff"))

    def test_a_smaller_edit_goes_to_review(self):
        report = apply_fidelity_gate(blank_qc(), normalize_settings({}), _jpeg("gray", "80x80"), _jpeg("gray", "40x40"))
        self.assertEqual(report["recommendation"], "manual_review")
        self.assertTrue(report["issues"])

    def test_human_review_flag_wins(self):
        plan = validate_plan(PLAN)
        plan["requires_human_review"] = True
        self.assertEqual(review_status(plan, blank_qc()), "manual_review")

    def test_qc_schema(self):
        report = validate_qc({
            "passed": True,
            "identity_preserved": True,
            "garment_geometry_preserved": True,
            "garment_details_preserved": True,
            "product_color_preserved": True,
            "texture_preserved": True,
            "composition_preserved": True,
            "issues": [],
            "recommendation": "approve",
        })
        self.assertEqual(report["recommendation"], "approve")

    def test_message_image_decodes(self):
        blob = decode_message_image({"images": [{"image_url": {"url": "data:image/jpeg;base64,YQ=="}}]})
        self.assertEqual(blob, b"a")


if __name__ == "__main__":
    unittest.main()
