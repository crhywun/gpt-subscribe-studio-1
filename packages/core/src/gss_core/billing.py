"""按账单国家生成 Stripe 账单地址。

美国使用项目既定的五个免税州规则（AK/DE/MT/NH/OR），与
`apps/web/src/card-payment/billingExamples.ts`、`scripts/tax_free_billing.py`
同源：真实城市、真实 ZIP、真实街道名，门牌号随机。免税州让 Plus 的应付总额
稳定在标价，地址每变一次上游就会重算税额并导致 expected_amount 不匹配。
"""

from __future__ import annotations

import os
import secrets
from typing import Dict, List, Mapping, TypedDict

from gss_core.countries import normalize_country


class BillingAddress(TypedDict):
    name: str
    line1: str
    city: str
    state: str
    postal_code: str
    country: str


class _Place(TypedDict):
    city: str
    state: str
    postal_code: str
    streets: List[str]


class _TaxFreePlace(TypedDict):
    city: str
    zips: List[str]
    streets: List[str]


_FIRST = ("James", "David", "Michael", "Daniel", "Emma", "Olivia", "Sofia", "Maria")
_LAST = ("Miller", "Johnson", "Garcia", "Santos", "Kim", "Tanaka", "Silva", "Nguyen")

#: Five states without a statewide sales tax; generated from billingExamples.ts.
_US_TAX_FREE: Dict[str, List[_TaxFreePlace]] = {
    "OR": [
        {"city": "Portland",
         "zips": ["97201", "97204", "97205", "97209", "97210", "97211", "97212", "97214", "97215", "97217", "97219", "97225", "97227", "97232", "97239"],
         "streets": ["NE Alberta St", "SE Hawthorne Blvd", "NW 23rd Ave", "SW Barbur Blvd", "NE Sandy Blvd", "SE Division St", "N Mississippi Ave", "NW Lovejoy St", "SE Belmont St", "NE Broadway", "SW Morrison St", "SE Powell Blvd", "NE Glisan St", "NW Thurman St", "SE Clinton St", "NE Skidmore St"]},
        {"city": "Eugene",
         "zips": ["97401", "97402", "97403", "97404", "97405"],
         "streets": ["Willamette St", "E 13th Ave", "W 7th Ave", "Coburg Rd", "Franklin Blvd", "Hilyard St", "Chambers St", "Barger Dr"]},
        {"city": "Salem",
         "zips": ["97301", "97302", "97303", "97304", "97305"],
         "streets": ["Commercial St SE", "State St", "Center St NE", "Lancaster Dr SE", "Market St NE", "Hawthorne Ave SE", "Liberty St S"]},
        {"city": "Bend",
         "zips": ["97701", "97702", "97703"],
         "streets": ["NW Wall St", "SW Century Dr", "NE 3rd St", "SW Highland Ave", "NW Franklin Ave", "SE Reed Market Rd"]},
        {"city": "Beaverton",
         "zips": ["97005", "97006", "97007", "97008"],
         "streets": ["SW Broadway St", "SW Canyon Rd", "SW Hall Blvd", "SW Allen Blvd", "SW Watson Ave", "SW Farmington Rd"]},
        {"city": "Corvallis",
         "zips": ["97330", "97331", "97333"],
         "streets": ["NW Monroe Ave", "SW 3rd St", "NW Van Buren Ave", "SW Philomath Blvd", "NW Harrison Blvd"]},
    ],
    "MT": [
        {"city": "Billings",
         "zips": ["59101", "59102", "59105", "59106"],
         "streets": ["Grand Ave", "Central Ave", "Poly Dr", "Rimrock Rd", "24th St W", "Monad Rd", "Broadwater Ave", "King Ave W"]},
        {"city": "Missoula",
         "zips": ["59801", "59802", "59803", "59808"],
         "streets": ["Higgins Ave", "Brooks St", "Reserve St", "South Ave", "Stephens Ave", "Ryman St", "S 3rd St W"]},
        {"city": "Bozeman",
         "zips": ["59715", "59718"],
         "streets": ["W Main St", "N 19th Ave", "W Babcock St", "S 11th Ave", "W Olive St", "Ferguson Ave"]},
        {"city": "Helena",
         "zips": ["59601", "59602"],
         "streets": ["N Last Chance Gulch", "Euclid Ave", "Prospect Ave", "Montana Ave", "N Benton Ave", "Saddle Dr"]},
        {"city": "Great Falls",
         "zips": ["59401", "59404", "59405"],
         "streets": ["Central Ave", "10th Ave S", "3rd St NW", "Fox Farm Rd", "2nd Ave N", "Smelter Ave NE"]},
        {"city": "Kalispell",
         "zips": ["59901"],
         "streets": ["S Main St", "E Idaho St", "N Meridian Rd", "US Highway 93 S", "W Reserve Dr"]},
    ],
    "DE": [
        {"city": "Wilmington",
         "zips": ["19801", "19803", "19805", "19806", "19808", "19809", "19810"],
         "streets": ["N Market St", "Delaware Ave", "Concord Pike", "Kirkwood Hwy", "Lancaster Ave", "Foulk Rd", "N Union St", "Pennsylvania Ave", "W 4th St"]},
        {"city": "Dover",
         "zips": ["19901", "19904"],
         "streets": ["S State St", "N DuPont Hwy", "Loockerman St", "S Governors Ave", "W Division St", "Hazel Rd"]},
        {"city": "Newark",
         "zips": ["19711", "19713"],
         "streets": ["E Main St", "Elkton Rd", "S College Ave", "Cleveland Ave", "New London Rd", "Paper Mill Rd"]},
        {"city": "Middletown",
         "zips": ["19709"],
         "streets": ["N Broad St", "W Main St", "E Lake St", "Levels Rd", "W Commerce St"]},
        {"city": "Smyrna",
         "zips": ["19977"],
         "streets": ["S Dupont Blvd", "E Glenwood Ave", "N Main St", "Wheatleys Pond Rd"]},
        {"city": "Milford",
         "zips": ["19963"],
         "streets": ["N Walnut St", "SE Front St", "Milford Harrington Hwy", "S Dupont Blvd", "Causey Ave"]},
    ],
    "NH": [
        {"city": "Manchester",
         "zips": ["03101", "03102", "03103", "03104", "03109"],
         "streets": ["Elm St", "S Willow St", "Hanover St", "Mammoth Rd", "Beech St", "Second St", "Union St", "Bridge St", "Chestnut St"]},
        {"city": "Nashua",
         "zips": ["03060", "03062", "03063", "03064"],
         "streets": ["Main St", "Amherst St", "Daniel Webster Hwy", "E Dunstable Rd", "Broad St", "Concord St", "Exit 5 Dr"]},
        {"city": "Concord",
         "zips": ["03301", "03303"],
         "streets": ["N Main St", "Loudon Rd", "S Main St", "Pleasant St", "Stickney Ave", "Hall St"]},
        {"city": "Portsmouth",
         "zips": ["03801"],
         "streets": ["Congress St", "Islington St", "Lafayette Rd", "Woodbury Ave", "Maplewood Ave", "Middle St"]},
        {"city": "Dover",
         "zips": ["03820"],
         "streets": ["Central Ave", "Locust St", "Silver St", "Washington St", "Cocheco St"]},
        {"city": "Keene",
         "zips": ["03431"],
         "streets": ["Main St", "Winchester St", "West St", "Court St", "Emerald St"]},
        {"city": "Salem",
         "zips": ["03079"],
         "streets": ["S Broadway", "N Broadway", "Main St", "Industrial Dr", "Cluff Crossing Rd"]},
    ],
    "AK": [
        {"city": "Anchorage",
         "zips": ["99501", "99502", "99503", "99504", "99507", "99508", "99515", "99516", "99517", "99518"],
         "streets": ["W 4th Ave", "E Northern Lights Blvd", "Spenard Rd", "Minnesota Dr", "Tudor Rd", "Abbott Rd", "Huffman Rd", "Lake Otis Pkwy", "C St", "Boniface Pkwy", "Muldoon Rd"]},
        {"city": "Fairbanks",
         "zips": ["99701", "99709", "99712"],
         "streets": ["Airport Way", "College Rd", "Johansen Expy", "Cushman St", "Barnette St", "Peger Rd"]},
        {"city": "Juneau",
         "zips": ["99801"],
         "streets": ["Egan Dr", "Glacier Hwy", "Mendenhall Loop Rd", "Douglas Hwy", "Channel Dr"]},
        {"city": "Wasilla",
         "zips": ["99654"],
         "streets": ["E Parks Hwy", "N Main St", "S Knik Goose Bay Rd", "E Palmer Wasilla Hwy"]},
        {"city": "Eagle River",
         "zips": ["99577"],
         "streets": ["Old Glenn Hwy", "E Eagle River Loop Rd", "Business Blvd", "Snowshoe Cir"]},
        {"city": "Sitka",
         "zips": ["99835"],
         "streets": ["Lincoln St", "Harbor Dr", "Halibut Point Rd", "Sawmill Creek Rd"]},
    ],
}

#: The five states exposed to callers (also used by tests and the panel).
TAX_FREE_STATES: List[str] = list(_US_TAX_FREE)

#: Other billing countries keep their single representative address.
_PLACES: Dict[str, List[_Place]] = {
    "PH": [
        {"city": "Makati", "state": "NCR", "postal_code": "1226", "streets": ["Ayala Avenue", "Paseo de Roxas"]},
        {"city": "Quezon City", "state": "NCR", "postal_code": "1100", "streets": ["EDSA", "Quezon Avenue"]},
    ],
    "CL": [
        {"city": "Santiago", "state": "RM", "postal_code": "8320000", "streets": ["Avenida Libertador Bernardo O'Higgins", "Avenida Providencia"]},
    ],
    "EG": [
        {"city": "Cairo", "state": "C", "postal_code": "11511", "streets": ["Tahrir Square", "Kasr El Nil Street"]},
    ],
    "JP": [
        {"city": "Shibuya", "state": "Tokyo", "postal_code": "150-0002", "streets": ["Dogenzaka", "Jingumae"]},
        {"city": "Chuo", "state": "Osaka", "postal_code": "541-0041", "streets": ["Bingo-machi", "Kitahama"]},
    ],
    "GB": [
        {"city": "London", "state": "ENG", "postal_code": "SW1A 1AA", "streets": ["Baker Street", "Oxford Street"]},
    ],
    "TR": [
        {"city": "Istanbul", "state": "34", "postal_code": "34433", "streets": ["Istiklal Caddesi", "Bagdat Caddesi"]},
    ],
    "BR": [
        {"city": "Sao Paulo", "state": "SP", "postal_code": "01310-100", "streets": ["Avenida Paulista", "Rua Augusta"]},
    ],
    "MX": [
        {"city": "Ciudad de Mexico", "state": "CMX", "postal_code": "06600", "streets": ["Paseo de la Reforma", "Avenida Insurgentes Sur"]},
    ],
    "IN": [
        {"city": "Mumbai", "state": "MH", "postal_code": "400001", "streets": ["Dr Dadabhai Naoroji Road", "Marine Drive"]},
    ],
    "ID": [
        {"city": "Jakarta", "state": "JK", "postal_code": "12190", "streets": ["Jl. Jend. Sudirman", "Jl. MH Thamrin"]},
    ],
    "VN": [
        {"city": "Ho Chi Minh City", "state": "SG", "postal_code": "700000", "streets": ["Dong Khoi", "Nguyen Hue"]},
    ],
    "TH": [
        {"city": "Bangkok", "state": "10", "postal_code": "10330", "streets": ["Sukhumvit Road", "Silom Road"]},
    ],
    "MY": [
        {"city": "Kuala Lumpur", "state": "KL", "postal_code": "50088", "streets": ["Jalan Ampang", "Jalan Bukit Bintang"]},
    ],
    "SG": [
        {"city": "Singapore", "state": "SG", "postal_code": "018956", "streets": ["Raffles Place", "Orchard Road"]},
    ],
    "KR": [
        {"city": "Seoul", "state": "11", "postal_code": "04524", "streets": ["Jongno", "Gangnam-daero"]},
    ],
    "AU": [
        {"city": "Sydney", "state": "NSW", "postal_code": "2000", "streets": ["George Street", "Pitt Street"]},
    ],
    "CA": [
        {"city": "Toronto", "state": "ON", "postal_code": "M5V 2T6", "streets": ["King Street West", "Queen Street West"]},
    ],
    "DE": [
        {"city": "Berlin", "state": "BE", "postal_code": "10115", "streets": ["Unter den Linden", "Friedrichstrasse"]},
    ],
    "NL": [
        {"city": "Amsterdam", "state": "NH", "postal_code": "1012 JS", "streets": ["Damrak", "Kalverstraat"]},
    ],
    "PL": [
        {"city": "Warsaw", "state": "MZ", "postal_code": "00-001", "streets": ["Nowy Swiat", "Marszalkowska"]},
    ],
    "AR": [
        {"city": "Buenos Aires", "state": "C", "postal_code": "C1002", "streets": ["Avenida 9 de Julio", "Calle Florida"]},
    ],
    "SA": [
        {"city": "Riyadh", "state": "01", "postal_code": "12211", "streets": ["King Fahd Road", "Olaya Street"]},
    ],
    "AE": [
        {"city": "Dubai", "state": "DU", "postal_code": "00000", "streets": ["Sheikh Zayed Road", "Al Wasl Road"]},
    ],
    "ZA": [
        {"city": "Cape Town", "state": "WC", "postal_code": "8001", "streets": ["Long Street", "Adderley Street"]},
    ],
}


def _us_state_override() -> str:
    """`GSS_US_BILLING_STATE=OR` pins the state instead of drawing one."""
    return (os.environ.get("GSS_US_BILLING_STATE") or "").strip().upper()


def _us_address() -> BillingAddress:
    wanted = _us_state_override()
    state = wanted if wanted in _US_TAX_FREE else secrets.choice(list(_US_TAX_FREE))
    place = secrets.choice(_US_TAX_FREE[state])
    street = secrets.choice(place["streets"])
    number = secrets.randbelow(8900) + 100
    unit = f" Apt {secrets.randbelow(40) + 1}" if secrets.randbelow(100) < 25 else ""
    return {
        "name": f"{secrets.choice(_FIRST)} {secrets.choice(_LAST)}",
        "line1": f"{number} {street}{unit}",
        "city": place["city"],
        "state": state,
        "postal_code": secrets.choice(place["zips"]),
        "country": "US",
    }


def address_for(country: str) -> BillingAddress:
    code = normalize_country(country) or "US"
    if code == "US" or code not in _PLACES:
        return _us_address()
    places = _PLACES[code]
    place = secrets.choice(places)
    street = secrets.choice(place["streets"])
    number = secrets.randbelow(180) + 12
    return {
        "name": f"{secrets.choice(_FIRST)} {secrets.choice(_LAST)}",
        "line1": f"{number} {street}",
        "city": place["city"],
        "state": place["state"],
        "postal_code": place["postal_code"],
        "country": code,
    }


def stripe_billing_details(address: Mapping[str, str]) -> Dict[str, object]:
    return {
        "name": address.get("name") or "",
        "address": {
            "line1": address.get("line1") or "",
            "city": address.get("city") or "",
            "state": address.get("state") or "",
            "postal_code": address.get("postal_code") or "",
            "country": address.get("country") or "",
        },
    }
