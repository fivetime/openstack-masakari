# Copyright 2016 NTT DATA
# All Rights Reserved.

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

"""
Unit Tests for host failure TaskFlow
"""
import copy
import datetime
from unittest import mock

import ddt
from oslo_utils import timeutils

from masakari.compute import nova
from masakari import conf
from masakari import context
from masakari.engine.drivers.taskflow import host_failure
from masakari.engine import manager
from masakari import exception
from masakari import objects
from masakari.objects import fields
from masakari.objects import vmove as vmove_obj
from masakari.tests.unit import base
from masakari.tests.unit import fakes
from masakari.tests import uuidsentinel as uuids

CONF = conf.CONF


@ddt.ddt
@mock.patch.object(nova.API, "enable_disable_service")
@mock.patch.object(nova.API, "lock_server")
@mock.patch.object(nova.API, "unlock_server")
class HostFailureTestCase(base.TestCase):

    def setUp(self):
        super(HostFailureTestCase, self).setUp()
        self.ctxt = context.get_admin_context()
        # overriding 'wait_period_after_evacuation' and
        # 'wait_period_after_service_update' to 2 seconds to
        # reduce the wait period.
        self.override_config("wait_period_after_evacuation", 2)
        self.override_config("wait_period_after_service_update", 2)
        self.override_config("evacuate_all_instances", False, "host_failure")
        self.instance_host = "fake-host"
        self.notification_uuid = uuids.notification
        self.novaclient = nova.API()
        self.fake_client = fakes.FakeNovaClient()
        self.disabled_reason = CONF.host_failure.service_disable_reason

    def _verify_instance_evacuated(self):

        all_vmoves = objects.VMoveList.get_all_vmoves(
            self.ctxt, self.notification_uuid)

        for vmove in all_vmoves:
            instance = self.novaclient.get_server(self.ctxt,
                                                  vmove.instance_uuid)

            if getattr(instance, 'OS-EXT-STS:vm_state') in \
                    ['active', 'stopped', 'error']:
                self.assertIn(getattr(instance, 'OS-EXT-STS:vm_state'),
                              ['active', 'stopped', 'error'])
            else:
                if getattr(instance, 'OS-EXT-STS:vm_state') == 'resized' and \
                        getattr(instance, 'OS-EXT-STS:power_state') != 4:
                    self.assertEqual('active',
                                     getattr(instance, 'OS-EXT-STS:vm_state'))
                else:
                    self.assertEqual('stopped',
                                     getattr(instance, 'OS-EXT-STS:vm_state'))

            if CONF.host_failure.ignore_instances_in_error_state and getattr(
                    instance, 'OS-EXT-STS:vm_state') == 'error':
                self.assertEqual(
                    self.instance_host, getattr(
                        instance, 'OS-EXT-SRV-ATTR:hypervisor_hostname'))
            else:
                self.assertNotEqual(
                    self.instance_host, getattr(
                        instance, 'OS-EXT-SRV-ATTR:hypervisor_hostname'))

    def _test_disable_compute_service(self, mock_enable_disable):
        task = host_failure.DisableComputeServiceTask(self.ctxt,
                                                      self.novaclient)
        task.execute(self.instance_host)

        mock_enable_disable.assert_called_once_with(
            self.ctxt, self.instance_host, reason=self.disabled_reason)

    @mock.patch.object(nova.API, "is_compute_service_forced_down")
    def test_disable_compute_service_needs_forced_down(
            self, mock_forced_down, mock_unlock, mock_lock,
            mock_enable_disable):
        # Nothing has proved that the host is fenced: no step of the
        # recovery may run, not even the one that disables the service.
        self.override_config("require_forced_down", True, "host_failure")
        mock_forced_down.return_value = False
        task = host_failure.DisableComputeServiceTask(self.ctxt,
                                                      self.novaclient)

        self.assertRaises(exception.HostRecoveryFailureException,
                          task.execute, self.instance_host)

        mock_forced_down.assert_called_once_with(self.ctxt,
                                                 self.instance_host)
        mock_enable_disable.assert_not_called()

    @mock.patch.object(nova.API, "is_compute_service_forced_down")
    def test_disable_compute_service_of_forced_down_host(
            self, mock_forced_down, mock_unlock, mock_lock,
            mock_enable_disable):
        self.override_config("require_forced_down", True, "host_failure")
        mock_forced_down.return_value = True

        self._test_disable_compute_service(mock_enable_disable)

    @mock.patch.object(nova.API, "is_compute_service_forced_down")
    def test_forced_down_is_not_asked_by_default(
            self, mock_forced_down, mock_unlock, mock_lock,
            mock_enable_disable):
        self._test_disable_compute_service(mock_enable_disable)

        mock_forced_down.assert_not_called()

    @mock.patch.object(nova.API, "evacuate_instance")
    @mock.patch.object(nova.API, "is_compute_service_forced_down")
    def test_evacuate_instances_needs_forced_down(
            self, mock_forced_down, mock_evacuate, mock_unlock, mock_lock,
            mock_enable_disable):
        # The tasks of a flow are configurable, so the task that evacuates
        # asks for itself.
        self.override_config("require_forced_down", True, "host_failure")
        mock_forced_down.return_value = False
        task = host_failure.EvacuateInstancesTask(
            self.ctxt, self.novaclient,
            update_host_method=manager.update_host_method)

        self.assertRaises(exception.HostRecoveryFailureException,
                          task.execute, self.instance_host,
                          self.notification_uuid)

        mock_evacuate.assert_not_called()

    def _test_instance_list(self, instances_evacuation_count):
        task = host_failure.PrepareHAEnabledInstancesTask(self.ctxt,
                                                          self.novaclient)
        task.execute(self.instance_host, self.notification_uuid)

        all_vmoves = objects.VMoveList.get_all_vmoves(
            self.ctxt,
            self.notification_uuid)

        for vmove in all_vmoves:
            instance = self.novaclient.get_server(self.ctxt,
                                                  vmove.instance_uuid)
            if CONF.host_failure.ignore_instances_in_error_state:
                self.assertNotEqual("error",
                                    getattr(instance, "OS-EXT-STS:vm_state"))
            if not CONF.host_failure.evacuate_all_instances:
                ha_enabled_key = (CONF.host_failure
                                      .ha_enabled_instance_metadata_key)
                self.assertTrue(instance.metadata.get(ha_enabled_key, False))

        self.assertEqual(instances_evacuation_count, len(all_vmoves))

    def _evacuate_instances(self, mock_enable_disable, reserved_host=None):
        task = host_failure.EvacuateInstancesTask(
            self.ctxt, self.novaclient,
            update_host_method=manager.update_host_method)

        if reserved_host:
            task.execute(self.instance_host,
                         self.notification_uuid,
                         reserved_host=reserved_host)

            self.assertTrue(mock_enable_disable.called)
        else:
            task.execute(
                self.instance_host, self.notification_uuid)

        # make sure instance is active and has different host
        self._verify_instance_evacuated()

    @mock.patch.object(nova.API, "get_server")
    @mock.patch.object(nova.API, "evacuate_instance")
    @mock.patch('masakari.engine.drivers.taskflow.host_failure.LOG')
    def test_instance_evacute_error(self, _mock_log, _mock_evacuate,
            _mock_get, mock_unlock, mock_lock, mock_enable_disable):
        task = host_failure.EvacuateInstancesTask(
            self.ctxt, self.novaclient,
            update_host_method=manager.update_host_method)

        def get_fake_server(server, status):
            fake_server = copy.deepcopy(server)
            setattr(fake_server, 'OS-EXT-SRV-ATTR:hypervisor_hostname',
                    self.instance_host)
            setattr(fake_server, 'OS-EXT-STS:vm_state', status)

            return fake_server

        fake_instance = self.fake_client.servers.create(
            id=uuids.instance, host=self.instance_host, ha_enabled=True)

        vmove = vmove_obj.VMove(context=self.ctxt)
        vmove.instance_uuid = fake_instance.id
        vmove.instance_name = fake_instance.name
        vmove.notification_uuid = self.notification_uuid
        vmove.source_host = self.instance_host
        vmove.status = fields.VMoveStatus.PENDING
        vmove.type = fields.VMoveType.EVACUATION
        vmove.create()

        _mock_get.side_effect = [
            get_fake_server(fake_instance, 'active'),
            get_fake_server(fake_instance, 'error'),
        ]
        task._evacuate_and_confirm(self.ctxt, vmove)
        self.assertEqual(fields.VMoveStatus.FAILED, vmove.status)

    @mock.patch.object(nova.API, "get_server")
    @mock.patch('masakari.engine.drivers.taskflow.host_failure.LOG')
    def test_evacuate_get_server_failure_marks_vmove_failed(
            self, _mock_log, _mock_get, mock_unlock, mock_lock,
            mock_enable_disable):
        # LP#2158101: get_server at the top of _evacuate_and_confirm (outside
        # try/except in the buggy code) raised DiscoveryFailure, the
        # greenpool thread died silently and the vmove stayed PENDING. The
        # fix wraps the get_server call in the try/except so the vmove is
        # marked FAILED.
        task = host_failure.EvacuateInstancesTask(
            self.ctxt, self.novaclient,
            update_host_method=manager.update_host_method)

        vmove = vmove_obj.VMove(context=self.ctxt)
        vmove.instance_uuid = uuids.instance
        vmove.instance_name = 'fake'
        vmove.notification_uuid = self.notification_uuid
        vmove.source_host = self.instance_host
        vmove.status = fields.VMoveStatus.PENDING
        vmove.type = fields.VMoveType.EVACUATION
        vmove.create()

        _mock_get.side_effect = exception.MasakariException(reason="boom")
        task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(fields.VMoveStatus.FAILED, vmove.status)
        _mock_log.warning.assert_called()
        # instance was never fetched, so lock/unlock must not be called
        self.assertFalse(mock_lock.called)
        self.assertFalse(mock_unlock.called)

    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_evacuate_unlock_failure_does_not_escape(
            self, _mock_notify, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        # LP#2158101 variant: unlock_server in the finally block raised Nova
        # 500, the exception was swallowed by greenpool.spawn_n and the VM was
        # left locked. The fix wraps unlock_server in its own try/except so
        # the failure is logged, not propagated, and the vmove stays
        # SUCCEEDED (evacuation itself succeeded).
        _mock_novaclient.return_value = self.fake_client

        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host, ha_enabled=True)
        self._test_instance_list(1)

        mock_unlock.side_effect = exception.MasakariException(reason="500")

        # Should NOT raise: unlock failure is caught, not propagated.
        self._evacuate_instances(mock_enable_disable)

        self.assertTrue(mock_unlock.called)
        _mock_notify.assert_has_calls([
            mock.call('Evacuation process completed!', 1.0)
        ])

    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_host_failure_flow_for_auto_recovery(
            self, _mock_notify, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        _mock_novaclient.return_value = self.fake_client
        self.override_config("evacuate_all_instances",
                             True, "host_failure")

        # create test data
        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host,
            ha_enabled=True)
        self.fake_client.servers.create(
            id=uuids.server_2, host=self.instance_host)

        # execute DisableComputeServiceTask
        self._test_disable_compute_service(mock_enable_disable)

        # execute PrepareHAEnabledInstancesTask
        self._test_instance_list(2)

        # execute EvacuateInstancesTask
        self._evacuate_instances(mock_enable_disable)

        sorted_uuids = sorted([uuids.server_1, uuids.server_2])
        # verify progress details
        _mock_notify.assert_has_calls([
            mock.call("Disabling compute service on host: 'fake-host'"),
            mock.call("Disabled compute service on host: 'fake-host'", 1.0),
            mock.call('Preparing instances for evacuation'),
            mock.call("Total instances running on failed host 'fake-host' is 2"
                      "", 0.3),
            mock.call("Total HA Enabled instances count: '1'", 0.6),
            mock.call("Total Non-HA Enabled instances count: '1'", 0.7),
            mock.call("All instances (HA Enabled/Non-HA Enabled) should be "
                      "considered for evacuation. Total count is: '2'", 0.8),
            mock.call(f"Instances to be evacuated are: "
                      f"'{uuids.server_1},{uuids.server_2}'", 1.0),
            mock.call(f"Start evacuation of instances from failed host "
                      f"'fake-host', instance uuids are: "
                      f"'{uuids.server_2},{uuids.server_1}'"),
            mock.call(f"Evacuation of instance started: '{uuids.server_2}'",
                      0.5),
            mock.call(f"Evacuation of instance started: '{uuids.server_1}'",
                      0.5),
            mock.call(f"Successfully evacuate instances "
                      f"'{sorted_uuids[0]},{sorted_uuids[1]}' from host "
                      f"'fake-host'", 0.7),
            mock.call('Evacuation process completed!', 1.0)
        ])

    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_host_failure_flow_for_auto_recovery_custom_ha_key(
            self, _mock_notify, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        _mock_novaclient.return_value = self.fake_client
        self.override_config("evacuate_all_instances",
                             False, "host_failure")

        ha_enabled_key = 'Ensure-My-HA'

        self.override_config('ha_enabled_instance_metadata_key',
                             ha_enabled_key, 'host_failure')

        # create test data
        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host,
            ha_enabled=True)
        self.fake_client.servers.create(
            id=uuids.server_2, host=self.instance_host,
            ha_enabled=True,
            ha_enabled_key=ha_enabled_key)

        # execute DisableComputeServiceTask
        self._test_disable_compute_service(mock_enable_disable)

        # execute PrepareHAEnabledInstancesTask
        self._test_instance_list(1)

        # execute EvacuateInstancesTask
        self._evacuate_instances(mock_enable_disable)

        # verify progress details
        _mock_notify.assert_has_calls([
            mock.call("Disabling compute service on host: 'fake-host'"),
            mock.call("Disabled compute service on host: 'fake-host'", 1.0),
            mock.call('Preparing instances for evacuation'),
            mock.call("Total instances running on failed host 'fake-host' is 2"
                      "", 0.3),
            mock.call("Total HA Enabled instances count: '1'", 0.6),
            mock.call(f"Instances to be evacuated are: '{uuids.server_2}'",
                      1.0),
            mock.call(f"Start evacuation of instances from failed host "
                      f"'fake-host', instance uuids are: '{uuids.server_2}'"),
            mock.call(f"Evacuation of instance started: '{uuids.server_2}'",
                      0.5),
            mock.call(f"Successfully evacuate instances '{uuids.server_2}' "
                      f"from host 'fake-host'", 0.7),
            mock.call('Evacuation process completed!', 1.0)
        ])

    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_host_failure_flow_for_reserved_host_recovery(
            self, _mock_notify, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        _mock_novaclient.return_value = self.fake_client
        self.override_config("evacuate_all_instances",
                             True, "host_failure")
        self.override_config("add_reserved_host_to_aggregate",
                             True, "host_failure")

        # create test data
        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host,
            ha_enabled=True)
        self.fake_client.servers.create(
            id=uuids.server_2, host=self.instance_host)
        reserved_host = fakes.create_fake_host(
            name="fake-reserved-host",
            reserved=True)
        self.fake_client.aggregates.create(
            id=uuids.aggregate_1, name='fake_agg',
            hosts=[self.instance_host])

        # execute DisableComputeServiceTask
        self._test_disable_compute_service(mock_enable_disable)

        # execute PrepareHAEnabledInstancesTask
        self._test_instance_list(2)

        # execute EvacuateInstancesTask
        with mock.patch.object(manager, "update_host_method") as mock_save:
            self._evacuate_instances(
                mock_enable_disable,
                reserved_host=reserved_host.name)
            self.assertEqual(1, mock_save.call_count)
            self.assertIn(
                reserved_host.name,
                self.fake_client.aggregates.get(uuids.aggregate_1).hosts)

        sorted_uuids = sorted([uuids.server_1, uuids.server_2])
        # verify progress details
        _mock_notify.assert_has_calls([
            mock.call("Disabling compute service on host: 'fake-host'"),
            mock.call("Disabled compute service on host: 'fake-host'", 1.0),
            mock.call('Preparing instances for evacuation'),
            mock.call("Total instances running on failed host 'fake-host' is "
                      "2", 0.3),
            mock.call("Total HA Enabled instances count: '1'", 0.6),
            mock.call("Total Non-HA Enabled instances count: '1'", 0.7),
            mock.call("All instances (HA Enabled/Non-HA Enabled) should be "
                      "considered for evacuation. Total count is: '2'", 0.8),
            mock.call(f"Instances to be evacuated are: "
                      f"'{uuids.server_1},{uuids.server_2}'", 1.0),
            mock.call(f"Start evacuation of instances from failed host "
                      f"'fake-host', instance uuids are: "
                      f"'{uuids.server_2},{uuids.server_1}'"),
            mock.call("Enabling reserved host: 'fake-reserved-host'", 0.1),
            mock.call('Add host fake-reserved-host to aggregate fake_agg',
                      0.2),
            mock.call('Added host fake-reserved-host to aggregate fake_agg',
                      0.3),
            mock.call(f"Evacuation of instance started: '{uuids.server_2}'",
                      0.5),
            mock.call(f"Evacuation of instance started: '{uuids.server_1}'",
                      0.5),
            mock.call(f"Successfully evacuate instances "
                      f"'{sorted_uuids[0]},{sorted_uuids[1]}' from host "
                      f"'fake-host'", 0.7),
            mock.call('Evacuation process completed!', 1.0)
        ])

    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_host_failure_flow_for_multiple_aggregates(
            self, _mock_notify, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        _mock_novaclient.return_value = self.fake_client
        self.override_config("evacuate_all_instances",
                             True, "host_failure")
        self.override_config("add_reserved_host_to_aggregate",
                             True, "host_failure")

        # create test data
        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host,
            ha_enabled=True)
        self.fake_client.servers.create(
            id=uuids.server_2, host=self.instance_host)
        reserved_host = fakes.create_fake_host(
            name="fake-reserved-host", reserved=True)
        # Set multiple aggregates to the failure host
        self.fake_client.aggregates.create(
            id=uuids.aggregate_1, name='fake_agg_1',
            hosts=[self.instance_host])
        self.fake_client.aggregates.create(
            id=uuids.aggregate_2, name='fake_agg_2',
            hosts=[self.instance_host])

        # execute DisableComputeServiceTask
        self._test_disable_compute_service(mock_enable_disable)

        # execute PrepareHAEnabledInstancesTask
        self._test_instance_list(2)

        # execute EvacuateInstancesTask
        with mock.patch.object(manager, "update_host_method") as mock_save:
            self._evacuate_instances(
                mock_enable_disable,
                reserved_host=reserved_host.name)
            self.assertEqual(1, mock_save.call_count)
            self.assertIn(
                reserved_host.name,
                self.fake_client.aggregates.get(uuids.aggregate_1).hosts)
            self.assertIn(
                reserved_host.name,
                self.fake_client.aggregates.get(uuids.aggregate_2).hosts)

        sorted_uuids = sorted([uuids.server_1, uuids.server_2])
        # verify progress details
        _mock_notify.assert_has_calls([
            mock.call("Disabling compute service on host: 'fake-host'"),
            mock.call("Disabled compute service on host: 'fake-host'", 1.0),
            mock.call('Preparing instances for evacuation'),
            mock.call("Total instances running on failed host 'fake-host' is 2"
                      "", 0.3),
            mock.call("Total HA Enabled instances count: '1'", 0.6),
            mock.call("Total Non-HA Enabled instances count: '1'", 0.7),
            mock.call("All instances (HA Enabled/Non-HA Enabled) should be "
                      "considered for evacuation. Total count is: '2'", 0.8),
            mock.call(f"Instances to be evacuated are: "
                      f"'{uuids.server_1},{uuids.server_2}'", 1.0),
            mock.call(f"Start evacuation of instances from failed host "
                      f"'fake-host', instance uuids are: "
                      f"'{uuids.server_2},{uuids.server_1}'"),
            mock.call("Enabling reserved host: 'fake-reserved-host'", 0.1),
            mock.call('Add host fake-reserved-host to aggregate fake_agg_1',
                      0.2),
            mock.call('Added host fake-reserved-host to aggregate fake_agg_1',
                      0.3),
            mock.call('Add host fake-reserved-host to aggregate fake_agg_2',
                      0.2),
            mock.call('Added host fake-reserved-host to aggregate fake_agg_2',
                      0.3),
            mock.call(f"Evacuation of instance started: '{uuids.server_2}'",
                      0.5),
            mock.call(f"Evacuation of instance started: '{uuids.server_1}'",
                      0.5),
            mock.call(f"Successfully evacuate instances "
                      f"'{sorted_uuids[0]},{sorted_uuids[1]}' from host "
                      f"'fake-host'", 0.7),
            mock.call('Evacuation process completed!', 1.0)
        ])

    @mock.patch.object(nova.API, 'add_host_to_aggregate')
    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    @mock.patch('masakari.engine.drivers.taskflow.host_failure.LOG')
    def test_host_failure_flow_ignores_conflict_error(
            self, mock_log, _mock_notify, _mock_novaclient, mock_add_host,
            mock_unlock, mock_lock, mock_enable_disable):
        _mock_novaclient.return_value = self.fake_client
        mock_add_host.side_effect = exception.Conflict
        self.override_config("add_reserved_host_to_aggregate",
                             True, "host_failure")

        # create test data
        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host,
            ha_enabled=True)
        reserved_host = fakes.create_fake_host(
            name="fake-reserved-host", reserved=True)
        self.fake_client.aggregates.create(
            id=uuids.aggregate_1, name='fake_agg',
            hosts=[self.instance_host, reserved_host.name])
        expected_msg_format = ("Host '%(reserved_host)s' already has been "
                               "added to aggregate '%(aggregate)s'.") % {
            'reserved_host': 'fake-reserved-host', 'aggregate': 'fake_agg'
        }

        # execute DisableComputeServiceTask
        self._test_disable_compute_service(mock_enable_disable)

        # execute PrepareHAEnabledInstancesTask
        self._test_instance_list(1)

        # execute EvacuateInstancesTask
        with mock.patch.object(manager, "update_host_method") as mock_save:
            self._evacuate_instances(
                mock_enable_disable,
                reserved_host=reserved_host.name)
            self.assertEqual(1, mock_save.call_count)
            self.assertIn(
                reserved_host.name,
                self.fake_client.aggregates.get(uuids.aggregate_1).hosts)
            mock_log.info.assert_any_call(expected_msg_format)

        # verify progress details
        _mock_notify.assert_has_calls([
            mock.call("Disabling compute service on host: 'fake-host'"),
            mock.call("Disabled compute service on host: 'fake-host'", 1.0),
            mock.call('Preparing instances for evacuation'),
            mock.call("Total instances running on failed host 'fake-host' is 1"
                      "", 0.3),
            mock.call("Total HA Enabled instances count: '1'", 0.6),
            mock.call(f"Instances to be evacuated are: '{uuids.server_1}'",
                      1.0),
            mock.call(f"Start evacuation of instances from failed host "
                      f"'fake-host', instance uuids are: '{uuids.server_1}'"),
            mock.call("Enabling reserved host: 'fake-reserved-host'", 0.1),
            mock.call('Add host fake-reserved-host to aggregate fake_agg',
                      0.2),
            mock.call("Host 'fake-reserved-host' already has been added to "
                      "aggregate 'fake_agg'.", 1.0),
            mock.call(f"Evacuation of instance started: '{uuids.server_1}'",
                      0.5),
            mock.call(f"Successfully evacuate instances '{uuids.server_1}' "
                      f"from host 'fake-host'", 0.7),
            mock.call('Evacuation process completed!', 1.0)
        ])

    @ddt.data(('rescued', None, 'stopped'), ('paused', None, 'stopped'),
              ('shelved', None, 'stopped'), ('suspended', None, 'stopped'),
              ('error', None, 'error'), ('resized', 4, 'stopped'),
              ('active', None, 'active'), ('resized', 1, 'active'),
              ('stopped', None, 'stopped'))
    @ddt.unpack
    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_host_failure_flow_all_instances(
            self, vm_state, power_state, expected_vm_state, _mock_notify,
            _mock_novaclient, mock_unlock, mock_lock, mock_enable_disable):
        _mock_novaclient.return_value = self.fake_client

        # create ha_enabled test data
        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host,
            vm_state=vm_state,
            power_state=power_state,
            ha_enabled=True)
        self.fake_client.servers.create(
            id=uuids.server_2, host=self.instance_host,
            vm_state=vm_state,
            power_state=power_state,
            ha_enabled=True)

        self._test_instance_list(2)

        # execute EvacuateInstancesTask
        self._evacuate_instances(mock_enable_disable)

        sorted_uuids = sorted([uuids.server_1, uuids.server_2])
        for server_id in sorted_uuids:
            server = self.novaclient.get_server(self.ctxt, server_id)
            self.assertEqual(expected_vm_state,
                             getattr(server, 'OS-EXT-STS:vm_state'))

        # verify progress details
        _mock_notify.assert_has_calls([
            mock.call(f"Start evacuation of instances from failed host "
                      f"'fake-host', instance uuids are: "
                      f"'{uuids.server_2},{uuids.server_1}'"),
            mock.call(f"Evacuation of instance started: '{uuids.server_2}'",
                      0.5),
            mock.call(f"Evacuation of instance started: '{uuids.server_1}'",
                      0.5),
            mock.call(f"Successfully evacuate instances "
                      f"'{sorted_uuids[0]},{sorted_uuids[1]}' from host "
                      f"'fake-host'", 0.7),
            mock.call('Evacuation process completed!', 1.0)
        ])

    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_host_failure_flow_ignore_error_instances(
            self, _mock_notify, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        self.override_config("ignore_instances_in_error_state",
                             True, "host_failure")
        self.override_config("evacuate_all_instances",
                             True, "host_failure")
        _mock_novaclient.return_value = self.fake_client

        # create ha_enabled test data
        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host,
            vm_state='error',
            ha_enabled=True)
        self.fake_client.servers.create(
            id=uuids.server_2, host=self.instance_host,
            vm_state='active',
            ha_enabled=True)

        # execute PrepareHAEnabledInstancesTask
        self._test_instance_list(1)

        # execute EvacuateInstancesTask
        self._evacuate_instances(mock_enable_disable)

        # verify progress details
        _mock_notify.assert_has_calls([
            mock.call('Preparing instances for evacuation'),
            mock.call("Total instances running on failed host 'fake-host' is 2"
                      "", 0.3),
            mock.call(f"Ignoring recovery of HA_Enabled instance "
                      f"'{uuids.server_1}' as it is in 'error' state.", 0.4),
            mock.call("Total HA Enabled instances count: '1'", 0.6),
            mock.call("Total Non-HA Enabled instances count: '0'", 0.7),
            mock.call("All instances (HA Enabled/Non-HA Enabled) should be "
                      "considered for evacuation. Total count is: '1'", 0.8),
            mock.call(f"Instances to be evacuated are: '{uuids.server_2}'",
                      1.0),
            mock.call(f"Start evacuation of instances from failed host "
                      f"'fake-host', instance uuids are: '{uuids.server_2}'"),
            mock.call(f"Evacuation of instance started: '{uuids.server_2}'",
                      0.5),
            mock.call(f"Successfully evacuate instances '{uuids.server_2}' "
                      f"from host 'fake-host'", 0.7),
            mock.call('Evacuation process completed!', 1.0)
        ])

    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_host_failure_flow_ignore_error_instances_raise_skip_host_recovery(
            self, _mock_notify, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        self.override_config("ignore_instances_in_error_state",
                             True, "host_failure")
        self.override_config("evacuate_all_instances",
                             False, "host_failure")
        _mock_novaclient.return_value = self.fake_client

        # create ha_enabled test data
        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host,
            vm_state='error',
            ha_enabled=True)

        # execute PrepareHAEnabledInstancesTask
        task = host_failure.PrepareHAEnabledInstancesTask(self.ctxt,
                                                          self.novaclient)
        self.assertRaises(exception.SkipHostRecoveryException, task.execute,
                          self.instance_host, self.notification_uuid)

        # verify progress details
        _mock_notify.assert_has_calls([
            mock.call('Preparing instances for evacuation'),
            mock.call("Total instances running on failed host 'fake-host' is 1"
                      "", 0.3),
            mock.call(f"Ignoring recovery of HA_Enabled instance "
                      f"'{uuids.server_1}' as it is in 'error' state.", 0.4),
            mock.call("Total HA Enabled instances count: '0'", 0.6),
            mock.call("Skipped host 'fake-host' recovery as no instances needs"
                      " to be evacuated", 1.0)
        ])

    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_host_failure_flow_no_ha_enabled_instances(
            self, _mock_notify, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        _mock_novaclient.return_value = self.fake_client

        # create test data
        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host)
        self.fake_client.servers.create(
            id=uuids.server_2, host=self.instance_host)

        # execute DisableComputeServiceTask
        self._test_disable_compute_service(mock_enable_disable)

        # execute PrepareHAEnabledInstancesTask
        task = host_failure.PrepareHAEnabledInstancesTask(self.ctxt,
                                                          self.novaclient)
        self.assertRaises(exception.SkipHostRecoveryException, task.execute,
                          self.instance_host, self.notification_uuid)

        # verify progress details
        _mock_notify.assert_has_calls([
            mock.call("Disabling compute service on host: 'fake-host'"),
            mock.call("Disabled compute service on host: 'fake-host'", 1.0),
            mock.call('Preparing instances for evacuation'),
            mock.call("Total instances running on failed host 'fake-host' is 2"
                      "", 0.3),
            mock.call("Total HA Enabled instances count: '0'", 0.6),
            mock.call("Skipped host 'fake-host' recovery as no instances needs"
                      " to be evacuated", 1.0)
        ])

    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_host_failure_flow_evacuation_failed(
            self, _mock_notify, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        # overriding 'wait_period_after_power_off' to 2 seconds to reduce the
        # wait period, default is 180 seconds.
        self.override_config("wait_period_after_power_off", 2)
        _mock_novaclient.return_value = self.fake_client

        # create ha_enabled test data
        server = self.fake_client.servers.create(
            id=uuids.server_1, vm_state='active',
            host=self.instance_host,
            ha_enabled=True)

        self._test_instance_list(1)

        def fake_get_server(context, host):
            # assume that while evacuating instance goes into error state
            fake_server = copy.deepcopy(server)
            setattr(fake_server, 'OS-EXT-STS:vm_state', "error")
            return fake_server

        with mock.patch.object(self.novaclient, "get_server", fake_get_server):
            # execute EvacuateInstancesTask
            self.assertRaises(
                exception.HostRecoveryFailureException,
                self._evacuate_instances, mock_enable_disable)

        # verify progress details
        _mock_notify.assert_has_calls([
            mock.call(f"Start evacuation of instances from failed host "
                      f"'fake-host', instance uuids are: '{uuids.server_1}'"),
            mock.call(f"Evacuation of instance started: '{uuids.server_1}'",
                      0.5),
            mock.call(f"Failed to evacuate instances '{uuids.server_1}' from "
                      f"host 'fake-host'", 0.7)
        ])

    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_host_failure_flow_pending_vmove_raises(
            self, _mock_notify, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        # LP#2158101: a vmove left PENDING (silently dropped by greenpool)
        # used to fall through the SUCCEEDED/FAILED completion filters and the
        # notification was marked 'finished' with a VM unaccounted for. The
        # fix raises HostRecoveryFailureException when any vmove is still
        # pending after waitall().
        _mock_novaclient.return_value = self.fake_client
        self.override_config("evacuate_all_instances", True, "host_failure")

        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host, ha_enabled=True)
        self._test_instance_list(1)

        # Simulate the silent-drop: the spawned thread dies before updating
        # the vmove, so it stays PENDING after waitall().
        with mock.patch.object(host_failure.EvacuateInstancesTask,
                               '_evacuate_and_confirm',
                               side_effect=lambda *a, **k: None):
            self.assertRaises(
                exception.HostRecoveryFailureException,
                self._evacuate_instances, mock_enable_disable)

        _mock_notify.assert_has_calls([
            mock.call(f"Instances '{uuids.server_1}' were not evacuated "
                      f"from host 'fake-host': vmove status is still "
                      f"pending", 0.7)
        ], any_order=True)

    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_host_failure_flow_no_instances_on_host(
            self, _mock_notify, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        _mock_novaclient.return_value = self.fake_client
        self.override_config("evacuate_all_instances",
                             True, "host_failure")

        # execute DisableComputeServiceTask
        self._test_disable_compute_service(mock_enable_disable)

        # execute PrepareHAEnabledInstancesTask
        task = host_failure.PrepareHAEnabledInstancesTask(self.ctxt,
                                                          self.novaclient)
        self.assertRaises(exception.SkipHostRecoveryException, task.execute,
                          self.instance_host, self.notification_uuid)

        # verify progress details
        _mock_notify.assert_has_calls([
            mock.call("Disabling compute service on host: 'fake-host'"),
            mock.call("Disabled compute service on host: 'fake-host'", 1.0),
            mock.call('Preparing instances for evacuation'),
            mock.call("Total instances running on failed host 'fake-host' is 0"
                      "", 0.3),
            mock.call("Total HA Enabled instances count: '0'", 0.6),
            mock.call("Total Non-HA Enabled instances count: '0'", 0.7),
            mock.call("All instances (HA Enabled/Non-HA Enabled) should be "
                      "considered for evacuation. Total count is: '0'", 0.8),
            mock.call("Skipped host 'fake-host' recovery as no instances needs"
                      " to be evacuated", 1.0)
        ])

    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_host_failure_flow_for_task_state_not_none(
            self, _mock_notify, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        _mock_novaclient.return_value = self.fake_client

        # create ha_enabled test data
        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host,
            vm_state='active',
            task_state='fake_task_state',
            power_state=None,
            ha_enabled=True)
        self.fake_client.servers.create(
            id=uuids.server_2, host=self.instance_host,
            vm_state='stopped',
            task_state='fake_task_state',
            power_state=None,
            ha_enabled=True)
        self.fake_client.servers.create(
            id=uuids.server_3, host=self.instance_host,
            vm_state='error',
            task_state='fake_task_state',
            power_state=None,
            ha_enabled=True)

        self._test_instance_list(3)

        # execute EvacuateInstancesTask
        self._evacuate_instances(mock_enable_disable)

        sorted_uuids = sorted([uuids.server_1, uuids.server_2, uuids.server_3])
        # verify progress details
        _mock_notify.assert_has_calls([
            mock.call(f"Start evacuation of instances from failed host "
                      f"'fake-host', instance uuids are: "
                      f"'{uuids.server_3},{uuids.server_2},{uuids.server_1}'"),
            mock.call(f"Evacuation of instance started: '{uuids.server_3}'",
                      0.5),
            mock.call(f"Evacuation of instance started: '{uuids.server_2}'",
                      0.5),
            mock.call(f"Evacuation of instance started: '{uuids.server_1}'",
                      0.5),
            mock.call(f"Successfully evacuate instances "
                      f"'{sorted_uuids[0]},{sorted_uuids[1]},"
                      f"{sorted_uuids[2]}' "
                      f"from host 'fake-host'", 0.7),
            mock.call('Evacuation process completed!', 1.0)
        ])

    @mock.patch('masakari.compute.nova.novaclient')
    @mock.patch('masakari.engine.drivers.taskflow.base.MasakariTask.'
                'update_details')
    def test_host_failure_flow_for_RH_recovery(
            self, _mock_notify, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        _mock_novaclient.return_value = self.fake_client
        self.override_config("evacuate_all_instances",
                             True, "host_failure")
        self.override_config("add_reserved_host_to_aggregate",
                             True, "host_failure")

        # create test data
        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host,
            ha_enabled=True)
        self.fake_client.servers.create(
            id=uuids.server_2, host=self.instance_host)
        reserved_host = fakes.create_fake_host(
            name="fake-reserved-host", reserved=True)
        self.fake_client.aggregates.create(
            id=uuids.aggregate_1, name='fake_agg',
            hosts=[self.instance_host])

        # execute DisableComputeServiceTask
        self._test_disable_compute_service(mock_enable_disable)

        # execute PrepareHAEnabledInstancesTask
        self._test_instance_list(2)

        # execute EvacuateInstancesTask
        with mock.patch.object(manager, "update_host_method") as mock_save:
            self._evacuate_instances(
                mock_enable_disable,
                reserved_host=reserved_host.name)
            self.assertEqual(1, mock_save.call_count)
            self.assertIn(
                reserved_host.name,
                self.fake_client.aggregates.get(uuids.aggregate_1).hosts)

        sorted_uuids = sorted([uuids.server_1, uuids.server_2])
        # verify progress details
        _mock_notify.assert_has_calls([
            mock.call("Disabling compute service on host: 'fake-host'"),
            mock.call("Disabled compute service on host: 'fake-host'", 1.0),
            mock.call('Preparing instances for evacuation'),
            mock.call("Total instances running on failed host 'fake-host' is 2"
                      "", 0.3),
            mock.call("Total HA Enabled instances count: '1'", 0.6),
            mock.call("Total Non-HA Enabled instances count: '1'", 0.7),
            mock.call("All instances (HA Enabled/Non-HA Enabled) should be "
                      "considered for evacuation. Total count is: '2'", 0.8),
            mock.call(f"Instances to be evacuated are: "
                      f"'{uuids.server_1},{uuids.server_2}'", 1.0),
            mock.call(f"Start evacuation of instances from failed host "
                      f"'fake-host', instance uuids are: "
                      f"'{uuids.server_2},{uuids.server_1}'"),
            mock.call("Enabling reserved host: 'fake-reserved-host'", 0.1),
            mock.call('Add host fake-reserved-host to aggregate fake_agg',
                      0.2),
            mock.call('Added host fake-reserved-host to aggregate fake_agg',
                      0.3),
            mock.call(f"Evacuation of instance started: '{uuids.server_2}'",
                      0.5),
            mock.call(f"Evacuation of instance started: '{uuids.server_1}'",
                      0.5),
            mock.call(f"Successfully evacuate instances "
                      f"'{sorted_uuids[0]},{sorted_uuids[1]}' from host "
                      f"'fake-host'", 0.7),
            mock.call('Evacuation process completed!', 1.0)
        ])

    @mock.patch('masakari.compute.nova.novaclient')
    def test_host_failure_flow_for_stopped_instances(
            self, _mock_novaclient, mock_unlock, mock_lock,
            mock_enable_disable):
        _mock_novaclient.return_value = self.fake_client

        # create ha_enabled test data
        self.fake_client.servers.create(
            id=uuids.server_1, host=self.instance_host,
            vm_state='stopped',
            task_state=None,
            power_state=None,
            ha_enabled=True)

        self._test_instance_list(1)

        # execute EvacuateInstancesTask
        self._evacuate_instances(mock_enable_disable)

        # If vm_state=stopped and task_state=None, reset_state and stop API
        # will not be called.
        self.assertEqual(0, len(self.fake_client.servers.reset_state_calls))
        self.assertEqual(0, len(self.fake_client.servers.stop_calls))


@mock.patch.object(nova.API, "lock_server")
@mock.patch.object(nova.API, "unlock_server")
@mock.patch('masakari.compute.nova.novaclient')
class EvacuationInProgressTestCase(base.TestCase):
    """An evacuation Nova still runs is waited for, not started again."""

    def setUp(self):
        super(EvacuationInProgressTestCase, self).setUp()
        self.ctxt = context.get_admin_context()
        self.override_config("wait_period_after_evacuation", 2)
        self.override_config("evacuation_in_progress_timeout", 600)
        self.source = "fake-host"
        self.target = "fake-host-1"
        self.novaclient = nova.API()
        self.fake_client = fakes.FakeNovaClient()
        self.task = host_failure.EvacuateInstancesTask(
            self.ctxt, self.novaclient,
            update_host_method=manager.update_host_method)

    def _ago(self, seconds):
        return (timeutils.utcnow() - datetime.timedelta(
            seconds=seconds)).isoformat()

    def _vmove(self, instance_uuid):
        vmove = vmove_obj.VMove(context=self.ctxt)
        vmove.instance_uuid = instance_uuid
        vmove.instance_name = 'fake_instance'
        vmove.notification_uuid = uuids.notification
        vmove.source_host = self.source
        vmove.status = fields.VMoveStatus.PENDING
        vmove.type = fields.VMoveType.EVACUATION
        vmove.create()
        return vmove

    def _rebuilding(self, vm_state='active'):
        return self.fake_client.servers.create(
            id=uuids.instance, host=self.source, vm_state=vm_state,
            task_state='rebuilding', ha_enabled=True)

    def _finish_after(self, server, polls, status='done', migration=None):
        """Let Nova finish the evacuation after a few polls."""
        real_get = self.fake_client.servers.get
        if migration is None:
            migration = self.fake_client.migrations.list(
                instance_uuid=server.id)[-1]
        count = {'polls': 0}

        def get(id):
            count['polls'] += 1
            if count['polls'] > polls:
                migration.status = status
                setattr(server, 'OS-EXT-STS:task_state', None)
                if status == 'done':
                    setattr(server, 'OS-EXT-SRV-ATTR:hypervisor_hostname',
                            self.target)
                    setattr(server, 'OS-EXT-STS:vm_state', 'active')
                else:
                    setattr(server, 'OS-EXT-STS:vm_state', 'error')
            return real_get(id)
        self.fake_client.servers.get = get

    def test_running_evacuation_is_waited_for(
            self, mock_novaclient, mock_unlock, mock_lock):
        mock_novaclient.return_value = self.fake_client
        server = self._rebuilding()
        self.fake_client.migrations.create(
            1, server.id, 'pre-migrating', self._ago(30))
        self._finish_after(server, polls=3)
        vmove = self._vmove(server.id)

        self.task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(fields.VMoveStatus.SUCCEEDED, vmove.status)
        self.assertEqual(self.target, vmove.dest_host)
        self.assertEqual([], self.fake_client.servers.evacuate_calls)
        self.assertEqual([], self.fake_client.servers.reset_state_calls)

    def test_a_rerun_after_a_timeout_does_not_evacuate_again(
            self, mock_novaclient, mock_unlock, mock_lock):
        # The first run starts an evacuation Nova does not finish within
        # wait_period_after_evacuation, the second processes the same
        # notification again while Nova is still at it.
        mock_novaclient.return_value = self.fake_client
        server = self.fake_client.servers.create(
            id=uuids.instance, host=self.source, vm_state='active',
            ha_enabled=True)

        def slow_evacuate(uuid, host=None):
            self.fake_client.servers.evacuate_calls.append((uuid, host))
            setattr(server, 'OS-EXT-STS:task_state', 'rebuilding')
            self.fake_client.migrations.create(
                1, uuid, 'pre-migrating', self._ago(0))
        self.fake_client.servers.evacuate = slow_evacuate

        first = self._vmove(server.id)
        self.task._evacuate_and_confirm(self.ctxt, first)
        self.assertEqual(fields.VMoveStatus.FAILED, first.status)

        second = self._vmove(server.id)
        self.task._evacuate_and_confirm(self.ctxt, second)

        self.assertEqual(fields.VMoveStatus.FAILED, second.status)
        self.assertEqual(1, len(self.fake_client.servers.evacuate_calls))
        self.assertEqual([], self.fake_client.servers.reset_state_calls)

    def test_a_failure_nova_reports_while_waiting_is_a_failure(
            self, mock_novaclient, mock_unlock, mock_lock):
        mock_novaclient.return_value = self.fake_client
        server = self._rebuilding()
        self.fake_client.migrations.create(
            1, server.id, 'pre-migrating', self._ago(30))
        self._finish_after(server, polls=2, status='failed')
        vmove = self._vmove(server.id)

        self.task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(fields.VMoveStatus.FAILED, vmove.status)
        self.assertEqual([], self.fake_client.servers.evacuate_calls)

    def test_an_evacuation_older_than_the_limit_is_taken_as_dead(
            self, mock_novaclient, mock_unlock, mock_lock):
        # The destination compute died: the migration stays pre-migrating
        # and the instance rebuilding for ever. Evacuate again, as before.
        mock_novaclient.return_value = self.fake_client
        server = self._rebuilding()
        self.fake_client.migrations.create(
            1, server.id, 'pre-migrating', self._ago(601))
        vmove = self._vmove(server.id)

        self.task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(fields.VMoveStatus.SUCCEEDED, vmove.status)
        self.assertEqual(1, len(self.fake_client.servers.reset_state_calls))
        self.assertEqual(1, len(self.fake_client.servers.evacuate_calls))

    def test_an_errored_instance_without_a_running_evacuation(
            self, mock_novaclient, mock_unlock, mock_lock):
        # A failed earlier evacuation leaves vm_state error and nothing
        # running: recover it as before, by evacuating it again.
        mock_novaclient.return_value = self.fake_client
        server = self.fake_client.servers.create(
            id=uuids.instance, host=self.source, vm_state='error',
            ha_enabled=True)
        self.fake_client.migrations.create(
            1, server.id, 'failed', self._ago(30))
        vmove = self._vmove(server.id)

        self.task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(fields.VMoveStatus.SUCCEEDED, vmove.status)
        self.assertEqual(1, len(self.fake_client.servers.evacuate_calls))

    def test_zero_never_waits(
            self, mock_novaclient, mock_unlock, mock_lock):
        self.override_config("evacuation_in_progress_timeout", 0)
        mock_novaclient.return_value = self.fake_client
        server = self._rebuilding()
        self.fake_client.migrations.create(
            1, server.id, 'pre-migrating', self._ago(30))
        vmove = self._vmove(server.id)

        self.task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(1, len(self.fake_client.servers.reset_state_calls))
        self.assertEqual(1, len(self.fake_client.servers.evacuate_calls))

    def test_a_dead_destination_is_a_dead_evacuation(
            self, mock_novaclient, mock_unlock, mock_lock):
        mock_novaclient.return_value = self.fake_client
        server = self._rebuilding()
        self.fake_client.services.create(
            1, host='dead-dest', binary='nova-compute', state='down')
        self.fake_client.migrations.create(
            1, server.id, 'pre-migrating', self._ago(30),
            dest_compute='dead-dest')
        vmove = self._vmove(server.id)

        self.task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(1, len(self.fake_client.servers.reset_state_calls))
        self.assertEqual(1, len(self.fake_client.servers.evacuate_calls))

    def test_a_live_destination_is_waited_for(
            self, mock_novaclient, mock_unlock, mock_lock):
        mock_novaclient.return_value = self.fake_client
        server = self._rebuilding()
        self.fake_client.services.create(
            1, host=self.target, binary='nova-compute', state='up')
        self.fake_client.migrations.create(
            1, server.id, 'pre-migrating', self._ago(30),
            dest_compute=self.target)
        self._finish_after(server, polls=2)
        vmove = self._vmove(server.id)

        self.task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(fields.VMoveStatus.SUCCEEDED, vmove.status)
        self.assertEqual([], self.fake_client.servers.evacuate_calls)

    def test_a_refused_duplicate_does_not_end_the_running_evacuation(
            self, mock_novaclient, mock_unlock, mock_lock):
        # The destination refused a second evacuation of the instance it is
        # evacuating and marked only that one's migration failed: the newest
        # migration is failed while the older one still runs.
        mock_novaclient.return_value = self.fake_client
        server = self._rebuilding()
        self.fake_client.services.create(
            1, host=self.target, binary='nova-compute', state='up')
        running = self.fake_client.migrations.create(
            1, server.id, 'pre-migrating', self._ago(60),
            dest_compute=self.target)
        self.fake_client.migrations.create(
            2, server.id, 'failed', self._ago(30), dest_compute=self.target)
        self._finish_after(server, polls=3, migration=running)
        vmove = self._vmove(server.id)

        self.task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(fields.VMoveStatus.SUCCEEDED, vmove.status)
        self.assertEqual(self.target, vmove.dest_host)
        self.assertEqual([], self.fake_client.servers.evacuate_calls)
        self.assertEqual([], self.fake_client.servers.reset_state_calls)

    def test_an_older_running_evacuation_that_fails_is_a_failure(
            self, mock_novaclient, mock_unlock, mock_lock):
        mock_novaclient.return_value = self.fake_client
        server = self._rebuilding()
        running = self.fake_client.migrations.create(
            1, server.id, 'pre-migrating', self._ago(60))
        self.fake_client.migrations.create(
            2, server.id, 'failed', self._ago(30))
        self._finish_after(server, polls=2, status='failed',
                           migration=running)
        vmove = self._vmove(server.id)

        self.task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(fields.VMoveStatus.FAILED, vmove.status)
        self.assertEqual([], self.fake_client.servers.evacuate_calls)
        self.assertEqual([], self.fake_client.servers.reset_state_calls)

    def test_a_live_evacuation_behind_a_dead_one_is_waited_for(
            self, mock_novaclient, mock_unlock, mock_lock):
        # The newest running migration's destination is down, an older one
        # to a live destination still runs.
        mock_novaclient.return_value = self.fake_client
        server = self._rebuilding()
        self.fake_client.services.create(
            1, host='dead-dest', binary='nova-compute', state='down')
        self.fake_client.services.create(
            2, host=self.target, binary='nova-compute', state='up')
        running = self.fake_client.migrations.create(
            1, server.id, 'pre-migrating', self._ago(60),
            dest_compute=self.target)
        self.fake_client.migrations.create(
            2, server.id, 'pre-migrating', self._ago(30),
            dest_compute='dead-dest')
        self._finish_after(server, polls=2, migration=running)
        vmove = self._vmove(server.id)

        self.task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(fields.VMoveStatus.SUCCEEDED, vmove.status)
        self.assertEqual([], self.fake_client.servers.evacuate_calls)
        self.assertEqual([], self.fake_client.servers.reset_state_calls)

    def test_no_live_evacuation_among_several_is_a_dead_evacuation(
            self, mock_novaclient, mock_unlock, mock_lock):
        mock_novaclient.return_value = self.fake_client
        server = self._rebuilding()
        self.fake_client.services.create(
            1, host='dead-dest', binary='nova-compute', state='down')
        self.fake_client.migrations.create(
            1, server.id, 'pre-migrating', self._ago(601))
        self.fake_client.migrations.create(
            2, server.id, 'pre-migrating', self._ago(60),
            dest_compute='dead-dest')
        self.fake_client.migrations.create(
            3, server.id, 'failed', self._ago(30))
        vmove = self._vmove(server.id)

        self.task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(1, len(self.fake_client.servers.reset_state_calls))
        self.assertEqual(1, len(self.fake_client.servers.evacuate_calls))

    def test_a_running_migration_alone_is_not_a_running_evacuation(
            self, mock_novaclient, mock_unlock, mock_lock):
        # A migration still marked running without the rebuild task state
        # that a running evacuation also has is not waited for.
        mock_novaclient.return_value = self.fake_client
        server = self.fake_client.servers.create(
            id=uuids.instance, host=self.source, vm_state='error',
            ha_enabled=True)
        self.fake_client.migrations.create(
            1, server.id, 'pre-migrating', self._ago(30))
        vmove = self._vmove(server.id)

        self.task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(1, len(self.fake_client.servers.evacuate_calls))

    def test_a_limit_a_second_run_cannot_reach_is_raised(
            self, mock_novaclient, mock_unlock, mock_lock):
        # wait_period_after_evacuation raised to the limit: the second run
        # looks at the evacuation only after 600 + 120 + 180 seconds.
        self.override_config("wait_period_after_evacuation", 600)
        self.override_config("evacuation_in_progress_timeout", 600)
        mock_novaclient.return_value = self.fake_client
        server = self._rebuilding()
        self.fake_client.migrations.create(
            1, server.id, 'pre-migrating', self._ago(700))
        self._finish_after(server, polls=2)
        vmove = self._vmove(server.id)

        self.task._evacuate_and_confirm(self.ctxt, vmove)

        self.assertEqual(fields.VMoveStatus.SUCCEEDED, vmove.status)
        self.assertEqual([], self.fake_client.servers.evacuate_calls)

    def test_the_limit(self, mock_novaclient, mock_unlock, mock_lock):
        self.override_config("wait_period_after_evacuation", 600)
        self.override_config("process_unfinished_notifications_interval",
                             120)
        self.override_config("wait_period_after_service_update", 180)
        limit = host_failure.EvacuateInstancesTask._running_evacuation_limit
        self.override_config("evacuation_in_progress_timeout", 600)
        self.assertEqual(900, limit())
        self.override_config("evacuation_in_progress_timeout", 3600)
        self.assertEqual(3600, limit())
        self.override_config("evacuation_in_progress_timeout", 0)
        self.assertEqual(0, limit())


@mock.patch.object(nova.API, "lock_server")
@mock.patch.object(nova.API, "unlock_server")
@mock.patch('masakari.compute.nova.novaclient')
class RecoveryRetryTestCase(base.TestCase):
    """The second run of a notification whose first run failed."""

    def setUp(self):
        super(RecoveryRetryTestCase, self).setUp()
        self.ctxt = context.get_admin_context()
        self.override_config("wait_period_after_evacuation", 2)
        self.override_config("wait_period_after_power_off", 2)
        self.source = "fake-host"
        self.target = "fake-host-1"
        self.novaclient = nova.API()
        self.fake_client = fakes.FakeNovaClient()
        self.servers = self.fake_client.servers
        self.real_evacuate = self.servers.evacuate

    def _server(self, id, vm_state='active', **kwargs):
        return self.servers.create(id=id, host=self.source,
                                   vm_state=vm_state, ha_enabled=True,
                                   **kwargs)

    def _no_valid_host(self, *ids):
        """Let Nova find no host for some instances."""
        def evacuate(uuid, host=None):
            if uuid not in ids:
                return self.real_evacuate(uuid, host)
            setattr(self.servers.get(uuid), 'OS-EXT-STS:vm_state', 'error')
            raise exception.InstanceEvacuateFailed(instance_uuid=uuid)
        self.servers.evacuate = evacuate

    def _run(self):
        host_failure.PrepareHAEnabledInstancesTask(
            self.ctxt, self.novaclient).execute(
                self.source, uuids.notification)
        host_failure.EvacuateInstancesTask(
            self.ctxt, self.novaclient,
            update_host_method=manager.update_host_method).execute(
                self.source, uuids.notification)

    def _first_run_fails(self, *ids):
        self._no_valid_host(*ids)
        self.assertRaises(exception.HostRecoveryFailureException, self._run)
        self.servers.evacuate = self.real_evacuate

    def _forget_moved(self):
        """Nova lists by host; the fake client lists everything."""
        moved = [s for s in self.servers._servers if getattr(
            s, 'OS-EXT-SRV-ATTR:hypervisor_hostname') != self.source]
        self.servers.list = lambda **kwargs: [
            s for s in self.servers._servers if s not in moved]

    def _vm_state(self, id):
        return getattr(self.servers.get(id), 'OS-EXT-STS:vm_state')

    def test_an_active_instance_ends_active(
            self, mock_novaclient, mock_unlock, mock_lock):
        # The error state is the first run's doing, not the instance's
        # state before the host failed.
        mock_novaclient.return_value = self.fake_client
        self._server(uuids.one)
        self._first_run_fails(uuids.one)
        self.assertEqual('error', self._vm_state(uuids.one))

        self._run()

        self.assertEqual('active', self._vm_state(uuids.one))
        self.assertEqual([], self.servers.stop_calls)
        self.assertEqual([], self.servers.reset_state_calls)

    def test_a_stopped_instance_ends_stopped(
            self, mock_novaclient, mock_unlock, mock_lock):
        # Nova starts what it evacuates in error, so it has to be stopped.
        mock_novaclient.return_value = self.fake_client
        self._server(uuids.one, vm_state='stopped', power_state=4)
        self._first_run_fails(uuids.one)

        self._run()

        self.assertEqual('stopped', self._vm_state(uuids.one))
        self.assertEqual([uuids.one], self.servers.stop_calls)
        self.assertEqual([], self.servers.reset_state_calls)

    def test_a_resized_running_instance_ends_active(
            self, mock_novaclient, mock_unlock, mock_lock):
        mock_novaclient.return_value = self.fake_client
        self._server(uuids.one, vm_state='resized')
        self._first_run_fails(uuids.one)

        self._run()

        self.assertEqual('active', self._vm_state(uuids.one))
        self.assertEqual([], self.servers.stop_calls)

    def test_an_errored_instance_ends_errored(
            self, mock_novaclient, mock_unlock, mock_lock):
        mock_novaclient.return_value = self.fake_client
        self._server(uuids.one, vm_state='error')
        self._first_run_fails(uuids.one)

        self._run()

        self.assertEqual('error', self._vm_state(uuids.one))
        self.assertEqual([uuids.one], self.servers.stop_calls)

    def test_a_third_run_still_knows_the_first_state(
            self, mock_novaclient, mock_unlock, mock_lock):
        # auto_priority runs a second workflow within one run.
        mock_novaclient.return_value = self.fake_client
        self._server(uuids.one)
        self._first_run_fails(uuids.one)
        self._first_run_fails(uuids.one)

        self._run()

        self.assertEqual('active', self._vm_state(uuids.one))

    def test_a_state_changed_in_between_is_the_state(
            self, mock_novaclient, mock_unlock, mock_lock):
        # Somebody reset the instance after the first run.
        mock_novaclient.return_value = self.fake_client
        server = self._server(uuids.one, vm_state='stopped')
        self._first_run_fails(uuids.one)
        setattr(server, 'OS-EXT-STS:vm_state', 'active')

        self._run()

        self.assertEqual('active', self._vm_state(uuids.one))
        self.assertEqual([], self.servers.stop_calls)

    def test_what_the_first_run_left_in_error_is_not_ignored(
            self, mock_novaclient, mock_unlock, mock_lock):
        self.override_config("ignore_instances_in_error_state", True,
                             "host_failure")
        mock_novaclient.return_value = self.fake_client
        self._server(uuids.one)
        self._first_run_fails(uuids.one)

        self._run()

        self.assertEqual('active', self._vm_state(uuids.one))

    def test_a_retry_that_recovers_the_rest_succeeds(
            self, mock_novaclient, mock_unlock, mock_lock):
        mock_novaclient.return_value = self.fake_client
        self._server(uuids.one)
        self._server(uuids.two)
        self._first_run_fails(uuids.two)
        self._forget_moved()

        # Does not raise.
        self._run()

    def test_a_retry_that_fails_again_fails(
            self, mock_novaclient, mock_unlock, mock_lock):
        mock_novaclient.return_value = self.fake_client
        self._server(uuids.one)
        self._server(uuids.two)
        self._first_run_fails(uuids.two)
        self._forget_moved()

        self._first_run_fails(uuids.two)

    def _gone(self, id):
        real_get = self.servers.get

        def get(uuid):
            if uuid == id:
                raise exception.NotFound(reason='deleted')
            return real_get(uuid)
        self.servers.get = get
        self.servers.list = lambda **kwargs: [
            s for s in self.servers._servers if s.id != id]

    def test_an_instance_deleted_since_is_not_a_failure(
            self, mock_novaclient, mock_unlock, mock_lock):
        mock_novaclient.return_value = self.fake_client
        self._server(uuids.one)
        self._server(uuids.two)
        self._first_run_fails(uuids.one, uuids.two)
        self._gone(uuids.one)

        # Does not raise.
        self._run()

    def test_an_instance_that_moved_after_all_is_not_a_failure(
            self, mock_novaclient, mock_unlock, mock_lock):
        # The first run timed out on it and Nova finished it later.
        mock_novaclient.return_value = self.fake_client
        late = self._server(uuids.one)
        self._server(uuids.two)
        self._first_run_fails(uuids.one, uuids.two)
        setattr(late, 'OS-EXT-SRV-ATTR:hypervisor_hostname', self.target)
        setattr(late, 'OS-EXT-STS:vm_state', 'active')
        self._forget_moved()

        # Does not raise.
        self._run()

    def test_an_instance_nova_cannot_tell_about_is_a_failure(
            self, mock_novaclient, mock_unlock, mock_lock):
        mock_novaclient.return_value = self.fake_client
        self._server(uuids.one)
        self._server(uuids.two)
        self._first_run_fails(uuids.one, uuids.two)
        real_get = self.servers.get

        def get(uuid):
            if uuid == uuids.one:
                raise exception.MasakariException(reason='no answer')
            return real_get(uuid)
        self.servers.get = get
        self.servers.list = lambda **kwargs: [real_get(uuids.two)]

        self.assertRaises(exception.HostRecoveryFailureException, self._run)

    def test_an_instance_moved_but_left_running_is_a_failure(
            self, mock_novaclient, mock_unlock, mock_lock):
        # It is on another host and not in error, but was stopped before.
        mock_novaclient.return_value = self.fake_client
        self._server(uuids.one, vm_state='stopped', power_state=4)
        self._first_run_fails(uuids.one)

        def stop(uuid):
            raise exception.MasakariException(reason='no answer')
        self.servers.stop = stop

        self.assertRaises(exception.HostRecoveryFailureException, self._run)
        self.assertEqual('active', self._vm_state(uuids.one))
