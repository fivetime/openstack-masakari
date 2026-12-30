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

"""Recovery of the containers and capsules of a failed Zun host.

Zun moves them, asynchronously; this decides which, how many at a time and
for how long, and records what became of each in a vmove. The vmoves and
Zun's own records are all the state there is, so a recovery that was cut
short is taken up by running it again for the same notification: what was
under way is followed, what has ended is left alone.
"""

import datetime
import time

from oslo_log import log as logging
from oslo_utils import strutils
from oslo_utils import timeutils

from masakari.compute import zun
import masakari.conf
from masakari import exception
from masakari import objects
from masakari.objects import fields

CONF = masakari.conf.CONF
LOG = logging.getLogger(__name__)

# The service type of the failover segments whose hosts run Zun.
SERVICE_TYPE = 'container'

OPEN = (fields.VMoveStatus.PENDING, fields.VMoveStatus.ONGOING)
# What the database may have cut off, or rounded up, of a time.
TIME_SLACK = datetime.timedelta(seconds=2)
# How far the clocks of Masakari and Zun may be apart.
CLOCK_SLACK = datetime.timedelta(minutes=5)
# An engine that processes a notification shows it this often. One that was
# not shown for STALE_AFTER seconds has lost its engine.
KEEP_ALIVE_INTERVAL = 30
STALE_AFTER = 600

# The refusals after which something stays where it is, and that is no
# failure of the recovery.
LEFT_ALONE = {
    zun.FINISHED: 'it was not running when its host failed',
    zun.BEING_DELETED: 'it is being deleted',
    zun.NO_COMPATIBLE_HOST: 'no other host can run it; it can only be '
                            'recovered with its host',
}
# The same for a move that Zun had accepted.
NOTHING_TO_MOVE = {
    zun.WAS_BEING_CREATED: 'its owner has to create it again',
    zun.DELETED: 'it was deleted on the way',
}

# The message of a vmove that did not succeed starts with one of these, or
# with a code of Zun, and a colon. Alerts are made of them.
MOVE_FAILED = 'recovery.move-failed'
MOVE_ABANDONED = 'recovery.move-abandoned'
ABANDON_STUCK = 'recovery.abandon-stuck'
NOT_ACCEPTED = 'recovery.not-accepted'
HOST_NOT_FENCED = 'recovery.host-not-fenced'
REJECTED = 'recovery.rejected'
ZUN_UNAVAILABLE = 'recovery.zun-unavailable'
NOT_ON_HOST = 'recovery.not-on-host'


def is_container_segment(segment):
    return (segment.service_type or '').lower() == SERVICE_TYPE


class KeepAlive(object):
    """Shows other engines that a notification is being processed."""

    def __init__(self, notification):
        self.notification = notification
        self.shown = time.monotonic()

    def __call__(self):
        if time.monotonic() - self.shown < KEEP_ALIVE_INTERVAL:
            return
        # Refused when another engine took it, or it expired.
        if not self.notification.claim(fields.NotificationStatus.RUNNING):
            raise exception.NotificationTakenOverException()
        self.shown = time.monotonic()


class _Move(object):
    def __init__(self, vmove):
        self.vmove = vmove
        self.uuid = vmove.instance_uuid
        # Zun's record, once it was seen by this run.
        self.record = None
        self.asked_first = None
        self.ask_next = 0
        self.abandoned = None
        self.problem = None

    @property
    def open(self):
        return self.vmove.status in OPEN

    @property
    def pending(self):
        return self.vmove.status == fields.VMoveStatus.PENDING

    @property
    def takes_a_slot(self):
        if self.vmove.status != fields.VMoveStatus.ONGOING:
            return False
        # Zun keeps one that found no room in `scheduling`; it costs
        # nothing, and a smaller one may still fit.
        return not (self.record and
                    self.record['status'] == zun.MOVE_SCHEDULING and
                    self.asked_first is not None and
                    time.monotonic() - self.asked_first >=
                    CONF.container_host_failure.resubmit_interval)


class ContainerHostRecovery(object):

    def __init__(self, context, host_name, notification_uuid,
                 keep_alive=lambda: None, client=None):
        self.context = context
        self.host = host_name
        self.notification_uuid = notification_uuid
        self.keep_alive = keep_alive
        self.zun = client or zun.API(context)
        self.conf = CONF.container_host_failure
        self.not_fenced = False
        self.ask_none_before = 0
        self.unavailable_since = None

    def _vmoves(self):
        return list(objects.VMoveList.get_all_vmoves(
            self.context, self.notification_uuid))

    def _patiently(self, ask, *args):
        """Ask Zun until it answers: its API may be failing over itself."""
        give_up = time.monotonic() + self.conf.move_timeout
        while True:
            self.keep_alive()
            try:
                return ask(*args)
            except zun.Unavailable as e:
                if time.monotonic() >= give_up:
                    raise exception.HostRecoveryFailureException(
                        message=str(e))
                LOG.warning("Recovery of host '%(host)s' waits for Zun: "
                            "%(error)s", {'host': self.host, 'error': e})
            except zun.Rejected as e:
                raise exception.HostRecoveryFailureException(message=str(e))
            time.sleep(self.conf.poll_interval)

    def may_run(self):
        """Whether the host is off, or was when a recovery of it began."""
        return bool(self._vmoves()) or self._patiently(
            self.zun.is_host_fenced, self.host)

    def _prepare(self):
        """Record what is to be moved, but for what is recorded already."""
        label = CONF.host_failure.ha_enabled_instance_metadata_key
        known = {vmove.instance_uuid for vmove in self._vmoves()}
        for resource_type in (zun.CONTAINER, zun.CAPSULE):
            for found in self._patiently(
                    self.zun.labelled, resource_type, self.host, label):
                if found['uuid'] in known or not strutils.bool_from_string(
                        (found.get('labels') or {}).get(label, False)):
                    continue
                vmove = objects.VMove(context=self.context)
                vmove.instance_uuid = found['uuid']
                vmove.instance_name = found.get('name') or ''
                vmove.resource_type = resource_type
                vmove.notification_uuid = self.notification_uuid
                vmove.source_host = self.host
                vmove.status = fields.VMoveStatus.PENDING
                vmove.type = fields.VMoveType.EVACUATION
                vmove.create()

    def _end(self, move, status, message=None, dest_host=None):
        vmove = move.vmove
        vmove.status = status
        vmove.end_time = timeutils.utcnow()
        if message:
            vmove.message = message
        if dest_host:
            vmove.dest_host = dest_host
        vmove.save()
        what = {'type': vmove.resource_type, 'uuid': move.uuid,
                'host': self.host, 'dest': dest_host, 'why': message}
        if status == fields.VMoveStatus.SUCCEEDED:
            LOG.info("Moved %(type)s %(uuid)s from host '%(host)s' to "
                     "'%(dest)s'.", what)
        elif status == fields.VMoveStatus.IGNORED:
            LOG.warning("Left %(type)s %(uuid)s of host '%(host)s' alone: "
                        "%(why)s", what)
        else:
            LOG.error("Failed to move %(type)s %(uuid)s from host "
                      "'%(host)s': %(why)s", what)

    def _fail(self, move, code, message):
        self._end(move, fields.VMoveStatus.FAILED,
                  '%s: %s' % (code, message))

    def _has_left(self, move):
        """Settle a move whose container or capsule left the host.

        One that Zun does not find when asked to move it may only be hidden
        from the user of this engine, so what counts is what is on the host.
        """
        if self.zun.is_on_host(move.vmove.resource_type, self.host,
                               move.uuid):
            return False
        since = timeutils.normalize_time(move.vmove.created_at) - CLOCK_SLACK
        record = self.zun.moves(self.host, since).get(move.uuid)
        if (record and record['status'] == zun.MOVE_DONE and
                zun.parse_time(record['created_at']) >= since):
            # Moved for an engine that did not live to write it down.
            self._end(move, fields.VMoveStatus.SUCCEEDED,
                      dest_host=record.get('dest_host'))
        else:
            self._end(move, fields.VMoveStatus.IGNORED,
                      '%s: it is not on the host any more' % NOT_ON_HOST)
        return True

    def _accepted(self, move, record):
        move.record = record
        move.problem = None
        if move.pending:
            move.vmove.status = fields.VMoveStatus.ONGOING
            move.vmove.start_time = zun.parse_time(record['created_at'])
            move.vmove.save()

    def _ask(self, move):
        now = time.monotonic()
        move.ask_next = now + self.conf.resubmit_interval
        if move.asked_first is None:
            move.asked_first = now
        try:
            self._accepted(move, self.zun.evacuate(
                move.vmove.resource_type, move.uuid))
        except zun.Unavailable as e:
            move.problem = str(e)
        except zun.Rejected as e:
            self._fail(move, REJECTED, str(e))
        except exception.NotFound as e:
            move.problem = str(e)
            self._has_left(move)
        except zun.Refused as e:
            self._refused(move, e)

    def _refused(self, move, refusal):
        move.problem = str(refusal)
        code = refusal.refusal
        if code == zun.FENCED_TOO_RECENT:
            # Says nothing about this one, but holds for the whole host.
            wait = refusal.retry_after or self.conf.poll_interval
            self.ask_none_before = time.monotonic() + wait
            move.ask_next = self.ask_none_before
            move.asked_first = None
        elif not move.pending:
            # It was accepted before. That it is refused now is because it
            # has ended in the meantime, which its record tells.
            return
        elif code in LEFT_ALONE:
            self._end(move, fields.VMoveStatus.IGNORED,
                      '%s: %s' % (code, LEFT_ALONE[code]))
        elif code == zun.NOT_FENCED:
            # That may be the host it is on by now.
            if self._has_left(move) or self.zun.is_host_fenced(self.host):
                return
            LOG.error("Host '%s' is not fenced any more. Nothing else is "
                      "moved from it.", self.host)
            self.not_fenced = True

    def _abandon(self, move):
        LOG.warning("The move of %(type)s %(uuid)s from host '%(host)s' is "
                    "not done after %(timeout)d seconds; abandoning it.",
                    {'type': move.vmove.resource_type, 'uuid': move.uuid,
                     'host': self.host, 'timeout': self.conf.move_timeout})
        try:
            move.record = self.zun.abandon(move.vmove.resource_type,
                                           move.uuid) or move.record
        except (exception.NotFound, zun.Refused) as e:
            # It has ended by itself; its record tells how.
            move.problem = str(e)
        except zun.Rejected as e:
            self._fail(move, REJECTED, str(e))
            return
        move.abandoned = time.monotonic()

    def _follow(self, move, record):
        """Act on what Zun has recorded about a move it accepted."""
        started = move.vmove.start_time
        if record is not None and (
                zun.parse_time(record['created_at']) + TIME_SLACK >=
                timeutils.normalize_time(started)):
            move.record = record
            why = '%s %s' % (record.get('reason') or record['status'],
                             record.get('detail') or '')
            if record['status'] == zun.MOVE_DONE:
                self._end(move, fields.VMoveStatus.SUCCEEDED,
                          dest_host=record.get('dest_host'))
                return
            if record.get('reason') in NOTHING_TO_MOVE:
                self._end(move, fields.VMoveStatus.IGNORED, '%s: %s' % (
                    record['reason'], NOTHING_TO_MOVE[record['reason']]))
                return
            if record['status'] in zun.MOVE_ENDS:
                self._fail(move, MOVE_ABANDONED if record['status'] ==
                           zun.MOVE_ABANDONED else MOVE_FAILED, why.strip())
                return

        now = time.monotonic()
        if move.abandoned is not None:
            if now - move.abandoned >= self.conf.abandon_timeout:
                self._fail(move, ABANDON_STUCK,
                           'abandoned after %d seconds, and Zun is still at '
                           'it' % self.conf.move_timeout)
            return
        age = self.zun.now() - timeutils.normalize_time(started)
        if age.total_seconds() >= self.conf.move_timeout:
            self._abandon(move)
        elif now >= move.ask_next:
            self._ask(move)

    def _step(self, moves):
        # Asked for also when there is none to follow: it shows whether Zun
        # answers.
        since = min((timeutils.normalize_time(move.vmove.start_time)
                     for move in moves if not move.pending),
                    default=self.zun.now()) - TIME_SLACK
        records = self.zun.moves(self.host, since)
        self.unavailable_since = None

        for move in moves:
            self.keep_alive()
            if move.vmove.status == fields.VMoveStatus.ONGOING:
                self._follow(move, records.get(move.uuid))

        slots = self.conf.max_concurrent_moves - sum(
            move.takes_a_slot for move in moves)
        for move in moves:
            if not move.pending:
                continue
            now = time.monotonic()
            if self.not_fenced:
                self._fail(move, HOST_NOT_FENCED,
                           'not moved: the host is not fenced any more')
            elif (move.asked_first is not None and
                    now - move.asked_first >= self.conf.move_timeout):
                self._fail(move, NOT_ACCEPTED, 'not within %d seconds: %s' % (
                    self.conf.move_timeout, move.problem))
            elif (slots > 0 and now >= move.ask_next and
                    now >= self.ask_none_before):
                self.keep_alive()
                self._ask(move)
                slots -= move.takes_a_slot

    def _zun_is_gone(self, moves, error):
        now = time.monotonic()
        if self.unavailable_since is None:
            self.unavailable_since = now
        LOG.warning("Recovery of host '%(host)s' waits for Zun: %(error)s",
                    {'host': self.host, 'error': error})
        if now - self.unavailable_since >= self.conf.move_timeout:
            for move in moves:
                self._fail(move, ZUN_UNAVAILABLE,
                           'its state is unknown: %s' % error)

    def run(self):
        self._prepare()
        vmoves = self._vmoves()
        if not vmoves:
            msg = ("Skipped host '%s' recovery as nothing on it is to be "
                   "moved" % self.host)
            LOG.info(msg)
            raise exception.SkipHostRecoveryException(message=msg)

        # Oldest first.
        moves = sorted((_Move(vmove) for vmove in vmoves),
                       key=lambda move: move.vmove.id)
        while True:
            left = [move for move in moves if move.open]
            if not left:
                break
            self.keep_alive()
            try:
                self._step(left)
            except zun.Unavailable as e:
                self._zun_is_gone([move for move in left if move.open], e)
            except zun.Rejected as e:
                raise exception.HostRecoveryFailureException(message=str(e))
            if any(move.open for move in left):
                time.sleep(self.conf.poll_interval)

        failed = sorted(move.uuid for move in moves
                        if move.vmove.status == fields.VMoveStatus.FAILED)
        if self.not_fenced:
            raise exception.HostNotFencedException(
                message="Host '%s' was not fenced any more before all was "
                        "moved. Not moved: %s" % (self.host,
                                                  ','.join(failed)))
        if failed:
            raise exception.HostRecoveryFinalFailureException(
                message="Failed to move '%s' from host '%s'" % (
                    ','.join(failed), self.host))
