"""Rate schedules and the assessment every tax collection path asks for.

A path keeps collecting as before; it only asks :func:`assess` for the effective rate of one gain or loss.
Accumulation is per KST calendar year and per netting group. With a flat rate and no losses the result is
the same amount as ``gain * rate``.
"""
import json
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import NamedTuple

KST = timezone(timedelta(hours=9))

# (netting group, default years a net loss is carried forward). Sources not listed are never netted.
GROUPS = {
    'stock_sale_gain': ('capital', 5), 'foreign_security_sale_gain': ('capital', 5),
    'fractional_sale_gain': ('capital', 5), 'bond_sale_gain': ('capital', 5),
    'futures_realized_gain': ('futures', 5), 'gambling_winnings': ('gambling', 0),
}
DEFAULT = '*'
# Corrections written before the accumulation existed never entered it (UTC text, like tax_transactions.created_at).
REVERSALS_SINCE = '2026-12-04 00:00:00'


class Assessment(NamedTuple):
    tax: Decimal      # in the currency of the amount given
    percent: Decimal  # effective rate on this amount (tax / gain * 100)
    base: Decimal     # taxable base of the year after this amount (home currency)
    schedule: dict


def _number(value):
    return Decimal(str(value))


def check_brackets(brackets):
    """[{"upto": amount or None, "rate": percent}], ascending, the last one open."""
    if not isinstance(brackets, list) or not 1 <= len(brackets) <= 20:
        raise ValueError('구간은 1~20개여야 합니다.')
    out, floor = [], Decimal(0)
    for index, item in enumerate(brackets):
        try:
            rate = _number(item['rate'])
            upto = None if item.get('upto') in (None, '') else _number(item['upto'])
        except (KeyError, TypeError, ArithmeticError):
            raise ValueError('구간의 상한과 세율을 숫자로 입력해주세요.') from None
        if not rate.is_finite() or not 0 <= rate <= 100:
            raise ValueError('세율은 0~100입니다.')
        if (upto is None) != (index == len(brackets) - 1) or (upto is not None and not floor < upto):
            raise ValueError('상한은 점점 커져야 하고 마지막 구간만 상한이 없어야 합니다.')
        floor = upto
        out.append({'upto': None if upto is None else str(upto), 'rate': str(rate)})
    return out


def tax_on(base, schedule):
    """Excess-progressive tax on a yearly base (a flat rate is one open bracket)."""
    total, floor = Decimal(0), Decimal(0)
    for item in schedule['brackets']:
        top = base if item['upto'] is None else min(base, _number(item['upto']))
        if top > floor:
            total += (top - floor) * _number(item['rate']) / 100
        if item['upto'] is None or base <= _number(item['upto']):
            break
        floor = _number(item['upto'])
    return total


def save_schedule(conn, nationality, source, *, method, actor, rate=None, brackets=None,
                  netting=None, carry_years=None, effective_epoch=None, now=None):
    """Add a schedule version for (nationality, source); source '*' is the country default."""
    now = time.time() if now is None else float(now)
    if method == 'flat':
        brackets = [{'upto': None, 'rate': rate}]
    elif method != 'progressive':
        raise ValueError('방식은 flat 또는 progressive입니다.')
    brackets = check_brackets(brackets)
    if not conn.execute('SELECT 1 FROM country_currencies WHERE nationality=?', (nationality,)).fetchone():
        raise ValueError('등록된 국가를 확인해주세요.')
    group, default_carry = GROUPS.get(source, (None, 0))
    netting = group is not None and (True if netting is None else bool(netting))
    carry_years = (default_carry if carry_years is None else int(carry_years)) if netting else 0
    if not 0 <= carry_years <= 20:
        raise ValueError('이월 연수는 0~20입니다.')
    conn.execute(
        'INSERT INTO tax_rate_versions(nationality,source,method,brackets,netting,carry_years,effective_epoch,'
        'created_by,created_epoch) VALUES (?,?,?,?,?,?,?,?,?)',
        (nationality, source, method, json.dumps(brackets), int(netting), carry_years,
         now if effective_epoch is None else float(effective_epoch), str(actor), now))


def _version(conn, nationality, source, now):
    row = conn.execute(
        'SELECT method,brackets,netting,carry_years,effective_epoch FROM tax_rate_versions '
        'WHERE nationality=? AND source=? AND effective_epoch<=? ORDER BY effective_epoch DESC, version_id DESC LIMIT 1',
        (nationality, source, now)).fetchone()
    if not row:
        return None
    return {'method': row['method'], 'brackets': json.loads(row['brackets']), 'netting': bool(row['netting']),
            'carry_years': int(row['carry_years'])}


def _flat(source, rate):
    group, carry = GROUPS.get(source, (None, 0))
    return {'method': 'flat', 'brackets': [{'upto': None, 'rate': str(rate)}],
            'netting': group is not None, 'carry_years': carry}


def schedule_for(conn, nationality, source, now=None):
    """The schedule in force: source version, source rate rule, country default version, country rate, global rate."""
    now = time.time() if now is None else now
    found = _version(conn, nationality, source, now)
    if found:
        return found
    row = conn.execute('SELECT tax_percent FROM country_tax_rules WHERE nationality=? AND income_source=?',
                       (nationality, source)).fetchone()
    if row:
        return _flat(source, row[0])
    found = _version(conn, nationality, DEFAULT, now)
    if found:
        group, carry = GROUPS.get(source, (None, 0))
        return {**found, 'netting': group is not None, 'carry_years': carry}
    row = conn.execute('SELECT tax_percent FROM country_currencies WHERE nationality=?', (nationality,)).fetchone()
    if not row or row[0] is None:
        row = conn.execute("SELECT value FROM settings WHERE key='tax_percent'").fetchone()
    try:
        rate = _number(row[0] if row else 3)
    except ArithmeticError:
        rate = Decimal(3)
    return _flat(source, rate if rate.is_finite() and 0 <= rate <= 100 else 3)


def _events(conn, user_id, group):
    """{year: (net income, tax withheld, highest taxed base)} of one netting group."""
    years = {}
    for row in conn.execute('SELECT tax_year,amount,tax,base FROM tax_income_events WHERE user_id=? AND tax_group=?',
                            (str(user_id), group)).fetchall():
        net, paid, peak = years.get(int(row['tax_year']), (Decimal(0), Decimal(0), Decimal(0)))
        years[int(row['tax_year'])] = (net + _number(row['amount']), paid + _number(row['tax']),
                                       max(peak, _number(row['base'])))
    return years


def _carried_loss(years, year, carry_years):
    """Losses of earlier years still usable in ``year``, oldest used first."""
    open_losses = []
    for past in sorted(y for y in years if y < year):
        open_losses = [item for item in open_losses if past - item[0] <= carry_years]
        net = years[past][0]
        if net < 0:
            open_losses.append([past, -net])
            continue
        for item in open_losses:
            used = min(item[1], net)
            item[1] -= used
            net -= used
    return sum((item[1] for item in open_losses if year - item[0] <= carry_years), Decimal(0))


def _apply_reversals(conn, user_id, source):
    """Take cancelled income out of the year. A cancellation is a negative ``<source>_reversal:...`` row in
    tax_transactions; a marker row per transaction makes sure each is taken out once."""
    from managers.currency_manager import CurrencyManager
    rows = conn.execute(
        'SELECT transaction_id,gross_amount,tax_amount,currency_code,created_at FROM tax_transactions '
        'WHERE user_id=? AND source LIKE ? AND gross_amount<0 AND created_at>=?',
        (str(user_id), f'{source}_reversal%', REVERSALS_SINCE)).fetchall()
    for row in rows:
        marker = f"reversal#{row['transaction_id']}"
        if conn.execute('SELECT 1 FROM tax_income_events WHERE user_id=? AND source=?', (str(user_id), marker)).fetchone():
            continue
        when = datetime.strptime(str(row['created_at'])[:19], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
        year = when.astimezone(KST).year
        main = conn.execute('SELECT event_id,amount,tax,base FROM tax_income_events WHERE user_id=? AND tax_group=? '
                            'AND tax_year=? AND source=?', (str(user_id), source, year, source)).fetchone()
        if not main:
            continue
        gross, tax = _number(row['gross_amount']), _number(row['tax_amount'])
        home = CurrencyManager.home(conn, user_id)
        if row['currency_code'] and row['currency_code'] != home:
            quote = CurrencyManager.quote(conn, row['currency_code'], home)
            gross, tax = (v * quote.numerator / quote.denominator for v in (gross, tax))
        conn.execute('UPDATE tax_income_events SET amount=?,tax=?,base=? WHERE event_id=?',
                     (str(max(Decimal(0), _number(main['amount']) + gross)), str(max(Decimal(0), _number(main['tax']) + tax)),
                      str(max(Decimal(0), _number(main['base']) + gross)), main['event_id']))
        conn.execute('INSERT INTO tax_income_events(user_id,source,tax_group,tax_year,amount,tax,base,recorded_epoch) '
                     "VALUES (?,?,?,?,'0','0','0',0)", (str(user_id), marker, source, year))


def assess(conn, user_id, source, amount, *, currency=None, now=None, record=True, rate_override=None):
    """Tax of one gain (``amount`` > 0) or loss (< 0) of ``user_id``.

    ``currency``: the amount's currency when it is not the citizen's own. ``rate_override``: a contract-dated
    flat rate that replaces the schedule. ``record=False`` previews without adding to the year."""
    from functions.money import currency_precision
    from managers.currency_manager import CurrencyManager
    now = time.time() if now is None else float(now)
    source = str(source or '').split(':', 1)[0].strip().lower()
    amount = _number(amount)
    user = conn.execute('SELECT nationality FROM users WHERE user_id=?', (str(user_id),)).fetchone()
    nationality = user['nationality'] if user else None
    schedule = schedule_for(conn, nationality, source, now)
    if rate_override is not None:
        schedule = {**schedule, 'method': 'flat', 'brackets': [{'upto': None, 'rate': str(rate_override)}]}
    try:
        home = CurrencyManager.home(conn, user_id)
    except ValueError:
        home = None
    income = str(currency or home or '').upper()
    value = amount
    if home and income != home:
        quote = CurrencyManager.quote(conn, income, home)
        value = amount * quote.numerator / quote.denominator
    group = GROUPS[source][0] if schedule['netting'] and source in GROUPS else source
    if record and group == source:
        _apply_reversals(conn, user_id, source)
    year = datetime.fromtimestamp(now, KST).year
    years = _events(conn, user_id, group)
    net, _paid, peak = years.get(year, (Decimal(0), Decimal(0), Decimal(0)))
    if schedule['netting']:
        after = max(Decimal(0), net + value - _carried_loss(years, year, schedule['carry_years']))
        counted = value
    else:
        counted = max(value, Decimal(0))
        after = max(Decimal(0), net) + counted
    due = Decimal(0)
    if value > 0:
        due = tax_on(max(after, peak), schedule) - tax_on(peak, schedule)
        due = min(max(due, Decimal(0)), value)
    percent = due / value * 100 if value > 0 else Decimal(0)
    places = currency_precision(conn, income) if income else 0
    tax = (max(amount, Decimal(0)) * percent / 100).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    if record and counted and user:
        recorded = due.quantize(Decimal('0.000001'), rounding=ROUND_HALF_UP)
        # One running row per (user, group, year, source): interest is paid far too often to keep every event.
        row = conn.execute('SELECT event_id,amount,tax FROM tax_income_events WHERE user_id=? AND tax_group=? '
                           'AND tax_year=? AND source=?', (str(user_id), group, year, source)).fetchone()
        if row:
            conn.execute('UPDATE tax_income_events SET amount=?,tax=?,base=?,recorded_epoch=? WHERE event_id=?',
                         (str(_number(row['amount']) + counted), str(_number(row['tax']) + recorded),
                          str(max(after, peak)), now, row['event_id']))
        else:
            conn.execute('INSERT INTO tax_income_events(user_id,source,tax_group,tax_year,amount,tax,base,recorded_epoch) '
                         'VALUES (?,?,?,?,?,?,?,?)', (str(user_id), source, group, year, str(counted), str(recorded),
                                                      str(max(after, peak)), now))
    return Assessment(tax, percent, after, schedule)


def year_to_date(conn, user_id, source, now=None):
    """(net income, tax withheld) accumulated this year in the source's netting group."""
    now = time.time() if now is None else now
    group = GROUPS.get(source, (source, 0))[0]
    net, paid, _peak = _events(conn, user_id, group).get(datetime.fromtimestamp(now, KST).year,
                                                         (Decimal(0), Decimal(0), Decimal(0)))
    return net, paid


def settle_past_years(conn, now=None):
    """연말정산: give back tax withheld on gains that later losses of the same year took away. Once per year and group."""
    from functions.money import round_currency
    from managers.currency_manager import CurrencyManager, SCALE
    now = time.time() if now is None else float(now)
    this_year = datetime.fromtimestamp(now, KST).year
    pending = conn.execute(
        'SELECT DISTINCT e.user_id,e.tax_group,e.tax_year FROM tax_income_events e WHERE e.tax_year<? AND NOT EXISTS '
        '(SELECT 1 FROM tax_year_settlements s WHERE s.user_id=e.user_id AND s.tax_group=e.tax_group '
        'AND s.tax_year=e.tax_year)', (this_year,)).fetchall()
    notices = []
    for item in pending:
        user_id, group, year = item['user_id'], item['tax_group'], int(item['tax_year'])
        years = _events(conn, user_id, group)
        _net, paid, peak = years[year]
        source = conn.execute('SELECT source FROM tax_income_events WHERE user_id=? AND tax_group=? AND tax_year=? '
                              'ORDER BY recorded_epoch DESC LIMIT 1', (user_id, group, year)).fetchone()[0]
        user = conn.execute('SELECT nationality FROM users WHERE user_id=?', (user_id,)).fetchone()
        refund = Decimal(0)
        if user and paid > 0:
            year_end = datetime(year + 1, 1, 1, tzinfo=KST).timestamp() - 1
            schedule = schedule_for(conn, user['nationality'], source, year_end)
            if schedule['netting']:
                final = max(Decimal(0), years[year][0] - _carried_loss(years, year, schedule['carry_years']))
                home = CurrencyManager.home(conn, user_id)
                refund = round_currency(conn, min(paid, max(Decimal(0), tax_on(peak, schedule) - tax_on(final, schedule))), home)
                refund = _number(refund)
        if refund > 0:
            units = int(refund * SCALE)
            treasury = CurrencyManager.user_treasury_id(conn, user_id)
            CurrencyManager.change(conn, treasury, home, -units, allow_deficit=True)
            CurrencyManager.change(conn, user_id, home, units)
            conn.execute('INSERT INTO tax_transactions(user_id,source,gross_amount,tax_amount,net_amount,currency_code) '
                         'VALUES (?,?,?,?,?,?)', (user_id, 'year_end_refund', 0, -refund, refund, home))
            notices.append({'user_id': user_id, 'year': year, 'refund': refund, 'currency': home})
        conn.execute('INSERT INTO tax_year_settlements(user_id,tax_group,tax_year,refund,settled_epoch) VALUES (?,?,?,?,?)',
                     (user_id, group, year, str(refund), now))
    return notices
