"""Estimator core constants."""

# Every Wh figure in the estimator is a watt-second integration divided by this
# number. It lived in four independent copies — two module-level constants and
# two inlined literals — so a correction to one silently disagreed with the
# other three.
SECONDS_PER_HOUR = 3600.0

DEFAULT_MAX_CRAB_ANGLE_DEG = 35.0
DEFAULT_MIN_GROUNDSPEED_MPS = 3.0
EPS_DISTANCE_M = 1e-6

# Transit legs are integrated in sub-segments of at most this length so that a
# leg crossing a wind gradient is not billed at its departure-end wind. Legs
# shorter than this still resolve to a single midpoint sample, so the default
# only adds work where the leg is long enough for wind to change along it.
DEFAULT_MAX_SEGMENT_LENGTH_M = 500.0

# Warn when groundspeed is within 10 % above the minimum (i.e. < 1.1 × min).
GROUNDSPEED_WARNING_MARGIN = 1.1
# Warn when crab angle exceeds 90 % of the configured maximum.
CRAB_ANGLE_WARNING_MARGIN = 0.9

# Turn arcs smaller than this (degrees) are skipped as numerically negligible.
MIN_TURN_ANGLE_DEG = 1.0

# How far from the route a geofence zone or obstacle may sit and still count as
# evidence about this mission. Deliberately a fixed data-locality scale rather
# than anything derived from the vehicle: the radius used to be
# battery_capacity_wh / cruise_power_w * cruise_speed_mps, so the operator whose
# evidence was being audited set the auditor's threshold, and it failed in both
# directions. Declaring cruise_power_w as 3 W widened the envelope to 19 440 km
# and made Antarctic assets certify a Netherlands route; a 40 Wh pack narrowed
# it to 5.76 km and rejected the demo mast 6.45 km away.
#
# 100 km sits above the reference vehicle's honest 88 km reach, so no real
# mission tightens, and far below the 556 km and 15 378 km cases the coverage
# warnings exist to catch. The sibling terrain and population coverage checks
# already compare route geometry against the data's own extent with no vehicle
# coefficient in the loop; this joins them.
EVIDENCE_RELEVANCE_BUFFER_M = 100_000.0
