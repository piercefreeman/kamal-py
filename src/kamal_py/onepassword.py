"""Keep existing Python imports working after the move to adapters."""

from kamal_py.adapters.onepassword import Reference, read_many, reference

__all__ = ["Reference", "read_many", "reference"]
