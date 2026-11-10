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

import ipaddress
import sys
import subprocess  # nosec B404
import time


from oslo_config import cfg
from oslo_log import log as logging
from oslo_service import systemd

import logging as std_logging

from gunicorn.app import base as gunicorn_base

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


def _resolve_host_once(host, record_type):

    try:
        result = subprocess.run(  # nosec B603
            ["/usr/bin/dig", "+short", record_type, host],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
            check=False
        )
    except Exception as e:
        # Ignore IPv6 errors in IPv4 scenarios
        LOG.debug("Unexpected error resolving (%s) %s: %s", record_type, host, e)
        return None

    if result.returncode != 0:
        LOG.warning(
            "dig error for (%s) %s (code=%d): %s",
            record_type,
            host,
            result.returncode,
            (result.stderr.strip() if result.stderr else "")
        )
        return None

    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ipaddress.ip_address(line)
            return line
        except ValueError:
            continue
    return None


def _wait_for_host_dns_resolution(host, interval=1, retries=90):

    # just execute the DNS resolution for FQDN
    # i.e: ( controller-0.internal )
    if not host.endswith(".internal"):
        return

    LOG.info("Waiting for DNS resolution of %s (%d retries)...", host, retries)

    for attempt in range(1, retries + 1):
        ip = _resolve_host_once(host, "A")
        if not ip:
            ip = _resolve_host_once(host, "AAAA")
        if ip:
            LOG.info("DNS resolved %s -> %s", host, ip)
            return

        LOG.info("Attempt %d/%d failed to resolve %s", attempt, retries, host)

        if attempt < retries:
            time.sleep(interval)

    LOG.warning("DNS did not resolve %s after %d retries", host, retries)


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
    _wait_for_host_dns_resolution(host)
    systemd.notify_once()

    LOG.debug("Configuration:")
    CONF.log_opt_values(LOG, std_logging.DEBUG)

    # proc_name is set so the process title still contains "fm-api": pmon's
    # lsb status check greps the process listing for the service name, and
    # gunicorn would otherwise retitle the process to just "gunicorn: master".
    _GunicornApp(application, {
        'bind': ('[%s]:%s' % (host, port)) if (':' in str(host) and not str(host).startswith('[')) else ('%s:%s' % (host, port)),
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
    }).run()


if __name__ == '__main__':
    main()
