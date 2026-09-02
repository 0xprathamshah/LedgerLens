"""ISO-4217 active currency codes (PROJECT.md §8, rule V006).

Embedded rather than pulled from `babel` or a web service on purpose: currency
validation runs on every invoice and must be deterministic, offline, and
identical across every worker and every test run. The list changes a handful of
times a decade, and a stale entry here is a caught validation error rather than a
silent mispost.

Excludes historical codes (DEM, FRF, …) and the fund/metal codes (XAU, XDR, …)
that cannot appear on a payable invoice.

Grouped one row per initial letter so that adding or retiring a code is a
one-word, reviewable diff.
"""

from __future__ import annotations

_GROUPED = (
    "AED AFN ALL AMD ANG AOA ARS AUD AWG AZN",
    "BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP BYN BZD",
    "CAD CDF CHF CLP CNY COP CRC CUP CVE CZK",
    "DJF DKK DOP DZD",
    "EGP ERN ETB EUR",
    "FJD FKP",
    "GBP GEL GHS GIP GMD GNF GTQ GYD",
    "HKD HNL HRK HTG HUF",
    "IDR ILS INR IQD IRR ISK",
    "JMD JOD JPY",
    "KES KGS KHR KMF KPW KRW KWD KYD KZT",
    "LAK LBP LKR LRD LSL LYD",
    "MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN",
    "NAD NGN NIO NOK NPR NZD",
    "OMR",
    "PAB PEN PGK PHP PKR PLN PYG",
    "QAR",
    "RON RSD RUB RWF",
    "SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL",
    "THB TJS TMT TND TOP TRY TTD TWD TZS",
    "UAH UGX USD UYU UZS",
    "VES VND VUV",
    "WST",
    "XAF XCD XOF XPF",
    "YER",
    "ZAR ZMW ZWG",
)

ISO_4217: frozenset[str] = frozenset(code for row in _GROUPED for code in row.split())


def is_valid(code: str | None) -> bool:
    return bool(code) and code.upper() in ISO_4217
