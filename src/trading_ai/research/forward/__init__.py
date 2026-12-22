"""Forward paper record: intended orders written before their outcome exists.

:mod:`recorder` writes one hash-chained audit row per trading day, :mod:`book`
replays those rows into equity curves, and :mod:`report` scores them. Only
prices inside the rows are used, so the report needs no network and a data
vendor revising history cannot change it. Entry point: ``scripts/forward_report.py``.
"""
