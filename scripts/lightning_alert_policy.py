"""Experimental decision policy for a separate GLM alert service.
No network, delivery, persistence or production integration. A result of
'no_detection' is NOT an all-clear; the caller must never present it as such.
"""
from datetime import datetime, timedelta, timezone
from math import isfinite

MAX_AGE = timedelta(minutes=5)
COVERAGE_MAX_AGE = timedelta(seconds=90)


def _utc(value):
    if not isinstance(value, str):
        raise ValueError('missing timestamp')
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('missing timezone')
    return stamp.astimezone(timezone.utc)


def _evaluate_legacy(observation, now):
    """Classify validated, deduplicated GLM observations with known coverage.

    observation: {observed_at_utc, coverage_complete, distances_km}.
    observed_at_utc MUST be the time of the oldest positive detection supplied
    (or the newest valid scene for an empty observation), not generation time.
    The upstream collector must bound the event window and verify coverage.
    Partial recent positive evidence still triggers a precautionary alert.
    """
    unavailable = {'level': 'unknown', 'degraded': True, 'closest_km': None}
    try:
        if now.tzinfo is None:
            return unavailable
        age = now.astimezone(timezone.utc) - _utc(observation['observed_at_utc'])
        if not timedelta(0) <= age <= MAX_AGE:
            return unavailable
        values = observation['distances_km']
        if not isinstance(values, (list, tuple)) or any(
            isinstance(v, bool) or not isinstance(v, (int, float)) or
            not isfinite(v) or v < 0 for v in values
        ):
            return unavailable
        complete = observation.get('coverage_complete') is True
        return _classify(values, complete)
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError):
        return unavailable



def _valid_distance(value):
    try:
        return (not isinstance(value, bool) and isinstance(value, (int, float))
                and isfinite(value) and value >= 0)
    except OverflowError:
        return False


def _evaluate_timed(observation, now):
    unavailable = {'level': 'unknown', 'degraded': True, 'closest_km': None}
    if not isinstance(now, datetime) or now.utcoffset() is None:
        return unavailable
    now = now.astimezone(timezone.utc)
    samples = observation.get('detections')
    if not isinstance(samples, (list, tuple)):
        return unavailable

    # Coverage is independent of the age of any particular lightning flash.
    # The collector attests the interval starting at now-5 min and ending
    # at coverage_end_utc. A positive detection does not require full coverage.
    complete = observation.get('coverage_complete') is True
    try:
        coverage_age = now - _utc(observation.get('coverage_end_utc'))
        complete = complete and timedelta(0) <= coverage_age <= COVERAGE_MAX_AGE
    except (ValueError, TypeError, AttributeError, OverflowError):
        complete = False

    distances = []
    for sample in samples:
        try:
            if not isinstance(sample, (list, tuple)) or len(sample) != 2:
                raise ValueError('invalid detection')
            stamp, distance = sample
            age = now - _utc(stamp)
            if age < timedelta(0) or not _valid_distance(distance):
                raise ValueError('invalid detection')
            if age <= MAX_AGE:
                distances.append(distance)
        except (ValueError, TypeError, AttributeError, OverflowError):
            # Bad rows compromise negative evidence, but cannot suppress a
            # separately valid, recent positive detection.
            complete = False

    return _classify(distances, complete)


def _classify(distances, complete):
    nearest = min(distances, default=None)
    if nearest is not None and nearest <= 10:
        level = 'immediate'
    elif nearest is not None and nearest <= 25:
        level = 'alert'
    elif nearest is not None and nearest <= 50:
        level = 'prealert'
    elif complete:
        level = 'no_detection_within_50km'
    else:
        level = 'unknown'
    return {'level': level, 'degraded': not complete, 'closest_km': nearest}


def evaluate(observation, now):
    """Classify GLM detections; never interpret missing data as safety.

    Preferred schema (v2):
      detections: list of [timestamp ISO-8601 with zone, distance km].
      coverage_complete: true only if the collector verified all scenes from
        now-5 min through coverage_end_utc, without gaps.
      coverage_end_utc: end of that verified interval (at most 90 sec old).

    Filter each flash independently; recent positives survive old or malformed
    neighbours. Invalid rows or coverage make negative evidence unavailable.
    Keep v1 only for transitional compatibility with the existing sandbox;
    v1 requires the caller to pre-filter all detections and must not be used
    for deployment. If v2 is present but invalid, never fall back to v1.
    """
    if not isinstance(observation, dict):
        return {'level': 'unknown', 'degraded': True, 'closest_km': None}
    if 'detections' in observation:
        return _evaluate_timed(observation, now)
    return _evaluate_legacy(observation, now)
