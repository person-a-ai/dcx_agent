"""Pure binary split-conformal calculations; class order is irrelevant, relevant.

DEFAULT_ALPHA is provisional (inherited from the v1 review ratio, not measured).
The 300–500 calibration target and its population/stratification policy remain
unresolved. Neither this target nor a confidence cutoff is a coverage guarantee.
"""
from decimal import Decimal, ROUND_CEILING
import math

DEFAULT_ALPHA = 0.03
CALIBRATION_TARGET_RANGE = (300, 500)
DEFAULT_CALIBRATION_SIZE = CALIBRATION_TARGET_RANGE[0]


def validate_alpha(alpha: float) -> None:
    if isinstance(alpha, bool) or not math.isfinite(alpha) or not 0 < alpha < 1:
        raise ValueError('alpha must be finite and strictly between 0 and 1')


def validate_probabilities(probabilities) -> list[float]:
    values = [float(p) for p in probabilities]
    if any(not math.isfinite(p) or not 0 <= p <= 1 for p in values):
        raise ValueError('Probabilities must be finite and in [0, 1]')
    return values


def calibration_requirements(n: int, alpha: float = DEFAULT_ALPHA) -> dict:
    validate_alpha(alpha)
    # Decimal avoids spurious ceil increments at integer rank boundaries.
    a = Decimal(str(alpha))
    rank = int((Decimal(n + 1) * (1 - a)).to_integral_value(rounding=ROUND_CEILING))
    minimum = int((1 / a - 1).to_integral_value(rounding=ROUND_CEILING))
    sufficient = n > 0 and rank <= n
    # A finite rank only establishes sample-size sufficiency. In particular,
    # exchangeability is unverified; it cannot be inferred from n or alpha.
    return dict(n=n, method='split_conformal', quantile=rank / n if n else None,
                rank=rank, minimum_n=minimum,
                status='sufficient' if sufficient else 'insufficient',
                sample_size_sufficient=sufficient,
                guarantee_assumptions_verified=False,
                guarantee_scope='marginal coverage, conditional on exchangeability and held-out calibration; not conditional auto accuracy',
                action='classify' if sufficient else 'stopped')


def calibrate(probabilities, labels, alpha: float = DEFAULT_ALPHA) -> dict:
    """s_i=1-p(y_i|x_i); k=ceil((n+1)(1-alpha)); threshold=s_(k).

    This is the inverse empirical CDF at k/n (no interpolation). Equality is
    included in prediction sets, conservatively retaining ties. For k>n the
    theoretical threshold is +infinity; we stop and serialize null instead.
    """
    p = validate_probabilities(probabilities)
    if len(p) != len(labels) or any(y not in (0, 1) for y in labels):
        raise ValueError('Calibration labels must be binary and match probabilities')
    metadata = calibration_requirements(len(p), alpha)
    scores = sorted(1 - probability if label == 1 else probability
                    for probability, label in zip(p, labels))
    threshold = scores[metadata['rank'] - 1] if metadata['status'] == 'sufficient' else None
    return {'alpha': alpha, 'escalate_threshold': threshold, 'calibration': metadata}


def prediction_set(probability: float, threshold: float) -> list[int]:
    p = validate_probabilities([probability])[0]
    return [label for label, score in enumerate((p, 1 - p)) if score <= threshold]
