# Copyright (c) 2016 NTT DATA
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may
# not use this file except in compliance with the License. You may obtain
# a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
# WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
# License for the specific language governing permissions and limitations
# under the License.

"""Tests for database migrations."""

from alembic import command as alembic_api
from alembic import script as alembic_script
from oslo_db.sqlalchemy import enginefacade
from oslo_db.sqlalchemy import test_fixtures
from oslotest import base as test_base
import sqlalchemy

import masakari.conf
from masakari.db.sqlalchemy import migration


CONF = masakari.conf.CONF


class DatabaseSanityChecks(
    test_fixtures.OpportunisticDBTestMixin,
    test_base.BaseTestCase,
):
    def setUp(self):
        super().setUp()
        self.engine = enginefacade.writer.get_engine()
        self.config = migration._find_alembic_conf()

    def test_single_base_revision(self):
        """Ensure we only have a single base revision.

        There's no good reason for us to have diverging history, so validate
        that only one base revision exists. This will prevent simple errors
        where people forget to specify the base revision. If this fail for your
        change, look for migrations that do not have a 'revises' line in them.
        """
        script = alembic_script.ScriptDirectory.from_config(self.config)
        self.assertEqual(1, len(script.get_bases()))

    def test_single_head_revision(self):
        """Ensure we only have a single head revision.

        There's no good reason for us to have diverging history, so validate
        that only one head revision exists. This will prevent merge conflicts
        adding additional head revision points. If this fail for your change,
        look for migrations with the same 'revises' line in them.
        """
        script = alembic_script.ScriptDirectory.from_config(self.config)
        self.assertEqual(1, len(script.get_heads()))


class MigrationsWalk(
    test_fixtures.OpportunisticDBTestMixin,
    test_base.BaseTestCase,
):
    # Migrations can take a long time, particularly on underpowered CI nodes.
    # Give them some breathing room.
    TIMEOUT_SCALING_FACTOR = 4

    def setUp(self):
        super().setUp()
        self.engine = enginefacade.writer.get_engine()
        self.config = migration._find_alembic_conf()
        self.init_versions = {'8f848eb45d03', '8bdf5929c5a6', '13adff5efb9a'}

    def _migrate_up(self, revision, connection):
        check_method = getattr(self, f'_check_{revision}', None)
        # no tests for the initial revisions
        if revision not in self.init_versions:
            self.assertIsNotNone(
                check_method,
                f"DB Migration {revision} doesn't have a test, add one"
            )

        pre_upgrade = getattr(self, f'_pre_upgrade_{revision}', None)
        if pre_upgrade:
            pre_upgrade(connection)

        alembic_api.upgrade(self.config, revision)

        if check_method:
            check_method(connection)

    def _check_c2f4a7e91b30(self, connection):
        indexes = {
            index['name']: index['column_names'] for index in
            sqlalchemy.inspect(connection).get_indexes('notifications')}

        self.assertEqual(
            ['deleted', 'status', 'created_at'],
            indexes.get('notifications_deleted_status_created_at_idx'))
        self.assertEqual(
            ['deleted', 'generated_time'],
            indexes.get('notifications_deleted_generated_time_idx'))

    def _check_5d1e8b7c4a26(self, connection):
        columns = {column['name']: column for column in
                   sqlalchemy.inspect(connection).get_columns('vmoves')}

        self.assertTrue(columns['original_vm_state']['nullable'])

    def _pre_upgrade_8e3b6f0d9c15(self, connection):
        connection.execute(sqlalchemy.text(
            "INSERT INTO vmoves (uuid, notification_uuid, instance_uuid, "
            "instance_name) VALUES ('u', 'n', 'i', 'vm')"))

    def _check_8e3b6f0d9c15(self, connection):
        # What is there already is of servers.
        self.assertEqual(
            ['server'], [row[0] for row in connection.execute(
                sqlalchemy.text("SELECT resource_type FROM vmoves"))])

    def test_walk_versions(self):
        with self.engine.begin() as connection:
            self.config.attributes['connection'] = connection
            script = alembic_script.ScriptDirectory.from_config(self.config)
            revisions = list(script.walk_revisions())
            # Need revisions from older to newer so the walk works as intended
            revisions.reverse()
            for revision_script in revisions:
                self._migrate_up(revision_script.revision, connection)

    def test_notifications_are_indexed(self):
        with self.engine.begin() as connection:
            self.config.attributes['connection'] = connection
            alembic_api.upgrade(self.config, 'head')
            self._check_c2f4a7e91b30(connection)


class TestMigrationsWalkSQLite(
    MigrationsWalk,
    test_fixtures.OpportunisticDBTestMixin,
    test_base.BaseTestCase,
):
    pass


class TestMigrationsWalkMySQL(
    MigrationsWalk,
    test_fixtures.OpportunisticDBTestMixin,
    test_base.BaseTestCase,
):
    FIXTURE = test_fixtures.MySQLOpportunisticFixture


class TestMigrationsWalkPostgreSQL(
    MigrationsWalk,
    test_fixtures.OpportunisticDBTestMixin,
    test_base.BaseTestCase,
):
    FIXTURE = test_fixtures.PostgresqlOpportunisticFixture
