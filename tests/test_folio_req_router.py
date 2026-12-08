import unittest

from rarebook_paste_ab.folio_req_router.contracts import ConserveRequest
from rarebook_paste_ab.folio_req_router.service import FolioReqRouterService


class TestFolioReqRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.router = FolioReqRouterService(default_total_slots=1000)

    def test_clean_request_normalizes_and_hashes_deterministically(self) -> None:
        req = ConserveRequest(
            request_id="REQ-100",
            restorer_id="LIN",
            folio_batch="MING-01",
            paper_fiber="bamboo",
            leaf_gsm=28.0,
            starch_pct=10.5,
            alum_ratio=0.01,
            ambient_rh_pct=55.0,
        )
        layers = [
            {"layer_id": "paste_viscosity_layer", "salt": "s1", "total_slots": 1000},
            {"layer_id": "drying_press_layer", "salt": "s2", "total_slots": 1000},
        ]
        res1 = self.router.normalize_and_hash(req, layers=layers)
        res2 = self.router.normalize_and_hash(req, layers=layers)
        self.assertTrue(res1.valid)
        self.assertIsNotNone(res1.profile)
        self.assertEqual(res1.request_digest, res2.request_digest)
        self.assertEqual(
            res1.layer_tokens["paste_viscosity_layer"].slot_index,
            res2.layer_tokens["paste_viscosity_layer"].slot_index,
        )
        self.assertNotEqual(
            res1.layer_tokens["paste_viscosity_layer"].digest_hex,
            res1.layer_tokens["drying_press_layer"].digest_hex,
        )

    def test_strips_bom_zero_width_emoji_and_fullwidth_digits(self) -> None:
        req = ConserveRequest(
            request_id="\ufeffREQ-DIRTY-01\u200b",
            restorer_id="ZHOU\u00a0",
            folio_batch="SONG-09\u200c",
            paper_fiber="KOZO\u200d",
            leaf_gsm="２４.５",
            starch_pct="９.５％",
            alum_ratio="0.012",
            ambient_rh_pct="52.0%",
            note="📜 宋刻皮纸托裱",
        )
        res = self.router.normalize_and_hash(req)
        self.assertTrue(res.valid)
        assert res.profile is not None
        self.assertEqual(res.profile.request_id, "REQ-DIRTY-01")
        self.assertEqual(res.profile.paper_fiber, "kozo")
        self.assertAlmostEqual(res.profile.leaf_gsm, 24.5)
        self.assertAlmostEqual(res.profile.starch_pct, 9.5)
        self.assertNotIn("📜", res.profile.sanitized_note)
        self.assertIn("request_id", res.profile.dirty_fields)

    def test_rejects_nan_and_unsupported_fiber(self) -> None:
        req = ConserveRequest(
            request_id="REQ-BAD",
            restorer_id="CHEN",
            folio_batch="B-01",
            paper_fiber="wood_pulp",
            leaf_gsm=25.0,
            starch_pct="NaN",
        )
        res = self.router.normalize_and_hash(req)
        self.assertFalse(res.valid)
        codes = {issue.code for issue in res.issues}
        self.assertIn("UNSUPPORTED_FIBER", codes)
        self.assertIn("NON_FINITE_NUMBER", codes)

    def test_rejects_boolean_and_out_of_range_scalars(self) -> None:
        req = ConserveRequest(
            request_id="REQ-RANGE",
            restorer_id="CHEN",
            folio_batch="B-02",
            paper_fiber="hemp",
            leaf_gsm=True,
            starch_pct=85.0,
            alum_ratio=0.5,
        )
        res = self.router.normalize_and_hash(req)
        self.assertFalse(res.valid)
        codes = {issue.code for issue in res.issues}
        self.assertIn("INVALID_BOOLEAN", codes)
        self.assertIn("STARCH_OUT_OF_RANGE", codes)
        self.assertIn("ALUM_OUT_OF_RANGE", codes)

    def test_maps_chinese_fiber_aliases_and_high_alum_warning(self) -> None:
        req = ConserveRequest(
            request_id="REQ-ALIAS",
            restorer_id="WU",
            folio_batch="QING-03",
            paper_fiber="竹纸",
            leaf_gsm=32.0,
            starch_pct=11.0,
            alum_ratio=0.05,
        )
        res = self.router.normalize_and_hash(req)
        self.assertTrue(res.valid)
        assert res.profile is not None
        self.assertEqual(res.profile.paper_fiber, "bamboo")
        codes = {issue.code for issue in res.issues}
        self.assertIn("HIGH_ALUM_CAUTION", codes)

    def test_rejects_non_positive_slot_counts(self) -> None:
        with self.assertRaises(ValueError):
            FolioReqRouterService(default_total_slots=0)
        with self.assertRaises(ValueError):
            self.router.compute_layer_token("subj", "layer_a", total_slots=-5)
