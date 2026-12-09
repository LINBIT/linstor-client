import argparse

import linstor_client
from linstor_client.commands import Commands
from linstor_client.consts import Color, ExitCode
from linstor.sharedconsts import FLAG_DELETE, FLAG_SUCCESSFUL, FLAG_FAILED_DEPLOYMENT, FLAG_FAILED_DISCONNECT
from linstor_client.utils import Output
from linstor import SizeCalc
from linstor_client.commands.backup_cmds import BackupCommands


_SHIPPING_NAMESPC = "BackupShipping"
_SHIPPING_TARGET_PREFIX = _SHIPPING_NAMESPC + "/Target/"
_SHIPPING_SOURCE_PREFIX = _SHIPPING_NAMESPC + "/Source/"
_SHIPPING_KEY_STATUS = "ShippingStatus"
_SHIPPING_KEY_SRC_REMOTE = "BackupSrcRemote"
# Statuses that should not be surfaced in the State column — the snapshot still
# falls through to the existing "Successful" path. "Uploading Metadata" is an
# internal intermediate state the server transitions through; we treat it as
# success-equivalent for display purposes.
_SHIPPING_HIDDEN_VALUES = frozenset(("Success", "Uploading Metadata"))
_SHIPPING_RED_VALUES = frozenset(("Aborted", "Failed"))
# Lower priority value = more attention-needing; unknown defaults to 0 (in-progress / yellow).
_SHIPPING_PRIORITY = {
    "Shipping": 0, "Prepare Shipping": 0, "Prepare Abort": 0, "Aborting": 0,
    "Aborted": 1, "Failed": 1,
}


def _extract_shipping(props):
    """Extract BackupShipping statuses from a snapDfn props dict.

    Returns (sources, target) where:
      sources is a list of (dest_remote_name, status) tuples (one per remote we
        are shipping to)
      target is (src_remote_name_or_None, status) or None (a single inbound
        restore from another cluster, with the source remote name when known)
    """
    sources = []
    target_status = None
    target_src_remote = None
    status_suffix = "/" + _SHIPPING_KEY_STATUS
    target_status_key = _SHIPPING_TARGET_PREFIX + _SHIPPING_KEY_STATUS
    target_src_remote_key = _SHIPPING_TARGET_PREFIX + _SHIPPING_KEY_SRC_REMOTE
    for key, value in props.items():
        if key.startswith(_SHIPPING_SOURCE_PREFIX) and key.endswith(status_suffix):
            remote = key[len(_SHIPPING_SOURCE_PREFIX):-len(status_suffix)]
            if remote and "/" not in remote:
                sources.append((remote, value))
        elif key == target_status_key:
            target_status = value
        elif key == target_src_remote_key:
            target_src_remote = value
    target = (target_src_remote, target_status) if target_status is not None else None
    return sources, target


def _shipping_color(status):
    if status in _SHIPPING_RED_VALUES:
        return Color.RED
    return Color.YELLOW


def _worst_shipping_status(statuses):
    return min(statuses, key=lambda s: _SHIPPING_PRIORITY.get(s, 0))


def _format_shipping_cell(sources, target):
    """Render non-Success shipping entries as a multi-line cell.

    Returns (text, color) or None if there is nothing non-Success to show.
    Each in-progress / failed / aborted shipment becomes its own line; the
    cell color reflects the worst status across visible lines (in-progress
    wins over Aborted/Failed).
    """
    lines = []
    statuses = []
    for remote, status in sources:
        if status in _SHIPPING_HIDDEN_VALUES:
            continue
        lines.append("Ship({}): {}".format(remote, status))
        statuses.append(status)
    if target is not None:
        src_remote, status = target
        if status not in _SHIPPING_HIDDEN_VALUES:
            if src_remote:
                lines.append("Restore({}): {}".format(src_remote, status))
            else:
                lines.append("Restore: {}".format(status))
            statuses.append(status)
    if not lines:
        return None
    return "\n".join(lines), _shipping_color(_worst_shipping_status(statuses))


class SnapshotCommands(Commands):
    _command_name = Commands.SNAPSHOT
    _command_aliases = ["s"]
    _command_description = "Snapshot subcommands"

    class CreateMulti(object):
        LONG = "create-multiple"
        SHORT = "cm"

    class CbtSession(object):
        LONG = "cbt-session"
        SHORT = "cbt"

    class CbtStart(object):
        LONG = "start"

    class CbtExtents(object):
        LONG = "extents"

    class CbtFinish(object):
        LONG = "finish"

    def __init__(self):
        super(SnapshotCommands, self).__init__()

    def setup_commands(self, parser):
        subcmds = [
            Commands.Subcommands.Create,
            SnapshotCommands.CreateMulti,
            Commands.Subcommands.List,
            Commands.Subcommands.ListProperties,
            Commands.Subcommands.SetProperty,
            Commands.Subcommands.Delete,
            Commands.Subcommands.Rollback,
            Commands.Subcommands.Resource,
            Commands.Subcommands.VolumeDefinition,
            SnapshotCommands.CbtSession,
        ]

        # Snapshot subcommands
        snapshot_parser = parser.add_parser(
            self._command_name,
            aliases=self._command_aliases,
            formatter_class=argparse.RawTextHelpFormatter,
            description=self._command_description)
        snapshot_subp = snapshot_parser.add_subparsers(
            title="shapshot commands",
            metavar="",
            description=Commands.Subcommands.generate_desc(subcmds)
        )

        # new snapshot
        p_new_snapshot = snapshot_subp.add_parser(
            Commands.Subcommands.Create.LONG,
            aliases=[Commands.Subcommands.Create.SHORT],
            description='Creates a snapshot of a resource.')
        p_new_snapshot.add_argument(
            '--async',
            action='store_true',
            help='Deprecated, kept for compatibility'
        )
        p_new_snapshot.add_argument(
            '--cbt',
            action='store_true',
            help='Start a new changed block tracking interval with this snapshot. The snapshot property Cbt/Id '
                 'holds its bookmark id. Requires DRBD with changed block tracking support.'
        )
        p_new_snapshot.add_argument(
            'node_name',
            type=str,
            nargs='*',
            help='Names of the nodes where the snapshot should be created. '
                 'If none are given, the snapshot will be taken on all nodes '
                 'where the given resource is present.'
        ).completer = self.node_completer
        p_new_snapshot.add_argument(
            'resource_definition_name',
            type=str,
            help='Name of the resource definition').completer = self.resource_dfn_completer
        p_new_snapshot.add_argument(
            'snapshot_name',
            type=str,
            help='Name of the snapshot local to the resource definition')
        p_new_snapshot.set_defaults(func=self.create)

        # new multisnapshot
        p_new_multi_snapshot = snapshot_subp.add_parser(
            SnapshotCommands.CreateMulti.LONG,
            aliases=[SnapshotCommands.CreateMulti.SHORT],
            description='Creates snapshots of multiple resources.')
        p_new_multi_snapshot.add_argument(
            '--node_names', '-n',
            type=str,
            nargs='*',
            help='Names of the nodes where the snapshots should be created. '
                 'If none are given, the snapshot will be taken on all nodes '
                 'where the given resources are present.'
        ).completer = self.node_completer
        p_new_multi_snapshot.add_argument(
            '--resource_names', '-r',
            type=str,
            required=True,
            nargs='+',
            help='Name of the resource definitions').completer = self.resource_dfn_completer
        p_new_multi_snapshot.add_argument(
            '--cbt',
            action='store_true',
            help='Start a new changed block tracking interval with these snapshots. Each snapshot property Cbt/Id '
                 'holds its bookmark id. Requires DRBD with changed block tracking support.'
        )
        p_new_multi_snapshot.add_argument(
            'snapshot_name',
            type=str,
            help='Name of the snapshot local to the resource definition')
        p_new_multi_snapshot.set_defaults(func=self.create_multi)

        # delete snapshot
        p_delete_snapshot = snapshot_subp.add_parser(
            Commands.Subcommands.Delete.LONG,
            aliases=[Commands.Subcommands.Delete.SHORT],
            description='Deletes a snapshot.')
        p_delete_snapshot.add_argument(
            'resource_definition_name',
            type=str,
            help='Name of the resource definition').completer = self.resource_dfn_completer
        p_delete_snapshot.add_argument(
            'snapshot_name',
            type=str,
            help='Name of the snapshot local to the resource definition')
        p_delete_snapshot.add_argument(
            '-n', '--nodes',
            type=str,
            nargs='+',
            help='Only delete the snapshot from the given nodes. Default: Delete given snapshot from all nodes')
        p_delete_snapshot.add_argument(
            '--delete-empty-resource-definition',
            action='store_true',
            help='Also delete the resource definition if it has neither resources nor snapshots left '
                 'after deleting this snapshot')
        p_delete_snapshot.set_defaults(func=self.delete)

        # roll back to snapshot
        p_rollback_snapshot = snapshot_subp.add_parser(
            Commands.Subcommands.Rollback.LONG,
            aliases=[Commands.Subcommands.Rollback.SHORT],
            description='Rolls resource data back to snapshot state. '
                        'The resource must not be in use. '
                        'The snapshot will not be removed and can be used for subsequent rollbacks. '
                        'Only the most recent snapshot may be used; '
                        'to roll back to an earlier snapshot, the intermediate snapshots must first be deleted.')
        p_rollback_snapshot.add_argument(
            'resource_definition_name',
            type=str,
            help='Name of the resource definition').completer = self.resource_dfn_completer
        p_rollback_snapshot.add_argument(
            'snapshot_name',
            type=str,
            help='Name of the snapshot local to the resource definition')
        p_rollback_snapshot.add_argument(
            '--zfs-rollback-strategy',
            type=str,
            choices=['rollback', 'clone', 'dynamic'],
            help='Overrides the property to choose a rollback strategy for this command')
        p_rollback_snapshot.set_defaults(func=self.rollback)

        # list snapshot definitions
        p_lsnapshots = snapshot_subp.add_parser(
            Commands.Subcommands.List.LONG,
            aliases=[Commands.Subcommands.List.SHORT],
            description='Prints a list of all snapshots known to LINSTOR. '
                        'By default, the list is printed as a human readable table.')
        p_lsnapshots.add_argument('-p', '--pastable', action="store_true", help='Generate pastable output')
        Commands.add_truncate_args(p_lsnapshots)
        p_lsnapshots.add_argument(
            '-r', '--resources',
            nargs='+',
            type=str,
            help='Filter by list of resources').completer = self.resource_completer
        p_lsnapshots.add_argument(
            '-n', '--nodes',
            nargs='+',
            type=str,
            help='Filter by list of nodes').completer = self.node_completer
        p_lsnapshots.set_defaults(func=self.list)

        # show properties
        p_sp = snapshot_subp.add_parser(
            Commands.Subcommands.ListProperties.LONG,
            aliases=[Commands.Subcommands.ListProperties.SHORT],
            description="Prints all properties of the specified snapshot definition.")
        p_sp.add_argument('-p', '--pastable', action="store_true", help='Generate pastable output')
        Commands.add_truncate_args(p_sp)
        p_sp.add_argument(
            'resource_name',
            help="Resource definition for which to print the properties"
        ).completer = self.resource_dfn_completer
        p_sp.add_argument(
            'snapshot_name',
            help="Snapshot for which to print the properties"
        )
        p_sp.set_defaults(func=self.print_props)

        # set properties
        p_setprop = snapshot_subp.add_parser(
            Commands.Subcommands.SetProperty.LONG,
            aliases=[Commands.Subcommands.SetProperty.SHORT],
            formatter_class=argparse.RawTextHelpFormatter,
            description='Sets properties for the given snapshot definition.')
        p_setprop.add_argument('resource_name', type=str, help='Name of the snapshot definition')
        p_setprop.add_argument(
            'snapshot_name',
            help="Snapshot for which to set the properties"
        )
        Commands.add_parser_keyvalue(p_setprop, 'snapshot-definition')
        p_setprop.set_defaults(func=self.set_props)

        # volume definition commands
        volume_definition_subcmds = [
            Commands.Subcommands.Restore
        ]

        volume_definition_parser = snapshot_subp.add_parser(
            Commands.Subcommands.VolumeDefinition.LONG,
            formatter_class=argparse.RawTextHelpFormatter,
            aliases=[Commands.Subcommands.VolumeDefinition.SHORT],
            description="%s subcommands" % Commands.Subcommands.VolumeDefinition.LONG)

        volume_definition_subp = volume_definition_parser.add_subparsers(
            title="%s subcommands" % Commands.Subcommands.VolumeDefinition.LONG,
            metavar="",
            description=Commands.Subcommands.generate_desc(volume_definition_subcmds))

        # restore resource from snapshot
        p_restore_volume_definition = volume_definition_subp.add_parser(
            Commands.Subcommands.Restore.LONG,
            aliases=[Commands.Subcommands.Restore.SHORT],
            description='Creates a volume definition (or definitions) by restoring a snapshot of a specified source '
            'resource to a specified target resource. '
            'Only the basic structure of the volume definition is restored, that is, volume numbers and sizes. '
            'Additional aspects of the source volume definition, such as DRBD options or LINSTOR object properties, '
            'are not restored.')
        p_restore_volume_definition.add_argument(
            '--from-resource', '--fr',
            required=True,
            type=str,
            help='Name of the resource definition containing the snapshot').completer = self.resource_dfn_completer
        p_restore_volume_definition.add_argument(
            '--from-snapshot', '--fs',
            required=True,
            type=str,
            help='Name of the snapshot to restore from')
        p_restore_volume_definition.add_argument(
            '--to-resource', '--tr',
            required=True,
            type=str,
            help='Name of the resource definition in which to create the volume definitions'
        ).completer = self.resource_dfn_completer
        p_restore_volume_definition.set_defaults(func=self.restore_volume_definition)

        # resource commands
        resource_subcmds = [
            Commands.Subcommands.Restore
        ]

        resource_parser = snapshot_subp.add_parser(
            Commands.Subcommands.Resource.LONG,
            formatter_class=argparse.RawTextHelpFormatter,
            aliases=[Commands.Subcommands.Resource.SHORT],
            description="%s subcommands" % Commands.Subcommands.Resource.LONG)

        resource_subp = resource_parser.add_subparsers(
            title="%s subcommands" % Commands.Subcommands.Resource.LONG,
            metavar="",
            description=Commands.Subcommands.generate_desc(resource_subcmds))

        # restore resource from snapshot
        p_restore_snapshot = resource_subp.add_parser(
            Commands.Subcommands.Restore.LONG,
            aliases=[Commands.Subcommands.Restore.SHORT],
            description='Restores a snapshot on a node (or nodes). '
                        'Creates a new resource initialized with the data from a given snapshot. '
                        'The volume definitions of the target resource must match those from the snapshot.')
        p_restore_snapshot.add_argument(
            'node_name',
            type=str,
            nargs='*',
            help='Names of the nodes where the snapshot should be restored. '
                 'If none are given, resources will be created on all nodes where the snapshot is present.'
        ).completer = self.node_completer
        p_restore_snapshot.add_argument(
            '--from-resource', '--fr',
            required=True,
            type=str,
            help='Name of the resource definition containing the snapshot').completer = self.resource_dfn_completer
        p_restore_snapshot.add_argument(
            '--from-snapshot', '--fs',
            required=True,
            type=str,
            help='Name of the snapshot to restore from')
        p_restore_snapshot.add_argument(
            '--to-resource', '--tr',
            required=True,
            type=str,
            help='Name of the resource definition in which to create the resource from this snapshot'
        ).completer = self.resource_dfn_completer
        p_restore_snapshot.add_argument(
            "--storpool-rename",
            nargs='*',
            help="Rename storage pool names. Format: oldname=newname",
            action=BackupCommands._KeyValue)
        p_restore_snapshot.set_defaults(func=self.restore)

        self._setup_cbt_session_commands(snapshot_subp)

        self.check_subcommands(snapshot_subp, subcmds)

    def _setup_cbt_session_commands(self, snapshot_subp):
        cbt_subcmds = [
            SnapshotCommands.CbtStart,
            Commands.Subcommands.Show,
            SnapshotCommands.CbtExtents,
            SnapshotCommands.CbtFinish,
        ]
        p_cbt = snapshot_subp.add_parser(
            SnapshotCommands.CbtSession.LONG,
            aliases=[SnapshotCommands.CbtSession.SHORT],
            formatter_class=argparse.RawTextHelpFormatter,
            description="CBT sessions read a CBT snapshot (created with 'snapshot create --cbt') for a backup: "
                        "the snapshot restored into a temporary read-only resource on a node, and the extents "
                        "changed since the previous CBT snapshot.")
        cbt_subp = p_cbt.add_subparsers(
            title="%s subcommands" % SnapshotCommands.CbtSession.LONG,
            metavar="",
            description=Commands.Subcommands.generate_desc(cbt_subcmds)
        )

        def add_snapshot_args(parser):
            parser.add_argument(
                'resource_definition_name',
                type=str,
                help='Name of the resource definition').completer = self.resource_dfn_completer
            parser.add_argument('snapshot_name', type=str, help='Name of the CBT snapshot')

        def add_table_args(parser):
            parser.add_argument('-p', '--pastable', action="store_true", help='Generate pastable output')
            Commands.add_truncate_args(parser)

        p_start = cbt_subp.add_parser(
            SnapshotCommands.CbtStart.LONG,
            description='Starts a CBT session: restores the snapshot into a temporary resource that is readable '
                        '(read-only) on the given node. Without a node, LINSTOR picks a node holding the snapshot. '
                        'Finish the session after the backup.')
        add_snapshot_args(p_start)
        p_start.add_argument(
            'node_name',
            type=str,
            nargs='?',
            help="Node where the snapshot's data has to be readable. "
                 "Default: a node holding the snapshot, picked by LINSTOR").completer = self.node_completer
        add_table_args(p_start)
        p_start.set_defaults(func=self.cbt_session_start)

        p_show = cbt_subp.add_parser(
            Commands.Subcommands.Show.LONG,
            aliases=[Commands.Subcommands.Show.SHORT],
            description='Shows the CBT session of a snapshot. Expires is when the controller finishes the '
                        'session on its own if it stays idle until then (property Cbt/SessionIdleTimeout): no '
                        'extents request, none of its devices open. Showing the session does not postpone it.')
        add_snapshot_args(p_show)
        add_table_args(p_show)
        p_show.set_defaults(func=self.cbt_session_show)

        p_extents = cbt_subp.add_parser(
            SnapshotCommands.CbtExtents.LONG,
            description='Lists the extents of a CBT snapshot volume, they cover the volume without gaps: dirty ones '
                        'changed between the previous CBT snapshot (the base) and this one, zero ones were never '
                        'written. Without --all one page is listed; continue at its next offset.')
        add_snapshot_args(p_extents)
        p_extents.add_argument('--volume', type=int, default=0, help='Volume number (default: 0)')
        p_extents.add_argument(
            '--start-offset',
            type=int,
            default=0,
            help='Byte offset to start at (default: 0)')
        p_extents.add_argument(
            '--max-extents',
            type=int,
            help='Maximum number of extents per page (default: the controller\'s default)')
        p_extents.add_argument(
            '--all',
            action='store_true',
            help='Fetch all pages up to the end of the volume')
        p_extents.add_argument(
            '--mode',
            choices=['dirty', 'zero'],
            help='dirty: the dirty and zero flags, for incremental backups (default). zero: the zero flag only, also '
                 'without changed block tracking (e.g. the first CBT snapshot), for full backups')
        add_table_args(p_extents)
        p_extents.set_defaults(func=self.cbt_extents)

        p_finish = cbt_subp.add_parser(
            SnapshotCommands.CbtFinish.LONG,
            description='Finishes the CBT session of a snapshot: deletes its temporary resource.')
        add_snapshot_args(p_finish)
        p_finish.set_defaults(func=self.cbt_session_finish)

        self.check_subcommands(cbt_subp, cbt_subcmds)

    @classmethod
    def show_cbt_session(cls, args, session):
        tbl = linstor_client.Table(utf8=not args.no_utf8, colors=not args.no_color,
                                   pastable=args.pastable, truncate=args.truncate)
        tbl.add_column("TemporaryResource")
        tbl.add_column("Node")
        tbl.add_column("CbtId")
        tbl.add_column("Volume")
        tbl.add_column("Device")
        tbl.add_column("Size")
        tbl.add_column("Started")
        tbl.add_column("Expires")
        # an older python-linstor or linstor-server knows no session times
        started_at = getattr(session, "started_at", None)
        expires_at = getattr(session, "expires_at", None)
        for vlm in session.volumes:
            tbl.add_row([
                session.resource_name,
                session.node_name,
                session.cbt_id,
                str(vlm.volume_number),
                vlm.device_path,
                SizeCalc.approximate_size_string(vlm.volume_size // 1024),
                started_at.strftime("%Y-%m-%d %H:%M:%S") if started_at else "",
                expires_at.strftime("%Y-%m-%d %H:%M:%S") if expires_at else ""
            ])
        tbl.show()

    def cbt_session_start(self, args):
        replies = self._linstor.snapshot_cbt_session_start(
            args.resource_definition_name, args.snapshot_name, args.node_name)
        return self.output_list(args, replies, self.show_cbt_session)

    def cbt_session_show(self, args):
        replies = self._linstor.snapshot_cbt_session_show(args.resource_definition_name, args.snapshot_name)
        return self.output_list(args, replies, self.show_cbt_session)

    def cbt_session_finish(self, args):
        replies = self._linstor.snapshot_cbt_session_finish(args.resource_definition_name, args.snapshot_name)
        return self.handle_replies(args, replies)

    def cbt_extents(self, args):
        pages = []
        start_offset = args.start_offset
        while True:
            replies = self._linstor.snapshot_cbt_extents(
                args.resource_definition_name,
                args.snapshot_name,
                args.volume,
                start_offset,
                args.max_extents,
                args.mode
            )
            if args.curl or not replies or self.check_for_api_replies(replies):
                return self.output_list(args, replies, self.show_cbt_extents)
            page = replies[0]
            pages.append(page)
            if not args.all or page.next_offset is None:
                break
            start_offset = page.next_offset

        if args.machine_readable:
            # all pages as one: the last page's next offset tells where the listing ends
            merged = dict(pages[-1].data(args.output_version))
            merged["extents"] = [ext for page in pages for ext in page.data(args.output_version).get("extents", [])]
            # a list, as for all other single objects
            print(self._to_json([merged]))
        else:
            self.show_cbt_extents(args, pages)
        return ExitCode.OK

    @classmethod
    def show_cbt_extents(cls, args, pages):
        if not isinstance(pages, list):
            pages = [pages]
        tbl = linstor_client.Table(utf8=not args.no_utf8, colors=not args.no_color,
                                   pastable=args.pastable, truncate=args.truncate)
        tbl.add_column("Start", just_txt='>')
        tbl.add_column("Length", just_txt='>')
        tbl.add_column("Flags")
        extents = [extent for page in pages for extent in page.extents]
        for extent in extents:
            flags = [name for name, value in [("dirty", extent.dirty), ("zero", extent.zero)] if value]
            tbl.add_row([str(extent.start), str(extent.length), ", ".join(flags)])
        tbl.show()
        last = pages[-1]
        dirty = sum(extent.length for extent in extents if extent.dirty)
        zero = sum(extent.length for extent in extents if extent.zero)
        summary = "{c} extents; ".format(c=len(extents))
        if last.base_cbt_id is not None:
            summary += "{d} changed since CBT snapshot {b}; ".format(
                d=SizeCalc.approximate_size_string(dirty // 1024),
                b=last.base_cbt_id)
        print(summary + "{z} never written; volume size {v} bytes".format(
            z=SizeCalc.approximate_size_string(zero // 1024),
            v=last.volume_size))
        if last.next_offset is not None:
            print("More extents follow, next page: --start-offset {o}".format(o=last.next_offset))

    def create(self, args):
        async_flag = vars(args)["async"]
        replies = self._linstor.snapshot_create(
            args.node_name, args.resource_definition_name, args.snapshot_name, async_flag, cbt=args.cbt)
        return self.handle_replies(args, replies)

    def create_multi(self, args):
        replies = self._linstor.snapshot_create_multi(
            args.node_names, args.resource_names, args.snapshot_name, cbt=args.cbt)
        return self.handle_replies(args, replies)

    def restore_volume_definition(self, args):
        replies = self._linstor.snapshot_volume_definition_restore(
            args.from_resource, args.from_snapshot, args.to_resource)
        return self.handle_replies(args, replies)

    def restore(self, args):
        replies = self._linstor.snapshot_resource_restore(
            args.node_name, args.from_resource, args.from_snapshot, args.to_resource, args.storpool_rename)
        return self.handle_replies(args, replies)

    def delete(self, args):
        replies = self._linstor.snapshot_delete(
            args.resource_definition_name,
            args.snapshot_name,
            args.nodes,
            delete_empty_resource_definition=args.delete_empty_resource_definition)
        return self.handle_replies(args, replies)

    def rollback(self, args):
        replies = self._linstor.snapshot_rollback(
            args.resource_definition_name,
            args.snapshot_name,
            args.zfs_rollback_strategy)
        return self.handle_replies(args, replies)

    @classmethod
    def show(cls, args, lstmsg):
        tbl = linstor_client.Table(utf8=not args.no_utf8, colors=not args.no_color,
                                   pastable=args.pastable, truncate=args.truncate)
        tbl.add_column("ResourceName")
        tbl.add_column("SnapshotName")
        tbl.add_column("NodeNames")
        tbl.add_column("Volumes")
        tbl.add_column("CreatedOn")
        tbl.add_column("State", color=Output.color(Color.DARKGREEN, args.no_color))
        for snapshot_dfn in lstmsg.snapshots:
            if FLAG_DELETE in snapshot_dfn.flags:
                state_cell = tbl.color_cell("DELETING", Color.RED)
            elif FLAG_FAILED_DEPLOYMENT in snapshot_dfn.flags:
                state_cell = tbl.color_cell("Failed", Color.RED)
            elif FLAG_FAILED_DISCONNECT in snapshot_dfn.flags:
                state_cell = tbl.color_cell("Satellite disconnected", Color.RED)
            else:
                sources, target = _extract_shipping(snapshot_dfn.properties)
                shipping_cell = _format_shipping_cell(sources, target)
                if shipping_cell is not None:
                    text, color = shipping_cell
                    state_cell = tbl.color_cell(text, color)
                elif FLAG_SUCCESSFUL in snapshot_dfn.flags:
                    sub_state = ""
                    # take the first non empty and non "completed" state
                    for snapshot in snapshot_dfn.snapshots:
                        for snapshot_volume in snapshot.snapshot_volumes:
                            if snapshot_volume.state and snapshot_volume.state != "completed":
                                sub_state = snapshot_volume.state
                                break
                        if sub_state:
                            break

                    state_text = "Successful"
                    if sub_state:
                        state_text += " (" + sub_state + ")"
                    state_cell = tbl.color_cell(state_text, Color.DARKGREEN)
                else:
                    state_cell = tbl.color_cell("Incomplete", Color.DARKBLUE)

            snapshot_date = ""
            if snapshot_dfn.snapshots and snapshot_dfn.snapshots[0].create_datetime:
                snapshot_date = str(snapshot_dfn.snapshots[0].create_datetime)[:19]

            tbl.add_row([
                snapshot_dfn.resource_name,
                snapshot_dfn.name,
                ", ".join([node_name for node_name in snapshot_dfn.nodes]),
                ", ".join([
                    str(snapshot_vlm_dfn.number) + ": " + SizeCalc.approximate_size_string(snapshot_vlm_dfn.size)
                    for snapshot_vlm_dfn in snapshot_dfn.snapshot_volume_definitions]),
                snapshot_date,
                state_cell
            ])
        tbl.show()

    def list(self, args):
        lstmsg = self._linstor.snapshot_dfn_list(filter_by_nodes=args.nodes, filter_by_resources=args.resources)

        return self.output_list(args, lstmsg, self.show)

    @classmethod
    def _props_show(cls, args, snap_resp):
        """

        :param args:
        :param snap_resp: SnapshotResponse
        :return:
        """
        result = []
        for snap in snap_resp.snapshots:
            if snap.name == args.snapshot_name:
                result.append(snap.properties)
        return result

    def print_props(self, args):
        lstmsg = self._linstor.snapshot_dfn_list(
            filter_by_resources=[args.resource_name]
        )
        return self.output_props_list(args, lstmsg, self._props_show)

    def set_props(self, args):
        args = self._attach_aux_prop(args)
        mod_prop_dict = Commands.parse_key_value_pairs([(args.key, args.value)])
        replies = self._linstor.snapshot_dfn_modify(
            args.resource_name,
            args.snapshot_name,
            mod_prop_dict['pairs'],
            mod_prop_dict['delete'])
        return self.handle_replies(args, replies)
