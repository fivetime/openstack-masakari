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

from oslo_config import cfg

container_host_failure_group = cfg.OptGroup(
    'container_host_failure',
    title='Container host failure recovery options',
    help="""
Recovery of the containers and capsules Zun ran on a failed host. It is used
for the hosts of failover segments whose service type is ``container``.
""")

container_host_failure_opts = [
    cfg.StrOpt('catalog_info',
               default='container::public',
               help="""
Match this value when searching for Zun in the service catalog. Format is
<service_type>:<service_name>:<interface>; the name may be empty.
"""),
    cfg.StrOpt('ca_certificates_file',
               help='Location of ca certificates file to use for requests to '
                    'Zun.'),
    cfg.BoolOpt('api_insecure',
                default=False,
                help='Allow to perform insecure SSL requests to Zun.'),
    cfg.IntOpt('api_timeout',
               default=60,
               min=1,
               max=120,
               help='Seconds to wait for an answer of Zun.'),
    cfg.IntOpt('max_concurrent_moves',
               default=10,
               min=1,
               help="""
How many containers and capsules of a host may be on the move at a time. One
that only waits for a host with room does not count.
"""),
    cfg.IntOpt('move_timeout',
               default=1800,
               min=60,
               help="""
Seconds a move may take, counted from when Zun accepted it. A move that is not
done by then is abandoned: Zun gives the volumes and ports back and sets the
container or capsule to Error. The time one waits for its turn does not count.
"""),
    cfg.IntOpt('abandon_timeout',
               default=300,
               min=10,
               help="""
Seconds to wait for Zun to have abandoned a move before it is reported as
failed while Zun is still at it.
"""),
    cfg.IntOpt('poll_interval',
               default=5,
               min=1,
               help='Seconds between two looks at the moves of a host.'),
    cfg.IntOpt('resubmit_interval',
               default=90,
               min=60,
               help="""
Seconds after which Zun is asked for a move again that is not done. This does
not start a second one; it drives on one that has stopped, because no host had
room or because the zun-api that worked on it went away. Zun leaves alone what
was worked on within the last 60 seconds, so that a value close to that has
every other request do nothing.
"""),
]


def register_opts(conf):
    conf.register_group(container_host_failure_group)
    conf.register_opts(container_host_failure_opts,
                       group=container_host_failure_group)


def list_opts():
    return {
        container_host_failure_group: container_host_failure_opts
    }
