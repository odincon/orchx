"""orchx.runtime — worker runtime helpers (trace capture, SDK adapters).

This package is intentionally additive. Modules here are loaded only by new
worker spawns; already-running workers do not import from here.
"""
