#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""The requests Masakari makes to Zun.

All that depends on the shape of Zun's API is in this file.
"""

import datetime
import email.utils
from http import HTTPStatus
import time
from urllib import parse

from keystoneauth1 import adapter
from keystoneauth1 import exceptions as ks_exc
from oslo_log import log as logging
from oslo_utils import timeutils

from masakari.compute import nova
import masakari.conf
from masakari import exception

CONF = masakari.conf.CONF
LOG = logging.getLogger(__name__)

# The first version with evacuate and moves.
API_VERSION = '1.85'

CONTAINER = 'container'
CAPSULE = 'capsule'
RESOURCES = {CONTAINER: 'containers', CAPSULE: 'capsules'}

# Why Zun refuses to move something.
NOT_FENCED = 'move.host-not-fenced'
FENCED_TOO_RECENT = 'move.fenced-too-recent'
FINISHED = 'move.finished'
BEING_DELETED = 'move.being-deleted'
NO_COMPATIBLE_HOST = 'move.no-compatible-host'
BUSY = 'move.busy'

# What a move ends as; in any other status it is under way.
MOVE_DONE = 'done'
MOVE_ERROR = 'error'
MOVE_ABANDONED = 'abandoned'
MOVE_ENDS = (MOVE_DONE, MOVE_ERROR, MOVE_ABANDONED)
MOVE_SCHEDULING = 'scheduling'

# The reasons of a move that was abandoned because nothing is left to move: it
# was still being created, or it was deleted on the way.
WAS_BEING_CREATED = 'move.was-being-created'
DELETED = 'move.deleted'

MOVES_PER_PAGE = 200


class Unavailable(exception.MasakariException):
    """Zun gave no answer, or none that says anything; worth another try."""
    msg_fmt = "Zun is not available: %(reason)s"


class Rejected(exception.MasakariException):
    """Zun will not do this however often it is asked."""
    msg_fmt = "Zun rejected the request: %(reason)s"


class Refused(exception.MasakariException):
    """Zun refuses it as things are (409)."""
    msg_fmt = "Zun refused (%(code)s): %(reason)s"

    def __init__(self, code=None, retry_after=None, reason=None):
        super(Refused, self).__init__(code=code, reason=reason)
        self.refusal = code
        self.retry_after = retry_after


def parse_time(value):
    return timeutils.normalize_time(timeutils.parse_isotime(value))


def _error(response):
    """The first error of a body, which a proxy may have written instead."""
    try:
        error = response.json()['errors'][0]
        return error if isinstance(error, dict) else {}
    except (ValueError, KeyError, IndexError, TypeError):
        return {}


class API(object):
    """Not to be shared between recoveries: it keeps Zun's time."""

    def __init__(self, context):
        self.context = context
        self._client = None
        self._time = None

    def _adapter(self):
        if self._client is None:
            service_type, name, interface = (
                CONF.container_host_failure.catalog_info.split(':'))
            self._client = adapter.Adapter(
                nova.privileged_session(
                    cacert=CONF.container_host_failure.ca_certificates_file,
                    insecure=CONF.container_host_failure.api_insecure),
                service_type=service_type, service_name=name or None,
                interface=interface, region_name=CONF.os_region_name,
                global_request_id=self.context.global_id)
        return self._client

    def now(self):
        """The time by Zun's clock, or by this host's if it told none.

        How long a move takes is told by comparing with times Zun wrote, so
        the clock of this host is only used for the time since the answer.
        """
        if self._time is None:
            return timeutils.utcnow()
        at, monotonic = self._time
        return timeutils.normalize_time(at) + (
            datetime.timedelta(seconds=time.monotonic() - monotonic))

    def _url(self, path):
        endpoint = self._adapter().get_endpoint()
        if not endpoint:
            raise Unavailable(reason='it is not in the service catalog')
        # The catalog usually names Zun with the version of its API.
        return endpoint.rstrip('/').removesuffix('/v1') + path

    def _request(self, method, path, **params):
        try:
            response = self._adapter().request(
                self._url(path), method, params=params or None,
                raise_exc=False,
                timeout=CONF.container_host_failure.api_timeout,
                headers={'OpenStack-API-Version':
                         'container %s' % API_VERSION,
                         'Accept': 'application/json'})
        except ks_exc.ClientException as e:
            raise Unavailable(reason=str(e))

        date = response.headers.get('Date')
        if date:
            try:
                self._time = (email.utils.parsedate_to_datetime(date),
                              time.monotonic())
            except (TypeError, ValueError):
                LOG.warning("Zun answered with a Date that is none: %s", date)

        status = response.status_code
        if status < 300:
            if status == HTTPStatus.NO_CONTENT:
                return None
            try:
                return response.json()
            except ValueError:
                raise Unavailable(reason='an answer that is not JSON')
        error = _error(response)
        reason = '%s %s: HTTP %d %s' % (
            method, path, status, error.get('detail') or error.get('title') or
            '')
        if status == HTTPStatus.NOT_FOUND:
            raise exception.NotFound(reason)
        if status == HTTPStatus.CONFLICT:
            retry_after = error.get('retry_after')
            raise Refused(code=error.get('code'), reason=reason,
                          retry_after=retry_after if isinstance(
                              retry_after, int) else None)
        if status >= 500 or status in (HTTPStatus.UNAUTHORIZED,
                                       HTTPStatus.REQUEST_TIMEOUT,
                                       HTTPStatus.TOO_MANY_REQUESTS):
            raise Unavailable(reason=reason)
        raise Rejected(reason=reason)

    def _pages(self, path, key, **params):
        """All pages. One may be empty and still not be the last."""
        while True:
            body = self._request('GET', path, **params)
            yield body.get(key) or []
            following = body.get('next')
            if not following:
                return
            # Of the link only what is asked counts: its host may be one
            # that is reached from elsewhere.
            asked = dict(parse.parse_qsl(parse.urlsplit(following).query))
            if not asked.get('marker') or (
                    asked['marker'] == params.get('marker')):
                raise Unavailable(reason='%s does not end' % path)
            params = asked

    def _list(self, path, key, **params):
        return [found for page in self._pages(path, key, **params)
                for found in page]

    def _services(self, host):
        return [service for service in self._list('/v1/services', 'services')
                if service.get('host') == host and
                service.get('binary') == 'zun-compute']

    def find_compute_service(self, host):
        if not self._services(host):
            raise exception.ComputeNotFoundByName(compute_name=host)

    def is_host_fenced(self, host):
        """Whether the host was declared off, and not heard of since."""
        services = self._services(host)
        return bool(services) and all(
            service.get('fenced') is True for service in services)

    def labelled(self, resource_type, host, label):
        """What carries a label on a host, whatever the label's value."""
        plural = RESOURCES[resource_type]
        return self._list('/v1/%s' % plural, plural, all_projects='1',
                          host=host, labels=label)

    def is_on_host(self, resource_type, host, uuid):
        plural = RESOURCES[resource_type]
        return any(found['uuid'] == uuid for found in self._list(
            '/v1/%s' % plural, plural, all_projects='1', host=host))

    def _evacuate_path(self, resource_type, uuid):
        return '/v1/%s/%s/evacuate' % (RESOURCES[resource_type], uuid)

    def evacuate(self, resource_type, uuid):
        """Ask for a move; of one that is under way, get its record."""
        return self._request('POST', self._evacuate_path(resource_type, uuid))

    def abandon(self, resource_type, uuid):
        return self._request('DELETE',
                             self._evacuate_path(resource_type, uuid))

    def moves(self, source_host, since):
        """The newest move of each container and capsule from a host.

        Zun keeps every move there ever was, so those from before a time are
        not looked for. Some of them may be returned all the same.
        """
        newest = {}
        for page in self._pages('/v1/moves', 'moves', source_host=source_host,
                                sort_key='created_at', sort_dir='desc',
                                limit=MOVES_PER_PAGE):
            for move in page:
                newest.setdefault(move['resource_uuid'], move)
            if page and parse_time(page[-1]['created_at']) < since:
                break
        return newest
