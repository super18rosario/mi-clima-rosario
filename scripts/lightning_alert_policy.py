"""Experimental decision policy for a separate GLM alert service.
No network, delivery, persistence or production integration. A result of
'no_detection' is NOT an all-clear; the caller must never present it as such.
"""
from datetime import datetime, timedelta, timezone
from math import isfinite

MAX_AGE = timedelta(minutes=5)


def _utc(value):
    if not isinstance(value, str):
        raise ValueError('missing timestamp')
    stamp = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if stamp.tzinfo is None:
        raise ValueError('missing timezone')
    return stamp.astimezone(timezone.utc)


def evaluate(observation, now):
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
        nearest = min(values, default=None)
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
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError):
        return unavailable
