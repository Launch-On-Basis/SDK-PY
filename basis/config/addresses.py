"""Address books per chain. Keys are camelCase, same as the TS SDK.

A zero address means "not deployed": the module using it raises ``NotDeployedError`` without an RPC call.
(TypeScript SDK: src/config/addresses.ts.)
"""

import copy
import re
from typing import Any, Dict, List, Optional, TypedDict

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"


class MainEntry(TypedDict, total=False):
    """One main token with its own pair asset."""
    key: str
    label: str
    main: str
    pairAsset: str
    vault: str
    pairSymbol: str
    pairDecimals: int
    dollarSupplyMultiplier: int


ADDRESS_KEYS = (
    "swap", "factory", "taxes", "leverage",
    "mainLens",
    "loanHub", "vesting", "liquidator", "hopExecutor",
    "tranche",
    "tranchePrivate",
    "resolver", "trancheReader", "redemptionReader",
    "upDown",
    "bondToken",
    "wrappedNative",
    "referrals",
    "erc8004Registry",
)

OPTIONAL_ADDRESS_KEYS = (
    "extraRankedHost",
)


def empty_address_book() -> Dict[str, Any]:
    book: Dict[str, Any] = {k: ZERO_ADDRESS for k in ADDRESS_KEYS}
    book["mains"] = []
    book["defaultMain"] = "stasis-usdg"
    return book


EMPTY_ADDRESS_BOOK: Dict[str, Any] = empty_address_book()

ROBINHOOD_ADDRESSES: Dict[str, Any] = {
    **empty_address_book(),
    "swap": ZERO_ADDRESS,
    "factory": ZERO_ADDRESS,
    "taxes": ZERO_ADDRESS,
    "leverage": ZERO_ADDRESS,
    "mainLens": ZERO_ADDRESS,
    "loanHub": ZERO_ADDRESS,
    "vesting": ZERO_ADDRESS,
    "liquidator": ZERO_ADDRESS,
    "hopExecutor": ZERO_ADDRESS,
    "tranche": ZERO_ADDRESS,
    "tranchePrivate": ZERO_ADDRESS,
    "resolver": ZERO_ADDRESS,
    "trancheReader": ZERO_ADDRESS,
    "redemptionReader": ZERO_ADDRESS,
    "upDown": ZERO_ADDRESS,
    "bondToken": "0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168",
    "wrappedNative": "0x0Bd7D308f8E1639FAb988df18A8011f41EAcAD73",
    "referrals": "0xd324299e3487b5efcd6C431FD45363E41D41F151",
    "erc8004Registry": "0x8004A169FB4a3325136EB29fA0ceB6D2e539a432",
    "mains": [
        {
            "key": "stasis-usdg", "label": "STASIS",
            "main": "0x0000000000000000000000000000000000000000",
            "pairAsset": "0x5fc5360D0400a0Fd4f2af552ADD042D716F1d168",
            "vault": "0x0000000000000000000000000000000000000000",
            "pairSymbol": "USDG", "pairDecimals": 6, "dollarSupplyMultiplier": 1,
        },
    ],
    "defaultMain": "stasis-usdg",
}

ROBINHOOD_PAPER_ADDRESSES: Dict[str, Any] = {
    **empty_address_book(),
    "swap": "0x06ddc643C882A020444009d83511776184730B26",
    "factory": "0xE5aa604E4F796551169cb16fa5eB4F9B79a7769E",
    "taxes": "0xFf4552Ab3a1a175b0c8dF64E59144eE54ab3F712",
    "leverage": "0x68193EA18448981Be1511C175211265B3C783e80",
    "mainLens": "0x1811e63B0751a50c3ae9C73FF2BE15F1f696cfcc",
    "loanHub": "0x7E545c2562c506848fc5d057581274dE65E14135",
    "vesting": "0x8d59A68E5eD1587Baac8107D0Fea085F510e72A0",
    "liquidator": "0xF50C94A0161727703eeADa9689D082dc14940518",
    "hopExecutor": "0xf2ebC14db5EA603Ffa523Fe9A0aA12cA6a548eb0",
    "tranche": "0x6C540d82d30e210B896e4a27607fa5bc5a82B112",
    "tranchePrivate": "0x7943Ba12cB8f7c261201e8D4c88b15b0902Ea270",
    "resolver": "0x0e3Ed3024a279a9bb4d60E1AF01cA2368fead7d8",
    "trancheReader": "0xbC0dc854D041a69975c2cb808A6e257d60a92C67",
    "redemptionReader": "0xE0262E6748e9c41DeffDDFEb787762CCefBBe344",
    "upDown": "0xd802d4444f671E628f3980a186D240617F22F4A8",
    "bondToken": "0x477b7223Ce57f920A5e8F215112362bDA0d2B1f9",
    "wrappedNative": "0x0Bd7D308f8E1639FAb988df18A8011f41EAcAD73",
    "referrals": "0xAB0E1e92Bfd4484140E0085231EcC4cB44228f6e",
    "erc8004Registry": "0x8004A169FB4a3325136EB29fA0ceB6D2e539a432",
    "mains": [
        {
            "key": "stasis-usdg", "label": "STASIS",
            "main": "0xF67A81FD67f70CE23ef549966d14f09e73A375c2",
            "pairAsset": "0x477b7223Ce57f920A5e8F215112362bDA0d2B1f9",
            "vault": "0x5ffDf1030160Fc11699fC363711427a2D5B7D669",
            "pairSymbol": "tUSDG", "pairDecimals": 6, "dollarSupplyMultiplier": 1,
        },
        {
            "key": "tnvdaplus-tnvda", "label": "tNVDA+",
            "main": "0xDAe1DC94A2780226eF3B67e2b3ACf60BdffCc772",
            "pairAsset": "0xc6614201D7789FCB5b7B782D58De19ea8B900821",
            "vault": "0x5ffDf1030160Fc11699fC363711427a2D5B7D669",
            "pairSymbol": "tNVDA", "pairDecimals": 18, "dollarSupplyMultiplier": 200,
        },
        {
            "key": "tethplus-teth", "label": "tETH+",
            "main": "0xb846F84A3bA5CB18131c3EF1D7cEDFB35ae12ad1",
            "pairAsset": "0x7d2F1D4e3Af725CAE4D1b795352f3aB6323B1dED",
            "vault": "0x5ffDf1030160Fc11699fC363711427a2D5B7D669",
            "pairSymbol": "tETH", "pairDecimals": 18, "dollarSupplyMultiplier": 2500,
        },
    ],
    "defaultMain": "stasis-usdg",
}


_ADDRESS_RE = re.compile(r"0x[0-9a-fA-F]{40}")
_ZERO_RE = re.compile(r"0x0{40}")
_MAIN_ENTRY_KEYS = frozenset(("key", "label", "main", "pairAsset", "vault", "pairSymbol", "pairDecimals", "dollarSupplyMultiplier"))


def is_zero_address(address: Optional[str]) -> bool:
    """"Not deployed": absent (None / "") or the zero address (``0x`` + 40 zeros). The one zero check of the SDK (TS
    ``isZeroAddress`` is the same): a short form such as ``0x0`` is not an address, so it is not zero either (the
    address book refuses it in :func:`merge_address_book`)."""
    if not address:
        return True
    return isinstance(address, str) and _ZERO_RE.fullmatch(address) is not None


def _book_address(v: Any, where: str) -> str:
    from web3 import Web3

    from ..core.errors import ValidationError
    if not isinstance(v, str) or _ADDRESS_RE.fullmatch(v) is None:
        shown = f'"{v}"' if isinstance(v, str) else _shown(v)
        raise ValidationError("addresses", f"addresses.{where} must be an address (0x + 40 hex digits), got {shown}.")
    body = v[2:]
    if body != body.lower() and body != body.upper() and Web3.to_checksum_address(v) != v:
        raise ValidationError("addresses",
                              f"addresses.{where} has a bad EIP-55 checksum ({v}): check it, or pass it all lower-case.")
    return Web3.to_checksum_address(v)


def _shown(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return "undefined" if v is None else str(v)


def _book_main(m: Any, i: int) -> Dict[str, Any]:
    from ..core.errors import ValidationError
    from ..core.opts import did_you_mean
    if not isinstance(m, dict):
        raise ValidationError("addresses", f"addresses.mains[{i}] must be an object, got {_shown(m)}.")
    for k in m:
        if k not in _MAIN_ENTRY_KEYS:
            order = ("key", "label", "main", "pairAsset", "vault", "pairSymbol", "pairDecimals", "dollarSupplyMultiplier")
            raise ValidationError("addresses", f'addresses.mains[{i}] has an unknown key "{k}".{did_you_mean([k], order)}')
    key = m.get("key")
    if not isinstance(key, str) or not key:
        raise ValidationError("addresses", f"addresses.mains[{i}].key must be a non-empty string.")
    if m.get("label") is not None and not isinstance(m["label"], str):
        raise ValidationError("addresses", f"addresses.mains[{i}].label must be a string.")
    if m.get("pairSymbol") is not None and not isinstance(m["pairSymbol"], str):
        raise ValidationError("addresses", f"addresses.mains[{i}].pairSymbol must be a string.")
    dec = m.get("pairDecimals")
    if dec is not None and (isinstance(dec, bool) or not isinstance(dec, int) or dec < 0 or dec > 255):
        raise ValidationError("addresses", f"addresses.mains[{i}].pairDecimals must be a whole number 0-255, got {_shown(dec)}.")
    dsm = m.get("dollarSupplyMultiplier")
    if dsm is not None and (isinstance(dsm, bool) or not isinstance(dsm, int) or dsm < 1):
        raise ValidationError("addresses", f"addresses.mains[{i}].dollarSupplyMultiplier must be a whole number of at least 1, got {_shown(dsm)}.")
    out: Dict[str, Any] = {
        "key": key, "label": m.get("label") if m.get("label") is not None else key,
        "main": _book_address(m.get("main"), f"mains[{i}].main"),
        "pairAsset": _book_address(m.get("pairAsset"), f"mains[{i}].pairAsset"),
        "vault": _book_address(m.get("vault"), f"mains[{i}].vault"),
    }
    if m.get("pairSymbol") is not None:
        out["pairSymbol"] = m["pairSymbol"]
    if dec is not None:
        out["pairDecimals"] = dec
    if dsm is not None:
        out["dollarSupplyMultiplier"] = dsm
    return out


def merge_address_book(base: Dict[str, Any], overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Shallow-merge overrides over a preset; ``mains`` is replaced as a whole when given. Every override is checked
    first (``ValidationError("addresses")``): a known key only, addresses ``0x`` + 40 hex digits (checksummed on the
    way in; the zero address = not deployed), ``mains`` entries with a key and their three addresses, ``defaultMain`` a
    non-empty string. ``None`` values are skipped."""
    from ..core.errors import ValidationError
    if overrides is None:
        overrides = {}
    if not isinstance(overrides, dict):
        raise ValidationError("addresses", f"addresses must be a dict of address-book overrides, got {_shown(overrides)}.")
    single = set(ADDRESS_KEYS) | set(OPTIONAL_ADDRESS_KEYS)
    out = copy.deepcopy(base)
    for k, v in overrides.items():
        if v is None:
            continue
        if k == "mains":
            if not isinstance(v, (list, tuple)):
                raise ValidationError("addresses", f"addresses.mains must be a list, got {_shown(v)}.")
            out["mains"] = [_book_main(m, i) for i, m in enumerate(v)]
        elif k == "defaultMain":
            if not isinstance(v, str) or not v:
                raise ValidationError("addresses", f"addresses.defaultMain must be a non-empty string, got {_shown(v)}.")
            out["defaultMain"] = v
        elif k in single:
            out[k] = _book_address(v, k)
        else:
            from ..core.opts import did_you_mean
            names = [*ADDRESS_KEYS, *OPTIONAL_ADDRESS_KEYS, "mains", "defaultMain"]
            known = ", ".join(names)
            raise ValidationError("addresses", f'addresses has an unknown key "{k}" (known: {known}).{did_you_mean([k], names)}')
    return out
