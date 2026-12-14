import numpy as np
import pytest

from rvq_remover.engine import comb_notch, process, unfreeze_frozen


@pytest.mark.parametrize("length", [1, 32, 128, 512, 2048])
def test_short_audio_is_processed(length):
    y = np.random.default_rng(4).normal(0, 0.01, (1, length))
    with pytest.warns(UserWarning):
        out, report = process(y, 44100)
    assert out.shape == y.shape
    assert np.isfinite(out).all()
    assert all(np.isfinite(v) for v in report["before"].values())


def test_zero_strength_preserves_audio():
    y = np.random.default_rng(7).normal(0, 0.05, (2, 10000))
    out, _ = process(y, 44100, strength=0)
    np.testing.assert_array_equal(out, y)
    np.testing.assert_array_equal(comb_notch(y[0], 44100, 4000, 75, 0), y[0])
    spectrum = np.ones((10, 20), dtype=complex)
    np.testing.assert_array_equal(unfreeze_frozen(spectrum, np.arange(10), 0, 4), spectrum)


def test_short_comb_filter_and_invalid_inputs():
    x = np.ones(128) * 0.01
    assert np.isfinite(comb_notch(x, 44100, 4000, 75, 0.6)).all()
    for y, kwargs in [(np.empty((1, 0)), {}), (np.ones((1, 10)), {"comb_freq": 0}),
                      (np.ones((1, 10)), {"strength": float("nan")}),
                      (np.full((1, 10), np.nan), {})]:
        with pytest.raises(ValueError):
            process(y, 44100, **kwargs)
