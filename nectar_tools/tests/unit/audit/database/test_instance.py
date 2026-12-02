from unittest import mock

from nectar_tools.audit.database import instance
from nectar_tools import exceptions
from nectar_tools import test


LIVE_ID = '11111111-2222-3333-4444-555555555555'
GONE_ID = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'


def fake_queue(name, consumers=0, messages=0):
    return {'name': name, 'consumers': consumers, 'messages': messages}


class GuestagentQueueInstanceIdTests(test.TestCase):
    def test_topic_queue(self):
        self.assertEqual(
            LIVE_ID,
            instance.guestagent_queue_instance_id(f'guestagent.{LIVE_ID}'),
        )

    def test_server_queue(self):
        self.assertEqual(
            LIVE_ID,
            instance.guestagent_queue_instance_id(
                f'guestagent.{LIVE_ID}.{LIVE_ID}'
            ),
        )

    def test_fanout_queue(self):
        self.assertEqual(
            LIVE_ID,
            instance.guestagent_queue_instance_id(
                f'guestagent.{LIVE_ID}_fanout_0123456789abcdef'
            ),
        )

    def test_other_queues(self):
        for name in [
            'guestagent',
            'guestagent.',
            'guestagent.not-a-uuid',
            f'guestagent.{LIVE_ID}x',
            f'guestagent_{LIVE_ID}',
            f'other.{LIVE_ID}',
            'trove-conductor',
            'trove-conductor.trove-01',
            'reply_0123456789abcdef',
        ]:
            self.assertIsNone(
                instance.guestagent_queue_instance_id(name), name
            )


class CleanStaleGuestagentQueuesTests(test.TestCase):
    def _get_auditor(self, dry_run=False, limit=0):
        with test.nested(
            mock.patch('nectar_tools.auth.get_openstacksdk'),
            mock.patch('nectar_tools.auth.get_nova_client'),
            mock.patch('nectar_tools.auth.get_trove_client'),
            mock.patch('nectar_tools.auth.get_cinder_client'),
            mock.patch('nectar_tools.auth.get_keystone_client'),
        ):
            auditor = instance.DatabaseInstanceAuditor(
                ks_session=None, dry_run=dry_run, limit=limit
            )
        auditor.t_client.mgmt_instances.list.return_value = [
            mock.Mock(id=LIVE_ID)
        ]
        patcher = mock.patch('nectar_tools.auth.get_trove_rabbitmq_client')
        self.rabbit = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.rabbit.list_queues.return_value = []
        return auditor

    def test_deletes_queues_of_deleted_instance(self):
        auditor = self._get_auditor()
        self.rabbit.list_queues.return_value = [
            fake_queue(f'guestagent.{LIVE_ID}'),
            fake_queue(f'guestagent.{LIVE_ID}.{LIVE_ID}'),
            fake_queue(f'guestagent.{LIVE_ID}_fanout_0123456789abcdef'),
            fake_queue(f'guestagent.{GONE_ID}', messages=3),
            fake_queue(f'guestagent.{GONE_ID}.{GONE_ID}'),
            fake_queue(f'guestagent.{GONE_ID}_fanout_fedcba9876543210'),
        ]

        auditor.clean_stale_guestagent_queues()

        self.rabbit.list_queues.assert_called_once_with(
            'trove', columns=['name', 'consumers', 'messages']
        )
        self.assertEqual(
            [
                mock.call(vhost='trove', name=f'guestagent.{GONE_ID}'),
                mock.call(
                    vhost='trove', name=f'guestagent.{GONE_ID}.{GONE_ID}'
                ),
                mock.call(
                    vhost='trove',
                    name=f'guestagent.{GONE_ID}_fanout_fedcba9876543210',
                ),
            ],
            self.rabbit.delete_queue.call_args_list,
        )

    def test_uses_configured_vhost(self):
        test.CONF.set_override('rabbitmq_vhost', '/', group='trove')
        auditor = self._get_auditor()
        self.rabbit.list_queues.return_value = [
            fake_queue(f'guestagent.{GONE_ID}')
        ]

        auditor.clean_stale_guestagent_queues()

        self.rabbit.list_queues.assert_called_once_with(
            '/', columns=['name', 'consumers', 'messages']
        )
        self.rabbit.delete_queue.assert_called_once_with(
            vhost='/', name=f'guestagent.{GONE_ID}'
        )

    def test_ignores_other_queues(self):
        auditor = self._get_auditor()
        self.rabbit.list_queues.return_value = [
            fake_queue('trove-conductor'),
            fake_queue('trove-conductor.trove-01'),
            fake_queue('reply_0123456789abcdef'),
            fake_queue('guestagent.not-a-uuid'),
        ]

        auditor.clean_stale_guestagent_queues()

        self.rabbit.delete_queue.assert_not_called()

    def test_skips_queue_with_consumers(self):
        auditor = self._get_auditor()
        self.rabbit.list_queues.return_value = [
            fake_queue(f'guestagent.{GONE_ID}', consumers=1),
        ]

        with mock.patch.object(instance, 'LOG') as mock_log:
            auditor.clean_stale_guestagent_queues()

        self.rabbit.delete_queue.assert_not_called()
        mock_log.warning.assert_called_once()

    def test_dry_run(self):
        auditor = self._get_auditor(dry_run=True)
        self.rabbit.list_queues.return_value = [
            fake_queue(f'guestagent.{GONE_ID}'),
        ]

        auditor.clean_stale_guestagent_queues()

        self.rabbit.delete_queue.assert_not_called()

    def test_delete_failure_continues(self):
        auditor = self._get_auditor()
        self.rabbit.list_queues.return_value = [
            fake_queue(f'guestagent.{GONE_ID}'),
            fake_queue(f'guestagent.{GONE_ID}.{GONE_ID}'),
        ]
        self.rabbit.delete_queue.side_effect = [Exception('boom'), None]

        with mock.patch.object(instance, 'LOG') as mock_log:
            auditor.clean_stale_guestagent_queues()

        self.assertEqual(2, self.rabbit.delete_queue.call_count)
        mock_log.exception.assert_called_once()

    def test_limit_reached(self):
        auditor = self._get_auditor(limit=1)
        self.rabbit.list_queues.return_value = [
            fake_queue(f'guestagent.{GONE_ID}'),
            fake_queue(f'guestagent.{GONE_ID}.{GONE_ID}'),
        ]

        self.assertRaises(
            exceptions.LimitReached, auditor.clean_stale_guestagent_queues
        )
        self.rabbit.delete_queue.assert_called_once()

    def test_lists_queues_before_instances(self):
        auditor = self._get_auditor()
        manager = mock.Mock()
        manager.attach_mock(self.rabbit.list_queues, 'list_queues')
        manager.attach_mock(
            auditor.t_client.mgmt_instances.list, 'list_instances'
        )

        auditor.clean_stale_guestagent_queues()

        self.assertEqual(
            ['list_queues', 'list_instances'],
            [c[0] for c in manager.mock_calls],
        )


def fake_datastore(name, versions):
    datastore = mock.Mock(
        versions=[
            {
                'id': f'{name}-{number}',
                'name': v_name,
                'version': number,
                'active': active,
            }
            for v_name, number, active in versions
        ]
    )
    # name can't be passed to the Mock constructor, it names the mock
    datastore.name = name
    return datastore


def fake_instance(id, ds_type, version, version_number=None):
    datastore = {'type': ds_type, 'version': version}
    if version_number:
        datastore['version_number'] = version_number
    return mock.Mock(id=id, datastore=datastore)


class CleanStaleInstancesTests(test.TestCase):
    def _get_auditor(self, servers):
        with test.nested(
            mock.patch('nectar_tools.auth.get_openstacksdk'),
            mock.patch('nectar_tools.auth.get_nova_client'),
            mock.patch('nectar_tools.auth.get_trove_client'),
            mock.patch('nectar_tools.auth.get_cinder_client'),
            mock.patch('nectar_tools.auth.get_keystone_client'),
        ):
            auditor = instance.DatabaseInstanceAuditor(
                ks_session=None, dry_run=False
            )
        auditor.t_client.mgmt_instances.list.return_value = [
            mock.Mock(server_id='live-server')
        ]
        auditor.n_client.servers.list.return_value = servers
        return auditor

    @staticmethod
    def _server(id, secgroups=None):
        server = mock.Mock(spec=['id', 'security_groups'])
        server.id = id
        if secgroups is None:
            # nova omits the attribute when a server has no ports
            del server.security_groups
        else:
            server.security_groups = [{'name': g} for g in secgroups]
        return server

    def test_deletes_stale(self):
        auditor = self._get_auditor(
            [
                self._server('live-server', ['trove_sg-1']),
                self._server('stale-server', ['trove_sg-2']),
                self._server('no-secgroups'),
            ]
        )
        auditor.clean_stale_instances()
        auditor.n_client.servers.delete.assert_has_calls(
            [
                mock.call(server='stale-server'),
                mock.call(server='no-secgroups'),
            ],
            any_order=True,
        )
        self.assertEqual(2, auditor.n_client.servers.delete.call_count)

    def test_ignores_bastion(self):
        auditor = self._get_auditor(
            [
                self._server('live-server', ['trove_sg-1']),
                self._server(
                    'bastion', ['default', instance.BASTION_SECGROUP]
                ),
            ]
        )
        auditor.clean_stale_instances()
        auditor.n_client.servers.delete.assert_not_called()


class CheckDatastoreLatestTests(test.TestCase):
    def _get_auditor(self, instances):
        with test.nested(
            mock.patch('nectar_tools.auth.get_openstacksdk'),
            mock.patch('nectar_tools.auth.get_nova_client'),
            mock.patch('nectar_tools.auth.get_trove_client'),
            mock.patch('nectar_tools.auth.get_cinder_client'),
            mock.patch('nectar_tools.auth.get_keystone_client'),
        ):
            auditor = instance.DatabaseInstanceAuditor(
                ks_session=mock.Mock(), dry_run=True
            )
        auditor.t_client.datastores.list.return_value = [
            fake_datastore(
                'mysql',
                [
                    ('8.0-59', '8.0-59', 0),
                    ('8.0', '8.0.46', 1),
                    ('8.4', '8.4.11', 1),
                    ('8.4', '8.4.9', 0),
                ],
            ),
            fake_datastore('postgresql', [('16', '16.14', 1)]),
        ]
        auditor.t_client.mgmt_instances.list.return_value = instances
        return auditor

    def _run(self, instances):
        auditor = self._get_auditor(instances)
        with mock.patch.object(instance, 'LOG') as log:
            auditor.check_datastore_latest()
        return log

    def test_all_active_versions_are_current(self):
        log = self._run(
            [
                fake_instance('a', 'mysql', '8.0', '8.0.46'),
                fake_instance('b', 'mysql', '8.4', '8.4.11'),
                fake_instance('c', 'postgresql', '16', '16.14'),
            ]
        )
        log.error.assert_not_called()

    def test_inactive_version_is_outdated(self):
        log = self._run(
            [
                fake_instance('a', 'mysql', '8.0-59', '8.0-59'),
                fake_instance('b', 'mysql', '8.4', '8.4.11'),
            ]
        )
        log.error.assert_called_once_with(
            "Outdated datastore, %s running %s %s", 'a', 'mysql', '8.0-59'
        )

    def test_same_name_distinguished_by_version_number(self):
        log = self._run([fake_instance('a', 'mysql', '8.4', '8.4.9')])
        log.error.assert_called_once_with(
            "Outdated datastore, %s running %s %s", 'a', 'mysql', '8.4'
        )

    def test_no_version_number(self):
        log = self._run([fake_instance('a', 'mysql', '8.0-59')])
        log.error.assert_called_once_with(
            "Outdated datastore, %s running %s %s", 'a', 'mysql', '8.0-59'
        )

    def test_unknown_version(self):
        log = self._run([fake_instance('a', 'mysql', '9.0', '9.0.1')])
        log.error.assert_called_once_with(
            "Unknown datastore version, %s running %s %s (%s)",
            'a',
            'mysql',
            '9.0',
            '9.0.1',
        )
