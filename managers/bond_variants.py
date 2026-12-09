"""Short-term and discount debt that rides on the corporate-bond engine (CP, ST, CD, issued note, zero-coupon).

These instruments are rows of ``investment`` with ``product_type='corporate_bond'`` and ``bond_feature='plain'``.
``bond_variant`` tells them apart. It is a new, unconstrained column on purpose: the PostgreSQL schema sync only adds
columns and never rewrites an existing CHECK, so widening ``bond_feature``'s CHECK would not reach a running
database. Coupons, redemption, pricing and the insolvency waterfall are the plain corporate-bond engine's.

Regulatory limits (maximum maturity, issuance cap as a multiple of equity) live in ``product_rule_policy`` so the
operator can change them from the console instead of redeploying code. ``database/product_db.py`` seeds that table;
``rule`` falls back to the same defaults when a row is missing.
"""
from decimal import Decimal

from database.product_db import PRODUCT_RULE_DEFAULTS

# category -> (bond_variant stored on the row, label)
VARIANTS = {
    "cp": ("cp", "기업어음 (CP)"),
    "st": ("st", "전자단기사채 (ST)"),
    "cd": ("cd", "양도성예금증서 (CD)"),
    "issuednote": ("issued_note", "발행어음"),
    "zerocoupon": ("zero_coupon", "할인채 (제로쿠폰)"),
}

DEFAULT_RULES = {key: value for key, value, _description in PRODUCT_RULE_DEFAULTS}

SHORT_TERM = ("cp", "st", "cd", "issuednote", "abcp")


def variant_of(category):
    """The ``bond_variant`` value a category stores, or None for the original variants."""
    entry = VARIANTS.get(category)
    return entry[0] if entry else None


def category_of(feature, variant, original):
    """Admin category of a corporate-bond row.

    ``original`` is the old ``{category: bond_feature}`` map; rows without a variant keep resolving through it.
    """
    variant = str(variant or "").strip()
    if variant:
        for category, (value, _label) in VARIANTS.items():
            if value == variant:
                return category
    feature = feature or "plain"
    return next((k for k, v in original.items() if v == feature and k not in VARIANTS), "corporatebond")


def rule(conn, key):
    """Operator-set value of a rule, falling back to its seeded default."""
    row = conn.execute("SELECT value FROM product_rule_policy WHERE key=?", (key,)).fetchone()
    return DEFAULT_RULES[key] if row is None else row[0]


def validate(conn, category, merged):
    """Raise ValueError when ``merged`` breaks the rules of a short-term or discount variant."""
    maturity = int(float(merged.get("maturity_days") or 0))
    if category in SHORT_TERM:
        limit = int(rule(conn, f"{category}.max_maturity_days"))
        if maturity > limit:
            raise ValueError(f"{_label(category)}은(는) 만기 {limit}일 이하 단기물입니다.")
    if category == "cd":
        low = int(rule(conn, "cd.min_maturity_days"))
        if maturity < low:
            raise ValueError(f"양도성예금증서는 만기 {low}일 이상으로 발행합니다.")
        from managers.bank_companies import INDUSTRY
        issuer = conn.execute("SELECT industry FROM company WHERE company_code=?",
                              (merged.get("issuer_code"),)).fetchone()
        if not issuer or issuer["industry"] != INDUSTRY:
            raise ValueError("양도성예금증서는 은행 법인(issuer_code)만 발행할 수 있습니다.")
    if category == "zerocoupon":
        if float(merged.get("annual_rate") or 0) != 0:
            raise ValueError("할인채는 이표(annual_rate)가 없습니다. 0으로 두고 액면보다 낮은 가격에 발행하세요.")
        if int(float(merged.get("unit_price") or 0)) > int(float(merged.get("face_value") or 0)):
            raise ValueError("할인채는 액면(face_value) 이하의 가격(unit_price)에 발행합니다.")
    if category == "issuednote":
        _check_issuance_cap(conn, merged)


def _check_issuance_cap(conn, merged):
    multiple = Decimal(str(rule(conn, "issuednote.limit_equity_multiple")))
    if multiple <= 0:
        return
    issuer = merged.get("issuer_code")
    company = conn.execute("SELECT capital FROM company WHERE company_code=?", (issuer,)).fetchone()
    capital = Decimal(str(company["capital"] or 0)) if company else Decimal(0)
    code = merged.get("product_code")
    outstanding = Decimal(0)
    for row in conn.execute(
            "SELECT face_value,total_supply FROM investment WHERE product_type='corporate_bond' "
            "AND bond_variant='issued_note' AND issuer_code=? AND status='active' AND product_code<>?",
            (issuer, code or "")):
        outstanding += Decimal(str(row["face_value"] or 0)) * Decimal(str(row["total_supply"] or 0))
    new = Decimal(str(merged.get("face_value") or 0)) * Decimal(str(merged.get("total_supply") or 0))
    if outstanding + new > capital * multiple:
        raise ValueError(f"발행어음 발행 잔액이 한도(발행사 자본 {capital:,.0f} × {multiple})를 넘습니다.")


def _label(category):
    return "ABCP(자산유동화기업어음)" if category == "abcp" else VARIANTS[category][1]
