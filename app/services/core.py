"""Authoritative rules. Amounts are integer IQD; stored timestamps are naive UTC.

Mutation callers must hold the database write lock for their complete transaction.
"""
from datetime import datetime, date, time, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo
import math
import re
import secrets
from flask_login import current_user
from sqlalchemy import or_
from app import db
from app.models import *
from app.money import CURRENCIES


class RuleError(ValueError):
    pass


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def settings():
    return db.session.get(Settings, 1)


def local(value, tz=None):
    return value.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(tz or settings().timezone))


def utc(value):
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def business_date(value=None):
    s = settings()
    v = local(value or now())
    return v.date() - timedelta(days=int(s.closing_hour <= s.opening_hour and v.hour < s.closing_hour))


def integer(value, minimum=0, maximum=1000000000):
    if isinstance(value, bool) or not re.fullmatch(r'-?\d+', str(value).strip()):
        raise RuleError('Enter a valid whole number.')
    n = int(value)
    if not minimum <= n <= maximum:
        raise RuleError('The number is outside the allowed range.')
    return n


def money(value):
    return int(Decimal(str(value)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


def text_value(value, required=False, limit=500):
    v = str(value or '').strip()
    if (required and not v) or len(v) > limit:
        raise RuleError('Complete the required fields and keep text within the allowed length.')
    return v


def customer(data):
    name = text_value(data.get('customer_name'), True, 100)
    phone = text_value(data.get('customer_phone'), True, 20)
    if not re.fullmatch(r'[+\d() -]{7,20}', phone):
        raise RuleError('Enter a valid phone number.')
    # Guests are reached by phone; no customer email is collected.
    return dict(customer_name=name, customer_phone=phone, notes=text_value(data.get('notes'), limit=1000))


def actor():
    return current_user.id if current_user and current_user.is_authenticated else None


def audit(action, obj, reason='', before=None, after=None, amount=None, method=None):
    db.session.add(ActivityLog(user_id=actor(), action=action, entity_type=obj.__tablename__,
        entity_id=obj.id, title=action, note=reason, before_values=before, after_values=after,
        amount=amount, payment_method=method))


def notify(scope, title, url):
    db.session.add(Notification(type=scope, title=title, url=url, message='', scope=scope))


def reference():
    return secrets.token_urlsafe(24)


def rules(court=None):
    s = settings()
    return dict(rate=money(court.price_per_hour if court and court.price_per_hour is not None else s.price_per_hour),
        minimum_minutes=s.minimum_minutes, rounding_minutes=s.rounding_minutes,
        discount_percentage=s.discount_percentage, discount_start_hour=s.discount_start_hour,
        discount_end_hour=s.discount_end_hour, evening_rate=money(s.evening_rate),
        evening_start_hour=s.evening_start_hour, evening_end_hour=s.evening_end_hour, timezone=s.timezone)


def within_window(hour, a, b):
    return (a <= hour < b) if a < b else (hour >= a or hour < b) if a > b else False


def discounted_hour(hour, rule):
    return within_window(hour, rule['discount_start_hour'], rule['discount_end_hour'])


def hour_rate(hour, rule):
    """Snapshots taken before evening pricing existed carry no evening keys and stay on the base rate."""
    if rule.get('evening_rate') and within_window(hour, rule.get('evening_start_hour', 0), rule.get('evening_end_hour', 0)):
        return rule['evening_rate']
    return rule['rate']


def price_interval(start, seconds, rule):
    """Prorate the billed interval across rate and discount windows, round each total once."""
    original, discount = Decimal(0), Decimal(0)
    cursor, end = start, start + timedelta(seconds=seconds)
    while cursor < end:
        venue = local(cursor, rule['timezone'])
        boundary = cursor + timedelta(seconds=3600 - venue.minute * 60 - venue.second - venue.microsecond / 1e6)
        step = min(boundary, end)
        billed = Decimal(str((step - cursor).total_seconds())) * Decimal(hour_rate(venue.hour, rule)) / Decimal(3600)
        original += billed
        if discounted_hour(venue.hour, rule):
            discount += billed * Decimal(rule['discount_percentage']) / 100
        cursor = step
    return money(original), money(discount)


def interval(court_id, day, hour, duration, public=True, exclude=None, past=True, max_hours=None):
    s = settings()
    court = db.session.get(Stadium, integer(court_id, 1))
    if not court or not court.is_active or (public and not court.show_in_booking):
        raise RuleError('This court is not available.')
    try:
        day = date.fromisoformat(str(day))
    except ValueError:
        raise RuleError('Choose a valid business date.')
    hour = integer(hour, 0, 23)
    duration = integer(duration, 1, max_hours or s.max_booking_hours)
    opening = datetime.combine(day, time(s.opening_hour), ZoneInfo(s.timezone))
    closing = datetime.combine(day, time(s.closing_hour), ZoneInfo(s.timezone))
    if closing <= opening:
        closing += timedelta(days=1)
    start = datetime.combine(day, time(hour), ZoneInfo(s.timezone))
    if start < opening:
        start += timedelta(days=1)
    end = start + timedelta(hours=duration)
    a, b = utc(start), utc(end)
    if start < opening or end > closing:
        raise RuleError('The duration extends beyond opening hours.')
    # The hour that is under way stays bookable until it ends: at 8:05 the 8–9 slot is still open.
    if past and (a + timedelta(hours=1) <= now() or day > business_date() + timedelta(days=s.booking_days_ahead)):
        raise RuleError('Choose an upcoming time within the booking window.')
    query = Booking.query.filter(Booking.stadium_id == court.id,
        Booking.status.in_(['pending', 'confirmed', 'pending_cancel']), Booking.starts_at < b, Booking.ends_at > a)
    if exclude:
        query = query.filter(Booking.id != exclude)
    blocked = CourtBlock.query.filter(CourtBlock.stadium_id == court.id, CourtBlock.starts_at < b,
                                     CourtBlock.ends_at > a).first()
    occupied = POSSession.query.filter_by(stadium_id=court.id, status='active').first()
    occupied_overlap = False
    if occupied and (not exclude or occupied.booking_id != exclude):
        if occupied.booking:
            # A booked game stops by itself at its booked end, so the next hour is free.
            projected_end=occupied.booking.ends_at
        else:
            policy=occupied.pricing_snapshot
            rounding=max(1,policy['rounding_minutes'])*60
            elapsed=max(0,(now()-occupied.start_time).total_seconds())
            projected_end=occupied.start_time+timedelta(seconds=max(policy['minimum_minutes']*60,(math.floor(elapsed/rounding)+1)*rounding))
        occupied_overlap=a<projected_end and b>occupied.start_time
    if query.first() or blocked or occupied_overlap:
        raise RuleError('This time is no longer available. Choose another slot.')
    return court, day, a, b, duration


def create_booking(data, public=True, existing=None):
    if not str(data.get('hour') or '').strip():
        raise RuleError('Choose a start time.')
    court, day, a, b, duration = interval(data.get('stadium_id'), data.get('date'), data.get('hour'),
        data.get('duration'), public=public, exclude=existing.id if existing else None)
    if existing and (existing.status not in ['pending', 'confirmed'] or existing.pos_sessions):
        raise RuleError('This reservation can no longer be edited.')
    details = customer(data)
    rule = rules(court)
    original, discount = price_interval(a, duration * 3600, rule)
    record = existing or Booking(reference=reference())
    for k, v in details.items():
        setattr(record, k, v)
    record.stadium_id, record.business_day, record.starts_at, record.ends_at = court.id, day, a, b
    record.date, record.start_time, record.end_time = local(a).date(), local(a).time().replace(tzinfo=None), local(b).time().replace(tzinfo=None)
    record.duration_hours, record.original_price, record.discount_amount = duration, original, discount
    record.final_price, record.discount_percentage, record.pricing_snapshot = original - discount, rule['discount_percentage'], rule
    if not existing:
        record.status = 'pending'
        db.session.add(record)
    db.session.flush()
    audit('Booking updated' if existing else 'Booking requested', record)
    if not existing:
        notify('bookings', 'New booking request', f'/admin/bookings/{record.id}')
    return record


def extend_booking(record, hours):
    """Add hours to the end of a booking, even while its game is being played.
    The extra time must be free on the court and within opening hours. A game
    whose clock already stopped at the old end starts running again until the
    new end; its bill follows the booking."""
    hours = integer(hours, 1, 12)
    game = record.pos_sessions[0] if record.pos_sessions else None
    if record.status not in ['pending', 'confirmed'] or (game and game.status not in ['active', 'stopped']):
        raise RuleError('This booking can no longer be extended.')
    rule = record.pricing_snapshot or rules(record.stadium)
    duration = record.duration_hours + hours
    court, day, a, b, duration = interval(record.stadium_id, record.business_day, local(record.starts_at, rule.get('timezone')).hour,
        duration, public=False, exclude=record.id, past=False, max_hours=24)
    before = dict(duration_hours=record.duration_hours, ends_at=record.ends_at.isoformat())
    original, discount = price_interval(a, duration * 3600, rule)
    record.ends_at, record.end_time = b, local(b).time().replace(tzinfo=None)
    record.duration_hours, record.original_price, record.discount_amount = duration, original, discount
    record.final_price = original - discount
    if game and game.status == 'stopped':
        if POSSession.query.filter(POSSession.occupancy_key == f'stadium:{record.stadium_id}', POSSession.id != game.id).first():
            raise RuleError('This location is already occupied.')
        game.status, game.end_time, game.occupancy_key = 'active', None, f'stadium:{record.stadium_id}'
    audit('Booking extended', record, before=before,
          after=dict(duration_hours=duration, ends_at=b.isoformat(), hours=hours))
    return record


def decide_booking(record, action, reason=''):
    old = record.status
    if action == 'confirm' and old == 'pending':
        interval(record.stadium_id, record.business_day, local(record.starts_at, record.pricing_snapshot['timezone']).hour,
                 record.duration_hours, public=False, exclude=record.id)
        record.status, record.confirmed_at, record.confirmed_by = 'confirmed', now(), actor()
    elif action == 'request_cancel' and old in ['pending', 'confirmed']:
        if record.pos_sessions:
            raise RuleError('A linked bill must be resolved before cancellation.')
        record.previous_status, record.status = old, 'pending_cancel'
        notify('cancellations', 'Cancellation request', f'/admin/bookings/{record.id}')
    elif action in ['cancel', 'reject'] and old in ['pending', 'confirmed', 'pending_cancel']:
        if record.pos_sessions:
            raise RuleError('A linked bill must be resolved before cancellation.')
        record.rejection_reason = text_value(reason, limit=255)
        record.status = 'cancelled'
    elif action == 'restore' and old == 'pending_cancel':
        record.status = record.previous_status or 'confirmed'
    elif action == 'complete' and old == 'confirmed':
        record.status = 'completed'
    elif action == 'archive' and old in ['completed', 'cancelled']:
        record.archived = True
    else:
        raise RuleError('This status change is not allowed.')
    audit('Booking ' + action, record, reason, {'status': old}, {'status': record.status})


# ---------------------------------------------------------------------------
# Weekly regular bookings
# ---------------------------------------------------------------------------
LIVE_BOOKING = ['pending', 'confirmed', 'pending_cancel']
PAST_SLOT = 'Choose an upcoming time within the booking window.'


def reserve_regular(series, at=None):
    """Keep the series' next game reserved. While a game is upcoming or being
    played nothing happens; once it is played, cancelled or its time has passed,
    the next matching week is reserved as a confirmed booking. A week whose slot
    is taken or blocked is skipped and remembered on the series."""
    if not series.active:
        return None
    at = at or now()
    if Booking.query.filter(Booking.regular_id == series.id, Booking.status.in_(LIVE_BOOKING),
                            Booking.ends_at > at).first():
        return None
    used = {b.business_day for b in Booking.query.filter_by(regular_id=series.id)}
    today = business_date(at)
    for offset in range(0, 22):
        day = today + timedelta(days=offset)
        if day < series.starts_on or day.weekday() != series.weekday or day in used:
            continue
        try:
            court, day, a, b, duration = interval(series.stadium_id, day, series.hour, series.duration_hours, public=False)
        except RuleError as error:
            if str(error) != PAST_SLOT:
                series.conflict_on = day
            continue
        rule = rules(court)
        original, discount = price_interval(a, duration * 3600, rule)
        record = Booking(reference=reference(), customer_name=series.customer_name, customer_phone=series.customer_phone,
            notes=series.notes, stadium_id=court.id, business_day=day, starts_at=a, ends_at=b,
            date=local(a).date(), start_time=local(a).time().replace(tzinfo=None), end_time=local(b).time().replace(tzinfo=None),
            duration_hours=duration, original_price=original, discount_amount=discount, final_price=original - discount,
            discount_percentage=rule['discount_percentage'], pricing_snapshot=rule, status='confirmed', source='regular',
            regular_id=series.id, confirmed_at=now(), confirmed_by=series.created_by)
        db.session.add(record)
        db.session.flush()
        audit('Weekly booking reserved', record)
        return record
    return None


def keep_regulars_reserved():
    """Run on staff page loads and the cashier's regular check. Each series is
    tried in its own savepoint so two screens racing cannot double-book a week."""
    from sqlalchemy.exc import IntegrityError
    created = []
    for series in RegularBooking.query.filter_by(active=True).all():
        savepoint = db.session.begin_nested()
        try:
            record = reserve_regular(series)
            savepoint.commit()
        except IntegrityError:
            savepoint.rollback()
            continue
        if record:
            created.append(record)
    return created


def create_regulars(data):
    """One series per chosen weekday ("twice a week" = two series), each with
    its next game reserved straight away."""
    details = customer(data)
    court = db.session.get(Stadium, integer(data.get('stadium_id'), 1))
    if not court or not court.is_active:
        raise RuleError('This court is not available.')
    days = sorted({integer(d, 0, 6) for d in (data.getlist('weekday') if hasattr(data, 'getlist') else data.get('weekday', []))})
    if not days:
        raise RuleError('Choose at least one day of the week.')
    hour = integer(data.get('hour'), 0, 23)
    duration = integer(data.get('duration'), 1, settings().max_booking_hours)
    try:
        starts_on = date.fromisoformat(str(data.get('starts_on') or business_date()))
    except ValueError:
        raise RuleError('Choose a valid date.')
    created = []
    for weekday in days:
        if RegularBooking.query.filter_by(active=True, stadium_id=court.id, weekday=weekday, hour=hour).first():
            raise RuleError('This weekly slot is already a regular booking.')
        series = RegularBooking(customer_name=details['customer_name'], customer_phone=details['customer_phone'],
            notes=details.get('notes') or None, stadium_id=court.id, weekday=weekday, hour=hour, duration_hours=duration,
            starts_on=starts_on, created_by=actor(), created_at=now())
        db.session.add(series)
        db.session.flush()
        audit('Regular booking created', series)
        reserve_regular(series)
        created.append(series)
    return created


def cancel_regular_week(series, reason):
    """They will not come this week: cancel only this game; next week is reserved."""
    live = Booking.query.filter(Booking.regular_id == series.id, Booking.status.in_(LIVE_BOOKING),
                                Booking.ends_at > now()).first()
    if not live:
        raise RuleError('There is no upcoming game to cancel.')
    decide_booking(live, 'cancel', reason)
    return reserve_regular(series)


def stop_regular(series, reason):
    """End the standing slot and release the reserved game."""
    if not series.active:
        return
    reason = text_value(reason, limit=255)
    for live in Booking.query.filter(Booking.regular_id == series.id, Booking.status.in_(LIVE_BOOKING),
                                     Booking.ends_at > now()).all():
        if not live.pos_sessions:
            decide_booking(live, 'cancel', reason)
    series.active, series.ended_at, series.ended_by, series.end_reason = False, now(), actor(), reason
    audit('Regular booking stopped', series, reason)


def regular_state(series, at=None):
    """Next reserved game and how the last one went, for the regulars page."""
    at = at or now()
    games = Booking.query.filter_by(regular_id=series.id).order_by(Booking.starts_at).all()
    upcoming = next((b for b in games if b.status in LIVE_BOOKING and b.ends_at > at), None)
    past = [b for b in games if b.ends_at <= at or b.status in ['completed', 'cancelled']]
    last = past[-1] if past else None
    if not last:
        result = None
    elif last.status == 'completed' or last.pos_sessions:
        result = 'played'
    elif last.status == 'cancelled':
        result = 'cancelled'
    else:
        result = 'missed'
    return dict(upcoming=upcoming, last=last, result=result,
                played=sum(1 for b in games if b.status == 'completed' or b.pos_sessions))


def visible_product(product, channel):
    if not product or not product.is_active or not getattr(product, 'show_in_' + channel):
        return False
    category = product.category
    return not category or (category.is_active and getattr(category, 'show_on_' + channel))


def product_query(channel):
    return Product.query.outerjoin(Category).filter(Product.is_active.is_(True),
        getattr(Product, 'show_in_' + channel).is_(True), or_(Category.id.is_(None),
        (Category.is_active.is_(True) & getattr(Category, 'show_on_' + channel).is_(True))))


def delete_product(product):
    """Delete from the catalog. A product that was never sold is removed
    outright; one with sales keeps its row (hidden everywhere, barcode freed)
    because past bills, receipts and reports still point at it."""
    name = product.name_en
    sold = POSOrderItem.query.filter_by(product_id=product.id).first() or OrderItem.query.filter_by(product_id=product.id).first()
    audit('Record deleted', product, after={'name': name, 'kept_for_history': bool(sold)})
    if sold:
        product.deleted_at, product.is_active, product.featured = now(), False, False
        product.show_in_pos = product.show_in_website = False
        product.barcode = None
        return 'Deleted. Its past sales stay in receipts and reports.'
    StockMovement.query.filter_by(product_id=product.id).delete()
    db.session.delete(product)
    return 'Deleted.'


def delete_category(category):
    """Delete a category; its products stay, without a category."""
    Product.query.filter_by(category_id=category.id).update({'category_id': None})
    audit('Record deleted', category, after={'name': category.name_en})
    db.session.delete(category)
    return 'Deleted. Its products now have no category.'


def stock_change(product, delta, reason, source):
    if product.track_stock:
        if product.stock + delta < 0:
            raise RuleError('There is not enough stock for this item.')
        product.stock += delta
    db.session.add(StockMovement(product_id=product.id, quantity=delta, reason=reason,
        source_type=source.__tablename__, source_id=source.id, user_id=actor()))
    if product.track_stock and delta < 0 and product.stock <= product.low_stock_threshold:
        notify('inventory', 'Low stock', '/admin/inventory')


def basket_lines(items, channel):
    if not isinstance(items, list) or not items or len(items) > 100:
        raise RuleError('Your basket is empty or invalid.')
    merged = {}
    for entry in items:
        pid, qty = integer(entry.get('product_id'), 1), integer(entry.get('quantity'), 1, 999)
        merged[pid] = integer(merged.get(pid, 0) + qty, 1, 999)
    result = []
    for pid, qty in merged.items():
        p = db.session.get(Product, pid)
        if not visible_product(p, channel):
            raise RuleError('An item in your basket is no longer available.')
        if p.track_stock and qty > p.stock:
            raise RuleError('There is not enough stock for this item.')
        result.append((p, qty))
    return result


def snapshot_product(p):
    return dict(name_en=p.name_en, name_ar=p.name_ar, cost=p.cost_price, barcode=p.barcode, currency=p.currency or 'IQD')


def create_order(data, items):
    s = settings()
    details = customer(data)
    method = data.get('delivery_method', 'pickup')
    if method not in ['pickup', 'delivery'] or (method == 'delivery' and not s.delivery_enabled):
        raise RuleError('Choose an available collection method.')
    area = text_value(data.get('area'), method == 'delivery', 100) if method == 'delivery' else None
    address = text_value(data.get('address'), method == 'delivery', 500) if method == 'delivery' else None
    lines = basket_lines(items, 'website')
    fee = s.delivery_fee if method == 'delivery' else 0
    # The delivery fee is dinar; dollar-priced goods make a separate dollar total.
    order = Order(**details, delivery_method=method, area=area, address=address, delivery_fee=fee,
        reference=reference(), total_price=sum(p.price*q for p,q in lines if (p.currency or 'IQD') == 'IQD')+fee,
        total_usd=sum(p.price*q for p,q in lines if p.currency == 'USD'), business_day=business_date(),
        venue_snapshot=venue_snapshot())
    db.session.add(order)
    db.session.flush()
    for p, q in lines:
        db.session.add(OrderItem(order_id=order.id, product_id=p.id, quantity=q, price=p.price, currency=p.currency or 'IQD',
                                 snapshot=snapshot_product(p)))
        stock_change(p, -q, 'Website order', order)
    audit('Order requested', order)
    notify('orders', 'New website order', f'/admin/orders/{order.id}')
    return order


def cancel_order(order, reason):
    if order.status == 'cancelled':
        return
    if order.status in ['delivered', 'collected'] or order.payments:
        raise RuleError('Use a controlled refund/return for fulfilled or paid goods.')
    for line in order.items:
        stock_change(line.product, line.quantity, 'Unfulfilled order cancellation', order)
    order.status = 'cancelled'
    order.stock_restored = True
    audit('Order cancelled', order, text_value(reason))


def venue_snapshot():
    s = settings()
    return dict(name=s.site_name, phone=s.phone, address=s.address, timezone=s.timezone,
                receipt_width=s.receipt_width, email=s.email,
                cashier=current_user.username if current_user and current_user.is_authenticated else None)


def court_busy_message(court, clash, block):
    """Say exactly what stops a walk-in on this court, and what to do about it."""
    from flask import session, has_request_context
    from app.i18n import translate, clock_of
    lang = session.get('lang', settings().default_language) if has_request_context() else 'en'
    t = lambda text: translate(text, lang)
    if clash:
        values = dict(court=court.name, name=clash.customer_name, status=t(clash.status),
                      start=clock_of(local(clash.starts_at), lang), end=clock_of(local(clash.ends_at), lang),
                      minutes=settings().minimum_minutes)
        if clash.starts_at <= now():
            return t('{court} is booked right now for {name} ({start} – {end}, {status}). If they are here, '
                     'start it from “Bookings starting now” or choose it under “Link reservation”; '
                     'otherwise cancel that booking first.').format(**values)
        return t('{court} is booked for {name} at {start} ({status}), within the {minutes}-minute minimum session. '
                 'Use another court for the walk-in, or move or cancel that booking.').format(**values)
    return t('{court} is blocked for maintenance until {end}.').format(
        court=court.name, end=clock_of(local(block.ends_at), lang, True))


def start_session(data):
    kind = data.get('session_type')
    if kind not in ['stadium', 'person', 'quick']:
        raise RuleError('Choose a court or open a tab for a person.')
    location = None
    client = None
    if data.get('client_id'):
        client = db.session.get(Client, integer(data.get('client_id'), 1))
        if not client:
            raise RuleError('This client account no longer exists.')
        if kind == 'person':
            # One open tab per client: tapping their name again reopens it.
            open_tab = POSSession.query.filter(POSSession.client_id == client.id, POSSession.session_type == 'person',
                POSSession.status.in_(['active', 'stopped'])).first()
            if open_tab:
                return open_tab
        data = dict(data, customer_name=client.name, customer_phone=client.phone or '')
    if kind == 'person' and not text_value(data.get('customer_name'), limit=100):
        raise RuleError('Enter the name of the person this tab belongs to.')
    if kind == 'stadium':
        location = db.session.get(Stadium, integer(data.get('location_id'), 1))
        if not location or not location.is_active or not location.show_in_pos:
            raise RuleError('This location is not available.')
        key = f'{kind}:{location.id}'
        if POSSession.query.filter_by(occupancy_key=key).first():
            raise RuleError('This location is already occupied.')
    else:
        key = None
    booking = None
    if data.get('booking_id'):
        booking = db.session.get(Booking, integer(data['booking_id'], 1))
        if (not booking or kind != 'stadium' or booking.stadium_id != location.id or
                booking.status != 'confirmed' or booking.pos_sessions):
            raise RuleError('Choose an eligible confirmed reservation.')
        if not booking.starts_at <= now() < booking.ends_at:
            raise RuleError('Start a reserved session during its reserved interval.')
    if kind == 'stadium':
        next_end = now() + timedelta(minutes=settings().minimum_minutes)
        conflicts = Booking.query.filter(Booking.stadium_id == location.id,
            Booking.status.in_(['pending','confirmed','pending_cancel']), Booking.starts_at < next_end,
            Booking.ends_at > now())
        if booking:
            conflicts = conflicts.filter(Booking.id != booking.id)
        clash = conflicts.order_by(Booking.starts_at).first()
        block = CourtBlock.query.filter(CourtBlock.stadium_id==location.id,
                CourtBlock.starts_at < next_end, CourtBlock.ends_at > now()).first()
        if clash or block:
            raise RuleError(court_busy_message(location, clash, block))
    record = POSSession(session_type=kind, stadium_id=location.id if kind=='stadium' else None,
        table_id=location.id if kind=='table' else None, occupancy_key=key,
        customer_name=text_value(data.get('customer_name'), limit=100),
        customer_phone=text_value(data.get('customer_phone'), limit=20), start_time=now(), created_at=now(),
        reference=reference(), booking_id=booking.id if booking else None,
        pricing_snapshot=booking.pricing_snapshot if booking else rules(location if kind=='stadium' else None),
        venue_snapshot=venue_snapshot(), location_snapshot=location.name if location else 'Personal tab' if kind == 'person' else 'Quick sale',
        cashier_id=actor(), business_day=business_date(), client_id=client.id if client else None)
    db.session.add(record)
    db.session.flush()
    audit('Session started', record)
    return record


def line_currency(item):
    return getattr(item, 'currency', None) or (item.snapshot or {}).get('currency') or 'IQD'


def line_amounts(item):
    """One bill line, in its own currency: free units cost the customer nothing,
    the line discount applies to the payable units only. Website order lines
    carry neither."""
    price, quantity = money(item.price), item.quantity
    free = min(getattr(item, 'free_quantity', 0) or 0, quantity)
    payable = price * (quantity - free)
    kind, value = getattr(item, 'discount_kind', None), getattr(item, 'discount_value', 0) or 0
    if kind == 'percentage':
        discount = money(Decimal(payable) * value / 100)
    elif kind == 'fixed':
        discount = min(payable, value)
    else:
        discount = 0
    cost = (item.snapshot or {}).get('cost', 0) or 0
    return dict(currency=line_currency(item), gross=price * quantity, free=free, free_value=price * free,
                free_cost=cost * free, cost=cost * quantity, discount=discount, net=payable - discount)


def session_quote(record, at=None):
    """The bill in each currency. Court time is always dinar. The top-level
    product/discount/total keys are the dinar side; `usd` holds the dollar side."""
    finish = record.end_time or at or now()
    seconds = max(0, (finish-record.start_time).total_seconds())
    original, auto, billed = 0, 0, 0
    if record.session_type == 'stadium':
        r = record.pricing_snapshot
        rounding = max(1, r['rounding_minutes']) * 60
        if record.booking:
            extra = max(0, (finish - record.booking.ends_at).total_seconds())
            billed = math.ceil(extra / rounding) * rounding
            ext, disc = price_interval(record.booking.ends_at, billed, r)
            original, auto = money(record.booking.original_price)+ext, money(record.booking.discount_amount)+disc
            billed += record.booking.duration_hours*3600
        else:
            billed = max(r['minimum_minutes']*60, math.ceil(seconds/rounding)*rounding)
            original, auto = price_interval(record.start_time, billed, r)
    lines = [line_amounts(i) for o in record.orders for i in o.items]
    sides = {}
    for currency in CURRENCIES:
        mine = [l for l in lines if l['currency'] == currency]
        products = sum(l['net'] for l in mine)
        subtotal = products + (original - auto if currency == 'IQD' else 0)
        if record.discount_kind == 'percentage':
            discount = money(Decimal(subtotal)*record.discount_value/100)
        elif record.discount_kind == 'fixed':
            discount = min(subtotal, record.discount_value) if (record.discount_currency or 'IQD') == currency else 0
        else:
            # Bills from before discount kinds were recorded kept the amount itself.
            discount = money((record.manual_discount if currency == 'IQD' else record.manual_discount_usd) or 0)
        sides[currency] = dict(products=products, products_gross=sum(l['gross'] for l in mine),
            free_value=sum(l['free_value'] for l in mine), free_units=sum(l['free'] for l in mine),
            line_discounts=sum(l['discount'] for l in mine), manual_discount=discount,
            total=max(0, subtotal-discount), items=sum(1 for l in mine))
    return dict(seconds=seconds, billed_seconds=billed, original=original, auto_discount=auto,
        **{k: v for k, v in sides['IQD'].items() if k != 'items'}, usd=sides['USD'],
        totals={c: sides[c]['total'] for c in CURRENCIES},
        currencies=[c for c in CURRENCIES if sides[c]['items'] or sides[c]['total'] or (c == 'IQD' and (original or not sides['USD']['items']))])


def finish_play(record, at=None, action='Play finished'):
    if record.status != 'active':
        if record.end_time:
            return
        raise RuleError('This session cannot be stopped.')
    record.end_time, record.status, record.occupancy_key = at or now(), 'stopped', None
    freeze_play(record)
    audit(action, record)


def freeze_play(record):
    quote = session_quote(record)
    record.play_time_minutes = math.ceil(quote['seconds']/60)
    record.play_time_price, record.auto_discount, record.total_amount = quote['original'], quote['auto_discount'], quote['total']
    record.total_usd = quote['usd']['total']
    record.actual_seconds, record.billed_seconds = math.ceil(quote['seconds']), quote['billed_seconds']


def open_bills():
    """Every bill still open (timer running, or stopped and unpaid), oldest
    first. Staff screens list these so a bill is never lost by leaving its page."""
    return POSSession.query.filter(POSSession.status.in_(['active', 'stopped'])).order_by(POSSession.start_time).all()


def due_bookings(at=None):
    """Confirmed bookings whose time has come and that nobody has started or
    dismissed yet: these raise the "it's their time" prompt on staff screens."""
    at = at or now()
    rows = Booking.query.filter(Booking.status == 'confirmed', Booking.starts_at <= at, Booking.ends_at > at,
                                Booking.start_prompt_declined_at.is_(None)).order_by(Booking.starts_at).all()
    return [b for b in rows if not b.pos_sessions]


def start_booking_session(booking):
    """Accepting the prompt starts the court session for the booking. The timer
    counts from the booked start, so a 3-hour booking runs its booked 3 hours."""
    if booking.status != 'confirmed' or booking.pos_sessions or not booking.starts_at <= now() < booking.ends_at:
        raise RuleError('This booking can no longer be started.')
    record = start_session(dict(session_type='stadium', location_id=booking.stadium_id, booking_id=booking.id,
                                customer_name=booking.customer_name, customer_phone=booking.customer_phone))
    record.start_time = booking.starts_at
    return record


def decline_booking_start(booking, reason=''):
    if booking.start_prompt_declined_at or booking.pos_sessions:
        return
    booking.start_prompt_declined_at, booking.start_prompt_declined_by = now(), actor()
    audit('Booking start declined', booking, text_value(reason, limit=200))


def stop_finished_bookings(at=None):
    """Stop the clock of every running booked session whose booked time is over.
    The end is the booked end, not the moment this runs, so the court time
    billed is exactly the booking. The bill itself stays open (stopped, unpaid):
    staff can still add items, discount it and choose how it is paid."""
    at = at or now()
    stopped = []
    for record in POSSession.query.filter(POSSession.status == 'active', POSSession.booking_id.isnot(None)).all():
        if record.booking and record.booking.ends_at <= at:
            # Claim the row first so two screens polling at once cannot both stop it.
            claimed = db.session.execute(db.update(POSSession).where(POSSession.id == record.id, POSSession.status == 'active')
                .values(status='stopped', end_time=record.booking.ends_at, occupancy_key=None)).rowcount
            if claimed != 1:
                continue
            db.session.refresh(record)
            freeze_play(record)
            audit('Booked time ended', record)
            stopped.append(record)
    return stopped


def can_amend(record):
    """Only a super admin may change a bill after it is finalized (paid, on debt
    or saved to an account), at any time, however old. Refunded bills stay closed."""
    return bool(current_user and current_user.is_authenticated and current_user.is_active
                and current_user.role == 'super_admin' and record.status in ['paid', 'debt'] and not record.voided)


def check_editable(record):
    """An open bill is editable by staff; a finalized one only by a super admin.
    Returns True when the change amends a finalized bill."""
    if record.status in ['active', 'stopped']:
        return False
    if can_amend(record):
        return True
    raise RuleError('This bill is finalized.')


def reconcile_amended(record):
    """After a super admin changes a finalized bill, bring its money in line with
    the new totals, dated to the bill's own business day so the receipt, the
    reports and the collections of that day stay consistent. A paid bill gets a
    correcting payment (or refund) by its method; a debt or account bill has its
    debt raised or lowered, refunding anything already collected above the new total."""
    q = session_quote(record)
    before = {'IQD': money(record.total_amount or 0), 'USD': money(record.total_usd or 0)}
    record.manual_discount, record.total_amount = q['manual_discount'], q['total']
    record.manual_discount_usd, record.total_usd = q['usd']['manual_discount'], q['usd']['total']
    day = record.business_day or business_date()
    db.session.flush()
    db.session.expire(record, ['payments'])
    for currency in CURRENCIES:
        total = q['totals'][currency]
        if record.status == 'paid':
            paid = sum(p.amount for p in record.payments if (p.currency or 'IQD') == currency)
            if total != paid:
                db.session.add(Payment(session_id=record.id, amount=total - paid, currency=currency,
                    method=record.payment_method if record.payment_method in ['cash', 'card'] else 'cash',
                    user_id=actor(), business_day=day))
            continue
        debt = ManualDebt.query.filter_by(session_id=record.id, currency=currency).first()
        if not debt:
            if total:
                db.session.add(ManualDebt(name=record.customer_name, phone=record.customer_phone, amount=total,
                    currency=currency, paid_amount=0, date=day, session_id=record.id, created_by=actor(),
                    client_id=record.client_id if record.payment_method == 'account' else None))
            continue
        debt.name, debt.phone = record.customer_name, record.customer_phone
        if total < (debt.paid_amount or 0):
            # More was already collected than the bill now comes to: give the difference back.
            excess = debt.paid_amount - total
            last = Payment.query.filter(Payment.debt_id == debt.id, Payment.amount > 0).order_by(Payment.id.desc()).first()
            db.session.add(Payment(session_id=record.id, debt_id=debt.id, amount=-excess, currency=currency,
                method=last.method if last else 'cash', user_id=actor(), business_day=day))
            debt.paid_amount = total
        debt.amount = total
        debt.status = 'paid' if debt.remaining == 0 else 'open'
    after = {c: q['totals'][c] for c in CURRENCIES}
    if after != before:
        audit('Finalized bill edited', record, amount=q['total'], method=record.payment_method,
              before=before, after=after)


def add_item(record, product_id, quantity):
    amending = check_editable(record)
    p, q = basket_lines([{'product_id':product_id, 'quantity':quantity}], 'pos')[0]
    order = next((o for o in record.orders if o.status == 'pending'), None)
    if not order:
        # Goods added to a finished bill were already handed over.
        order = POSOrder(session_id=record.id, total_price=0, status='delivered' if amending else 'pending')
        db.session.add(order)
        db.session.flush()
        db.session.expire(record, ['orders'])
    line = POSOrderItem(order_id=order.id, product_id=p.id, quantity=q, price=p.price, currency=p.currency or 'IQD',
                        snapshot=snapshot_product(p))
    db.session.add(line)
    stock_change(p, -q, 'POS item', record)
    db.session.flush()
    db.session.expire(order, ['items'])
    order.calculate_total()
    audit('Item added', record, after={'product': p.name_en, 'quantity': q})


def update_item(record, item, quantity):
    if item.order.session_id != record.id:
        raise RuleError('This bill is finalized.')
    amending = check_editable(record)
    quantity = integer(quantity, 0, 999)
    delta = quantity - item.quantity
    if delta < 0 and not amending and item.order.status in ['preparing','ready','delivered']:
        raise RuleError('Prepared goods require an explicit return after settlement.')
    if delta > 0 and not visible_product(item.product, 'pos'):
        raise RuleError('This item is no longer available.')
    stock_change(item.product, -delta, 'POS quantity correction', record)
    item.quantity = quantity
    item.free_quantity = min(item.free_quantity or 0, quantity)
    item.order.calculate_total()
    audit('Item quantity changed', record, before={'quantity': quantity - delta},
          after={'quantity': quantity, 'product': (item.snapshot or {}).get('name_en')})


def editable_line(record, item):
    if item.order.session_id != record.id:
        raise RuleError('This bill is finalized.')
    check_editable(record)


def set_free_units(record, item, units, reason=''):
    """Give units of a line away. Stock was already taken when the item was added;
    the cost stays in cost of goods, only the customer's charge drops."""
    editable_line(record, item)
    before = item.free_quantity or 0
    item.free_quantity = integer(units, 0, item.quantity)
    audit('Items given free', record, text_value(reason, limit=200),
          before={'item': item.id, 'free': before},
          after={'item': item.id, 'free': item.free_quantity, 'product': (item.snapshot or {}).get('name_en')})


def set_line_discount(record, item, kind, value, reason=''):
    editable_line(record, item)
    before = {'item': item.id, 'kind': item.discount_kind, 'value': item.discount_value}
    if kind == 'none':
        item.discount_kind, item.discount_value = None, 0
    elif kind in ['percentage', 'fixed']:
        payable = money(item.price) * (item.quantity - (item.free_quantity or 0))
        if kind == 'percentage':
            item.discount_value = integer(value, 0, 100)
        else:
            from app.money import parse
            item.discount_value = parse(value, line_currency(item), 0, payable)
        item.discount_kind = kind if item.discount_value else None
    else:
        raise RuleError('Choose a valid discount.')
    audit('Item discount applied', record, text_value(reason, limit=200), before=before,
          after={'item': item.id, 'kind': item.discount_kind, 'value': item.discount_value,
                 'currency': line_currency(item), 'product': (item.snapshot or {}).get('name_en')})


def bill_total(obj, currency='IQD'):
    if isinstance(obj, POSSession):
        return money((obj.total_amount if currency == 'IQD' else obj.total_usd) or 0)
    return money((obj.total_price if currency == 'IQD' else obj.total_usd) or 0)


def balance(obj, currency=None):
    """What is still owed in one currency. Without a currency this only answers
    "is anything owed at all?" (zero or not); never display that number."""
    if currency is None:
        return sum(balance(obj, c) for c in CURRENCIES)
    paid = sum(p.amount for p in obj.payments if (p.currency or 'IQD') == currency)
    return max(0, bill_total(obj, currency) - paid)


def settle_session(record, method, client_id=None, day=None):
    """Each currency's total is settled in that currency: one payment (or one
    debt) per currency the bill holds. Nothing is converted. 'account' saves
    the bill to a client account as that client's debt. `day` dates the
    payment to a given business day instead of today's."""
    if record.status in ['paid','debt']:
        return
    if record.status not in ['active','stopped'] or method not in ['cash','card','debt','account']:
        raise RuleError('Choose a valid payment method.')
    if method == 'account':
        client = db.session.get(Client, integer(client_id, 1)) if client_id else record.client
        if not client:
            raise RuleError('Choose the client account to save this bill to.')
        record.client_id = client.id
        record.customer_name, record.customer_phone = client.name, client.phone
    if method == 'debt' and not record.customer_name:
        raise RuleError('A customer name is required for debt.')
    finish_play(record)
    q = session_quote(record)
    record.play_time_price, record.auto_discount = q['original'], q['auto_discount']
    record.manual_discount, record.total_amount = q['manual_discount'], q['total']
    record.manual_discount_usd, record.total_usd = q['usd']['manual_discount'], q['usd']['total']
    record.status, record.payment_method, record.finalized_at = ('debt' if method in ['debt','account'] else 'paid'), method, now()
    if record.booking:
        record.booking.status = 'completed'
        if record.booking.regular:
            # They have played: their next week is reserved now, so staff can tell them.
            reserve_regular(record.booking.regular)
    for currency, total in q['totals'].items():
        if not total:
            continue
        if method in ['debt', 'account']:
            db.session.add(ManualDebt(name=record.customer_name, phone=record.customer_phone, amount=total, currency=currency,
                paid_amount=0, date=day or business_date(), session_id=record.id, created_by=actor(),
                client_id=record.client_id if method == 'account' else None))
        else:
            db.session.add(Payment(session_id=record.id, amount=total, currency=currency, method=method,
                user_id=actor(), business_day=day or business_date()))
    audit('Bill finalized', record, amount=q['total'], method=method, after=q['totals'])


def collect_debt(debt, amount, method):
    from app.money import parse
    currency = debt.currency or 'IQD'
    amount = parse(amount, currency, 1)
    if method not in ['cash','card'] or amount > debt.remaining or debt.status != 'open':
        raise RuleError('The collection exceeds the remaining balance or is invalid.')
    db.session.add(Payment(debt_id=debt.id, session_id=debt.session_id, amount=amount, currency=currency, method=method,
                           user_id=actor(), business_day=business_date()))
    debt.paid_amount += amount
    debt.status = 'paid' if debt.remaining == 0 else 'open'
    audit('Debt collected', debt, amount=amount, method=method, after={'currency': currency})


def said(text, **values):
    """A rule message in the staff member's language, with its values filled in."""
    from flask import session, has_request_context
    from app.i18n import translate
    lang = session.get('lang', settings().default_language) if has_request_context() else 'en'
    return translate(text, lang).format(**values)


def create_client(data, client=None):
    """Open (or edit) a client account. The name is all that is required."""
    name = text_value(data.get('name'), True, 100)
    phone = text_value(data.get('phone'), limit=20)
    twin = Client.query.filter(db.func.lower(Client.name) == name.lower(), db.func.coalesce(Client.phone, '') == phone)
    if client:
        twin = twin.filter(Client.id != client.id)
    if twin.first():
        raise RuleError(said('{name} already has an account.', name=name))
    before = dict(name=client.name, phone=client.phone, notes=client.notes) if client else None
    if not client:
        client = Client(created_by=actor(), created_at=now())
        db.session.add(client)
    client.name, client.phone, client.notes = name, phone or None, text_value(data.get('notes'), limit=1000) or None
    db.session.flush()
    audit('Client account updated' if before else 'Client account opened', client, before=before,
          after=dict(name=client.name, phone=client.phone, notes=client.notes))
    return client


def client_owes(client):
    """What a client still owes, per currency. Never added across currencies."""
    owed = {c: 0 for c in CURRENCIES}
    for d in client.debts:
        if d.status == 'open':
            owed[d.currency or 'IQD'] += d.remaining
    return owed


def client_pay(client, currency, amount, method):
    """A client pays some or all of what they owe in one currency. The money
    clears their oldest bills first."""
    from app.money import check, parse
    currency = check(currency)
    owed = client_owes(client)[currency]
    if not owed:
        raise RuleError('Nothing is owed in this currency.')
    amount = parse(amount, currency, 1, owed)
    if method not in ['cash', 'card']:
        raise RuleError('Choose a valid payment method.')
    left = amount
    for debt in sorted((d for d in client.debts if d.status == 'open' and (d.currency or 'IQD') == currency),
                       key=lambda d: (d.date or date.min, d.id)):
        take = min(left, debt.remaining)
        if not take:
            continue
        db.session.add(Payment(debt_id=debt.id, session_id=debt.session_id, amount=take, currency=currency, method=method,
                               user_id=actor(), business_day=business_date()))
        debt.paid_amount += take
        debt.status = 'paid' if debt.remaining == 0 else 'open'
        left -= take
        if not left:
            break
    audit('Client account paid', client, amount=amount, method=method,
          after={'currency': currency, 'still_owed': owed - amount})
    return owed - amount


def client_charge(client, data):
    """Put an amount on a client's account without a bill, e.g. an old balance."""
    from app.money import check, parse
    code = check(data.get('currency', 'IQD'))
    debt = ManualDebt(name=client.name, phone=client.phone, client_id=client.id, amount=parse(data.get('amount'), code, 1),
                      currency=code, paid_amount=0, note=text_value(data.get('note'), limit=500) or None,
                      date=business_date(), created_by=actor())
    db.session.add(debt)
    db.session.flush()
    audit('Manual debt created', debt, after={'client': client.name, 'currency': code})
    return debt


def delete_client(client):
    """Remove the account. Not while they still owe money or have an open tab:
    the bills would lose their owner."""
    from app.money import fmt
    owed = client_owes(client)
    if any(owed.values()):
        raise RuleError(said('{name} still owes {amount}. Take the payment first, then delete the account.',
                             name=client.name, amount=' + '.join(fmt(v, c) for c, v in owed.items() if v)))
    if any(s.status in ['active', 'stopped'] for s in client.sessions):
        raise RuleError(said('{name} has an open tab. Close it first.', name=client.name))
    audit('Record deleted', client, after={'name': client.name})
    # Past bills and debts keep their copied name and phone.
    ManualDebt.query.filter_by(client_id=client.id).update({'client_id': None})
    POSSession.query.filter_by(client_id=client.id).update({'client_id': None})
    db.session.delete(client)


def refund_bill(obj, reason, restock=False):
    """Void a bill: one adjustment per currency it holds, each collection
    reversed in the currency and method it was received in."""
    if obj.voided:
        return
    is_session = isinstance(obj, POSSession)
    if is_session and obj.status not in ['paid','debt']:
        raise RuleError('Only finalized bills can be refunded here.')
    if not is_session and obj.status == 'cancelled':
        raise RuleError('This order is already cancelled.')
    reason = text_value(reason)
    source = dict(session_id=obj.id) if is_session else dict(order_id=obj.id)
    lines = [i for o in obj.orders for i in o.items] if is_session else obj.items
    recognized = is_session or bool(obj.finalized_at)
    for currency in CURRENCIES:
        total = bill_total(obj, currency)
        mine = [i for i in lines if line_currency(i) == currency]
        if not total and not mine and not any((p.currency or 'IQD') == currency for p in obj.payments):
            continue
        # A pre-fulfillment refund reverses a collection, not a recognized sale.
        db.session.add(Adjustment(**source, currency=currency, amount=total if recognized else 0, reason=reason,
            cogs_reversal=sum((i.snapshot or {}).get('cost',0)*i.quantity for i in mine) if restock and recognized else 0,
            user_id=actor(), business_day=business_date()))
    # Refund actual collections by their recorded methods; never refund receivables as cash.
    for payment in list(obj.payments):
        if payment.amount>0:
            db.session.add(Payment(**source, debt_id=payment.debt_id, amount=-payment.amount, currency=payment.currency or 'IQD',
                method=payment.method, user_id=actor(), business_day=business_date()))
    if is_session:
        for debt in ManualDebt.query.filter_by(session_id=obj.id).all():
            debt.status = 'void'
    if restock:
        for i in lines:
            stock_change(i.product, i.quantity, 'Explicit goods return', obj)
        obj.stock_restored = True
    obj.voided = True
    audit('Bill refunded', obj, reason, amount=bill_total(obj), after={c: bill_total(obj, c) for c in CURRENCIES})


def court_usage(start, end):
    """Actual occupied time within current scheduled hours; denominator is an estimate.

    Historical opening-hour and court-activation schedules were not recorded.
    Union intervals prevent double counting maintenance or adjacent sessions.
    """
    config=settings()
    zone=ZoneInfo(config.timezone)
    first=utc(datetime.combine(start,time(config.opening_hour),zone))
    last=utc(datetime.combine(end+timedelta(days=1),time(config.opening_hour),zone))
    until=min(last,now())
    sessions=POSSession.query.filter(POSSession.session_type=='stadium',
        POSSession.status!='cancelled',POSSession.start_time<until,
        or_(POSSession.end_time.is_(None),POSSession.end_time>first)).all()
    blocks=CourtBlock.query.filter(CourtBlock.starts_at<until,CourtBlock.ends_at>first).all()
    def merged_seconds(intervals):
        total=0
        finish=None
        for a,b in sorted(intervals):
            if finish is None or a>finish:
                total+=(b-a).total_seconds()
            elif b>finish:
                total+=(b-finish).total_seconds()
            finish=max(finish or b,b)
        return total
    output=[]
    for court in Stadium.query.all():
        uses=[s for s in sessions if s.stadium_id==court.id]
        if not court.is_active and not uses:
            continue
        unavailable=[b for b in blocks if b.stadium_id==court.id]
        occupied=available=0
        day=start
        while day<=end:
            a=utc(datetime.combine(day,time(config.opening_hour),zone))
            close_day=day+timedelta(days=int(config.closing_hour<=config.opening_hour))
            b=min(utc(datetime.combine(close_day,time(config.closing_hour),zone)),until)
            if b>a:
                blocked=[(max(a,x.starts_at),min(b,x.ends_at)) for x in unavailable if x.starts_at<b and x.ends_at>a]
                available+=max(0,(b-a).total_seconds()-merged_seconds(blocked))
                used=[(max(a,s.start_time),min(b,s.end_time or until)) for s in uses if s.start_time<b and (s.end_time or until)>a]
                occupied+=merged_seconds(used)
            day+=timedelta(days=1)
        output.append(dict(name=court.name,occupied_hours=occupied/3600,available_hours=available/3600,
            utilization=100*occupied/available if available else 0))
    return output


def reports(start, end):
    """Business-date sales and actual-date collections are deliberately separate.

    Every money figure is reported per currency under `money['IQD']` and
    `money['USD']`; the two are never added together. Court time and bookings
    are dinar only.
    """
    sessions = POSSession.query.filter(POSSession.business_day.between(start,end), POSSession.finalized_at.isnot(None)).all()
    orders = Order.query.filter(Order.business_day.between(start,end), Order.finalized_at.isnot(None)).all()
    payments = Payment.query.filter(Payment.business_day.between(start,end)).all()
    expenses = Expense.query.filter(Expense.date.between(start,end), Expense.voided.is_(False)).all()
    adjustments = Adjustment.query.filter(Adjustment.business_day.between(start,end)).all()
    bookings = Booking.query.filter(Booking.business_day.between(start,end)).all()
    debts = ManualDebt.query.filter(ManualDebt.date.between(start,end)).all()
    open_debts = ManualDebt.query.filter_by(status='open').all()
    stopped = POSSession.query.filter_by(status='stopped').all()
    stopped_quotes = [session_quote(x) for x in stopped]
    lines = [i for x in sessions for o in x.orders for i in o.items] + [i for o in orders for i in o.items]
    amounts = [(i, line_amounts(i)) for i in lines]
    cur = lambda obj: getattr(obj, 'currency', None) or 'IQD'
    result = {}
    for c in CURRENCIES:
        mine = [a for i, a in amounts if a['currency'] == c]
        pays = [p for p in payments if cur(p) == c]
        spent = [e for e in expenses if cur(e) == c]
        adjust = [a for a in adjustments if cur(a) == c]
        by_type = {k: sum(bill_total(x, c) for x in sessions if x.session_type == k) for k in ['stadium','person','quick','table']}
        website = sum(bill_total(o, c) for o in orders)
        sales = sum(by_type.values()) + website
        refunds = sum(a.amount for a in adjust)
        costs = sum(a['cost'] for a in mine)
        returned = sum(a.cogs_reversal or 0 for a in adjust)
        cogs = costs - returned
        collected = sum(p.amount for p in pays)
        expenditure = sum(e.amount for e in spent)
        operating = sum(e.amount for e in spent if e.category != 'purchases')
        bill_discounts = sum(money((x.manual_discount if c == 'IQD' else x.manual_discount_usd) or 0) for x in sessions)
        result[c] = dict(sales=sales, refunds=refunds, net_sales=sales-refunds, by_type=by_type, website_sales=website,
            court_time_sales=sum(x.play_time_price-x.auto_discount for x in sessions if x.session_type=='stadium') if c == 'IQD' else 0,
            collected=collected, cash=sum(p.amount for p in pays if p.method=='cash'),
            card=sum(p.amount for p in pays if p.method=='card'), expenses_total=expenditure,
            cash_movement=collected-expenditure, cogs=cogs, original_cogs=costs, returned_costs=returned,
            gross_margin=sales-refunds-cogs, operating_result=sales-refunds-cogs-operating,
            debt_created=sum(d.amount for d in debts if d.status!='void' and cur(d) == c),
            debt_collections=sum(p.amount for p in pays if p.debt_id),
            outstanding=sum(d.remaining for d in open_debts if cur(d) == c),
            discounts=bill_discounts + sum(a['discount'] for a in mine) + (sum(money(x.auto_discount) for x in sessions) if c == 'IQD' else 0),
            line_discounts=sum(a['discount'] for a in mine), free_units=sum(a['free'] for a in mine),
            free_cost=sum(a['free_cost'] for a in mine), free_value=sum(a['free_value'] for a in mine),
            unpaid=sum(q['totals'][c] for q in stopped_quotes),
            quoted=sum(money(b.final_price) for b in bookings if b.status!='cancelled') if c == 'IQD' else 0,
            confirmed_value=sum(money(b.final_price) for b in bookings if b.status in ['confirmed','completed']) if c == 'IQD' else 0)
    product_summary = {}
    for item, line in amounts:
        # Historical prices and names come from the sale, never the live catalog.
        snap = item.snapshot or {}
        key = (item.product_id, snap.get('name_en'), item.price, snap.get('cost',0), line['currency'])
        entry = product_summary.setdefault(key, dict(snapshot=snap, currency=line['currency'], quantity=0, free=0, sales=0, cost=0))
        entry['quantity'] += item.quantity
        entry['free'] += line['free']
        entry['sales'] += line['net']
        entry['cost'] += line['cost']
    return dict(sessions=sessions, orders=orders, payments=payments, expenses=expenses, adjustments=adjustments,
        bookings=bookings, product_summary=list(product_summary.values()), money=result,
        product_quantity=sum(i.quantity for i in lines),
        booked_hours=sum(b.duration_hours for b in bookings if b.status in ['confirmed','completed']),
        active=POSSession.query.filter_by(status='active').count(), stopped_count=len(stopped))
