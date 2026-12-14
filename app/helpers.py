"""Shared helpers for AttenDANCE - balance calculation, ledger building, serialization."""

from datetime import date, timedelta

from sqlalchemy import func
from app import db
from app.funds import COMPANY, FUNDS, empty_fund_totals, empty_totals, is_fund
from app.models import Transaction


def build_aging(txns: list, as_of: date | None = None) -> dict:
    """Accounts-receivable aging for one entity from its transactions.

    Applies linked payments to their chosen charges and unlinked payments FIFO,
    then buckets each charge's unpaid remainder by how old that charge is:
      current (0-30d), d31_60, d61_90, d90_plus.

    Expects txns for a single student/family. Order-independent (sorts here).
    Returns {'current','d31_60','d61_90','d90_plus','total'} as floats (rounded).
    """
    as_of = as_of or date.today()
    charges = charge_remainders(txns)

    buckets = {'current': 0.0, 'd31_60': 0.0, 'd61_90': 0.0, 'd90_plus': 0.0}
    for c in charges:
        rem = c['remaining']
        if rem <= 0:
            continue
        age = (as_of - c['date']).days
        if age <= 30:
            buckets['current'] += rem
        elif age <= 60:
            buckets['d31_60'] += rem
        elif age <= 90:
            buckets['d61_90'] += rem
        else:
            buckets['d90_plus'] += rem

    for k in buckets:
        buckets[k] = round(buckets[k], 2)
    buckets['total'] = round(sum(buckets.values()), 2)
    return buckets


def charge_remainders(txns: list, exclude_payment_id: int | None = None) -> list[dict]:
    """What is still owed on each charge, oldest first.

    Each payment first pays the charges its allocations name, by the amount
    on each allocation. Whatever part of a payment is not allocated (an
    unlinked payment, or the change left over from a linked one) pays the
    oldest open charges in the payment's own fund (FIFO, the standard AR
    method), so the funds never cross.

    `exclude_payment_id` leaves one payment out, so the edit form can show
    what a charge would owe without the payment being edited.

    Each dict: id, date, amount, remaining, linked_paid (paid through
    allocations), link_room, category, description, fund. `remaining` can go
    negative only if bad data over-allocates a charge; callers clamp for
    display. `link_room` is how much more can be linked to the charge:
    links take priority over oldest-first money, so it ignores FIFO.
    """
    ordered = sorted(txns, key=lambda t: (t.transaction_date, t.created_at or t.transaction_date))
    charges = [{'id': getattr(t, 'id', None), 'date': t.transaction_date,
                'amount': float(t.amount), 'remaining': float(t.amount), 'linked_paid': 0.0,
                'category': getattr(t, 'category', None),
                'description': getattr(t, 'description', None),
                'fund': getattr(t, 'fund', None)} for t in ordered if t.type == 'charge']
    by_id = {c['id']: c for c in charges if c['id'] is not None}
    unlinked = {}
    for t in ordered:
        if t.type != 'payment':
            continue
        if exclude_payment_id is not None and getattr(t, 'id', None) == exclude_payment_id:
            continue
        leftover = float(t.amount)
        for a in getattr(t, 'allocations', None) or []:
            target = by_id.get(a.charge_id)
            if target is None:
                continue
            amt = float(a.amount)
            target['remaining'] = round(target['remaining'] - amt, 2)
            target['linked_paid'] = round(target['linked_paid'] + amt, 2)
            leftover -= amt
        if leftover > 0.004:
            fund = getattr(t, 'fund', None)
            unlinked[fund] = round(unlinked.get(fund, 0.0) + leftover, 2)
    for c in charges:
        fund = c['fund']
        if unlinked.get(fund, 0) <= 0:
            continue
        paid = min(max(c['remaining'], 0), unlinked[fund])
        c['remaining'] = round(c['remaining'] - paid, 2)
        unlinked[fund] = round(unlinked[fund] - paid, 2)
    for c in charges:
        c['link_room'] = round(c['amount'] - c['linked_paid'], 2)
    return charges


def calc_balance(student_id: int) -> dict:
    """Charges, payments and balance for one student, per fund, via SQL aggregation.

    Returns {'studio': {total_charges, total_payments, balance},
             'company': {...}} (all float). Both funds are always present.

    There is never a combined number: a studio credit must not hide a Company
    debt, and Company money is owed to the Foundation, not the studio (CONTEXT:
    hard wall). Callers that need one fund index it explicitly.
    """
    rows = (
        db.session.query(
            Transaction.fund,
            Transaction.type,
            func.sum(Transaction.amount),
        )
        .filter_by(student_id=student_id)
        .group_by(Transaction.fund, Transaction.type)
        .all()
    )
    result = empty_fund_totals()
    for fund, txn_type, total in rows:
        bucket = result.setdefault(fund, empty_totals())
        if txn_type == 'charge':
            bucket['total_charges'] = float(total)
        else:
            bucket['total_payments'] = float(total)
    for bucket in result.values():
        bucket['balance'] = bucket['total_charges'] - bucket['total_payments']
    return result


def calc_balance_bulk(student_ids: list[int]) -> dict[int, dict]:
    """Per-fund balances for many students in one query.

    Returns {student_id: {'studio': {total_charges, total_payments, balance},
                          'company': {...}}}. Every requested id is present with
    both funds, even with no rows at all.
    """
    if not student_ids:
        return {}
    rows = (
        db.session.query(
            Transaction.student_id,
            Transaction.fund,
            Transaction.type,
            func.sum(Transaction.amount),
        )
        .filter(Transaction.student_id.in_(student_ids))
        .group_by(Transaction.student_id, Transaction.fund, Transaction.type)
        .all()
    )
    result: dict[int, dict] = {sid: empty_fund_totals() for sid in student_ids}
    for sid, fund, txn_type, total in rows:
        bucket = result.setdefault(sid, empty_fund_totals()).setdefault(fund, empty_totals())
        if txn_type == 'charge':
            bucket['total_charges'] = float(total)
        else:
            bucket['total_payments'] = float(total)
    for funds in result.values():
        for bucket in funds.values():
            bucket['balance'] = bucket['total_charges'] - bucket['total_payments']
    return result


def has_company_activity_bulk(student_ids: list[int]) -> set[int]:
    """Which of these students have any Company money history: at least one
    fund=company transaction, or an active CompanyMembership.

    Used to hide the Company balance for studio-only families (CONTEXT: about
    90% of families never touch the Company fund, and a second zero balance on
    every card is noise). Two small queries, no per-student round trips.
    """
    if not student_ids:
        return set()
    from app.models import CompanyMembership
    with_rows = {
        sid for (sid,) in db.session.query(Transaction.student_id)
        .filter(Transaction.student_id.in_(student_ids), Transaction.fund == COMPANY)
        .distinct().all()
    }
    members = {
        sid for (sid,) in db.session.query(CompanyMembership.student_id)
        .filter(CompanyMembership.student_id.in_(student_ids),
                CompanyMembership.is_active.is_(True))
        .distinct().all()
    }
    return with_rows | members


def has_company_activity(student_id: int) -> bool:
    """Single-student wrapper around has_company_activity_bulk."""
    return student_id in has_company_activity_bulk([student_id])


def build_ledger(txns: list) -> dict:
    """Build a per-fund running-balance ledger from a list of Transaction objects.

    Expects txns already sorted by (transaction_date, created_at).
    Returns {
        'ledger': [ {**transaction_to_dict(t), 'running_balance': '<2dp>'} ],
        'funds': {fund: {'total_charges', 'total_payments', 'balance'}},  # 2dp strings
        'by_category': {category: {'charges', 'payments', 'balance', 'fund'}},
    }

    Each row's running_balance is the balance of THAT row's fund after the
    row is applied; a Company payment never moves the studio line and vice
    versa (CONTEXT: hard wall). There is no combined total: the two funds are
    owed to different accounts. by_category reports the fund the rows were
    actually posted in, which for the system categories (late fee, transfer)
    can be either.
    """
    running = {fund: 0.0 for fund in FUNDS}
    totals = {fund: {'charges': 0.0, 'payments': 0.0} for fund in FUNDS}
    ledger = []
    cat_totals: dict[str, dict] = {}
    # Per-charge payoff, so every charge row can say Paid / $X left. Worked
    # out per dancer: a family ledger passes every sibling's rows, and one
    # child's unlinked payment must not mark a sibling's charge paid.
    by_student: dict = {}
    for t in txns:
        by_student.setdefault(t.student_id, []).append(t)
    remainders = {c['id']: c for rows in by_student.values() for c in charge_remainders(rows)}

    for t in txns:
        amt = float(t.amount)
        is_charge = t.type == 'charge'
        fund = t.fund if is_fund(t.fund) else FUNDS[0]
        if is_charge:
            running[fund] += amt
            totals[fund]['charges'] += amt
        else:
            running[fund] -= amt
            totals[fund]['payments'] += amt

        # Per-category tracking; a category is filed under the fund its rows
        # carry (the map decides that on write, so the two agree). A linked
        # payment counts toward the categories of the charges it paid, so a
        # tuition-coded payment that also paid registration clears
        # registration; only its unlinked rest counts under its own category.
        parts = [(t.category, amt)]
        if not is_charge and t.allocations:
            parts = [(a.charge.category, float(a.amount)) for a in t.allocations if a.charge]
            rest = round(amt - sum(p for _, p in parts), 2)
            if rest > 0:
                parts.append((t.category, rest))
        for cat, part in parts:
            if cat not in cat_totals:
                cat_totals[cat] = {'charges': 0.0, 'payments': 0.0, 'fund': fund}
            cat_totals[cat]['charges' if is_charge else 'payments'] += part

        row = {**transaction_to_dict(t), 'running_balance': f'{running[fund]:.2f}'}
        if is_charge and t.id in remainders:
            row['remaining'] = f"{max(remainders[t.id]['remaining'], 0):.2f}"
        ledger.append(row)

    by_category = {}
    for cat in sorted(cat_totals):
        c = cat_totals[cat]['charges']
        p = cat_totals[cat]['payments']
        by_category[cat] = {
            'charges': f'{c:.2f}',
            'payments': f'{p:.2f}',
            'balance': f'{c - p:.2f}',
            'fund': cat_totals[cat]['fund'],
        }

    return {
        'ledger': ledger,
        'funds': {fund: {
            'total_charges': f"{totals[fund]['charges']:.2f}",
            'total_payments': f"{totals[fund]['payments']:.2f}",
            'balance': f"{totals[fund]['charges'] - totals[fund]['payments']:.2f}",
        } for fund in FUNDS},
        'by_category': by_category,
    }


def family_reminder_groups(students: list, balances: dict) -> list[dict]:
    """Group dancers into the households a balance reminder is about.

    A parent pays for the household, so what matters is what the household owes,
    not what one child's ledger says. A credit on one sibling and a charge on
    another (a lump payment recorded against one child) must cancel before
    anyone is told they owe money. Dancers with a family are grouped by it and
    their balances summed PER FUND; funds never net against each other, so a
    studio credit still cannot hide a Company debt. A dancer with no family
    stands alone.

    `students` are the active dancers to consider and `balances` is the
    calc_balance_bulk result covering them. Returns one dict per household:
        {'name': str, 'family': Family|None, 'students': [Student, ...],
         'funds': {fund: {'balance': float}}}
    where `funds` has the same shape callers already pass to _owing_lines and
    _owes_any_fund. Groups come back in the order their first dancer appears.
    """
    groups: dict = {}
    for s in students:
        key = ('f', s.family_id) if s.family_id else ('s', s.id)
        g = groups.get(key)
        if g is None:
            g = groups[key] = {
                'name': None, 'family': s.family if s.family_id else None,
                'students': [], 'funds': {fund: {'balance': 0.0} for fund in FUNDS},
            }
        g['students'].append(s)
        for fund in FUNDS:
            g['funds'][fund]['balance'] += balances[s.id][fund]['balance']
    for g in groups.values():
        for fund in FUNDS:
            g['funds'][fund]['balance'] = round(g['funds'][fund]['balance'], 2)
        fam = g['family']
        g['name'] = (fam.name if fam and fam.name else g['students'][0].full_name)
    return list(groups.values())


def allocate_family_payment(student_ids: list[int], amount: float, fund: str) -> list[tuple[int, float]]:
    """Split a lump family payment across children by outstanding balance,
    within ONE fund.

    `fund` is required: a Company payment settles Company balances only, a
    studio payment settles studio balances only, and any leftover credit stays
    in the same fund (CONTEXT: no cross-fund netting, ever). Children with the
    largest balance in that fund are paid down first; each is capped at its own
    balance. Any leftover (an overpayment) is appended to the first student as a
    credit so the full amount is always accounted for.

    Returns a list of (student_id, amount) tuples, amounts rounded to cents.
    Raises ValueError for an unknown fund so a typo can't silently pick one.
    """
    if not is_fund(fund):
        raise ValueError(f'fund must be one of {FUNDS}, got {fund!r}')
    if not student_ids or amount <= 0:
        return []

    balances = calc_balance_bulk(student_ids)
    # Order by this fund's balance descending; only those who actually owe in it
    owing = sorted(
        ((sid, balances[sid][fund]['balance']) for sid in student_ids
         if balances[sid][fund]['balance'] > 0),
        key=lambda x: x[1], reverse=True,
    )

    remaining = round(amount, 2)
    allocations: list[tuple[int, float]] = []
    for sid, bal in owing:
        if remaining <= 0:
            break
        portion = round(min(bal, remaining), 2)
        if portion <= 0:
            continue
        allocations.append((sid, portion))
        remaining = round(remaining - portion, 2)

    # Leftover overpayment (or nobody owed) -> credit the first student, same fund
    if remaining > 0:
        target = allocations[0][0] if allocations else student_ids[0]
        # Merge into existing allocation if present
        for i, (sid, amt) in enumerate(allocations):
            if sid == target:
                allocations[i] = (sid, round(amt + remaining, 2))
                break
        else:
            allocations.append((target, remaining))

    return allocations


# --- Serializers ---

def copy_me_setting_key(user_id: int) -> str:
    """Setting key holding one staff login's last "Send a copy to me" choice."""
    return f'messages_copy_me_user_{user_id}'


def _dedupe_emails(candidates):
    """Trim, drop blanks, and de-dupe case-insensitively while keeping order.
    Two parents who typed the same address in different cases must not each get
    their own copy of the bill."""
    out, seen = [], set()
    for raw in candidates:
        addr = (raw or '').strip()
        if not addr or '@' not in addr:
            continue
        key = addr.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(addr)
    return out


def student_emails(student):
    """Every address that should get mail about this dancer.

    The studio asked for this (Aug 2026): a bill or reminder that reached only
    one parent meant the other never saw it. Sources, in order: the dancer's two
    parent addresses, then the household's two. A family that registered through
    the public form already has the second guardian on file, so most households
    get both parents without anyone typing anything.

    The dancer's OWN address is a fallback only - it is used when no parent
    address exists at all, never alongside one, so billing mail doesn't start
    going to the child."""
    fam = student.family
    emails = _dedupe_emails([
        student.parent_email,
        getattr(student, 'parent_email_2', None),
        fam.primary_email if fam else None,
        fam.secondary_email if fam else None,
    ])
    return emails or _dedupe_emails([student.email])


def family_emails(family):
    """Every address for a household: its own two, plus every parent address on
    its active dancers (pilot-era dancers carry the only address there is)."""
    candidates = [family.primary_email, family.secondary_email]
    for st in family.students.filter_by(is_active=True).all():
        candidates.append(st.parent_email)
        candidates.append(getattr(st, 'parent_email_2', None))
    return _dedupe_emails(candidates)


def student_to_dict(student, has_tag=None) -> dict:
    """`has_tag` lets a list endpoint pass a precomputed answer instead of one
    query per dancer."""
    if has_tag is None:
        has_tag = student.has_active_tag()
    return {
        'id': student.id,
        'first_name': student.first_name,
        'last_name': student.last_name,
        'full_name': student.full_name,
        'email': student.email,
        'phone': student.phone,
        'date_of_birth': student.date_of_birth.isoformat() if student.date_of_birth else None,
        'age': student.age,
        'emergency_contact_name': student.emergency_contact_name,
        'emergency_contact_phone': student.emergency_contact_phone,
        'parent_email': student.parent_email,
        'parent_email_2': student.parent_email_2,
        'parent_phone': student.parent_phone,
        'school': student.school,
        'grade': student.grade,
        'allergies': student.allergies,
        'special_needs': student.special_needs,
        'height': student.height,
        'weight': student.weight,
        'shoe_size': student.shoe_size,
        'shirt_size': student.shirt_size,
        'pants_size': student.pants_size,
        'leotard_size': student.leotard_size,
        'dress_size': student.dress_size,
        'waist': student.waist,
        'girth': student.girth,
        'inseam': student.inseam,
        'neck': student.neck,
        'tight_size': student.tight_size,
        'bust': student.bust,
        'hips': student.hips,
        'sleeve': student.sleeve,
        'chest': student.chest,
        'size_notes': student.size_notes,
        'family_id': student.family_id,
        'family_name': student.family.name if student.family else None,
        'has_tag': has_tag,
        'rfid_uid': student.rfid_uid,  # legacy badge, read-only history
        'rfid_assigned_at': _utc_iso(student.rfid_assigned_at),  # UTC metadata -> 'Z' for correct local display
        'is_active': student.is_active,
        'enrollment_date': student.enrollment_date.isoformat(),
        'notes': student.notes,
        'medical_notes': student.medical_notes,
        'created_at': _utc_iso(student.created_at),
        'updated_at': _utc_iso(student.updated_at),
    }


def active_season():
    """The single active Season, or None (only possible before the seasons
    bootstrap migration has run)."""
    from app.models import Season
    return Season.query.filter_by(status='active').first()


# The Take Attendance card: one column per week. A physical attendance card
# shows the whole season, and the studio asked for the same - the trailing
# window that predated seasons read as "attendance stops on the 7th" to the
# owner, because columns are labelled by a date and the last one was this week.
TRAILING_WEEKS = 8      # the pre-season behaviour: 7 prior weeks + the current one
MAX_CARD_WEEKS = 60     # a Sep-Jun dance year is ~41; past this the dates are a typo


ATTENDANCE_STATE_RANK = {'absent': 0, 'excused': 1, 'tardy': 2, 'present': 3}


def attendance_state(rows) -> str:
    """The card state ('none', 'absent', 'excused', 'tardy' or 'present') for the
    attendance rows in one box. A box holding several rows (legacy dupes) shows
    the strongest, the same order the card renders: present beats tardy beats
    excused beats absent."""
    best = None
    for row in rows:
        if row.is_present:
            st = 'tardy' if row.is_tardy else 'present'
        else:
            st = 'excused' if row.is_excused else 'absent'
        if best is None or ATTENDANCE_STATE_RANK[st] > ATTENDANCE_STATE_RANK[best]:
            best = st
    return best or 'none'


def attendance_card_weeks(season, today=None):
    """Which weeks the attendance card shows, as Monday dates in order.

    Returns {'weeks', 'earliest', 'latest', 'current_monday', 'mode', 'capped'}.

    mode='season': the span of the season's start_date..end_date, Monday-aligned,
    always widened to include the current week - a season is activated by hand
    and lags reality by days, and the week a class is meeting must be markable
    no matter what the dates say.

    mode='trailing': the pre-season window, byte-identical to the old page.
    Used when the season has no dates yet (production's seeded season), when
    they're inverted, or when the span exceeds MAX_CARD_WEEKS. The cap falls back
    rather than truncating: truncation would have to choose which end to drop,
    and could still drop the current week. `capped` tells the template to say so."""
    today = today or date.today()
    current_monday = today - timedelta(days=today.weekday())

    def trailing(capped=False):
        weeks = [current_monday - timedelta(weeks=i)
                 for i in range(TRAILING_WEEKS - 1, -1, -1)]
        return {'weeks': weeks, 'earliest': weeks[0],
                'latest': weeks[-1] + timedelta(days=6),
                'current_monday': current_monday, 'mode': 'trailing', 'capped': capped}

    start = getattr(season, 'start_date', None) if season else None
    end = getattr(season, 'end_date', None) if season else None
    if not start or not end or start > end:
        return trailing()

    first = min(start - timedelta(days=start.weekday()), current_monday)
    last = max(end - timedelta(days=end.weekday()), current_monday)
    count = (last - first).days // 7 + 1
    if count > MAX_CARD_WEEKS:
        return trailing(capped=True)

    weeks = [first + timedelta(weeks=i) for i in range(count)]
    return {'weeks': weeks, 'earliest': weeks[0],
            'latest': weeks[-1] + timedelta(days=6),
            'current_monday': current_monday, 'mode': 'season', 'capped': False}


def live_class_query():
    """DanceClass query restricted to the classes that are actually running:
    is_active AND in the active season.

    Every operational view (dashboards, check-in, dropdowns, public
    registration default) must use this instead of filter_by(is_active=True).
    A draft (future) season is a staging area — its classes are created
    is_active=True so they go live at activation, but they must not surface
    anywhere parents or teachers operate until then. season_id NULL rows
    predate the seasons feature and count as the active season."""
    from sqlalchemy import or_
    from app.models import DanceClass
    q = DanceClass.query.filter(DanceClass.is_active.is_(True))
    season = active_season()
    if season:
        return q.filter(or_(DanceClass.season_id.is_(None),
                            DanceClass.season_id == season.id))
    # No active season (pre-migration edge): only legacy NULL-season rows are
    # live — never leak draft/archived-season classes.
    return q.filter(DanceClass.season_id.is_(None))


def class_to_dict(dance_class) -> dict:
    return {
        'season_id': dance_class.season_id,
        'season_name': dance_class.season.name if dance_class.season else None,
        'id': dance_class.id,
        'name': dance_class.name,
        'description': dance_class.description,
        'location_id': dance_class.location_id,
        'location_name': dance_class.location.name if dance_class.location else None,
        'day_of_week': dance_class.day_of_week,
        'day_name': dance_class.day_name,
        'start_time': dance_class.start_time.strftime('%H:%M'),
        'end_time': dance_class.end_time.strftime('%H:%M'),
        'instructor_id': dance_class.instructor_id,
        'instructor_name': dance_class.instructor.full_name if dance_class.instructor else None,
        'max_students': dance_class.max_students,
        'enrolled_count': dance_class.enrolled_students_count,
        'level': dance_class.level,
        'age_group': dance_class.age_group,
        'is_active': dance_class.is_active,
        'created_at': _utc_iso(dance_class.created_at),
        'updated_at': _utc_iso(dance_class.updated_at),
    }


def _clean_str(value, maxlen=50_000):
    """Coerce a JSON value to a trimmed string; None/non-scalar -> ''. `maxlen`
    defaults to a generous 50 KB backstop against multi-MB storage abuse (SQLite
    ignores VARCHAR(n) limits); no legitimate field approaches it."""
    if value is None or isinstance(value, (list, dict)):
        return ''
    s = str(value).strip()
    return s[:maxlen] if maxlen else s


def _utc_iso(dt):
    """ISO-8601 for a naive UTC datetime, marked with 'Z' so the browser's
    new Date() converts it to local time instead of misreading it as local
    (which shifts a displayed time by the whole UTC offset)."""
    return (dt.isoformat() + 'Z') if dt else None


def _local_iso(dt):
    """ISO-8601 for a naive *studio-local* datetime (no 'Z'). Attendance
    check-in times are stored in the studio's timezone (the server runs there),
    so they must NOT be tagged 'Z' — that would make the browser treat the local
    wall-clock as UTC and shift it by the whole offset. Without an offset,
    new Date() parses it in the viewer's zone and shows the stored wall-clock
    time as-is (7:05 PM stays 7:05 PM)."""
    return dt.isoformat() if dt else None


def attendance_to_dict(attendance) -> dict:
    return {
        'id': attendance.id,
        'student_id': attendance.student_id,
        'student_name': attendance.student.full_name if attendance.student else None,
        'class_id': attendance.class_id,
        'class_name': attendance.dance_class.name if attendance.dance_class else None,
        # Attendance times are studio-local (see check-in handlers) — emit them
        # without a 'Z' so the log page renders the real wall-clock, not a shift.
        'check_in_time': _local_iso(attendance.check_in_time),
        'check_out_time': _local_iso(attendance.check_out_time),
        'check_in_method': attendance.check_in_method,
        'notes': attendance.notes,
        'is_present': attendance.is_present,
        'is_tardy': bool(attendance.is_tardy),
        'is_excused': bool(attendance.is_excused),
        'attendance_date': attendance.attendance_date.isoformat(),
        'duration': str(attendance.duration) if attendance.duration else None,
    }


def transaction_to_dict(t) -> dict:
    return {
        'id': t.id,
        'student_id': t.student_id,
        'student_name': t.student.full_name if t.student else None,
        'type': t.type,
        'amount': str(t.amount),
        'category': t.category,
        'fund': t.fund,
        'payment_method': t.payment_method if t.payment_method != 'n/a' else None,
        # Which charges a payment was split across. Empty for charges and for
        # payments that just pay the oldest charges first.
        'allocations': [{
            'charge_id': a.charge_id,
            'amount': f'{float(a.amount):.2f}',
            'charge_description': (a.charge.description or a.charge.category) if a.charge else None,
            'charge_date': a.charge.transaction_date.isoformat() if a.charge else None,
        } for a in t.allocations] if t.type == 'payment' else [],
        'description': t.description,
        'transaction_date': t.transaction_date.isoformat(),
        'created_by': t.creator.full_name if t.creator else None,
        'created_at': _utc_iso(t.created_at),
    }


def recurring_to_dict(rc) -> dict:
    return {
        'id': rc.id,
        'class_id': rc.class_id,
        'class_name': rc.dance_class.name if rc.dance_class else None,
        'amount': str(rc.amount),
        'category': rc.category,
        'description': rc.description,
        'day_of_month': rc.day_of_month,
        'is_active': rc.is_active,
        'created_at': _utc_iso(rc.created_at),
    }


# Student fields that accept simple string-or-None values
STUDENT_STRING_FIELDS = [
    'first_name', 'last_name', 'email', 'phone',
    'emergency_contact_name', 'emergency_contact_phone', 'parent_email', 'parent_email_2', 'parent_phone',
    'school', 'grade', 'allergies', 'special_needs',
    'height', 'weight', 'shoe_size', 'shirt_size', 'pants_size',
    'leotard_size', 'dress_size', 'waist', 'girth', 'inseam',
    'neck', 'tight_size', 'bust', 'hips', 'sleeve', 'chest',
    'size_notes', 'notes', 'medical_notes',
]


def apply_student_fields(student, data: dict) -> None:
    """Apply data dict fields to a Student instance. Coerces to trimmed strings;
    optional fields empty -> None, but the NOT NULL name fields are only updated to
    a non-empty value (never blanked), and a bad date_of_birth is ignored."""
    from datetime import datetime

    required = {'first_name', 'last_name'}  # NOT NULL columns
    for field in STUDENT_STRING_FIELDS:
        if field in data:
            val = _clean_str(data[field])
            if field in required:
                if val:
                    setattr(student, field, val)
            else:
                setattr(student, field, val or None)

    if 'date_of_birth' in data:
        dob = data['date_of_birth']
        try:
            student.date_of_birth = datetime.strptime(dob, '%Y-%m-%d').date() if dob else None
        except (TypeError, ValueError):
            pass  # keep the existing DOB on a malformed value

    if 'family_id' in data:
        from app.models import Family
        raw = data['family_id']
        if not raw:
            student.family_id = None  # explicit un-assign
        else:
            try:
                fid = int(raw)
            except (TypeError, ValueError):
                fid = None
            # Only re-assign to a family that actually exists — never 500 on a bad
            # value or orphan the student to a nonexistent family id.
            if fid and Family.query.get(fid):
                student.family_id = fid

    if 'is_active' in data:
        student.is_active = bool(data['is_active'])
