# SAHOOL v9.0
# The image lays this folder over the root's ``shared``, which holds the module; the tests do not.
try:
    from shared import process_secrets as _process_secrets  # noqa: F401
except ImportError:
    pass
