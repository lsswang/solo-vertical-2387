"""Callable sinking-fund redemption + pension disbursement exercise.

The package is deliberately dependency free (stdlib only) and persistence is a
single SQLite database so that an auditor can reload the file and still find
the announcement, the coupon history and the paying holder.
"""
