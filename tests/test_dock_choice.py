from dataclasses import replace

from cargowatt.capacity_guide.contracts import Cohort
from cargowatt.dock_choice.service import choose_with_metrics
from cargowatt.model import Candidate, Request, record
from tests.fixture import Base, QUERY, SAMPLE


class TestSelection(Base):
    def setUp(self):
        super().setUp()
        self.publish()
        self.snapshot = self.desk.catalog.read()
        self.request = Request.parse(QUERY)
        row = record(SAMPLE)
        self.hit = Candidate(row['key'], row, 1.0, ({'type':'passage','begin':0,'end':len(row['body']),'match':1.0},))

    def select(self, hits, request=None, state=None):
        return choose_with_metrics(state or self.snapshot, request or self.request, Cohort(), hits)

    def test_empty_pool_has_zero_coverage_without_division(self):
        result = self.select([])
        self.assertEqual(result['status'], 'no_match')
        self.assertIsNone(result['selection_metrics']['mean_score'])
        self.assertEqual(result['selection_metrics']['eligible'], 0)

    def test_zero_feature_never_escapes_selection(self):
        response = self.select([replace(self.hit, signal=0.0)])
        self.assertEqual(response['items'], [])
        self.assertEqual(response['below_floor'], 1)

    def test_selection_reports_actual_rows(self):
        out = self.select([self.hit])
        self.assertEqual([item['key'] for item in out['items']], ['first'])
        self.assertEqual(out['selection_metrics']['shown'], 1)
        self.assertEqual(out['selection_metrics']['mean_score'], 1.0)

    def test_selected_rows_do_not_expose_private_attributes(self):
        row = self.hit.row | {'attributes': {'internal_reference':'HIDDEN_TOKEN', 'entity':'xyz'}}
        clean = self.select([replace(self.hit, row=row)])
        self.assertNotIn('HIDDEN_TOKEN', repr(clean))
        self.assertNotIn('attributes', clean['items'][0])

    def test_noisy_duplicates_do_not_dominate(self):
        row = self.hit.row | {'attributes':{'entity':'unit-x'}}
        overlaps = [replace(self.hit, key='copy-'+str(i), row=row, relevance=.66) for i in range(5)]
        clear = self.hit
        result = self.select([*overlaps, clear])
        self.assertEqual(result['items'][0]['key'], 'first')
        self.assertEqual(result['items'][1]['supporting_entries'], 5)

    def test_insufficient_confidence_abstains(self):
        result = self.select([replace(self.hit,relevance=.09)])
        self.assertEqual(result['decision'],'INSUFFICIENT_CONFIDENCE')
        self.assertFalse(result['items'])
