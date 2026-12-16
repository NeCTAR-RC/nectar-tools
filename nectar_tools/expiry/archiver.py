import functools
import logging
import re
import time

from designateclient import exceptions as designate_exc
import glanceclient.exc as glance_exc
from heatclient import exc as heat_exc
from kubernetes.client.rest import ApiException as kube_api_exc
from magnumclient import exceptions as magnum_exc
from novaclient import exceptions as nova_exc
from swiftclient import exceptions as swift_exc

from nectar_tools import auth
from nectar_tools.common import magnum
from nectar_tools import config
from nectar_tools import exceptions
from nectar_tools import utils


EXPIRY_METADATA_KEY = 'expiry_locked'
ARCHIVE_ATTEMPTS = 10
CONF = config.CONF
LOG = logging.getLogger(__name__)

# apiVersion/plural for the Cluster API "Cluster" custom resource in the
# CAPI management cluster.
CAPI_GROUP = 'cluster.x-k8s.io'
CAPI_VERSION = 'v1beta1'
CAPI_PLURAL = 'clusters'

# Leave spec.paused alone on clusters magnum is deleting: a paused CAPI
# Cluster is never reconciled, so pausing would block its finalizers and
# wedge the deletion. Clusters still being created (or that failed to
# create) already have a CAPI Cluster object and are paused like any other,
# otherwise CAPI keeps reconciling nodes that Nova has stopped.
CAPI_PAUSE_SKIP_STATUSES = (
    'DELETE_IN_PROGRESS',
    'DELETE_FAILED',
    'DELETE_COMPLETE',
)


class Archiver:
    def __init__(self, ks_session=None, dry_run=False):
        self.k_client = auth.get_keystone_client(ks_session)
        self.g_client = auth.get_glance_client(ks_session)
        self.dry_run = dry_run
        self.ks_session = ks_session

    def is_archive_successful(self):
        return True

    def is_delete_successful(self):
        return True

    def zero_quota(self):
        raise NotImplementedError

    def reset_quota(self):
        raise NotImplementedError

    def delete_quota(self):
        raise NotImplementedError

    def stop_resources(self):
        raise NotImplementedError

    def start_resources(self):
        raise NotImplementedError

    def archive_resources(self):
        raise NotImplementedError

    def delete_resources(self, force=False):
        raise NotImplementedError

    def delete_archives(self):
        raise NotImplementedError

    def enable_resources(self):
        raise NotImplementedError

    def create_resources(self):
        raise NotImplementedError

    @staticmethod
    def remove_resource(
        delete_method,
        check_method,
        resource_id,
        not_found_exception,
        state_property=None,
        status=None,
        timeout=240,
        error_status=None,
    ):
        """poll an object until property == state or exc exception caught

        :param func delete_method: Method used to delete the resource
        :param func check_method: Method used to check if the resource exists
        :param str resource_id: Resource ID to remove
        :param exception not_found_exception: Exception raised when the
                                              resource does not exist
        :param str state_property (optional): Name of the state property for
                                              the resource
        :param str status (optional): The state of the resource when it is
                                      deleted
        :param int timeout (optional): max time to poll (in seconds)
                                       should be a power of 2
        :param str error_status (optional): The state of the resource when it
                                            fails to delete
        """
        delay = 5
        total = 0
        try:
            delete_method(resource_id)
        except not_found_exception:
            return

        while total <= timeout:
            try:
                res = check_method(resource_id)
            except not_found_exception:
                return
            if state_property:
                current_state = getattr(res, state_property)
                if current_state == status:
                    return
                elif current_state == error_status:
                    raise exceptions.DeleteFailure()
            time.sleep(delay)
            total = total + delay

        delete_method_name = ".".join(
            [delete_method.__module__, delete_method.__name__]
        )
        msg = f'{delete_method_name} for {resource_id} timed out'
        raise exceptions.TimeoutError(msg)


class JupyterHubVolumeArchiver(Archiver):
    def __init__(self, pvc, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)

        self.pvc = pvc

        self.id = pvc.metadata.name
        self.kube_client = auth.get_kube_client()
        self.kube_ns = CONF.kubernetes_client.namespace

    def _delete_pvc(self):
        LOG.debug("Found JupyerHub PVC %s", self.id)

        if not self.dry_run:
            LOG.info("Deleting JupyerHub PVC: %s", self.id)
            self.kube_client.delete_namespaced_persistent_volume_claim(
                self.id, self.kube_ns
            )
        else:
            LOG.info("Would delete JupyterHub PVC: %s", self.id)

    def stop_resources(self):
        # Nothing really to do
        return

    def delete_resources(self, force=False):
        if not force:
            return
        self._delete_pvc()

    def is_delete_successful(self):
        try:
            self.kube_client.read_namespaced_persistent_volume_claim(
                self.id, self.kube_ns
            )
        except kube_api_exc as e:
            if e.status == 404:
                return True
            raise
        LOG.debug("JupyterHub PVC %s still exists", self.id)
        return False


class ImageArchiver(Archiver):
    def __init__(self, image, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)
        self.image = image

    def is_delete_successful(self):
        try:
            self.g_client.images.get(self.image.id)
        except glance_exc.HTTPNotFound:
            return True
        LOG.debug("Image %s still exists", self.image.id)
        return False

    def _delete_image(self, image):
        LOG.debug("Found image %s", image.id)

        if image.protected:
            self._unprotect_image(image)

        if not self.dry_run:
            LOG.info("Deleting image %s", image.id)
            self.g_client.images.delete(image.id)
        else:
            LOG.info("Would delete image %s", image.id)

    def _restrict_image(self, image):
        LOG.debug("Found image %s", image.id)

        if image.protected:
            LOG.warning("Can't restrict protected image %s", image.id)
            return
        else:
            if image.visibility != 'private':
                if not self.dry_run:
                    LOG.info("Making image %s private", image.id)
                    self.g_client.images.update(image.id, visibility='private')
                else:
                    LOG.info("Would make image %s private", image.id)
            else:
                LOG.info("Image %s was already private", image.id)

    def _hide_image(self, image):
        LOG.debug("Found image %s", image.id)

        if image.protected:
            self._unprotect_image(image)

        if image.os_hidden is False:
            if not self.dry_run:
                LOG.info("Making image %s hidden", image.id)
                self.g_client.images.update(image.id, os_hidden=True)
            else:
                LOG.info("Would make image %s hidden", image.id)
        else:
            LOG.info("Image %s was already hidden", image.id)

    def _unhide_image(self, image):
        LOG.debug("Found image %s", image.id)

        if image.protected:
            self._unprotect_image(image)

        if image.os_hidden is True:
            if not self.dry_run:
                LOG.info("Making image %s unhidden", image.id)
                self.g_client.images.update(image.id, os_hidden=False)
            else:
                LOG.info("Would make image %s unhidden", image.id)
        else:
            LOG.info("Image %s was already unhidden", image.id)

    def _unprotect_image(self, image):
        LOG.debug("Unprotected image %s", image.id)
        if not self.dry_run:
            LOG.info("Making image %s unprotected", image.id)
            self.g_client.images.update(image.id, protected=False)
        else:
            LOG.info("Would make image %s unprotected", image.id)

    def delete_resources(self, force=False):
        if not force:
            return
        self._delete_image(self.image)

    def restrict_resources(self):
        self._restrict_image(self.image)

    def stop_resources(self):
        self._hide_image(self.image)

    def start_resources(self):
        self._unhide_image(self.image)


class NovaArchiver(Archiver):
    def __init__(self, project, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)
        self.n_client = auth.get_nova_client(self.ks_session)
        self.project = project
        self.images = None
        self.instances = None

    def is_archive_successful(self):
        instances = self._all_instances()

        if len(instances) == 0:
            return True

        LOG.debug('Found %d instances', len(instances))

        project_archive_success = True

        for instance in instances:
            if not self._instance_has_archive(instance):
                project_archive_success = False
        return project_archive_success

    def is_delete_successful(self):
        instances = self._all_instances()
        if len(instances) == 0:
            return True
        LOG.debug("%s: %d instances remain", self.project.id, len(instances))
        return False

    def _is_boot_from_volume(self, instance):
        if instance.image == '':
            return True
        # Nova classifies an instance as volume backed by its root BDM,
        # not by the image field, and e.g. a rebuilt volume-backed
        # instance reports an image. Check whether an attached volume is
        # the root device so we agree with what Nova will do on snapshot.
        attached = getattr(
            instance, 'os-extended-volumes:volumes_attached', []
        )
        root_device = getattr(
            instance, 'OS-EXT-SRV-ATTR:root_device_name', None
        )
        if not attached or not root_device:
            return False
        attachments = self.n_client.volumes.get_server_volumes(instance.id)
        return any(a.device == root_device for a in attachments)

    def _instance_has_archive(self, instance):
        LOG.debug('Checking instance: %s (%s)', instance.id, instance.status)
        task_state = getattr(instance, 'OS-EXT-STS:task_state')
        if task_state in [
            'image_snapshot_pending',
            'image_snapshot',
            'image_pending_upload',
        ]:
            return False
        if self._is_boot_from_volume(instance):
            LOG.info(
                "%s: Instance %s is boot from volume skipping archive",
                self.project.id,
                instance.id,
            )
            return True

        if instance.status == 'SHELVED_OFFLOADED':
            LOG.info(
                "%s: Instance %s is shelved, skipping archive",
                self.project.id,
                instance.id,
            )
            return True

        image = self._get_image_by_instance_id(instance.id)
        if image:
            if image.status == 'active':
                LOG.info(
                    '%s: Instance %s archived successfully',
                    self.project.id,
                    instance.id,
                )
                return True
            elif image.status in ['queued', 'saving']:
                LOG.info(
                    "Archiving in progress (%s) for %s (image: %s)",
                    image.status,
                    instance.id,
                    image.id,
                )
                return False
            else:
                LOG.warning('Image found with status: %s', image.status)
                return False

        LOG.debug('Archive for instance %s not found', instance.id)
        return False

    def zero_quota(self):
        if not self.dry_run:
            self.n_client.quotas.delete(tenant_id=self.project.id)
        LOG.debug("%s: Zero nova quota", self.project.id)

    def delete_quota(self):
        if not self.dry_run:
            self.n_client.quotas.delete(tenant_id=self.project.id)
        LOG.debug("%s: Delete nova quota", self.project.id)

    def stop_resources(self):
        instances = self._all_instances()
        for instance in instances:
            self._lock_instance(instance)
            self._stop_instance(instance)

    def archive_resources(self):
        instances = self._all_instances()
        for instance in instances:
            if self._instance_has_archive(instance):
                self._delete_instance(instance)
            else:
                self._archive_instance(instance)

    def delete_resources(self, force=False):
        instances = self._all_instances()
        for instance in instances:
            if force or self._instance_has_archive(instance):
                self._delete_instance(instance)
            else:
                LOG.warning("Instance %s has no archive", instance.id)

    def enable_resources(self):
        instances = self._all_instances()
        for instance in instances:
            # Don't unlock security locked instances
            security = instance.metadata.get('security_ticket')
            # Look for both old and new methods
            locked_metadata = instance.metadata.get(EXPIRY_METADATA_KEY)
            locked_reason = instance.locked_reason == EXPIRY_METADATA_KEY
            if not security and (locked_metadata or locked_reason):
                self._unlock_instance(instance)

    def delete_archives(self):
        """Delete all image snapshots"""
        images = self._get_project_images()
        LOG.debug(
            "%s: Found %s instance archive image", self.project.id, len(images)
        )
        for image in images:
            if not self.dry_run:
                self.g_client.images.delete(image.id)
                LOG.info("%s: Deleted image %s", self.project.id, image.id)
            else:
                LOG.info(
                    "%s: Would delete image %s(%s)",
                    self.project.id,
                    image.name,
                    image.id,
                )

    def _all_instances(self):
        if self.instances is None:
            # The Nova list servers fails occasionally with a 504 error
            # e.g. due to transient DB connection issues.  Retry a couple
            # of times as a workaround.
            MAX_RETRIES = 2
            for retry in range(MAX_RETRIES + 1):
                try:
                    instances = []
                    marker = None
                    opts = {"all_tenants": True, 'tenant_id': self.project.id}

                    while True:
                        if marker:
                            opts["marker"] = marker
                        result = self.n_client.servers.list(search_opts=opts)
                        if not result:
                            break  # ... the paging loop
                        instances.extend(result)
                        marker = instances[-1].id
                    self.instances = instances
                    break  # ... the retry loop
                except nova_exc.ClientException as e:
                    if e.code != 504:
                        raise e
                    if retry == MAX_RETRIES:
                        LOG.info(
                            "%s: 'nova list' still failing after "
                            "%s retries; giving up",
                            self.project.id,
                            retry,
                        )
                        raise e
                    LOG.info(
                        "%s: Retrying 'nova list' after an HTTP %s error",
                        self.project.id,
                        e.code,
                    )

        return self.instances

    def _archive_instance(self, instance):
        # Increment the archive attempt counter
        attempts = int(instance.metadata.get('archive_attempts', 0))
        if attempts >= ARCHIVE_ATTEMPTS:
            # Duty ops needs to look into this, so ...
            LOG.warn(
                'Limit reached for archive attempts of instance %s',
                instance.id,
            )
            return

        set_attempts = attempts + 1
        task_state = getattr(instance, 'OS-EXT-STS:task_state')
        vm_state = getattr(instance, 'OS-EXT-STS:vm_state')

        if instance.status in ('ERROR', 'BUILD'):
            host = getattr(instance, 'OS-EXT-SRV-ATTR:host')
            if not host:
                LOG.info(
                    "Instance %s in %s and no host",
                    instance.id,
                    instance.status,
                )
                self._delete_instance(instance)
                return
            LOG.debug(
                "%s: Can't snapshot %s due to instance status %s",
                self.project.id,
                instance.id,
                instance.status,
            )
            return

        if instance.status == 'DELETED' or task_state == 'deleting':
            self._delete_instance(instance)
            return

        if instance.status == 'ACTIVE':
            # Instance should be stopped when moving into suspended status
            # but we can stop for now and start archiving next run
            LOG.warning(
                "%s: Instance %s is running, expected it to be stopped",
                self.project.id,
                instance.id,
            )
            self._stop_instance(instance)
            return

        if task_state in [
            'suspending',
            'image_snapshot_pending',
            'image_snapshot',
            'image_pending_upload',
            'image_uploading',
            'powering-off',
            'powering-on',
        ]:
            LOG.debug(
                "%s: Can't snapshot %s due to task_state %s",
                self.project.id,
                instance.id,
                task_state,
            )
            return

        if vm_state in ['stopped', 'suspended', 'paused']:
            # We need to be in stopped, suspended or paused state to
            # create an image
            archive_name = f"{instance.id}_archive"

            if self.dry_run:
                LOG.info(
                    "%s: Would create archive %s (attempt %d/%d)",
                    self.project.id,
                    archive_name,
                    set_attempts,
                    ARCHIVE_ATTEMPTS,
                )
            else:
                metadata = {'archive_attempts': str(set_attempts)}
                self.n_client.servers.set_meta(instance.id, metadata)

                try:
                    LOG.info(
                        "%s: Creating archive %s (attempt %d/%d)",
                        self.project.id,
                        archive_name,
                        set_attempts,
                        ARCHIVE_ATTEMPTS,
                    )
                    image_id = self.n_client.servers.create_image(
                        instance.id,
                        archive_name,
                        metadata={'nectar_archive': 'True'},
                    )
                    LOG.info(
                        "%s: Archived image id: %s", self.project.id, image_id
                    )
                    # The snapshot is created owned by the project running
                    # expiry. Transfer ownership to the target project so it
                    # is found by the archive checks (which filter images by
                    # owner) and is cleaned up along with the project.
                    self.g_client.images.update(
                        image_id, owner=self.project.id
                    )
                except Exception as e:
                    LOG.error(
                        "%s: Error creating archive: %s", self.project.id, e
                    )
        else:
            # Fail in an unknown state
            LOG.warning(
                "%s: Instance %s is %s (vm_state: %s)",
                self.project.id,
                instance.id,
                instance.status,
                vm_state,
            )

    def _stop_instance(self, instance):
        task_state = getattr(instance, 'OS-EXT-STS:task_state')
        vm_state = getattr(instance, 'OS-EXT-STS:vm_state')

        if instance.status == 'SHUTOFF':
            LOG.debug("Instance %s already SHUTOFF", instance.id)
        elif instance.status == 'ACTIVE':
            if task_state:
                LOG.info(
                    "Cannot stop instance %s in task_state=%s",
                    instance.id,
                    task_state,
                )
            else:
                if self.dry_run:
                    LOG.info("Instance %s would be stopped", instance.id)
                else:
                    LOG.info("Stopping instance %s", instance.id)
                    self.n_client.servers.stop(instance.id)
        else:
            LOG.info(
                "Instance %s is %s (task_state=%s vm_state=%s)",
                instance.id,
                instance.status,
                task_state,
                vm_state,
            )

    def _lock_instance(self, instance):
        if self.dry_run:
            LOG.info("Instance %s would be locked", instance.id)
        else:
            self.n_client.servers.lock(instance.id, reason=EXPIRY_METADATA_KEY)
            LOG.info("%s: Locked instance %s", self.project.id, instance.id)

    def _unlock_instance(self, instance):
        if not instance.locked:
            return
        if self.dry_run:
            LOG.info("Instance %s would be unlocked", instance.id)
        else:
            self.n_client.servers.unlock(instance.id)
            LOG.info("%s: Unlocked instance %s", self.project.id, instance.id)

    def _delete_instance(self, instance):
        if self.dry_run:
            LOG.info(
                "%s: Would delete instance: %s", self.project.id, instance.id
            )
        else:
            LOG.info("%s: Deleting instance: %s", self.project.id, instance.id)
            if instance.status == 'VERIFY_RESIZE':
                LOG.info(
                    "%s: Confirming resize for doomed instance: %s",
                    self.project.id,
                    instance.id,
                )
                self.n_client.servers.confirm_resize(instance.id)
            self.n_client.servers.delete(instance.id)

    def _get_image_by_instance_id(self, instance_id):
        """Get an archive image by instance_id"""
        image_name = f'{instance_id}_archive'
        images = self._get_project_images()
        for image in images:
            if image.name == image_name:
                return image

    def _get_project_images(self):
        if self.images is None:
            images = [
                i
                for i in self.g_client.images.list(
                    filters={
                        'owner_id': self.project.id,
                        'nectar_archive': 'True',
                    }
                )
            ]
            self.images = images
        return self.images


class ZoneInstanceArchiver(NovaArchiver):
    def __init__(self, project, ks_session=None, dry_run=False):
        super().__init__(project, ks_session, dry_run)
        self.a_client = auth.get_allocation_client(ks_session)
        self.allocation = self.a_client.allocations.get(project.allocation_id)

    def delete_quota(self):
        # This archiver only removes a project's out-of-zone instances; the
        # project itself remains active, so its nova quota must be left alone.
        raise NotImplementedError

    def _all_instances(self):
        instances = utils.get_out_of_zone_instances(
            self.ks_session, self.allocation, self.project
        )
        return instances

    def _get_project_images(self):
        if self.images is None:
            instances = self._all_instances()
            archived_images = []
            for instance in instances:
                images = self.g_client.images.list(
                    filters={
                        'owner_id': self.project.id,
                        'nectar_archive': 'True',
                        'instance_uuid': instance.id,
                    }
                )
                archived_images.extend(images)
            self.images = archived_images
        return self.images


class CinderArchiver(Archiver):
    def __init__(self, project, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)
        self.c_client = auth.get_cinder_client(ks_session)
        self.project = project
        self.volumes = None
        self.backups = None

    def is_delete_successful(self):
        volumes = self._all_volumes()
        backups = self._all_backups()
        if not volumes and not backups:
            return True
        LOG.debug(
            "%s: %d volumes and %d backups remain",
            self.project.id,
            len(volumes),
            len(backups),
        )
        return False

    def zero_quota(self):
        if not self.dry_run:
            self.c_client.quotas.delete(tenant_id=self.project.id)
        LOG.debug("%s: Zero cinder quota", self.project.id)

    def delete_quota(self):
        if not self.dry_run:
            self.c_client.quotas.delete(tenant_id=self.project.id)
        LOG.debug("%s: Delete cinder quota", self.project.id)

    def delete_resources(self, force=False):
        if not force:
            return

        volumes = self._all_volumes()
        for volume in volumes:
            self._delete_volume(volume)
        backups = self._all_backups()
        for backup in backups:
            self._delete_backup(backup)

    def _all_volumes(self):
        if self.volumes is None:
            opts = {'all_tenants': True, 'project_id': self.project.id}
            volumes = self.c_client.volumes.list(search_opts=opts)
            self.volumes = volumes
        return self.volumes

    def _delete_volume(self, volume):
        if self.dry_run:
            LOG.info("%s: Would delete volume: %s", self.project.id, volume.id)
        else:
            LOG.info("%s: Deleting volume: %s", self.project.id, volume.id)
            self.c_client.volumes.delete(volume.id, cascade=True)

    def _all_backups(self):
        if self.backups is None:
            opts = {'all_tenants': True, 'project_id': self.project.id}
            backups = self.c_client.backups.list(search_opts=opts)
            self.backups = backups
        return self.backups

    def _delete_backup(self, backup):
        if self.dry_run:
            LOG.info(
                "%s: Would delete volume backup: %s",
                self.project.id,
                backup.id,
            )
        else:
            LOG.info(
                "%s: Deleting volume backup: %s", self.project.id, backup.id
            )
            self.c_client.backups.delete(backup.id, force=True)


class NeutronBasicArchiver(Archiver):
    def __init__(self, project, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)
        self.ne_client = auth.get_openstacksdk(ks_session).network
        self.project = project

    def is_delete_successful(self):
        remaining = self._list_remaining_resources()
        if not remaining:
            return True
        LOG.debug(
            "%s: Neutron resources remain: %s",
            self.project.id,
            ', '.join(remaining),
        )
        return False

    def _list_remaining_resources(self):
        remaining = []
        ports = list(self.ne_client.ports(project_id=self.project.id))
        if ports:
            remaining.append(f'{len(ports)} ports')
        sgs = [
            sg
            for sg in self.ne_client.security_groups(
                project_id=self.project.id
            )
            if sg['name'] != 'default'
        ]
        if sgs:
            remaining.append(f'{len(sgs)} security_groups')
        return remaining

    def zero_quota(self):
        if not self.dry_run:
            self.ne_client.update_quota(
                self.project.id,
                # Neutron (quota-check-limit-default) refuses a limit
                # below current usage unless forced, and every project
                # has at least its default security group.
                force=True,
                port=0,
                security_group=0,
                # Note: if we set the 'security_group_rule' quota
                # to zero, Neutron won't let us list the rules to
                # be deleted.  (And a non-zero quota is harmless)
                security_group_rule=10,
                floatingip=0,
                router=0,
                network=0,
                subnet=0,
            )
        LOG.debug("%s: Zero neutron quota", self.project.id)

    def delete_quota(self):
        if self.dry_run:
            LOG.debug("%s: Would delete neutron quota", self.project.id)
            return
        # A project may have no custom neutron quota; the SDK ignores
        # the resulting NotFound by default (ignore_missing=True).  The
        # default quota still applies and there is nothing to delete.
        self.ne_client.delete_quota(self.project.id)
        LOG.debug("%s: Delete neutron quota", self.project.id)

    def delete_resources(self, force=False):
        # Because we can't archive only delete when forced
        if not force:
            return

        self._delete_neutron_resources(
            'ports', self.ne_client.ports, self.ne_client.delete_port
        )
        self._delete_neutron_resources(
            'security_groups',
            self.ne_client.security_groups,
            self.ne_client.delete_security_group,
        )
        self._delete_neutron_resources(
            'security_group_rules',
            self.ne_client.security_group_rules,
            self.ne_client.delete_security_group_rule,
        )

    def _delete_neutron_resources(
        self, name, list_method, delete_method, list_args={}, log_name=None
    ):
        if not log_name:
            log_name = name
        resources = list(list_method(project_id=self.project.id, **list_args))
        LOG.debug("%s: Found %s %s", self.project.id, len(resources), log_name)
        if not resources:
            return
        for r in resources:
            if name == 'security_groups' and r['name'] == 'default':
                LOG.debug(
                    "%s: Skip default security group %s",
                    self.project.id,
                    r['id'],
                )
                continue

            if not self.dry_run:
                delete_method(r['id'])
                LOG.info(
                    "%s: Deleted %s %s", self.project.id, log_name, r['id']
                )
            else:
                LOG.info(
                    "%s: Would delete %s %s",
                    self.project.id,
                    log_name,
                    r['id'],
                )


class NeutronArchiver(NeutronBasicArchiver):
    def _list_remaining_resources(self):
        remaining = super()._list_remaining_resources()
        fips = list(self.ne_client.ips(project_id=self.project.id))
        if fips:
            remaining.append(f'{len(fips)} floatingips')
        routers = list(self.ne_client.routers(project_id=self.project.id))
        if routers:
            remaining.append(f'{len(routers)} routers')
        subnets = list(self.ne_client.subnets(project_id=self.project.id))
        if subnets:
            remaining.append(f'{len(subnets)} subnets')
        networks = list(self.ne_client.networks(project_id=self.project.id))
        if networks:
            remaining.append(f'{len(networks)} networks')
        return remaining

    def delete_resources(self, force=False):
        # Because we can't archive only delete when forced
        if not force:
            return []

        self._delete_neutron_resources(
            'floatingips',
            self.ne_client.ips,
            self.ne_client.delete_ip,
        )
        self._delete_routers()

        super().delete_resources(force=force)

        self._delete_neutron_resources(
            'subnets',
            self.ne_client.subnets,
            self.ne_client.delete_subnet,
        )
        self._delete_neutron_resources(
            'networks',
            self.ne_client.networks,
            self.ne_client.delete_network,
        )

    def _delete_routers(self):
        routers = list(self.ne_client.routers(project_id=self.project.id))
        LOG.debug("%s: Found %s routers", self.project.id, len(routers))

        for router in routers:
            self.ne_client.update_router(router['id'], routes=[])
            interfaces = self.ne_client.ports(
                device_id=router['id'], device_owner='network:router_interface'
            )
            for interface in interfaces:
                if not self.dry_run:
                    self.ne_client.remove_interface_from_router(
                        router['id'], port_id=interface['id']
                    )
            if not self.dry_run:
                self.ne_client.delete_router(router['id'])
                LOG.info(
                    "%s: Deleted router %s", self.project.id, router['id']
                )
            else:
                LOG.info(
                    "%s: Would delete router %s", self.project.id, router['id']
                )


class OctaviaArchiver(Archiver):
    def __init__(self, project, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)
        self.lb_client = auth.get_openstacksdk(ks_session).load_balancer
        self.project = project

    def is_delete_successful(self):
        lbs = list(self.lb_client.load_balancers(project_id=self.project.id))
        if not lbs:
            return True
        LOG.debug("%s: %d load balancers remain", self.project.id, len(lbs))
        return False

    def zero_quota(self):
        if not self.dry_run:
            LOG.info("%s: Zero octavia quota", self.project.id)
            self.lb_client.delete_quota(self.project.id)
        else:
            LOG.info("%s: Would zero octavia quota", self.project.id)

    def delete_quota(self):
        if not self.dry_run:
            LOG.info("%s: Delete octavia quota", self.project.id)
            self.lb_client.delete_quota(self.project.id)
        else:
            LOG.info("%s: Would delete octavia quota", self.project.id)

    def delete_resources(self, force=False):
        if not force:
            return
        lbs = self.lb_client.load_balancers(project_id=self.project.id)
        for lb in lbs:
            if not self.dry_run:
                LOG.info("%s: Deleting LB %s", self.project.id, lb.id)
                self.lb_client.delete_load_balancer(lb, cascade=True)
            else:
                LOG.info("%s: Would delete LB %s", self.project.id, lb.id)


class ProjectImagesArchiver(ImageArchiver):
    def __init__(self, project, ks_session=None, dry_run=False):
        Archiver.__init__(self, ks_session, dry_run)
        self.project = project

    def is_delete_successful(self):
        images = list(
            self.g_client.images.list(filters={'owner': self.project.id})
        )
        if not images:
            return True
        LOG.debug("%s: %d project images remain", self.project.id, len(images))
        return False

    def delete_resources(self, force=False):
        if not force:
            return

        images = list(
            self.g_client.images.list(filters={'owner': self.project.id})
        )
        for image in images:
            if image.visibility != 'private':
                LOG.warning(
                    "Can't delete image %s visibility=%s",
                    image.id,
                    image.visibility,
                )
            else:
                self._delete_image(image)

    def restrict_resources(self, force=False):
        if not force:
            return
        images = list(
            self.g_client.images.list(filters={'owner': self.project.id})
        )
        for image in images:
            self._restrict_image(image)

    def stop_resources(self):
        raise NotImplementedError


class SwiftArchiver(Archiver):
    SWIFT_QUOTA_KEY = 'x-account-meta-quota-bytes'

    def __init__(self, project, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)
        self.project = project
        self.s_client = auth.get_swift_client(
            ks_session, project_id=self.project.id
        )

    def is_delete_successful(self):
        _, containers = self.s_client.get_account()
        if not containers:
            return True
        LOG.debug(
            "%s: %d swift containers remain",
            self.project.id,
            len(containers),
        )
        return False

    def zero_quota(self):
        if not self.dry_run:
            self.s_client.post_account(
                headers={SwiftArchiver.SWIFT_QUOTA_KEY: 0}
            )
        LOG.debug("%s: Zero swift quota", self.project.id)

    def delete_resources(self, force=False):
        if not force:
            return

        # full_listing=True pages through all containers/objects; Swift
        # otherwise caps each listing at 10000 and we would only delete the
        # first page in a single run.
        account, containers = self.s_client.get_account(full_listing=True)
        for c in containers:
            # Delete every container, including public and shared ones
            # (those with a read ACL set).
            _, objects = self.s_client.get_container(
                c['name'], full_listing=True
            )
            self._delete_container(c, objects)

    def _delete_container(self, container, objects):
        for obj in objects:
            if not self.dry_run:
                LOG.debug(
                    "%s: Deleting object %s/%s",
                    self.project.id,
                    container['name'],
                    obj['name'],
                )
                try:
                    self.s_client.delete_object(container['name'], obj['name'])
                except Exception:
                    LOG.info(
                        "%s: Failed to delete object %s/%s",
                        self.project.id,
                        container['name'],
                        obj['name'],
                    )
            else:
                LOG.info(
                    "%s: Would delete object %s/%s",
                    self.project.id,
                    container['name'],
                    obj['name'],
                )
        if not self.dry_run:
            LOG.info(
                "%s: Deleting container %s", self.project.id, container['name']
            )
            try:
                self.s_client.delete_container(container['name'])
            except swift_exc.ClientException as e:
                if e.http_reason == 'Conflict':
                    raise exceptions.TryNextTimeError(
                        'Swift container not empty yet'
                    )
                else:
                    raise e
        else:
            LOG.info(
                "%s: Would delete container %s",
                self.project.id,
                container['name'],
            )


class DesignateArchiver(Archiver):
    def __init__(self, project, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)
        self.project = project
        if not dry_run:
            self.d_client = auth.get_designate_client(
                ks_session, project_id=self.project.id
            )

    def is_delete_successful(self):
        if self.dry_run:
            return True
        zones = list(self.d_client.zones.list())
        if not zones:
            return True
        LOG.debug("%s: %d designate zones remain", self.project.id, len(zones))
        return False

    def zero_quota(self):
        if self.dry_run:
            LOG.info("%s: Would zero designate quota", self.project.id)
            return
        quota = {
            'zones': 0,
            'zone_recordsets': 0,
            'zone_records': 0,
            'recordset_records': 0,
            'api_export_size': 0,
        }
        self.d_client.session.sudo_project_id = None  # admin
        self.d_client.quotas.update(self.project.id, quota)
        LOG.debug("%s: Zero designate quota", self.project.id)

    def delete_quota(self):
        if self.dry_run:
            LOG.info("%s: Would delete designate quota", self.project.id)
            return
        self.d_client.session.sudo_project_id = None  # admin
        self.d_client.quotas.reset(self.project.id)
        LOG.debug("%s: Delete designate quota", self.project.id)

    def delete_resources(self, force=False):
        if not force:
            return

        zones = self.d_client.zones.list()
        for zone in zones:
            self._delete_zone(zone)

    def _delete_zone(self, zone):
        if self.dry_run:
            LOG.info("%s: Would delete zone: %s", self.project.id, zone.id)
        else:
            LOG.info("%s: Deleting zone: %s", self.project.id, zone.id)
            self.d_client.zones.delete(zone['id'])

    def _clean_zone_name(self, name):
        name = name.lower()
        name = name.replace('_', '-')  # convert all underscores to dashes
        name = re.sub(r'[^a-z0-9-]+', '', name)  # only alpha-numeric & dashes
        name = re.sub(r'(-)\1+', r'\1', name)  # remove duplicate dashes
        name = re.sub(r'^[^a-z0-9]', '', name)  # no leading dash
        name = name[:62]  # limit to 62 chars
        name = re.sub(r'[^a-z0-9]$', '', name)  # no trailing dash
        return name

    def create_resources(self):
        if self.dry_run:
            if self.project:
                LOG.info("%s: Would create designate zone", self.project.id)
            else:
                LOG.info("Would create designate zone for project")
        else:
            sub_name = self._clean_zone_name(self.project.name)
            zone_name = f"{sub_name}.{CONF.designate.user_domain}"

            try:
                self.d_client.zones.get(zone_name)
                LOG.debug(
                    "%s: Zone already exists: %s", self.project.id, zone_name
                )
            except designate_exc.NotFound:
                self._create_zone(zone_name)

    def _create_zone(self, name):
        if self.dry_run:
            LOG.info(
                "%s: Would create designate zone %s", self.project.id, name
            )
        else:
            self.d_client.session.sudo_project_id = None  # admin
            LOG.debug("%s: Creating new zone %s", self.project.id, name)
            try:
                zone = self.d_client.zones.get(name)
            except designate_exc.NotFound:
                zone = self.d_client.zones.create(
                    name, email=CONF.designate.zone_email
                )

            LOG.debug(
                "%s: Transferring zone %s to project",
                self.project.id,
                zone['name'],
            )
            create_req = self.d_client.zone_transfers.create_request(
                name, self.project.id
            )

            self.d_client.session.sudo_project_id = self.project.id  # noadmin
            accept_req = self.d_client.zone_transfers.accept_request(
                create_req['id'], create_req['key']
            )

            if accept_req['status'] == 'COMPLETE':
                LOG.info(
                    "%s: Zone %s transfer to project %s is complete",
                    self.project.id,
                    zone['name'],
                    self.project.id,
                )
                return zone
            else:
                LOG.error(
                    "%s: Zone %s transfer to project %s is: %s",
                    self.project.id,
                    zone['name'],
                    self.project.id,
                    accept_req['status'],
                )


class MagnumArchiver(Archiver):
    def __init__(self, project, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)
        self.project = project
        self.m_client = auth.get_magnum_client(ks_session)

    @functools.cached_property
    def capi_client(self):
        # Only needed when a CAPI cluster has to be (un)paused, so build it
        # lazily rather than requiring [capi_client] config for every
        # project that has the magnum archiver enabled.
        return auth.get_capi_client()

    def _project_clusters(self):
        # TODO(ade): needs fixing since it's a generator of all clusters
        return [
            c
            for c in self.m_client.clusters.list(detail=True)
            if c.project_id == self.project.id
        ]

    def _set_cluster_paused(self, cluster, paused):
        if magnum.get_cluster_driver(cluster) != magnum.Driver.CAPI:
            return
        if cluster.status in CAPI_PAUSE_SKIP_STATUSES:
            return

        namespace = magnum.capi_cluster_namespace(cluster)
        name = cluster.stack_id

        if self.dry_run:
            LOG.info(
                "%s: Would set paused=%s on CAPI cluster %s/%s",
                self.project.id,
                paused,
                namespace,
                name,
            )
            return

        LOG.info(
            "%s: Setting paused=%s on CAPI cluster %s/%s",
            self.project.id,
            paused,
            namespace,
            name,
        )
        try:
            self.capi_client.patch_namespaced_custom_object(
                group=CAPI_GROUP,
                version=CAPI_VERSION,
                namespace=namespace,
                plural=CAPI_PLURAL,
                name=name,
                body={'spec': {'paused': paused}},
            )
        except kube_api_exc as e:
            if e.status == 404:
                LOG.warning(
                    "%s: CAPI cluster %s/%s not found, skipping",
                    self.project.id,
                    namespace,
                    name,
                )
                return
            raise

    def stop_resources(self):
        for cluster in self._project_clusters():
            self._set_cluster_paused(cluster, True)

    def enable_resources(self):
        for cluster in self._project_clusters():
            self._set_cluster_paused(cluster, False)

    def is_delete_successful(self):
        clusters = self._project_clusters()
        if not clusters:
            return True
        LOG.debug("%s: %d COE clusters remain", self.project.id, len(clusters))
        return False

    def zero_quota(self):
        if self.dry_run:
            LOG.info("%s: Would zero magnum quota", self.project.id)
            return
        # Magnum only tracks a quota for the 'Cluster' resource.  Setting the
        # hard limit to 0 blocks new clusters.  A per-project quota record may
        # not exist yet, in which case create it.
        patch = {
            'project_id': self.project.id,
            'resource': 'Cluster',
            'hard_limit': 0,
        }
        try:
            self.m_client.quotas.create(**patch)
        except magnum_exc.Conflict:
            self.m_client.quotas.update(self.project.id, 'Cluster', patch)
        LOG.debug("%s: Zero magnum quota", self.project.id)

    def delete_quota(self):
        if self.dry_run:
            LOG.info("%s: Would delete magnum quota", self.project.id)
            return
        # Magnum only tracks a quota for the 'Cluster' resource, and a
        # per-project record may not exist.
        try:
            self.m_client.quotas.delete(self.project.id, 'Cluster')
        except magnum_exc.NotFound:
            pass
        LOG.debug("%s: Delete magnum quota", self.project.id)

    def delete_resources(self, force=False):
        if not force:
            return

        for cluster in self._project_clusters():
            if self.dry_run:
                LOG.info(
                    "%s: Would delete COE cluster %s",
                    self.project.id,
                    cluster.uuid,
                )
                continue
            if cluster.status == 'DELETE_IN_PROGRESS':
                # Magnum already has the delete. Asking again and waiting
                # again only holds up the archivers that run after this
                # one, and they may be what the cluster is waiting on.
                LOG.info(
                    "%s: COE cluster %s is already deleting, not waiting",
                    self.project.id,
                    cluster.uuid,
                )
                continue
            LOG.info(
                "%s: Deleting COE cluster %s",
                self.project.id,
                cluster.uuid,
            )
            # A paused CAPI Cluster is never reconciled, including its
            # deletion/finalizer handling, so unpause it first or the
            # magnum delete below can leave it stuck.
            self._set_cluster_paused(cluster, False)
            try:
                self.remove_resource(
                    self.m_client.clusters.delete,
                    self.m_client.clusters.get,
                    cluster.uuid,
                    magnum_exc.NotFound,
                )
            except exceptions.TimeoutError:
                # Don't abort the project's delete. A cluster can be stuck
                # on a load balancer it left on its network, which the
                # octavia archiver removes later in this same run.
                # is_delete_successful keeps the project in 'deleting'
                # until the cluster is gone.
                LOG.warning(
                    "%s: COE cluster %s is still deleting, moving on",
                    self.project.id,
                    cluster.uuid,
                )


class ManilaArchiver(Archiver):
    def __init__(self, project, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)
        self.project = project
        self.m_client = auth.get_manila_client(ks_session)

    def is_delete_successful(self):
        shares = self.m_client.shares.list(
            detailed=False,
            search_opts={"all_tenants": "1", "project_id": self.project.id},
        )
        if not shares:
            return True
        LOG.debug("%s: %d manila shares remain", self.project.id, len(shares))
        return False

    def zero_quota(self):
        if not self.dry_run:
            LOG.info("%s: Zero manila quota", self.project.id)
            self.m_client.quotas.delete(self.project.id)
        else:
            LOG.info("%s: Would zero manila quota", self.project.id)

    def delete_quota(self):
        if not self.dry_run:
            LOG.info("%s: Delete manila quota", self.project.id)
            self.m_client.quotas.delete(self.project.id)
        else:
            LOG.info("%s: Would delete manila quota", self.project.id)

    def delete_resources(self, force=False):
        if not force:
            return

        shares = self.m_client.shares.list(
            detailed=True,
            search_opts={"all_tenants": "1", "project_id": self.project.id},
        )
        for share in shares:
            if self.dry_run:
                LOG.info(
                    "%s: Would delete share %s", self.project.id, share.id
                )
            else:
                LOG.info("%s: Deleting share %s", self.project.id, share.id)
                self.m_client.shares.delete(share)


class MuranoArchiver(Archiver):
    def __init__(self, project, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)
        self.project = project
        self.m_client = auth.get_murano_client(ks_session)

    def is_delete_successful(self):
        try:
            environments = self.m_client.environments.list(
                tenant_id=self.project.id
            )
        except Exception as e:
            # python-muranoclient raises a bare TypeError when murano returns
            # an error body that is neither JSON nor HTML (a bug in its
            # from_response()), which masks the real error.  Treat any failure
            # to query murano as "resources may remain" rather than crashing
            # the run.
            LOG.warning(
                "%s: Unable to list murano environments, assuming resources "
                "remain: %s",
                self.project.id,
                e,
            )
            return False
        if not environments:
            return True
        LOG.debug(
            "%s: %d murano environments remain",
            self.project.id,
            len(environments),
        )
        return False

    def delete_resources(self, force=False):
        if not force:
            return

        try:
            environments = self.m_client.environments.list(
                tenant_id=self.project.id
            )
        except Exception as e:
            # See is_delete_successful() for why this is caught broadly.
            # is_delete_successful() will report failure so the project is
            # retried rather than finalised.
            LOG.warning(
                "%s: Unable to list murano environments, skipping: %s",
                self.project.id,
                e,
            )
            return

        for environment in environments:
            if self.dry_run:
                LOG.info(
                    "%s: Would abandon (delete) environment %s",
                    self.project.id,
                    environment.id,
                )
            else:
                LOG.info(
                    "%s: Abandoning (delete) environment %s",
                    self.project.id,
                    environment.id,
                )
                self.m_client.environments.delete(environment.id, abandon=True)


class TroveArchiver(Archiver):
    def __init__(self, project, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)
        self.project = project
        self.t_client = auth.get_trove_client(ks_session)

    def is_delete_successful(self):
        dbs = self.t_client.mgmt_instances.list(project_id=self.project.id)
        if not dbs:
            return True
        LOG.debug("%s: %d trove instances remain", self.project.id, len(dbs))
        return False

    def zero_quota(self):
        body = {"ram": 0, "volumes": 0}
        if not self.dry_run:
            LOG.info("%s: Zero trove quota", self.project.id)
            self.t_client.quota.update(self.project.id, body)
        else:
            LOG.info("%s: Would zero trove quota", self.project.id)

    def stop_resources(self):
        dbs = self.t_client.mgmt_instances.list(project_id=self.project.id)
        for db in dbs:
            if self.dry_run:
                LOG.info(
                    "%s: Would stop trove instance %s", self.project.id, db.id
                )
            elif db.server:
                if db.server.get('status') != 'ACTIVE':
                    LOG.info(
                        "%s: Nova instance for trove db %s is not ACTIVE",
                        self.project.id,
                        db.id,
                    )
                else:
                    LOG.info(
                        "%s: Stopping trove instance %s",
                        self.project.id,
                        db.id,
                    )
                    self.t_client.mgmt_instances.stop(db.id)
            else:
                LOG.warning(
                    "%s: Nova instance not found for trove db %s",
                    self.project.id,
                    db.id,
                )

    def delete_resources(self, force=False):
        if not force:
            return

        dbs = self.t_client.mgmt_instances.list(project_id=self.project.id)

        for db in dbs:
            if self.dry_run:
                LOG.info(
                    "%s: Would delete trove instance %s",
                    self.project.id,
                    db.id,
                )
            else:
                LOG.info(
                    "%s: Deleting trove instance %s", self.project.id, db.id
                )
                self.t_client.instances.delete(db)


class WarreArchiver(Archiver):
    def __init__(self, project, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)
        self.project = project
        self.w_client = auth.get_warre_client(ks_session)

    def is_delete_successful(self):
        reservations = self.w_client.reservations.list(
            project_id=self.project.id
        )
        if not reservations:
            return True
        LOG.debug(
            "%s: %d warre reservations remain",
            self.project.id,
            len(reservations),
        )
        return False

    def _delete_limits(self):
        # Warre has no client-side quota; reservation quota is enforced by
        # Keystone unified limits, which require a system-scoped session.
        # Deleting the project's limits reverts it to the registered default
        # (the baseline for projects without a reservation allocation), the
        # same way provisioning removes reservation quota.
        system_session = auth.get_session(system_scope='all')
        k_client = auth.get_keystone_client(system_session)
        service = k_client.services.list(type='nectar-reservation').pop()
        limits = k_client.limits.list(
            service=service, project_id=self.project.id
        )
        for limit in limits:
            k_client.limits.delete(limit)

    def zero_quota(self):
        if self.dry_run:
            LOG.info("%s: Would zero warre quota", self.project.id)
            return
        self._delete_limits()
        LOG.debug("%s: Zero warre quota", self.project.id)

    def delete_quota(self):
        if self.dry_run:
            LOG.info("%s: Would delete warre quota", self.project.id)
            return
        self._delete_limits()
        LOG.debug("%s: Delete warre quota", self.project.id)

    def delete_resources(self, force=False):
        if not force:
            return

        reservations = self.w_client.reservations.list(
            project_id=self.project.id
        )
        for reservation in reservations:
            if self.dry_run:
                LOG.info(
                    "%s: Would delete reservation %s",
                    self.project.id,
                    reservation.id,
                )
            else:
                LOG.info(
                    "%s: Deleting reservation %s",
                    self.project.id,
                    reservation.id,
                )
                self.w_client.reservations.delete(reservation.id)


class HeatArchiver(Archiver):
    def __init__(self, project, ks_session=None, dry_run=False):
        super().__init__(ks_session, dry_run)
        self.project = project
        self.h_client = auth.get_heat_client(ks_session)

    def is_delete_successful(self):
        stacks = list(
            self.h_client.stacks.list(filters={'tenant': self.project.id})
        )
        if not stacks:
            return True
        LOG.debug("%s: %d heat stacks remain", self.project.id, len(stacks))
        return False

    def delete_resources(self, force=False):
        if not force:
            return

        stacks = self.h_client.stacks.list(filters={'tenant': self.project.id})

        for stack in stacks:
            if self.dry_run:
                LOG.info(
                    "%s: Would delete heat stack %s", self.project.id, stack.id
                )
            else:
                LOG.info(
                    "%s: Deleting heat stack %s", self.project.id, stack.id
                )
                self.remove_resource(
                    self.h_client.stacks.delete,
                    self.h_client.stacks.get,
                    stack.id,
                    heat_exc.HTTPNotFound,
                    state_property='stack_status',
                    status='DELETE_COMPLETE',
                )


class ResourceArchiver:
    def __init__(self, project, archivers, ks_session=None, dry_run=False):
        enabled = []
        # project scope archiver, could be multiple archivers
        # Ordering here can matter (eg. octavia goes before neutron)
        if 'murano' in archivers:
            enabled.append(MuranoArchiver(project, ks_session, dry_run))
        if 'magnum' in archivers:
            enabled.append(MagnumArchiver(project, ks_session, dry_run))
        if 'trove' in archivers:
            enabled.append(TroveArchiver(project, ks_session, dry_run))
        if 'heat' in archivers:
            enabled.append(HeatArchiver(project, ks_session, dry_run))
        if 'nova' in archivers:
            enabled.append(NovaArchiver(project, ks_session, dry_run))
        if 'zoneinstance' in archivers:
            enabled.append(ZoneInstanceArchiver(project, ks_session, dry_run))
        if 'cinder' in archivers:
            enabled.append(CinderArchiver(project, ks_session, dry_run))
        if 'octavia' in archivers:
            enabled.append(OctaviaArchiver(project, ks_session, dry_run))
        if 'neutron_basic' in archivers:
            enabled.append(NeutronBasicArchiver(project, ks_session, dry_run))
        if 'neutron' in archivers:
            enabled.append(NeutronArchiver(project, ks_session, dry_run))
        if 'projectimages' in archivers:
            enabled.append(ProjectImagesArchiver(project, ks_session, dry_run))
        if 'swift' in archivers:
            enabled.append(SwiftArchiver(project, ks_session, dry_run))
        if 'designate' in archivers:
            enabled.append(DesignateArchiver(project, ks_session, dry_run))
        if 'manila' in archivers:
            enabled.append(ManilaArchiver(project, ks_session, dry_run))
        if 'warre' in archivers:
            enabled.append(WarreArchiver(project, ks_session, dry_run))
        self.archivers = enabled

    def is_archive_successful(self):
        success = True
        for archiver in self.archivers:
            if not archiver.is_archive_successful():
                success = False
        return success

    def is_delete_successful(self):
        success = True
        for archiver in self.archivers:
            if not archiver.is_delete_successful():
                success = False
        return success

    def zero_quota(self):
        for archiver in self.archivers:
            try:
                archiver.zero_quota()
            except NotImplementedError:
                continue

    def reset_quota(self):
        for archiver in self.archivers:
            try:
                archiver.reset_quota()
            except NotImplementedError:
                continue

    def delete_quota(self):
        for archiver in self.archivers:
            try:
                archiver.delete_quota()
            except NotImplementedError:
                continue

    def start_resources(self):
        for archiver in self.archivers:
            try:
                archiver.start_resources()
            except NotImplementedError:
                continue

    def stop_resources(self):
        for archiver in self.archivers:
            try:
                archiver.stop_resources()
            except NotImplementedError:
                continue

    def archive_resources(self):
        for archiver in self.archivers:
            try:
                archiver.archive_resources()
            except NotImplementedError:
                continue

    def delete_resources(self, force=False):
        for archiver in self.archivers:
            try:
                archiver.delete_resources(force=force)
            except NotImplementedError:
                continue
        # When force-deleting (the project is being deleted) also remove the
        # project's quota for any service whose client supports it.
        if force:
            self.delete_quota()

    def delete_archives(self):
        for archiver in self.archivers:
            try:
                archiver.delete_archives()
            except NotImplementedError:
                continue

    def enable_resources(self):
        for archiver in self.archivers:
            try:
                archiver.enable_resources()
            except NotImplementedError:
                continue

    def create_resources(self):
        for archiver in self.archivers:
            try:
                archiver.create_resources()
            except NotImplementedError:
                continue

    def restrict_resources(self):
        for archiver in self.archivers:
            try:
                archiver.restrict_resources()
            except NotImplementedError:
                continue
