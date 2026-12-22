"""Small shared helpers: months, money parsing, dates, names, transactions."""
import contextlib
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from . import ValidationError

MONTHS = ('يناير', 'فبراير', 'مارس', 'أبريل', 'مايو', 'يونيو', 'يوليو', 'أغسطس', 'سبتمبر', 'أكتوبر', 'نوفمبر', 'ديسمبر')
AR_FOLD = str.maketrans({'أ': 'ا', 'إ': 'ا', 'آ': 'ا', 'ى': 'ي', 'ة': 'ه', 'ؤ': 'و', 'ئ': 'ي'})


def now_iso():
    return datetime.now().isoformat(timespec='seconds')


def to_cents(value, *, allow_zero=False):
    """Parse a money amount (pounds) into integer cents; positive unless allow_zero."""
    try:
        d = Decimal(str(value).replace(',', '').strip())
        if not d.is_finite() or d < 0 or (d == 0 and not allow_zero) or d > Decimal('100000000'):
            raise ValueError()
        return int((d * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError('المبلغ يجب أن يكون رقمًا موجبًا')


def money_float(value):
    """Parse a non-negative amount into a float with 2 decimals (treasury ledger stores REAL pounds)."""
    try:
        d = Decimal(str(value).replace(',', '').strip())
        if not d.is_finite() or d < 0:
            raise ValueError()
        return float(d.quantize(Decimal('0.01')))
    except (InvalidOperation, ValueError, TypeError):
        raise ValidationError('قيمة المبلغ غير صحيحة.')


def day_after(d):
    return (date.fromisoformat(d) + timedelta(days=1)).isoformat()


def day_before(d):
    return (date.fromisoformat(d) - timedelta(days=1)).isoformat()


def label_text(year, month):
    return f'{MONTHS[month - 1]} {year}'


def norm_name(name):
    """Collapse spaces and fold Arabic letter variants so the same person/item matches."""
    return ' '.join((name or '').split()).translate(AR_FOLD)


@contextlib.contextmanager
def transaction(conn):
    """One atomic unit of work: BEGIN IMMEDIATE (or a savepoint when already inside one), commit/rollback."""
    if conn.in_transaction:
        conn.execute('SAVEPOINT svc')
        try:
            yield conn
        except BaseException:
            conn.execute('ROLLBACK TO svc')
            conn.execute('RELEASE svc')
            raise
        else:
            conn.execute('RELEASE svc')
    else:
        conn.execute('BEGIN IMMEDIATE')
        try:
            yield conn
        except BaseException:
            conn.rollback()
            raise
        else:
            conn.commit()
