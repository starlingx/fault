#
# Copyright (c) 2026 Wind River Systems, Inc.
#
# SPDX-License-Identifier: Apache-2.0
#
"""Cover controllers, hooks, middleware, app,
    cmd by bypassing decorators."""
import re
import time
import unittest
from unittest import mock

from fm.api import hooks  # noqa: E402
from fm.api.middleware import auth_token as auth_mod  # noqa: E402
from tests import test_helpers  # noqa: F401,E402
from tests import constants as TC


class TestHooksCover(unittest.TestCase):
    """Cover every line in hooks.py."""

    def _make_state(self, method='POST'):
        state = mock.MagicMock()
        state.request.method = method
        state.request.start_time = time.time()
        state.request.environ = {'SERVER_PROTOCOL': 'HTTP/1.1'}
        state.request.path_qs = '/v1/alarms'
        state.request.remote_addr = '127.0.0.1'
        state.request.host = 'localhost'
        state.request.user_agent = 'test'
        state.request.context.request_id = 'req-1'
        state.request.params = {}
        state.request.headers = mock.MagicMock()
        state.request.headers.get = mock.MagicMock(
            side_effect=lambda k, d=None: {
                'X-User-Id': 'uid', 'X-User': 'admin',
                'X-Tenant-Id': 'tid', 'X-Tenant': 'admin',
                'X-User-Domain-Name': 'Default',
                'Content-Type': 'application/json',
            }.get(k, d))
        state.response.status_int = 200
        state.response.content_length = 42
        state.request.json = {'key': 'val'}
        return state

    def test_audit_post(self):
        al = hooks.AuditLogging()
        al.after(self._make_state('POST'))

    def test_audit_put(self):
        al = hooks.AuditLogging()
        al.after(self._make_state('PUT'))

    def test_audit_patch(self):
        al = hooks.AuditLogging()
        al.after(self._make_state('PATCH'))

    def test_audit_delete(self):
        al = hooks.AuditLogging()
        al.after(self._make_state('DELETE'))

    def test_audit_no_start_time(self):
        al = hooks.AuditLogging()
        state = self._make_state('POST')
        del state.request.start_time
        al.after(state)

    def test_audit_no_request_id(self):
        al = hooks.AuditLogging()
        state = self._make_state('POST')
        type(state.request).context = mock.PropertyMock(
            side_effect=AttributeError)
        al.after(state)

    def test_audit_form_data(self):
        al = hooks.AuditLogging()
        state = self._make_state('POST')
        state.request.headers.get = mock.MagicMock(
            side_effect=lambda k, d=None: {
                'Content-Type': 'multipart/form-data',
                'X-User-Id': 'uid', 'X-Tenant-Id': 'tid',
                'X-User-Domain-Name': 'D',
            }.get(k, d))
        al.after(state)

    def test_audit_no_content_type(self):
        # A DELETE without a Content-Type header must still be audited.
        al = hooks.AuditLogging()
        state = self._make_state('DELETE')
        state.request.headers.get = mock.MagicMock(
            side_effect=lambda k, d=None: {
                'X-User-Id': 'uid', 'X-Tenant-Id': 'tid',
                'X-User-Domain-Name': 'D',
            }.get(k, d))
        with mock.patch.object(hooks, 'auditLOG') as audit_log:
            al.after(state)
        audit_log.exception.assert_not_called()
        self.assertEqual(1, audit_log.info.call_count)
        self.assertIn('"DELETE /v1/alarms', audit_log.info.call_args[0][0])

    def test_access_policy_enforce_exception(self):
        import webob.exc
        hook = hooks.AccessPolicyHook()
        state = mock.MagicMock()
        state.request.environ = {'is_public_api': False}
        ctrl = mock.MagicMock()
        ctrl.enforce_policy.side_effect = Exception("denied")
        state.controller.__self__ = ctrl
        state.controller.__name__ = 'get'
        with self.assertRaises(webob.exc.HTTPForbidden):
            hook.before(state)


class TestAuthTokenCover(unittest.TestCase):
    """Cover auth_token.py."""

    def test_call_public_route(self):
        app = mock.MagicMock()
        app.return_value = [b'ok']
        mw = auth_mod.AuthTokenMiddleware.__new__(
            auth_mod.AuthTokenMiddleware)
        mw._app = app
        mw.public_api_routes = [re.compile(r'/v1(\.json)?$')]
        mw.oidc_token_cache = {}
        mw.oidc_auth_params = None
        env = {'PATH_INFO': '/v1'}
        sr = mock.MagicMock()
        result = mw(env, sr)
        app.assert_called_once()

    def test_init_bad_regex(self):
        from fm.common import exceptions
        with self.assertRaises(exceptions.ConfigInvalid):
            auth_mod.AuthTokenMiddleware(
                mock.MagicMock(), {}, public_api_routes=['[invalid'])


class TestCmdApiCover(unittest.TestCase):
    """Cover cmd/api.py."""

    def test_resolve_literal_returned_as_given(self):
        from fm.cmd import api
        with mock.patch('socket.getaddrinfo') as gai:
            self.assertEqual('10.0.0.1', api._resolve_bind_host('10.0.0.1'))
            self.assertEqual('fd00::1', api._resolve_bind_host('fd00::1'))
            self.assertEqual('fd00::1', api._resolve_bind_host('[fd00::1]'))
            gai.assert_not_called()

    def test_resolve_waits_then_resolves(self):
        import socket
        from fm.cmd import api
        answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, '',
                   ('10.0.0.1', 0))]
        with mock.patch('socket.getaddrinfo',
                        side_effect=[socket.gaierror(-5, 'no'), answer]), \
                mock.patch.object(api.time, 'sleep') as sl:
            self.assertEqual('10.0.0.1',
                             api._resolve_bind_host('ctrl.internal',
                                                    retries=3))
            sl.assert_called_once()

    def test_resolve_never_resolves_raises(self):
        import socket
        from fm.cmd import api
        with mock.patch('socket.getaddrinfo',
                        side_effect=socket.gaierror(-5, 'no')) as gai, \
                mock.patch.object(api.time, 'sleep') as sl:
            self.assertRaises(socket.gaierror, api._resolve_bind_host,
                              'ctrl.internal', retries=3)
            self.assertEqual(3, gai.call_count)
            self.assertEqual(2, sl.call_count)


class TestControllerUtilsCover(unittest.TestCase):
    """Cover api/controllers/v1/utils.py."""

    def test_replace_name_with_uuid_port(self):
        from fm.api.controllers.v1 import utils
        with mock.patch.object(utils, '_get_port') as mgp:
            port = mock.MagicMock()
            port.uuid = 'port-uuid-1'
            mgp.return_value = port
            r = utils.replace_name_with_uuid('host=ctrl-0.port=eth0')
            self.assertIn('port-uuid-1', r)

    def test_replace_name_with_uuid_port_not_found(self):
        from fm.api.controllers.v1 import utils
        from fm.common import exceptions
        with mock.patch.object(utils, '_get_port',
                               side_effect=exceptions.NodeNotFound(
                                   node='ctrl-0')):
            r = utils.replace_name_with_uuid('host=ctrl-0.port=eth0')
            self.assertIn('eth0', r)

    def test_replace_name_with_uuid_server_not_found(self):
        from fm.api.controllers.v1 import utils
        from fm.common import exceptions
        with mock.patch.object(utils, '_get_port',
                               side_effect=exceptions.ServerNotFound(
                                   server='eth0')):
            r = utils.replace_name_with_uuid('host=ctrl-0.port=eth0')
            self.assertIn('eth0', r)

    def test_replace_uuid_with_name_port(self):
        from fm.api.controllers.v1 import utils
        port = mock.MagicMock()
        port.name = 'eth0'
        with mock.patch('pecan.request') as mr:
            with mock.patch.object(utils, 'cgtsclient') as mc:
                mc.return_value.port.get.return_value = port
                r = utils.replace_uuid_with_name(
                    'port', TC.TEST_UUID)
                self.assertIn('eth0', r)

    def test_replace_uuid_with_name_not_found(self):
        from fm.api.controllers.v1 import utils
        from fm.common import exceptions
        with mock.patch('pecan.request') as mr:
            with mock.patch.object(utils, 'cgtsclient') as mc:
                mc.return_value.port.get.side_effect = (
                    exceptions.ServerNotFound(server='x'))
                r = utils.replace_uuid_with_name('port', 'uuid-1')
                self.assertIsNone(r)

    def test_replace_uuids_with_uuid(self):
        from fm.api.controllers.v1 import utils
        port = mock.MagicMock()
        port.name = 'eth0'
        with mock.patch('pecan.request') as mr:
            with mock.patch.object(utils, 'cgtsclient') as mc:
                mc.return_value.port.get.return_value = port
                r = utils.replace_uuids(
                    'host=c.port=a1b2c3d4-e5f6-7890-abcd-ef1234567890')
                self.assertIn('eth0', r)

    def test_get_port(self):
        from fm.api.controllers.v1 import utils
        host = mock.MagicMock()
        host.hostname = 'ctrl-0'
        host.uuid = 'host-uuid'
        port = mock.MagicMock()
        port.name = 'eth0'
        with mock.patch('pecan.request') as mr:
            with mock.patch.object(utils, 'cgtsclient') as mc:
                mc.return_value.ihost.list.return_value = [host]
                mc.return_value.port.list.return_value = [port]
                r = utils._get_port('ctrl-0', 'eth0')
                self.assertEqual(r, port)

    def test_get_port_not_found(self):
        from fm.api.controllers.v1 import utils
        with mock.patch('pecan.request') as mr:
            with mock.patch.object(utils, 'cgtsclient') as mc:
                mc.return_value.ihost.list.return_value = []
                r = utils._get_port('ctrl-0', 'eth0')
                self.assertIsNone(r)


if __name__ == '__main__':
    unittest.main()


class TestFmApiBindAddress(unittest.TestCase):
    """fm-api binds the first getaddrinfo(AF_UNSPEC) answer, like eventlet."""

    def _resolve(self, *families_addrs):
        import socket
        from fm.cmd import api
        answer = [(fam, socket.SOCK_STREAM, 6, '', (addr, 0))
                  for fam, addr in families_addrs]
        with mock.patch('socket.getaddrinfo', return_value=answer) as gai:
            addr = api._resolve_bind_host('controller-0.internal')
            gai.assert_called_once_with('controller-0.internal', None,
                                        socket.AF_UNSPEC, socket.SOCK_STREAM)
            return addr

    def test_ipv6_only(self):
        import socket
        self.assertEqual('fd00:204::2',
                         self._resolve((socket.AF_INET6, 'fd00:204::2')))

    def test_ipv4_only(self):
        import socket
        self.assertEqual('192.168.204.2',
                         self._resolve((socket.AF_INET, '192.168.204.2')))

    def test_dual_stack_binds_first_answer_only(self):
        import socket
        self.assertEqual('fd00:204::2',
                         self._resolve((socket.AF_INET6, 'fd00:204::2'),
                                       (socket.AF_INET, '192.168.204.2')))

    def test_bind_string_brackets_ipv6(self):
        from fm.cmd import api
        self.assertEqual('[fd00::2]:18002', api._bind_string('fd00::2', 18002))
        self.assertEqual('10.0.0.2:18002', api._bind_string('10.0.0.2', 18002))

    def test_main_exits_when_bind_host_never_resolves(self):
        import socket
        from fm.cmd import api
        with mock.patch.object(api, 'config'), \
                mock.patch.object(api, 'app'), \
                mock.patch.object(api, 'CONF') as conf, \
                mock.patch.object(api, '_resolve_bind_host',
                                  side_effect=socket.gaierror(-5, 'no')), \
                mock.patch.object(api, '_GunicornApp') as gapp, \
                mock.patch.object(api.systemd, 'notify_once') as notify:
            conf.api.bind_host = 'controller-0.internal'
            conf.api.bind_port = 18002
            conf.api.api_workers = 2
            with self.assertRaises(SystemExit) as cm:
                api.main()
            self.assertEqual(1, cm.exception.code)
            gapp.assert_not_called()
            notify.assert_not_called()


class TestFmApiGunicornLogging(unittest.TestCase):
    """gunicorn's error log reaches fm-api.log (oslo.log root handlers)."""

    def test_error_log_propagates_without_own_handlers(self):
        from gunicorn.config import Config

        from fm.cmd import api

        lg = api._OsloLogger(Config())
        self.assertEqual([], lg.error_log.handlers)
        self.assertTrue(lg.error_log.propagate)

    def test_bind_failure_reaches_root_logger(self):
        import logging as std_logging

        from gunicorn.config import Config

        from fm.cmd import api

        lg = api._OsloLogger(Config())
        with self.assertLogs(level='ERROR') as cm:
            lg.error("Connection in use: ('fd55:1::5', 18002)")
        self.assertIn('Connection in use', cm.output[0])
        self.assertIsInstance(lg.error_log, std_logging.Logger)

    def test_gunicorn_options_use_oslo_logger(self):
        from fm.cmd import api

        captured = {}

        class _App(object):
            def __init__(self, application, options):
                captured.update(options)

            def run(self):
                pass

        with mock.patch.object(api, '_GunicornApp', _App), \
                mock.patch.object(api, 'config'), \
                mock.patch.object(api, 'app'), \
                mock.patch.object(api, 'CONF') as conf, \
                mock.patch.object(api.systemd, 'notify_once'), \
                mock.patch.object(api, '_resolve_bind_host',
                                  return_value='10.0.0.5'):
            conf.api.bind_host = 'controller-0.internal'
            conf.api.bind_port = 18002
            conf.api.api_workers = 2
            conf.api.api_threads = 25
            api.main()
        self.assertIs(api._OsloLogger, captured['logger_class'])
        self.assertEqual('10.0.0.5:18002', captured['bind'])
