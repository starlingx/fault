#
# Copyright (c) 2026 Wind River Systems, Inc.
#
# SPDX-License-Identifier: Apache-2.0
#

"""event_log_create keeps the event log at its maximum size."""

import contextlib
import datetime
from unittest import mock

import sqlalchemy
from sqlalchemy import orm
from sqlalchemy import pool

from fm.db.sqlalchemy import api as db_api
from fm.db.sqlalchemy import models
from fm.tests import base

MAX = 5


class EventLogRolloverTestCase(base.TestCase):

    def setUp(self):
        super(EventLogRolloverTestCase, self).setUp()
        engine = sqlalchemy.create_engine("sqlite://",
                                          poolclass=pool.StaticPool)
        models.EventLog.__table__.create(engine)
        self.addCleanup(engine.dispose)
        # expire_on_commit=False, as oslo.db enginefacade does
        make_session = orm.sessionmaker(bind=engine, expire_on_commit=False)

        @contextlib.contextmanager
        def session_scope():
            session = make_session()
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

        for name, value in (
                ("_session_for_read", session_scope),
                ("_session_for_write", session_scope),
                ("config", mock.Mock(**{
                    "get_max_event_log.return_value": str(MAX)}))):
            p = mock.patch.object(db_api, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.session_scope = session_scope
        self.conn = db_api.Connection()
        self.start = datetime.datetime(2026, 1, 1)
        self.n = 0

    def _create(self):
        # one second apart, so "oldest" is unambiguous
        self.n += 1
        self.conn.event_log_create({
            "id": None, "event_log_id": "999.%03d" % self.n, "state": "log",
            "created_at": self.start + datetime.timedelta(seconds=self.n)})

    def _ids(self):
        with self.session_scope() as session:
            rows = session.query(models.EventLog.event_log_id).order_by(
                models.EventLog.id).all()
            return [r[0] for r in rows]

    def _fill(self, count):
        for _ in range(count):
            self._create()

    def test_below_maximum_deletes_nothing(self):
        self._fill(MAX)
        self.assertEqual(["999.%03d" % i for i in range(1, MAX + 1)],
                         self._ids())

    def test_full_log_drops_the_oldest(self):
        self._fill(MAX + 1)
        self.assertEqual(["999.%03d" % i for i in range(2, MAX + 2)],
                         self._ids())

    def test_concurrent_creates_at_the_maximum(self):
        # Two creates both pass the count check before either trims, as
        # concurrent API threads or workers do. Each trim counts again, so
        # neither fails and the log stays at the maximum.
        self._fill(MAX)
        with mock.patch.object(self.conn, "event_log_get_count",
                               return_value=MAX):
            self._create()
            self._create()
        self.assertEqual(MAX, len(self._ids()))
        self.assertEqual(["999.%03d" % i for i in range(3, MAX + 3)],
                         self._ids())

    def test_log_over_the_maximum_is_trimmed_by_the_next_create(self):
        # a burst, or a lowered event_log_max_size, left extra rows
        with mock.patch.object(db_api.config, "get_max_event_log",
                               return_value=str(MAX + 3)):
            self._fill(MAX + 3)
        self._create()
        self.assertEqual(MAX, len(self._ids()))
        self.assertEqual("999.%03d" % (MAX + 4), self._ids()[-1])
