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

"""Index the notifications table

Revision ID: c2f4a7e91b30
Revises: 13adff5efb9a
Create Date: 2026-12-18 05:00:00.000000
"""

from alembic import op

# revision identifiers, used by Alembic.
revision = 'c2f4a7e91b30'
down_revision = '13adff5efb9a'
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The engine's periodic tasks ask for the notifications of a status,
    # every engine every two minutes.
    op.create_index('notifications_deleted_status_created_at_idx',
                    'notifications', ['deleted', 'status', 'created_at'])
    # The API lists those generated since a time.
    op.create_index('notifications_deleted_generated_time_idx',
                    'notifications', ['deleted', 'generated_time'])
