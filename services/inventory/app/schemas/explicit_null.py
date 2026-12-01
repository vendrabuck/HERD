"""Inventory's entry point to the one refusal of an explicit null on a NOT NULL column
in an update body.

Every inventory update route reads its body with ``model_dump(exclude_unset=True)``
or an equivalent, so an omitted field means "leave it unchanged" and an explicit
null means "store null". For a nullable column (a description, a part number, a
poll interval override) that clears it. For a NOT NULL column it can only fail:
at the commit as a NOT NULL violation, or, for a JSON column, by storing a JSON
null that the next read cannot answer. Each update schema therefore refuses null
for its NOT NULL fields here, before any database work, as a 422 naming the field
(INV-DEV-11, issue #1016; INV-COL-5, issue #1654).

The helper itself is ``herd_common.explicit_null.refuse_explicit_null``, shared with
the auth service's group update; inventory's schemas import it from this module.
"""

from herd_common.explicit_null import refuse_explicit_null

__all__ = ["refuse_explicit_null"]
