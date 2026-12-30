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

"""How the engine and the API treat hosts that run Zun."""

import datetime
from unittest import mock

from oslo_utils import importutils
from oslo_utils import timeutils

from masakari.compute import nova
from masakari.compute import zun
import masakari.conf
from masakari import context
from masakari.engine import container_recovery
from masakari.engine import utils as engine_utils
from masakari import exception
from masakari.ha import api as ha_api
from masakari import objects
from masakari import rpc
from masakari.tests.unit import base
from masakari.tests import uuidsentinel as uuids

CONF = masakari.conf.CONF
RECOVERY = container_recovery.ContainerHostRecovery


class ContainerHostFailureTestCase(base.TestCase):

    def setUp(self):
        super(ContainerHostFailureTestCase, self).setUp()
        rpc.init(CONF)
        self.ctxt = context.get_admin_context()
        self.engine = importutils.import_object(CONF.engine_manager)
        self.notify = self._patch(
            engine_utils, 'notify_about_notification_update')
        self._patch(zun, 'API')
        self.nova = self._patch(nova, 'API')
        self.may_run = self._patch(RECOVERY, 'may_run', return_value=True)
        self.run_ = self._patch(RECOVERY, 'run')
        self.spawn = self._patch(
            importutils.import_module('masakari.utils'), 'spawn_n')
        self.segment = self._segment('container')
        self.host = self._host(self.segment)

    def _patch(self, *args, **kwargs):
        patcher = mock.patch.object(*args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _segment(self, service_type, name='s'):
        segment = objects.FailoverSegment(
            context=self.ctxt, name=name, service_type=service_type,
            recovery_method='auto', enabled=True)
        segment.create()
        return segment

    def _host(self, segment, name='zun-1'):
        host = objects.Host(
            context=self.ctxt, name=name, failover_segment=segment,
            type='t', control_attributes='c', on_maintenance=False,
            reserved=False)
        host.create()
        return host

    def _notification(self, type='COMPUTE_HOST', status='new', host=None,
                      uuid=uuids.notification):
        notification = objects.Notification(
            context=self.ctxt, type=type, status=status,
            generated_time=timeutils.utcnow(),
            source_host_uuid=(host or self.host).uuid,
            notification_uuid=uuid,
            failover_segment_uuid=self.segment.uuid,
            payload={'event': 'STOPPED', 'host_status': 'NORMAL',
                     'cluster_status': 'OFFLINE'})
        notification.create()
        return notification

    def _process(self, notification=None):
        self.engine.process_notification(
            self.ctxt, notification or self._notification())
        found = objects.Notification.get_by_uuid(self.ctxt,
                                                 uuids.notification)
        return found.status, found.message

    def _on_maintenance(self):
        return objects.Host.get_by_uuid(self.ctxt,
                                        self.host.uuid).on_maintenance

    def test_recovered(self):
        self.assertEqual(('finished', None), self._process())
        self.run_.assert_called_once_with()
        self.assertTrue(self._on_maintenance())
        self.nova.assert_not_called()

    def test_nothing_to_recover(self):
        self.run_.side_effect = exception.SkipHostRecoveryException
        self.assertEqual('finished', self._process()[0])

    def test_a_host_that_is_not_fenced_is_left_as_it_is(self):
        self.may_run.return_value = False
        status, message = self._process()
        self.assertEqual('ignored', status)
        self.assertIn('not fenced', message)
        self.run_.assert_not_called()
        self.assertFalse(self._on_maintenance())

    def test_a_failure_for_good_is_not_tried_again(self):
        self.run_.side_effect = exception.HostRecoveryFinalFailureException(
            message='failed to move x')
        self.assertEqual(('failed', 'failed to move x'), self._process())
        self.assertTrue(self._on_maintenance())

    def test_any_other_failure_is_tried_again(self):
        self.run_.side_effect = RuntimeError('database')
        self.assertEqual('error', self._process()[0])

    def test_a_host_that_came_back_may_fail_again(self):
        self.run_.side_effect = exception.HostNotFencedException(message='m')
        self.assertEqual(('failed', 'm'), self._process())
        self.assertFalse(self._on_maintenance())

    def test_what_another_engine_took_is_not_written(self):
        self.run_.side_effect = exception.NotificationTakenOverException
        self.assertEqual('running', self._process()[0])

    def test_other_notifications_are_ignored(self):
        for type, uuid in (('PROCESS', uuids.process), ('VM', uuids.vm)):
            notification = self._notification(type=type, uuid=uuid)
            self.engine.process_notification(self.ctxt, notification)
            self.assertEqual('ignored', objects.Notification.get_by_uuid(
                self.ctxt, uuid).status)
        self.nova.assert_not_called()

    def _take_over(self, age, host=None):
        notification = self._notification(status='running', host=host)
        real = timeutils.utcnow
        notification.claim('running')
        with mock.patch('oslo_utils.timeutils.utcnow',
                        lambda *a, **k: real(*a, **k) +
                        datetime.timedelta(seconds=age)):
            self.engine._take_over_abandoned_notifications(self.ctxt)
        return self.spawn.called

    def test_a_recovery_without_an_engine_is_taken_over(self):
        self.assertTrue(self._take_over(700))
        func, *args = self.spawn.call_args.args

        self.assertTrue(func(*args))

        self.run_.assert_called_once_with()

    def test_a_recovery_with_an_engine_is_not(self):
        self.assertFalse(self._take_over(300))

    def test_nor_is_one_of_a_nova_host(self):
        # Its engine does not show that it is there.
        self.assertFalse(self._take_over(
            700, self._host(self._segment('COMPUTE', 'n'), 'nova-1')))

    def test_a_retry_does_not_hold_up_others(self):
        self._notification(status='error')
        self.engine._process_unfinished_notifications(self.ctxt)
        self.spawn.assert_called_once()
        self.run_.assert_not_called()
        self.run_.side_effect = RuntimeError('database')

        func, *args = self.spawn.call_args.args
        func(*args)

        self.assertEqual('failed', objects.Notification.get_by_uuid(
            self.ctxt, uuids.notification).status)

    def test_no_workflow_details(self):
        shown = self.engine.get_notification_recovery_workflow_details(
            self.ctxt, self._notification())
        self.assertEqual([], shown.recovery_workflow_details)

    def _create_host(self, segment):
        return ha_api.HostAPI().create_host(
            self.ctxt, segment.uuid, {
                'name': 'new', 'type': 't', 'control_attributes': 'c'})

    def test_a_host_is_looked_up_in_zun(self):
        find = zun.API.return_value.find_compute_service
        self._create_host(self.segment)
        find.assert_called_once_with('new')
        self.nova.assert_not_called()

    def test_a_host_zun_does_not_know(self):
        zun.API.return_value.find_compute_service.side_effect = (
            exception.ComputeNotFoundByName(compute_name='new'))
        self.assertRaises(exception.ComputeNotFoundByName,
                          self._create_host, self.segment)

    def test_a_host_of_nova_is_looked_up_in_nova(self):
        self._create_host(self._segment('COMPUTE', 'n'))
        self.nova.return_value.find_compute_service.assert_called_once()
        zun.API.assert_not_called()

    def test_a_segment_of_zun_has_no_reserved_hosts(self):
        api = ha_api.FailoverSegmentAPI()
        self.assertRaises(
            exception.InvalidInput, api.create_segment, self.ctxt,
            {'name': 'x', 'service_type': 'Container',
             'recovery_method': 'reserved_host'})
        self.assertRaises(
            exception.InvalidInput, api.update_segment, self.ctxt,
            self.segment.uuid, {'recovery_method': 'rh_priority'})
        api.update_segment(self.ctxt, self.segment.uuid, {'name': 'y'})

    def test_a_segment_with_hosts_keeps_its_kind(self):
        api = ha_api.FailoverSegmentAPI()
        self.assertRaises(
            exception.Conflict, api.update_segment, self.ctxt,
            self.segment.uuid, {'service_type': 'COMPUTE'})
        empty = self._segment('COMPUTE', 'empty')
        api.update_segment(self.ctxt, empty.uuid,
                           {'service_type': 'container'})
