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

import datetime
from unittest import mock

from keystoneauth1 import exceptions as ks_exc

from masakari.compute import zun
from masakari import context
from masakari import exception
from masakari.tests.unit import base

ZUN = 'http://zun:9517'
DATE = 'Wed, 30 Dec 2026 10:00:00 GMT'


class Response(object):
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self.body = body
        self.headers = headers if headers is not None else {'Date': DATE}

    def json(self):
        if self.body is None:
            raise ValueError('no JSON')
        return self.body


def refusal(code, **more):
    return Response(409, {'errors': [dict(code=code, status=409,
                                          title='t', detail='d', **more)]})


class ZunClientTestCase(base.TestCase):
    def setUp(self):
        super(ZunClientTestCase, self).setUp()
        self.api = zun.API(context.get_admin_context())
        self.client = mock.Mock()
        self.client.get_endpoint.return_value = ZUN + '/v1'
        self.api._client = self.client

    def _answer(self, *responses):
        self.client.request.side_effect = responses

    def _asked(self):
        return [(call.args[1], call.args[0].removeprefix(ZUN),
                 call.kwargs['params'])
                for call in self.client.request.call_args_list]

    @mock.patch('masakari.compute.nova.privileged_session')
    def test_the_endpoint_is_configurable(self, mock_session):
        self.override_config('catalog_info', 'container:zun:internal',
                             'container_host_failure')
        client = zun.API(context.get_admin_context())._adapter()

        self.assertEqual(
            ('container', 'zun', 'internal'),
            (client.service_type, client.service_name, client.interface))
        self.assertIs(mock_session.return_value, client.session)

    def test_the_catalog_may_name_the_version_or_not(self):
        for endpoint in (ZUN, ZUN + '/', ZUN + '/v1', ZUN + '/v1/'):
            self.client.get_endpoint.return_value = endpoint
            self._answer(Response(body={'services': []}))
            self.api.is_host_fenced('h')
            self.assertEqual(ZUN + '/v1/services',
                             self.client.request.call_args.args[0])

    def test_zun_is_not_in_the_catalog(self):
        self.client.get_endpoint.return_value = None
        self.assertRaises(zun.Unavailable, self.api.is_host_fenced, 'h')

    def test_the_version_is_asked_for(self):
        self._answer(Response(body={'services': []}))
        self.api.is_host_fenced('h')

        headers = self.client.request.call_args.kwargs['headers']
        self.assertEqual('container 1.85', headers['OpenStack-API-Version'])

    def _fenced(self, *services):
        self._answer(Response(body={'services': list(services)}))
        return self.api.is_host_fenced('h')

    def test_is_host_fenced(self):
        service = {'host': 'h', 'binary': 'zun-compute', 'fenced': True}
        self.assertTrue(self._fenced(service))
        self.assertFalse(self._fenced(dict(service, fenced=False)))
        self.assertFalse(self._fenced(dict(service, host='other')))
        self.assertFalse(self._fenced())

    def test_forced_down_alone_is_not_fenced(self):
        self.assertFalse(self._fenced(
            {'host': 'h', 'binary': 'zun-compute', 'forced_down': True}))

    def test_find_compute_service(self):
        self._answer(Response(body={'services': [
            {'host': 'h', 'binary': 'zun-compute'}]}), Response(
                body={'services': []}))
        self.api.find_compute_service('h')
        self.assertRaises(exception.ComputeNotFoundByName,
                          self.api.find_compute_service, 'h')

    def test_all_pages_are_read_even_past_an_empty_one(self):
        # Labels are matched after the page was cut.
        link = 'http://inside:9517/v1/capsules?all_projects=1&host=h&' \
               'labels=HA_Enabled&limit=2&marker=%s'
        self._answer(
            Response(body={'capsules': [{'uuid': '1'}], 'next': link % 'a'}),
            Response(body={'capsules': [], 'next': link % 'b'}),
            Response(body={'capsules': [{'uuid': '2'}]}))

        found = self.api.labelled(zun.CAPSULE, 'h', 'HA_Enabled')

        self.assertEqual(['1', '2'], [each['uuid'] for each in found])
        self.assertEqual(
            {'all_projects': '1', 'host': 'h', 'labels': 'HA_Enabled'},
            self._asked()[0][2])
        self.assertEqual(
            ('GET', '/v1/capsules',
             {'all_projects': '1', 'host': 'h', 'labels': 'HA_Enabled',
              'limit': '2', 'marker': 'b'}), self._asked()[2])

    def test_a_listing_that_goes_in_circles_is_given_up(self):
        page = {'capsules': [], 'next': 'http://z/v1/capsules?marker=a'}
        self._answer(Response(body=page), Response(body=page))
        self.assertRaises(zun.Unavailable, self.api.labelled, zun.CAPSULE,
                          'h', 'l')

    def test_a_refusal_carries_its_code(self):
        self._answer(refusal('move.fenced-too-recent', retry_after=37))
        refused = self.assertRaises(zun.Refused, self.api.evacuate,
                                    zun.CONTAINER, 'u')
        self.assertEqual(zun.FENCED_TOO_RECENT, refused.refusal)
        self.assertEqual(37, refused.retry_after)

    def test_a_refusal_without_a_body(self):
        self._answer(Response(409))
        refused = self.assertRaises(zun.Refused, self.api.evacuate,
                                    zun.CONTAINER, 'u')
        self.assertIsNone(refused.refusal)

    def test_errors(self):
        for status, expected in (
                (404, exception.NotFound), (400, zun.Rejected),
                (403, zun.Rejected), (406, zun.Rejected),
                (401, zun.Unavailable), (429, zun.Unavailable),
                (500, zun.Unavailable), (503, zun.Unavailable),
                (200, zun.Unavailable)):
            self._answer(Response(status))
            self.assertRaises(expected, self.api.evacuate, zun.CAPSULE, 'u')

    def test_no_connection(self):
        self._answer(ks_exc.ConnectFailure('no route'))
        self.assertRaises(zun.Unavailable, self.api.moves, 'h',
                          datetime.datetime(2026, 12, 30))

    def test_paths(self):
        self._answer(Response(202, {}), Response(202, {}))
        self.api.evacuate(zun.CONTAINER, 'u')
        self.api.abandon(zun.CAPSULE, 'v')
        self.assertEqual([('POST', '/v1/containers/u/evacuate', None),
                          ('DELETE', '/v1/capsules/v/evacuate', None)],
                         self._asked())

    def test_the_newest_move_counts(self):
        def move(uuid, at):
            return {'uuid': uuid, 'resource_uuid': 'r', 'created_at': at}
        self._answer(Response(body={'moves': [
            move('new', '2026-12-30T10:00:00.5'),
            move('old', '2026-12-29T10:00:00')]}))
        self.assertEqual('new', self.api.moves(
            'h', datetime.datetime(2026, 12, 29))['r']['uuid'])

    def test_old_moves_are_not_read(self):
        # Zun keeps every move, so a host that failed often has many.
        def page(day, more=True):
            return Response(body={
                'moves': [{'uuid': day + at, 'resource_uuid': day + at,
                           'created_at': '2026-12-%sT%s:00:00' % (day, at)}
                          for at in ('10', '08')],
                'next': ('http://inside:9517/v1/moves?source_host=h&'
                         'sort_key=created_at&sort_dir=desc&limit=1&'
                         'marker=%s' % day) if more else None})
        self._answer(page('30'), page('29'), page('28', more=False))

        moves = self.api.moves('h', datetime.datetime(2026, 12, 29, 9))

        # The page on which they get too old is the last that is read.
        self.assertEqual({'3010', '3008', '2910', '2908'}, set(moves))
        self.assertEqual(2, len(self._asked()))
        asked = self._asked()[0][2]
        self.assertEqual(('h', 'created_at', 'desc'), (
            asked['source_host'], asked['sort_key'], asked['sort_dir']))

    @mock.patch('time.monotonic')
    def test_time_is_zuns(self, mock_monotonic):
        mock_monotonic.return_value = 100
        self._answer(Response(body={'moves': []}))
        self.api.moves('h', datetime.datetime(2026, 12, 30))
        mock_monotonic.return_value = 130
        self.assertEqual(datetime.datetime(2026, 12, 30, 10, 0, 30),
                         self.api.now())
