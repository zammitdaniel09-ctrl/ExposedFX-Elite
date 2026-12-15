"""Solidus Signal Engine channel: TradingView alerts in, formatted posts out.

Self-contained package. It must never import-fail the worker: worker_fixed starts it
inside a try/except and it stays off until SOLIDUS_ENABLED=1.
"""
