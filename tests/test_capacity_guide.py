from dataclasses import replace

from cargowatt.capacity_guide.service import distribution
from cargowatt.model import Candidate, Request, record
from tests.fixture import Base, QUERY, SAMPLE


class TestSignal(Base):
    def setUp(self):
        super().setUp()
        self.publish()
        self.snapshot = self.desk.catalog.read()
        self.query = Request.parse(QUERY)
        self.hit = Candidate('first', record(SAMPLE), 1.0)

    def decision(self, row=None, request=None, stats=None):
        item = self.hit if row is None else replace(self.hit, row=record(row))
        return distribution(self.snapshot, request or self.query, [item], stats or {})

    def test_provenance_count_is_exact(self):
        _, results, info = self.decision()
        self.assertEqual(info.count, 1)
        self.assertEqual(sum(info.origins.values()), 1)
        self.assertEqual(info.mass, round(results[0].signal, 7))

    def test_empty_pool_keeps_finite_mass(self):
        _, entries, summary = distribution(self.snapshot, self.query, [], {})
        self.assertEqual(entries, [])
        self.assertEqual(summary.mass, 0)
        self.assertEqual(summary.fallback, 0)

    def test_bad_signals_leave_usable_candidate(self):
        _, rows, summary = self.decision(SAMPLE | {'attributes': {}})
        self.assertGreater(rows[0].signal, 0)
        self.assertEqual(summary.count, 1)

    def test_candidate_invariance_in_mixed_batch(self):  # TRAP-53
        _, alone, _ = self.decision()
        second = replace(self.hit, key='others', relevance=0.1, row=record(SAMPLE | {'attributes': {}}))
        _, batch, _ = distribution(self.snapshot, self.query, [second, self.hit], {})
        self.assertEqual(alone[0], batch[1])

    def test_future_forecast_falls_back(self):  # TRAP-42

        attrs = {'forecast': {'schema':2,'observed_at':12001,'available':.96,'confidence':.99},
                 'last_verified': {'value':.3,'observed_at':11900}}
        _, rows, stats = self.decision(SAMPLE | {'attributes':attrs})
        self.assertEqual(stats.origins, {'VERIFIED_BACKUP:FUTURE_SIGNAL':1})
        self.assertAlmostEqual(rows[0].signal, .72*.8)

    def test_unit_compatibility_across_versions(self):
        data = {'schema':1,'observed_at':11999,'percent':75}
        first = self.decision(SAMPLE | {'attributes': {'forecast':data}})[1][0].signal
        equivalent = {'schema':2,'observed_at':11999,'available':.75,'confidence':1.0}
        second = self.decision(SAMPLE | {'attributes': {'forecast':equivalent}})[1][0].signal
        self.assertAlmostEqual(first, second)
        self.assertAlmostEqual(second, .45+.75*.75)
