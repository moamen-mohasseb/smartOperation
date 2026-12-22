"""Treasury ledger helpers shared by the routes and the services."""


def get_month(conn, year, month, create=False):
    """Return the cash_months row, optionally creating it with an opening balance carried from the previous month."""
    row = conn.execute('SELECT * FROM cash_months WHERE year=? AND month=?', (year, month)).fetchone()
    if row or not create:
        return row
    prior = conn.execute('SELECT * FROM cash_months WHERE (year<? OR (year=? AND month<?)) ORDER BY year DESC,month DESC LIMIT 1',
                         (year, year, month)).fetchone()
    opening = 0.0
    if prior:
        opening = round(prior['opening'] + sum(x['cash_in'] - x['cash_out'] for x in
                        conn.execute('SELECT cash_in,cash_out FROM cash_entries WHERE month_id=?', (prior['id'],))), 2)
    conn.execute('INSERT INTO cash_months(year,month,opening,note) VALUES(?,?,?,?)',
                 (year, month, opening, 'رصيد افتتاحي مبدئي من آخر شهر سابق مسجل؛ راجعه قبل الاعتماد'))
    return conn.execute('SELECT * FROM cash_months WHERE year=? AND month=?', (year, month)).fetchone()
