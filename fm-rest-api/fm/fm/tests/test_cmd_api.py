#
# Copyright (c) 2026 Wind River Systems, Inc.
#
# SPDX-License-Identifier: Apache-2.0
#

import socket
from unittest import mock

import unittest

from oslo_config import cfg

from fm.tests import base

# fm.cmd.api selects the oslo.service threading backend at import time. Other
# test modules in the same process may already have selected one, and the
# selection cannot change once made, so import it without re-selecting. The
# bullseye test environment has an oslo.service without backends (and no
# gunicorn), so these tests only run on trixie.
try:
    from oslo_service import backend as oslo_backend
    with mock.patch.object(oslo_backend, 'init_backend'):
        from fm.cmd import api
    _HAVE_BACKEND = True
except ImportError:
    api = None
    _HAVE_BACKEND = False

_SKIP = unittest.skipIf(not _HAVE_BACKEND,
                        "needs oslo.service backends and gunicorn (trixie)")

CONF = cfg.CONF


@_SKIP
class FmThreadWorkerTestCase(base.TestCase):

    def setUp(self):
        super(FmThreadWorkerTestCase, self).setUp()
        try:
            CONF.register_opts(api.api_opts, 'api')
        except cfg.DuplicateOptError:
            pass
        self.worker = object.__new__(api._FmThreadWorker)
        self.conn = mock.Mock()
        p = mock.patch.object(api.gthread.ThreadWorker, 'handle',
                              return_value=(False, self.conn))
        self.parent_handle = p.start()
        self.addCleanup(p.stop)

    def test_defaults(self):
        self.assertEqual(10, CONF.api.client_socket_timeout)
        self.assertEqual(100, CONF.api.api_threads)

    def test_handle_sets_timeout_and_keepalive(self):
        result = self.worker.handle(self.conn)
        self.conn.sock.settimeout.assert_called_once_with(10)
        self.conn.sock.setsockopt.assert_any_call(
            socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        self.conn.sock.setsockopt.assert_any_call(
            socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, api._TCP_KEEPIDLE)
        self.parent_handle.assert_called_once_with(self.conn)
        self.assertEqual((False, self.conn), result)

    def test_handle_zero_timeout_means_no_limit(self):
        CONF.set_override('client_socket_timeout', 0, group='api')
        self.addCleanup(CONF.clear_override, 'client_socket_timeout',
                        group='api')
        self.worker.handle(self.conn)
        self.conn.sock.settimeout.assert_not_called()

    def test_handle_survives_keepalive_error(self):
        self.conn.sock.setsockopt.side_effect = OSError("not supported")
        self.worker.handle(self.conn)
        self.parent_handle.assert_called_once_with(self.conn)

    def test_real_socket_times_out(self):
        # The timeout really bounds a recv on a client that sends nothing.
        a, b = socket.socketpair()
        self.addCleanup(a.close)
        self.addCleanup(b.close)
        a.setblocking(True)
        conn = mock.Mock(sock=a)
        CONF.set_override('client_socket_timeout', 1, group='api')
        self.addCleanup(CONF.clear_override, 'client_socket_timeout',
                        group='api')
        self.parent_handle.side_effect = lambda c: c.sock.recv(1)
        self.assertRaises(socket.timeout, self.worker.handle, conn)


@_SKIP
class GunicornOptionsTestCase(base.TestCase):

    def test_options_passed_to_gunicorn(self):
        seen = {}

        class _App(object):
            def __init__(self, application, options):
                seen.update(options)

            def run(self):
                pass

        with mock.patch.object(api, '_GunicornApp', _App), \
                mock.patch.object(api.config, 'init'), \
                mock.patch.object(api.config, 'setup_logging'), \
                mock.patch.object(api.app, 'load_paste_app'), \
                mock.patch.object(api, '_resolve_bind_host',
                                  return_value='192.0.2.1'), \
                mock.patch.object(CONF, 'log_opt_values'):
            api.main()
        self.assertIs(api._FmThreadWorker, seen['worker_class'])
        self.assertEqual(10, seen['graceful_timeout'])
        self.assertEqual(8190, seen['limit_request_line'])
        self.assertEqual(16384, seen['limit_request_field_size'])
        self.assertEqual('192.0.2.1:18002', seen['bind'])


@_SKIP
class OsloLoggerTestCase(base.TestCase):

    def _logger(self):
        logger = object.__new__(api._OsloLogger)
        logger.error_log = mock.Mock()
        return logger

    def test_client_timeout_is_not_an_error(self):
        logger = self._logger()
        try:
            raise TimeoutError("timed out")
        except TimeoutError:
            logger.exception("Socket error processing request.")
        logger.error_log.exception.assert_not_called()
        logger.error_log.debug.assert_called_once()

    def test_other_errors_keep_the_traceback(self):
        logger = self._logger()
        try:
            raise OSError(5, "I/O error")
        except OSError:
            logger.exception("Socket error processing request.")
        logger.error_log.exception.assert_called_once()
