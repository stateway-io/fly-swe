"""Optional System One classifier (docs/research/typesafe-classifier.md).

A plugin layer like ``providers/``: ``base.py`` is the port, ``registry.py``
wires the built-in types, ``baskets.py`` is the only entry point the harness
calls. Only the harness talks to a classifier; the coding agent never sees
one (not a tool, not in its env, never in its prompt).
"""
