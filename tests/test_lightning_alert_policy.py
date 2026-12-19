import datetime as dt
import pathlib
import sys
import unittest
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'scripts'))
from lightning_alert_policy import evaluate

NOW = dt.datetime(2026, 12, 19, 22, 32, tzinfo=dt.timezone.utc)


def obs(values, age=1, complete=True):
    return {'observed_at_utc': (NOW-dt.timedelta(minutes=age)).isoformat(),
            'coverage_complete': complete, 'distances_km': values}


class AlertPolicyTests(unittest.TestCase):
    def test_boundaries(self):
        for d, expected in [(0,'immediate'),(10,'immediate'),(10.01,'alert'),
                            (25,'alert'),(25.01,'prealert'),(50,'prealert'),
                            (50.01,'no_detection_within_50km')]:
            with self.subTest(d=d):
                self.assertEqual(evaluate(obs([d]),NOW)['level'],expected)

    def test_incident_distances_synthetic_replay(self):
        # Distances from historical summaries; not raw GLM reconstruction.
        for d, level in [(113.4,'no_detection_within_50km'),
                         (57.6,'no_detection_within_50km'),
                         (33,'prealert'),(14.1,'alert')]:
            self.assertEqual(evaluate(obs([d]),NOW)['level'],level)

    def test_closest_not_average(self):
        self.assertEqual(evaluate(obs([90,30,3]),NOW)['level'],'immediate')

    def test_partial_positive(self):
        result=evaluate(obs([14],complete=False),NOW)
        self.assertEqual(result['level'],'alert')
        self.assertTrue(result['degraded'])

    def test_no_coverage(self):
        for values in ([],[75]):
            self.assertEqual(evaluate(obs(values,complete=False),NOW)['level'],'unknown')

    def test_complete_zero_not_all_clear(self):
        self.assertEqual(evaluate(obs([]),NOW)['level'],'no_detection_within_50km')

    def test_stale_and_future(self):
        for age in (5.01,35,80,100,-0.01):
            self.assertEqual(evaluate(obs([2],age=age),NOW)['level'],'unknown')
        self.assertEqual(evaluate(obs([2],age=5),NOW)['level'],'immediate')

    def test_invalid_inputs(self):
        for values in ([float('nan')],[float('inf')],[-1],[True],['4'],None):
            self.assertEqual(evaluate(obs(values),NOW)['level'],'unknown')
        for data in ({}, None, {'observed_at_utc':'2026-12-19T22:31:00','distances_km':[2]}):
            self.assertEqual(evaluate(data,NOW)['level'],'unknown')

    def test_missing_coverage_not_clear(self):
        data=obs([]); del data['coverage_complete']
        self.assertEqual(evaluate(data,NOW)['level'],'unknown')

    def test_generation_time_not_a_substitute(self):
        data=obs([10],age=80); data['generated_at_utc']=NOW.isoformat()
        self.assertEqual(evaluate(data,NOW)['level'],'unknown')

if __name__=='__main__':
    unittest.main()
