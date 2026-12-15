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

import logging as std_logging

from gunicorn.app import base as gunicorn_base
from gunicorn import glogging
from gunicorn.workers import gthread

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
    cfg.IntOpt('api_threads', default=100, min=1,
               help=_("number of threads per api worker. Replaces the "
                      "concurrency the eventlet GreenPool (100 greenthreads "
                      "per worker) used to provide.")),
    cfg.IntOpt('client_socket_timeout', default=10, min=0,
               help=_("seconds a client connection may stay idle while a "
                      "request is read or a response is written; 0 means "
                      "no limit. Keep it at or below haproxy's "
                      "'timeout http-request' (10 s), which fronts fm-api.")),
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

    def exception(self, msg, *args, **kwargs):
        # gthread logs any socket error while it reads a request as ERROR with
        # a traceback. A client that hits client_socket_timeout is expected
        # (that is the point of the timeout), and a flood of stalled clients
        # would otherwise flood the log. Keep everything else as is.
        exc = sys.exc_info()[1]
        if isinstance(exc, TimeoutError):
            self.debug("%s client socket timed out: %s", msg, exc)
            return
        super(_OsloLogger, self).exception(msg, *args, **kwargs)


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


# TCP keepalive on accepted connections, so a peer that disappears without a
# FIN or RST (powered off, network cut) is dropped after about 60 s.
_TCP_KEEPIDLE = 30
_TCP_KEEPINTVL = 10
_TCP_KEEPCNT = 3


class _FmThreadWorker(gthread.ThreadWorker):
    """gthread worker that bounds how long one client can hold a thread.

    NOTE(eventlet-removal): gthread makes an accepted socket blocking with no
    timeout before a worker thread reads the request, so a client that sends
    part of a request and stops holds that thread until it goes away, and a
    handful of such clients make fm-api stop answering. eventlet.wsgi set
    client_socket_timeout (900 s) and SO_KEEPALIVE on every connection. Do
    the same here: each recv/send gives up after client_socket_timeout
    seconds, and keepalive detects dead peers.
    """

    def handle(self, conn):
        timeout = CONF.api.client_socket_timeout
        if timeout:
            conn.sock.settimeout(timeout)
        try:
            conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE,
                                 _TCP_KEEPIDLE)
            conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL,
                                 _TCP_KEEPINTVL)
            conn.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT,
                                 _TCP_KEEPCNT)
        except OSError as exc:
            LOG.debug("could not set TCP keepalive: %s", exc)
        return super(_FmThreadWorker, self).handle(conn)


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

    LOG.debug("Configuration:")
    CONF.log_opt_values(LOG, std_logging.DEBUG)

    # proc_name is set so the process title still contains "fm-api": pmon's
    # lsb status check greps the process listing for the service name, and
    # gunicorn would otherwise retitle the process to just "gunicorn: master".
    _GunicornApp(application, {
        'bind': bind,
        'workers': workers,
        'worker_class': _FmThreadWorker,
        'threads': CONF.api.api_threads,
        'proc_name': 'fm-api',
        'timeout': 75,
        # Workers finish in-flight requests for up to 10 s on SIGTERM.
        # gunicorn closes the listener as soon as the stop starts, so this is
        # also how long fm-api refuses connections on a restart with a slow
        # request in flight. 10 s keeps that under VIM's 20 s alarm check.
        # /etc/init.d/fm-api waits 15 s before SIGKILL.
        'graceful_timeout': 10,
        'keepalive': 2,
        'backlog': 2048,
        # eventlet.wsgi accepted request lines up to 8192 bytes and header
        # lines up to 16384; gunicorn's defaults are 4094 and 8190, and it
        # caps the request line at 8190. Long alarm filters go in the URL.
        'limit_request_line': 8190,
        'limit_request_field_size': 16384,
        'accesslog': None,
        'errorlog': '-',
        'loglevel': 'info',
        'logger_class': _OsloLogger,
    }).run()


if __name__ == '__main__':
    main()
