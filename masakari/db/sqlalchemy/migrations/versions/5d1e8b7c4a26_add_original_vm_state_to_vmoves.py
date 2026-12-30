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

"""Add original_vm_state to vmoves

Revision ID: 5d1e8b7c4a26
Revises: c2f4a7e91b30
Create Date: 2026-12-30 10:00:00.000000
"""

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = '5d1e8b7c4a26'
down_revision = 'c2f4a7e91b30'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('vmoves', sa.Column('original_vm_state',
                                      sa.String(length=255), nullable=True))
