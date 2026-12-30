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

from oslo_utils import timeutils

from masakari.compute import zun
from masakari import context
from masakari.engine import container_recovery
from masakari import exception
from masakari import objects
from masakari.objects import fields
from masakari.tests.unit import base
from masakari.tests import uuidsentinel as uuids

HOST = 'zun-1'
# Later than any vmove these tests create by the clock of this host.
START = datetime.datetime(2100, 1, 1)
STATUS = fields.VMoveStatus


class FakeZun(object):
    """A Zun with a clock of its own, that sleeping moves on."""

    def __init__(self):
        self.seconds = 0
        self.things = {}
        self.records = []
        self.asked = []
        self.abandoned = []
        self.fenced = True
        # uuid -> what evacuate raises, until it is taken away.
        self.refusals = {}
        # Seconds a move takes, None for ever; by uuid or for all.
        self.takes = {}
        self.default_takes = 10
        self.abandon_works = True
        self.most_at_a_time = 0
        self.down = False
        self.events = []

    def at(self, seconds, func):
        self.events.append((seconds, func))

    def sleep(self, seconds):
        self.seconds += seconds
        for event in [e for e in self.events if e[0] <= self.seconds]:
            self.events.remove(event)
            event[1]()
        for record in self.records:
            if record['status'] in zun.MOVE_ENDS:
                continue
            takes = self.takes.get(record['resource_uuid'],
                                   self.default_takes)
            if takes is not None and (
                    self.seconds - record['_at'] >= takes):
                self.finish(record)

    def finish(self, record, status=zun.MOVE_DONE, **more):
        record.update(status=status, **more)
        if status == zun.MOVE_DONE:
            record['dest_host'] = 'zun-2'
            self.things[record['resource_uuid']]['host'] = 'zun-2'

    def monotonic(self):
        return self.seconds

    def add(self, uuid, resource_type=zun.CAPSULE, label='True', host=HOST):
        self.things[uuid] = {
            'uuid': uuid, 'name': 'n', 'host': host, 'type': resource_type,
            'labels': {} if label is None else {'HA_Enabled': label}}

    def _answer(self):
        if self.down:
            raise zun.Unavailable(reason='down')

    def now(self):
        return START + datetime.timedelta(seconds=self.seconds)

    def is_host_fenced(self, host):
        self._answer()
        return self.fenced

    def labelled(self, resource_type, host, label):
        self._answer()
        return [dict(thing) for thing in self.things.values()
                if thing['type'] == resource_type and
                thing['host'] == host and label in thing['labels']]

    def is_on_host(self, resource_type, host, uuid):
        self._answer()
        return uuid in self.things and self.things[uuid]['host'] == host

    def _open(self, uuid):
        for record in self.records:
            if (record['resource_uuid'] == uuid and
                    record['status'] not in zun.MOVE_ENDS):
                return record

    def record(self, uuid, **more):
        record = {
            'uuid': 'move-%d' % len(self.records), 'resource_uuid': uuid,
            'source_host': HOST, 'dest_host': None, 'status': 'rebuilding',
            'reason': None, 'detail': None, '_at': self.seconds,
            'created_at': self.now().isoformat()}
        record.update(more)
        self.records.append(record)
        return record

    def evacuate(self, resource_type, uuid):
        self._answer()
        self.asked.append((self.seconds, uuid))
        record = self._open(uuid)
        if record:
            return dict(record)
        if uuid in self.refusals:
            raise self.refusals[uuid]
        if uuid not in self.things:
            raise exception.NotFound('no such thing')
        if not self.fenced or self.things[uuid]['host'] != HOST:
            raise zun.Refused(code=zun.NOT_FENCED)
        record = self.record(uuid)
        self.most_at_a_time = max(self.most_at_a_time, len(
            [r for r in self.records if r['status'] not in zun.MOVE_ENDS]))
        return dict(record)

    def abandon(self, resource_type, uuid):
        self._answer()
        self.abandoned.append((self.seconds, uuid))
        record = self._open(uuid)
        if record is None:
            raise exception.NotFound('no move')
        self.takes[uuid] = None
        if self.abandon_works:
            self.finish(record, zun.MOVE_ABANDONED)
        else:
            record['status'] = 'abandoning'
        return dict(record)

    def moves(self, source_host, since):
        self._answer()
        # Zun may list older ones too, but need not.
        return {record['resource_uuid']: dict(record)
                for record in self.records
                if zun.parse_time(record['created_at']) >= since}


class ContainerRecoveryTestCase(base.TestCase):

    def setUp(self):
        super(ContainerRecoveryTestCase, self).setUp()
        self.ctxt = context.get_admin_context()
        self.zun = FakeZun()
        for name in ('sleep', 'monotonic'):
            patcher = mock.patch('masakari.engine.container_recovery.time.' +
                                 name, getattr(self.zun, name))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.override_config('move_timeout', 600, 'container_host_failure')

    def _recovery(self, **kwargs):
        return container_recovery.ContainerHostRecovery(
            self.ctxt, HOST, uuids.notification, client=self.zun, **kwargs)

    def _run(self, **kwargs):
        self._recovery(**kwargs).run()

    def _vmoves(self):
        return {vmove.instance_uuid: vmove for vmove in
                objects.VMoveList.get_all_vmoves(self.ctxt,
                                                 uuids.notification)}

    def _statuses(self):
        return {uuid: vmove.status for uuid, vmove in self._vmoves().items()}

    def _fails(self, expected=exception.HostRecoveryFinalFailureException):
        raised = self.assertRaises(exception.HostRecoveryFailureException,
                                   self._run)
        self.assertIs(expected, type(raised))
        return raised

    def _reason(self, uuid):
        """The code a message starts with. Alerts are made of these."""
        return self._vmoves()[uuid].message.split(': ')[0]

    def _asked(self, uuid):
        return [at for at, asked in self.zun.asked if asked == uuid]

    def test_what_carries_the_label_is_moved(self):
        self.zun.add(uuids.capsule)
        self.zun.add(uuids.container, zun.CONTAINER, label='true')
        self.zun.add(uuids.unlabelled, label=None)
        self.zun.add(uuids.declined, label='False')
        self.zun.add(uuids.elsewhere, host='zun-3')

        self._run()

        vmoves = self._vmoves()
        self.assertEqual({uuids.capsule: STATUS.SUCCEEDED,
                          uuids.container: STATUS.SUCCEEDED},
                         self._statuses())
        self.assertEqual('zun-2', vmoves[uuids.capsule].dest_host)
        self.assertEqual('capsule', vmoves[uuids.capsule].resource_type)
        self.assertEqual('container', vmoves[uuids.container].resource_type)
        self.assertEqual({uuids.capsule, uuids.container},
                         {uuid for _, uuid in self.zun.asked})

    def test_evacuate_all_instances_is_for_servers_only(self):
        self.override_config('evacuate_all_instances', True, 'host_failure')
        self.zun.add(uuids.unlabelled, label=None)
        self.assertRaises(exception.SkipHostRecoveryException, self._run)
        self.assertEqual([], self.zun.asked)

    def test_no_more_than_allowed_at_a_time(self):
        self.override_config('max_concurrent_moves', 3,
                             'container_host_failure')
        for number in range(10):
            self.zun.add(getattr(uuids, 'c%d' % number))

        self._run()

        self.assertEqual({STATUS.SUCCEEDED}, set(self._statuses().values()))
        self.assertEqual(3, self.zun.most_at_a_time)

    def test_the_time_in_the_queue_does_not_count(self):
        self.override_config('max_concurrent_moves', 1,
                             'container_host_failure')
        self.zun.default_takes = 400
        for number in range(4):
            self.zun.add(getattr(uuids, 'c%d' % number))

        self._run()

        self.assertEqual([], self.zun.abandoned)

    def test_what_waits_for_room_does_not_hold_up_the_rest(self):
        self.override_config('max_concurrent_moves', 1,
                             'container_host_failure')
        self.zun.add(uuids.big)
        self.zun.takes[uuids.big] = None
        self.zun.at(5, lambda: self.zun.records[0].update(
            status='scheduling'))
        self.zun.add(uuids.small)

        self._fails()

        self.assertEqual({uuids.big: STATUS.FAILED,
                          uuids.small: STATUS.SUCCEEDED}, self._statuses())
        self.assertLess(self._asked(uuids.small)[0], 120)

    def test_a_move_is_driven_on_but_not_all_the_time(self):
        self.zun.add(uuids.one)
        self.zun.default_takes = 200

        self._run()

        self.assertEqual([0, 90, 180], self._asked(uuids.one))
        self.assertEqual(1, len(self.zun.records))

    def test_left_alone(self):
        for number, code in enumerate(
                (zun.FINISHED, zun.BEING_DELETED, zun.NO_COMPATIBLE_HOST)):
            uuid = getattr(uuids, 'c%d' % number)
            self.zun.add(uuid)
            self.zun.refusals[uuid] = zun.Refused(code=code)
        self.zun.add(uuids.fine)

        # Does not raise.
        self._run()

        statuses = self._statuses()
        self.assertEqual(STATUS.SUCCEEDED, statuses.pop(uuids.fine))
        self.assertEqual([STATUS.IGNORED] * 3, list(statuses.values()))
        self.assertEqual('move.no-compatible-host', self._reason(uuids.c2))

    def test_busy_is_tried_again(self):
        self.zun.add(uuids.one)
        self.zun.refusals[uuids.one] = zun.Refused(code=zun.BUSY)
        self.zun.at(100, self.zun.refusals.clear)

        self._run()

        self.assertEqual(STATUS.SUCCEEDED, self._statuses()[uuids.one])

    def test_busy_for_ever_fails(self):
        self.zun.add(uuids.one)
        self.zun.refusals[uuids.one] = zun.Refused(code=zun.BUSY)

        self._fails()

        self.assertIn(zun.BUSY, self._vmoves()[uuids.one].message)
        self.assertLess(self.zun.seconds, 700)
        self.assertEqual('recovery.not-accepted', self._reason(uuids.one))

    def test_fenced_too_recent_holds_for_the_host(self):
        self.zun.add(uuids.one)
        self.zun.add(uuids.two)
        for uuid in (uuids.one, uuids.two):
            self.zun.refusals[uuid] = zun.Refused(
                code=zun.FENCED_TOO_RECENT, retry_after=90)
        self.zun.at(90, self.zun.refusals.clear)

        self._run()

        # One question, and none before the time given.
        self.assertEqual(1, len([at for at, _ in self.zun.asked if at < 90]))
        self.assertEqual({STATUS.SUCCEEDED}, set(self._statuses().values()))

    def test_a_host_that_is_back_stops_what_has_not_begun(self):
        self.override_config('max_concurrent_moves', 1,
                             'container_host_failure')
        self.zun.add(uuids.one)
        self.zun.add(uuids.two)
        self.zun.add(uuids.three)
        self.zun.at(5, lambda: setattr(self.zun, 'fenced', False))
        self.zun.default_takes = 30

        self._fails(exception.HostNotFencedException)

        # What Zun had accepted is seen through.
        self.assertEqual({uuids.one: STATUS.SUCCEEDED,
                          uuids.two: STATUS.FAILED,
                          uuids.three: STATUS.FAILED}, self._statuses())
        self.assertEqual([], self._asked(uuids.three))
        self.assertEqual('recovery.host-not-fenced', self._reason(uuids.two))

    def test_a_move_past_its_time_is_abandoned(self):
        self.zun.add(uuids.one)
        self.zun.default_takes = None

        self._fails()

        (at, uuid), = self.zun.abandoned
        self.assertEqual(uuids.one, uuid)
        self.assertTrue(600 <= at <= 610, at)
        self.assertEqual(STATUS.FAILED, self._statuses()[uuids.one])
        self.assertEqual('recovery.move-abandoned', self._reason(uuids.one))

    def test_a_move_that_is_done_just_before_it_is_abandoned(self):
        self.zun.add(uuids.one)
        self.zun.default_takes = None
        real = self.zun.abandon

        def abandon(resource_type, uuid):
            self.zun.finish(self.zun.records[0])
            return real(resource_type, uuid)
        self.zun.abandon = abandon

        self._run()

        self.assertEqual(STATUS.SUCCEEDED, self._statuses()[uuids.one])

    def test_a_move_zun_cannot_abandon_is_reported(self):
        self.zun.add(uuids.one)
        self.zun.default_takes = None
        self.zun.abandon_works = False

        self._fails()

        self.assertEqual(1, len(self.zun.abandoned))
        self.assertTrue(900 <= self.zun.seconds <= 920, self.zun.seconds)
        self.assertEqual('recovery.abandon-stuck', self._reason(uuids.one))

    def test_a_move_that_fails_does_not_stop_the_others(self):
        self.zun.add(uuids.one)
        self.zun.add(uuids.two)
        self.zun.takes[uuids.one] = None
        self.zun.at(5, lambda: self.zun.finish(
            next(r for r in self.zun.records
                 if r['resource_uuid'] == uuids.one),
            zun.MOVE_ERROR, reason='image', detail='not found'))

        raised = self._fails()

        self.assertIn(uuids.one, str(raised))
        self.assertNotIn(uuids.two, str(raised))
        self.assertEqual({uuids.one: STATUS.FAILED,
                          uuids.two: STATUS.SUCCEEDED}, self._statuses())
        self.assertEqual('recovery.move-failed: image not found',
                         self._vmoves()[uuids.one].message)

    def test_a_deleted_one_is_no_failure(self):
        self.zun.add(uuids.one)
        recovery = self._recovery()
        recovery._prepare()
        del self.zun.things[uuids.one]

        recovery.run()

        self.assertEqual(STATUS.IGNORED, self._statuses()[uuids.one])
        self.assertEqual('recovery.not-on-host', self._reason(uuids.one))

    def test_not_found_but_still_there_is_a_failure(self):
        # Hidden from this user, for one.
        self.zun.add(uuids.one)
        self.zun.refusals[uuids.one] = exception.NotFound('hidden')
        self._fails()
        self.assertEqual(STATUS.FAILED, self._statuses()[uuids.one])
        self.assertEqual('recovery.not-accepted', self._reason(uuids.one))

    def test_rejected_is_a_failure_at_once(self):
        self.zun.add(uuids.one)
        self.zun.refusals[uuids.one] = zun.Rejected(reason='no')
        self._fails()
        self.assertEqual(1, len(self.zun.asked))
        self.assertEqual('recovery.rejected', self._reason(uuids.one))

    def test_an_old_move_is_not_taken_for_this_one(self):
        # It went away and came back long ago.
        self.zun.add(uuids.one)
        self.zun.record(uuids.one, status=zun.MOVE_ERROR,
                        created_at='2020-01-01T00:00:00')

        self._run()

        self.assertEqual(STATUS.SUCCEEDED, self._statuses()[uuids.one])
        self.assertEqual(2, len(self.zun.records))

    def _interrupted(self, after):
        """Run until the engine dies."""
        class Died(Exception):
            pass

        def die():
            raise Died()
        self.zun.at(after, die)
        self.assertRaises(Died, self._run)

    def test_another_run_follows_what_is_under_way(self):
        self.zun.add(uuids.one)
        self.zun.default_takes = 100
        self._interrupted(20)
        self.assertEqual(STATUS.ONGOING, self._statuses()[uuids.one])

        self._run()

        self.assertEqual(STATUS.SUCCEEDED, self._statuses()[uuids.one])
        self.assertEqual(1, len(self.zun.records))
        self.assertEqual(1, len(objects.VMoveList.get_all_vmoves(
            self.ctxt, uuids.notification)))

    def test_another_run_keeps_the_time_limit(self):
        self.zun.add(uuids.one)
        self.zun.default_takes = None
        self._interrupted(400)

        self._fails()

        self.assertLessEqual(self.zun.abandoned[0][0], 610)

    def test_another_run_learns_what_ended_unwritten(self):
        # The engine died between Zun's answer and writing it down.
        self.zun.add(uuids.one)
        self._recovery()._prepare()
        self.zun.finish(self.zun.record(uuids.one))

        self._run()

        self.assertEqual(STATUS.SUCCEEDED, self._statuses()[uuids.one])
        self.assertEqual('zun-2', self._vmoves()[uuids.one].dest_host)

    def test_the_clock_of_zun_may_be_behind(self):
        self.zun.add(uuids.one)
        self._recovery()._prepare()
        written = timeutils.normalize_time(
            self._vmoves()[uuids.one].created_at)
        for minutes, status in ((6, STATUS.IGNORED), (4, STATUS.SUCCEEDED)):
            self.zun.records.clear()
            self.zun.finish(self.zun.record(uuids.one, created_at=(
                written - datetime.timedelta(minutes=minutes)).isoformat()))
            vmove = self._vmoves()[uuids.one]
            vmove.status = STATUS.PENDING
            vmove.save()

            self._run()

            self.assertEqual(status, self._statuses()[uuids.one])

    def test_the_oldest_move_is_followed_beside_a_newer_one(self):
        self.override_config('max_concurrent_moves', 2,
                             'container_host_failure')
        for uuid, takes in ((uuids.old, 100), (uuids.short, 10),
                            (uuids.long, 400), (uuids.waiting, 10)):
            self.zun.add(uuid)
            self.zun.takes[uuid] = takes

        self._run()

        # It gets the slot of the oldest as soon as that is done.
        self.assertLess(self._asked(uuids.waiting)[0], 150)

    def test_another_run_leaves_failures_alone(self):
        self.zun.add(uuids.one)
        self.zun.refusals[uuids.one] = zun.Rejected(reason='no')
        self._fails()
        self.zun.refusals.clear()

        self._fails()

        self.assertEqual(1, len(self.zun.asked))

    def test_zun_may_be_away_for_a_while(self):
        self.zun.add(uuids.one)
        self.zun.add(uuids.two)
        self.zun.default_takes = 200
        self.zun.at(20, lambda: setattr(self.zun, 'down', True))
        self.zun.at(320, lambda: setattr(self.zun, 'down', False))

        self._run()

        self.assertEqual({STATUS.SUCCEEDED}, set(self._statuses().values()))

    def test_zun_may_be_away_at_first(self):
        self.zun.add(uuids.one)
        self.zun.down = True
        self.zun.at(300, lambda: setattr(self.zun, 'down', False))

        self.assertTrue(self._recovery().may_run())
        self._run()

        self.assertEqual(STATUS.SUCCEEDED, self._statuses()[uuids.one])

    def test_zun_that_does_not_come_back(self):
        self.zun.add(uuids.one)
        self.zun.at(5, lambda: setattr(self.zun, 'down', True))

        self._fails()

        self.assertLess(self.zun.seconds, 700)
        self.assertEqual('recovery.zun-unavailable', self._reason(uuids.one))

    def test_may_run(self):
        self.assertTrue(self._recovery().may_run())
        self.zun.fenced = False
        self.assertFalse(self._recovery().may_run())
        # What a run before has begun has to be seen through.
        self.zun.add(uuids.one)
        self._recovery()._prepare()
        self.assertTrue(self._recovery().may_run())

    def test_it_stops_when_the_notification_is_anothers(self):
        self.zun.add(uuids.one)
        self.zun.default_takes = None

        def keep_alive():
            if self.zun.seconds > 100:
                raise exception.NotificationTakenOverException()

        self.assertRaises(exception.NotificationTakenOverException, self._run,
                          keep_alive=keep_alive)
        self.assertEqual(STATUS.ONGOING, self._statuses()[uuids.one])

    def test_keep_alive(self):
        notification = mock.Mock()
        keep_alive = container_recovery.KeepAlive(notification)
        keep_alive()
        notification.claim.assert_not_called()

        self.zun.seconds += 31
        keep_alive()
        keep_alive()
        notification.claim.assert_called_once_with('running')

        self.zun.seconds += 31
        notification.claim.return_value = False
        self.assertRaises(exception.NotificationTakenOverException,
                          keep_alive)

    def test_a_listing_that_lags_does_not_end_a_move(self):
        # It still shows how a move of long ago ended.
        self.zun.add(uuids.one)
        old = self.zun.record(uuids.one, status=zun.MOVE_ERROR,
                              created_at='2020-01-01T00:00:00')
        real = self.zun.moves
        self.zun.moves = lambda *args: (
            {uuids.one: dict(old)} if self.zun.seconds < 30 else real(*args))

        self._run()

        self.assertEqual(STATUS.SUCCEEDED, self._statuses()[uuids.one])

    def test_a_refusal_of_what_was_accepted_does_not_end_it(self):
        # It was done just before it was asked for again.
        self.zun.add(uuids.one)
        self.zun.default_takes = None
        real = self.zun.evacuate

        def evacuate(resource_type, uuid):
            if self.zun.records:
                self.zun.finish(self.zun.records[0])
                raise zun.Refused(code=zun.FINISHED)
            return real(resource_type, uuid)
        self.zun.evacuate = evacuate

        self._run()

        self.assertEqual(STATUS.SUCCEEDED, self._statuses()[uuids.one])

    def test_not_fenced_is_looked_at_twice(self):
        self.zun.add(uuids.one)
        self.zun.refusals[uuids.one] = zun.Refused(code=zun.NOT_FENCED)
        self.zun.at(100, self.zun.refusals.clear)

        self._run()

        self.assertEqual(STATUS.SUCCEEDED, self._statuses()[uuids.one])

    def test_each_absence_of_zun_counts_by_itself(self):
        self.override_config('max_concurrent_moves', 1,
                             'container_host_failure')
        for number in range(5):
            self.zun.add(getattr(uuids, 'c%d' % number))
        self.zun.default_takes = 200
        for start in (20, 640):
            self.zun.at(start, lambda: setattr(self.zun, 'down', True))
            self.zun.at(start + 60, lambda: setattr(self.zun, 'down', False))

        self._run()

        self.assertEqual({STATUS.SUCCEEDED}, set(self._statuses().values()))

    def test_the_wait_for_the_fence_does_not_count(self):
        self.zun.add(uuids.one)
        self.zun.refusals[uuids.one] = zun.Refused(
            code=zun.FENCED_TOO_RECENT, retry_after=700)
        self.zun.at(700, self.zun.refusals.clear)

        self._run()

        self.assertEqual(STATUS.SUCCEEDED, self._statuses()[uuids.one])

    def test_what_was_being_created_is_left_alone(self):
        # Zun answers with a move that has ended, and sets it to Error.
        self.zun.add(uuids.one)
        self.zun.evacuate = lambda resource_type, uuid: dict(self.zun.record(
            uuid, status=zun.MOVE_ABANDONED,
            reason='move.was-being-created', detail='made anew by its owner'))

        # Does not raise.
        self._run()

        self.assertEqual(STATUS.IGNORED, self._statuses()[uuids.one])
        self.assertEqual('move.was-being-created', self._reason(uuids.one))

    def test_what_was_deleted_on_the_way_is_left_alone(self):
        self.zun.add(uuids.one)
        self.zun.evacuate = lambda resource_type, uuid: dict(self.zun.record(
            uuid, status=zun.MOVE_ABANDONED,
            reason='move.deleted', detail='deleted by its owner'))

        # Does not raise.
        self._run()

        self.assertEqual(STATUS.IGNORED, self._statuses()[uuids.one])
        self.assertEqual('move.deleted', self._reason(uuids.one))
