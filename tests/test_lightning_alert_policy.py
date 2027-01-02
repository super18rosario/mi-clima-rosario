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



class TimedDetectionTests(unittest.TestCase):
    def sample(self, distance, seconds=30):
        return [(NOW-dt.timedelta(seconds=seconds)).isoformat(), distance]

    def evaluate(self, samples, coverage_seconds=90, complete=True, **extra):
        return evaluate({
            'detections': samples,
            'coverage_complete': complete,
            'coverage_end_utc': (NOW-dt.timedelta(seconds=coverage_seconds)).isoformat(),
            **extra,
        }, NOW)

    def test_old_flash_cannot_hide_fresh_danger(self):
        for samples in ([self.sample(40, 310), self.sample(3)],
                        [self.sample(3), self.sample(40, 310)]):
            result = self.evaluate(samples)
            self.assertEqual(result['level'], 'immediate')
            self.assertEqual(result['closest_km'], 3)

    def test_old_close_flash_cannot_create_fresh_alert(self):
        result = self.evaluate([self.sample(3, 301), self.sample(40)])
        self.assertEqual(result['level'], 'prealert')
        self.assertEqual(result['closest_km'], 40)

    def test_invalid_neighbors_do_not_suppress_valid_positive(self):
        for invalid in (['bad', 2], self.sample(float('nan')), self.sample(3, -1),
                        self.sample(-1), self.sample(10**1000), None):
            result = self.evaluate([invalid, self.sample(3)])
            self.assertEqual(result['level'], 'immediate')
            self.assertTrue(result['degraded'])

    def test_invalid_neighbors_cannot_create_negative_evidence(self):
        result = self.evaluate([self.sample(80), ['bad', 2]])
        self.assertEqual(result['level'], 'unknown')
        self.assertTrue(result['degraded'])

    def test_freshness_edge_inclusive(self):
        self.assertEqual(self.evaluate([self.sample(10, 300)])['level'], 'immediate')
        self.assertEqual(self.evaluate([self.sample(10, 301)])['level'],
                         'no_detection_within_50km')

    def test_stale_or_future_coverage_never_means_no_detections(self):
        for seconds in (91, 301, -1):
            self.assertEqual(self.evaluate([], coverage_seconds=seconds)['level'], 'unknown')
            result = self.evaluate([self.sample(3)], coverage_seconds=seconds)
            self.assertEqual(result['level'], 'immediate')
            self.assertTrue(result['degraded'])

    def test_coverage_missing_or_partial(self):
        for extra in ({'coverage_end_utc': None}, {'coverage_complete': False}):
            self.assertEqual(self.evaluate([], **extra)['level'], 'unknown')
            self.assertTrue(self.evaluate([self.sample(3)], **extra)['degraded'])

    def test_valid_empty_window_and_no_legacy_fallback(self):
        self.assertEqual(self.evaluate([])['level'], 'no_detection_within_50km')
        result = self.evaluate(None, observed_at_utc=NOW.isoformat(), distances_km=[3])
        self.assertEqual(result['level'], 'unknown')

    def test_unzoned_now_unavailable(self):
        observation = {'detections': [self.sample(3)]}
        self.assertEqual(evaluate(observation, NOW.replace(tzinfo=None))['level'], 'unknown')


if __name__=='__main__':
    unittest.main()
