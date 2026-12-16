"""The public prediction-market host (TypeScript SDK: src/modules/PredictionMarkets.ts).

Ranked / multi-winner markets resolved by proposal, dispute and vote (``client.market_resolver``). Each market keeps
the resolver it was created with. When the seed floor (``get_min_seed``) is 0 a market may open without a seed.

Market makers: once betting has closed on a dated public market, sets (the same slice of every outcome) can be minted
(``mint_set``, optionally listing every piece in the same transaction), returned (``return_set``, ``'max'`` sized from
your holdings) and matched out of the market's offers (``find_set_match``, ``match_set``); ``get_earn_back`` reports the
mint fees a minter earns back from the buyers of their pieces. Private markets are refused ('Sets closed').
"""

from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config.addresses import ZERO_ADDRESS, is_zero_address
from ..core.errors import ValidationError
from ..core.events import add_missing_event_warning
from ..core.loans import check_deadline, is_asset_paused, pair_asset_paused
from ..core.market_book import (SET_ONE, max_fraction_of, parse_book_price, return_block, return_fraction_arg,
                                shrink_for_dust)
from ..core.multicall import multicall
from ..core.ranking import normalize_ranking, validate_tie_mask, whole_number
from ..core.revert import BasisContractError
from ..core.units import (Amount, min_with_slippage, opt_uint, parse_amount, to_address, to_uint,
                          validate_slippage_bps)
from .market_reader import MAX_SET_OUTCOMES
from .markets_base import HumanAmount, MarketsBase

_ONE = SET_ONE
MAX_MATCH_PIECES = 24
_LARGE_SET_BPS = 500
_HIGH_COST_BPS = 200
SET_DEADLINE_SECONDS = 600
_MATCH_HALVINGS = 6
MAX_RETURN_SLICES = 25
_TX_GAS_LIMIT = 32_000_000


def _eq(a: str, b: str) -> bool:
    return a.lower() == b.lower()


def _is_int(v: Any) -> bool:
    """The SDK's strict whole-number rule (``core.ranking.whole_number``): an int (not bool) or a whole float."""
    return whole_number(v) is not None


def _match_fraction(pieces: Sequence[Dict[str, Any]], outs: Sequence[Dict[str, int]], pot: int) -> int:
    """The largest set every piece of a match pays for (1e18 = the whole market): an offer's new shares,
    floor(circulating x f / 1e18), at most its capacity; a bundle's set price, ceil(pot x f / 1e18), at most its units.
    Exact, so the piece that limits the size is used up."""
    f: Optional[int] = None
    for p in pieces:
        fp = ((p["capacity"] + 1) * _ONE - 1) // outs[p["outcome"]]["circulating_shares"] if p["kind"] == "offer" \
            else p["capacity"] * _ONE // pot
        if f is None or fp < f:
            f = fp
    return f or 0


def _match_fits(pieces: Sequence[Dict[str, Any]], f: int, outs: Sequence[Dict[str, int]], pot: int, pair_unit: int,
                pair_price: int, min_surplus: int) -> bool:
    """A match of ``f`` can leave ``min_surplus``: every outcome gets new shares, every piece pays something, and the
    pieces' money, even bought at the market token's live price (``pair_price``: pair asset per whole token), buys at
    least the set's price plus ``min_surplus``."""
    if f == 0 or any(o["circulating_shares"] * f // _ONE == 0 for o in outs):
        return False
    cost = -(-(pot * f) // _ONE)
    pair_in = 0
    for p in pieces:
        amount = outs[p["outcome"]]["circulating_shares"] * f // _ONE if p["kind"] == "offer" else cost
        base = amount * p["price"] * pair_unit // (_ONE * _ONE)
        if amount == 0 or base == 0:
            return False
        pair_in += base
    return pair_price == 0 or pair_in * _ONE // pair_price >= cost + min_surplus


def _pick_match(slots: Sequence[Sequence[Dict[str, Any]]], outs: Sequence[Dict[str, int]], pot: int, pair_unit: int,
                pair_price: int, min_surplus: int) -> Optional[List[Dict[str, Any]]]:
    """One piece from each slot (a slot's pieces best first) for a match: the best of each, unless the set they make is
    too small to leave ``min_surplus`` (``_match_fits``). Then the piece that limits its size is passed over for the
    next in its slot. None when a slot runs out, or when the pieces pay no more per token of payout than the token's
    live price (the next piece in a slot pays less, so none could leave anything)."""
    passed: set = set()
    while True:
        pieces: List[Dict[str, Any]] = []
        for slot in slots:
            p = next((x for x in slot if id(x) not in passed), None)
            if p is None:
                return None
            pieces.append(p)
        per_unit = sum(p["price"] * outs[p["outcome"]]["circulating_shares"] // pot if p["kind"] == "offer" else p["price"]
                       for p in pieces)
        if per_unit * pair_unit <= _ONE * pair_price:
            return None
        f = _match_fraction(pieces, outs, pot)
        if _match_fits(pieces, f, outs, pot, pair_unit, pair_price, min_surplus):
            return pieces
        least = min(pieces, key=lambda x: _match_fraction([x], outs, pot))
        passed.add(id(least))


class PredictionMarketsModule(MarketsBase):
    """The public prediction-market host."""

    market_type = "public"
    _contract_name = "TrancheMarket"

    @property
    def _host_entry(self) -> Optional[str]:
        return self.client.addresses.get("tranche")

    @property
    def _tranche(self):
        """The public host with its own ABI (the sets code reads and writes through it)."""
        return self._contract(self.address, "TrancheMarket")


    def create_market(
        self,
        name: str,
        symbol: str,
        outcomes: Sequence[str],
        end_time: Optional[int] = None,
        tranche_bp: Optional[Sequence[int]] = None,
        main: Optional[str] = None,
        frozen: bool = False,
        presale_tokens: int = 0,
        seed: Optional[HumanAmount] = None,
        description: Optional[str] = None,
        approval: Optional[Dict[str, Any]] = None,
        open_ended: Optional[bool] = None,
        event_end: Optional[int] = None,
        option_closes: Optional[Sequence[int]] = None,
    ) -> Dict[str, Any]:
        """Create a public market. Say when betting closes (``end_time``, the event's start is best) or pass
        ``open_ended=True`` for a question with no date; optionally when the result is due (``event_end``) and each
        answer's own close (``option_closes``).

        - outcomes: 2 to the host's outcome limit (at most 255) labels.
        - end_time: when betting closes, unix seconds: at least 60 s ahead of chain time. For an event, its start is
          best. Give exactly one of ``end_time`` (above 0) or ``open_ended=True``: neither, both, or ``end_time=0``
          alone is ``ValidationError('endTime')`` before any read.
        - open_ended: a question with no date: betting runs until someone proposes a result. A real bool; True only
          without an ``end_time`` (or with ``end_time=0``). Default False.
        - event_end: when the result is due, unix seconds. None or 0 (the default): when betting closes.
          ``RESULT_ANY_TIME`` (1): it can come in any time before the close (the first proposal closes betting). A later
          time: betting closes at ``end_time`` and the result waits until then (a race: close at the start, result at
          the finish). An earlier time: the result may come in from then. Needs a dated market. Sent in the canonical
          form: a value equal to ``end_time`` is sent as 0, a time already past as 1.
        - option_closes: each answer's own betting close, unix seconds, one per answer: 0 = with the market (at
          ``end_time``). None or [] (the default): every answer closes with the market. Only on a dated,
          winner-takes-all market (``tranche_bp`` [10000]) whose result is due when betting closes (``event_end`` 0);
          each own close at least 60 s ahead (gating on and no ``approval`` given: 3660 s) and before ``end_time``; at
          least one answer closes with the market (``ValidationError('optionCloses')`` otherwise, before any read). An
          answer's bets stop at its own close and its result may be proposed from then. Sent in the canonical form:
          ``end_time`` entries as 0, a list of only 0s as [].
        - tranche_bp: payout slices per finishing position in bps: 1-10 entries, fewer than the outcomes, each at least
          the outcome count, never increasing, sum 10000. Default [10000] (winner takes all).
        - main: address or address-book key (default: the default main). Its pair must be active ('pair not active'
          otherwise) and, with a seed above 0, its trading open ('Trading is not enabled') and its pair asset not paused
          by its issuer ('pair asset paused': the seed is paid in it).
        - frozen: invite-only presale on the market token; needs presale_tokens > 0. The seed buys into the presale in
          the creation tx, so a seed that buys the whole presale ends the freeze at once.
        - presale_tokens: presale size in whole tokens, at most (2^256 - 1) / 1e18 ('presaleTokens'); 0 = none.
        - seed: creator seed in the main's pair asset (int raw, or a human str/float/Decimal). At least the floor
          (``get_min_seed``) and a multiple of the seed step; 0 is allowed only when the floor is 0. Default: the floor.
          Risk of a seed of 0: the creator holds no shares, and if no ranked outcome has a bettor the whole pot goes to
          the protocol.
        - description: sent to the approval route.
        - approval: {'signature', 'deadline', 'signed': {'name','symbol','outcomes','endTime','eventEnd','optionCloses'}}
          you already hold (from
          ``client.api.approve_market``, or the ``approval`` of an error a failed create raised, see below). Omit it to
          request one when gating is on.

        Gating on and no ``approval`` given, the approval route's own rules are checked first: a name of at most 200
        characters, a symbol of 1-16 letters or digits, at most 150 outcomes of at most 120 characters each, a
        description of at most 2000, end_time 3660 s to 1825 days ahead, event_end within 1825 days and every own close
        3660 s ahead (the later of chain time and this machine's clock).

        BASIS approves each new market: with gating on, the approval is verified locally and its approved values are
        sent verbatim. An error raised after the approval that leaves it unused (the chain-clock read after the review,
        the seed approval or the create tx failed or was refused before anything was created; not a
        ``TxNotConfirmedError`` of the create itself, which may still be mined, nor a refusal of the approval itself:
        'Approval expired' or 'endTime' / 'optionCloses' no longer far enough ahead, or the host's revert 'Approval
        expired' / 'Approval already used') carries it as ``e.approval``: an approval stays valid
        until its deadline (about an hour) and is
        single-use, so pass it back (``approval=e.approval``) to try again without another review.
        Returns {'hash','receipt','result','warnings','market','approval','sent','seed_amount','seed_tokens',
        'shares_per_outcome','frozen'}: the market token (``MarketCreated``), the seed paid (an ``Amount`` in the main's
        pair asset), the market tokens it bought (an ``Amount`` in the new market token, unit ``token``) and the creator's
        shares per outcome (raw, 18 decimals; ``MarketSeeded``), and whether the token is still invite-only, read after
        the tx (None when an event or that read is missing).
        """
        return self._create_market_internal(
            False, name=name, symbol=symbol, outcomes=outcomes, end_time=end_time, tranche_bp=tranche_bp, main=main,
            frozen=frozen, presale_tokens=presale_tokens, seed=seed, description=description, approval=approval,
            open_ended=open_ended, event_end=event_end, option_closes=option_closes,
        )

    def create_market_with_metadata(
        self,
        name: str,
        symbol: str,
        outcomes: Sequence[str],
        end_time: Optional[int] = None,
        tranche_bp: Optional[Sequence[int]] = None,
        main: Optional[str] = None,
        frozen: bool = False,
        presale_tokens: int = 0,
        seed: Optional[HumanAmount] = None,
        description: Optional[str] = None,
        approval: Optional[Dict[str, Any]] = None,
        open_ended: Optional[bool] = None,
        event_end: Optional[int] = None,
        option_closes: Optional[Sequence[int]] = None,
        *,
        image_url: Optional[str] = None,
        image_file: Optional[Any] = None,
        website: Optional[str] = None,
        telegram: Optional[str] = None,
        twitterx: Optional[str] = None,
        outcome_art: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """``create_market`` (the same arguments, in the same order), then upload the image (``image_url`` or
        ``image_file``, a local path or the bytes) and register the metadata; the metadata arguments are keyword-only.
        The private host takes the same arguments (plus its ``private_event``). Credentials, the metadata fields,
        ``outcome_art`` ({<outcome label>: <picture id>} from the site's library, looked up there; set once) and the
        image are checked before the approval request and the tx; a failed upload after it never raises: it comes back
        in 'upload_error' (finish with ``retry_market_metadata``). Adds 'image_url', 'metadata' and 'upload_error' to the
        result."""
        return self._create_market_with_metadata_internal(
            False, image_url=image_url, image_file=image_file, website=website, telegram=telegram, twitterx=twitterx,
            outcome_art=outcome_art, name=name, symbol=symbol, outcomes=outcomes, end_time=end_time,
            tranche_bp=tranche_bp, main=main, frozen=frozen, presale_tokens=presale_tokens, seed=seed,
            description=description, approval=approval, open_ended=open_ended, event_end=event_end,
            option_closes=option_closes,
        )


    def _min_seed_units(self, private_event: bool = False) -> int:
        return self._contract(self.address, "TrancheMarket").functions.minSeed().call()

    def _precheck_create_host(self, host: str) -> None:
        resolver = self._contract(host, "TrancheMarket").functions.resolver().call()
        if is_zero_address(resolver):
            raise ValidationError("resolver unset", "The public market host has no resolver: no market can be created.")
        approved = self._contract(resolver, "MarketResolver").functions.approvedHost(host).call()
        if not approved:
            raise ValidationError("Not an approved host", f"The resolver {resolver} does not approve the public host {host}.")

    def _send_create(self, c: Dict[str, Any]) -> Dict[str, Any]:
        params = (
            c["name"], c["symbol"], c["end_time"], c["event_end"], list(c["option_closes"]), list(c["outcomes"]),
            list(c["tranche_bp"]), c["main"], c["frozen"], c["presale_tokens"], c["seed"],
        )
        sig = c["signature"]
        sig_bytes = bytes.fromhex(sig[2:] if sig.startswith("0x") else sig) if isinstance(sig, str) else bytes(sig)
        fn = self._contract(self.address, "TrancheMarket").functions.createMarket(params, c["deadline"], sig_bytes)
        return self._send(fn, self._contract_name, value=c["value"])

    def _precheck_buy_host(self, market: str, md: Dict[str, Any], buyer: str,
                           closed: Optional[Dict[str, str]]) -> Optional[Dict[str, str]]:
        """The outcome's close (its own, else end_time) first, as on chain; then every market, dated or open-ended, takes
        no bets while its resolver holds a proposal (a winning EARLY lifts the proposal and reopens betting until the
        close)."""
        if closed:
            return closed
        resolver = self.get_resolver_of(market)
        if is_zero_address(resolver):
            return None
        proposed = self._contract(resolver, "MarketResolver").functions.hasProposal(market).call()
        if proposed:
            return {"reason": "Outcome proposed",
                    "message": f"A result has been proposed for market {market}: no bets while the proposal is live."}
        return None


    def set_whitelisted_wallet(self, market: str, wallets: Sequence[str], amount: HumanAmount,
                               tag: Optional[str] = "") -> Dict[str, Any]:
        """Whitelist wallets on the frozen market token. Creator only. The token skips wallets already listed (the
        creator always is, with cap 0): their cap is unchanged (listed in 'cap_unchanged'); to change a cap,
        ``remove_whitelist`` first. For bets the whitelist is a yes/no gate: the cap limits only direct buys of the
        market token.
        ``amount``: presale cap per wallet, int = raw 18-decimal tokens, str/float/Decimal = human. ``tag``: a label stored
        with the entries (default, also for None: ""); well-formed text (rule ``tag``), checked before any read.
        ``wallets``: a non-empty list/tuple ('no wallets provided' otherwise) of addresses (rule ``wallets``), checked
        before any read. Returns the tx plus {'listed', 'cap_unchanged', 'removed'} from the token's logs."""
        market = to_address(market, "market")
        wallets = self._wallet_list(wallets, "wallets")
        tag = self._whitelist_tag(tag)
        self._require_creator(market)
        if isinstance(amount, bool):
            raise ValidationError("amount", "amount must be a number, not a boolean.")
        fn = self._contract(self.address, "TrancheMarket").functions.setWhitelistedWallet(
            wallets, parse_amount(amount, 18), tag, market)
        return self._whitelist_result(self._send(fn, self._contract_name), market, wallets, True)

    def remove_whitelist(self, market: str, wallet: str) -> Dict[str, Any]:
        """Remove a wallet from the market token's whitelist. Creator only. 'removed' lists it once the token logged
        ``WhitelistRemoved``."""
        market = to_address(market, "market")
        wallet = to_address(wallet, "wallet")
        self._require_creator(market)
        fn = self._contract(self.address, "TrancheMarket").functions.removeWhitelist(wallet, market)
        return self._whitelist_result(self._send(fn, self._contract_name), market, [], False)


    def get_min_seed(self, main: Optional[str] = None) -> Amount:
        """Seed floor for a new public market on ``main`` (default: the default main), in its pair asset."""
        return self._min_seed_amount(main, False)

    def get_final_tie_mask(self, market: str) -> int:
        """Tie bits of the result (bit i: ranking entry i tied with entry i-1)."""
        return self._contract(self.address, "TrancheMarket").functions.finalTieMask(to_address(market, "market")).call()

    def get_final_winners_mask(self, market: str) -> int:
        """Bitmask of the outcomes tied for first (one bit for a single winner); 0 when unresolved or INVALID."""
        return self._contract(self.address, "TrancheMarket").functions.finalWinnersMask(to_address(market, "market")).call()

    def is_valid_ranking(self, market: str, ranking: Sequence[int], tie_mask: int = 0) -> bool:
        """Is (``ranking``, ``tie_mask``) a legal result for this market? Picks must be whole numbers 0-255
        ('rankingEntry') and ``tie_mask`` a uint256 int ('tieMask'): nothing is coerced."""
        market = to_address(market, "market")
        picks = normalize_ranking(ranking)
        validate_tie_mask(tie_mask)
        return self._contract(self.address, "TrancheMarket").functions.isValidRanking(market, picks, tie_mask).call()

    def get_resolver_of(self, market: str) -> str:
        """The resolver this market was created with: only it resolves the market."""
        return self._contract(self.address, "TrancheMarket").functions.marketResolver(to_address(market, "market")).call()

    def get_resolver(self) -> str:
        """The resolver new markets are registered with."""
        return self._contract(self.address, "TrancheMarket").functions.resolver().call()


    @property
    def _reader_address(self) -> str:
        """The reader's address (TrancheReader)."""
        return self._require(self.client.addresses.get("trancheReader"), "TrancheReader")

    def _public_market(self, market: str) -> Dict[str, Any]:
        """The market on this (the public) host. A private market is refused with 'Sets closed' (sets, matching and
        their earn-back are public only); a market on neither host with 'unknown market'."""
        try:
            return self._require_market(market)
        except ValidationError as e:
            if e.rule == "unknown market" and self.client.private_markets.deployed:
                try:
                    priv = self.client.private_markets.get_market_data(market)
                except Exception:  # noqa: BLE001
                    priv = None
                if priv and not is_zero_address(priv["market_token"]) and _eq(priv["market_token"], market):
                    raise ValidationError("Sets closed", f"Market {market} is a private market: sets and matching are for "
                                                         "public markets only.") from e
            raise

    def _sets_block(self, market: str, md: Dict[str, Any]) -> Optional[Dict[str, str]]:
        """Why sets cannot trade on ``market`` now, or None: the host paused, the market resolved, open-ended, betting
        not yet closed (before end_time), the book stopped (a void is possible), or more than 150 outcomes. Rule 'Sets
        closed'."""
        h = self._tranche.functions
        paused = h.paused().call()
        book_open = h.bookOpen(market).call()
        n = self.get_num_outcomes(market)
        now = self._chain_time()

        def closed(why: str) -> Dict[str, str]:
            return {"reason": "Sets closed", "message": f"Sets are not open on market {market}: {why}."}

        if paused:
            return closed("the public market host is paused")
        if md["resolved"]:
            return closed("it is resolved")
        if md["end_time"] == 0:
            return closed("it is open-ended (sets trade only on a dated market, once betting has closed)")
        if now < md["end_time"]:
            return closed(f"betting is open until {md['end_time']} (chain time {now}); sets open once it has closed")
        if not book_open:
            return closed("the book is stopped while the market might be voided (INVALID is proposed or backed by a vote)")
        if n > MAX_SET_OUTCOMES:
            return closed(f"it has {n} outcomes; sets take at most {MAX_SET_OUTCOMES}")
        return None

    def _set_outcomes(self, market: str, md: Dict[str, Any]) -> Tuple[List[Dict[str, int]], int]:
        """Every outcome's shares and cost, and the pot (general pot + every outcome's cost), in market tokens."""
        rows = self._reader.get_all_outcomes(self.address, market)
        outs = [{"circulating_shares": o["circulating_shares"], "total_cost": o["total_cost"]} for o in rows]
        return outs, md["general_pot"] + sum(o["total_cost"] for o in outs)

    def _main_unit(self, md: Dict[str, Any]) -> Dict[str, int]:
        """One unit of the market's main: raw pair asset (``pair``, the smallest listing), and in market tokens
        (``tokens``, the least a part return leaves); plus the main's ``pair_unit``."""
        info = self.client.mains.get(md["main"])
        reserve = self._contract(md["main"], "MainToken").functions.baseReserve1().call()
        pair = reserve // 10_000 or 1
        tokens = _ONE * pair // info.pair_unit
        return {"pair": pair, "tokens": tokens or 1, "pair_unit": info.pair_unit}

    @staticmethod
    def _set_input(market: str, md: Dict[str, Any], token_in: Optional[str]) -> str:
        """The input of a set: the market's pair asset (default), its main or the market token ('input' otherwise)."""
        i = token_in if token_in is not None else md["pair_asset"]
        if not _eq(i, md["pair_asset"]) and not _eq(i, md["main"]) and not _eq(i, market):
            raise ValidationError("input", f"A set is paid in the market's pair asset ({md['pair_asset']}), its main "
                                           f"({md['main']}) or the market token; got {i}.")
        return i

    def _set_amount(self, amount: Any, token_in: str) -> int:
        """A set's input amount: int = raw units, str/float/Decimal = human in the input's decimals; above 0."""
        if isinstance(amount, bool):
            raise ValidationError("amount", "amount must be a number, not a boolean.")
        raw = (to_uint(amount, "amount") if isinstance(amount, int)
               else parse_amount(amount, int(self.client.mains.token_meta(token_in)["decimals"])))
        if raw == 0:
            raise ValidationError("amount", "amount must be above 0.")
        return raw

    def quote_mint_set(self, market: str, amount: Any, input: Optional[str] = None,  # noqa: A002
                       minter: Optional[str] = None) -> Dict[str, Any]:
        """What a set bought with ``amount`` (int raw, or a human str/float/Decimal in the input's decimals) is worth:
        the market tokens it converts to, your fee, the set's size and share of the pot, its value at the live price,
        what the fee and the price impact cost you (paid in the pair asset), and ``blocked`` when ``mint_set`` would
        refuse it now. ``input``: the market's pair asset (default), its main, or the market token. ``minter``: whose fee
        the quote takes (default the signer, else 0x0). Public markets only ('Sets closed' for a private one). Refused
        ('Sets closed', naming why) while sets cannot trade: betting still open, the market open-ended, resolved or
        paused, the book stopped, more than 150 outcomes. Large sets lose more to price impact than several small ones
        (``large_set``, ``high_cost``).
        Returns {'input', 'amount' (Amount, input token), 'tokens' (market tokens before the fee), 'fee' (your fee in
        market tokens: you earn it back from your buyers' fees, see ``get_earn_back``), 'net_tokens' (tokens - fee: what
        the set is worth), 'fraction' (the set's size against the pot before the mint, 1e18 = the whole market),
        'share_of_pot_bps' (the set's share of the pot right after the mint), 'large_set' (above 5% of the pot),
        'spot_value' (net_tokens at the market token's live price, Amount in the pair asset), 'cost_bps' (paid in the
        pair asset: what the fee and the mint's price impact cost, bps of the input; None for another input),
        'high_cost' (cost_bps above 2%), 'min_tokens' (the floor ``mint_set`` would send: net_tokens less the client's
        trade slippage, raw), 'blocked' ({'reason', 'message'}: under the minimum, a presale whitelist, an empty market; or
        None)}."""
        market = to_address(market, "market")
        input_in = None if input is None else to_address(input, "input")
        if minter is None:
            who = self.client.account.address if self.client.account else ZERO_ADDRESS
        else:
            who = to_address(minter, "minter")
        md = self._public_market(market)
        token_in = self._set_input(market, md, input_in)
        raw = self._set_amount(amount, token_in)
        closed = self._sets_block(market, md)
        if closed:
            raise ValidationError(closed["reason"], closed["message"])
        return self._mint_quote(market, md, token_in, raw, who, None)

    def _mint_quote(self, market: str, md: Dict[str, Any], token_in: str, raw: int, minter: str,
                    slippage_bps: Optional[int]) -> Dict[str, Any]:
        reader = self._contract(self._reader_address, "TrancheReader").functions
        tokens, fee, fraction, spot_value = reader.quoteMintSet(self.address, market, token_in, raw, minter).call()
        input_of, tokens_of = self._market_formatters(market, md, token_in)
        min_bet = reader.sizesFor(self.address, md["main"], 2).call()[2]
        block = self._sets_block(market, md)
        token = self._contract(market, "FactoryToken").functions
        frozen = token.frozen().call()
        pair_of = self._market_formatters(market, md)[0]
        if tokens == 0:
            raise ValidationError("quote", f"{raw} of {token_in} does not convert into market {market} now.")
        net = tokens - fee
        share_of_pot_bps = int(fraction * 10_000 // (_ONE + fraction))
        cost_bps = (int((raw - spot_value) * 10_000 // raw if raw > spot_value else 0)
                    if _eq(token_in, md["pair_asset"]) else None)
        blocked = block
        if not blocked and frozen and not is_zero_address(minter) and not token.whitelisted(minter).call():
            blocked = {"reason": "not whitelisted",
                       "message": f"Market token {market} is still in its presale and {minter} is not on its whitelist: it "
                                  "cannot mint sets."}
        if not blocked and tokens < min_bet:
            blocked = {"reason": "min bet",
                       "message": f"The input converts to {tokens} market tokens, under the minimum bet of {min_bet}: mint "
                                  "more."}
        if not blocked and fraction == 0:
            blocked = {"reason": "set too small",
                       "message": f"Market {market} has nothing in its pot (or the set rounds to nothing): no set can be "
                                  "minted."}
        bps = slippage_bps if slippage_bps is not None else self.client.slippage_bps["trade"]
        return {
            "input": token_in, "amount": input_of(raw), "tokens": tokens_of(tokens), "fee": tokens_of(fee),
            "net_tokens": tokens_of(net), "fraction": fraction, "share_of_pot_bps": share_of_pot_bps,
            "large_set": share_of_pot_bps > _LARGE_SET_BPS, "spot_value": pair_of(spot_value), "cost_bps": cost_bps,
            "high_cost": cost_bps is not None and cost_bps > _HIGH_COST_BPS,
            "min_tokens": min_with_slippage(net, bps), "blocked": blocked,
        }

    def mint_set(self, market: str, amount: Any, input: Optional[str] = None,  # noqa: A002
                 ask_prices: Optional[Sequence[Any]] = None, min_tokens: Optional[int] = None,
                 slippage_bps: Optional[int] = None, deadline: Optional[int] = None) -> Dict[str, Any]:
        """Mint a set: the same slice of every outcome, paid with ``amount`` of ``input`` (the market's pair asset by
        default, its main, or the market token; int raw, or a human str/float/Decimal). You pay your fee like a bet and
        earn it back from your buyers' fees (``get_earn_back``). With ``ask_prices``, every new piece is listed for sale
        in the same transaction (one price per outcome: pair asset per share, a str/float/Decimal or a 1e18-scaled int;
        0 = keep that piece; None or [] lists nothing). One transaction. Public markets once betting has closed. Refused
        before the approval: sets not open ('Sets closed', naming why), a presale token without your wallet on its
        whitelist ('not whitelisted'), an input other than those three ('input'), under the minimum bet ('min bet'), an
        empty market or an outcome that would get no shares ('set too small'), ``ask_prices`` not a list ('askPrices')
        or not one per outcome ('one price per option') or a listed piece worth under one unit of the market's main at
        the least the mint can give ('order too small'), an explicit ``min_tokens`` above the quote ('minTokens'), the
        balance, a paused pair asset. ``min_tokens`` (the least market tokens the set may be worth after the fee, raw,
        never 0) defaults to the quote less the slippage. ``deadline``: unix seconds (chain time) after which the mint
        reverts "Deadline" (default latest block + 600 s).
        Returns the tx plus {'input', 'amount' (Amount, input), 'min_tokens' (the floor sent, Amount in the market
        token), 'deadline', 'fraction' (``SetMinted.fraction``; None when the event is missing), 'tokens' (market tokens
        the set put into the pot, after the fee), 'fee' (your fee, market tokens), 'pair_fee' (that fee in the pair
        asset: what you can earn back), 'shares' (new shares per outcome, raw), 'listed' ([{'outcome', 'order_id'}]: the
        pieces listed in the same transaction, ``OrderCreated``)}."""
        market = to_address(market, "market")
        input_in = None if input is None else to_address(input, "input")
        prices_in = [] if ask_prices is None else ask_prices
        if not isinstance(prices_in, (list, tuple)):
            raise ValidationError("askPrices", "ask_prices must be a list: one price per outcome (0 = keep that piece), "
                                               "or [].")
        asks = [parse_book_price(p, True) for p in prices_in]
        min_tokens_in = opt_uint(min_tokens, "minTokens")
        if min_tokens_in == 0:
            raise ValidationError("minTokens", "A zero minTokens is never sent; omit it to derive it from a quote.")
        if slippage_bps is not None:
            validate_slippage_bps(slippage_bps)
        explicit_deadline = None if deadline is None else to_uint(deadline, "deadline")
        host = self.address
        me = self._account
        md = self._public_market(market)
        token_in = self._set_input(market, md, input_in)
        raw = self._set_amount(amount, token_in)
        q = self._mint_quote(market, md, token_in, raw, me, slippage_bps)
        if q["blocked"]:
            raise ValidationError(q["blocked"]["reason"], q["blocked"]["message"])
        net = q["net_tokens"].raw
        if min_tokens_in is not None and min_tokens_in > net:
            raise ValidationError("minTokens", f"minTokens {min_tokens_in} is above what the set is worth now ({net} market "
                                               "tokens after the fee): lower it, or omit it.")
        floor = min_tokens_in if min_tokens_in is not None else q["min_tokens"]
        if floor == 0:
            raise ValidationError("minTokens", "The quote rounds to a zero minTokens: mint more.")
        outs, pot = self._set_outcomes(market, md)
        if asks and len(asks) != len(outs):
            raise ValidationError("one price per option", f"ask_prices needs one price per outcome ({len(outs)}; 0 = keep "
                                                          f"that piece), or none; got {len(asks)}.")
        empty = next((i for i, x in enumerate(outs) if x["circulating_shares"] * q["fraction"] // _ONE == 0), -1)
        if empty >= 0:
            raise ValidationError("set too small", f"Outcome {empty} would get no shares from this set: mint more.")
        if any(p != 0 for p in asks):
            least = 0 if pot == 0 else floor * _ONE // pot
            unit = self._main_unit(md)
            small = [i for i, x in enumerate(outs)
                     if asks[i] != 0 and (x["circulating_shares"] * least // _ONE) * asks[i] * unit["pair_unit"]
                     // (_ONE * _ONE) < unit["pair"]]
            if small:
                many = len(small) > 1
                raise ValidationError(
                    "order too small",
                    f"The piece{'s' if many else ''} of outcome{'s' if many else ''} {', '.join(str(i) for i in small)} "
                    f"would be worth under one unit of the market's main at the price given, and the whole mint would "
                    f"fail: keep {'them' if many else 'it'} (price 0), raise the price, or mint more.")
        balance = self._balance_of(token_in, me)
        if balance < raw:
            raise ValidationError("insufficient balance", f"The set needs {raw} raw units of {token_in}; the wallet holds "
                                                          f"{balance}.")
        if is_asset_paused(self.client, md["pair_asset"]):
            raise pair_asset_paused(md["pair_asset"], self.client.mains.get(md["main"]).pair_symbol,
                                    "no set can be minted (its fee converts through it)")
        if explicit_deadline is not None:
            check_deadline(explicit_deadline, self._chain_time())
        self._ensure_allowance(token_in, host, raw)
        input_of, tokens_of = self._market_formatters(market, md, token_in)
        pair_of = self._market_formatters(market, md)[0]
        dl = explicit_deadline if explicit_deadline is not None else self._block_deadline(SET_DEADLINE_SECONDS)
        h = self._tranche
        tx = self._send(h.functions.mintSet(market, token_in, raw, floor, dl, asks), self._contract_name)
        ev = next((e for e in self._events(tx, h, "SetMinted", host)
                   if _eq(e["marketToken"], market) and _eq(e["user"], me)), None)
        if ev is None:
            add_missing_event_warning(tx, self._contract_name, "SetMinted", ("fraction", "tokens", "fee", "pair_fee", "shares"))
        listed = [{"outcome": int(e["outcomeId"]), "order_id": e["orderId"]}
                  for e in self._events(tx, h, "OrderCreated", host)
                  if _eq(e["marketToken"], market) and _eq(e["seller"], me)]
        return {
            **tx, "input": token_in, "amount": input_of(raw), "min_tokens": tokens_of(floor), "deadline": dl,
            "fraction": ev["fraction"] if ev else None, "tokens": tokens_of(ev["tokens"]) if ev else None,
            "fee": tokens_of(ev["fee"]) if ev else None, "pair_fee": pair_of(ev["pairFee"]) if ev else None,
            "shares": list(ev["shares"]) if ev else None, "listed": listed,
        }

    def _unlocked_shares(self, market: str, user: str, n: int) -> List[int]:
        """``user``'s unlocked shares of every outcome (held minus listed)."""
        host = self.address
        held = self._reader.get_all_user_shares(host, market, user)
        locked = multicall(self.client, [(self._tranche.functions.sharesLockedInOrders(market, user, i), "TrancheMarket")
                                         for i in range(n)])
        out = []
        for i in range(n):
            h = held[i] if i < len(held) else 0
            out.append(h - locked[i] if h > locked[i] else 0)
        return out

    def quote_return_set(self, market: str, fraction: Any, user: Optional[str] = None) -> Dict[str, Any]:
        """What returning ``fraction`` of the market (int raw, 1e18 = the whole market; or 'max': the largest your
        unlocked shares make) pays ``user`` (default the signer) now, after the sell fee less the part of your own mint
        fee not earned back yet: sold in one piece, and in the slices ``return_set`` would use. Public markets only.
        Returns {'fraction' (the size returned; for 'max' the largest your unlocked shares make), 'tokens' (the set's
        share of the pot, Amount in market tokens), 'fee' (the sell fee charged, after the waiver), 'waived', 'pair_out'
        (what you receive sold in one piece; Amounts in the pair asset), 'slices' (the slices ``return_set`` would
        use), 'sliced_pair_out' (what you receive with them), 'blocked' (why ``return_set`` would refuse it now: 'Sets
        closed', 'Set shares' (not enough unlocked shares of an outcome), 'set too small', 'leaves dust' (less than one
        unit of the main would stay in the pot), 'fraction'; or None)}."""
        market = to_address(market, "market")
        f_in = "max" if fraction == "max" else return_fraction_arg(fraction)
        who = self._account if user is None else to_address(user, "user")
        md = self._public_market(market)
        plan = self._return_plan(market, md, who, f_in)
        sliced = None if plan["tokens"] == 0 else self._sliced_return(market, md, who, plan["tokens"], None)
        pair_of, tokens_of = self._market_formatters(market, md)
        return {
            "fraction": plan["fraction"], "tokens": tokens_of(plan["tokens"]), "fee": pair_of(plan["fee"]),
            "waived": pair_of(plan["waived"]), "pair_out": pair_of(plan["pair_out"]),
            "slices": sliced["slices"] if sliced else 1, "sliced_pair_out": pair_of(sliced["pair_out"] if sliced else 0),
            "blocked": plan["blocked"],
        }

    def _return_plan(self, market: str, md: Dict[str, Any], user: str, f_in: Any) -> Dict[str, Any]:
        """A return of ``f_in`` by ``user``: the size ('max' sized from holdings, never from the minted size, and lowered
        when it would leave dust), the one-sale quote and why the host would refuse it now."""
        outs, pot = self._set_outcomes(market, md)
        unit = self._main_unit(md)
        sets_block = self._sets_block(market, md)
        unlocked = self._unlocked_shares(market, user, len(outs))
        fraction = max_fraction_of(outs, unlocked) if f_in == "max" else f_in
        if f_in == "max" and 0 < fraction < _ONE:
            fraction = shrink_for_dust(fraction, md["general_pot"], outs, pot, unit["tokens"])
        blocked = sets_block or return_block(fraction, md["general_pot"], outs, unlocked, unit["tokens"])
        tokens = fee = waived = pair_out = 0
        if 0 < fraction <= _ONE:
            reader = self._contract(self._reader_address, "TrancheReader").functions
            tokens, fee, waived, pair_out = reader.quoteReturnSet(self.address, market, fraction, user).call()
            if not blocked and pair_out == 0:
                blocked = {"reason": "set too small", "message": "This return would be paid nothing: return more."}
        return {"fraction": fraction, "tokens": tokens, "fee": fee, "waived": waived, "pair_out": pair_out,
                "blocked": blocked, "unlocked": unlocked}

    def _sliced_return(self, market: str, md: Dict[str, Any], user: str, tokens: int,
                       slices_in: Optional[int]) -> Dict[str, int]:
        """A sliced return of ``tokens`` market tokens by ``user``: the slices (given, else the recommendation for that
        size) and what they pay after the sell fee and the waiver (the same rule as the one-sale quote)."""
        slices = slices_in
        if slices is None:
            r = self._reader.quote_redemption(market, tokens)
            slices = min(max(int(r["recommended_slices"]), 1), MAX_RETURN_SLICES)
        sim = self._reader.simulate_sliced_sell(market, tokens, slices)
        rate = int(self.client.taxes.get_tax_rate(market, user))
        paid, collected, _left = self._tranche.functions.earnBackOf(market, user).call()
        fee = sim["total_out"] * rate // 10_000
        waived = min(paid - collected if paid > collected else 0, fee)
        fee -= waived
        return {"slices": int(slices), "pair_out": sim["total_out"] - fee}

    def return_set(self, market: str, fraction: Any, slices: Optional[int] = None, min_out: Optional[int] = None,
                   slippage_bps: Optional[int] = None) -> Dict[str, Any]:
        """Return a set: ``fraction`` of every outcome's shares (int raw, 1e18 = the whole market; or 'max': the largest
        your unlocked shares make, sized from your holdings, never from the minted size) for that share of the pot, sold
        to the pair asset in ``slices`` (1-25; default: the recommendation for the size). Your sell fee comes off, waived
        up to the part of your own mint fee you have not earned back. Refused before sending: sets not open ('Sets
        closed'), a fraction out of range ('fraction'), not enough unlocked shares of an outcome ('Set shares': cancel
        listings first), an outcome with no shares, a part return taking an outcome's last share, or a return paid
        nothing ('set too small'), a return leaving less than one unit of the main in the pot ('leaves dust': return a
        little less, or the whole market), slices ('slices 1-25'), an explicit ``min_out`` above the quote ('minOut'), a
        paused pair asset. ``min_out`` (raw pair asset, never 0) defaults to the quote of the slices sent, less the
        slippage. A 'max' return that a mint by someone else breaks between the read and the send is sized again once.
        Returns the tx plus {'fraction', 'slices', 'min_out' (Amount, pair asset), 'tokens' (the set's share of the pot
        sold, ``SetReturned.tokens``; None when the event is missing), 'fee' (the sell fee charged, after the waiver),
        'waived', 'pair_out' (what you received), 'shares' (shares returned per outcome, raw)}."""
        market = to_address(market, "market")
        f_in = "max" if fraction == "max" else return_fraction_arg(fraction)
        if slices is not None and (not _is_int(slices) or slices < 1 or slices > MAX_RETURN_SLICES):
            raise ValidationError("slices 1-25", f"slices must be 1-{MAX_RETURN_SLICES}; got {slices}.")
        slices_in = None if slices is None else int(slices)
        min_out_in = opt_uint(min_out, "minOut")
        if min_out_in == 0:
            raise ValidationError("minOut", "A zero minOut is never sent; omit it to derive it from a quote.")
        if slippage_bps is not None:
            validate_slippage_bps(slippage_bps)
        me = self._account
        md = self._public_market(market)
        if is_asset_paused(self.client, md["pair_asset"]):
            raise pair_asset_paused(md["pair_asset"], self.client.mains.get(md["main"]).pair_symbol,
                                    "no set can be returned (it is paid out in it)")
        pair_of, tokens_of = self._market_formatters(market, md)
        bps = slippage_bps if slippage_bps is not None else self.client.slippage_bps["trade"]

        def attempt(fresh: bool) -> Dict[str, Any]:
            m = self._public_market(market) if fresh else md
            plan = self._return_plan(market, m, me, f_in)
            if plan["blocked"]:
                raise ValidationError(plan["blocked"]["reason"], plan["blocked"]["message"])
            sliced = self._sliced_return(market, m, me, plan["tokens"], slices_in)
            if sliced["pair_out"] == 0:
                raise ValidationError("set too small", "This return would be paid nothing in these slices: return more, or "
                                                       "use fewer slices.")
            if min_out_in is not None and min_out_in > sliced["pair_out"]:
                raise ValidationError("minOut", f"minOut {min_out_in} is above what this return pays now "
                                                f"({sliced['pair_out']}): lower it, or omit it.")
            mo = min_out_in if min_out_in is not None else min_with_slippage(sliced["pair_out"], bps)
            if mo == 0:
                raise ValidationError("minOut", f"The quote ({sliced['pair_out']}) rounds to a zero minOut: return more.")
            tx = self._send(self._tranche.functions.returnSet(market, plan["fraction"], sliced["slices"], mo),
                            self._contract_name)
            return {"tx": tx, "fraction": plan["fraction"], "slices": sliced["slices"], "min_out": mo}

        try:
            r = attempt(False)
        except BasisContractError as e:
            if f_in != "max" or e.reason != "Set shares":
                raise
            r = attempt(True)
        tx = r["tx"]
        ev = next((e for e in self._events(tx, self._tranche, "SetReturned", self.address)
                   if _eq(e["marketToken"], market) and _eq(e["user"], me)), None)
        if ev is None:
            add_missing_event_warning(tx, self._contract_name, "SetReturned", ("tokens", "fee", "waived", "pair_out", "shares"))
        return {
            **tx, "fraction": r["fraction"], "slices": r["slices"], "min_out": pair_of(r["min_out"]),
            "tokens": tokens_of(ev["tokens"]) if ev else None, "fee": pair_of(ev["fee"]) if ev else None,
            "waived": pair_of(ev["waived"]) if ev else None, "pair_out": pair_of(ev["pairOut"]) if ev else None,
            "shares": list(ev["shares"]) if ev else None,
        }

    def get_earn_back(self, market: str, wallet: Optional[str] = None) -> Dict[str, Amount]:
        """A wallet's (default the signer) set-minting fees on a public market and what it has earned back from its
        buyers' fees: {'paid' (fees paid minting sets on the market, less what returned sets took back with them),
        'collected' (collected back from buyers' fees on your sales), 'left' (how much more of your buyers' fees you can
        still be paid on this market)}, Amounts in the pair asset. While ``left`` is above 0 the fee buyers pay on your
        sales on that market goes to you, up to ``left``."""
        market = to_address(market, "market")
        who = self._account if wallet is None else to_address(wallet, "wallet")
        md = self._public_market(market)
        paid, collected, left = self._tranche.functions.earnBackOf(market, who).call()
        pair_of = self._market_formatters(market, md)[0]
        return {"paid": pair_of(paid), "collected": pair_of(collected), "left": pair_of(left)}

    def find_set_match(self, market: str, min_surplus: Optional[int] = None,
                       slippage_bps: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Look for a set the market's offers make between them, for you to match (``match_set``): one buy offer on
        every outcome (markets of at most 24 outcomes), or a buy offer on one outcome plus an offer against it. Each
        piece pays its own price and fee out of its locked money; you pay nothing and keep the market tokens left over.
        Each outcome takes its best-priced offer, passing over one too small to make a match that leaves
        ``min_surplus``. Every cover is sized to the most the pieces' sizes and money pay for (so the smallest piece is
        used up), checked by a simulation of the match itself, and halved up to six times when it leaves less than
        ``min_surplus`` (raw market tokens; default 1: anything). Returns the plan that leaves the most (valued in the
        pair asset), or None when none does. Refused when
        sets are not open ('Sets closed') or the market token is still in its presale ('Frozen'). Reads every offer of
        the market. A plan: {'market', 'kind' ('offers': one buy offer per outcome | 'yesNo': a buy offer on one
        outcome plus an offer against it), 'offer_ids', 'bundle_ids', 'fraction' (the set's size, 1e18 = the whole
        market), 'cost' (what the set costs, Amount in market tokens), 'pair_in' (what the pieces pay in, Amount in the
        pair asset), 'surplus' (market tokens left over for you, an estimate from the quotes), 'surplus_value' (that in
        the pair asset), 'min_surplus' (the floor ``match_set`` sends, raw, at least 1)}."""
        market = to_address(market, "market")
        ms = opt_uint(min_surplus, "minSurplus")
        ms = 1 if ms is None else ms
        if slippage_bps is not None:
            validate_slippage_bps(slippage_bps)
        md = self._public_market(market)
        self._require_match_open(market, md)
        caller = self.client.account.address if self.client.account else md["creator"]
        outs, pot = self._set_outcomes(market, md)
        unit = self._main_unit(md)
        offers = self.client.order_book.get_buy_offers(market, active_only=True, host="public")
        bundles = self._read_bundles(market)
        pair_price = self._contract(market, "FactoryToken").functions.getPairPrice().call()
        n = len(outs)
        if pot == 0 or any(x["circulating_shares"] == 0 for x in outs):
            return None
        h = self._tranche.functions
        ceilings = multicall(self.client, [(h.bookCeiling(market, i), "TrancheMarket") for i in range(n)])
        unit_ceiling = 9_900 * 10 ** 14 * pair_price // unit["pair_unit"]
        rates: Dict[str, int] = {}

        def rate_of(buyer: str) -> int:
            k = buyer.lower()
            if k not in rates:
                rates[k] = int(self.client.taxes.get_tax_rate(market, buyer))
            return rates[k]

        def affordable(buyer: str, escrow: int, price: int) -> int:
            """What a piece's money pays for at its price plus its buyer's fee (shares of an offer, units of a bundle)."""
            return escrow * _ONE * _ONE * 10_000 // (price * unit["pair_unit"] * (10_000 + rate_of(buyer)))

        offers_on: List[List[Dict[str, Any]]] = [[] for _ in range(n)]
        for b in offers:
            if _eq(b["buyer"], caller) or b["price_per_share"] > ceilings[b["outcome_id"]][0]:
                continue
            capacity = min(b["amount"], affordable(b["buyer"], b["escrow"], b["price_per_share"]))
            if capacity > 0:
                offers_on[b["outcome_id"]].append({"kind": "offer", "id": b["offer_id"], "outcome": b["outcome_id"],
                                                   "price": b["price_per_share"], "capacity": capacity})
        everything = (1 << n) - 1
        against_on: List[List[Dict[str, Any]]] = [[] for _ in range(n)]
        for b in bundles:
            if _eq(b["buyer"], caller) or b["price"] > unit_ceiling:
                continue
            missing = everything ^ b["mask"]
            if b["mask"] & ~everything or missing == 0 or (missing & (missing - 1)) != 0:
                continue
            x = missing.bit_length() - 1
            capacity = min(b["units"], affordable(b["buyer"], b["escrow"], b["price"]))
            if capacity > 0:
                against_on[x].append({"kind": "bundle", "id": b["bundle_id"], "outcome": x, "price": b["price"],
                                      "capacity": capacity})
        for lst in offers_on + against_on:
            lst.sort(key=lambda p: (-p["price"], -p["capacity"]))
        covers: List[Dict[str, Any]] = []

        def add_cover(kind: str, slots: List[List[Dict[str, Any]]]) -> None:
            pieces = _pick_match(slots, outs, pot, unit["pair_unit"], pair_price, ms)
            if pieces:
                covers.append({"kind": kind, "pieces": pieces})

        if n <= MAX_MATCH_PIECES:
            add_cover("offers", offers_on)
        for x in range(n):
            add_cover("yesNo", [offers_on[x], against_on[x]])
        pair_of, tokens_of = self._market_formatters(market, md)
        best: Optional[Dict[str, Any]] = None
        for cover in covers:
            f = _match_fraction(cover["pieces"], outs, pot)
            i = 0
            while i <= _MATCH_HALVINGS and f > 0:
                plan = self._price_match(market, md, cover["kind"], cover["pieces"], f, outs, pot, unit["pair_unit"], ms,
                                         slippage_bps, caller, pair_of, tokens_of)
                if plan:
                    if best is None or plan["surplus_value"].raw > best["surplus_value"].raw:
                        best = plan
                    break
                i += 1
                f //= 2
        return best

    def _price_match(self, market: str, md: Dict[str, Any], kind: str, pieces: Sequence[Dict[str, Any]], f: int,
                     outs: Sequence[Dict[str, int]], pot: int, pair_unit: int, min_surplus: int,
                     slippage_bps: Optional[int], caller: str, pair_of: Any, tokens_of: Any) -> Optional[Dict[str, Any]]:
        """One sized cover: what it pays in and buys (quotes), the surplus it leaves (at least ``min_surplus``), then a
        simulation of ``match_set`` with the floor it would send and a gas estimate within one transaction. None when it
        does not work."""
        cost = -(-(pot * f) // _ONE)
        pair_in = 0
        for p in pieces:
            amount = outs[p["outcome"]]["circulating_shares"] * f // _ONE if p["kind"] == "offer" else cost
            if amount == 0 or amount > p["capacity"]:
                return None
            base = amount * p["price"] * pair_unit // (_ONE * _ONE)
            if base == 0:
                return None
            pair_in += base
        reader = self._contract(self._reader_address, "TrancheReader").functions
        tokens_in = reader.quoteMintSet(self.address, market, md["pair_asset"], pair_in, ZERO_ADDRESS).call()[0]
        if tokens_in <= cost or tokens_in - cost < min_surplus:
            return None
        surplus = tokens_in - cost
        floor = min_with_slippage(surplus, slippage_bps if slippage_bps is not None else self.client.slippage_bps["trade"])
        send_min = max(floor, min_surplus)
        offer_ids = [p["id"] for p in pieces if p["kind"] == "offer"]
        bundle_ids = [p["id"] for p in pieces if p["kind"] == "bundle"]
        fn = self._tranche.functions.matchSet(market, offer_ids, bundle_ids, f, send_min)
        try:
            fn.call({"from": caller})
            if fn.estimate_gas({"from": caller}) > _TX_GAS_LIMIT:
                return None
        except Exception:  # noqa: BLE001
            return None
        value = self._reader.value_in_pair_asset(self.address, market, surplus)
        return {
            "market": market, "kind": kind, "offer_ids": offer_ids, "bundle_ids": bundle_ids, "fraction": f,
            "cost": tokens_of(cost), "pair_in": pair_of(pair_in), "surplus": tokens_of(surplus), "surplus_value": value,
            "min_surplus": send_min,
        }

    def _read_bundles(self, market: str) -> List[Dict[str, Any]]:
        """The open offers against outcomes of ``market`` (bundle offers): bundle_id, buyer, mask, units, price,
        escrow."""
        h = self._tranche.functions
        nxt = h.nextBundleOfferId(market).call()
        ids = list(range(nxt))
        rows = multicall(self.client, [(h.marketBundleOffers(market, i), "TrancheMarket") for i in ids])
        out = []
        for i, r in zip(ids, rows):
            buyer, active, mask, units, price, escrow = r
            if active:
                out.append({"bundle_id": i, "buyer": buyer, "mask": mask, "units": units, "price": price, "escrow": escrow})
        return out

    def _require_match_open(self, market: str, md: Dict[str, Any]) -> None:
        """Matching needs sets open and a market token past its presale ('Sets closed' / 'Frozen')."""
        block = self._sets_block(market, md)
        if block:
            raise ValidationError(block["reason"], block["message"])
        if self._contract(market, "FactoryToken").functions.frozen().call():
            raise ValidationError("Frozen", f"Market token {market} is still in its presale: offers can't be matched into "
                                            "sets until it ends.")

    def match_set(self, market: str, plan: Dict[str, Any], min_surplus: Optional[int] = None) -> Dict[str, Any]:
        """Match offers into a set (a plan from ``find_set_match``, or your own dict: ``offer_ids``, ``bundle_ids``,
        ``fraction``, optional ``min_surplus``): together they must cover every outcome once, at most 24 pieces. Each
        piece pays its own price and fee out of its locked money; you pay nothing and keep the market tokens left over,
        at least ``min_surplus`` (raw; default the plan's; never under 1: a match that leaves nothing is refused).
        Always simulated before sending (the send pipeline simulates; a piece filled or cancelled meanwhile shows as its
        reason). Refused before sending: sets not open ('Sets closed'), a presale token ('Frozen'), a plan that is not
        one ('plan'), no pieces or more than 24 ('pieces'), a piece twice ('option twice').
        Returns the tx plus {'fraction', 'min_surplus' (Amount, market tokens), 'cost' (what the set cost,
        ``SetMatched.cost``; None when the event is missing), 'pair_in' (what the pieces paid in, pair asset),
        'tokens_in' (what that bought, market tokens), 'surplus' (what you kept, market tokens), 'shares' (new shares
        per outcome, raw)}."""
        market = to_address(market, "market")
        if not isinstance(plan, dict):
            raise ValidationError("plan", "plan must be {offer_ids, bundle_ids, fraction} (find_set_match returns one).")

        def ids(v: Any, field: str) -> List[int]:
            if v is None:
                return []
            if not isinstance(v, (list, tuple)):
                raise ValidationError("plan", f"plan.{field} must be a list of ids.")
            return [to_uint(x, field) for x in v]

        offer_ids = ids(plan.get("offer_ids"), "offerIds")
        bundle_ids = ids(plan.get("bundle_ids"), "bundleIds")
        fraction = to_uint(plan.get("fraction"), "fraction")
        if fraction == 0:
            raise ValidationError("set too small", "A match of fraction 0 makes no set.")
        pieces = len(offer_ids) + len(bundle_ids)
        if pieces == 0 or pieces > MAX_MATCH_PIECES:
            raise ValidationError("pieces", f"A match takes 1 to {MAX_MATCH_PIECES} pieces; got {pieces}.")
        if len(set(offer_ids)) != len(offer_ids) or len(set(bundle_ids)) != len(bundle_ids):
            raise ValidationError("option twice", "A piece may appear once per match.")
        min_in = min_surplus if min_surplus is not None else (plan.get("min_surplus") if plan.get("min_surplus") is not None
                                                              else 1)
        ms = to_uint(min_in, "minSurplus")
        if ms == 0:
            raise ValidationError("minSurplus", "A match must leave you something: min_surplus is at least 1.")
        me = self._account
        md = self._public_market(market)
        self._require_match_open(market, md)
        pair_of, tokens_of = self._market_formatters(market, md)
        h = self._tranche
        tx = self._send(h.functions.matchSet(market, offer_ids, bundle_ids, fraction, ms), self._contract_name)
        ev = next((e for e in self._events(tx, h, "SetMatched", self.address)
                   if _eq(e["marketToken"], market) and _eq(e["matcher"], me)), None)
        if ev is None:
            add_missing_event_warning(tx, self._contract_name, "SetMatched", ("cost", "pair_in", "tokens_in", "surplus", "shares"))
        return {
            **tx, "fraction": fraction, "min_surplus": tokens_of(ms),
            "cost": tokens_of(ev["cost"]) if ev else None, "pair_in": pair_of(ev["pairIn"]) if ev else None,
            "tokens_in": tokens_of(ev["tokensIn"]) if ev else None, "surplus": tokens_of(ev["surplus"]) if ev else None,
            "shares": list(ev["shares"]) if ev else None,
        }
