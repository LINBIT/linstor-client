import unittest
from types import SimpleNamespace

from linstor.responses import Volume
from linstor_client.commands import VolumeCommands

GIB = 1024 * 1024


def _volume(allocated_size_kib=None, definition_size_kib=None, provider_kind="LVM_THIN"):
    data = {"volume_number": 0}
    if allocated_size_kib is not None:
        data["allocated_size_kib"] = allocated_size_kib
    if definition_size_kib is not None:
        data["definition_size_kib"] = definition_size_kib
    if provider_kind is not None:
        data["provider_kind"] = provider_kind
    return Volume(data)


class TestAllocatedCell(unittest.TestCase):

    def test_thin_volume_shows_share_of_definition_size(self):
        self.assertEqual("12.34 GiB (62%)", VolumeCommands.allocated_cell(_volume(12939428, 20 * GIB)))
        self.assertEqual("512 MiB (50%)", VolumeCommands.allocated_cell(_volume(GIB // 2, GIB)))

    def test_all_thin_provider_kinds_show_the_share(self):
        for provider_kind in ("LVM_THIN", "ZFS_THIN", "FILE_THIN", "STORAGE_SPACES_THIN"):
            self.assertEqual(
                "512 MiB (50%)",
                VolumeCommands.allocated_cell(_volume(GIB // 2, GIB, provider_kind)),
                provider_kind
            )

    def test_small_allocation_is_not_shown_as_zero(self):
        self.assertEqual("4 MiB (<1%)", VolumeCommands.allocated_cell(_volume(4096, GIB)))

    def test_thin_volume_can_allocate_more_than_its_definition_size(self):
        # e.g. DRBD metadata on top of a completely written volume
        self.assertEqual("1.10 GiB (110%)", VolumeCommands.allocated_cell(_volume(GIB + GIB // 10, GIB)))

    def test_thick_volume_shows_only_its_size(self):
        for provider_kind in ("LVM", "ZFS", "FILE", "SPDK", "REMOTE_SPDK", "STORAGE_SPACES", "EBS_TARGET"):
            self.assertEqual(
                "1.00 GiB",
                VolumeCommands.allocated_cell(_volume(GIB + 4096, GIB, provider_kind)),
                provider_kind
            )

    def test_unknown_provider_kind_shows_only_the_size(self):
        self.assertEqual("512 MiB", VolumeCommands.allocated_cell(_volume(GIB // 2, GIB, provider_kind=None)))

    def test_controller_without_definition_size(self):
        self.assertEqual("1 GiB", VolumeCommands.allocated_cell(_volume(GIB)))

    def test_python_linstor_without_definition_size(self):
        vlm = SimpleNamespace(allocated_size=GIB, storage_pool_driver_name="LVM_THIN")
        self.assertEqual("1 GiB", VolumeCommands.allocated_cell(vlm))

    def test_no_allocated_size(self):
        # diskless volumes have no allocated size
        self.assertEqual("", VolumeCommands.allocated_cell(_volume(None, GIB, "DISKLESS")))
        self.assertEqual("", VolumeCommands.allocated_cell(_volume(0, GIB, "DISKLESS")))
        self.assertEqual("", VolumeCommands.allocated_cell(_volume(0, GIB)))

    def test_unknown_allocated_size_has_no_share(self):
        self.assertEqual("-1 KiB", VolumeCommands.allocated_cell(_volume(-1, GIB)))
