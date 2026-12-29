"""Golden-verdict regression for the L1 engine — the documented results must not silently drift.

Reads the cached DuckDB corpus read-only (no network). Skips gracefully if the corpus or a specific
article is absent, so the suite still runs on a fresh checkout without the ~350 MB DB.
"""
import unittest

import duckdb

from wikidrift import config, drift


@unittest.skipUnless(config.DB.exists(), "provenance.duckdb corpus not present")
class GoldenVerdicts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.con = duckdb.connect(str(config.DB), read_only=True)
        cls.present = {r[0] for r in cls.con.execute(
            "SELECT article FROM rsnap GROUP BY article HAVING count(distinct snap_rev) >= 3").fetchall()}

    @classmethod
    def tearDownClass(cls):
        cls.con.close()

    def _verdict(self, article):
        if article not in self.present:
            self.skipTest(f"{article} not in corpus")
        return drift.verdict_dict(self.con, article)

    def test_zionism_is_the_canonical_pivot(self):
        result = self._verdict("Zionism")
        self.assertEqual(result["verdict"], "PIVOT?")
        # The corpus changes. Exact mass is checked on the fixed SynthPivot fixture.
        self.assertGreater(result["top_mass"], 0)
        self.assertEqual(result["episodes"][0]["pwr_mass"], result["top_mass"])

    def test_photosynthesis_control_preserves_sub_legacy_floor_anomaly(self):
        self.assertEqual(self._verdict("Photosynthesis")["verdict"], "PIVOT?")

    def test_nakba_is_healthy_born_framed(self):
        # grown by addition, no removal-retrofit -> L1 correctly reads HEALTHY (L5 catches its framing)
        self.assertEqual(self._verdict("Nakba")["verdict"], "HEALTHY")

    def test_naliboki_local_ingest_is_healthy(self):
        # also guards the local wikiwho_rs ingestion path end-to-end
        self.assertEqual(self._verdict("Naliboki massacre")["verdict"], "HEALTHY")

    def test_water_pivot_is_old_and_not_demoted_by_age(self):
        # Water sits near the episode thresholds and can flip between tiny-PIVOT? and HEALTHY as the
        # cached corpus is refreshed. Guardrail: never classify it as sustained CREEP solely by age.
        self.assertIn(self._verdict("Water")["verdict"], {"PIVOT?", "HEALTHY"})


if __name__ == "__main__":
    unittest.main()
