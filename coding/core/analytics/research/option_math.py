"""Black-76 price in coin, implied volatility and forward delta (pure, numpy). Interest rate zero, as on Deribit."""

import numpy as np
from scipy.special import ndtr


def delta_of(forward, strike, years, sigma, is_call):
    """Forward delta: N(d1) for a call, N(d1) - 1 for a put (arrays or scalars; sigma as a fraction, 0.6 for 60%)."""
    forward, strike, years, sigma = (np.asarray(value, dtype=float) for value in (forward, strike, years, sigma))
    root = sigma * np.sqrt(years)
    d1 = (np.log(forward / strike) + 0.5 * root ** 2) / root
    return np.where(is_call, ndtr(d1), ndtr(d1) - 1.0)


VOLATILITY_LOW, VOLATILITY_HIGH = 0.02, 6.0


def black76_coin(forward, strike, years, sigma, is_call):
    """Price in coin of a European option (arrays or scalars)."""
    forward, strike, years, sigma = (np.asarray(value, dtype=float) for value in (forward, strike, years, sigma))
    root = sigma * np.sqrt(years)
    d1 = (np.log(forward / strike) + 0.5 * root ** 2) / root
    d2 = d1 - root
    call = forward * ndtr(d1) - strike * ndtr(d2)
    put = strike * ndtr(-d2) - forward * ndtr(-d1)
    return np.where(is_call, call, put) / forward


def implied_volatility(price_coin, forward, strike, years, is_call):
    """Volatility that reproduces a coin price (bisection); NaN where the price is outside what the model can produce."""
    price_coin, forward, strike, years = (np.asarray(value, dtype=float) for value in (price_coin, forward, strike, years))
    is_call = np.asarray(is_call, dtype=bool)
    low = np.full(price_coin.shape, VOLATILITY_LOW)
    high = np.full(price_coin.shape, VOLATILITY_HIGH)
    for _ in range(60):
        middle = 0.5 * (low + high)
        too_high = black76_coin(forward, strike, years, middle, is_call) > price_coin
        high = np.where(too_high, middle, high)
        low = np.where(too_high, low, middle)
    floor = black76_coin(forward, strike, years, VOLATILITY_LOW, is_call)
    ceiling = black76_coin(forward, strike, years, VOLATILITY_HIGH, is_call)
    return np.where((price_coin > floor) & (price_coin < ceiling), 0.5 * (low + high), np.nan)
