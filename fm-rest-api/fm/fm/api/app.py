#    Licensed under the Apache License, Version 2.0 (the "License");
#    you may not use this file except in compliance with the License.
#    You may obtain a copy of the License at
#
#        http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS,
#    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
#    See the License for the specific language governing permissions and
#    limitations under the License.
#
# Copyright (c) 2018-2022, 2026 Wind River Systems, Inc.
#
# SPDX-License-Identifier: Apache-2.0
#


import os

from oslo_config import cfg
from oslo_log import log
import pecan

from fm.api import config
from fm.api import hooks
from fm.api import middleware
from fm.common import policy

CONF = cfg.CONF

LOG = log.getLogger(__name__)

DEFAULT_PASTE_CONFIG = '/etc/fm/api-paste.ini'

# puppet (fm::api) and devstack write the paste file path as
# [api] api_paste_config. Registered here, at import, because
# fm.cmd.api loads the paste app before it registers its other [api]
# options.
paste_opts = [
    cfg.StrOpt('api_paste_config',
               default=DEFAULT_PASTE_CONFIG,
               help='Paste configuration file for fm-api; a relative '
                    'path is looked up in the configuration directories'),
]
CONF.register_opts(paste_opts, group='api')


def get_pecan_config():
    # Set up the pecan configuration
    filename = config.__file__.replace('.pyc', '.py')
    return pecan.configuration.conf_from_file(filename)


def setup_app(config=None):
    policy.init()

    if not config:
        config = get_pecan_config()

    pecan.configuration.set_config(dict(config), overwrite=True)
    app_conf = dict(config.app)
    if app_conf['enable_acl']:
        app_conf['hooks'].append(hooks.AccessPolicyHook())

    app = pecan.make_app(
        app_conf.pop('root'),
        debug=CONF.debug,
        logging=getattr(config, 'logging', {}),
        force_canonical=getattr(config.app, 'force_canonical', True),
        wrap_app=middleware.ParsableErrorMiddleware,
        guess_content_type_from_ext=False,
        **app_conf
    )
    return app


def paste_config_path():
    """The paste file to load, from [api] api_paste_config."""
    path = CONF.api.api_paste_config or DEFAULT_PASTE_CONFIG
    if not os.path.isabs(path):
        found = CONF.find_file(path)
        if not found:
            raise cfg.ConfigFilesNotFoundError([path])
        path = found
    return os.path.abspath(path)


def load_paste_app(app_name=None):
    """Loads a WSGI app from a paste config file."""
    if app_name is None:
        app_name = CONF.prog

    # EVR-LAZY: oslo_service.wsgi does `import eventlet` at module scope,
    # unconditionally and regardless of which oslo.service backend is selected, so
    # importing it here pulls eventlet into every process that merely loads this
    # app - including one served by a real WSGI server under the threading backend.
    # paste.deploy is what wsgi.Loader wraps, so call it directly.
    from paste import deploy
    path = paste_config_path()
    LOG.info("Loading app %s from %s", app_name, path)
    return deploy.loadapp('config:%s' % path, name=app_name)


def app_factory(global_config, **local_conf):
    return setup_app()
