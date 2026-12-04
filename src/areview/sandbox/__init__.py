"""Sandboxed review execution (plan §6.1, spec D6).

- `runner`: `ContainerRunner` runs `areview review` in a disposable container with no
  egress except the model proxy; `LocalRunner` runs it as a host subprocess (dev only).
- `proxy`: the model-API reverse proxy that holds the real key and mints per-run tokens.
- `egress`: the pre-flight egress check run before every sandboxed review.
"""
