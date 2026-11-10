#
# Copyright (c) 2026 Wind River Systems, Inc.
#
# SPDX-License-Identifier: Apache-2.0
#

"""fm-api loads the paste file named by [api] api_paste_config."""

import os
from unittest import mock

import fixtures
from oslo_config import cfg

from fm.api import app
from fm.tests import base

CONF = cfg.CONF


class PasteConfigTestCase(base.TestCase):

    def setUp(self):
        super(PasteConfigTestCase, self).setUp()
        self.addCleanup(CONF.clear_override, 'api_paste_config', group='api')

    def _load(self):
        with mock.patch('paste.deploy.loadapp') as loadapp:
            app.load_paste_app('fm-api')
        loadapp.assert_called_once()
        return loadapp.call_args

    def test_default_path(self):
        args = self._load()
        self.assertEqual(('config:%s' % app.DEFAULT_PASTE_CONFIG,), args[0])
        self.assertEqual({'name': 'fm-api'}, args[1])

    def test_option_is_registered_before_cmd_registers_its_options(self):
        # fm.cmd.api loads the paste app before it registers its own [api]
        # options, so the option must exist once fm.api.app is imported.
        self.assertIn('api', CONF)
        self.assertIn('api_paste_config', CONF.api)

    def test_absolute_path_is_used(self):
        path = os.path.join(self.useFixture(fixtures.TempDir()).path,
                            'custom-paste.ini')
        CONF.set_override('api_paste_config', path, group='api')
        args = self._load()
        self.assertEqual(('config:%s' % path,), args[0])

    def test_relative_path_is_found_in_the_config_dirs(self):
        CONF.set_override('api_paste_config', 'custom-paste.ini', group='api')
        with mock.patch.object(CONF, 'find_file',
                               return_value='/etc/fm/custom-paste.ini') as ff:
            args = self._load()
        ff.assert_called_once_with('custom-paste.ini')
        self.assertEqual(('config:/etc/fm/custom-paste.ini',), args[0])

    def test_relative_path_not_found_raises(self):
        CONF.set_override('api_paste_config', 'missing.ini', group='api')
        with mock.patch.object(CONF, 'find_file', return_value=None), \
                mock.patch('paste.deploy.loadapp') as loadapp:
            self.assertRaises(cfg.ConfigFilesNotFoundError,
                              app.load_paste_app, 'fm-api')
        loadapp.assert_not_called()

    def test_eventlet_serving_helpers_are_gone(self):
        for name in ('serve', 'wait', '_launcher'):
            self.assertFalse(hasattr(app, name), name)
