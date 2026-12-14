"""Pure rules of the prediction-market order book and sets, shared by the order book and the public markets module
(internal: not exported from the package root; tests import it by path). TypeScript SDK: src/core/marketBook.ts.

Outcome figures (``outs``) are dicts with ``circulating_shares`` and ``total_cost`` (market tokens, shares), as
``market_reader.get_all_outcomes`` reports them.
"""

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, Optional, Sequence, Union

from .errors import ValidationError
from .units import format_units, to_uint

PRICE_ONE = 10 ** 18
PRICE_MIN = PRICE_ONE // 1000
PRICE_MAX = PRICE_ONE * 1_000_000
SET_ONE = 10 ** 18

_DECIMAL = re.compile(r"\d*\.?\d+", re.ASCII)


def parse_book_price(v: Union[int, str, float, Decimal], allow_zero: bool = True) -> int:
    """Book price (pair asset per share) to a 1e18-scaled int, validated: 0.001 to 1,000,000, or 0 (market price) where
    ``allow_zero`` (a listing, a set's piece kept; buy offers and reprices need a price). int = already scaled by 1e18;
    str / float / Decimal = a decimal like 0.42. Rule 'pricePerShare'. Same rules in TS."""
    if isinstance(v, bool):
        raise ValidationError("pricePerShare", f"pricePerShare must be a decimal like 0.42 (or a 1e18-scaled int), got {v}.")
    if isinstance(v, int):
        raw = v
    else:
        s = str(v).strip(" \t\n\r\f\v")
        if not _DECIMAL.fullmatch(s):
            raise ValidationError("pricePerShare", f"pricePerShare must be a decimal like 0.42 (or a 1e18-scaled int), got {v}.")
        try:
            raw = int((Decimal(s) * PRICE_ONE).to_integral_value(rounding=ROUND_HALF_UP))
        except InvalidOperation:
            raise ValidationError("pricePerShare", f"pricePerShare must be a decimal like 0.42, got {v}.") from None
    if raw == 0 and not allow_zero:
        raise ValidationError("pricePerShare", "A price is needed here: between 0.001 and 1,000,000 of the pair asset per "
                                               "share (0 is not a price).")
    if raw != 0 and (raw < PRICE_MIN or raw > PRICE_MAX):
        raise ValidationError(
            "pricePerShare",
            f"Limit price must be {'0 (market price) or ' if allow_zero else ''}between 0.001 and 1,000,000 of the pair "
            f"asset per share, got {format_units(raw, 18)}.",
        )
    return raw


def return_fraction_arg(v: Any) -> int:
    """A set fraction given by a caller: a whole number from 1 to 1e18 (the whole market). Rule 'fraction'."""
    f = to_uint(v, "fraction")
    if f == 0 or f > SET_ONE:
        raise ValidationError("fraction", "fraction is the share of the market to return: 1 to 1e18 (the whole market), "
                                          f"or 'max'; got {f}.")
    return f


def max_fraction_of(outs: Sequence[Dict[str, int]], unlocked: Sequence[int]) -> int:
    """The largest set a wallet can return from its holdings: the smallest, over the outcomes, of
    floor(unlocked_i x 1e18 / circulating_i), capped at 1e18 (the whole market). 0 when an outcome has no shares.
    Never the minted fraction: a wallet's own set is f / (1 + f) of the market once it is in it."""
    f = SET_ONE
    for i, o in enumerate(outs):
        if o["circulating_shares"] == 0:
            f = 0
            continue
        fi = (unlocked[i] if i < len(unlocked) else 0) * SET_ONE // o["circulating_shares"]
        if fi < f:
            f = fi
    return f


def return_tokens_of(fraction: int, general_pot: int, outs: Sequence[Dict[str, int]]) -> int:
    """The market tokens a return of ``fraction`` takes out of the pot: of the general pot and of each outcome's cost,
    rounded down."""
    return general_pot * fraction // SET_ONE + sum(o["total_cost"] * fraction // SET_ONE for o in outs)


def return_block(fraction: int, general_pot: int, outs: Sequence[Dict[str, int]], unlocked: Sequence[int],
                 min_left: int) -> Optional[Dict[str, str]]:
    """Why the host would refuse a return of ``fraction`` by a wallet holding ``unlocked`` shares per outcome, or None
    (its own order): 'fraction' (0 or above the whole market); per outcome 'set too small' (an outcome with no shares,
    or a part return taking its last share) then 'Set shares' (not enough unlocked shares: cancel listings first); 'set
    too small' (a return paid nothing); 'leaves dust' (a part return leaving less than one unit of the main,
    ``min_left`` market tokens, in the pot). The burn rounds up per outcome. Same rules and order in TS. Returns
    {'reason', 'message'}."""
    if fraction == 0 or fraction > SET_ONE:
        if fraction == 0:
            return {"reason": "set too small",
                    "message": "Your unlocked shares make no set to return (an outcome you hold none of, or every share "
                               "listed): buy or unlist the missing outcome first."}
        return {"reason": "fraction", "message": f"fraction {fraction} is above the whole market (1e18)."}
    for i, o in enumerate(outs):
        circ = o["circulating_shares"]
        burned = (circ * fraction + SET_ONE - 1) // SET_ONE
        if burned == 0 or (fraction != SET_ONE and burned >= circ):
            return {"reason": "set too small",
                    "message": (f"Outcome {i} has no shares: no set can be returned." if burned == 0 else
                                f"A part return would take outcome {i}'s last share: return a little less, or the whole "
                                "market.")}
        have = unlocked[i] if i < len(unlocked) else 0
        if have < burned:
            return {"reason": "Set shares",
                    "message": f"Returning this set takes {burned} shares of outcome {i}; {have} of yours are unlocked "
                               "(cancel listings first, or return less)."}
    tokens = return_tokens_of(fraction, general_pot, outs)
    if tokens == 0:
        return {"reason": "set too small", "message": "This return would be paid nothing: return more."}
    pot = general_pot + sum(o["total_cost"] for o in outs)
    left = pot - tokens
    if left != 0 and left < min_left:
        if pot <= min_left:
            return {"reason": "leaves dust",
                    "message": f"The pot holds {pot} market tokens, not more than one unit of the main ({min_left}): any "
                               "part return would leave dust, so only the whole market can be returned."}
        return {"reason": "leaves dust",
                "message": f"This return would leave {left} market tokens in the pot, under one unit of the main "
                           f"({min_left}): return a little less, or the whole market."}
    return None


def shrink_for_dust(fraction: int, general_pot: int, outs: Sequence[Dict[str, int]], pot: int, min_left: int) -> int:
    """A 'max' part return lowered until it leaves at least ``min_left`` market tokens in the pot (a 'leaves dust'
    refusal otherwise). Unchanged when it already does, or when it is the whole market. Also unchanged when no smaller
    part return can leave that much (a pot of at most one unit of the main): ``return_block`` then refuses it as 'leaves
    dust' (only the whole market can be returned), never as an empty set."""
    if fraction >= SET_ONE or pot == 0 or pot <= min_left:
        return fraction
    f = fraction
    for _ in range(4):
        if f <= 0:
            break
        left = pot - return_tokens_of(f, general_pot, outs)
        if left == 0 or left >= min_left:
            return f
        room = (pot - min_left) * SET_ONE // pot
        f = (min(room, f) - 1) if room > 0 else 0
    return f if f > 0 else fraction


__all__ = ["PRICE_ONE", "PRICE_MIN", "PRICE_MAX", "SET_ONE", "parse_book_price", "return_fraction_arg", "max_fraction_of",
           "return_tokens_of", "return_block", "shrink_for_dust"]
