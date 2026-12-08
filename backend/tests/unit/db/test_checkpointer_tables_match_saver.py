"""Pin ``bootstrap_role._CHECKPOINTER_TABLES`` to the tables the saver creates.

``farna.db.bootstrap_role`` cannot import the checkpointer saver from
``farna.core`` (a layering rule), so its runtime table list is written out by
hand. This test is the bridge between the two: it parses the saver's own
``CREATE TABLE`` statements and fails if the lists drift apart, which would leave
a restored table owned by the admin role and break the saver's ``setup()`` on the
next boot with ``must be owner of table``.
"""

from __future__ import annotations

import re

from farna.core.pipeline_engine.modulo_saver import ModuloPostgresSaver
from farna.db.bootstrap_role import _CHECKPOINTER_TABLES


def test_table_list_matches_what_the_saver_creates() -> None:
    created = {match.group(1) for statement in ModuloPostgresSaver.MIGRATIONS if (match := re.search(r"CREATE TABLE IF NOT EXISTS (\w+)", statement))}

    assert set(_CHECKPOINTER_TABLES) == created
