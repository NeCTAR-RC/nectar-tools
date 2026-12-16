from unittest import mock

from designateclient import exceptions as designate_exc
import glanceclient.exc as glance_exc
from heatclient import exc as heat_exc
from kubernetes.client.rest import ApiException as kube_api_exc
from magnumclient import exceptions as magnum_exc
from novaclient import exceptions as nova_exc

from nectar_tools import auth
from nectar_tools import config
from nectar_tools import exceptions
from nectar_tools.expiry import archiver
from nectar_tools import test
from nectar_tools.tests import fakes
from nectar_tools import utils

CONF = config.CONF
PROJECT = fakes.FakeProject('active')
IMAGE = fakes.FakeImage()


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class NovaArchiverTests(test.TestCase):
    def test_zero_quota(self):
        na = archiver.NovaArchiver(PROJECT)
        with mock.patch.object(na.n_client, 'quotas') as mock_quotas:
            na.zero_quota()
            mock_quotas.delete.assert_called_with(tenant_id=PROJECT.id)

    def test_delete_quota(self):
        na = archiver.NovaArchiver(PROJECT)
        with mock.patch.object(na.n_client, 'quotas') as mock_quotas:
            na.delete_quota()
            mock_quotas.delete.assert_called_with(tenant_id=PROJECT.id)

    def test_is_archive_successful_no_instances(self):
        na = archiver.NovaArchiver(PROJECT)

        with mock.patch.object(na, '_all_instances', return_value=[]):
            self.assertTrue(na.is_archive_successful())

    def test_is_delete_successful_no_instances(self):
        na = archiver.NovaArchiver(PROJECT)

        with mock.patch.object(na, '_all_instances', return_value=[]):
            self.assertTrue(na.is_delete_successful())

    def test_is_delete_successful_with_instances(self):
        na = archiver.NovaArchiver(PROJECT)

        with mock.patch.object(
            na, '_all_instances', return_value=[fakes.FakeInstance()]
        ):
            self.assertFalse(na.is_delete_successful())

    def test_is_archive_instance_has_archive(self):
        na = archiver.NovaArchiver(PROJECT)

        with test.nested(
            mock.patch.object(
                na, '_all_instances', return_value=[fakes.FakeInstance]
            ),
            mock.patch.object(na, '_instance_has_archive', return_value=True),
        ) as (mock_servers, mock_has_archive):
            self.assertTrue(na.is_archive_successful())

    def test_is_archive_instance_no_archive(self):
        na = archiver.NovaArchiver(PROJECT)

        with test.nested(
            mock.patch.object(
                na, '_all_instances', return_value=[fakes.FakeInstance()]
            ),
            mock.patch.object(na, '_instance_has_archive', return_value=False),
        ) as (mock_servers, mock_has_archive):
            self.assertFalse(na.is_archive_successful())

    def test_instance_has_archive_bad_state(self):
        na = archiver.NovaArchiver(PROJECT)
        for state in [
            'image_snapshot_pending',
            'image_snapshot',
            'image_pending_upload',
        ]:
            self.assertFalse(
                na._instance_has_archive(fakes.FakeInstance(task_state=state))
            )

    def test_instance_has_archive_boot_from_volume(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance(image='')
        self.assertTrue(na._instance_has_archive(instance))

    def test_instance_has_archive_boot_from_volume_with_image(self):
        # A rebuilt volume-backed instance reports an image but its root
        # device is still a volume
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance(
            **{
                'os-extended-volumes:volumes_attached': [{'id': 'fake-vol'}],
                'OS-EXT-SRV-ATTR:root_device_name': '/dev/vda',
            }
        )
        attachment = mock.Mock(device='/dev/vda')
        with mock.patch.object(
            na.n_client.volumes,
            'get_server_volumes',
            return_value=[attachment],
        ) as mock_attachments:
            self.assertTrue(na._instance_has_archive(instance))
            mock_attachments.assert_called_once_with(instance.id)

    def test_instance_has_archive_image_with_data_volume(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance(
            **{
                'os-extended-volumes:volumes_attached': [{'id': 'fake-vol'}],
                'OS-EXT-SRV-ATTR:root_device_name': '/dev/vda',
            }
        )
        attachment = mock.Mock(device='/dev/vdb')
        with test.nested(
            mock.patch.object(
                na.n_client.volumes,
                'get_server_volumes',
                return_value=[attachment],
            ),
            mock.patch.object(
                na, '_get_image_by_instance_id', return_value=None
            ),
        ):
            self.assertFalse(na._instance_has_archive(instance))

    def test_instance_has_archive_shelved(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance(status='SHELVED_OFFLOADED')
        self.assertTrue(na._instance_has_archive(instance))

    def test_instance_has_archive_no_image(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance()
        with mock.patch.object(
            na, '_get_image_by_instance_id', return_value=None
        ):
            self.assertFalse(na._instance_has_archive(instance))

    def test_instance_has_archive_image_active(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance()
        image = fakes.FakeImage(nectar_archive='True')
        with mock.patch.object(
            na, '_get_image_by_instance_id', return_value=image
        ):
            self.assertTrue(na._instance_has_archive(instance))

    def test_instance_has_archive_image_in_progress(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance()
        image = fakes.FakeImage(status='queued')
        with mock.patch.object(
            na, '_get_image_by_instance_id', return_value=image
        ) as mock_get_image:
            self.assertFalse(na._instance_has_archive(instance))
            mock_get_image.reset_mock()
            mock_get_image.return_value = fakes.FakeImage(status='saving')
            self.assertFalse(na._instance_has_archive(instance))

    def test_instance_has_archive_image_error(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance()
        image = fakes.FakeImage(status='error')
        with mock.patch.object(
            na, '_get_image_by_instance_id', return_value=image
        ):
            self.assertFalse(na._instance_has_archive(instance))

    def test_archive_instance(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance(status='SHUTDOWN', vm_state='stopped')
        with (
            mock.patch.object(na.n_client, 'servers') as mock_servers,
            mock.patch.object(na, 'g_client') as mock_glance,
        ):
            na._archive_instance(instance)
            mock_servers.create_image.assert_called_with(
                instance.id,
                f'{instance.id}_archive',
                metadata={'nectar_archive': 'True'},
            )
            mock_glance.images.update.assert_called_once_with(
                mock_servers.create_image.return_value, owner=PROJECT.id
            )

    def test_archive_instance_active(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance()
        with mock.patch.object(na.n_client, 'servers') as mock_servers:
            na._archive_instance(instance)
            mock_servers.stop.assert_called_with(instance.id)
            mock_servers.create_image.assert_not_called()

    def test_archive_instance_increment_meta(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance(
            status='SHUTDOWN',
            vm_state='stopped',
            metadata={'archive_attempts': '1'},
        )
        with mock.patch.object(na.n_client, 'servers') as mock_servers:
            na._archive_instance(instance)
            metadata = {'archive_attempts': '2'}
            mock_servers.set_meta.assert_called_with(instance.id, metadata)
            mock_servers.create_image.assert_called_with(
                instance.id,
                f'{instance.id}_archive',
                metadata={'nectar_archive': 'True'},
            )

    def test_archive_instance_error(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance(status='ERROR')
        with mock.patch.object(na.n_client, 'servers') as mock_servers:
            na._archive_instance(instance)
            mock_servers.create_image.assert_not_called()

    def test_archive_instance_deleted(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance(status='DELETED')
        with mock.patch.object(na.n_client, 'servers') as mock_servers:
            na._archive_instance(instance)
            mock_servers.delete.assert_called_with(instance.id)
            mock_servers.create_image.assert_not_called()

    def test_archive_instance_bad_task_states(self):
        na = archiver.NovaArchiver(PROJECT)

        with mock.patch.object(na.n_client, 'servers') as mock_servers:
            for state in [
                'suspending',
                'image_snapshot_pending',
                'deleting',
                'image_snapshot',
                'image_pending_upload',
            ]:
                instance = fakes.FakeInstance(
                    status='SHUTOFF', task_state=state
                )
                na._archive_instance(instance)

            mock_servers.create_image.assert_not_called()

    def test_stop_resources(self):
        na = archiver.NovaArchiver(PROJECT)
        instance1 = fakes.FakeInstance()
        instance2 = fakes.FakeInstance(id='fake2')

        with test.nested(
            mock.patch.object(
                na, '_all_instances', return_value=[instance1, instance2]
            ),
            mock.patch.object(na, '_lock_instance'),
            mock.patch.object(na, '_stop_instance'),
        ) as (mock__all_instances, mock_lock_instance, mock_stop_instance):
            na.stop_resources()
            mock_lock_instance.assert_has_calls(
                [mock.call(instance1), mock.call(instance2)]
            )
            self.assertEqual(mock_lock_instance.call_count, 2)
            mock_stop_instance.assert_has_calls(
                [mock.call(instance1), mock.call(instance2)]
            )
            self.assertEqual(mock_stop_instance.call_count, 2)

    def test_archive_resources(self):
        na = archiver.NovaArchiver(PROJECT)
        instance1 = fakes.FakeInstance()
        instance2 = fakes.FakeInstance(id='fake2')

        with test.nested(
            mock.patch.object(
                na, '_all_instances', return_value=[instance1, instance2]
            ),
            mock.patch.object(na, '_instance_has_archive'),
            mock.patch.object(na, '_delete_instance'),
            mock.patch.object(na, '_archive_instance'),
        ) as (
            mock__all_instances,
            mock_has_archive,
            mock_delete,
            mock_archive,
        ):
            mock_has_archive.return_value = False
            na.archive_resources()
            mock_archive.assert_has_calls(
                [mock.call(instance1), mock.call(instance2)]
            )
            self.assertEqual(mock_archive.call_count, 2)

    def test_archive_resources_already_archived(self):
        na = archiver.NovaArchiver(PROJECT)
        instance1 = fakes.FakeInstance()
        instance2 = fakes.FakeInstance(id='fake2')

        with test.nested(
            mock.patch.object(
                na, '_all_instances', return_value=[instance1, instance2]
            ),
            mock.patch.object(na, '_instance_has_archive'),
            mock.patch.object(na, '_delete_instance'),
            mock.patch.object(na, '_archive_instance'),
        ) as (
            mock__all_instances,
            mock_has_archive,
            mock_delete,
            mock_archive,
        ):
            mock_has_archive.return_value = True
            na.archive_resources()
            mock_delete.assert_has_calls(
                [mock.call(instance1), mock.call(instance2)]
            )
            self.assertEqual(mock_delete.call_count, 2)

    def test_delete_resources_ready(self):
        na = archiver.NovaArchiver(PROJECT)
        instance1 = fakes.FakeInstance()
        instance2 = fakes.FakeInstance(id='fake2')

        with test.nested(
            mock.patch.object(
                na, '_all_instances', return_value=[instance1, instance2]
            ),
            mock.patch.object(na, '_instance_has_archive'),
            mock.patch.object(na, '_delete_instance'),
        ) as (mock__all_instances, mock_has_archive, mock_delete_instance):
            mock_has_archive.return_value = True
            na.delete_resources()
            mock_delete_instance.assert_has_calls(
                [mock.call(instance1), mock.call(instance2)]
            )
            self.assertEqual(mock_delete_instance.call_count, 2)

    def test_delete_resources_not_ready(self):
        na = archiver.NovaArchiver(PROJECT)
        instance1 = fakes.FakeInstance()
        instance2 = fakes.FakeInstance(id='fake2')

        with test.nested(
            mock.patch.object(
                na, '_all_instances', return_value=[instance1, instance2]
            ),
            mock.patch.object(na, '_instance_has_archive'),
            mock.patch.object(na, '_delete_instance'),
        ) as (mock__all_instances, mock_has_archive, mock_delete_instance):
            mock_has_archive.return_value = False
            na.delete_resources()
            mock_delete_instance.assert_not_called()

    def test_delete_resources_force(self):
        na = archiver.NovaArchiver(PROJECT)
        instance1 = fakes.FakeInstance()
        instance2 = fakes.FakeInstance(id='fake2')

        with test.nested(
            mock.patch.object(
                na, '_all_instances', return_value=[instance1, instance2]
            ),
            mock.patch.object(na, '_instance_has_archive'),
            mock.patch.object(na, '_delete_instance'),
        ) as (mock__all_instances, mock_has_archive, mock_delete_instance):
            mock_has_archive.return_value = False
            na.delete_resources(force=True)
            mock_delete_instance.assert_has_calls(
                [mock.call(instance1), mock.call(instance2)]
            )
            self.assertEqual(mock_delete_instance.call_count, 2)

    def test_enable_resources(self):
        na = archiver.NovaArchiver(PROJECT)
        instance1 = fakes.FakeInstance(locked_reason='expiry_locked')
        with test.nested(
            mock.patch.object(na, '_all_instances', return_value=[instance1]),
            mock.patch.object(na, '_unlock_instance'),
        ) as (mock_all_instances, mock_unlock):
            na.enable_resources()
            mock_unlock.assert_called_once_with(instance1)

    def test_enable_resources_bad_reason(self):
        na = archiver.NovaArchiver(PROJECT)
        instance1 = fakes.FakeInstance(locked_reason='Because of bad things')
        with test.nested(
            mock.patch.object(na, '_all_instances', return_value=[instance1]),
            mock.patch.object(na, '_unlock_instance'),
        ) as (mock_all_instances, mock_unlock):
            na.enable_resources()
            mock_unlock.assert_not_called()

    def test_enable_resources_metadata(self):
        na = archiver.NovaArchiver(PROJECT)
        instance1 = fakes.FakeInstance(metadata={'expiry_locked': 'True'})
        with test.nested(
            mock.patch.object(na, '_all_instances', return_value=[instance1]),
            mock.patch.object(na, '_unlock_instance'),
        ) as (mock_all_instances, mock_unlock):
            na.enable_resources()
            mock_unlock.assert_called_once_with(instance1)

    def test_enable_resources_no_metadata(self):
        na = archiver.NovaArchiver(PROJECT)
        instance1 = fakes.FakeInstance()
        with test.nested(
            mock.patch.object(na, '_all_instances', return_value=[instance1]),
            mock.patch.object(na, '_unlock_instance'),
        ) as (mock_all_instances, mock_unlock):
            na.enable_resources()
            mock_unlock.assert_not_called()

    def test_enable_resources_security(self):
        na = archiver.NovaArchiver(PROJECT)
        instance1 = fakes.FakeInstance(metadata={'security_ticket': 123})
        with test.nested(
            mock.patch.object(na, '_all_instances', return_value=[instance1]),
            mock.patch.object(na, '_unlock_instance'),
        ) as (mock_all_instances, mock_unlock):
            na.enable_resources()
            mock_unlock.assert_not_called()

    def test_delete_archives(self):
        na = archiver.NovaArchiver(PROJECT)
        image1 = fakes.FakeImage()
        image2 = fakes.FakeImage(id='fake2')

        with test.nested(
            mock.patch.object(
                na, '_get_project_images', return_value=[image1, image2]
            ),
            mock.patch.object(na, 'g_client'),
        ) as (mock_get_images, mock_glance):
            mock_get_images.return_value = [image1, image2]
            na.delete_archives()
            mock_get_images.assert_called_with()
            mock_glance.images.delete.assert_has_calls(
                [mock.call(image1.id), mock.call(image2.id)]
            )
            self.assertEqual(mock_glance.images.delete.call_count, 2)

    def test_all_instances_retry_soft(self):
        na = archiver.NovaArchiver(PROJECT)
        i1 = fakes.FakeInstance(id='i1')
        i2 = fakes.FakeInstance(id='i2')

        def fake_list(search_opts):
            if 'marker' in search_opts:
                return []
            else:
                return [i1, i2]

        # Simulate a single 504 failure
        with mock.patch.object(na, 'n_client') as mock_nova:
            mock_nova.servers.list.side_effect = [
                nova_exc.ClientException(code=504),
                [i1, i2],
                [],
            ]
            instances = na._all_instances()
            self.assertEqual(3, mock_nova.servers.list.call_count)
            self.assertEqual([i1, i2], instances)

    def test_all_instances_retry_hard(self):
        na = archiver.NovaArchiver(PROJECT)

        # Simulate a repeated 504 failure
        with mock.patch.object(na, 'n_client') as mock_nova:
            mock_nova.servers.list.side_effect = nova_exc.ClientException(
                code=504
            )
            self.assertRaises(nova_exc.ClientException, na._all_instances)
            self.assertTrue(mock_nova.servers.list.call_count > 2)

    def test_all_instances(self):
        na = archiver.NovaArchiver(PROJECT)
        i1 = fakes.FakeInstance(id='i1')
        i2 = fakes.FakeInstance(id='i2')

        def fake_list(search_opts):
            if 'marker' in search_opts:
                return []
            else:
                return [i1, i2]

        with mock.patch.object(na, 'n_client') as mock_nova:
            mock_nova.servers.list.side_effect = fake_list
            instances = na._all_instances()
            self.assertEqual(2, mock_nova.servers.list.call_count)
            self.assertEqual([i1, i2], instances)

    def test_get_project_images(self):
        na = archiver.NovaArchiver(PROJECT)
        image1 = fakes.FakeImage()
        image2 = fakes.FakeImage(id='fake2')

        with mock.patch.object(na, 'g_client') as mock_glance:
            mock_glance.images.list.return_value = [image1, image2]
            output = na._get_project_images()
            # Run twice to ensure glance call only happens once
            output = na._get_project_images()
            mock_glance.images.list.assert_called_with(
                filters={'owner_id': PROJECT.id, 'nectar_archive': 'True'}
            )
            self.assertEqual(mock_glance.images.list.call_count, 1)
            self.assertEqual([image1, image2], output)

    def test_lock_instance(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance()
        with mock.patch.object(na.n_client, 'servers') as mock_servers:
            na._lock_instance(instance)
            mock_servers.lock.assert_called_with(
                instance.id, reason='expiry_locked'
            )

    def test_unlock_instance(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance(locked=True)
        with mock.patch.object(na.n_client, 'servers') as mock_servers:
            na._unlock_instance(instance)
            mock_servers.unlock.assert_called_with(instance.id)

    def test_unlock_instance_already_unlocked(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance(locked=False)
        with mock.patch.object(na.n_client, 'servers') as mock_servers:
            na._unlock_instance(instance)
            mock_servers.unlock.assert_not_called()

    def test_delete_instance(self):
        na = archiver.NovaArchiver(PROJECT)
        instance = fakes.FakeInstance()
        with mock.patch.object(na.n_client, 'servers') as mock_servers:
            na._delete_instance(instance)
            mock_servers.delete.assert_called_with(instance.id)

    def test_get_image_by_instance_id(self):
        na = archiver.NovaArchiver(PROJECT)
        image1 = fakes.FakeImage(id='fake1', name='fake1_archive')
        image2 = fakes.FakeImage(id='fake2', name='fake2_archive')
        instance1 = fakes.FakeInstance(id='fake1')
        instance2 = fakes.FakeInstance(id='fake2')
        instance3 = fakes.FakeInstance(id='fake3')
        with mock.patch.object(
            na, '_get_project_images', return_value=[image1, image2]
        ):
            self.assertEqual(
                image1, na._get_image_by_instance_id(instance1.id)
            )
            self.assertEqual(
                image2, na._get_image_by_instance_id(instance2.id)
            )
            self.assertIsNone(na._get_image_by_instance_id(instance3.id))


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class ZoneInstanceArchiverTests(NovaArchiverTests):
    @mock.patch('nectar_tools.auth.get_allocation_client')
    def test_delete_quota(self, mock_a_client):
        # Out-of-zone instance cleanup must not touch the project's quota.
        project = fakes.FakeProject(allocation_id='fake')
        mock_a_client.return_value.allocations.get.return_value = 'allocation1'
        za = archiver.ZoneInstanceArchiver(project)
        self.assertRaises(NotImplementedError, za.delete_quota)

    def test_all_instances(self):
        project = fakes.FakeProject(allocation_id='fake')
        with test.nested(
            mock.patch.object(utils, 'get_out_of_zone_instances'),
            mock.patch.object(auth, 'get_allocation_client'),
        ) as (mock_out_of_zone, mock_get_client):
            a_client = mock_get_client.return_value
            a_client.allocations.get.return_value = 'fake allocation'
            za = archiver.ZoneInstanceArchiver(project)
            mock_out_of_zone.return_value = ['inst1', 'inst2']
            self.assertEqual(['inst1', 'inst2'], za._all_instances())

    @mock.patch('nectar_tools.auth.get_allocation_client')
    def test_get_project_images(self, mock_a_client):
        project = fakes.FakeProject(allocation_id='fake')
        mock_a_client.return_value.allocations.get.return_value = 'allocation1'
        za = archiver.ZoneInstanceArchiver(project)
        image1 = fakes.FakeImage(id='fake1')
        image2 = fakes.FakeImage(id='fake2')
        image3 = fakes.FakeImage(id='fake3')
        instance1 = fakes.FakeInstance(id='fake1')
        instance2 = fakes.FakeInstance(id='fake2')

        def fake_list(filters):
            if filters['instance_uuid'] == 'fake1':
                return [image1, image2]
            elif filters['instance_uuid'] == 'fake2':
                return [image3]

        with test.nested(
            mock.patch.object(za, 'g_client'),
            mock.patch.object(za, '_all_instances'),
        ) as (mock_glance, mock_instances):
            mock_instances.return_value = [instance1, instance2]
            mock_glance.images.list.side_effect = fake_list
            output = za._get_project_images()
            self.assertEqual(2, mock_glance.images.list.call_count)
            self.assertEqual([image1, image2, image3], output)


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class CinderArchiverTests(test.TestCase):
    def test_zero_quota(self):
        ca = archiver.CinderArchiver(PROJECT)
        with mock.patch.object(ca, 'c_client') as mock_cinder:
            ca.zero_quota()
            mock_cinder.quotas.delete.assert_called_once_with(
                tenant_id=PROJECT.id
            )

    def test_delete_quota(self):
        ca = archiver.CinderArchiver(PROJECT)
        with mock.patch.object(ca, 'c_client') as mock_cinder:
            ca.delete_quota()
            mock_cinder.quotas.delete.assert_called_once_with(
                tenant_id=PROJECT.id
            )

    def test_is_delete_successful_empty(self):
        ca = archiver.CinderArchiver(PROJECT)
        with test.nested(
            mock.patch.object(ca, '_all_volumes', return_value=[]),
            mock.patch.object(ca, '_all_backups', return_value=[]),
        ):
            self.assertTrue(ca.is_delete_successful())

    def test_is_delete_successful_with_volume(self):
        ca = archiver.CinderArchiver(PROJECT)
        with test.nested(
            mock.patch.object(
                ca, '_all_volumes', return_value=[fakes.FakeVolume()]
            ),
            mock.patch.object(ca, '_all_backups', return_value=[]),
        ):
            self.assertFalse(ca.is_delete_successful())

    def test_is_delete_successful_with_backup(self):
        ca = archiver.CinderArchiver(PROJECT)
        with test.nested(
            mock.patch.object(ca, '_all_volumes', return_value=[]),
            mock.patch.object(ca, '_all_backups', return_value=[mock.Mock()]),
        ):
            self.assertFalse(ca.is_delete_successful())

    def test_delete_resources(self):
        ca = archiver.CinderArchiver(PROJECT)
        volume1 = fakes.FakeVolume()
        backup1 = mock.Mock()
        with test.nested(
            mock.patch.object(ca, '_all_volumes', return_value=[volume1]),
            mock.patch.object(ca, '_delete_volume'),
            mock.patch.object(ca, '_all_backups', return_value=[backup1]),
            mock.patch.object(ca, '_delete_backup'),
        ) as (mock_volumes, mock_vdelete, mock_backups, mock_bdelete):
            ca.delete_resources()
            mock_vdelete.assert_not_called()
            mock_bdelete.assert_not_called()

    def test_delete_resources_force(self):
        ca = archiver.CinderArchiver(PROJECT)
        volume1 = fakes.FakeVolume()
        volume2 = fakes.FakeVolume(id='fake2')
        backup1 = mock.Mock()

        with test.nested(
            mock.patch.object(
                ca, '_all_volumes', return_value=[volume1, volume2]
            ),
            mock.patch.object(ca, '_delete_volume'),
            mock.patch.object(ca, '_all_backups', return_value=[backup1]),
            mock.patch.object(ca, '_delete_backup'),
        ) as (mock_volumes, mock_vdelete, mock_backups, mock_bdelete):
            ca.delete_resources(force=True)
            mock_vdelete.assert_has_calls(
                [mock.call(volume1), mock.call(volume2)]
            )
            mock_bdelete.assert_has_calls([mock.call(backup1)])

    def test_all_volumes(self):
        ca = archiver.CinderArchiver(PROJECT)
        volume1 = fakes.FakeVolume()
        volume2 = fakes.FakeVolume(id='fake2')
        volumes = [volume1, volume2]
        with mock.patch.object(ca, 'c_client') as mock_cinder:
            mock_cinder.volumes.list.return_value = volumes
            output = ca._all_volumes()
            opts = {'all_tenants': True, 'project_id': PROJECT.id}
            mock_cinder.volumes.list.assert_called_with(search_opts=opts)
            self.assertEqual(volumes, output)
            self.assertEqual(volumes, ca.volumes)

    def test_delete_volume(self):
        ca = archiver.CinderArchiver(PROJECT)
        volume = fakes.FakeVolume()
        with mock.patch.object(ca, 'c_client') as mock_cinder:
            ca._delete_volume(volume)
            mock_cinder.volumes.delete.assert_called_once_with(
                volume.id, cascade=True
            )

    def test_all_backups(self):
        ca = archiver.CinderArchiver(PROJECT)
        backup1 = mock.Mock()
        backup2 = mock.Mock()
        backups = [backup1, backup2]
        with mock.patch.object(ca, 'c_client') as mock_cinder:
            mock_cinder.backups.list.return_value = backups
            output = ca._all_backups()
            opts = {'all_tenants': True, 'project_id': PROJECT.id}
            mock_cinder.backups.list.assert_called_with(search_opts=opts)
            self.assertEqual(backups, output)
            self.assertEqual(backups, ca.backups)

    def test_delete_backup(self):
        ca = archiver.CinderArchiver(PROJECT)
        backup = mock.Mock()
        with mock.patch.object(ca, 'c_client') as mock_cinder:
            ca._delete_backup(backup)
            mock_cinder.backups.delete.assert_called_once_with(
                backup.id, force=True
            )


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
@mock.patch('nectar_tools.auth.get_openstacksdk', new=mock.Mock())
class NeutronBasicArchiverTests(test.TestCase):
    def test_is_delete_successful_empty(self):
        na = archiver.NeutronBasicArchiver(PROJECT)
        with mock.patch.object(na, 'ne_client') as mock_neutron:
            mock_neutron.ports.return_value = []
            mock_neutron.security_groups.return_value = [
                {'id': 'sg1', 'name': 'default'}
            ]
            self.assertTrue(na.is_delete_successful())

    def test_is_delete_successful_with_ports(self):
        na = archiver.NeutronBasicArchiver(PROJECT)
        with mock.patch.object(na, 'ne_client') as mock_neutron:
            mock_neutron.ports.return_value = [{'id': 'p1'}]
            mock_neutron.security_groups.return_value = []
            self.assertFalse(na.is_delete_successful())

    def test_is_delete_successful_with_non_default_sg(self):
        na = archiver.NeutronBasicArchiver(PROJECT)
        with mock.patch.object(na, 'ne_client') as mock_neutron:
            mock_neutron.ports.return_value = []
            mock_neutron.security_groups.return_value = [
                {'id': 'sg1', 'name': 'default'},
                {'id': 'sg2', 'name': 'custom'},
            ]
            self.assertFalse(na.is_delete_successful())

    def test_zero_quota(self):
        na = archiver.NeutronBasicArchiver(PROJECT)
        with mock.patch.object(na, 'ne_client') as mock_neutron:
            na.zero_quota()
            mock_neutron.update_quota.assert_called_with(
                PROJECT.id,
                force=True,
                port=0,
                security_group=0,
                security_group_rule=10,
                floatingip=0,
                router=0,
                network=0,
                subnet=0,
            )

    def test_delete_quota(self):
        na = archiver.NeutronBasicArchiver(PROJECT)
        with mock.patch.object(na, 'ne_client') as mock_neutron:
            na.delete_quota()
            mock_neutron.delete_quota.assert_called_once_with(PROJECT.id)

    def test_delete_quota_dry_run(self):
        na = archiver.NeutronBasicArchiver(PROJECT, dry_run=True)
        with mock.patch.object(na, 'ne_client') as mock_neutron:
            na.delete_quota()
            mock_neutron.delete_quota.assert_not_called()

    def test_delete_neutron_resources(self):
        na = archiver.NeutronBasicArchiver(PROJECT)

        mock_list = mock.Mock()
        mock_list.return_value = [
            {'id': 'fakeresource1'},
            {'id': 'fakeresource2'},
        ]
        mock_delete = mock.Mock()
        na._delete_neutron_resources('fakeresources', mock_list, mock_delete)
        mock_list.assert_called_once_with(project_id=PROJECT.id)
        mock_delete.assert_has_calls(
            [mock.call('fakeresource1'), mock.call('fakeresource2')]
        )

    def test_delete_neutron_resources_with_default_secgroup(self):
        na = archiver.NeutronBasicArchiver(PROJECT)

        mock_list = mock.Mock()
        mock_list.return_value = [
            {'id': 'secgroup1', 'name': 'default'},
            {'id': 'secgroup2', 'name': 'fakename'},
        ]
        mock_delete = mock.Mock()
        na._delete_neutron_resources('security_groups', mock_list, mock_delete)
        mock_list.assert_called_once_with(project_id=PROJECT.id)
        mock_delete.assert_has_calls([mock.call('secgroup2')])

    def test_delete_neutron_resources_with_default_secgroup_rules(self):
        na = archiver.NeutronBasicArchiver(PROJECT)

        mock_list = mock.Mock()
        mock_list.return_value = [
            {'id': 'rule1', 'security_group_id': 'secgroup1'},
            {'id': 'rule2', 'security_group_id': 'secgroup2'},
        ]
        mock_delete = mock.Mock()
        na._delete_neutron_resources(
            'security_group_rules', mock_list, mock_delete
        )
        mock_list.assert_called_once_with(project_id=PROJECT.id)
        mock_delete.assert_has_calls([mock.call('rule1'), mock.call('rule2')])


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
@mock.patch('nectar_tools.auth.get_openstacksdk', new=mock.Mock())
class NeutronArchiverTests(test.TestCase):
    def test_delete_routers(self):
        na = archiver.NeutronArchiver(PROJECT)
        router1 = {'id': 'router1'}
        routers = [router1]
        port1 = {'id': 'port1'}
        ports = [port1]
        with mock.patch.object(na, 'ne_client') as mock_neutron:
            mock_neutron.routers.return_value = routers
            mock_neutron.ports.return_value = ports
            na._delete_routers()

            mock_neutron.update_router.assert_called_once_with(
                router1['id'], routes=[]
            )

            mock_neutron.routers.assert_called_once_with(project_id=PROJECT.id)

            mock_neutron.ports.assert_called_once_with(
                device_id=router1['id'],
                device_owner='network:router_interface',
            )

            remove_interface = mock_neutron.remove_interface_from_router
            remove_interface.assert_called_once_with(
                router1['id'], port_id=port1['id']
            )

            mock_neutron.delete_router.assert_called_once_with(router1['id'])


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
@mock.patch('nectar_tools.auth.get_openstacksdk', new=mock.Mock())
class OctaviaArchiverTests(test.TestCase):
    def test_zero_quota(self):
        oa = archiver.OctaviaArchiver(PROJECT)
        with mock.patch.object(oa, 'lb_client') as mock_octavia:
            oa.zero_quota()
            mock_octavia.delete_quota.assert_called_once_with(PROJECT.id)

    def test_delete_quota(self):
        oa = archiver.OctaviaArchiver(PROJECT)
        with mock.patch.object(oa, 'lb_client') as mock_octavia:
            oa.delete_quota()
            mock_octavia.delete_quota.assert_called_once_with(PROJECT.id)

    def test_delete_resources(self):
        oa = archiver.OctaviaArchiver(PROJECT)
        lb1 = mock.Mock()
        lb2 = mock.Mock()
        with mock.patch.object(oa, 'lb_client') as mock_octavia:
            mock_octavia.load_balancers.return_value = [lb1, lb2]

            oa.delete_resources(force=True)

            mock_octavia.delete_load_balancer.assert_has_calls(
                [mock.call(lb1, cascade=True), mock.call(lb2, cascade=True)]
            )


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
@mock.patch('nectar_tools.auth.get_capi_client', new=mock.Mock())
class MagnumArchiverTests(test.TestCase):
    def _fake_cluster(
        self, name='cluster1', driver='capi', status='CREATE_COMPLETE'
    ):
        c = mock.Mock()
        c.project_id = PROJECT.id
        c.uuid = 'cluster-uuid'
        c.name = name
        c.status = status
        if driver == 'capi':
            c.stack_id = f'{name}-abc123456789'
        elif driver == 'heat':
            c.stack_id = 'e6fc5721-d20f-4a08-9d4f-8f5e6c9e4f1b'
        else:
            c.stack_id = None
        return c

    def test_zero_quota(self):
        ma = archiver.MagnumArchiver(PROJECT)
        with mock.patch.object(ma, 'm_client') as mock_magnum:
            ma.zero_quota()
            mock_magnum.quotas.create.assert_called_once_with(
                project_id=PROJECT.id, resource='Cluster', hard_limit=0
            )
            mock_magnum.quotas.update.assert_not_called()

    def test_zero_quota_existing(self):
        ma = archiver.MagnumArchiver(PROJECT)
        patch = {
            'project_id': PROJECT.id,
            'resource': 'Cluster',
            'hard_limit': 0,
        }
        with mock.patch.object(ma, 'm_client') as mock_magnum:
            mock_magnum.quotas.create.side_effect = magnum_exc.Conflict()
            ma.zero_quota()
            mock_magnum.quotas.update.assert_called_once_with(
                PROJECT.id, 'Cluster', patch
            )

    def test_zero_quota_dry_run(self):
        ma = archiver.MagnumArchiver(PROJECT, dry_run=True)
        with mock.patch.object(ma, 'm_client') as mock_magnum:
            ma.zero_quota()
            mock_magnum.quotas.create.assert_not_called()
            mock_magnum.quotas.update.assert_not_called()

    def test_delete_quota(self):
        ma = archiver.MagnumArchiver(PROJECT)
        with mock.patch.object(ma, 'm_client') as mock_magnum:
            ma.delete_quota()
            mock_magnum.quotas.delete.assert_called_once_with(
                PROJECT.id, 'Cluster'
            )

    def test_delete_quota_not_found(self):
        ma = archiver.MagnumArchiver(PROJECT)
        with mock.patch.object(ma, 'm_client') as mock_magnum:
            mock_magnum.quotas.delete.side_effect = magnum_exc.NotFound()
            ma.delete_quota()
            mock_magnum.quotas.delete.assert_called_once_with(
                PROJECT.id, 'Cluster'
            )

    def test_delete_quota_dry_run(self):
        ma = archiver.MagnumArchiver(PROJECT, dry_run=True)
        with mock.patch.object(ma, 'm_client') as mock_magnum:
            ma.delete_quota()
            mock_magnum.quotas.delete.assert_not_called()

    def test_delete_resources(self):
        ma = archiver.MagnumArchiver(PROJECT)
        c1 = self._fake_cluster(name='cluster1', driver='heat')
        c1.uuid = "c1"
        c2 = self._fake_cluster(name='cluster2', driver='heat')
        c2.uuid = "c2"
        with test.nested(
            mock.patch.object(ma, 'm_client'),
            mock.patch.object(ma, 'remove_resource'),
        ) as (mock_magnum, mock_rr):
            mock_magnum.clusters.list.return_value = [c1, c2]

            ma.delete_resources(force=True)

            # TODO(ade): may be more than one once generator/marker fixed
            mock_magnum.clusters.list.assert_called_once_with(detail=True)

            mock_rr.assert_has_calls(
                [
                    mock.call(
                        mock_magnum.clusters.delete,
                        mock_magnum.clusters.get,
                        c1.uuid,
                        magnum_exc.NotFound,
                    ),
                    mock.call(
                        mock_magnum.clusters.delete,
                        mock_magnum.clusters.get,
                        c2.uuid,
                        magnum_exc.NotFound,
                    ),
                ]
            )

    def test_delete_resources_unpauses_capi_cluster(self):
        ma = archiver.MagnumArchiver(PROJECT)
        cluster = self._fake_cluster(name='cluster1', driver='capi')
        with test.nested(
            mock.patch.object(ma, 'm_client'),
            mock.patch.object(ma, 'capi_client'),
            mock.patch.object(ma, 'remove_resource'),
        ) as (mock_magnum, mock_capi, mock_rr):
            mock_magnum.clusters.list.return_value = [cluster]

            ma.delete_resources(force=True)

            mock_capi.patch_namespaced_custom_object.assert_called_once_with(
                group=archiver.CAPI_GROUP,
                version=archiver.CAPI_VERSION,
                namespace=f'magnum-{PROJECT.id}',
                plural=archiver.CAPI_PLURAL,
                name=cluster.stack_id,
                body={'spec': {'paused': False}},
            )
            mock_rr.assert_called_once_with(
                mock_magnum.clusters.delete,
                mock_magnum.clusters.get,
                cluster.uuid,
                magnum_exc.NotFound,
            )

    def test_delete_resources_timeout_continues(self):
        # A cluster that outlives the wait must not stop the clusters after
        # it from being deleted.
        ma = archiver.MagnumArchiver(PROJECT)
        c1 = self._fake_cluster(name='cluster1', driver='heat')
        c1.uuid = "c1"
        c2 = self._fake_cluster(name='cluster2', driver='heat')
        c2.uuid = "c2"
        with test.nested(
            mock.patch.object(ma, 'm_client'),
            mock.patch('nectar_tools.expiry.archiver.time.sleep'),
        ) as (mock_magnum, mock_sleep):
            mock_magnum.clusters.list.return_value = [c1, c2]
            mock_magnum.clusters.delete.__name__ = 'delete'
            # clusters.get keeps finding the cluster, so the wait times out.

            ma.delete_resources(force=True)

            mock_magnum.clusters.delete.assert_has_calls(
                [mock.call(c1.uuid), mock.call(c2.uuid)]
            )

    def test_delete_resources_skips_deleting_cluster(self):
        # Magnum is already deleting the cluster, so asking again and
        # waiting again only delays the rest of the project's delete.
        ma = archiver.MagnumArchiver(PROJECT)
        cluster = self._fake_cluster(
            name='cluster1', driver='capi', status='DELETE_IN_PROGRESS'
        )
        with test.nested(
            mock.patch.object(ma, 'm_client'),
            mock.patch.object(ma, 'capi_client'),
            mock.patch('nectar_tools.expiry.archiver.time.sleep'),
        ) as (mock_magnum, mock_capi, mock_sleep):
            mock_magnum.clusters.list.return_value = [cluster]
            mock_magnum.clusters.delete.__name__ = 'delete'

            ma.delete_resources(force=True)

            mock_magnum.clusters.delete.assert_not_called()
            mock_magnum.clusters.get.assert_not_called()
            mock_sleep.assert_not_called()
            mock_capi.patch_namespaced_custom_object.assert_not_called()

    def test_stop_resources_capi_cluster(self):
        ma = archiver.MagnumArchiver(PROJECT)
        cluster = self._fake_cluster(name='cluster1', driver='capi')
        with test.nested(
            mock.patch.object(ma, 'm_client'),
            mock.patch.object(ma, 'capi_client'),
        ) as (mock_magnum, mock_capi):
            mock_magnum.clusters.list.return_value = [cluster]
            ma.stop_resources()
            mock_capi.patch_namespaced_custom_object.assert_called_once_with(
                group=archiver.CAPI_GROUP,
                version=archiver.CAPI_VERSION,
                namespace=f'magnum-{PROJECT.id}',
                plural=archiver.CAPI_PLURAL,
                name=cluster.stack_id,
                body={'spec': {'paused': True}},
            )

    def test_enable_resources_capi_cluster(self):
        ma = archiver.MagnumArchiver(PROJECT)
        cluster = self._fake_cluster(name='cluster1', driver='capi')
        with test.nested(
            mock.patch.object(ma, 'm_client'),
            mock.patch.object(ma, 'capi_client'),
        ) as (mock_magnum, mock_capi):
            mock_magnum.clusters.list.return_value = [cluster]
            ma.enable_resources()
            mock_capi.patch_namespaced_custom_object.assert_called_once_with(
                group=archiver.CAPI_GROUP,
                version=archiver.CAPI_VERSION,
                namespace=f'magnum-{PROJECT.id}',
                plural=archiver.CAPI_PLURAL,
                name=cluster.stack_id,
                body={'spec': {'paused': False}},
            )

    def test_stop_resources_heat_cluster_not_patched(self):
        ma = archiver.MagnumArchiver(PROJECT)
        cluster = self._fake_cluster(name='cluster1', driver='heat')
        with test.nested(
            mock.patch.object(ma, 'm_client'),
            mock.patch.object(auth, 'get_capi_client'),
        ) as (mock_magnum, mock_get_capi):
            mock_magnum.clusters.list.return_value = [cluster]
            ma.stop_resources()
            # Nothing to pause, so the CAPI client is never even built
            mock_get_capi.assert_not_called()

    def test_stop_resources_pauses_creating_cluster(self):
        ma = archiver.MagnumArchiver(PROJECT)
        cluster = self._fake_cluster(
            name='cluster1', driver='capi', status='CREATE_IN_PROGRESS'
        )
        with test.nested(
            mock.patch.object(ma, 'm_client'),
            mock.patch.object(ma, 'capi_client'),
        ) as (mock_magnum, mock_capi):
            mock_magnum.clusters.list.return_value = [cluster]
            ma.stop_resources()
            mock_capi.patch_namespaced_custom_object.assert_called_once_with(
                group=archiver.CAPI_GROUP,
                version=archiver.CAPI_VERSION,
                namespace=f'magnum-{PROJECT.id}',
                plural=archiver.CAPI_PLURAL,
                name=cluster.stack_id,
                body={'spec': {'paused': True}},
            )

    def test_stop_resources_skips_deleting_cluster(self):
        ma = archiver.MagnumArchiver(PROJECT)
        cluster = self._fake_cluster(
            name='cluster1', driver='capi', status='DELETE_IN_PROGRESS'
        )
        with test.nested(
            mock.patch.object(ma, 'm_client'),
            mock.patch.object(ma, 'capi_client'),
        ) as (mock_magnum, mock_capi):
            mock_magnum.clusters.list.return_value = [cluster]
            ma.stop_resources()
            mock_capi.patch_namespaced_custom_object.assert_not_called()

    def test_stop_resources_dry_run(self):
        ma = archiver.MagnumArchiver(PROJECT, dry_run=True)
        cluster = self._fake_cluster(name='cluster1', driver='capi')
        with test.nested(
            mock.patch.object(ma, 'm_client'),
            mock.patch.object(ma, 'capi_client'),
        ) as (mock_magnum, mock_capi):
            mock_magnum.clusters.list.return_value = [cluster]
            ma.stop_resources()
            mock_capi.patch_namespaced_custom_object.assert_not_called()

    def test_stop_resources_capi_cluster_not_found(self):
        ma = archiver.MagnumArchiver(PROJECT)
        cluster = self._fake_cluster(name='cluster1', driver='capi')
        with test.nested(
            mock.patch.object(ma, 'm_client'),
            mock.patch.object(ma, 'capi_client'),
        ) as (mock_magnum, mock_capi):
            mock_magnum.clusters.list.return_value = [cluster]
            mock_capi.patch_namespaced_custom_object.side_effect = (
                kube_api_exc(status=404)
            )
            ma.stop_resources()

    def test_stop_resources_capi_cluster_error_propagates(self):
        ma = archiver.MagnumArchiver(PROJECT)
        cluster = self._fake_cluster(name='cluster1', driver='capi')
        with test.nested(
            mock.patch.object(ma, 'm_client'),
            mock.patch.object(ma, 'capi_client'),
        ) as (mock_magnum, mock_capi):
            mock_magnum.clusters.list.return_value = [cluster]
            mock_capi.patch_namespaced_custom_object.side_effect = (
                kube_api_exc(status=500)
            )
            self.assertRaises(kube_api_exc, ma.stop_resources)


@mock.patch('nectar_tools.auth.get_manila_client', new=mock.Mock())
@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class ManilaArchiverTests(test.TestCase):
    def test_zero_quota(self):
        ma = archiver.ManilaArchiver(PROJECT)
        with mock.patch.object(ma, 'm_client') as mock_manila:
            ma.zero_quota()
            mock_manila.quotas.delete.assert_called_once_with(PROJECT.id)

    def test_delete_quota(self):
        ma = archiver.ManilaArchiver(PROJECT)
        with mock.patch.object(ma, 'm_client') as mock_manila:
            ma.delete_quota()
            mock_manila.quotas.delete.assert_called_once_with(PROJECT.id)

    def test_delete_resources(self):
        ma = archiver.ManilaArchiver(PROJECT)
        s1 = mock.Mock(project_id=PROJECT.id, uuid='s1')
        s2 = mock.Mock(project_id=PROJECT.id, uuid='s2')
        with mock.patch.object(ma, 'm_client') as mock_manila:
            mock_manila.shares.list.return_value = [s1, s2]

            ma.delete_resources(force=True)

            mock_manila.shares.list.assert_called_once_with(
                detailed=True,
                search_opts={"all_tenants": "1", "project_id": PROJECT.id},
            )
            mock_manila.shares.delete.assert_has_calls(
                [mock.call(s1), mock.call(s2)]
            )


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class MuranoArchiverTests(test.TestCase):
    def test_delete_resources(self):
        ma = archiver.MuranoArchiver(PROJECT)
        e1 = mock.Mock()
        e1.id = 'fake1'
        e2 = mock.Mock()
        e2.id = 'fake2'
        with mock.patch.object(ma, 'm_client') as mock_murano:
            mock_murano.environments.list.return_value = [e1, e2]

            ma.delete_resources(force=True)

            mock_murano.environments.list.assert_called_once_with(
                tenant_id=PROJECT.id
            )

            mock_murano.environments.delete.assert_has_calls(
                [
                    mock.call(e1.id, abandon=True),
                    mock.call(e2.id, abandon=True),
                ]
            )

    def test_delete_resources_list_error(self):
        ma = archiver.MuranoArchiver(PROJECT)
        with mock.patch.object(ma, 'm_client') as mock_murano:
            mock_murano.environments.list.side_effect = TypeError(
                "a bytes-like object is required, not 'str'"
            )

            ma.delete_resources(force=True)

            mock_murano.environments.delete.assert_not_called()

    def test_is_delete_successful(self):
        ma = archiver.MuranoArchiver(PROJECT)
        with mock.patch.object(ma, 'm_client') as mock_murano:
            mock_murano.environments.list.return_value = []

            self.assertTrue(ma.is_delete_successful())

    def test_is_delete_successful_remaining(self):
        ma = archiver.MuranoArchiver(PROJECT)
        with mock.patch.object(ma, 'm_client') as mock_murano:
            mock_murano.environments.list.return_value = [mock.Mock()]

            self.assertFalse(ma.is_delete_successful())

    def test_is_delete_successful_list_error(self):
        ma = archiver.MuranoArchiver(PROJECT)
        with mock.patch.object(ma, 'm_client') as mock_murano:
            mock_murano.environments.list.side_effect = TypeError(
                "a bytes-like object is required, not 'str'"
            )

            self.assertFalse(ma.is_delete_successful())


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class TroveArchiverTests(test.TestCase):
    def test_zero_quota(self):
        body = {"ram": 0, "volumes": 0}
        ta = archiver.TroveArchiver(PROJECT)
        with mock.patch.object(ta, 't_client') as mock_trove:
            ta.zero_quota()
            mock_trove.quota.update.assert_called_once_with(PROJECT.id, body)

    def test_stop_resources(self):
        ta = archiver.TroveArchiver(PROJECT)
        e1 = mock.Mock(server={'status': 'ACTIVE'})
        e2 = mock.Mock(server=None)
        e3 = mock.Mock(server={'status': 'SHUTOFF'})
        with mock.patch.object(ta, 't_client') as mock_trove:
            mock_trove.mgmt_instances.list.return_value = [e1, e2, e3]
            ta.stop_resources()

            mock_trove.mgmt_instances.list.assert_called_once_with(
                project_id=PROJECT.id
            )
            mock_trove.mgmt_instances.stop.assert_called_once_with(e1.id)

    def test_delete_resources(self):
        ta = archiver.TroveArchiver(PROJECT)
        e1 = mock.Mock()
        e2 = mock.Mock()
        with mock.patch.object(ta, 't_client') as mock_trove:
            mock_trove.mgmt_instances.list.return_value = [e1, e2]

            ta.delete_resources(force=True)

            mock_trove.mgmt_instances.list.assert_called_once_with(
                project_id=PROJECT.id
            )
            mock_trove.instances.delete.assert_has_calls(
                [mock.call(e1), mock.call(e2)]
            )


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class HeatArchiverTests(test.TestCase):
    def test_delete_resources(self):
        ha = archiver.HeatArchiver(PROJECT)
        e1 = mock.Mock()
        e1.id = 'fake1'
        e2 = mock.Mock()
        e2.id = 'fake2'
        with mock.patch.object(ha, 'h_client') as mock_heat:
            with mock.patch.object(ha, 'remove_resource') as mock_rr:
                mock_heat.stacks.list.return_value = [e1, e2]

                ha.delete_resources(force=True)

                mock_heat.stacks.list.assert_called_once_with(
                    filters={'tenant': PROJECT.id}
                )
                mock_rr.assert_has_calls(
                    [
                        mock.call(
                            mock_heat.stacks.delete,
                            mock_heat.stacks.get,
                            e1.id,
                            heat_exc.HTTPNotFound,
                            state_property='stack_status',
                            status='DELETE_COMPLETE',
                        ),
                        mock.call(
                            mock_heat.stacks.delete,
                            mock_heat.stacks.get,
                            e2.id,
                            heat_exc.HTTPNotFound,
                            state_property='stack_status',
                            status='DELETE_COMPLETE',
                        ),
                    ]
                )


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class SwiftArchiverTests(test.TestCase):
    def test_zero_quota(self):
        sa = archiver.SwiftArchiver(PROJECT)
        with mock.patch.object(sa, 's_client') as mock_swift:
            sa.zero_quota()
            mock_swift.post_account.assert_called_once_with(
                headers={'x-account-meta-quota-bytes': 0}
            )

    def test_delete_resources(self):
        sa = archiver.SwiftArchiver(PROJECT)
        sa.delete_resources()

    def test_delete_resources_force(self):
        sa = archiver.SwiftArchiver(PROJECT)

        containers = [{'name': 'public'}, {'name': 'private'}]
        account = ('fake', containers)

        def _get_container(value, full_listing=False):
            if value == 'public':
                return ({'x-container-read': 'r'}, ['fake-object'])
            else:
                return ({'fake': 'fake'}, ['fake-object1'])

        with test.nested(
            mock.patch.object(sa, 's_client'),
            mock.patch.object(sa, '_delete_container'),
        ) as (mock_swift, mock_delete):
            mock_swift.get_account.return_value = account
            mock_swift.get_container.side_effect = _get_container

            sa.delete_resources(force=True)
            mock_swift.get_account.assert_called_once_with(full_listing=True)
            # Both containers are deleted, including the public one with a
            # read ACL set.  Order is not significant.
            mock_delete.assert_any_call({'name': 'public'}, ['fake-object'])
            mock_delete.assert_any_call({'name': 'private'}, ['fake-object1'])
            self.assertEqual(2, mock_delete.call_count)

    def test_delete_container(self):
        sa = archiver.SwiftArchiver(PROJECT)
        container = {'name': 'private'}
        obj1 = {'name': 'object1'}
        obj2 = {'name': 'object2'}
        objects = [obj1, obj2]

        with mock.patch.object(sa, 's_client') as mock_swift:
            sa._delete_container(container, objects)
            delete_calls = [
                mock.call(container['name'], obj1['name']),
                mock.call(container['name'], obj2['name']),
            ]
            mock_swift.delete_object.assert_has_calls(delete_calls)
            mock_swift.delete_container.assert_called_once_with(
                container['name']
            )


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class DesignateArchiverTests(test.TestCase):
    def test_zero_quota(self):
        da = archiver.DesignateArchiver(PROJECT)
        with mock.patch.object(da, 'd_client') as mock_designate:
            da.zero_quota()
            mock_designate.quotas.update.assert_called_once_with(
                PROJECT.id,
                {
                    'zones': 0,
                    'zone_recordsets': 0,
                    'zone_records': 0,
                    'recordset_records': 0,
                    'api_export_size': 0,
                },
            )
            self.assertIsNone(mock_designate.session.sudo_project_id)

    def test_zero_quota_dry_run(self):
        da = archiver.DesignateArchiver(PROJECT, dry_run=True)
        da.zero_quota()

    def test_delete_quota(self):
        da = archiver.DesignateArchiver(PROJECT)
        with mock.patch.object(da, 'd_client') as mock_designate:
            da.delete_quota()
            mock_designate.quotas.reset.assert_called_once_with(PROJECT.id)
            self.assertIsNone(mock_designate.session.sudo_project_id)

    def test_delete_quota_dry_run(self):
        da = archiver.DesignateArchiver(PROJECT, dry_run=True)
        da.delete_quota()

    def test_delete_resources(self):
        da = archiver.DesignateArchiver(PROJECT)
        with test.nested(
            mock.patch.object(da, 'd_client'),
            mock.patch.object(da, '_delete_zone'),
        ) as (mock_designate, mock_delete):
            da.delete_resources()
            mock_delete.assert_not_called()

    def test_delete_resources_force(self):
        da = archiver.DesignateArchiver(PROJECT)
        zone1 = fakes.FakeZone(id='fake1')
        zone2 = fakes.FakeZone(id='fake2')
        zones = [zone1, zone2]
        with test.nested(
            mock.patch.object(da, 'd_client'),
            mock.patch.object(da, '_delete_zone'),
        ) as (mock_designate, mock_delete):
            mock_designate.zones.list.return_value = zones
            da.delete_resources(force=True)
            mock_designate.zones.list.assert_called_once_with()
            mock_delete.assert_has_calls([mock.call(zone1), mock.call(zone2)])
            self.assertEqual(mock_delete.call_count, 2)

    def test_clean_zone_name(self):
        da = archiver.DesignateArchiver(PROJECT)
        for pname, zname in fakes.ZONE_SANITISING:
            zone_name = da._clean_zone_name(pname)
            self.assertEqual(zone_name, zname)

    def test_create_resources(self):
        da = archiver.DesignateArchiver(PROJECT)
        with test.nested(
            mock.patch.object(da, 'd_client'),
            mock.patch.object(da, '_create_zone'),
        ) as (mock_designate, mock_create):
            mock_designate.zones.get.side_effect = designate_exc.NotFound()
            da.create_resources()
            mock_create.assert_called_once_with('myproject.example.com.')

    def test_create_resources_exists(self):
        da = archiver.DesignateArchiver(PROJECT)
        with test.nested(
            mock.patch.object(da, 'd_client'),
            mock.patch.object(da, '_create_zone'),
        ) as (mock_designate, mock_create):
            mock_designate.zones.get.return_value = fakes.FakeZone()
            mock_create.assert_not_called()

    def test_create_zone(self):
        da = archiver.DesignateArchiver(PROJECT)
        with test.nested(
            mock.patch.object(da, 'd_client'),
            mock.patch.object(da, '_clean_zone_name'),
        ) as (mock_designate, mock_clean_zone_name):
            mock_clean_zone_name.return_value = fakes.ZONE['name']
            mock_designate.zones.get.side_effect = designate_exc.NotFound()
            mock_designate.zone_transfers.create_request.return_value = (
                fakes.ZONE_CREATE_TRANSFER
            )
            mock_designate.zone_transfers.accept_request.return_value = (
                fakes.ZONE_ACCEPT_TRANSFER
            )

            da._create_zone(fakes.ZONE['name'])

            mock_designate.zones.create.assert_called_once_with(
                'myproject.example.com.', email=CONF.designate.zone_email
            )

            mock_designate.zone_transfers.create_request.assert_called_once_with(
                fakes.ZONE['name'], PROJECT.id
            )

            mock_designate.zone_transfers.accept_request.assert_called_once_with(
                fakes.ZONE_CREATE_TRANSFER['id'],
                fakes.ZONE_CREATE_TRANSFER['key'],
            )

    def test_create_zone_exists_not_transferred(self):
        da = archiver.DesignateArchiver(PROJECT)
        with test.nested(
            mock.patch.object(da, 'd_client'),
            mock.patch.object(da, '_clean_zone_name'),
        ) as (mock_designate, mock_clean_zone_name):
            mock_clean_zone_name.return_value = fakes.ZONE['name']
            mock_designate.zones.get.side_effect = None
            mock_designate.zone_transfers.create_request.return_value = (
                fakes.ZONE_CREATE_TRANSFER
            )
            mock_designate.zone_transfers.accept_request.return_value = (
                fakes.ZONE_ACCEPT_TRANSFER
            )

            da._create_zone(fakes.ZONE['name'])

            mock_designate.zones.create.assert_not_called()

            mock_designate.zone_transfers.create_request.assert_called_once_with(
                fakes.ZONE['name'], PROJECT.id
            )

            mock_designate.zone_transfers.accept_request.assert_called_once_with(
                fakes.ZONE_CREATE_TRANSFER['id'],
                fakes.ZONE_CREATE_TRANSFER['key'],
            )


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class ImageArchiverTests(test.TestCase):
    @mock.patch('nectar_tools.expiry.archiver.ImageArchiver._delete_image')
    def test_delete_resources(self, mock_delete):
        ia = archiver.ImageArchiver(IMAGE)
        ia.delete_resources(force=True)
        self.assertEqual(mock_delete.call_count, 1)

    def test_is_delete_successful_gone(self):
        ia = archiver.ImageArchiver(IMAGE)
        with mock.patch.object(ia, 'g_client') as mock_glance:
            mock_glance.images.get.side_effect = glance_exc.HTTPNotFound
            self.assertTrue(ia.is_delete_successful())
            mock_glance.images.get.assert_called_once_with(IMAGE.id)

    def test_is_delete_successful_still_exists(self):
        ia = archiver.ImageArchiver(IMAGE)
        with mock.patch.object(ia, 'g_client') as mock_glance:
            mock_glance.images.get.return_value = IMAGE
            self.assertFalse(ia.is_delete_successful())

    @mock.patch('nectar_tools.expiry.archiver.ImageArchiver._restrict_image')
    def test_restrict_resources(self, mock_restrict):
        ia = archiver.ImageArchiver(IMAGE)
        ia.restrict_resources()
        self.assertEqual(mock_restrict.call_count, 1)

    @mock.patch('nectar_tools.expiry.archiver.ImageArchiver._hide_image')
    def test_stop_resources(self, mock_hide):
        ia = archiver.ImageArchiver(IMAGE)
        ia.stop_resources()
        self.assertEqual(mock_hide.call_count, 1)

    @mock.patch('nectar_tools.expiry.archiver.ImageArchiver._unhide_image')
    def test_start_resources(self, mock_unhide):
        ia = archiver.ImageArchiver(IMAGE)
        ia.start_resources()
        self.assertEqual(mock_unhide.call_count, 1)

    @mock.patch('nectar_tools.expiry.archiver.ImageArchiver._unprotect_image')
    def test_delete_image(self, mock_unprotect):
        image = fakes.FakeImage(visibility='private', owner='123')
        ia = archiver.ImageArchiver(image)
        with mock.patch.object(ia, 'g_client') as mock_image:
            ia._delete_image(image)
            mock_unprotect.assert_not_called()
            mock_image.images.delete.assert_called_once_with(image.id)

    @mock.patch('nectar_tools.expiry.archiver.ImageArchiver._unprotect_image')
    def test_delete_image_public(self, mock_unprotect):
        image = fakes.FakeImage(visibility='public', owner='123')
        ia = archiver.ImageArchiver(image)
        with mock.patch.object(ia, 'g_client') as mock_image:
            ia._delete_image(image)
            mock_unprotect.assert_not_called()
            mock_image.images.delete.assert_called_once_with(image.id)

    @mock.patch('nectar_tools.expiry.archiver.ImageArchiver._unprotect_image')
    def test_delete_image_public_protected(self, mock_unprotect):
        image = fakes.FakeImage(
            visibility='public', owner='123', protected=True
        )
        ia = archiver.ImageArchiver(image)
        with mock.patch.object(ia, 'g_client') as mock_image:
            ia._delete_image(image)
            mock_unprotect.assert_called_once_with(image)
            mock_image.images.delete.assert_called_once_with(image.id)

    def test_restrict_image(self):
        image = fakes.FakeImage(visibility='public', owner='123')
        ia = archiver.ImageArchiver(image)
        with mock.patch.object(ia, 'g_client') as mock_image:
            ia._restrict_image(image)
            mock_image.images.update.assert_called_once_with(
                image.id, visibility='private'
            )

    def test_restrict_image_not_private(self):
        image = fakes.FakeImage(visibility='private', owner='123')
        ia = archiver.ImageArchiver(image)
        with mock.patch.object(ia, 'g_client') as mock_image:
            ia._restrict_image(image)
            mock_image.images.update.assert_not_called()

    @mock.patch('nectar_tools.expiry.archiver.ImageArchiver._unprotect_image')
    def test_hide_image(self, mock_unprotect):
        image = fakes.FakeImage(os_hidden=False)
        ia = archiver.ImageArchiver(image)
        with mock.patch.object(ia, 'g_client') as mock_image:
            ia._hide_image(image)
            mock_unprotect.assert_not_called()
            mock_image.images.update.assert_called_once_with(
                image.id, os_hidden=True
            )

    @mock.patch('nectar_tools.expiry.archiver.ImageArchiver._unprotect_image')
    def test_hide_image_protected(self, mock_unprotect):
        image = fakes.FakeImage(os_hidden=False, protected=True)
        ia = archiver.ImageArchiver(image)
        with mock.patch.object(ia, 'g_client') as mock_image:
            ia._hide_image(image)
            mock_unprotect.assert_called_once_with(image)
            mock_image.images.update.assert_called_once_with(
                image.id, os_hidden=True
            )

    @mock.patch('nectar_tools.expiry.archiver.ImageArchiver._unprotect_image')
    def test_hide_image_hidden(self, mock_unprotect):
        image = fakes.FakeImage(os_hidden=True)
        ia = archiver.ImageArchiver(image)
        with mock.patch.object(ia, 'g_client') as mock_image:
            ia._hide_image(image)
            mock_unprotect.assert_not_called()
            mock_image.images.update.assert_not_called()

    @mock.patch('nectar_tools.expiry.archiver.ImageArchiver._unprotect_image')
    def test_unhide_image(self, mock_unprotect):
        image = fakes.FakeImage(os_hidden=True)
        ia = archiver.ImageArchiver(image)
        with mock.patch.object(ia, 'g_client') as mock_image:
            ia._unhide_image(image)
            mock_unprotect.assert_not_called()
            mock_image.images.update.assert_called_once_with(
                image.id, os_hidden=False
            )

    @mock.patch('nectar_tools.expiry.archiver.ImageArchiver._unprotect_image')
    def test_unhide_image_protected(self, mock_unprotect):
        image = fakes.FakeImage(os_hidden=True, protected=True)
        ia = archiver.ImageArchiver(image)
        with mock.patch.object(ia, 'g_client') as mock_image:
            ia._unhide_image(image)
            mock_unprotect.assert_called_once_with(image)
            mock_image.images.update.assert_called_once_with(
                image.id, os_hidden=False
            )

    @mock.patch('nectar_tools.expiry.archiver.ImageArchiver._unprotect_image')
    def test_unhide_image_unhidden(self, mock_unprotect):
        image = fakes.FakeImage(os_hidden=False)
        ia = archiver.ImageArchiver(image)
        with mock.patch.object(ia, 'g_client') as mock_image:
            ia._unhide_image(image)
            mock_unprotect.assert_not_called()
            mock_image.images.update.assert_not_called()

    def test_unprotect_image(self):
        image = fakes.FakeImage(protected=True)
        ia = archiver.ImageArchiver(image)
        with mock.patch.object(ia, 'g_client') as mock_image:
            ia._unprotect_image(image)
            mock_image.images.update.assert_called_once_with(
                image.id, protected=False
            )


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class ProjectImagesArchiverTests(test.TestCase):
    def test_delete_resources(self):
        project = fakes.FakeProject(id='123')
        pia = archiver.ProjectImagesArchiver(project)
        image1 = fakes.FakeImage(visibility='private', id=1, owner='123')
        image2 = fakes.FakeImage(visibility='public', id=2, owner='123')
        image3 = fakes.FakeImage(
            visibility='private', id=3, protected=True, owner='123'
        )
        images = [image1, image2, image3]
        with mock.patch.object(pia, 'g_client') as mock_image:
            mock_image.images.list.return_value = images
            pia.delete_resources(force=True)
            mock_image.images.delete.assert_has_calls([mock.call(image1.id)])

    def test_restrict_resources(self):
        project = fakes.FakeProject(id='123')
        pia = archiver.ProjectImagesArchiver(project)
        image1 = fakes.FakeImage(visibility='private', id=1, project_id='123')
        image2 = fakes.FakeImage(visibility='public', id=2, project_id='123')
        image3 = fakes.FakeImage(
            visibility='private', id=3, protected=True, project_id='123'
        )
        images = [image1, image2, image3]
        with mock.patch.object(pia, 'g_client') as mock_image:
            mock_image.images.list.return_value = images
            pia.restrict_resources(force=True)
            mock_image.images.update.assert_has_calls(
                [mock.call(image2.id, visibility='private')]
            )


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
@mock.patch('nectar_tools.auth.get_kube_client', new=mock.Mock())
class JupyterHubVolumeArchiverTests(test.TestCase):
    def _get_archiver(self):
        metadata = fakes.FakeK8sObject(name='claim-fake')
        pvc = fakes.FakeK8sObject(metadata=metadata)
        return archiver.JupyterHubVolumeArchiver(pvc)

    def test_is_delete_successful_gone(self):
        ja = self._get_archiver()
        with mock.patch.object(ja, 'kube_client') as mock_kube:
            mock_kube.read_namespaced_persistent_volume_claim.side_effect = (
                kube_api_exc(status=404)
            )
            self.assertTrue(ja.is_delete_successful())

    def test_is_delete_successful_still_exists(self):
        ja = self._get_archiver()
        with mock.patch.object(ja, 'kube_client') as mock_kube:
            mock_kube.read_namespaced_persistent_volume_claim.return_value = (
                mock.Mock()
            )
            self.assertFalse(ja.is_delete_successful())

    def test_is_delete_successful_other_error_raises(self):
        ja = self._get_archiver()
        with mock.patch.object(ja, 'kube_client') as mock_kube:
            mock_kube.read_namespaced_persistent_volume_claim.side_effect = (
                kube_api_exc(status=500)
            )
            self.assertRaises(kube_api_exc, ja.is_delete_successful)


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class WarreArchiverTests(test.TestCase):
    def test_zero_quota(self):
        wa = archiver.WarreArchiver(PROJECT)
        service = mock.Mock()
        limit1 = mock.Mock()
        limit2 = mock.Mock()
        with mock.patch('nectar_tools.auth.get_keystone_client') as mock_gkc:
            mock_keystone = mock_gkc.return_value
            mock_keystone.services.list.return_value = [service]
            mock_keystone.limits.list.return_value = [limit1, limit2]

            wa.zero_quota()

            mock_keystone.services.list.assert_called_once_with(
                type='nectar-reservation'
            )
            mock_keystone.limits.list.assert_called_once_with(
                service=service, project_id=PROJECT.id
            )
            mock_keystone.limits.delete.assert_has_calls(
                [mock.call(limit1), mock.call(limit2)]
            )
            self.assertEqual(2, mock_keystone.limits.delete.call_count)

    def test_zero_quota_dry_run(self):
        wa = archiver.WarreArchiver(PROJECT, dry_run=True)
        with mock.patch('nectar_tools.auth.get_keystone_client') as mock_gkc:
            wa.zero_quota()
            mock_gkc.assert_not_called()

    def test_delete_quota(self):
        wa = archiver.WarreArchiver(PROJECT)
        service = mock.Mock()
        limit1 = mock.Mock()
        limit2 = mock.Mock()
        with mock.patch('nectar_tools.auth.get_keystone_client') as mock_gkc:
            mock_keystone = mock_gkc.return_value
            mock_keystone.services.list.return_value = [service]
            mock_keystone.limits.list.return_value = [limit1, limit2]

            wa.delete_quota()

            mock_keystone.services.list.assert_called_once_with(
                type='nectar-reservation'
            )
            mock_keystone.limits.list.assert_called_once_with(
                service=service, project_id=PROJECT.id
            )
            mock_keystone.limits.delete.assert_has_calls(
                [mock.call(limit1), mock.call(limit2)]
            )
            self.assertEqual(2, mock_keystone.limits.delete.call_count)

    def test_delete_quota_dry_run(self):
        wa = archiver.WarreArchiver(PROJECT, dry_run=True)
        with mock.patch('nectar_tools.auth.get_keystone_client') as mock_gkc:
            wa.delete_quota()
            mock_gkc.assert_not_called()

    def test_delete_resources(self):
        wa = archiver.WarreArchiver(PROJECT)
        with mock.patch.object(wa, 'w_client') as mock_warre:
            wa.delete_resources()
            mock_warre.reservations.list.assert_not_called()

    def test_delete_resources_force(self):
        wa = archiver.WarreArchiver(PROJECT)
        r1 = fakes.FakeReservation(id='res-1')
        r2 = fakes.FakeReservation(id='res-2')
        with mock.patch.object(wa, 'w_client') as mock_warre:
            mock_warre.reservations.list.return_value = [r1, r2]
            wa.delete_resources(force=True)
            mock_warre.reservations.list.assert_called_once_with(
                project_id=PROJECT.id
            )
            mock_warre.reservations.delete.assert_has_calls(
                [mock.call('res-1'), mock.call('res-2')]
            )
            self.assertEqual(mock_warre.reservations.delete.call_count, 2)

    def test_delete_resources_force_dry_run(self):
        wa = archiver.WarreArchiver(PROJECT, dry_run=True)
        r1 = fakes.FakeReservation(id='res-1')
        with mock.patch.object(wa, 'w_client') as mock_warre:
            mock_warre.reservations.list.return_value = [r1]
            wa.delete_resources(force=True)
            mock_warre.reservations.delete.assert_not_called()


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class ResourcerArchiverTests(test.TestCase):
    def test_init(self):
        ra = archiver.ResourceArchiver(
            PROJECT, archivers=['nova', 'cinder', 'projectimages']
        )
        self.assertEqual(3, len(ra.archivers))
        self.assertIs(archiver.NovaArchiver, type(ra.archivers[0]))
        self.assertIs(archiver.CinderArchiver, type(ra.archivers[1]))
        self.assertIs(archiver.ProjectImagesArchiver, type(ra.archivers[2]))

    def test_delete_quota(self):
        ra = archiver.ResourceArchiver(PROJECT, archivers=['nova', 'cinder'])
        with test.nested(
            mock.patch.object(ra.archivers[0], 'delete_quota'),
            mock.patch.object(ra.archivers[1], 'delete_quota'),
        ) as (mock_nova_dq, mock_cinder_dq):
            ra.delete_quota()
            mock_nova_dq.assert_called_once_with()
            mock_cinder_dq.assert_called_once_with()

    def test_delete_quota_not_implemented(self):
        # projectimages has no quota; the NotImplementedError is swallowed.
        ra = archiver.ResourceArchiver(
            PROJECT, archivers=['nova', 'projectimages']
        )
        with mock.patch.object(
            ra.archivers[0], 'delete_quota'
        ) as mock_nova_dq:
            ra.delete_quota()
            mock_nova_dq.assert_called_once_with()

    def test_delete_resources_force_deletes_quota(self):
        ra = archiver.ResourceArchiver(PROJECT, archivers=['nova', 'cinder'])
        with test.nested(
            mock.patch.object(ra.archivers[0], 'delete_resources'),
            mock.patch.object(ra.archivers[1], 'delete_resources'),
            mock.patch.object(ra, 'delete_quota'),
        ) as (mock_nova_dr, mock_cinder_dr, mock_dq):
            ra.delete_resources(force=True)
            mock_nova_dr.assert_called_once_with(force=True)
            mock_cinder_dr.assert_called_once_with(force=True)
            mock_dq.assert_called_once_with()

    def test_delete_resources_no_force_keeps_quota(self):
        ra = archiver.ResourceArchiver(PROJECT, archivers=['nova', 'cinder'])
        with test.nested(
            mock.patch.object(ra.archivers[0], 'delete_resources'),
            mock.patch.object(ra.archivers[1], 'delete_resources'),
            mock.patch.object(ra, 'delete_quota'),
        ) as (mock_nova_dr, mock_cinder_dr, mock_dq):
            ra.delete_resources()
            mock_nova_dr.assert_called_once_with(force=False)
            mock_cinder_dr.assert_called_once_with(force=False)
            mock_dq.assert_not_called()

    @mock.patch('nectar_tools.auth.get_openstacksdk', new=mock.Mock())
    def test_delete_resources_magnum_timeout_still_deletes_lbs(self):
        # A cluster delete can be waiting on a load balancer the cluster
        # left on its network. The octavia archiver runs after magnum, so a
        # magnum timeout must not stop it from removing that load balancer.
        ra = archiver.ResourceArchiver(
            PROJECT, archivers=['magnum', 'octavia']
        )
        magnum_archiver, octavia_archiver = ra.archivers
        cluster = mock.Mock()
        cluster.project_id = PROJECT.id
        cluster.uuid = 'cluster-uuid'
        cluster.status = 'CREATE_COMPLETE'
        cluster.stack_id = 'e6fc5721-d20f-4a08-9d4f-8f5e6c9e4f1b'
        lb = mock.Mock()
        with test.nested(
            mock.patch.object(magnum_archiver, 'm_client'),
            mock.patch.object(octavia_archiver, 'lb_client'),
            mock.patch('nectar_tools.expiry.archiver.time.sleep'),
        ) as (mock_magnum, mock_octavia, mock_sleep):
            mock_magnum.clusters.list.return_value = [cluster]
            mock_magnum.clusters.delete.__name__ = 'delete'
            # clusters.get keeps finding the cluster, so the wait times out.
            mock_octavia.load_balancers.return_value = [lb]

            ra.delete_resources(force=True)

            mock_magnum.clusters.delete.assert_called_once_with(cluster.uuid)
            mock_octavia.delete_load_balancer.assert_called_once_with(
                lb, cascade=True
            )


@mock.patch('nectar_tools.auth.get_session', new=mock.Mock())
class ArchiverTests(test.TestCase):
    def setUp(self):
        super().setUp()
        self.myid = 'fake'
        self.res = mock.Mock()
        self.res.state = 'fakestate'

        self.del_method = mock.Mock()
        self.del_method.__name__ = 'delete'
        self.check_method = mock.Mock()

    def test_remove_resource_with_exception(self):
        arc = archiver.Archiver()
        self.check_method.side_effect = Exception
        arc.remove_resource(
            self.del_method, self.check_method, self.myid, Exception, timeout=2
        )
        self.del_method.assert_called_once_with(self.myid)
        self.check_method.assert_called_once_with(self.myid)

    def test_remove_resource_with_property(self):
        arc = archiver.Archiver()
        self.check_method.return_value = self.res
        arc.remove_resource(
            self.del_method,
            self.check_method,
            self.myid,
            Exception,
            state_property='state',
            status=self.res.state,
            timeout=2,
        )
        self.del_method.assert_called_with(self.myid)
        self.check_method.assert_called_with(self.myid)

    def test_remove_resource_with_timeout(self):
        arc = archiver.Archiver()
        self.check_method.return_value = self.res
        self.assertRaises(
            exceptions.TimeoutError,
            arc.remove_resource,
            self.del_method,
            self.check_method,
            self.myid,
            Exception,
            state_property='state',
            status='blah',
            timeout=2,
        )
        self.del_method.assert_called_with(self.myid)
        self.check_method.assert_called_with(self.myid)

    def test_remove_resource_delete_failure(self):
        self.res.state = 'error'
        arc = archiver.Archiver()
        self.check_method.return_value = self.res
        self.assertRaises(
            exceptions.DeleteFailure,
            arc.remove_resource,
            self.del_method,
            self.check_method,
            self.myid,
            Exception,
            state_property='state',
            status='deleted',
            timeout=2,
            error_status='error',
        )
        self.del_method.assert_called_with(self.myid)
        self.check_method.assert_called_with(self.myid)
