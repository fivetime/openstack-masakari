# Copyright 2016 NTT DATA
# All Rights Reserved.
#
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

import time

from eventlet import greenpool
from oslo_config import cfg
from oslo_log import log as logging
from oslo_service import loopingcall
from oslo_utils import excutils
from oslo_utils import strutils
from oslo_utils import timeutils
from taskflow.patterns import linear_flow
from taskflow import retry

import masakari.conf
from masakari.engine.drivers.taskflow import base
from masakari import exception
from masakari import objects
from masakari.objects import fields
from masakari import utils


CONF = masakari.conf.CONF
LOG = logging.getLogger(__name__)
ACTION = 'instance:evacuate'
# Instance power_state
SHUTDOWN = 4
# Task states of an instance whose rebuild, which is how Nova evacuates, is
# under way.
REBUILD_TASK_STATES = ('rebuilding', 'rebuild_block_device_mapping',
                       'rebuild_spawning')
# Statuses of an evacuation migration that has neither finished nor failed.
EVACUATION_RUNNING = ('accepted', 'pre-migrating', 'migrating')
EVACUATION_FAILED = ('failed', 'error')
TASKFLOW_CONF = cfg.CONF.taskflow_driver_recovery_flows


def _require_forced_down(task, host_name):
    """Refuse to recover a host that nothing has declared fenced."""
    if not CONF.host_failure.require_forced_down:
        return
    if task.novaclient.is_compute_service_forced_down(task.context,
                                                      host_name):
        return

    msg = ("Host '%s' is not forced down in nova, so it may still run its "
           "instances. It is not recovered.") % host_name
    LOG.error(msg)
    task.update_details(msg, 1.0)
    raise exception.HostRecoveryFailureException(message=msg)


def _latest_vmoves(context, notification_uuid):
    """Return the newest vmove of each instance of a notification.

    A notification that failed is processed once more, and that run records
    vmoves of its own next to those of the first.
    """
    latest = {}
    for vmove in objects.VMoveList.get_all_vmoves(context, notification_uuid):
        known = latest.get(vmove.instance_uuid)
        if known is None or vmove.id > known.id:
            latest[vmove.instance_uuid] = vmove
    return latest


class DisableComputeServiceTask(base.MasakariTask):
    def __init__(self, context, novaclient, **kwargs):
        kwargs['requires'] = ["host_name"]
        super(DisableComputeServiceTask, self).__init__(context, novaclient,
                                                        **kwargs)

    def execute(self, host_name):
        _require_forced_down(self, host_name)
        msg = "Disabling compute service on host: '%s'" % host_name
        self.update_details(msg)
        self.novaclient.enable_disable_service(self.context, host_name,
            reason=CONF.host_failure.service_disable_reason)
        # Sleep until nova-compute service is marked as disabled.
        log_msg = ("Sleeping %(wait)s sec before starting recovery "
               "thread until nova recognizes the node down.")
        LOG.info(log_msg, {'wait': CONF.wait_period_after_service_update})
        time.sleep(CONF.wait_period_after_service_update)
        msg = "Disabled compute service on host: '%s'" % host_name
        self.update_details(msg, 1.0)


class PrepareHAEnabledInstancesTask(base.MasakariTask):
    """Get all HA_Enabled instances."""

    def __init__(self, context, novaclient, **kwargs):
        kwargs['requires'] = ["host_name", "notification_uuid"]
        super(PrepareHAEnabledInstancesTask, self).__init__(context,
                                                            novaclient,
                                                            **kwargs)

    def execute(self, host_name, notification_uuid):
        earlier_vmoves = _latest_vmoves(self.context, notification_uuid)

        def _original_vm_state(instance):
            """The state an earlier run found the instance in, if any.

            An evacuation that failed, and Masakari itself to be able to
            evacuate, leave an instance in error. Any other state is not
            theirs, and is then the state to recover.
            """
            earlier = earlier_vmoves.get(instance.id)
            if (earlier is None or
                    getattr(instance, "OS-EXT-STS:vm_state") != 'error'):
                return None
            return earlier.original_vm_state

        def _filter_instances(instance_list):
            ha_enabled_instances = []
            non_ha_enabled_instances = []

            ha_enabled_key = CONF.host_failure.ha_enabled_instance_metadata_key

            for instance in instance_list:
                is_instance_ha_enabled = strutils.bool_from_string(
                    instance.metadata.get(ha_enabled_key, False))
                vm_state = (_original_vm_state(instance) or
                            getattr(instance, "OS-EXT-STS:vm_state"))
                if (CONF.host_failure.ignore_instances_in_error_state and
                        vm_state == "error"):
                    if is_instance_ha_enabled:
                        msg = ("Ignoring recovery of HA_Enabled instance "
                               "'%(instance_id)s' as it is in 'error' state."
                               ) % {'instance_id': instance.id}
                        LOG.info(msg)
                        self.update_details(msg, 0.4)
                    continue

                if is_instance_ha_enabled:
                    ha_enabled_instances.append(instance)
                else:
                    non_ha_enabled_instances.append(instance)

            msg = "Total HA Enabled instances count: '%d'" % len(
                ha_enabled_instances)
            self.update_details(msg, 0.6)

            if CONF.host_failure.evacuate_all_instances:
                msg = ("Total Non-HA Enabled instances count: '%d'" % len(
                    non_ha_enabled_instances))
                self.update_details(msg, 0.7)

                ha_enabled_instances.extend(non_ha_enabled_instances)

                msg = ("All instances (HA Enabled/Non-HA Enabled) should be "
                       "considered for evacuation. Total count is: '%d'") % (
                    len(ha_enabled_instances))
                self.update_details(msg, 0.8)

            return ha_enabled_instances

        msg = "Preparing instances for evacuation"
        self.update_details(msg)

        instance_list = self.novaclient.get_servers(self.context, host_name)

        msg = ("Total instances running on failed host '%(host_name)s' is "
               "%(instance_list)d") % {'host_name': host_name,
                                       'instance_list': len(instance_list)}
        self.update_details(msg, 0.3)

        instance_list = _filter_instances(instance_list)

        if not instance_list:
            msg = ("Skipped host '%s' recovery as no instances needs to be "
                   "evacuated" % host_name)
            self.update_details(msg, 1.0)
            LOG.info(msg)
            raise exception.SkipHostRecoveryException(message=msg)

        # persist vm moves
        for instance in instance_list:
            vmove = objects.VMove(context=self.context)
            vmove.instance_uuid = instance.id
            vmove.instance_name = instance.name
            vmove.notification_uuid = notification_uuid
            vmove.source_host = host_name
            vmove.status = fields.VMoveStatus.PENDING
            vmove.type = fields.VMoveType.EVACUATION
            vmove.original_vm_state = _original_vm_state(instance)
            vmove.create()

        # List of instance UUID
        instance_list = [instance.id for instance in instance_list]

        msg = "Instances to be evacuated are: '%s'" % ','.join(instance_list)
        self.update_details(msg, 1.0)


class EvacuateInstancesTask(base.MasakariTask):

    def __init__(self, context, novaclient, **kwargs):
        kwargs['requires'] = ["host_name", "notification_uuid"]
        self.update_host_method = kwargs['update_host_method']
        super(EvacuateInstancesTask, self).__init__(context, novaclient,
                                                    **kwargs)

    def _get_state_and_host_of_instance(self, context, instance):
        new_instance = self.novaclient.get_server(context, instance.id)
        instance_host = getattr(new_instance,
                                "OS-EXT-SRV-ATTR:hypervisor_hostname")
        old_vm_state = getattr(instance, "OS-EXT-STS:vm_state")
        new_vm_state = getattr(new_instance, "OS-EXT-STS:vm_state")

        return (old_vm_state, new_vm_state, instance_host)

    def _evacuations(self, context, instance_uuid):
        """Return the evacuation migrations of an instance, newest first."""
        migrations = self.novaclient.get_evacuations(context, instance_uuid)
        return sorted(migrations or [],
                      key=lambda migration: migration.created_at,
                      reverse=True)

    @staticmethod
    def _running_evacuation_limit():
        """Seconds an evacuation may run before it is taken as dead.

        A second run looks at an evacuation no earlier than the first run's
        wait for it, plus the time until the periodic task picks the
        notification up again, plus the wait after disabling the compute
        service that starts every run. A limit below that would take every
        evacuation the first run timed out on as dead.
        """
        limit = CONF.evacuation_in_progress_timeout
        if limit <= 0:
            return 0
        floor = (CONF.wait_period_after_evacuation +
                 CONF.process_unfinished_notifications_interval +
                 CONF.wait_period_after_service_update)
        if limit < floor:
            LOG.warning("evacuation_in_progress_timeout %(limit)d is below "
                        "%(floor)d, the earliest a second run can look at "
                        "an evacuation; using %(floor)d.",
                        {'limit': limit, 'floor': floor})
            return floor
        return limit

    def _running_evacuation(self, context, instance):
        """Return why an evacuation of the instance is still running.

        Nova does not refuse a second evacuation while one is running, and
        the two then race on the destination: volume attachments and port
        bindings of the loser are left behind. Nova's API sets a rebuild
        task state and creates an accepted evacuation migration together,
        so a running evacuation shows both. Both stay for ever when the
        destination compute dies mid-evacuation: the migration is never
        moved to 'failed', and as the instance's host is still the failed
        one, the destination's init_host leaves the instance alone when it
        starts again. So an evacuation whose destination compute is down,
        or that started more than the limit ago, is taken as dead. One
        whose destination died and is up again cannot be told from one
        still running, since Nova reports no start time for a service; it
        is waited for until the limit.

        Every evacuation migration of the instance is looked at, not only
        the newest: a compute driver may refuse a duplicate evacuation of an
        instance it is already evacuating and mark only the duplicate's
        migration failed, so the newest one can be failed while an older
        one still runs.

        Returns the running migration and why it counts as running, or None
        when nothing is running, and the instance is then reset and
        evacuated as before.
        """
        limit = self._running_evacuation_limit()
        if not limit:
            return None
        task_state = getattr(instance, "OS-EXT-STS:task_state")
        if task_state not in REBUILD_TASK_STATES:
            return None
        for migration in self._evacuations(context, instance.id):
            if migration.status not in EVACUATION_RUNNING:
                continue
            started = timeutils.normalize_time(
                timeutils.parse_isotime(migration.created_at))
            age = (timeutils.utcnow() - started).total_seconds()
            dest = getattr(migration, 'dest_compute', None)
            if dest and not self.novaclient.is_compute_service_up(context,
                                                                  dest):
                LOG.warning("Evacuation migration %(migration)s of instance "
                            "%(uuid)s is still '%(status)s', but its "
                            "destination %(dest)s is down; taking it as "
                            "dead.",
                            {'migration': migration.id, 'uuid': instance.id,
                             'status': migration.status, 'dest': dest})
                continue
            if age >= limit:
                LOG.warning("Evacuation migration %(migration)s of instance "
                            "%(uuid)s started %(age)d seconds ago and is "
                            "still '%(status)s' with task state "
                            "%(task_state)s; taking it as dead.",
                            {'migration': migration.id, 'uuid': instance.id,
                             'age': age, 'status': migration.status,
                             'task_state': task_state})
                continue
            return migration, (
                "evacuation migration %(migration)s started %(age)d "
                "seconds ago is '%(status)s', task state %(task_state)s"
                % {'migration': migration.id, 'age': age,
                   'status': migration.status, 'task_state': task_state})
        return None

    def _stop_after_evacuation(self, context, instance):
        def _wait_for_stop_confirmation():
            old_vm_state, new_vm_state, instance_host = (
                self._get_state_and_host_of_instance(context, instance))

            if new_vm_state == 'stopped':
                raise loopingcall.LoopingCallDone()

        try:
            # confirm instance is stopped after recovery
            self.novaclient.stop_server(context, instance.id)
            timer = loopingcall.FixedIntervalWithTimeoutLoopingCall(
                _wait_for_stop_confirmation)
            timer.start(interval=CONF.verify_interval,
                        timeout=CONF.wait_period_after_power_off).wait()
        except loopingcall.LoopingCallTimeOut:
            with excutils.save_and_reraise_exception():
                msg = ("Instance '%(uuid)s' is successfully evacuated but "
                       "timeout to stop.") % {'uuid': instance.id}
                LOG.warning(msg)
        finally:
            timer.stop()

    def _evacuate_and_confirm(self, context, vmove,
                              reserved_host=None):

        def _update_vmove(vmove, status=None, start_time=None,
                          end_time=None, dest_host=None,
                          message=None):
            if status:
                vmove.status = status
            if start_time:
                vmove.start_time = start_time
            if end_time:
                vmove.end_time = end_time
            if dest_host:
                vmove.dest_host = dest_host
            if message:
                vmove.message = message
            vmove.save()

        # initialised so the finally block can't NameError if the
        # first get_server/lock_server below raises before assignment.
        instance = None
        instance_already_locked = True

        def _wait_for_evacuation_confirmation():
            old_vm_state, new_vm_state, instance_host = (
                self._get_state_and_host_of_instance(context, instance))

            if (new_vm_state == 'error' and
                    new_vm_state != old_vm_state):
                raise exception.InstanceEvacuateFailed(
                    instance_uuid=instance.id)

            if instance_host != vmove.source_host:
                if ((old_vm_state == 'error' and
                    new_vm_state == 'active') or
                        old_vm_state == new_vm_state):
                    raise loopingcall.LoopingCallDone()

        def _wait_for_running_evacuation_confirmation(migration_id):
            # The evacuation was started by an earlier run, which captured
            # nothing this one can trust about the instance before it. Wait
            # until Nova is done with it, then judge it the usual way. Only
            # the migration waited for tells how it ended: a newer one may
            # be a duplicate the compute refused and marked failed.
            current = self.novaclient.get_server(context, instance.id)
            if (getattr(current, "OS-EXT-STS:task_state") in
                    REBUILD_TASK_STATES):
                return
            for migration in self._evacuations(context, instance.id):
                if migration.id != migration_id:
                    continue
                if migration.status in EVACUATION_RUNNING:
                    return
                if migration.status in EVACUATION_FAILED:
                    raise exception.InstanceEvacuateFailed(
                        instance_uuid=instance.id)
            _wait_for_evacuation_confirmation()

        def _wait_for_evacuation(confirm=None, *args):
            try:
                # add a timeout to the periodic call.
                timer = loopingcall.FixedIntervalWithTimeoutLoopingCall(
                    confirm or _wait_for_evacuation_confirmation, *args)
                timer.start(interval=CONF.verify_interval,
                            timeout=CONF.wait_period_after_evacuation).wait()
            except loopingcall.LoopingCallTimeOut:
                with excutils.save_and_reraise_exception():
                    msg = ("Timeout for instance '%(uuid)s' evacuation."
                           % {'uuid': instance.id})
                    LOG.warning(msg)
            finally:
                # stop the periodic call, in case of exceptions or
                # Timeout.
                timer.stop()

        try:
            instance_uuid = vmove.instance_uuid
            instance = self.novaclient.get_server(context, instance_uuid)

            # Before locking the instance check whether it is already locked
            # by user, if yes don't lock the instance
            instance_already_locked = self.novaclient.get_server(
                context, instance.id).locked

            if not instance_already_locked:
                # lock the instance so that until evacuation and confirmation
                # is not complete, user won't be able to perform any actions
                # on the instance.
                self.novaclient.lock_server(context, instance.id)

            vm_state = getattr(instance, "OS-EXT-STS:vm_state")
            task_state = getattr(instance, "OS-EXT-STS:task_state")

            running = self._running_evacuation(context, instance)
            if running:
                # Typically a notification processed again after an earlier
                # run timed out while Nova kept evacuating. Resetting the
                # instance and evacuating it again would run a second
                # evacuation alongside the first, possibly to another host.
                migration, why = running
                LOG.info("Instance %(uuid)s is already being evacuated "
                         "(%(why)s); waiting for that evacuation instead of "
                         "starting another.",
                         {'uuid': instance.id, 'why': why})
                _update_vmove(
                    vmove,
                    status=fields.VMoveStatus.ONGOING,
                    start_time=timeutils.utcnow())
                _wait_for_evacuation(
                    _wait_for_running_evacuation_confirmation, migration.id)
                # Unlike below, nothing is stopped or reset afterwards.
                instance = self.novaclient.get_server(context, instance_uuid)
                _update_vmove(
                    vmove,
                    status=fields.VMoveStatus.SUCCEEDED,
                    dest_host=getattr(
                        instance, "OS-EXT-SRV-ATTR:hypervisor_hostname"))
                return

            # The state to recover, kept for a later run: from here on the
            # instance may be left in error.
            original_vm_state = vmove.original_vm_state or vm_state
            vmove.original_vm_state = original_vm_state
            vmove.save()

            # Nova evacuates an instance only when vm_state is in active,
            # stopped or error state. If an instance is in other than active,
            # error and stopped vm_state, masakari resets the instance state
            # to *error* so that the instance can be evacuated.
            stop_instance = True
            if vm_state not in ['active', 'error', 'stopped']:
                self.novaclient.reset_instance_state(context, instance.id)
                instance = self.novaclient.get_server(context, instance.id)

            elif vm_state == 'stopped' and task_state is None:
                # If vm_state is stopped and task_state is none, the instance
                # will be recovered with vm_state 'stopped'.
                # So it doesn't need to stop the instance after evacuation.
                stop_instance = False

            elif task_state is not None:
                # Nova fails evacuation when the instance's task_state is not
                # none. In this case, masakari resets the instance's vm_state
                # to 'error' and task_state to none.
                self.novaclient.reset_instance_state(context, instance.id)
                instance = self.novaclient.get_server(context, instance.id)
                if vm_state == 'active':
                    stop_instance = False

            if (original_vm_state == 'resized' and
                    getattr(instance, "OS-EXT-STS:power_state") != SHUTDOWN):
                stop_instance = False

            # start to evacuate the instance
            _update_vmove(
                vmove,
                status=fields.VMoveStatus.ONGOING,
                start_time=timeutils.utcnow())
            self.novaclient.evacuate_instance(context, instance.id,
                                              target=reserved_host)

            _wait_for_evacuation()

            if original_vm_state != 'active':
                if stop_instance:
                    self._stop_after_evacuation(self.context, instance)
                    # If the instance was in 'error' state before failure
                    # it should be set to 'error' after recovery.
                    if original_vm_state == 'error':
                        self.novaclient.reset_instance_state(
                            context, instance.id)

            instance = self.novaclient.get_server(context, instance_uuid)
            dest_host = getattr(
                instance, "OS-EXT-SRV-ATTR:hypervisor_hostname")
            _update_vmove(
                vmove,
                status=fields.VMoveStatus.SUCCEEDED,
                dest_host=dest_host)
        except loopingcall.LoopingCallTimeOut:
            # Instance is not stop in the expected time_limit.
            msg = "Failed reason: timeout."
            _update_vmove(
                vmove,
                status=fields.VMoveStatus.FAILED,
                message=msg)
        except Exception as e:
            # Exception is raised while resetting instance state or
            # evacuating the instance itself.
            LOG.warning(str(e))
            _update_vmove(
                vmove,
                status=fields.VMoveStatus.FAILED,
                message=str(e))
        finally:
            _update_vmove(vmove, end_time=timeutils.utcnow())
            if instance and not instance_already_locked:
                # Unlock the server after evacuation and confirmation.
                # Wrapped so a transient nova/keystone failure here
                # can't escape to greenpool.spawn_n and silently leave the
                # instance locked (observed in LP#2158101).
                try:
                    self.novaclient.unlock_server(context, instance.id)
                except Exception as unlock_err:
                    LOG.warning(
                        "Failed to unlock instance %(uuid)s after "
                        "evacuation: %(error)s",
                        {'uuid': instance.id, 'error': unlock_err})

    def _recovered_since(self, vmove, attempted):
        """Whether an instance whose last vmove failed needs nothing more.

        It may have been deleted. One this run was not given, because it is
        no longer on the failed host, was moved after an earlier run had
        given up on it.
        """
        try:
            instance = self.novaclient.get_server(self.context,
                                                  vmove.instance_uuid)
        except exception.NotFound:
            return True
        except Exception as e:
            LOG.warning("Cannot tell what became of instance %(uuid)s: "
                        "%(error)s",
                        {'uuid': vmove.instance_uuid, 'error': e})
            return False
        if not attempted or vmove.instance_uuid in attempted:
            return False
        host = getattr(instance, "OS-EXT-SRV-ATTR:hypervisor_hostname")
        return (host not in (None, vmove.source_host) and
                getattr(instance, "OS-EXT-STS:vm_state") != 'error')

    def execute(self, host_name, notification_uuid, reserved_host=None):
        _require_forced_down(self, host_name)
        all_vmoves = objects.VMoveList.get_all_vmoves(
            self.context, notification_uuid, status=fields.VMoveStatus.PENDING)
        instance_list = [i.instance_uuid for i in all_vmoves]
        msg = ("Start evacuation of instances from failed host '%(host_name)s'"
               ", instance uuids are: '%(instance_list)s'") % {
            'host_name': host_name, 'instance_list': ','.join(instance_list)}
        self.update_details(msg)

        def _do_evacuate(context, host_name,
                         reserved_host=None):
            if reserved_host:
                msg = "Enabling reserved host: '%s'" % reserved_host
                self.update_details(msg, 0.1)
                if CONF.host_failure.add_reserved_host_to_aggregate:
                    # Assign reserved_host to an aggregate to which the failed
                    # compute host belongs to.
                    aggregates = self.novaclient.get_aggregate_list(context)
                    for aggregate in aggregates:
                        if host_name in aggregate.hosts:
                            try:
                                msg = ("Add host %(reserved_host)s to "
                                       "aggregate %(aggregate)s") % {
                                    'reserved_host': reserved_host,
                                    'aggregate': aggregate.name}
                                self.update_details(msg, 0.2)

                                self.novaclient.add_host_to_aggregate(
                                    context, reserved_host, aggregate)
                                msg = ("Added host %(reserved_host)s to "
                                       "aggregate %(aggregate)s") % {
                                    'reserved_host': reserved_host,
                                    'aggregate': aggregate.name}
                                self.update_details(msg, 0.3)
                            except exception.Conflict:
                                msg = ("Host '%(reserved_host)s' already has "
                                       "been added to aggregate "
                                       "'%(aggregate)s'.") % {
                                    'reserved_host': reserved_host,
                                    'aggregate': aggregate.name}
                                self.update_details(msg, 1.0)
                                LOG.info(msg)

                self.novaclient.enable_disable_service(
                    context, reserved_host, enable=True)

                # Set reserved property of reserved_host to False
                self.update_host_method(context, reserved_host)

            thread_pool = greenpool.GreenPool(
                CONF.host_failure_recovery_threads)

            nonlocal all_vmoves

            for vmove in all_vmoves:
                msg = ("Evacuation of instance started: '%s'"
                       % vmove.instance_uuid)
                self.update_details(msg, 0.5)
                thread_pool.spawn_n(self._evacuate_and_confirm, self.context,
                                    vmove, reserved_host)
            thread_pool.waitall()

            # Only the last attempt at an instance counts: a failure an
            # earlier run recorded says nothing about this one.
            all_vmoves = list(_latest_vmoves(
                self.context, notification_uuid).values())
            all_vmoves = [
                i for i in all_vmoves
                if i.status == fields.VMoveStatus.SUCCEEDED or
                not self._recovered_since(i, instance_list)]

            succeeded_vmoves = [i.instance_uuid for i in all_vmoves
                    if i.status == fields.VMoveStatus.SUCCEEDED]
            if succeeded_vmoves:
                succeeded_vmoves.sort()
                msg = ("Successfully evacuate instances '%(instance_list)s' "
                       "from host '%(host_name)s'") % {
                    'instance_list': ','.join(succeeded_vmoves),
                    'host_name': host_name}
                self.update_details(msg, 0.7)

            failed_vmoves = [i.instance_uuid for i in
                    all_vmoves if i.status == fields.VMoveStatus.FAILED]
            if failed_vmoves:
                msg = ("Failed to evacuate instances "
                       "'%(instance_list)s' from host "
                       "'%(host_name)s'") % {
                    'instance_list': ','.join(failed_vmoves),
                    'host_name': host_name}
                self.update_details(msg, 0.7)
                raise exception.HostRecoveryFailureException(
                    message=msg)

            # vmoves still PENDING here were silently dropped by
            # their greenpool thread (exception swallowed before the vmove
            # status was updated). Treat them as failures so the notification
            # is not marked 'finished' with VMs unaccounted for (LP#2158101).
            pending_vmoves = [i.instance_uuid for i in all_vmoves
                    if i.status not in (fields.VMoveStatus.SUCCEEDED,
                                        fields.VMoveStatus.FAILED)]
            if pending_vmoves:
                msg = ("Instances '%(instance_list)s' were not evacuated "
                       "from host '%(host_name)s': vmove status is still "
                       "pending") % {
                    'instance_list': ','.join(pending_vmoves),
                    'host_name': host_name}
                self.update_details(msg, 0.7)
                raise exception.HostRecoveryFailureException(
                    message=msg)

            msg = "Evacuation process completed!"
            self.update_details(msg, 1.0)

        lock_name = reserved_host if reserved_host else None

        @utils.synchronized(lock_name)
        def do_evacuate_with_reserved_host(context, host_name,
                notification_uuid, reserved_host):
            _do_evacuate(context, host_name,
                         reserved_host=reserved_host)

        if lock_name:
            do_evacuate_with_reserved_host(self.context, host_name,
                                           notification_uuid,
                                           reserved_host)
        else:
            # No need to acquire lock on reserved_host when recovery_method is
            # 'auto' as the selection of compute host will be decided by nova.
            _do_evacuate(self.context, host_name)


def get_auto_flow(context, novaclient, process_what):
    """Constructs and returns the engine entrypoint flow.

    This flow will do the following:

    1. Disable compute service on source host
    2. Get all HA_Enabled instances.
    3. Evacuate all the HA_Enabled instances.
    4. Confirm evacuation of instances.
    """

    flow_name = ACTION.replace(":", "_") + "_engine"
    nested_flow = linear_flow.Flow(flow_name)

    task_dict = TASKFLOW_CONF.host_auto_failure_recovery_tasks

    auto_evacuate_flow_pre = linear_flow.Flow('pre_tasks')
    for plugin in base.get_recovery_flow(task_dict['pre'], context=context,
                                         novaclient=novaclient,
                                         update_host_method=None):
        auto_evacuate_flow_pre.add(plugin)

    auto_evacuate_flow_main = linear_flow.Flow('main_tasks')
    for plugin in base.get_recovery_flow(task_dict['main'], context=context,
                                         novaclient=novaclient,
                                         update_host_method=None):
        auto_evacuate_flow_main.add(plugin)

    auto_evacuate_flow_post = linear_flow.Flow('post_tasks')
    for plugin in base.get_recovery_flow(task_dict['post'], context=context,
                                         novaclient=novaclient,
                                         update_host_method=None):
        auto_evacuate_flow_post.add(plugin)

    nested_flow.add(auto_evacuate_flow_pre)
    nested_flow.add(auto_evacuate_flow_main)
    nested_flow.add(auto_evacuate_flow_post)

    return base.load_taskflow_into_engine(ACTION, nested_flow,
                                          process_what)


def get_rh_flow(context, novaclient, process_what, **kwargs):
    """Constructs and returns the engine entrypoint flow.

    This flow will do the following:

    1. Disable compute service on source host
    2. Get all HA_Enabled instances.
    3. Evacuate all the HA_Enabled instances using reserved_host.
    4. Confirm evacuation of instances.
    """
    flow_name = ACTION.replace(":", "_") + "_engine"
    nested_flow = linear_flow.Flow(flow_name)

    task_dict = TASKFLOW_CONF.host_rh_failure_recovery_tasks

    rh_evacuate_flow_pre = linear_flow.Flow('pre_tasks')
    for plugin in base.get_recovery_flow(
            task_dict['pre'],
            context=context, novaclient=novaclient, **kwargs):
        rh_evacuate_flow_pre.add(plugin)

    rh_evacuate_flow_main = linear_flow.Flow(
        "retry_%s" % flow_name, retry=retry.ParameterizedForEach(
            rebind=['reserved_host_list'], provides='reserved_host'))

    for plugin in base.get_recovery_flow(
            task_dict['main'],
            context=context, novaclient=novaclient, **kwargs):
        rh_evacuate_flow_main.add(plugin)

    rh_evacuate_flow_post = linear_flow.Flow('post_tasks')
    for plugin in base.get_recovery_flow(
            task_dict['post'],
            context=context, novaclient=novaclient, **kwargs):
        rh_evacuate_flow_post.add(plugin)

    nested_flow.add(rh_evacuate_flow_pre)
    nested_flow.add(rh_evacuate_flow_main)
    nested_flow.add(rh_evacuate_flow_post)

    return base.load_taskflow_into_engine(ACTION, nested_flow,
                                          process_what)
