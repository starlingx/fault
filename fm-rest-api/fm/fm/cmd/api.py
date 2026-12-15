#
# Copyright (c) 2018-2026 Wind River Systems, Inc.
#
# SPDX-License-Identifier: Apache-2.0
#


# NOTE(eventlet-removal): select the oslo.service THREADING backend before
# anything imports oslo_service.service, which would otherwise lock the backend
# to eventlet (observed in the log as "Loading backend: eventlet"). fm-api no
# longer serves through oslo_service.wsgi - it is served by gunicorn below - so
# nothing here needs the eventlet backend. This must stay above the other
# imports; the first import of oslo_service.service fixes the choice.
from oslo_service import backend as _oslo_backend
_oslo_backend.init_backend(_oslo_backend.BackendType.THREADING)

import socket
import sys
import time


from oslo_config import cfg
from oslo_log import log as logging
from oslo_service import systemd

import logging as std_logging

from gunicorn.app import base as gunicorn_base
from gunicorn import glogging

from fm.common.i18n import _
from fm.api import app
from fm.api import config

api_opts = [
    cfg.StrOpt('bind_host',
               default="0.0.0.0",
               help=_('IP address for fm api to listen')),
    cfg.IntOpt('bind_port',
               default=18002,
               help=_('listen port for fm api')),
    cfg.IntOpt('api_workers', default=2,
               help=_("number of api workers")),
    cfg.IntOpt('api_threads', default=25,
               help=_("number of threads per api worker. Replaces the "
                      "concurrency the eventlet GreenPool used to provide.")),
    cfg.IntOpt('limit_max',
               default=2000,
               help='the maximum number of items returned in a single '
                    'response from a collection resource')
]


CONF = cfg.CONF


LOG = logging.getLogger(__name__)


class _OsloLogger(glogging.Logger):
    """gunicorn's own messages (bind errors, worker boot/exit) into fm-api.log.

    gunicorn's "gunicorn.error" logger gets its own handlers and does not
    propagate, so with errorlog '-' its lines went to stderr, which the init
    script's start-stop-daemon -b discards: a failed bind left no trace in
    fm-api.log. Drop those handlers and let the records propagate to the root
    logger that oslo.log configured. Same as sysinv-api.
    """

    def setup(self, cfg):
        super(_OsloLogger, self).setup(cfg)
        for handler in list(self.error_log.handlers):
            self.error_log.removeHandler(handler)
        self.error_log.propagate = True


class _GunicornApp(gunicorn_base.BaseApplication):
    """Serve an already-built WSGI app under gunicorn.

    NOTE(eventlet-removal): fm-api used to serve through
    ``oslo_service.wsgi.Server``, which *is* eventlet - it builds an
    ``eventlet.GreenPool`` and calls ``eventlet.listen``/``eventlet.spawn``.
    oslo.service deliberately does not provide a threading equivalent (its
    ``backend/_threading/`` ships no wsgi module) because serving HTTP from
    oslo.service is deprecated and slated for removal. So the WSGI app is
    handed to a real WSGI server instead, which is already the pattern used
    on this platform for barbican-api and keystone.

    gthread workers are used rather than the default sync worker so that one
    slow request does not block the others, which is the concurrency the
    eventlet GreenPool used to provide.
    """

    def __init__(self, application, options):
        self._application = application
        self._options = options or {}
        super(_GunicornApp, self).__init__()

    def load_config(self):
        for key, value in self._options.items():
            if value is not None:
                self.cfg.set(key, value)

    def load(self):
        return self._application


def _resolve_bind_host(host, interval=1, retries=90):
    """Return ``host`` as a literal address for a gunicorn bind string.

    NOTE(eventlet-removal): gunicorn infers the socket family from the bind
    string: a literal IPv6 address yields AF_INET6, while any hostname yields
    AF_INET. After unlock bind_host is a name such as controller-0.internal,
    which on an IPv6-only system has only an AAAA record, so binding the name
    fails with "No address associated with hostname". eventlet.listen()
    resolved with AF_UNSPEC and bound the first answer, so it never hit this.
    Resolve the same way here (one getaddrinfo(AF_UNSPEC) lookup, first
    answer) and hand gunicorn the literal; _bind_string() brackets IPv6.
    This is the same resolution sysinv-api and the DC APIs use.

    fm-api is started by systemd while dnsmasq is managed by SM and may not
    answer yet, so wait for the name. If it never resolves, re-raise
    gaierror: main() exits non-zero and pmon restarts fm-api.
    """
    h = str(host).strip('[]')
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(family, h)
            return h  # already a literal address; nothing to resolve
        except (OSError, ValueError):
            pass
    last = None
    for attempt in range(1, retries + 1):
        try:
            addr = socket.getaddrinfo(h, None, socket.AF_UNSPEC,
                                      socket.SOCK_STREAM)[0][4][0]
            if attempt > 1:
                LOG.info("Resolved bind host %s -> %s after %d attempt(s)",
                         h, addr, attempt)
            else:
                LOG.info("Resolved bind host %s -> %s", h, addr)
            return addr
        except socket.gaierror as exc:
            last = exc
            if attempt == 1:
                LOG.info("Waiting for DNS resolution of %s (%d retries)...",
                         h, retries)
            if attempt < retries:
                time.sleep(interval)
    raise last


def _bind_string(host, port):
    """host:port for gunicorn, bracketing an IPv6 literal."""
    if ':' in str(host) and not str(host).startswith('['):
        return '[%s]:%s' % (host, port)
    return '%s:%s' % (host, port)


def main():

    config.init(sys.argv[1:])
    config.setup_logging()

    application = app.load_paste_app()

    CONF.register_opts(api_opts, 'api')

    host = CONF.api.bind_host
    port = CONF.api.bind_port
    workers = CONF.api.api_workers

    if workers < 1:
        LOG.warning("Wrong worker number, worker = %(workers)s", workers)
        workers = 1

    LOG.info("Server on http://%(host)s:%(port)s with %(workers)s",
             {'host': host, 'port': port, 'workers': workers})
    # Bind the resolved literal, not the name; see _resolve_bind_host().
    try:
        bind = _bind_string(_resolve_bind_host(host), port)
    except socket.gaierror as exc:
        LOG.error("fm-api cannot resolve bind host %(host)s: %(err)s. "
                  "Exiting so pmon restarts it.", {'host': host, 'err': exc})
        sys.exit(1)
    LOG.info("fm-api binding on %(bind)s", {'bind': bind})
    systemd.notify_once()

    LOG.debug("Configuration:")
    CONF.log_opt_values(LOG, std_logging.DEBUG)

    # proc_name is set so the process title still contains "fm-api": pmon's
    # lsb status check greps the process listing for the service name, and
    # gunicorn would otherwise retitle the process to just "gunicorn: master".
    _GunicornApp(application, {
        'bind': bind,
        'workers': workers,
        'worker_class': 'gthread',
        'threads': CONF.api.api_threads,
        'proc_name': 'fm-api',
        'timeout': 75,
        'graceful_timeout': 30,
        'keepalive': 2,
        'backlog': 2048,
        'accesslog': None,
        'errorlog': '-',
        'loglevel': 'info',
        'logger_class': _OsloLogger,
    }).run()


if __name__ == '__main__':
    main()
