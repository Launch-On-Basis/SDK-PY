"""The P2P order book of both prediction-market hosts (TypeScript SDK: src/modules/OrderBook.ts).

Sellers list shares at a price in the market's pair asset (locked, not escrowed); buyers fill at or below the book's
price cap (``get_share_price``) and pay in that pair asset, plus their fee: the buyer pays the fee, always, and a seller
receives the whole price. Buyers can also leave buy offers (their money locked in the host) for holders to sell into.
Every write syncs to ``/api/v1/sync``, which decodes the order events.

A host is given as ``host="public"`` (``addresses.tranche``), ``"private"`` (``addresses.tranchePrivate``) or a host
address; omit it to detect it (cached per market).

Amounts: shares and pair-asset budgets take an int (raw) or a human str / float / Decimal (shares 18 decimals, budgets
the pair asset's decimals), like the rest of the SDK. A fill (``OrderFilled``) is a dict: order_id, seller, outcome_id,
amount (shares, raw 18 decimals), cost (the base price, before the fee), buyer_paid (the price plus the buyer's fee),
seller_net (the price, plus any part of the buyer's fee the seller earned back) (``Amount``s in the market's pair asset).
A buy offer (``get_buy_offers``) is a dict: offer_id, market, host, host_kind, buyer, outcome_id, amount (shares still
wanted, raw 18 decimals), price_per_share (pair asset per share x 1e18), price (a decimal string), active (still taking
sales), escrow (the money still locked, raw pair asset: the price of what is left, plus the buyer's fee), refundable
(money its buyer can take back now with ``cancel_buy_offer``: an open offer, or a done one whose refund was refused).
Write results: shares stay raw ints (as every read reports them); pair-asset and market-token figures are ``Amount``s.
"""

from decimal import Decimal
from typing import Any, Callable, Dict, List, Optional, Sequence, Union

from web3 import Web3

from ..config.addresses import ZERO_ADDRESS, is_zero_address
from ..core.base import BaseModule
from ..core.errors import ValidationError
from ..core.amounts import AmountOf, amount_of
from ..core.events import add_missing_event_warning
from ..core.loans import is_asset_paused, pair_asset_paused
from ..core.market_book import PRICE_MAX, PRICE_MIN, PRICE_ONE, parse_book_price  # noqa: F401
from ..core.multicall import multicall
from ..core.ranking import whole_number
from ..core.revert import BasisContractError, rpc_error_kind
from ..core.units import (Amount, format_units, max_with_slippage, min_with_slippage, opt_uint, parse_amount, to_address,
                          to_amount, to_bool, to_uint, validate_slippage_bps)

HumanAmount = Union[int, str, float, Decimal]


READ_BATCH = 50
AMM_DUST = 255
MAX_SWEEP_ORDERS = 25
_ESCROW_HEADROOM_BPS = 100
REPRICE_PASSED_REASONS = ("inactive", "order too small", "changed meanwhile")
MAX_SALE_OFFERS = 24
_UNIT_CEILING_BP = 9_900
_MAX_AGAINST_OUTCOMES = 150


def _eq(a: str, b: str) -> bool:
    return a.lower() == b.lower()


def _is_int(v: Any) -> bool:
    """The SDK's strict whole-number rule (``core.ranking.whole_number``): an int (not bool) or a whole float."""
    return whole_number(v) is not None


def _make_host(address: str, kind: str) -> Dict[str, str]:
    return {
        "address": Web3.to_checksum_address(address),
        "kind": kind,
        "contract": "TrancheMarketPrivate" if kind == "private" else "TrancheMarket",
    }


def _seller_blocked(orders: Sequence[Dict[str, Any]], symbol: str, more: Optional[str] = None) -> ValidationError:
    """The 'sellerBlocked' refusal for ``orders`` (their sellers can't receive ``symbol``), plus ``more`` when given."""
    ids = ", ".join(str(o["order_id"]) for o in orders)
    many = len(orders) > 1
    extra = f" Without {'them' if many else 'it'}: {more}" if more else ""
    return ValidationError(
        "sellerBlocked",
        f"Order{'s' if many else ''} {ids} can't fill: the seller can't receive {symbol} right now (the token refuses "
        f"transfers to that wallet). Pick other orders.{extra}")


def _buy_offer_of(host: Dict[str, str], market: str, offer_id: int, r: Sequence[Any]) -> Dict[str, Any]:
    """``marketBuyOffers(market, id)`` as read (buyer, outcome, active, amount, price, escrow) as a buy-offer dict."""
    buyer, outcome_id, active, amount, price_per_share, escrow = r
    return {
        "offer_id": offer_id, "market": market, "host": host["address"], "host_kind": host["kind"], "buyer": buyer,
        "outcome_id": int(outcome_id), "amount": amount, "price_per_share": price_per_share,
        "price": format_units(price_per_share, 18), "active": bool(active), "escrow": escrow,
        "refundable": not is_zero_address(buyer) and (bool(active) or escrow > 0),
    }


def _against_offer_of(host: Dict[str, str], market: str, offer_id: int, r: Sequence[Any], n: int) -> Dict[str, Any]:
    """An offer against outcomes as read (buyer, active, the outcomes it pays on as bits, units, price, escrow) as a
    dict; ``n`` outcomes give its outcome list (0: left empty, not needed)."""
    buyer, active, mask, units, price_per_unit, escrow = r
    return {
        "offer_id": offer_id, "market": market, "host": host["address"], "buyer": buyer,
        "outcomes": [i for i in range(n) if (int(mask) >> i) & 1], "units": units, "price_per_unit": price_per_unit,
        "price": format_units(price_per_unit, 18), "active": bool(active), "escrow": escrow,
        "refundable": not is_zero_address(buyer) and (bool(active) or escrow > 0),
    }


def _sale_offer_ids(v: Any) -> List[int]:
    """``offer_ids`` of a sale into buy offers: 1 to 24 whole numbers, none twice ('offerIds')."""
    if not isinstance(v, (list, tuple)) or len(v) == 0 or len(v) > MAX_SALE_OFFERS:
        raise ValidationError("offerIds", f"offerIds must be an array of 1 to {MAX_SALE_OFFERS} buy offer ids.")
    ids = [to_uint(x, "offerIds") for x in v]
    if len(set(ids)) != len(ids):
        raise ValidationError("offerIds", "A buy offer may appear once per sale.")
    return ids


def _against_list(v: Any) -> List[int]:
    """The outcomes an offer is against: one outcome, or a non-empty list of them, each 0-255, none twice
    ('against')."""
    lst = [v] if (isinstance(v, int) and not isinstance(v, bool)) else v
    if not isinstance(lst, (list, tuple)) or len(lst) == 0:
        raise ValidationError("against", "against must be an outcome (a whole number) or a non-empty array of them.")
    out = []
    for x in lst:
        o = whole_number(x)
        if o is None or o < 0 or o > 255:
            raise ValidationError("outcome", f"Outcome must be 0-255, got {x}.")
        out.append(o)
    if len(set(out)) != len(out):
        raise ValidationError("against", "An outcome may appear once in against.")
    return out


def _ask_id_list(v: Any) -> List[int]:
    """``ask_ids`` of a fill: a non-empty list of whole numbers ('askIds')."""
    if not isinstance(v, (list, tuple)) or len(v) == 0:
        raise ValidationError("askIds", "askIds must be a non-empty array of sell order ids (one per outcome the offer "
                                        "pays on).")
    return [to_uint(x, "askIds") for x in v]


def _mask_of(outcomes: Sequence[int]) -> int:
    """The outcomes as a bit mask (bit i = outcome i)."""
    m = 0
    for i in outcomes:
        m |= 1 << i
    return m


class OrderBookModule(BaseModule):
    """The P2P order book of both prediction-market hosts."""

    def __init__(self, client):
        super().__init__(client)
        self._host_cache: Dict[str, Dict[str, str]] = {}


    def list_order(self, market: str, outcome: int, amount: HumanAmount, price_per_share: Union[int, str, float, Decimal],
                   host: Optional[str] = None) -> Dict[str, Any]:
        """List ``amount`` shares of ``outcome`` for sale: int = raw (18 decimals), str/float/Decimal = human shares. The
        buyer pays the fee: you receive the whole price.
        ``price_per_share``: the pair asset per share, a str/float/Decimal like 1.25, or an int scaled by 1e18. 0 =
        follow the pool's live price (only while betting on the outcome is open: once it has closed a price is needed,
        rule 'Price needed', and a market-priced listing stops filling); else 0.001 to 1,000,000. A price above the
        book's cap lists, but fills only once the cap reaches it. The listing must be worth at least one unit of the
        market's main (about $1 on a $10,000 pool) at its price (a market-priced one at the live price): rule 'order too
        small'. Returns {'hash','receipt','result','warnings','order_id' (from ``OrderCreated``; None when the event is
        missing),'amount','price_per_share'}."""
        market = to_address(market, "market")
        h = self._resolve_host(market, host)
        price = parse_book_price(price_per_share)
        shares = parse_amount(amount, 18, "amount")
        if shares == 0:
            raise ValidationError("empty order", "List at least some shares (amount must be above 0).")
        md = self._market_data(h, market)
        if md["resolved"]:
            raise ValidationError("market resolved", "This market is resolved. Listings are closed.")
        self._check_outcome(h, market, outcome)
        outcome = int(outcome)
        cap = self._ceiling(h, market, outcome)
        if price == 0 and cap["closed"]:
            raise ValidationError("Price needed", f"Betting on outcome {outcome} has closed, so a listing can no longer "
                                                  "follow the pool price: give a price.")
        self._check_min_order(md, shares, cap["price"] if price == 0 else price, "listing")
        me = self._account
        c = self._host_contract(h)
        held = c.functions.getUserShares(market, me, outcome).call()
        locked = c.functions.sharesLockedInOrders(market, me, outcome).call()
        if held < locked + shares:
            raise ValidationError(
                "unlockedShares", f"Not enough free shares: you hold {held}, {locked} are already listed, {shares} requested."
            )

        tx = self._write(h, c.functions.listOrder(market, outcome, shares, price))
        created = next((e for e in self._events(tx, c, "OrderCreated", h["address"])
                        if _eq(e["marketToken"], market) and _eq(e["seller"], me)), None)
        if created is None:
            add_missing_event_warning(tx, h["contract"], "OrderCreated", ("order_id",))
        return {**tx, "order_id": created["orderId"] if created else None, "amount": shares, "price_per_share": price}

    def cancel_order(self, market: str, order_id: int, host: Optional[str] = None) -> Dict[str, Any]:
        """Cancel one of the signer's active orders (also allowed while paused or after resolution).
        Returns the tx plus {'order_id', 'cancelled' (True once ``OrderCancelled`` is in the logs, else None)}."""
        market = to_address(market, "market")
        h = self._resolve_host(market, host)
        oid = to_uint(order_id, "orderId")
        order = self._read_order(h, market, oid)
        if not _eq(order["seller"], self._account):
            raise ValidationError("orderSeller", f"Order {oid} is not yours.")
        if not order["active"]:
            raise ValidationError("orderActive", f"Order {oid} is already filled or cancelled.")
        c = self._host_contract(h)
        tx = self._write(h, c.functions.cancelOrder(market, oid))
        ev = next((e for e in self._events(tx, c, "OrderCancelled", h["address"])
                   if _eq(e["marketToken"], market) and e["orderId"] == oid), None)
        if ev is None:
            add_missing_event_warning(tx, h["contract"], "OrderCancelled", ("cancelled",))
        return {**tx, "order_id": oid, "cancelled": True if ev else None}

    def buy_order(self, market: str, order_id: int, fill: HumanAmount, max_cost: Optional[int] = None,
                  slippage_bps: Optional[int] = None, host: Optional[str] = None) -> Dict[str, Any]:
        """Fill ``fill`` shares of one order: int = raw (18 decimals), str/float/Decimal = human. Pays in the market's
        pair asset (approved to the host): the price plus your fee (the seller receives the whole price). ``max_cost``
        (raw pair asset, your fee included: a whole number, never 0, ``ValidationError('maxCost')`` before any read)
        defaults to the quoted ``total_cost_to_buyer`` plus slippage (``slippage_bps``, default the client's trade
        slippage). An order fills at its price only at or under the book's cap (``get_share_price``); a market-priced
        order fills at the pool price while betting on its outcome is open and not at all once it has closed (rule
        'orderPrice'). On both hosts no order fills while the book is stopped: INVALID proposed or backed by a vote
        (rule ``'Invalid proposed'``). A fill that carries a fee is refused before the approval while the host cannot
        take fees (``'convert closed'``) or the market's main is on a paused pair (``'pair not active'``). Every fill is refused
        before the approval while the issuer of the pair asset has paused
        it (``'pair asset paused'``: the fill is paid in it). When the fill's simulation fails because the seller can't
        receive the pair asset right now (the token refuses transfers to that wallet), the rule is ``'sellerBlocked'``.
        Returns the tx plus {'fill' (the ``OrderFilled`` fill dict, None when the event is missing), 'max_cost' (an
        ``Amount`` in the market's pair asset)}."""
        market = to_address(market, "market")
        max_cost_in = opt_uint(max_cost, "maxCost")
        if max_cost_in == 0:
            raise ValidationError("maxCost", "A zero maxCost is never sent; omit it to derive it from a quote.")
        h = self._resolve_host(market, host)
        oid = to_uint(order_id, "orderId")
        amount = parse_amount(fill, 18, "fill")
        me = self._account
        md = self._market_data(h, market)
        paused = self._host_contract(h).functions.paused().call()
        order = self._read_order(h, market, oid)
        if paused:
            raise ValidationError("host paused", "Trading is paused on this market host right now.")
        if md["resolved"]:
            raise ValidationError("market resolved", "This market is resolved. Trading is closed.")
        self._check_book_open(h, market)
        block = self._fill_block(order, me, self._ceiling(h, market, order["outcome_id"]))
        if block:
            raise block
        if amount == 0 or amount > order["amount"]:
            raise ValidationError(
                "fillAmount", f"Fill must be above 0 and at most the {order['amount']} shares left on order {oid}."
            )
        self._check_pair_unit(md)

        quote = self._quote_fill(h, market, oid, amount, me)
        if quote["base_usdc"] == 0:
            raise ValidationError("dust fill", "That fill is worth less than 1 raw unit of the pair asset. Buy more.")
        if max_cost_in is not None:
            cap = max_cost_in
        else:
            bps = slippage_bps if slippage_bps is not None else self.client.slippage_bps["trade"]
            cap = max_with_slippage(quote["total_cost_to_buyer"], bps)
        if quote["total_cost_to_buyer"] > cap:
            raise ValidationError(
                "max cost", f"The fill costs {quote['total_cost_to_buyer']} (raw pair asset), above maxCost {cap}."
            )
        balance = self._balance_of(md["usdc"], me)
        if balance < quote["total_cost_to_buyer"]:
            raise ValidationError(
                "insufficient balance",
                f"Not enough pair asset: the fill costs {quote['total_cost_to_buyer']}, you hold {balance} (raw).",
            )
        if quote["buyer_tax"] > 0 and not self._earn_back_covers(h, market, order["seller"], quote["buyer_tax"]):
            self._check_fee_path(h, market, md)
        self._refuse_paused_pair(md)

        self._ensure_allowance(md["usdc"], h["address"], cap)
        pair_of = self._pair_of(md)
        try:
            tx = self._write(h, self._host_contract(h).functions.buyOrder(market, oid, amount, cap))
        except BasisContractError as e:
            if self._unpayable(md["usdc"], me, h["address"], [order]):
                raise _seller_blocked([order], pair_of(0).symbol) from e
            raise
        fills = self._fills_of(tx, h, market, me, pair_of)
        if not fills:
            add_missing_event_warning(tx, h["contract"], "OrderFilled", ("fill",))
        return {**tx, "fill": fills[0] if fills else None, "max_cost": pair_of(cap)}

    def buy_orders(self, market: str, outcome: int, order_ids: Sequence[int], budget: HumanAmount,
                   min_shares: Optional[int] = None, slippage_bps: Optional[int] = None,
                   host: Optional[str] = None, amm: bool = False) -> Dict[str, Any]:
        """Sweep several orders on ``outcome`` with a pair-asset ``budget``: int = raw, str/float/Decimal = human in the
        pair asset's decimals. Orders only by default: the unspent budget stays with the buyer. With ``amm=True`` the
        rest buys the AMM (``inputToken`` = the pair asset; the AMM bet rules of ``check_buy`` apply when the rest is
        above fill dust, 255 raw: below it no AMM leg runs, and none once betting on the outcome has closed: the rest
        then stays with the buyer) and the whole budget is approved. ``min_shares`` (raw, 18 decimals, never 0) defaults
        to the quoted shares (order quotes, + ``estimate_shares_out`` with ``amm``) minus slippage. As on chain, an order
        the host cannot fill is skipped: another outcome, your own, priced above the book's cap, market-priced after
        the close, already filled or cancelled. Without ``amm``, when that leaves nothing to fill, the first skipped
        order's rule is raised (``orderOutcome``, ``ownOrder``, ``orderPrice``). A sweep with an open order on the
        outcome is refused while the book is stopped (INVALID proposed or backed by a vote, either host: ``'Invalid
        proposed'``), before the per-order rules.
        At most 25 orders per sweep (``'orderIds'``). A sweep whose fills carry a fee is refused before the approval
        while the host cannot take fees
        (``'convert closed'``) or the market's main is on a paused pair (``'pair not active'``), with or without ``amm``;
        every sweep is refused before the approval while the issuer of the pair asset has paused it (``'pair asset
        paused'``: the budget is paid in it). When the sweep's simulation fails, the sellers of the orders it would fill are checked: orders whose seller can't
        receive the pair asset right now (the token refuses transfers to that wallet) are left out, the sweep is quoted
        and sent once more without them, and they come back in ``skipped`` with a warning (rule ``'sellerBlocked'`` when
        that leaves nothing to fill).
        Returns {'hash','receipt','result','warnings','skipped','min_shares','quoted_shares','quoted_cost','amm_amount',
        'amm_shares','fills','amm','shares_bought','spent'}: ``skipped`` = the orders left out, [{'order_id', 'seller',
        'rule': 'sellerBlocked'}] (empty otherwise); ``quoted_shares`` / ``quoted_cost`` include the AMM leg; ``amm_amount`` =
        pair asset the orders leave for the AMM (0 orders-only or when only fill dust <= 255 is left); ``amm_shares`` =
        its quoted shares (0 when it converts below the minimum bet: the market tokens then go back to the buyer);
        ``fills`` = the ``OrderFilled`` fills made; ``amm`` = the AMM leg run ({'shares','tokens','fee','paid',
        'returned_tokens'} from ``BetFunded`` + ``SharesTraded``; a rest below the minimum bet has no ``SharesTraded``:
        shares and fee 0, ``returned_tokens`` = the market tokens sent back) or None; ``shares_bought`` / ``spent`` = shares
        gained on ``outcome`` and pair asset paid, fills plus AMM leg (None when the logs show neither). Shares (``min_shares``,
        ``quoted_shares``, ``amm_shares``, ``shares_bought``, the leg's ``shares``) are raw ints; ``quoted_cost``,
        ``amm_amount``, ``spent`` and the leg's ``paid`` are ``Amount``s in the market's pair asset; the leg's ``tokens``,
        ``fee`` and ``returned_tokens`` are ``Amount``s in the market token (unit ``token``). ``amm`` must be a real
        bool (``ValidationError('amm')`` otherwise); ``order_ids`` a list/tuple of whole numbers, at least one, none twice
        (``ValidationError('orderIds')`` otherwise, before any read)."""
        amm = to_bool(amm, "amm", False)
        market = to_address(market, "market")
        if order_ids is None or (isinstance(order_ids, (list, tuple)) and len(order_ids) == 0):
            raise ValidationError("orderIds", "Pass at least one order id.")
        if not isinstance(order_ids, (list, tuple)):
            raise ValidationError("orderIds", "orderIds must be an array of order ids.")
        ids = [to_uint(o, "orderIds") for o in order_ids]
        if len(set(ids)) != len(ids):
            raise ValidationError("orderIds", "Order ids must not repeat.")
        if len(ids) > MAX_SWEEP_ORDERS:
            raise ValidationError("orderIds", f"A sweep takes at most {MAX_SWEEP_ORDERS} orders (one transaction's gas); "
                                              f"got {len(ids)}. Split it.")
        h = self._resolve_host(market, host)
        me = self._account
        c = self._host_contract(h)
        md = self._market_data(h, market)
        paused = c.functions.paused().call()
        total = parse_amount(budget, int(self.client.mains.token_meta(md["usdc"])["decimals"]), "budget")
        if total == 0:
            raise ValidationError("budget", "The budget must be above 0.")
        if paused:
            raise ValidationError("host paused", "Trading is paused on this market host right now.")
        if md["resolved"]:
            raise ValidationError("market resolved", "This market is resolved. Trading is closed.")
        self._check_outcome(h, market, outcome)
        outcome = int(outcome)
        self._check_pair_unit(md)

        orders = [self._read_order(h, market, i) for i in ids]
        if not amm and not any(o["active"] for o in orders):
            raise ValidationError("orderActive", "None of these orders is still available (all filled or cancelled).")

        plan = self._plan_sweep(h, market, outcome, md, orders, total, amm, me, min_shares, slippage_bps)
        self._refuse_paused_pair(md)

        self._ensure_allowance(md["usdc"], h["address"], total)
        pair_of = self._pair_of(md)
        tokens_of = amount_of(self.client, market)
        token_in = md["usdc"] if amm else ZERO_ADDRESS

        def sweep(p: Dict[str, Any]) -> Dict[str, Any]:
            return self._write(h, c.functions.buyOrdersAndContract(market, outcome, p["ids"], token_in, total,
                                                                   p["min_shares"]))

        skipped_orders: List[Dict[str, Any]] = []
        try:
            tx = sweep(plan)
        except BasisContractError as e:
            blocked = self._unpayable(md["usdc"], me, h["address"], plan["fillable"])
            if not blocked:
                raise
            symbol = pair_of(0).symbol
            gone = {o["order_id"] for o in blocked}
            rest = [o for o in orders if o["order_id"] not in gone]
            if not amm and not any(o["active"] for o in rest):
                raise _seller_blocked(blocked, symbol) from e
            try:
                plan = self._plan_sweep(h, market, outcome, md, rest, total, amm, me, min_shares, slippage_bps)
            except ValidationError as e2:
                raise _seller_blocked(blocked, symbol, str(e2).replace("[basis-sdk] ", "", 1)) from e2
            skipped_orders = [{"order_id": o["order_id"], "seller": o["seller"], "rule": "sellerBlocked"} for o in blocked]
            tx = sweep(plan)
            tx["warnings"].append(
                f"{h['contract']}.buyOrdersAndContract left out order{'s' if len(blocked) > 1 else ''} "
                f"{', '.join(str(o['order_id']) for o in blocked)}: the seller can't receive {symbol} right now (the "
                "token refuses transfers to that wallet). See `skipped`.")
        mins, quoted_shares, quoted_cost = plan["min_shares"], plan["quoted_shares"], plan["quoted_cost"]
        amm_amount, amm_shares = plan["amm_amount"], plan["amm_shares"]
        fills = self._fills_of(tx, h, market, me, pair_of)
        traded = next((e for e in self._events(tx, c, "SharesTraded", h["address"])
                       if _eq(e["marketToken"], market) and _eq(e["buyer"], me) and e["outcomeId"] == outcome), None)
        funded = next((e for e in self._events(tx, c, "BetFunded", h["address"])
                       if _eq(e["marketToken"], market) and _eq(e["buyer"], me)), None)
        if traded:
            amm_leg = {"shares": traded["shares"], "tokens": tokens_of(funded["tokens"] if funded else 0),
                       "fee": tokens_of(traded["fee"]), "paid": pair_of(funded["paid"] if funded else 0),
                       "returned_tokens": tokens_of(0)}
        elif funded:
            amm_leg = {"shares": 0, "tokens": tokens_of(funded["tokens"]), "fee": tokens_of(0), "paid": pair_of(funded["paid"]),
                       "returned_tokens": tokens_of(funded["tokens"])}
        else:
            amm_leg = None
        seen = bool(fills) or amm_leg is not None
        if not seen:
            add_missing_event_warning(tx, h["contract"], "OrderFilled/SharesTraded", ("shares_bought", "spent"))
        shares_bought = (sum(f["amount"] for f in fills if f["outcome_id"] == outcome) + (amm_leg["shares"] if amm_leg else 0)
                         if seen else None)
        spent = (pair_of(sum(f["buyer_paid"].raw for f in fills) + (amm_leg["paid"].raw if amm_leg else 0))
                 if seen else None)
        return {**tx, "skipped": skipped_orders, "min_shares": mins, "quoted_shares": quoted_shares,
                "quoted_cost": pair_of(quoted_cost),
                "amm_amount": pair_of(amm_amount), "amm_shares": amm_shares, "fills": fills, "amm": amm_leg,
                "shares_bought": shares_bought, "spent": spent}

    def _plan_sweep(self, h: Dict[str, str], market: str, outcome: int, md: Dict[str, Any],
                    orders: Sequence[Dict[str, Any]], total: int, amm: bool, me: str, min_shares: Optional[int],
                    slippage_bps: Optional[int]) -> Dict[str, Any]:
        """The quotes of a sweep of ``orders`` (in the order sent) with ``total``: {ids, fillable (the orders the host
        would fill), quoted_shares, quoted_cost, amm_amount, amm_shares, min_shares}, after the balance check. Raises the
        refusals ``buy_orders`` documents."""
        ids = [o["order_id"] for o in orders]
        cap = self._ceiling(h, market, outcome)
        if any(o["active"] and o["outcome_id"] == outcome for o in orders):
            self._check_book_open(h, market)
        remaining = total
        quoted_shares = 0
        skipped: Optional[ValidationError] = None
        fillable: List[Dict[str, Any]] = []
        fills: List[Dict[str, Any]] = []
        for o in orders:
            if not o["active"]:
                continue
            block = (ValidationError("orderOutcome", f"Order {o['order_id']} is on outcome {o['outcome_id']}, not {outcome}.")
                     if o["outcome_id"] != outcome else self._fill_block(o, me, cap))
            if block:
                skipped = skipped or block
                continue
            q = self._quote_budget(h, market, o["order_id"], remaining, me)
            if q["fill"] > 0:
                quoted_shares += q["fill"]
                remaining -= q["total_cost_to_buyer"]
                fillable.append(o)
                fills.append({"order_id": o["order_id"], "seller": o["seller"], "fill": q["fill"],
                              "buyer_tax": q["buyer_tax"]})
            if remaining == 0:
                break
        fees_by_seller: Dict[str, Dict[str, Any]] = {}
        for f in fills:
            if f["buyer_tax"] == 0:
                continue
            k = f["seller"].lower()
            prev = fees_by_seller.get(k, {"fee": 0})["fee"]
            fees_by_seller[k] = {"seller": f["seller"], "fee": prev + f["buyer_tax"]}
        for s in fees_by_seller.values():
            if not self._earn_back_covers(h, market, s["seller"], s["fee"]):
                self._check_fee_path(h, market, md)
                break
        if not amm and quoted_shares == 0 and skipped:
            raise skipped
        amm_amount = 0
        amm_shares = 0
        if amm and remaining > AMM_DUST and not cap["closed"]:
            markets = self.client.private_markets if h["kind"] == "private" else self.client.prediction_markets
            if not _eq(markets.address, h["address"]):
                raise ValidationError(
                    "host", f"An AMM sweep needs the address-book {h['kind']} host ({markets.address}), not {h['address']}."
                )
            chk = markets.check_buy(market, outcome, buyer=me, input=md["usdc"])
            if not chk["can_bet"]:
                raise ValidationError(chk["reason"], chk["message"])
            amm_amount = remaining
            reader = self.client.market_reader
            try:
                reader.quote_bet(market=market, outcome=outcome, input=md["usdc"], amount=remaining, host=h["address"], bettor=me)
                est = reader.estimate_shares_out(h["address"], market, outcome, total, ids, me)
                amm_shares = est - quoted_shares
                quoted_shares = est
            except ValidationError as e:
                if e.rule != "minBet":
                    raise
        if amm and cap["closed"] and quoted_shares == 0:
            raise skipped or ValidationError("Betting closed", f"Betting on outcome {outcome} has closed: only listed shares "
                                                               "can be bought, and none of these orders fills now.")
        quoted_cost = total - remaining + amm_amount
        mins = self._resolve_min(min_shares, slippage_bps, lambda: quoted_shares, "trade", "minShares")
        balance = self._balance_of(md["usdc"], me)
        if balance < quoted_cost:
            raise ValidationError(
                "insufficient balance", f"Not enough pair asset: the sweep costs {quoted_cost}, you hold {balance} (raw).")
        return {"ids": ids, "fillable": fillable, "quoted_shares": quoted_shares, "quoted_cost": quoted_cost,
                "amm_amount": amm_amount, "amm_shares": amm_shares, "min_shares": mins}

    def _unpayable(self, asset: str, buyer: str, control: str, orders: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """The orders of ``orders`` whose seller can't receive ``asset`` right now: a 1-unit ``transfer`` of it from
        ``buyer`` to the seller is refused (simulated), while one to ``control`` (the host) goes through. Only run after
        a fill failed. A transfer the RPC could not answer counts as payable."""
        if not orders:
            return []
        erc20 = self._contract(asset, "ERC20")

        def can_receive(to: str) -> Optional[bool]:
            try:
                return erc20.functions.transfer(Web3.to_checksum_address(to), 1).call({"from": buyer}) is not False
            except Exception as e:  # noqa: BLE001
                return None if rpc_error_kind(e) else False

        if can_receive(control) is not True:
            return []
        answers: Dict[str, Optional[bool]] = {}
        for o in orders:
            k = o["seller"].lower()
            if k not in answers:
                answers[k] = can_receive(o["seller"])
        return [o for o in orders if answers[o["seller"].lower()] is False]


    def get_order(self, market: str, order_id: int, host: Optional[str] = None) -> Dict[str, Any]:
        """One order. An id that was never listed reads as an empty, inactive order.

        Keys: order_id, market, host, host_kind, seller, outcome_id, amount (shares still for sale, raw 18 dec),
        total_amount (listed originally), filled, price_per_share (whole pair-asset units per share x 1e18; 0 = the
        pool's live price at fill time, only while betting on the outcome is open), price ("2.5" or "market"),
        is_market_price, active (not cancelled, not fully filled)."""
        market = to_address(market, "market")
        h = self._resolve_host(market, host)
        return self._read_order(h, market, to_uint(order_id, "orderId"))

    def get_market_orders(self, market: str, active_only: bool = False, outcome: Optional[int] = None,
                          host: Optional[str] = None) -> List[Dict[str, Any]]:
        """Every order listed on a market (ids 0 .. nextOrderId-1), optionally only active ones / one outcome."""
        market = to_address(market, "market")
        h = self._resolve_host(market, host)
        nxt = self._host_contract(h).functions.nextOrderId(market).call()
        out = [self._read_order(h, market, i) for i in range(nxt)]
        return [o for o in out if (not active_only or o["active"]) and (outcome is None or o["outcome_id"] == outcome)]

    def get_locked_shares(self, market: str, outcome: int, user: Optional[str] = None, host: Optional[str] = None) -> int:
        """Shares (raw, 18 decimals) of ``outcome`` that ``user`` (default: the signer) has locked in active listings. A
        listing needs held - locked >= amount."""
        market = to_address(market, "market")
        who = self._account if user is None else to_address(user, "user")
        h = self._resolve_host(market, host)
        o = self._outcome_id(outcome)
        return self._host_contract(h).functions.sharesLockedInOrders(market, who, o).call()

    def get_free_shares(self, market: str, outcome: int, user: Optional[str] = None, host: Optional[str] = None) -> int:
        """Shares (raw, 18 decimals) of ``outcome`` that ``user`` (default: the signer) can still list: held minus
        locked."""
        market = to_address(market, "market")
        who = self._account if user is None else to_address(user, "user")
        h = self._resolve_host(market, host)
        o = self._outcome_id(outcome)
        c = self._host_contract(h)
        held = c.functions.getUserShares(market, who, o).call()
        locked = c.functions.sharesLockedInOrders(market, who, o).call()
        return held - locked if held > locked else 0

    def get_next_order_id(self, market: str, host: Optional[str] = None) -> int:
        """The id the next listing on ``market`` gets (= the number of orders ever listed)."""
        market = to_address(market, "market")
        h = self._resolve_host(market, host)
        return self._host_contract(h).functions.nextOrderId(market).call()

    def get_buy_order_cost(self, market: str, order_id: int, fill: HumanAmount, buyer: Optional[str] = None,
                           host: Optional[str] = None) -> Dict[str, Amount]:
        """Cost of filling ``fill`` shares (int raw, 18 decimals, or a human str/float/Decimal) of an order, in the
        market's pair asset, with ``buyer``'s fee (default: the signer). On the book the buyer pays the fee, always:
        {'base_cost' (the fill's base price, before the fee), 'buyer_tax' (the buyer's fee on top of the price),
        'total_cost_to_buyer' (the price + the buyer's fee: ``buy_order``'s ``max_cost`` is derived from it),
        'net_to_seller' (the whole price; a seller who minted sets may also earn back part of the buyer's fee)} as
        Amounts. A plain cost sum: it does not check that the order can fill (``get_buy_order_amounts_out`` does)."""
        market = to_address(market, "market")
        who = self._signer if buyer is None else to_address(buyer, "buyer")
        h = self._resolve_host(market, host)
        q = self._quote_fill(h, market, to_uint(order_id, "orderId"), parse_amount(fill, 18, "fill"), who)
        amt = self._pair_amounter(h, market)
        return {"base_cost": amt(q["base_usdc"]), "buyer_tax": amt(q["buyer_tax"]),
                "total_cost_to_buyer": amt(q["total_cost_to_buyer"]), "net_to_seller": amt(q["net_to_seller"])}

    def get_buy_order_amounts_out(self, market: str, order_id: int, budget: HumanAmount, buyer: Optional[str] = None,
                                  host: Optional[str] = None) -> Dict[str, Any]:
        """Shares a pair-asset ``budget`` (int raw, or a human str/float/Decimal in the pair asset's decimals) fills on
        one order, with ``buyer``'s fee (default: the signer). {'fill' (raw shares; 0 for a filled or cancelled order,
        for the buyer's own order, for an order priced above the book's cap, and when the fill would be worth less than 1
        raw unit), 'base_cost', 'buyer_tax', 'total_cost_to_buyer'}."""
        market = to_address(market, "market")
        who = self._signer if buyer is None else to_address(buyer, "buyer")
        h = self._resolve_host(market, host)
        amt = self._pair_amounter(h, market)
        raw = parse_amount(budget, amt(0).decimals, "budget")
        q = self._quote_budget(h, market, to_uint(order_id, "orderId"), raw, who)
        return {"fill": q["fill"], "base_cost": amt(q["base_usdc"]), "buyer_tax": amt(q["buyer_tax"]),
                "total_cost_to_buyer": amt(q["total_cost_to_buyer"])}

    def get_share_price(self, market: str, outcome: int, host: Optional[str] = None) -> Dict[str, Any]:
        """The book's price cap of ``outcome`` now and whether betting on it has closed: {'price' (whole pair-asset units
        per share, scaled by 1e18), 'closed'}. An order fills only at or below the cap. While betting is open the cap is
        the pool's live price (a market-priced order fills at it); once it has closed (its close, a live proposal, a
        first panel vote, the result), 99% of the most one share can be paid, and market-priced orders no longer fill
        (a new listing needs a price). It moves with bets and with the market token's price. 0 while nothing can fill
        (resolved, a possible void, a closed outcome nobody holds)."""
        market = to_address(market, "market")
        h = self._resolve_host(market, host)
        self._market_data(h, market)
        self._check_outcome(h, market, outcome)
        return self._ceiling(h, market, int(outcome))

    def is_book_open(self, market: str, host: Optional[str] = None) -> bool:
        """Whether the book trades now on ``market``: fills of sell orders and sales into buy offers. False while the host
        is paused, the market is resolved, or a void is possible (INVALID proposed, or backed by a panel vote). Listing,
        repricing and cancelling stay open while it is False (not after the result)."""
        market = to_address(market, "market")
        h = self._resolve_host(market, host)
        return bool(self._host_contract(h).functions.bookOpen(market).call())


    def place_buy_offer(self, market: str, outcome: int, amount: HumanAmount,
                        price_per_share: Union[int, str, float, Decimal], host: Optional[str] = None) -> Dict[str, Any]:
        """Leave a buy offer: ``amount`` shares of ``outcome`` (int raw, 18 decimals, or a human str/float/Decimal) at
        ``price_per_share`` (pair asset per share: a str/float/Decimal like 0.42, or an int scaled by 1e18; 0.001 to
        1,000,000, never 0). Locks the price of the shares plus your fee in the market's pair asset (approved to the
        host, with a little headroom in case your fee rate moves before it lands); holders sell into it at its price,
        any time before the result, and what it does not use comes back when it is done or cancelled. It fills only
        while its price is at or under the book's cap (``get_share_price``): above it, it waits. Worth at least one unit
        of the market's main ('order too small'). Refused before the approval: host paused ('host paused'), unknown or
        resolved market, outcome out of range ('outcome'), the pair asset's decimals ('pair unit'), the balance
        ('insufficient balance'), a paused pair asset ('pair asset paused'). Both hosts. Nothing refunds an open offer at
        the result: cancel it to collect. Returns the tx plus {'offer_id' (``BuyOfferCreated``; None when the event is
        missing), 'amount' (shares, raw), 'price_per_share' (sent, 1e18 scale), 'escrow' (the money locked, an
        ``Amount`` in the pair asset: ``BuyOfferCreated.escrow``, the quote when the event is missing)}."""
        market = to_address(market, "market")
        price = parse_book_price(price_per_share, False)
        shares = parse_amount(amount, 18, "amount")
        if shares == 0:
            raise ValidationError("amount", "Offer to buy at least some shares (amount must be above 0).")
        self._outcome_id(outcome)
        h = self._resolve_host(market, host)
        me = self._account
        c = self._host_contract(h)
        md = self._market_data(h, market)
        paused = c.functions.paused().call()
        if paused:
            raise ValidationError("host paused", "Trading is paused on this market host right now: no new buy offers.")
        if md["resolved"]:
            raise ValidationError("market resolved", "This market is resolved. No new buy offers.")
        self._check_outcome(h, market, outcome)
        outcome = int(outcome)
        self._check_pair_unit(md)
        base = self._check_min_order(md, shares, price, "buy offer")
        rate = int(self.client.taxes.get_tax_rate(market, me))
        escrow = base + base * rate // 10_000
        balance = self._balance_of(md["usdc"], me)
        if balance < escrow:
            raise ValidationError("insufficient balance", f"Not enough pair asset: the offer locks {escrow} (the price plus "
                                                          f"your fee), you hold {balance} (raw).")
        self._refuse_paused_pair(md)
        with_headroom = escrow + base * _ESCROW_HEADROOM_BPS // 10_000
        self._ensure_allowance(md["usdc"], h["address"], min(with_headroom, balance))
        pair_of = self._pair_of(md)
        tx = self._write(h, c.functions.placeBuyOffer(market, outcome, shares, price))
        ev = next((e for e in self._events(tx, c, "BuyOfferCreated", h["address"])
                   if _eq(e["marketToken"], market) and _eq(e["buyer"], me)), None)
        if ev is None:
            add_missing_event_warning(tx, h["contract"], "BuyOfferCreated", ("offer_id",))
        return {**tx, "offer_id": ev["offerId"] if ev else None, "amount": shares, "price_per_share": price,
                "escrow": pair_of(ev["escrow"] if ev else escrow)}

    def cancel_buy_offer(self, market: str, offer_id: int, host: Optional[str] = None) -> Dict[str, Any]:
        """Cancel one of your buy offers and take back what is left of its money, or collect what a finished offer
        could not refund. Any time: also while paused and after the result. Refused before sending when the offer is
        not yours (or does not exist) or has nothing left ('offerBuyer' / 'nothing to refund'). Returns the tx plus
        {'offer_id', 'refund' (``BuyOfferClosed.refund``, an ``Amount`` in the pair asset; None when the event is
        missing)}."""
        market = to_address(market, "market")
        oid = to_uint(offer_id, "offerId")
        h = self._resolve_host(market, host)
        me = self._account
        offer = self._read_buy_offer(h, market, oid)
        if not _eq(offer["buyer"], me):
            raise ValidationError("offerBuyer", f"Buy offer {oid} is not yours (or does not exist).")
        if not offer["refundable"]:
            raise ValidationError("nothing to refund", f"Buy offer {oid} is closed and has nothing left to return.")
        md = self._market_data(h, market)
        pair_of = self._pair_of(md)
        c = self._host_contract(h)
        tx = self._write(h, c.functions.cancelBuyOffer(market, oid))
        evs = [e for e in self._events(tx, c, "BuyOfferClosed", h["address"])
               if _eq(e["marketToken"], market) and e["offerId"] == oid]
        if not evs:
            add_missing_event_warning(tx, h["contract"], "BuyOfferClosed", ("refund",))
        return {**tx, "offer_id": oid, "refund": pair_of(evs[-1]["refund"]) if evs else None}

    def get_buy_offers(self, market: str, active_only: bool = False, outcome: Optional[int] = None,
                       buyer: Optional[str] = None, host: Optional[str] = None) -> List[Dict[str, Any]]:
        """Every buy offer on a market (ids 0 .. next-1), optionally only active ones, one outcome, or one buyer (dicts:
        see the module docstring). Escrows are raw pair asset. An offer with ``refundable`` set still holds money its
        buyer can collect (``cancel_buy_offer``), also after the result. ``active_only`` must be a real bool
        ('activeOnly'), ``outcome`` 0-255 ('outcome'), ``buyer`` an address ('buyer'), before any read."""
        market = to_address(market, "market")
        active_only = to_bool(active_only, "activeOnly", False)
        if outcome is not None:
            self._outcome_id(outcome)
        who = None if buyer is None else to_address(buyer, "buyer")
        h = self._resolve_host(market, host)
        c = self._host_contract(h)
        nxt = c.functions.nextBuyOfferId(market).call()
        out: List[Dict[str, Any]] = []
        for start in range(0, nxt, READ_BATCH):
            ids = list(range(start, min(start + READ_BATCH, nxt)))
            rows = multicall(self.client, [(c.functions.marketBuyOffers(market, i), h["contract"]) for i in ids])
            out.extend(_buy_offer_of(h, market, i, r) for i, r in zip(ids, rows))
        return [r for r in out if (not active_only or r["active"]) and (outcome is None or r["outcome_id"] == outcome)
                and (who is None or _eq(r["buyer"], who))]

    def cancel_against_offer(self, market: str, offer_id: int) -> Dict[str, Any]:
        """Cancel one of your offers against outcomes (public markets) and take back what is left of its money, or
        collect what a finished offer could not refund. Any time: also while paused and after the result. Refused
        before sending when the offer is not yours (or does not exist) or has nothing left ('offerBuyer' / 'nothing to
        refund'). ``client.get_claimables`` lists the offers that still hold money. Returns the tx plus {'offer_id',
        'refund' (an ``Amount`` in the pair asset, read from the cancel's event; None when the event is missing)}."""
        market = to_address(market, "market")
        oid = to_uint(offer_id, "offerId")
        h = self._public_host()
        me = self._account
        c = self._contract(h["address"], "TrancheMarket")
        offer = _against_offer_of(h, market, oid, c.functions.marketBundleOffers(market, oid).call(), 0)
        if not _eq(offer["buyer"], me):
            raise ValidationError("offerBuyer", f"Offer against {oid} is not yours (or does not exist).")
        if not offer["refundable"]:
            raise ValidationError("nothing to refund", f"Offer against {oid} is closed and has nothing left to return.")
        md = self._market_data(h, market)
        pair_of = self._pair_of(md)
        tx = self._write(h, c.functions.cancelBundleOffer(market, oid))
        evs = [e for e in self._events(tx, c, "BundleOfferClosed", h["address"])
               if _eq(e["marketToken"], market) and e["bundleId"] == oid]
        if not evs:
            add_missing_event_warning(tx, h["contract"], "BundleOfferClosed", ("refund",))
        return {**tx, "offer_id": oid, "refund": pair_of(evs[-1]["refund"]) if evs else None}

    def get_against_offers(self, market: str, active_only: bool = False, buyer: Optional[str] = None
                           ) -> List[Dict[str, Any]]:
        """Every offer against outcomes on a public market (ids 0 .. next-1), optionally only active ones or one
        buyer's. Dicts: offer_id, market, host, buyer, outcomes (the outcomes it pays on: every outcome but the ones it
        is against), units (payout still wanted, raw market tokens), price_per_unit (pair asset per unit of payout x
        1e18), price (a decimal string), active (still taking sales), escrow (the money still locked, raw pair asset),
        refundable (money its buyer can take back now with ``cancel_against_offer``: an open offer, or a done one whose
        refund was refused). None on a private market. ``active_only`` must be a real bool ('activeOnly'), ``buyer`` an
        address ('buyer'), before any read."""
        market = to_address(market, "market")
        active_only = to_bool(active_only, "activeOnly", False)
        who = None if buyer is None else to_address(buyer, "buyer")
        h = self._public_host()
        c = self._contract(h["address"], "TrancheMarket")
        nxt = c.functions.nextBundleOfferId(market).call()
        if nxt == 0:
            return []
        n = int(c.functions.getNumOutcomes(market).call())
        out: List[Dict[str, Any]] = []
        for start in range(0, nxt, READ_BATCH):
            ids = list(range(start, min(start + READ_BATCH, nxt)))
            rows = multicall(self.client, [(c.functions.marketBundleOffers(market, i), h["contract"]) for i in ids])
            out.extend(_against_offer_of(h, market, i, r, n) for i, r in zip(ids, rows))
        return [r for r in out if (not active_only or r["active"]) and (who is None or _eq(r["buyer"], who))]


    def quote_sell_into_buy_offers(self, market: str, outcome: int, shares: HumanAmount,
                                   offer_ids: Optional[Sequence[int]] = None, seller: Optional[str] = None,
                                   host: Optional[str] = None) -> Dict[str, Any]:
        """What selling ``shares`` of ``outcome`` (int raw, 18 decimals, or a human str/float/Decimal) into buy offers
        pays now: the offers it goes into (``offer_ids``, or picked: the outcome's offers that can take a sale now, the
        best price first, as many as the shares need, at most 24), the shares they take and what you receive (each
        offer's whole price; the buyers pay their own fee). ``seller``: whose shares and earn-back (default the
        signer). Returns {'outcome', 'shares' (asked, raw), 'offer_ids', 'sold' (shares the offers take, raw), 'net'
        (what the seller receives, an ``Amount`` in the pair asset), 'blocked' ({'reason', 'message'} when
        ``sell_into_buy_offers`` would refuse it now: 'host paused', 'market resolved', 'Book closed', 'Unlocked
        shares', 'no buy offers'; else None)}. Both hosts."""
        market = to_address(market, "market")
        outcome = self._outcome_id(outcome)
        amount = parse_amount(shares, 18, "shares")
        if amount == 0:
            raise ValidationError("shares", "Sell at least some shares (shares must be above 0).")
        ids_in = None if offer_ids is None else _sale_offer_ids(offer_ids)
        who = self._account if seller is None else to_address(seller, "seller")
        h = self._resolve_host(market, host)
        md = self._market_data(h, market)
        self._check_outcome(h, market, outcome)
        return self._sale_quote(h, market, md, outcome, amount, ids_in, who)

    def sell_into_buy_offers(self, market: str, outcome: int, shares: HumanAmount,
                             offer_ids: Optional[Sequence[int]] = None, min_net: Optional[int] = None,
                             slippage_bps: Optional[int] = None, host: Optional[str] = None) -> Dict[str, Any]:
        """Sell ``shares`` of ``outcome`` (int raw, 18 decimals, or a human str/float/Decimal) into the buy offers
        waiting on it: each offer pays its whole price, and its buyer pays their fee on top out of its locked money.
        The offers are ``offer_ids`` (in that order, at most 24) or picked as ``quote_sell_into_buy_offers`` does; an
        offer that can no longer take a sale when it lands is passed over, as on chain. ``min_net`` (the least pair
        asset to receive, raw) defaults to the quote less the slippage; an explicit one above the quote is refused
        ('minNet'). Refused before sending: the quote's ``blocked`` reasons, ``offer_ids`` not 1 to 24 whole numbers
        without repeats ('offerIds'), a host that cannot take the buyers' fees ('convert closed', 'pair not active'), a
        paused pair asset ('pair asset paused'). Shares in sell orders are locked: cancel those to sell them here.
        Returns the tx plus {'outcome', 'offer_ids', 'min_net' (Amount), 'sold' (shares, raw; None when the logs show
        none), 'net' (Amount received; None likewise), 'sales': [{'offer_id', 'buyer', 'amount', 'base',
        'buyer_paid', 'seller_net'}] (``BuyOfferFilled``)}. Both hosts."""
        market = to_address(market, "market")
        outcome = self._outcome_id(outcome)
        amount = parse_amount(shares, 18, "shares")
        if amount == 0:
            raise ValidationError("shares", "Sell at least some shares (shares must be above 0).")
        ids_in = None if offer_ids is None else _sale_offer_ids(offer_ids)
        min_in = opt_uint(min_net, "minNet")
        if min_in == 0:
            raise ValidationError("minNet", "A zero minNet is never sent; omit it to derive it from a quote.")
        if slippage_bps is not None:
            validate_slippage_bps(slippage_bps)
        me = self._account
        h = self._resolve_host(market, host)
        md = self._market_data(h, market)
        self._check_outcome(h, market, outcome)
        q = self._sale_quote(h, market, md, outcome, amount, ids_in, me)
        if q["blocked"]:
            raise ValidationError(q["blocked"]["reason"], q["blocked"]["message"])
        net = q["net"].raw
        if min_in is not None and min_in > net:
            raise ValidationError("minNet", f"minNet {min_in} is above what this sale pays now ({net}): lower it, or omit it.")
        floor = min_in if min_in is not None else min_with_slippage(
            net, slippage_bps if slippage_bps is not None else self.client.slippage_bps["trade"])
        if floor == 0:
            raise ValidationError("minNet", f"The quote ({net}) rounds to a zero minNet: sell more.")
        self._check_fee_path(h, market, md)
        self._refuse_paused_pair(md)
        pair_of = self._pair_of(md)
        c = self._host_contract(h)
        tx = self._write(h, c.functions.sellIntoBuyOffers(market, outcome, q["offer_ids"], amount, floor))
        sales = [{
            "offer_id": e["offerId"], "buyer": e["buyer"], "amount": e["amount"], "base": pair_of(e["base"]),
            "buyer_paid": pair_of(e["buyerPaid"]), "seller_net": pair_of(e["sellerNet"]),
        } for e in self._events(tx, c, "BuyOfferFilled", h["address"]) if _eq(e["marketToken"], market) and _eq(e["seller"], me)]
        if not sales:
            add_missing_event_warning(tx, h["contract"], "BuyOfferFilled", ("sold", "net"))
        return {**tx, "outcome": outcome, "offer_ids": q["offer_ids"], "min_net": pair_of(floor),
                "sold": sum(x["amount"] for x in sales) if sales else None,
                "net": pair_of(sum(x["seller_net"].raw for x in sales)) if sales else None,
                "sales": sales}

    def _sale_quote(self, h: Dict[str, str], market: str, md: Dict[str, Any], outcome: int, amount: int,
                    ids_in: Optional[List[int]], seller: str) -> Dict[str, Any]:
        """A sale of ``amount`` shares of ``outcome`` by ``seller``: the offers (given, else picked), the host's own
        quote, and why it would be refused now."""
        pair_of = self._pair_of(md)

        def out(ids, sold, net, blocked):
            return {"outcome": outcome, "shares": amount, "offer_ids": ids, "sold": sold, "net": pair_of(net),
                    "blocked": blocked}

        c = self._host_contract(h)
        paused = c.functions.paused().call()
        book_open = c.functions.bookOpen(market).call()
        if paused:
            return out(ids_in or [], 0, 0, {"reason": "host paused", "message": "Trading is paused on this market host "
                                                                                 "right now: no sales into buy offers."})
        if md["resolved"]:
            return out(ids_in or [], 0, 0, {"reason": "market resolved",
                                            "message": "This market is resolved: no sales into buy offers."})
        if not book_open:
            return out(ids_in or [], 0, 0, {"reason": "Book closed", "message": "Buy offers take no sales while the market "
                                            "might be voided (INVALID is proposed or backed by a vote)."})
        held = c.functions.getUserShares(market, seller, outcome).call()
        locked = c.functions.sharesLockedInOrders(market, seller, outcome).call()
        free = held - locked if held > locked else 0
        if free < amount:
            more = " (shares in sell orders are locked: cancel those to sell them here)" if locked > 0 else ""
            return out(ids_in or [], 0, 0, {"reason": "Unlocked shares",
                                            "message": f"{seller} holds {free} unlisted shares of outcome {outcome} (raw), "
                                                       f"below the {amount} to sell{more}."})
        ids = ids_in
        if ids is None:
            cap = self._ceiling(h, market, outcome)
            offers = [b for b in self.get_buy_offers(market, active_only=True, outcome=outcome, host=h["kind"])
                      if not _eq(b["buyer"], seller) and b["price_per_share"] <= cap["price"] and b["escrow"] > 0]
            offers.sort(key=lambda b: (-b["price_per_share"], b["offer_id"]))
            ids, room = [], 0
            for b in offers:
                if room >= amount or len(ids) >= MAX_SALE_OFFERS:
                    break
                ids.append(b["offer_id"])
                room += b["amount"]
        if not ids:
            return out([], 0, 0, {"reason": "no buy offers",
                                   "message": f"No buy offer on outcome {outcome} takes a sale now (none open at or under "
                                              "the book's cap, or only your own)."})
        sold, net = c.functions.quoteSellIntoBuyOffers(market, outcome, ids, amount, seller).call()
        if sold == 0:
            return out(ids, 0, 0, {"reason": "no buy offers",
                                   "message": f"None of buy offers {', '.join(str(i) for i in ids)} takes a sale of outcome "
                                              f"{outcome} now (done, another outcome, your own, or priced above the book's "
                                              "cap)."})
        return out(ids, sold, net, None)


    def quote_against_offer(self, market: str, against: Union[int, Sequence[int]], units: HumanAmount,
                            price_per_unit: Union[int, str, float, Decimal], buyer: Optional[str] = None) -> Dict[str, Any]:
        """What an offer against ``against`` (one outcome or a list: the offer pays if any other outcome wins) for
        ``units`` of payout (int raw market tokens, or a human str/float/Decimal) at ``price_per_unit`` (pair asset per
        unit of payout: a str/float/Decimal like 0.4, or an int scaled by 1e18) would lock, for ``buyer`` (default the
        signer). Returns {'market', 'against', 'outcomes' (it pays on), 'units', 'price_per_unit', 'cost' (units x
        price), 'fee' (the buyer's), 'escrow' (both; ``Amount``s in the pair asset), 'ceiling' (the most a unit fills
        at now, pair asset per unit x 1e18: 99% of a market token at its live price), 'fills_now' (price at or under
        it), 'blocked' ({'reason', 'message'} when ``place_against_offer`` would refuse it now; else None)}."""
        market = to_address(market, "market")
        lst = _against_list(against)
        price = parse_book_price(price_per_unit, False)
        amount = parse_amount(units, 18, "units")
        if amount == 0:
            raise ValidationError("units", "units must be above 0: the payout wanted, in market tokens.")
        who = self._account if buyer is None else to_address(buyer, "buyer")
        return self._against_quote(market, lst, amount, price, who)

    def place_against_offer(self, market: str, against: Union[int, Sequence[int]], units: HumanAmount,
                            price_per_unit: Union[int, str, float, Decimal]) -> Dict[str, Any]:
        """Bet against outcomes: offer to buy a payout of ``units`` market tokens (int raw, or a human
        str/float/Decimal) if any outcome but ``against`` wins (one outcome, "NO on it", or a list), at
        ``price_per_unit`` of the pair asset per unit of payout (a str/float/Decimal like 0.4, or an int scaled by 1e18;
        0.001 to 1,000,000). Public winner-takes-all markets, once betting has closed. Locks the price of the payout
        plus your fee (approved to the host with a little headroom for a fee change); sellers of the other outcomes
        fill it, all of them together or not at all, and part of it can fill. It fills only while its price is at or
        under 99% of a market token at its live price (``quote_against_offer()["ceiling"]``): above it, it waits. Worth
        at least one unit of the market's main. Cancel it with ``cancel_against_offer`` (also what is left after the
        result). Refused before the approval: ``against`` not 1 or more outcomes without repeats that leave at least
        one ('against' / 'outcome'), sets not open ('Sets closed', naming why: a private, open-ended or podium market,
        betting still open, paused, resolved, the book stopped, more than 150 outcomes), a presale token without your
        wallet on its whitelist ('not whitelisted'), 'pair unit', 'order too small', 'insufficient balance', a paused
        pair asset. Returns the tx plus {'offer_id' (None when the event is missing), 'against', 'outcomes', 'units',
        'price_per_unit', 'escrow' (Amount)}."""
        market = to_address(market, "market")
        lst = _against_list(against)
        price = parse_book_price(price_per_unit, False)
        amount = parse_amount(units, 18, "units")
        if amount == 0:
            raise ValidationError("units", "units must be above 0: the payout wanted, in market tokens.")
        me = self._account
        q = self._against_quote(market, lst, amount, price, me)
        if q["blocked"]:
            raise ValidationError(q["blocked"]["reason"], q["blocked"]["message"])
        h = self._public_host()
        md = self._market_data(h, market)
        balance = self._balance_of(md["usdc"], me)
        if balance < q["escrow"].raw:
            raise ValidationError("insufficient balance", f"Not enough pair asset: the offer locks {q['escrow'].raw} (the "
                                                          f"price plus your fee), you hold {balance} (raw).")
        self._refuse_paused_pair(md)
        with_headroom = q["escrow"].raw + q["cost"].raw * _ESCROW_HEADROOM_BPS // 10_000
        self._ensure_allowance(md["usdc"], h["address"], min(with_headroom, balance))
        pair_of = self._pair_of(md)
        c = self._contract(h["address"], "TrancheMarket")
        tx = self._write(h, c.functions.placeBundleOffer(market, _mask_of(q["outcomes"]), amount, price))
        ev = next((e for e in self._events(tx, c, "BundleOfferCreated", h["address"])
                   if _eq(e["marketToken"], market) and _eq(e["buyer"], me)), None)
        if ev is None:
            add_missing_event_warning(tx, h["contract"], "BundleOfferCreated", ("offer_id",))
        return {**tx, "offer_id": ev["bundleId"] if ev else None, "against": q["against"], "outcomes": q["outcomes"],
                "units": amount, "price_per_unit": price, "escrow": pair_of(ev["escrow"]) if ev else q["escrow"]}

    def _against_quote(self, market: str, lst: List[int], units: int, price: int, buyer: str) -> Dict[str, Any]:
        """The figures and refusals of an offer against ``lst`` on ``market`` (the public host), for ``buyer``."""
        h = self._public_host()
        c = self._contract(h["address"], "TrancheMarket")
        md = self._market_data(h, market)
        n = int(c.functions.getNumOutcomes(market).call())
        bad = next((x for x in lst if x >= n), None)
        if bad is not None:
            raise ValidationError("outcome", f"Outcome {bad} is out of range (the market has {n}).")
        if len(lst) >= n:
            raise ValidationError("against", f"An offer must pay on at least one outcome: it can't be against all {n}.")
        outcomes = [i for i in range(n) if i not in lst]
        info = self.client.mains.get(md["ecosystem"])
        rate = int(self.client.taxes.get_tax_rate(market, buyer))
        tok = self._contract(market, "FactoryToken").functions
        token_price = tok.getPairPrice().call()
        cost = units * price * info.pair_unit // (PRICE_ONE * PRICE_ONE)
        fee = cost * rate // 10_000
        ceiling = _UNIT_CEILING_BP * 10 ** 14 * token_price // info.pair_unit
        pair_of = self._pair_of(md)
        blocked = self._against_block(h, market, md, n)
        if not blocked and tok.frozen().call() and not tok.whitelisted(buyer).call():
            blocked = {"reason": "not whitelisted",
                       "message": f"Market token {market} is still in its presale and {buyer} is not on its whitelist."}
        if not blocked:
            meta = self.client.mains.token_meta(md["usdc"])
            if 10 ** int(meta["decimals"]) != info.pair_unit:
                blocked = {"reason": "pair unit", "message": "The order book can't settle in this market's currency (pair "
                                                             "asset decimals do not match the main's PAIR_UNIT)."}
        if not blocked:
            minimum = self._min_order_of(md)
            if cost < minimum:
                d = int(info.pair_decimals)
                blocked = {"reason": "order too small",
                           "message": f"An offer against outcomes must be worth at least one unit of the market's main "
                                      f"({format_units(minimum, d)} {info.pair_symbol}); this one is worth "
                                      f"{format_units(cost, d)}."}
        return {"market": market, "against": sorted(lst), "outcomes": outcomes, "units": units, "price_per_unit": price,
                "cost": pair_of(cost), "fee": pair_of(fee), "escrow": pair_of(cost + fee), "ceiling": ceiling,
                "fills_now": price <= ceiling, "blocked": blocked}

    def _against_block(self, h: Dict[str, str], market: str, md: Dict[str, Any], n: Optional[int]) -> Optional[Dict[str, str]]:
        """Why offers against outcomes can't be placed or filled on ``market`` now ('Sets closed', naming why), or
        None: the host paused, the market resolved, open-ended, betting still open (before end_time), the book stopped,
        more than 150 outcomes, or (placing only, ``n`` given) a podium market (a payout by place has no single
        price)."""
        c = self._contract(h["address"], "TrancheMarket")
        paused = c.functions.paused().call()
        book_open = c.functions.bookOpen(market).call()
        now = self.web3.eth.get_block("latest")["timestamp"]
        outcomes = n if n is not None else int(c.functions.getNumOutcomes(market).call())

        def closed(why):
            return {"reason": "Sets closed", "message": f"Offers against outcomes are not open on market {market}: {why}."}
        if paused:
            return closed("the public market host is paused")
        if md["resolved"]:
            return closed("it is resolved")
        if md["end_time"] == 0:
            return closed("it is open-ended (they trade only on a dated market, once betting has closed)")
        if now < md["end_time"]:
            return closed(f"betting is open until {md['end_time']} (chain time {now}); they open once it has closed")
        if not book_open:
            return closed("the book is stopped while the market might be voided (INVALID is proposed or backed by a vote)")
        if outcomes > _MAX_AGAINST_OUTCOMES:
            return closed(f"it has {outcomes} outcomes; at most {_MAX_AGAINST_OUTCOMES}")
        if n is not None and len(c.functions.getTrancheBP(market).call()) != 1:
            return closed("it pays by place (a podium market): offers against outcomes need a winner-takes-all market")
        return None

    def quote_fill_against_offer(self, market: str, offer_id: int, units: Union[HumanAmount, str],
                                 ask_ids: Optional[Sequence[int]] = None) -> Dict[str, Any]:
        """What filling ``units`` of offer against outcomes ``offer_id`` (int raw market tokens of payout, a human
        str/float/Decimal, or "max": all it has left that its money pays for) from sell orders leaves you: one priced
        sell order per outcome it pays on (``ask_ids``, in outcome order, or the cheapest that hold enough), each
        handing the offer's buyer the shares that pay those units if its outcome wins, at the order's price. The offer
        pays its price for the units (its buyer pays their fee on top); you keep what the orders leave of it. You pay
        nothing but gas, and may be the seller of the orders yourself. Returns {'offer_id', 'buyer', 'outcomes',
        'units', 'ask_ids', 'legs': [{'outcome', 'order_id', 'seller', 'shares', 'cost'}], 'pays', 'spent',
        'leftover' (``Amount``s in the pair asset), 'blocked' ({'reason', 'message'} when ``fill_against_offer`` would
        refuse it now; else None)}."""
        market = to_address(market, "market")
        oid = to_uint(offer_id, "offerId")
        units_in = "max" if units == "max" else parse_amount(units, 18, "units")
        if units_in == 0:
            raise ValidationError("units", "units must be above 0 (or 'max').")
        asks = None if ask_ids is None else _ask_id_list(ask_ids)
        return self._fill_quote(market, oid, units_in, asks)

    def fill_against_offer(self, market: str, offer_id: int, units: Union[HumanAmount, str],
                           ask_ids: Optional[Sequence[int]] = None, min_leftover: Optional[int] = None) -> Dict[str, Any]:
        """Fill ``units`` of an offer against outcomes from sell orders (see ``quote_fill_against_offer``): you keep
        what the orders leave of the offer's price, at least ``min_leftover`` (raw; default: the quoted leftover, so an
        order repriced meanwhile makes it revert instead of leaving you less). Nothing to approve: the offer's locked
        money pays the sellers. Refused before sending: the quote's ``blocked`` reasons ('Sets closed', 'bundle',
        'above ceiling', 'set too small', 'ask' / 'no ask' / 'one ask per option', 'asks above the bundle'), an explicit
        ``min_leftover`` above the quote ('minLeftover'), a host that cannot take the fees ('convert closed', 'pair not
        active'), a paused pair asset. Returns the tx plus {'offer_id', 'units', 'ask_ids', 'min_leftover' (Amount),
        'fills' (``OrderFilled`` of the legs), 'pays', 'buyer_paid', 'leftover' (``BundleOfferFilled``; None when
        missing)}."""
        market = to_address(market, "market")
        oid = to_uint(offer_id, "offerId")
        units_in = "max" if units == "max" else parse_amount(units, 18, "units")
        if units_in == 0:
            raise ValidationError("units", "units must be above 0 (or 'max').")
        asks = None if ask_ids is None else _ask_id_list(ask_ids)
        min_in = opt_uint(min_leftover, "minLeftover")
        q = self._fill_quote(market, oid, units_in, asks)
        if q["blocked"]:
            raise ValidationError(q["blocked"]["reason"], q["blocked"]["message"])
        left = q["leftover"].raw
        if min_in is not None and min_in > left:
            raise ValidationError("minLeftover", f"minLeftover {min_in} is above what this fill leaves you now ({left}): "
                                                 "lower it, or omit it.")
        floor = min_in if min_in is not None else left
        h = self._public_host()
        md = self._market_data(h, market)
        self._check_fee_path(h, market, md)
        self._refuse_paused_pair(md)
        pair_of = self._pair_of(md)
        c = self._contract(h["address"], "TrancheMarket")
        tx = self._write(h, c.functions.fillBundleOffer(market, oid, q["ask_ids"], q["units"], floor))
        fills = self._fills_of(tx, h, market, q["buyer"], pair_of)
        ev = next((e for e in self._events(tx, c, "BundleOfferFilled", h["address"])
                   if _eq(e["marketToken"], market) and e["bundleId"] == oid), None)
        if ev is None:
            add_missing_event_warning(tx, h["contract"], "BundleOfferFilled", ("pays", "buyer_paid", "leftover"))
        return {**tx, "offer_id": oid, "units": q["units"], "ask_ids": q["ask_ids"], "min_leftover": pair_of(floor),
                "fills": fills, "pays": pair_of(ev["base"]) if ev else None,
                "buyer_paid": pair_of(ev["buyerPaid"]) if ev else None, "leftover": pair_of(ev["leftover"]) if ev else None}

    def _fill_quote(self, market: str, oid: int, units_in: Union[int, str], asks: Optional[List[int]]) -> Dict[str, Any]:
        """A fill of offer against outcomes ``oid``: the units, the legs (given orders, else the cheapest that fit),
        the money, and why it would be refused."""
        h = self._public_host()
        c = self._contract(h["address"], "TrancheMarket")
        md = self._market_data(h, market)
        n = int(c.functions.getNumOutcomes(market).call())
        offer = _against_offer_of(h, market, oid, c.functions.marketBundleOffers(market, oid).call(), n)
        info = self.client.mains.get(md["ecosystem"])
        pair_of = self._pair_of(md)
        rate = 0 if is_zero_address(offer["buyer"]) else int(self.client.taxes.get_tax_rate(market, offer["buyer"]))
        price = offer["price_per_unit"]
        affordable = 0 if price == 0 else (offer["escrow"] * PRICE_ONE * PRICE_ONE * 10_000
                                           // (price * info.pair_unit * (10_000 + rate)))
        units = min(offer["units"], affordable) if units_in == "max" else units_in
        base = units * price * info.pair_unit // (PRICE_ONE * PRICE_ONE)
        q = {"offer_id": oid, "buyer": offer["buyer"], "outcomes": offer["outcomes"], "units": units, "ask_ids": [],
             "legs": [], "pays": pair_of(base), "spent": pair_of(0), "leftover": pair_of(0), "blocked": None}

        def stop(reason, message):
            return {**q, "blocked": {"reason": reason, "message": message}}
        closed = self._against_block(h, market, md, None)
        if closed:
            return {**q, "blocked": closed}
        if not offer["active"] or units == 0 or units > offer["units"]:
            return stop("bundle", f"Offer against outcomes {oid} is closed (filled or cancelled), or does not exist."
                        if not offer["active"] else f"Offer {oid} has {offer['units']} units of payout left (raw); "
                                                    f"{units} can't fill.")
        token_price = self._contract(market, "FactoryToken").functions.getPairPrice().call()
        ceiling = _UNIT_CEILING_BP * 10 ** 14 * token_price // info.pair_unit
        if price > ceiling:
            return stop("above ceiling", f"Offer {oid} pays {offer['price']} per unit, above the "
                                         f"{format_units(ceiling, 18)} a unit fills at now (99% of a market token at its "
                                         "live price): it waits.")
        if base == 0 or base + base * rate // 10_000 > offer["escrow"]:
            return stop("bundle", f"Offer {oid}'s money pays for {affordable} units of payout now (raw); {units} is more.")
        rows = self.client.market_reader.get_all_outcomes(h["address"], market)
        pot = md["general_pot"] + sum(r["total_cost"] for r in rows)
        if pot == 0:
            return stop("set too small", f"Market {market} is empty (every share was returned): no outcome has a share to "
                                         "buy.")
        if asks is not None and len(asks) != len(offer["outcomes"]):
            return stop("one ask per option", f"Offer {oid} pays on {len(offer['outcomes'])} outcomes "
                                              f"({', '.join(str(i) for i in offer['outcomes'])}): give one sell order for "
                                              f"each, in outcome order; got {len(asks)}.")
        book = self.get_market_orders(market, active_only=True, host="public") if asks is None else []
        legs, spent = [], 0
        for k, outcome in enumerate(offer["outcomes"]):
            shares = units * rows[outcome]["circulating_shares"] // pot

            def fits(x, outcome=outcome, shares=shares):
                return (x["active"] and x["outcome_id"] == outcome and not x["is_market_price"]
                        and not _eq(x["seller"], offer["buyer"]) and 0 < shares <= x["amount"]
                        and shares * x["price_per_share"] * info.pair_unit // (PRICE_ONE * PRICE_ONE) > 0)
            if asks is not None:
                order = self._read_order(h, market, asks[k])
                if not fits(order):
                    return stop("ask", f"Sell order {asks[k]} can't fill outcome {outcome}'s leg ({shares} shares, raw): it "
                                       "must be open, of that outcome, priced, not the offer buyer's own, and hold enough.")
            else:
                cands = sorted((x for x in book if fits(x)), key=lambda x: (x["price_per_share"], x["order_id"]))
                if not cands:
                    return stop("no ask", f"No priced sell order on outcome {outcome} holds the {shares} shares (raw) its "
                                          "leg needs (or only the offer buyer's own).")
                order = cands[0]
            cost = shares * order["price_per_share"] * info.pair_unit // (PRICE_ONE * PRICE_ONE)
            spent += cost
            legs.append({"outcome": outcome, "order_id": order["order_id"], "seller": order["seller"], "shares": shares,
                         "cost": pair_of(cost)})
        filled = {**q, "ask_ids": [x["order_id"] for x in legs], "legs": legs, "spent": pair_of(spent),
                  "leftover": pair_of(base - spent if spent <= base else 0)}
        if spent > base:
            filled["blocked"] = {"reason": "asks above the bundle",
                                 "message": f"The sell orders cost {spent} together (raw), above the {base} offer {oid} "
                                            "pays for these units."}
        return filled

    def reprice_orders(self, market: str, changes: Sequence[Dict[str, Any]], host: Optional[str] = None) -> Dict[str, Any]:
        """New prices for your sell orders, in one transaction: each ``{"order_id", "price_per_share"}`` (0.001 to
        1,000,000 of the pair asset per share, never 0: a str/float/Decimal like 0.42, or an int scaled by 1e18). The
        shares stay listed and the orders keep their ids. Refused before sending: ``changes`` not a non-empty list of
        such dicts ('changes'), an order twice ('orderIds'), the market resolved ('market resolved'), an order that is not
        yours or does not exist ('orderSeller'), and an active market-priced order (it can't be repriced: cancel it and
        list it again with a price; 'Price needed'). As on chain, an order of yours that was filled or cancelled, or
        whose rest would be worth under one unit of the market's main at its new price, keeps its old price: the result
        lists them in 'passed_over' (the ``OrderRepriced`` logs compared with the ids sent). When every order would be
        passed over nothing is sent ('nothing to reprice'). Also while the host is paused. Returns the tx plus
        {'repriced': [{'order_id', 'price_per_share'}] (``OrderRepriced``, in log order), 'passed_over': [{'order_id',
        'reason' ('inactive' | 'order too small' | 'changed meanwhile')}]} (a reprice that passes some over is a result,
        not an error)."""
        market = to_address(market, "market")
        if not isinstance(changes, (list, tuple)) or len(changes) == 0:
            raise ValidationError("changes", "Pass at least one {order_id, price_per_share} change.")
        parsed = []
        for i, ch in enumerate(changes):
            if not isinstance(ch, dict):
                raise ValidationError("changes", f"changes[{i}] must be an {{order_id, price_per_share}} dict.")
            extra = [k for k in ch if k not in ("order_id", "price_per_share")]
            if extra:
                raise ValidationError("changes", f"changes[{i}] has unknown keys: {', '.join(str(k) for k in extra)} (it "
                                                 "takes order_id and price_per_share).")
            parsed.append({"order_id": to_uint(ch.get("order_id"), "orderId"),
                           "price": parse_book_price(ch.get("price_per_share"), False)})
        if len({p["order_id"] for p in parsed}) != len(parsed):
            raise ValidationError("orderIds", "An order may appear once per reprice.")
        h = self._resolve_host(market, host)
        me = self._account
        md = self._market_data(h, market)
        if md["resolved"]:
            raise ValidationError("market resolved", "This market is resolved. Listings can't be changed now.")
        orders = [self._read_order(h, market, p["order_id"]) for p in parsed]
        min_order = self._min_order_of(md)
        info = self.client.mains.get(md["ecosystem"])
        expected_skip: Dict[int, str] = {}
        for i, order in enumerate(orders):
            if not _eq(order["seller"], me):
                raise ValidationError("orderSeller", f"Order {order['order_id']} is not yours (or does not exist).")
            if not order["active"]:
                expected_skip[order["order_id"]] = "inactive"
                continue
            if order["is_market_price"]:
                raise ValidationError("Price needed", f"Order {order['order_id']} follows the pool price and can't be "
                                                      "repriced: cancel it and list it again with a price.")
            if order["amount"] * parsed[i]["price"] * info.pair_unit // (PRICE_ONE * PRICE_ONE) < min_order:
                expected_skip[order["order_id"]] = "order too small"
        if len(expected_skip) == len(parsed):
            why = [f"{oid}: {'filled or cancelled' if r == 'inactive' else 'worth under one unit of the main at its new price (cancel it)'}"
                   for oid, r in expected_skip.items()]
            raise ValidationError("nothing to reprice", f"None of these orders would take a new price ({'; '.join(why)}).")
        c = self._host_contract(h)
        tx = self._write(h, c.functions.repriceOrders(market, [p["order_id"] for p in parsed], [p["price"] for p in parsed]))
        repriced = [{"order_id": e["orderId"], "price_per_share": e["pricePerShare"]}
                    for e in self._events(tx, c, "OrderRepriced", h["address"]) if _eq(e["marketToken"], market)]
        done = {r["order_id"] for r in repriced}
        passed_over = [{"order_id": p["order_id"], "reason": expected_skip.get(p["order_id"], "changed meanwhile")}
                       for p in parsed if p["order_id"] not in done]
        return {**tx, "repriced": repriced, "passed_over": passed_over}


    def _resolve_host(self, market: str, ref: Optional[str] = None) -> Dict[str, str]:
        """The host of ``market``: explicit, or detected (public first, then private; cached per market)."""
        a = self.client.addresses
        if ref == "public":
            return _make_host(self._require(a.get("tranche"), "TrancheMarket"), "public")
        if ref == "private":
            return _make_host(self._require(a.get("tranchePrivate"), "TrancheMarketPrivate"), "private")
        if ref is not None:
            h = to_address(ref, "host")
            priv = a.get("tranchePrivate")
            is_private = not is_zero_address(priv) and _eq(h, priv)
            return _make_host(self._require(h, "TrancheMarket"), "private" if is_private else "public")
        key = market.lower()
        h = self._host_cache.get(key)
        if h is None:
            h = self._detect_host(market)
            self._host_cache[key] = h
        return h

    def _detect_host(self, market: str) -> Dict[str, str]:
        a = self.client.addresses
        candidates = []
        if not is_zero_address(a.get("tranche")):
            candidates.append(_make_host(a["tranche"], "public"))
        if not is_zero_address(a.get("tranchePrivate")):
            candidates.append(_make_host(a["tranchePrivate"], "private"))
        if not candidates:
            self._require(a.get("tranche"), "TrancheMarket")
        for h in candidates:
            md = self._host_contract(h).functions.getMarketData(market).call()
            if not is_zero_address(md[0]):
                return h
        raise ValidationError("unknown market", f"{market} is not a market on either host.")

    def _public_host(self) -> Dict[str, str]:
        """The address book's public host: offers against outcomes live only there."""
        return _make_host(self._require(self.client.addresses.get("tranche"), "TrancheMarket"), "public")


    @property
    def _signer(self) -> Optional[str]:
        return self.client.account.address if self.client.account else None

    def _host_contract(self, host: Dict[str, str]):
        """The host with its own ABI (both hosts expose the same order-book functions)."""
        if host["kind"] == "private":
            return self._contract(host["address"], "TrancheMarketPrivate")
        return self._contract(host["address"], "TrancheMarket")

    def _write(self, host: Dict[str, str], function_call) -> Dict[str, Any]:
        """``_send`` on the host (its ``/api/v1/sync`` is awaited there)."""
        return self._send(function_call, host["contract"])

    def _market_data(self, host: Dict[str, str], market: str) -> Dict[str, Any]:
        d = self._host_contract(host).functions.getMarketData(market).call()
        if is_zero_address(d[0]):
            raise ValidationError("unknown market", f"{market} is not a market on host {host['address']}.")
        return {"market_token": d[0], "creator": d[1], "ecosystem": d[2], "usdc": d[3], "end_time": d[6],
                "resolved": d[8], "general_pot": d[9], "total_odds_weight": d[10]}

    def _read_order(self, host: Dict[str, str], market: str, order_id: int) -> Dict[str, Any]:
        seller, outcome_id, amount, total_amount, price_per_share, active = \
            self._host_contract(host).functions.marketOrders(market, order_id).call()
        is_market_price = price_per_share == 0
        return {
            "order_id": order_id, "market": market, "host": host["address"], "host_kind": host["kind"],
            "seller": seller, "outcome_id": outcome_id, "amount": amount, "total_amount": total_amount,
            "filled": total_amount - amount, "price_per_share": price_per_share,
            "price": "market" if is_market_price else format_units(price_per_share, 18),
            "is_market_price": is_market_price, "active": active,
        }

    @staticmethod
    def _outcome_id(outcome: Any) -> int:
        o = whole_number(outcome)
        if o is None or o < 0 or o > 255:
            raise ValidationError("outcome", f"Outcome must be 0-255, got {outcome}.")
        return o

    def _check_outcome(self, host: Dict[str, str], market: str, outcome: int) -> None:
        outcome = self._outcome_id(outcome)
        n = self._host_contract(host).functions.getNumOutcomes(market).call()
        if outcome >= n:
            raise ValidationError("outcome", f"Outcome {outcome} is out of range (the market has {n}).")

    def _ceiling(self, host: Dict[str, str], market: str, outcome: int) -> Dict[str, Any]:
        """The book's cap of an outcome now and whether betting on it has closed (``bookCeiling``): the one view the
        fills, the sweeps and the sales into buy offers all read. {'price' (pair asset per share, 1e18 scale),
        'closed'}."""
        price, closed = self._host_contract(host).functions.bookCeiling(market, outcome).call()
        return {"price": price, "closed": bool(closed)}

    def _check_book_open(self, host: Dict[str, str], market: str) -> None:
        """"Invalid proposed": the book fills nothing while it is stopped (``bookOpen`` False; on either host: INVALID
        proposed or backed by a panel vote, once the caller has checked the pause and the result)."""
        if not self._host_contract(host).functions.bookOpen(market).call():
            raise ValidationError(
                "Invalid proposed",
                "Listed shares can't be bought while the market might be voided (INVALID is proposed or backed by a vote).",
            )

    def _earn_back_covers(self, host: Dict[str, str], market: str, seller: str, fee: int) -> bool:
        """Does the seller of a fill earn back all of the buyer's ``fee`` (a set minter on the public host, while their
        earn-back lasts)? Then no fee reaches the protocol and its path need not be open. False on the private host."""
        if host["kind"] == "private":
            return False
        _paid, _collected, left = self._contract(host["address"], "TrancheMarket").functions.earnBackOf(market, seller).call()
        return left >= fee

    def _min_order_of(self, md: Dict[str, Any]) -> int:
        """One unit of the market's main in raw pair asset (its launch pair reserve / 10,000; at least 1): the smallest
        new order."""
        reserve = self._contract(md["ecosystem"], "MainToken").functions.baseReserve1().call()
        unit = reserve // 10_000
        return 1 if unit == 0 else unit

    def _check_min_order(self, md: Dict[str, Any], shares: int, price: int, what: str) -> int:
        """A new listing or buy offer of ``shares`` at ``price`` (pair asset per share, 1e18 scale) must be worth at
        least one unit of the market's main ('order too small'). Returns its value (raw pair asset)."""
        minimum = self._min_order_of(md)
        info = self.client.mains.get(md["ecosystem"])
        value = shares * price * info.pair_unit // (PRICE_ONE * PRICE_ONE)
        if value < minimum:
            d = int(info.pair_decimals)
            raise ValidationError("order too small", f"A {what} must be worth at least one unit of the market's main "
                                                     f"({format_units(minimum, d)} {info.pair_symbol}); this one is worth "
                                                     f"{format_units(value, d)}.")
        return value

    def _read_buy_offer(self, host: Dict[str, str], market: str, offer_id: int) -> Dict[str, Any]:
        return _buy_offer_of(host, market, offer_id, self._host_contract(host).functions.marketBuyOffers(market, offer_id).call())

    def _check_fee_path(self, host: Dict[str, str], market: str, md: Dict[str, Any]) -> None:
        """The checks of a fill that carries a fee: 'convert closed' while the host cannot take fees, 'pair not active'
        while the market's main is on a paused pair. Either would revert the fill after its approval."""
        taxes = self.client.addresses.get("taxes")
        if not is_zero_address(taxes):
            t = self._contract(taxes, "Taxes")
            registered = (t.functions.isPrediction(host["address"]).call()
                          or t.functions.isFeeSource(host["address"]).call())
            if not registered:
                raise ValidationError(
                    "convert closed",
                    f"The {host['kind']} host {host['address']} cannot pass on an order fill's fee right now: no fills that "
                    "carry a fee.",
                )
        swap = self._host_contract(host).functions.ecosystems(md["ecosystem"]).call()[1]
        active = not is_zero_address(swap) and bool(self._contract(swap, "Swap").functions.isMain(md["ecosystem"]).call())
        if not active:
            raise ValidationError(
                "pair not active",
                f"Market {market} settles through main {md['ecosystem']}, which is on a paused pair: no order fills that "
                "carry a fee until the pair is active again.",
            )

    @staticmethod
    def _fill_block(order: Dict[str, Any], buyer: str, cap: Dict[str, Any]) -> Optional[ValidationError]:
        """The first reasonless ``fill`` rule an order breaks (active, not the buyer's own, a price it can fill at now:
        at or under the book's cap, and market-priced only while betting on its outcome is open), or None."""
        if not order["active"]:
            return ValidationError("orderActive", f"Order {order['order_id']} is no longer available.")
        if _eq(order["seller"], buyer):
            return ValidationError("ownOrder", f"Order {order['order_id']} is your own; you can't buy it.")
        if order["is_market_price"] and cap["closed"]:
            return ValidationError("orderPrice", f"Order {order['order_id']} follows the pool price and betting on outcome "
                                                 f"{order['outcome_id']} has closed: it no longer fills.")
        over = cap["price"] == 0 if order["is_market_price"] else order["price_per_share"] > cap["price"]
        if over:
            asks = "the pool price" if order["is_market_price"] else f"{order['price']} per share"
            return ValidationError(
                "orderPrice",
                f"Order {order['order_id']} asks {asks}, above what a share can be bought at now (the book's cap is "
                f"{format_units(cap['price'], 18)} of the pair asset per share): it can't fill now.",
            )
        return None

    def _check_pair_unit(self, md: Dict[str, Any]) -> None:
        """"pair unit": the book settles only when the pair asset's decimals match the market's main."""
        info = self.client.mains.get(md["ecosystem"])
        meta = self.client.mains.token_meta(md["usdc"])
        if 10 ** int(meta["decimals"]) != info.pair_unit:
            raise ValidationError(
                "pair unit",
                "The order book can't settle in this market's currency (pair asset decimals do not match the main's PAIR_UNIT).",
            )

    def _fills_of(self, tx: Dict[str, Any], host: Dict[str, str], market: str, buyer: str,
                  pair_of: AmountOf) -> List[Dict[str, Any]]:
        """The ``OrderFilled`` logs of ``buyer`` on ``market`` from the host, in order, as fill dicts."""
        return [{
            "order_id": e["orderId"], "seller": e["seller"], "outcome_id": int(e["outcomeId"]), "amount": e["amount"],
            "cost": pair_of(e["usdcSpent"]), "buyer_paid": pair_of(e["buyerPaid"]), "seller_net": pair_of(e["sellerNet"]),
        } for e in self._events(tx, self._host_contract(host), "OrderFilled", host["address"])
            if _eq(e["marketToken"], market) and _eq(e["buyer"], buyer)]

    def _refuse_paused_pair(self, md: Dict[str, Any]) -> None:
        """'pair asset paused' when the issuer of the market's pair asset has paused it: a fill pays in it. The main is
        looked up for the symbol only after a paused answer. TS: ``refusePausedPair``."""
        if is_asset_paused(self.client, md["usdc"]):
            raise pair_asset_paused(md["usdc"], self.client.mains.get(md["ecosystem"]).pair_symbol,
                                    "no order can be paid for in it")

    def _pair_of(self, md: Dict[str, Any]) -> AmountOf:
        """Formatter for a write result's amounts in the market's pair asset (its main's), resolved before sending."""
        return amount_of(self.client, md["usdc"], self.client.mains.get(md["ecosystem"]))

    def _call_as(self, function_call, who: Optional[str]):
        return function_call.call({"from": Web3.to_checksum_address(who)}) if who else function_call.call()

    def _quote_fill(self, host: Dict[str, str], market: str, order_id: int, fill: int, buyer: Optional[str]) -> Dict[str, int]:
        fn = self._host_contract(host).functions.getBuyOrderCost(market, order_id, fill)
        base, tax, total, net = self._call_as(fn, buyer)
        return {"base_usdc": base, "buyer_tax": tax, "total_cost_to_buyer": total, "net_to_seller": net}

    def _quote_budget(self, host: Dict[str, str], market: str, order_id: int, budget: int, buyer: Optional[str]) -> Dict[str, int]:
        fn = self._host_contract(host).functions.getBuyOrderAmountsOut(market, order_id, budget)
        fill, base, tax, total = self._call_as(fn, buyer)
        return {"fill": fill, "base_usdc": base, "buyer_tax": tax, "total_cost_to_buyer": total}

    def _pair_amounter(self, host: Dict[str, str], market: str) -> Callable[[int], Amount]:
        """Formatter for raw amounts in the market's pair asset."""
        md = self._market_data(host, market)
        meta = self.client.mains.token_meta(md["usdc"])
        return lambda raw: to_amount(raw, int(meta["decimals"]), "pairAsset", md["usdc"], str(meta["symbol"]))
