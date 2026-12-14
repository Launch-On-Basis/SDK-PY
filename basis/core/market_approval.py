"""Market approvals: BASIS approves each new market with an EIP-712 signature (the AI review, ``api.approve_market``).
Checked here the way the market host checks it, so a bad approval is caught before gas or the single-use signature is
spent. TypeScript SDK: src/core/marketApproval.ts.

Approval dicts (``api.approve_market``) use snake_case keys: an approved one is
``{'approved': True, 'decision': 'approve', 'market_type', 'signed': {'name','symbol','outcomes','endTime','eventEnd',
'optionCloses'}, 'signature',
'deadline' (int, unix seconds), 'content_hash', 'verifying_contract', 'signer', + optional 'chain_id', 'host'
(the host to call ``create_market`` on), 'escalated', 'model'}``; a rejection ``{'approved': False, 'decision': 'reject',
'category'?, 'reason'?, ...}``. A route error (400/401/413/429/500/503) raises BasisApiError with its ``code``.
"""

import re
from typing import Any, Dict, List, Optional, Sequence, Union

from eth_abi import encode as abi_encode
from eth_account import Account
from eth_account.messages import encode_typed_data
from web3 import Web3

from .errors import ValidationError
from .units import check_text, to_address, to_uint

RESULT_ANY_TIME = 1

MARKET_APPROVAL_DOMAIN = {"name": "BASIS Markets", "version": "1"}

MARKET_APPROVAL_TYPES = {
    "MarketApproval": [
        {"name": "creator", "type": "address"},
        {"name": "contentHash", "type": "bytes32"},
        {"name": "deadline", "type": "uint256"},
    ],
}

_HALF_N = 0x7FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF5D576E7357A4501DDFE92F46681B20A0

_HEX_RE = re.compile(r"0x[0-9a-fA-F]*")


def _h(s: str) -> bytes:
    return bytes(Web3.keccak(text=s))


def _kind_of(v: Any) -> str:
    """What a value is in a refusal message, in the words of TS ``typeof`` (as the API's outcomes check words it):
    None is "null"."""
    if v is None:
        return "null"
    return {str: "string", bool: "boolean", int: "number", float: "number"}.get(type(v), "object")


def _seconds_list(v: Any, field: str) -> List[int]:
    """A list of unix-seconds values (``field``): a list/tuple of whole numbers (:func:`to_uint`), else
    ``ValidationError(field)``. None: []."""
    if v is None:
        return []
    if not isinstance(v, (list, tuple)):
        raise ValidationError(field, f"{field} must be an array of unix seconds ([] for none), got {_kind_of(v)}.")
    return [to_uint(c, field) for c in v]


def market_content_hash(name: str, symbol: str, outcomes: Sequence[str], end_time: Optional[int] = 0,
                        event_end: Optional[int] = 0, option_closes: Optional[Sequence[int]] = None) -> str:
    """The approval's ``contentHash`` of a market, as the host computes it:
    ``content5 = keccak256(abi.encode(keccak(name), keccak(symbol), keccak(concat(keccak(option_i))), endTime, eventEnd))``,
    and with per-answer closes (public host) ``keccak256(abi.encode(content5, keccak256(abi.encodePacked(optionCloses))))``.
    The private host always signs ``content5`` (pass no ``option_closes``, or []).
    The values are hashed exactly as given: ``0`` and ``end_time`` in ``option_closes`` (or ``event_end`` equal to
    ``end_time``) mean the same market on chain but hash differently. ``create_market`` and ``approve_market`` send the
    one canonical form (:func:`canonical_market_times`).
    ``name`` and ``symbol`` must be str and ``outcomes`` a list/tuple of str (anything else is ``ValidationError``
    'name' / 'symbol' / 'outcomes', never converted to text). They are hashed as UTF-8, so each must be well-formed
    text: a lone surrogate is refused with the same rules (:func:`check_text`). The times are whole numbers of seconds
    (``ValidationError`` 'endTime' / 'eventEnd' / 'optionCloses'); None: 0 / []. Same rules and messages in TS. Returns
    lowercase 0x-hex."""
    for v, field in ((name, "name"), (symbol, "symbol")):
        if not isinstance(v, str):
            raise ValidationError(field, f"{field} must be a string, got {_kind_of(v)}.")
    if not isinstance(outcomes, (list, tuple)) or any(not isinstance(o, str) for o in outcomes):
        got = "an array with a non-string entry" if isinstance(outcomes, (list, tuple)) else _kind_of(outcomes)
        raise ValidationError("outcomes", f"outcomes must be an array of answer strings, got {got}.")
    check_text(name, "name")
    check_text(symbol, "symbol")
    for o in outcomes:
        check_text(o, "outcomes")
    end = 0 if end_time is None else to_uint(end_time, "endTime")
    ev = 0 if event_end is None else to_uint(event_end, "eventEnd")
    closes = _seconds_list(option_closes, "optionCloses")
    options_hash = bytes(Web3.keccak(b"".join(_h(o) for o in outcomes)))
    content5 = bytes(Web3.keccak(abi_encode(["bytes32", "bytes32", "bytes32", "uint256", "uint256"],
                                            [_h(name), _h(symbol), options_hash, end, ev])))
    if not closes:
        return "0x" + content5.hex()
    closes_hash = bytes(Web3.keccak(b"".join(c.to_bytes(32, "big") for c in closes)))
    return "0x" + bytes(Web3.keccak(abi_encode(["bytes32", "bytes32"], [content5, closes_hash]))).hex()


def canonical_market_times(end_time: int, event_end: Optional[int], option_closes: Optional[Sequence[int]],
                           market_type: str = "public") -> Dict[str, Any]:
    """The canonical form of a market's times (the signed hash is over the values as sent, so one market must have one
    spelling): ``event_end`` equal to ``end_time`` becomes 0; ``option_closes`` entries equal to ``end_time`` become 0,
    and a list of only 0s becomes []. A private market takes no per-answer closes (a list with one is
    ``ValidationError('optionCloses')``). Nothing else is changed or checked here (an ``event_end`` on an open-ended
    market is the create's refusal). Whole numbers only (``ValidationError`` 'endTime' / 'eventEnd' /
    'optionCloses'). Returns {'end_time', 'event_end', 'option_closes'}: when betting closes (0 = open-ended), when the
    result is due (0 = when betting closes; ``RESULT_ANY_TIME`` (1) = any time; a later time = from then), and [] when no
    answer closes early, else one per answer, 0 = with the market (never ``end_time`` itself). Same rules in TS
    (``canonicalMarketTimes``)."""
    end = to_uint(end_time, "endTime")
    ev = 0 if event_end is None else to_uint(event_end, "eventEnd")
    if end != 0 and ev == end:
        ev = 0
    closes = [0 if end != 0 and c == end else c for c in _seconds_list(option_closes, "optionCloses")]
    if all(c == 0 for c in closes):
        closes = []
    if market_type == "private" and closes:
        raise ValidationError("optionCloses", "Answers cannot close on their own dates on a private market: send "
                                              "option_closes [] (or leave it out).")
    return {"end_time": end, "event_end": ev, "option_closes": closes}


def verify_market_approval(
    host: str,
    chain_id: int,
    creator: str,
    name: str,
    symbol: str,
    outcomes: Sequence[str],
    deadline: int,
    signature: Union[str, bytes],
    expected_signer: str,
    content_hash: Optional[str] = None,
    end_time: Optional[int] = 0,
    event_end: Optional[int] = 0,
    option_closes: Optional[Sequence[int]] = None,
) -> str:
    """Check a market approval locally, the way the host will: a well-formed EIP-712 signature by ``expected_signer``
    (the signer the host accepts: read it from the host), for this host, creator, market strings, times (``end_time``,
    ``event_end``, ``option_closes``, hashed as given: pass the values that go on chain) and deadline.
    ``content_hash`` (the gateway's, when it sent one) must match the local hash.
    ``end_time``: when betting closes, as sent to ``createMarket`` (default 0, open-ended; None too). ``event_end``:
    when the result is due, as sent (default 0, at the close; None too). ``option_closes``: each answer's own close, as
    sent (default [], none; None too); the private host takes none.
    Returns the recovered signer (checksummed); raises ``ValidationError('Invalid approval', ...)`` on any mismatch
    (a string that is not well-formed text: rule 'name' / 'symbol' / 'outcomes', as ``market_content_hash``).
    Does not check expiry or single use. ``host``, ``creator`` and ``expected_signer`` are strict addresses
    (:func:`to_address`: a wrong checksum is refused, rule ``host`` / ``creator`` / ``expectedSigner``)."""
    host = to_address(host, "host")
    creator = to_address(creator, "creator")
    expected_signer = to_address(expected_signer, "expectedSigner")
    local_hash = market_content_hash(name, symbol, outcomes, end_time, event_end, option_closes)
    if content_hash and content_hash.lower() != local_hash.lower():
        raise ValidationError(
            "Invalid approval",
            f"The approval's contentHash {content_hash} does not match the name/symbol/outcomes/times being sent ({local_hash}): "
            "submit the signed values unchanged.",
        )
    if isinstance(signature, (bytes, bytearray)):
        sig = bytes(signature)
    elif isinstance(signature, str) and _HEX_RE.fullmatch(signature) and len(signature) % 2 == 0:
        sig = bytes.fromhex(signature[2:])
    else:
        sig = b""
    if len(sig) != 65:
        raise ValidationError("Invalid approval", "The approval signature must be 65 bytes (r, s, v).")
    s = int.from_bytes(sig[32:64], "big")
    v = sig[64]
    if v not in (27, 28):
        raise ValidationError("Invalid approval", f"The approval signature has v = {v}; the host accepts only 27 or 28.")
    if s > _HALF_N:
        raise ValidationError("Invalid approval", "The approval signature has a high s value; the host refuses it.")

    try:
        message = encode_typed_data(full_message={
            "types": {
                "EIP712Domain": [
                    {"name": "name", "type": "string"},
                    {"name": "version", "type": "string"},
                    {"name": "chainId", "type": "uint256"},
                    {"name": "verifyingContract", "type": "address"},
                ],
                **MARKET_APPROVAL_TYPES,
            },
            "primaryType": "MarketApproval",
            "domain": {**MARKET_APPROVAL_DOMAIN, "chainId": int(chain_id), "verifyingContract": host},
            "message": {
                "creator": creator,
                "contentHash": bytes.fromhex(local_hash[2:]),
                "deadline": int(deadline),
            },
        })
        recovered = Account.recover_message(message, signature=sig)
    except Exception as e:  # noqa: BLE001
        raise ValidationError("Invalid approval", f"The approval signature cannot be recovered: {e}") from e
    if recovered.lower() != expected_signer.lower():
        raise ValidationError(
            "Invalid approval",
            f"The approval was signed by {recovered}, not the host's approval signer {expected_signer}. "
            "It was issued for another wallet, host, chain or content, or by another key: request a new approval.",
        )
    return recovered


__all__ = ["MARKET_APPROVAL_DOMAIN", "MARKET_APPROVAL_TYPES", "RESULT_ANY_TIME", "canonical_market_times", "market_content_hash",
           "verify_market_approval"]
