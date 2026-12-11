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

import fixtures
import os_resource_classes as orc
from oslo_serialization import jsonutils
from oslo_utils.fixture import uuidsentinel as uuids

from placement import direct
from placement import exception
from placement.objects import allocation as alloc_obj
from placement.objects import project as project_obj
from placement.objects import resource_provider as rp_obj
from placement.tests.functional import base


class TestAllocationProjectCreateRace(base.TestCase):
    """Test that two allocation update request racing to create the project in
    the database. This test is added to reproduce the bug
    https://storyboard.openstack.org/#!/story/2009159 where the transaction
    that lost the project creation race fails as it tries to read the created
    project in the same transaction which is inactive due to the previous
    'Duplicate entry' error.
    """

    def setUp(self):
        super(TestAllocationProjectCreateRace, self).setUp()

        # Create resource provider and inventory for tests
        conf = self.conf_fixture.conf
        rp_data = jsonutils.dump_as_bytes({
            'name': 'a provider',
            'uuid': uuids.rp,
        })
        inv_data = jsonutils.dump_as_bytes({
            'inventories': {
                orc.VCPU: {
                    'total': 5,
                }
            },
            'resource_provider_generation': 0,
        })
        self.headers = {
            'x-auth-token': 'admin',
            'content-type': 'application/json',
            'OpenStack-API-Version': 'placement 1.38',
            'X_ROLES': 'admin,service'
        }
        with direct.PlacementDirect(conf) as client:
            # Create a resource provider
            url = '/resource_providers'
            resp = client.post(url, data=rp_data, headers=self.headers)
            self.assertEqual(200, resp.status_code)

            # Add inventory to the resource provider
            url = '/resource_providers/%s/inventories' % uuids.rp
            resp = client.put(url, data=inv_data, headers=self.headers)
            self.assertEqual(200, resp.status_code)

        # simulate that when the below allocation update call tries to fetch
        # the project it gets ProjectNotFound but at the same time a
        # "parallel" transaction creates the project, so the project creation
        # will fail
        real_get_project = project_obj.Project.get_by_external_id

        def fake_get_project(cls, ctx, external_id):
            if not hasattr(fake_get_project, 'called'):
                proj = project_obj.Project(ctx, external_id=external_id)
                proj.create()
                fake_get_project.called = True
                raise exception.ProjectNotFound(external_id)
            else:
                return real_get_project(ctx, external_id)

        self.useFixture(
            fixtures.MonkeyPatch(
                'placement.objects.project.Project.get_by_external_id',
                fake_get_project)
        )

    def test_set_allocations_for_consumer(self):
        alloc_data = jsonutils.dump_as_bytes({
            'allocations': {
                uuids.rp: {
                    'resources': {
                        orc.VCPU: 1,
                    },
                }
            },
            'project_id': uuids.project,
            'user_id': uuids.user,
            'consumer_generation': None,
            'consumer_type': 'INSTANCE',
        })
        conf = self.conf_fixture.conf
        with direct.PlacementDirect(conf) as client:
            # Create allocations
            url = '/allocations/%s' % uuids.consumer
            resp = client.put(url, data=alloc_data, headers=self.headers)

            # https://storyboard.openstack.org/#!/story/2009159 The expected
            # behavior would be that the allocation update succeeds as the
            # transaction can fetch the Project created by a racing transaction
            self.assertEqual(204, resp.status_code)

    def test_set_allocations(self):
        alloc_data = jsonutils.dump_as_bytes({
            uuids.consumer: {
                'project_id': uuids.project,
                'user_id': uuids.user,
                'consumer_generation': None,
                'consumer_type': 'INSTANCE',
                'allocations': {
                    uuids.rp: {
                        'resources': {
                            orc.VCPU: 1,
                        },
                    }
                }
            }
        })
        conf = self.conf_fixture.conf
        with direct.PlacementDirect(conf) as client:
            # Create allocations
            url = '/allocations'
            resp = client.post(url, data=alloc_data, headers=self.headers)
            self.assertEqual(204, resp.status_code)

    def test_reshape(self):
        alloc_data = jsonutils.dump_as_bytes({
            'allocations': {
                uuids.consumer: {
                    'allocations': {
                        uuids.rp: {
                            'resources': {
                                orc.VCPU: 1,
                            },
                        }
                    },
                    'project_id': uuids.project,
                    'user_id': uuids.user,
                    'consumer_generation': None,
                    'consumer_type': 'INSTANCE',
                }
            },
            'inventories': {
                uuids.rp: {
                    'inventories': {
                        orc.VCPU: {
                            'total': 5,
                        }
                    },
                    'resource_provider_generation': 1,
                }
            }
        })
        conf = self.conf_fixture.conf
        with direct.PlacementDirect(conf) as client:
            # Create allocations
            url = '/reshaper'
            resp = client.post(url, data=alloc_data, headers=self.headers)
            self.assertEqual(204, resp.status_code)


class TestAllocationRetryTransactionIsolation(base.TestCase):
    """Verify that allocation conflict retries run in fresh DB transactions.

    When PUT /allocations/{consumer_uuid} or POST /allocations hits a
    ResourceProviderConcurrentUpdateDetected conflict, each retry attempt must
    roll back its writer transaction (including any consumer updates) and open
    a new transaction so that capacity checks under REPEATABLE-READ isolation
    do not reuse a stale snapshot.
    """

    def setUp(self):
        super(TestAllocationRetryTransactionIsolation, self).setUp()
        self.headers = {
            'x-auth-token': 'admin',
            'content-type': 'application/json',
            'OpenStack-API-Version': 'placement 1.38',
            'X_ROLES': 'admin,service',
        }
        conf = self.conf_fixture.conf
        with direct.PlacementDirect(conf) as client:
            resp = client.post(
                '/resource_providers',
                data=jsonutils.dump_as_bytes({
                    'name': 'rp1',
                    'uuid': uuids.rp,
                }),
                headers=self.headers)
            self.assertEqual(200, resp.status_code)
            resp = client.put(
                '/resource_providers/%s/inventories' % uuids.rp,
                data=jsonutils.dump_as_bytes({
                    'inventories': {
                        orc.MEMORY_MB: {
                            'total': 1024,
                        },
                    },
                    'resource_provider_generation': 0,
                }),
                headers=self.headers)
            self.assertEqual(200, resp.status_code)

    def _allocate(self, client, consumer_uuid, used,
                  project_id=uuids.project, user_id=uuids.user,
                  consumer_generation=None, consumer_type='INSTANCE'):
        return client.put(
            '/allocations/%s' % consumer_uuid,
            data=jsonutils.dump_as_bytes({
                'allocations': {
                    uuids.rp: {
                        'resources': {
                            orc.MEMORY_MB: used,
                        },
                    },
                },
                'project_id': project_id,
                'user_id': user_id,
                'consumer_generation': consumer_generation,
                'consumer_type': consumer_type,
            }),
            headers=self.headers)

    def _run_conflict_race(self, client, submit_func, consumer_c_used=512):
        """Force a resource provider generation conflict on attempt 1 and a
        capacity-exhausting allocation before attempt 2.
        """
        real_replace_all = alloc_obj.replace_all
        real_in_tx = alloc_obj.replace_all_in_transaction
        real_get_rp = rp_obj.ResourceProvider.get_by_uuid
        seen_sessions = []
        state = {'raced_attempt1': False, 'raced_attempt2': False}

        def hooked_replace_all(context, alloc_list, **kwargs):
            # Trigger a concurrent allocation after Request B has loaded rp
            # (with stale generation) but before attempt 1 starts writing.
            if not state['raced_attempt1']:
                state['raced_attempt1'] = True
                resp = self._allocate(client, uuids.consumer_a, 512)
                self.assertEqual(204, resp.status_code)
            return real_replace_all(context, alloc_list, **kwargs)

        def hooked_in_tx(context, allocs):
            if any(a.consumer.uuid == uuids.consumer_b for a in allocs):
                if seen_sessions:
                    # Previous attempt's session must have closed/rolled back
                    # before the retry begins.
                    self.assertFalse(seen_sessions[-1].in_transaction())
                seen_sessions.append(context.session)
            return real_in_tx(context, allocs)

        def hooked_get_rp(cls, context, rp_uuid):
            # During retry reload for consumer_b (outside any writer
            # transaction), simulate a second concurrent consumer taking the
            # remaining capacity.
            if (state['raced_attempt1'] and not state['raced_attempt2'] and
                    len(seen_sessions) == 1):
                state['raced_attempt2'] = True
                resp = self._allocate(
                    client, uuids.consumer_c, consumer_c_used)
                self.assertEqual(204, resp.status_code)
            return real_get_rp(context, rp_uuid)

        self.useFixture(fixtures.MonkeyPatch(
            'placement.objects.allocation.replace_all',
            hooked_replace_all))
        self.useFixture(fixtures.MonkeyPatch(
            'placement.objects.allocation.replace_all_in_transaction',
            hooked_in_tx))
        self.useFixture(fixtures.MonkeyPatch(
            'placement.objects.resource_provider.'
            'ResourceProvider.get_by_uuid',
            classmethod(hooked_get_rp)))

        resp = submit_func()
        self.assertEqual(409, resp.status_code)
        self.assertEqual(2, len(seen_sessions))
        self.assertIsNot(seen_sessions[0], seen_sessions[1])

        # Verify total usage never exceeded capacity.
        usage_resp = client.get(
            '/resource_providers/%s/usages' % uuids.rp,
            headers=self.headers)
        self.assertEqual(200, usage_resp.status_code)
        self.assertEqual(
            {orc.MEMORY_MB: 1024},
            usage_resp.json()['usages'])

    def test_put_allocations_retry_uses_fresh_transaction(self):
        conf = self.conf_fixture.conf
        with direct.PlacementDirect(conf) as client:
            self._run_conflict_race(
                client,
                lambda: self._allocate(client, uuids.consumer_b, 512))

    def test_post_allocations_retry_uses_fresh_transaction(self):
        conf = self.conf_fixture.conf
        with direct.PlacementDirect(conf) as client:
            payload = jsonutils.dump_as_bytes({
                uuids.consumer_b: {
                    'project_id': uuids.project,
                    'user_id': uuids.user,
                    'consumer_generation': None,
                    'consumer_type': 'INSTANCE',
                    'allocations': {
                        uuids.rp: {
                            'resources': {
                                orc.MEMORY_MB: 512,
                            },
                        },
                    },
                },
            })
            self._run_conflict_race(
                client,
                lambda: client.post(
                    '/allocations', data=payload, headers=self.headers))

    def test_consumer_update_persists_across_retry(self):
        """Consumer attribute changes must be re-applied in the retry
        transaction after attempt 1 rolls back on an RP generation conflict.
        """
        conf = self.conf_fixture.conf
        with direct.PlacementDirect(conf) as client:
            # Create consumer_b with initial project/user/type and 256 MB.
            resp = self._allocate(
                client, uuids.consumer_b, 256,
                project_id=uuids.project_1, user_id=uuids.user_1,
                consumer_generation=None, consumer_type='TYPE_A')
            self.assertEqual(204, resp.status_code)

            real_replace_all = alloc_obj.replace_all
            real_in_tx = alloc_obj.replace_all_in_transaction
            seen_sessions = []
            raced = {'done': False}

            def hooked_replace_all(context, alloc_list, **kwargs):
                if not raced['done']:
                    raced['done'] = True
                    r = self._allocate(client, uuids.consumer_a, 256)
                    self.assertEqual(204, r.status_code)
                return real_replace_all(context, alloc_list, **kwargs)

            def hooked_in_tx(context, allocs):
                if any(a.consumer.uuid == uuids.consumer_b for a in allocs):
                    if seen_sessions:
                        self.assertFalse(seen_sessions[-1].in_transaction())
                    seen_sessions.append(context.session)
                return real_in_tx(context, allocs)

            self.useFixture(fixtures.MonkeyPatch(
                'placement.objects.allocation.replace_all',
                hooked_replace_all))
            self.useFixture(fixtures.MonkeyPatch(
                'placement.objects.allocation.replace_all_in_transaction',
                hooked_in_tx))

            # Update consumer_b's project, user, consumer_type, and usage.
            resp = self._allocate(
                client, uuids.consumer_b, 512,
                project_id=uuids.project_2, user_id=uuids.user_2,
                consumer_generation=1, consumer_type='TYPE_B')
            self.assertEqual(204, resp.status_code)
            self.assertEqual(2, len(seen_sessions))
            self.assertIsNot(seen_sessions[0], seen_sessions[1])

            # Confirm the consumer attributes were persisted on the retry.
            get_resp = client.get(
                '/allocations/%s' % uuids.consumer_b,
                headers=self.headers)
            self.assertEqual(200, get_resp.status_code)
            body = get_resp.json()
            self.assertEqual(uuids.project_2, body['project_id'])
            self.assertEqual(uuids.user_2, body['user_id'])
            self.assertEqual('TYPE_B', body['consumer_type'])
            self.assertEqual(
                512,
                body['allocations'][uuids.rp]['resources'][orc.MEMORY_MB])

    def test_consumer_update_rolls_back_on_retry_failure(self):
        """Consumer attribute changes must roll back when the retry fails due
        to capacity exhaustion.
        """
        conf = self.conf_fixture.conf
        with direct.PlacementDirect(conf) as client:
            resp = self._allocate(
                client, uuids.consumer_b, 256,
                project_id=uuids.project_1, user_id=uuids.user_1,
                consumer_generation=None, consumer_type='TYPE_A')
            self.assertEqual(204, resp.status_code)

            self._run_conflict_race(
                client,
                lambda: self._allocate(
                    client, uuids.consumer_b, 512,
                    project_id=uuids.project_2, user_id=uuids.user_2,
                    consumer_generation=1, consumer_type='TYPE_B'),
                consumer_c_used=256)

            get_resp = client.get(
                '/allocations/%s' % uuids.consumer_b,
                headers=self.headers)
            self.assertEqual(200, get_resp.status_code)
            body = get_resp.json()
            self.assertEqual(uuids.project_1, body['project_id'])
            self.assertEqual(uuids.user_1, body['user_id'])
            self.assertEqual('TYPE_A', body['consumer_type'])
            self.assertEqual(
                256,
                body['allocations'][uuids.rp]['resources'][orc.MEMORY_MB])
