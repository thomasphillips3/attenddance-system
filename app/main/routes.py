"""Main web interface routes for AttenDANCE system."""

from datetime import date, timedelta
from functools import wraps

from flask import redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import desc, func

from app import db
from app.funds import FUNDS
from app.helpers import (
    MAX_CARD_WEEKS, active_season, attendance_card_weeks, calc_balance,
    copy_me_setting_key, has_company_activity_bulk, live_class_query,
)
from app.main import bp
from app.models import (
    Attendance,
    ClassEnrollment,
    DanceClass,
    Donation,
    Family,
    Setting,
    Student,
    Transaction,
)


def staff_required(f):
    """Decorator: only admin/teacher can access."""
    @wraps(f)
    @login_required
    def decorated(*args, **kwargs):
        if current_user.is_parent:
            return redirect(url_for('main.parent_dashboard'))
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    """Decorator: only admin can access."""
    @wraps(f)
    @login_required
    def decorated(*args, **kwargs):
        if not current_user.is_admin:
            return redirect(url_for('main.dashboard'))
        return f(*args, **kwargs)
    return decorated


@bp.route('/')
def index():
    if current_user.is_authenticated:
        return redirect(url_for('main.dashboard'))
    return redirect(url_for('auth.login'))


@bp.route('/privacy')
def privacy_policy():
    """Public privacy notice — no login required, per COPPA/state notice rules."""
    return render_template('privacy.html')


@bp.route('/dashboard')
@staff_required
def dashboard():
    today = date.today()
    current_weekday = today.weekday()

    total_students = Student.query.filter_by(is_active=True).count()
    total_classes = live_class_query().count()
    todays_attendance = Attendance.query.filter(
        func.date(Attendance.check_in_time) == today,
        Attendance.is_present.is_(True),
    ).count()
    from app.models import NfcTag, TapEvent
    tagged = db.session.query(NfcTag.student_id).filter(
        NfcTag.status == 'active', NfcTag.student_id.isnot(None))
    students_without_tag = Student.query.filter(
        Student.is_active.is_(True), Student.id.notin_(tagged)).count()

    todays_classes = live_class_query().filter_by(
        day_of_week=current_weekday
    ).order_by(DanceClass.start_time).all()

    recent_attendance = Attendance.query.order_by(
        desc(Attendance.check_in_time)
    ).limit(10).all()
    recent_taps = TapEvent.query.order_by(
        desc(TapEvent.occurred_at), desc(TapEvent.id)
    ).limit(10).all()

    return render_template('dashboard.html',
        today=today,
        total_students=total_students,
        total_classes=total_classes,
        todays_attendance=todays_attendance,
        students_without_tag=students_without_tag,
        todays_classes=todays_classes,
        recent_attendance=recent_attendance,
        recent_taps=recent_taps,
    )


@bp.route('/students')
@staff_required
def students():
    return render_template('students/list.html')


@bp.route('/classes')
@staff_required
def classes():
    return render_template('classes/list.html')


@bp.route('/attendance')
@staff_required
def attendance():
    return render_template('attendance/list.html')


@bp.route('/parent')
@login_required
def parent_dashboard():
    if not current_user.is_parent:
        return redirect(url_for('main.dashboard'))
    children = current_user.get_children()
    child_data = []
    # family_id -> {name, funds: {fund: balance}, members}; each fund sums on its
    # own so a family's Company total never nets against its studio total.
    family_groups = {}
    company_ids = has_company_activity_bulk([c.id for c in children])
    for child in children:
        bal = calc_balance(child.id)
        recent_att = Attendance.query.filter_by(student_id=child.id).order_by(
            desc(Attendance.check_in_time)).limit(10).all()
        # The child's current class schedule — active enrollments in still-active
        # classes (a cancelled class's enrollment is deactivated, so it won't show).
        enr = ClassEnrollment.query.filter_by(student_id=child.id, is_active=True).all()
        # Order by weekday then start time so it reads like a weekly schedule,
        # not DB insertion order.
        active_enr = sorted(
            (e for e in enr if e.dance_class and e.dance_class.is_active),
            key=lambda e: (e.dance_class.day_of_week, e.dance_class.start_time),
        )
        child_classes = [{
            'name': e.dance_class.name,
            'day_name': e.dance_class.day_name,
            'start_time': e.dance_class.start_time.strftime('%-I:%M %p'),
            'end_time': e.dance_class.end_time.strftime('%-I:%M %p'),
            'location': e.dance_class.location.name if e.dance_class.location else None,
        } for e in active_enr]
        child_data.append({
            'student': child,
            'funds': bal,
            # Show the Company side when the dancer has any Company history, or
            # a non-zero Company balance (a credit still needs to be visible).
            'has_company': child.id in company_ids or bal['company']['balance'] != 0,
            'recent_attendance': recent_att,
            'classes': child_classes,
        })
        if child.family_id and child.is_active:
            g = family_groups.setdefault(child.family_id, {
                'family_id': child.family_id,
                'name': child.family.name if child.family else 'Family',
                'funds': {fund: 0.0 for fund in FUNDS},
                'members': [],
            })
            for fund in FUNDS:
                g['funds'][fund] += bal[fund]['balance']
            g['members'].append(child.full_name)

    # Only offer combined pay when a family has 2+ of this parent's children and
    # owes money in a fund; one banner per (family, fund) so a family owing only
    # Company money sees only the Foundation's destinations.
    linked_child_ids = {child.id for child in children}
    payable_groups = [
        g for g in family_groups.values() if len(g['members']) > 1
        and {s.id for s in Family.query.get(g['family_id']).students.filter_by(is_active=True).all()}.issubset(linked_child_ids)
    ]
    families = [
        {**g, 'fund': fund, 'balance': g['funds'][fund]}
        for g in payable_groups
        for fund in FUNDS if g['funds'][fund] > 0
    ]
    return render_template('parent/dashboard.html', children=child_data, families=families)


@bp.route('/transactions')
@admin_required
def transactions():
    students = Student.query.filter_by(is_active=True).order_by(Student.last_name, Student.first_name).all()
    # Billing config includes DRAFT-season classes on purpose: fall tuition
    # rules get set up while summer runs. The season gate in
    # _process_recurring_charges keeps them from billing until activation.
    from app.models import Season
    classes = live_class_query().order_by(DanceClass.name).all()
    classes += (DanceClass.query.join(Season, DanceClass.season_id == Season.id)
                .filter(DanceClass.is_active.is_(True), Season.status == 'draft')
                .order_by(DanceClass.name).all())
    return render_template('transactions/list.html', students=students, classes=classes)


@bp.route('/students/<int:student_id>/detail')
@staff_required
def student_detail(student_id):
    from app.models import ParentStudent, User
    student = Student.query.get_or_404(student_id)
    enrollments = ClassEnrollment.query.filter_by(student_id=student_id, is_active=True).all()
    classes = [e.dance_class for e in enrollments if e.dance_class]
    bal = calc_balance(student_id)
    has_company = bool(has_company_activity_bulk([student_id])) or bal['company']['balance'] != 0
    recent_att = Attendance.query.filter_by(student_id=student_id).order_by(
        desc(Attendance.check_in_time)).limit(10).all()
    # Parent portal accounts linked to this student (admin card: invite + reset).
    portal_parents = (User.query
                      .join(ParentStudent, ParentStudent.parent_id == User.id)
                      .filter(ParentStudent.student_id == student_id)
                      .order_by(User.first_name).all())
    return render_template('students/detail.html', student=student, classes=classes,
        funds=bal, has_company=has_company, recent_attendance=recent_att,
        portal_parents=portal_parents)


@bp.route('/students/<int:student_id>/ledger')
@admin_required
def student_ledger(student_id):
    student = Student.query.get_or_404(student_id)
    return render_template('transactions/ledger.html', student=student)


@bp.route('/families')
@staff_required
def families_page():
    return render_template('families/list.html')


@bp.route('/families/<int:family_id>/ledger')
@admin_required
def family_ledger(family_id):
    family = Family.query.get_or_404(family_id)
    return render_template('families/ledger.html', family=family)


@bp.route('/messages')
@staff_required
def messages_page():
    students = Student.query.filter_by(is_active=True).order_by(Student.last_name).all()
    # Day, then time: the picker groups by day and the studio reads a week
    # top to bottom. Plain dicts so the template can hand them to JS with
    # |tojson (a class name with an apostrophe must not break the script).
    rows = (live_class_query()
            .order_by(DanceClass.day_of_week, DanceClass.start_time, DanceClass.name)
            .all())
    classes = [{
        'id': c.id, 'name': c.name, 'day': c.day_of_week,
        'time': (f'{c.start_time.hour % 12 or 12}:{c.start_time:%M} '
                 f'{"AM" if c.start_time.hour < 12 else "PM"}') if c.start_time else '',
        'location_id': c.location_id,
        'location': c.location.name if c.location else '',
    } for c in rows]
    seen = {}
    for c in rows:
        if c.location and c.location.id not in seen:
            seen[c.location.id] = {'id': c.location.id, 'name': c.location.name}
    locations = sorted(seen.values(), key=lambda l: l['name'].lower())
    student_rows = [{'id': s.id, 'name': s.full_name} for s in students]
    return render_template('messages/list.html', students=student_rows,
                           classes=classes, locations=locations,
                           copy_me_default=Setting.get_bool(copy_me_setting_key(current_user.id)))


@bp.route('/rules')
@staff_required
def rules_admin():
    students = Student.query.filter_by(is_active=True).order_by(Student.last_name).all()
    return render_template('rules/admin.html', students=students)


@bp.route('/rules/acknowledge/<int:student_id>')
@login_required
def acknowledge_rules(student_id):
    student = Student.query.get_or_404(student_id)
    if not _parent_owns(student):  # a parent may only act on their own child
        return redirect(url_for('main.parent_dashboard'))
    return render_template('rules/acknowledge.html', student=student)


@bp.route('/take-attendance')
@staff_required
def take_attendance():
    today = date.today()
    current_weekday = today.weekday()
    todays_classes = live_class_query().filter_by(
        day_of_week=current_weekday
    ).order_by(DanceClass.start_time).all()
    all_classes = live_class_query().order_by(
        DanceClass.day_of_week, DanceClass.start_time
    ).all()
    return render_template('attendance/take_pick.html',
        today=today, todays_classes=todays_classes, all_classes=all_classes)


@bp.route('/take-attendance/<int:class_id>')
@staff_required
def take_attendance_class(class_id):
    """Card-based attendance for a class - prefetches all data in bulk.

    One column per week of the class's season (see attendance_card_weeks). Past
    weeks are tappable so a missed class can be filled in; the tap posts the
    date the class actually met that week, not today."""
    dance_class = DanceClass.query.get_or_404(class_id)
    today = date.today()

    # The class's own season, not the active one: a last-year class opened from
    # history should show the weeks it actually ran.
    season = dance_class.season or active_season()
    card = attendance_card_weeks(season, today)
    weeks = card['weeks']
    earliest, latest, current_monday = card['earliest'], card['latest'], card['current_monday']

    # Per-column facts, computed once for the page rather than once per
    # student in Jinja. `meeting` is the day this class met that week.
    has_dates = bool(season and season.start_date and season.end_date)
    backfill_enabled = card['mode'] == 'season'
    week_cols = []
    for monday in weeks:
        meeting = monday + timedelta(days=dance_class.day_of_week)
        kind = ('current' if monday == current_monday
                else 'past' if monday < current_monday else 'future')
        in_season = has_dates and season.start_date <= meeting <= season.end_date
        # Current week always tappable (it posts today). A past week only when
        # the card is in season mode AND the class actually met inside the
        # season that week - the first column of a Friday-start season holds
        # Mon-Thu dates before the season began, and those stay inert.
        tappable = kind == 'current' or (kind == 'past' and backfill_enabled and in_season)
        week_cols.append({
            'iso': monday.isoformat(), 'monday': monday, 'meeting': meeting,
            'kind': kind, 'in_season': in_season, 'tappable': tappable,
        })
    today_in_season = (not has_dates) or (season.start_date <= today <= season.end_date)

    ctx = dict(
        dance_class=dance_class, season=season, week_cols=week_cols, weeks=weeks,
        today=today, current_monday=current_monday,
        backfill_enabled=backfill_enabled, card_mode=card['mode'],
        card_capped=card['capped'], today_in_season=today_in_season,
        max_card_weeks=MAX_CARD_WEEKS,
    )

    # Bulk-load enrolled students
    enrollments = (
        ClassEnrollment.query
        .filter_by(class_id=class_id, is_active=True)
        .all()
    )
    student_ids = [e.student_id for e in enrollments]
    if not student_ids:
        return render_template('attendance/take.html', students=[], today_checked={}, **ctx)

    enrolled_students = Student.query.filter(Student.id.in_(student_ids)).all()
    student_map = {s.id: s for s in enrolled_students}

    # Prefetch ALL attendance for these students in this class across the card's span
    # (one query; a Sep-Jun season x a full class is a few hundred rows)
    all_attendance = Attendance.query.filter(
        Attendance.student_id.in_(student_ids),
        Attendance.class_id == class_id,
        func.date(Attendance.check_in_time) >= earliest,
        func.date(Attendance.check_in_time) <= latest,
    ).all()

    # Build lookup: (student_id, week_start_iso) -> bool
    att_lookup = {}
    today_checked = {}
    for att in all_attendance:
        att_date = att.check_in_time.date()
        att_monday = att_date - timedelta(days=att_date.weekday())
        key = (att.student_id, att_monday.isoformat())
        # A week holding several rows (legacy dupes) shows the strongest:
        # present beats tardy beats excused beats absent.
        st = ('tardy' if att.is_tardy else 'present') if att.is_present else (
            'excused' if att.is_excused else 'absent')
        rank = {'absent': 0, 'excused': 1, 'tardy': 2, 'present': 3}
        if key not in att_lookup or rank[st] > rank[att_lookup[key]]:
            att_lookup[key] = st
        if att_date == today and att.is_present:
            today_checked[att.student_id] = True

    students = []
    for sid in student_ids:
        s = student_map.get(sid)
        if not s:
            continue
        week_marks = {}
        for week_start in weeks:
            week_marks[week_start.isoformat()] = att_lookup.get((sid, week_start.isoformat()))
        students.append({
            'id': s.id,
            'full_name': s.full_name,
            'first_name': s.first_name,
            'weeks': week_marks,
        })
    students.sort(key=lambda x: x['full_name'])

    # Fill in False for students not in today_checked
    for s in students:
        if s['id'] not in today_checked:
            today_checked[s['id']] = False

    return render_template('attendance/take.html',
        students=students, today_checked=today_checked, **ctx)


@bp.route('/staff')
@admin_required
def staff_page():
    """Staff/teacher management page (admin only)."""
    return render_template('staff/list.html')


@bp.route('/locations')
@admin_required
def locations_page():
    return render_template('locations/list.html')


@bp.route('/settings')
@admin_required
def settings_page():
    return render_template('settings/payments.html')


@bp.route('/pending-payments')
@admin_required
def pending_payments_page():
    return render_template('payments/pending.html')


@bp.route('/company')
@admin_required
def company_page():
    students = Student.query.filter_by(is_active=True).order_by(Student.last_name, Student.first_name).all()
    return render_template('company/manage.html', students=students)


@bp.route('/recital')
@admin_required
def recital_page():
    students = Student.query.filter_by(is_active=True).order_by(Student.last_name, Student.first_name).all()
    classes = live_class_query().order_by(DanceClass.name).all()
    return render_template('recital/manage.html', students=students, classes=classes)


@bp.route('/recital-hub')
@staff_required
def recital_hub_page():
    """The per-year recital command center — show order, music/choreo, awards, booklet."""
    from app.models import PerformanceGroup
    students = Student.query.filter_by(is_active=True).order_by(Student.last_name, Student.first_name).all()
    classes = live_class_query().order_by(DanceClass.name).all()
    groups = PerformanceGroup.query.filter_by(is_active=True).order_by(PerformanceGroup.name).all()
    return render_template('recital/hub.html', students=students, classes=classes, groups=groups)


@bp.route('/recital/<int:recital_id>/booklet')
@staff_required
def recital_booklet(recital_id):
    """Print-ready recital booklet: cover, program, awards, ads, acknowledgments."""
    from app.models import Recital, RecitalNumber, RecitalAward, RecitalAd
    recital = Recital.query.get_or_404(recital_id)
    numbers = recital.numbers.order_by(RecitalNumber.order_index).all()
    program = []
    for n in numbers:
        cast = sorted(n.cast.all(), key=lambda c: (c.part or '￿', c.student.full_name))
        program.append({'n': n, 'cast': cast})
    awards = recital.awards.order_by(RecitalAward.order_index, RecitalAward.id).all()
    ads = recital.ads.order_by(RecitalAd.order_index, RecitalAd.id).all()
    return render_template('recital/booklet.html', recital=recital, program=program,
                           awards=awards, ads=ads)


@bp.route('/donations')
@admin_required
def donations_page():
    return render_template('donations/admin.html')


@bp.route('/register')
def public_register():
    """Public self-registration page (no login)."""
    return render_template('registration/public.html')


@bp.route('/registrations')
@admin_required
def registrations_page():
    return render_template('registration/admin.html')


@bp.route('/calendar')
@staff_required
def calendar_page():
    return render_template('calendar/view.html')


@bp.route('/skills')
@admin_required
def skills_page():
    students = Student.query.filter_by(is_active=True).order_by(Student.last_name, Student.first_name).all()
    classes = live_class_query().order_by(DanceClass.name).all()
    return render_template('skills/manage.html', students=students, classes=classes)


@bp.route('/students/<int:student_id>/certificate')
@login_required
def student_certificate(student_id):
    student = Student.query.get_or_404(student_id)
    if current_user.is_parent and student.id not in {s.id for s in current_user.get_children()}:
        return redirect(url_for('main.parent_dashboard'))
    from app.models import Skill, StudentSkill
    achieved_ids = {a.skill_id for a in StudentSkill.query.filter_by(student_id=student_id).all()}
    skills = Skill.query.filter(Skill.id.in_(achieved_ids)).order_by(Skill.category, Skill.display_order).all() if achieved_ids else []
    return render_template('skills/certificate.html', student=student, skills=skills)


@bp.route('/makeups')
@admin_required
def makeups_page():
    students = Student.query.filter_by(is_active=True).order_by(Student.last_name, Student.first_name).all()
    classes = live_class_query().order_by(DanceClass.name).all()
    return render_template('makeups/manage.html', students=students, classes=classes)


@bp.route('/leads')
@admin_required
def leads_page():
    return render_template('leads/manage.html')


@bp.route('/timeclock')
@staff_required
def timeclock_page():
    return render_template('timeclock/view.html')


@bp.route('/analytics')
@admin_required
def analytics_page():
    return render_template('analytics/dashboard.html')


@bp.route('/reports/aging')
@admin_required
def aging_report_page():
    return render_template('reports/aging.html')


@bp.route('/reports/revenue')
@admin_required
def revenue_report_page():
    return render_template('reports/revenue.html')


def _parent_owns(student):
    return (not current_user.is_parent) or (student.id in {s.id for s in current_user.get_children()})


def _year_arg():
    from datetime import date as _date
    try:
        return int(request.args.get('year', _date.today().year))
    except (TypeError, ValueError):
        return _date.today().year


def _statement_rows(student_ids, year):
    """Return (prior, rows, total_charges, total_payments) for the year, per fund.

    `prior`, `total_charges` and `total_payments` are {fund: float}. Each row
    is {'t': Transaction, 'running': float} where `running` is the balance of
    THAT row's fund after the row, seeded from that fund's prior. The funds
    never add together: Company money is owed to the LSODance Foundation, so
    a statement must not show one combined ending balance (CONTEXT: hard wall).
    """
    from datetime import date as _date
    start = _date(year, 1, 1)
    end = _date(year, 12, 31)
    prior_txns = Transaction.query.filter(Transaction.student_id.in_(student_ids),
                                          Transaction.transaction_date < start).all()
    prior = {fund: 0.0 for fund in FUNDS}
    for t in prior_txns:
        prior[t.fund] += float(t.amount) if t.type == 'charge' else -float(t.amount)
    txns = (Transaction.query
            .filter(Transaction.student_id.in_(student_ids),
                    Transaction.transaction_date >= start, Transaction.transaction_date <= end)
            .order_by(Transaction.transaction_date, Transaction.created_at).all())
    running = dict(prior)
    tc = {fund: 0.0 for fund in FUNDS}
    tp = {fund: 0.0 for fund in FUNDS}
    rows = []
    for t in txns:
        amt = float(t.amount)
        if t.type == 'charge':
            running[t.fund] += amt
            tc[t.fund] += amt
        else:
            running[t.fund] -= amt
            tp[t.fund] += amt
        rows.append({'t': t, 'running': running[t.fund]})
    return prior, rows, tc, tp


def _statement_context(student_ids, year):
    """Template kwargs shared by the student and family statements: the
    per-fund figures plus `has_company` (any Company row this year or a
    non-zero Company carry-forward), which decides whether the Company /
    Foundation block prints at all."""
    prior, rows, tc, tp = _statement_rows(student_ids, year)
    has_company = prior['company'] != 0 or any(r['t'].fund == 'company' for r in rows)
    return {
        'prior_balance': prior, 'rows': rows, 'total_charges': tc, 'total_payments': tp,
        'ending_balance': {fund: prior[fund] + tc[fund] - tp[fund] for fund in FUNDS},
        'has_company': has_company,
    }


@bp.route('/students/<int:student_id>/statement')
@login_required
def student_statement(student_id):
    student = Student.query.get_or_404(student_id)
    if not _parent_owns(student):
        return redirect(url_for('main.parent_dashboard'))
    year = _year_arg()
    return render_template('statements/student.html', student=student, year=year,
                           **_statement_context([student.id], year))


@bp.route('/families/<int:family_id>/statement')
@staff_required
def family_statement(family_id):
    family = Family.query.get_or_404(family_id)
    students = family.students.all()
    year = _year_arg()
    ids = [s.id for s in students] or [-1]
    return render_template('statements/family.html', family=family, students=students, year=year,
                           **_statement_context(ids, year))


@bp.route('/giving-statement')
@login_required
def giving_statement():
    from datetime import date as _date
    year = _year_arg()
    email = (request.args.get('email') or '').strip()
    if current_user.is_parent:
        email = current_user.email  # parents only see their own
    if not email:
        return redirect(url_for('main.dashboard'))
    start, end = _date(year, 1, 1), _date(year, 12, 31)
    donations = (Donation.query
                 .filter(Donation.donor_email == email, Donation.status == 'recorded',
                         Donation.donation_date >= start, Donation.donation_date <= end)
                 .order_by(Donation.donation_date).all())
    total = sum(float(d.amount) for d in donations)
    return render_template('statements/giving.html', email=email, year=year, donations=donations,
                           total=total, org_name=Setting.get('donations_org_name', '') or 'LSODance Foundation',
                           ein=Setting.get('donations_ein', ''))


@bp.route('/waivers')
@admin_required
def waivers_page():
    return render_template('waivers/admin.html')


@bp.route('/students/<int:student_id>/sign-waivers')
@login_required
def sign_waivers_page(student_id):
    student = Student.query.get_or_404(student_id)
    if not _parent_owns(student):  # a parent may only act on their own child
        return redirect(url_for('main.parent_dashboard'))
    return render_template('waivers/sign.html', student=student)


@bp.route('/manual')
@staff_required
def manual_page():
    """Shared teacher/admin guide; contains instructions, never account data."""
    return render_template('manual.html', updated=date(2026, 10, 17))


# ── Tap-In ──────────────────────────────────────────────────────────

@bp.route('/tap-in')
@staff_required
def tap_hub():
    """Tap-In home: start a station, who still needs a tag, staff phone setup,
    and (admin) the timing settings and the permanent tag address."""
    return render_template('tap/hub.html', title='Tap-In')


def _no_store(resp, tag_url=False):
    """Tap pages carry a live tag token in the URL or the page. Never cache
    them, never index them, and never leak the token in a Referer."""
    resp.headers['Cache-Control'] = 'no-store, max-age=0'
    resp.headers['Referrer-Policy'] = 'no-referrer'
    resp.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return resp


@bp.route('/t/<path:token>')
def tap_landing(token):
    """Where a tag sends a phone. GET never changes anything: link previews,
    prefetch and tab restores all GET. For staff the page itself records the
    tap with one idempotent POST. Everyone else, including a signed-in parent,
    gets the same generic page whether the token is real, unknown or revoked,
    and the token is never even looked up."""
    from flask import make_response
    if not current_user.is_authenticated or not current_user.is_staff:
        return _no_store(make_response(render_template('tap/generic.html')))
    from app.tap.credentials import find_tag
    tag = find_tag(token=token)
    pending = None
    if tag is not None and tag.status == 'pending' and tag.student is not None:
        pending = {'id': tag.id, 'label': tag.label, 'first_name': tag.student.first_name}
    return _no_store(make_response(render_template('tap/landing.html', mode='tap',
                                                   pending=pending, event_id=None)))


@bp.route('/tap-in/result/<int:event_id>')
@staff_required
def tap_result(event_id):
    """The landing page swaps its URL to this after recording, so a reload or
    a restored tab shows the recorded result instead of tapping again."""
    from flask import make_response
    return _no_store(make_response(render_template('tap/landing.html', mode='result',
                                                   pending=None, event_id=event_id)))


@bp.route('/sw.js')
def service_worker():
    """The service worker, served from the root so its scope covers every page,
    including /t/<token>: an offline tag tap then says NOT RECORDED instead of
    a browser error page."""
    from flask import current_app, send_from_directory
    resp = send_from_directory(current_app.static_folder, 'sw.js',
                               mimetype='application/javascript')
    resp.headers['Service-Worker-Allowed'] = '/'
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@bp.route('/tap-in/station')
@staff_required
def tap_station():
    """Hands-free tap station: Web NFC on Android Chrome, plus a USB
    keyboard-wedge reader on any device. No student data in the page."""
    from flask import make_response
    resp = make_response(render_template('tap/station.html'))
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['X-Robots-Tag'] = 'noindex, nofollow'
    return resp


@bp.route('/tap-in/today')
@staff_required
def tap_today():
    """Today's tap sessions by class, and who tapped in but never out."""
    from datetime import datetime as _dt
    from app.models import TapEvent
    raw = request.args.get('date')
    try:
        day = _dt.strptime(raw, '%Y-%m-%d').date() if raw else date.today()
    except ValueError:
        day = date.today()
    rows = (Attendance.query
            .filter(func.date(Attendance.check_in_time) == day,
                    Attendance.check_in_method == 'tap')
            .order_by(Attendance.check_in_time).all())
    now = _dt.now()
    by_class = {}
    for a in rows:
        cls = a.dance_class
        if cls is None:
            continue
        g = by_class.setdefault(cls.id, {'cls': cls, 'rows': [], 'missing': 0})
        ended = _dt.combine(day, cls.end_time) < now
        missing = a.is_present and a.check_out_time is None and ended
        g['rows'].append({'att': a, 'missing': missing})
        if missing:
            g['missing'] += 1
    groups = sorted(by_class.values(), key=lambda g: (g['cls'].start_time, g['cls'].name))
    missed = [r for g in groups for r in g['rows'] if r['missing']]
    from sqlalchemy import and_, or_
    refused = (TapEvent.query
               .filter(or_(
                   and_(func.date(TapEvent.occurred_at) == day,
                        TapEvent.outcome.in_(('unknown_tag', 'inactive_tag', 'unassigned_tag',
                                              'inactive_student', 'needs_class'))),
                   # Offline taps too old to record: shown on the day they
                   # reached the server, which is when staff can act on them.
                   and_(func.date(TapEvent.recorded_at) == day,
                        TapEvent.outcome == 'replay_refused')))
               .order_by(desc(TapEvent.occurred_at)).all())
    return render_template('tap/today.html', title='Today\'s taps', day=day, groups=groups,
                           missed=missed, refused=refused,
                           prev_day=day - timedelta(days=1), next_day=day + timedelta(days=1),
                           is_today=day == date.today())
