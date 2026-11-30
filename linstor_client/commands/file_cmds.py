import base64
import os
import shlex
import sys
import tempfile
from subprocess import call

import linstor

import linstor_client
import argparse
from linstor_client.commands import Commands
from linstor_client.consts import ExitCode
from linstor_client.utils import LinstorClientError


def _editor_commands():
    """
    Editor resolution strategy copied from systemd: honor $EDITOR, if unset
    honor $VISUAL, if unset try editor, nano, vim and vi in that order.

    Returns a tuple of the environment variable that provided the editor (or
    None for the built-in fallbacks) and the list of command argument vectors
    to try in order.
    """
    for envvar in ('EDITOR', 'VISUAL'):
        editor = os.environ.get(envvar)
        if editor:
            return envvar, [shlex.split(editor)]
    return None, [[name] for name in ('editor', 'nano', 'vim', 'vi')]


def _run_editor(filename):
    envvar, commands = _editor_commands()
    for command in commands:
        try:
            call(command + [filename])
            return
        except OSError as e:
            if envvar:
                raise LinstorClientError(
                    "Could not run editor '{cmd}' from ${var}: {reason}".format(
                        cmd=command[0], var=envvar, reason=e.strerror),
                    ExitCode.UNKNOWN_ERROR)
            # built-in fallback not found, try the next one
            continue
    raise LinstorClientError(
        "No editor found. Set the EDITOR or VISUAL environment variable, "
        "or install one of: editor, nano, vim, vi.",
        ExitCode.UNKNOWN_ERROR)


class FileCommands(Commands):
    _command_name = Commands.FILE
    _command_aliases = ["f"]
    _command_description = "File subcommands"

    _file_headers = [
        linstor_client.TableHeader("Path"),
    ]

    def __init__(self):
        super(FileCommands, self).__init__()

    def setup_commands(self, parser):
        subcmds = [
            Commands.Subcommands.List,
            Commands.Subcommands.Show,
            Commands.Subcommands.Modify,
            Commands.Subcommands.Delete,
            Commands.Subcommands.Deploy,
            Commands.Subcommands.Undeploy,
        ]

        # Resource subcommands
        file_parser = parser.add_parser(
            self._command_name,
            aliases=self._command_aliases,
            formatter_class=argparse.RawTextHelpFormatter,
            description=self._command_description)
        file_subp = file_parser.add_subparsers(
            title="file commands",
            metavar="",
            description=Commands.Subcommands.generate_desc(subcmds)
        )

        p_file_list = file_subp.add_parser(
            Commands.Subcommands.List.LONG,
            aliases=[Commands.Subcommands.List.SHORT],
            description='Lists all files in the cluster.')
        p_file_list.add_argument('-p', '--pastable', action="store_true", help='Generate pastable output.')
        Commands.add_truncate_args(p_file_list)
        p_file_list.set_defaults(func=self.list)

        p_file_show = file_subp.add_parser(
            Commands.Subcommands.Show.LONG,
            aliases=[Commands.Subcommands.Show.SHORT],
            description='Show a single file, including its content.')
        p_file_show.add_argument(
            'file_name',
            type=str,
            help='Name of the file to show')
        p_file_show.set_defaults(func=self.show)

        p_file_modify = file_subp.add_parser(
            Commands.Subcommands.Modify.LONG,
            aliases=[Commands.Subcommands.Modify.SHORT],
            description='Modify the contents of a file.')
        p_file_modify.add_argument(
            'file_name',
            type=str,
            help='Name of the file to modify')
        p_file_modify.set_defaults(func=self.modify)

        p_file_delete = file_subp.add_parser(
            Commands.Subcommands.Delete.LONG,
            aliases=[Commands.Subcommands.Delete.SHORT],
            description='Delete a file.')
        p_file_delete.add_argument(
            'file_name',
            type=str,
            help='Name of the file to delete')
        p_file_delete.set_defaults(func=self.delete)

        p_file_deploy = file_subp.add_parser(
            Commands.Subcommands.Deploy.LONG,
            aliases=[Commands.Subcommands.Deploy.SHORT],
            description='Deploy a file with a resource definition.')
        p_file_deploy.add_argument(
            'file_name',
            type=str,
            help='Name of the file to deploy')
        p_file_deploy.add_argument(
            'resource_name',
            type=str,
            help='Name of the resource definition to deploy the file with')
        p_file_deploy.set_defaults(func=self.deploy)

        p_file_undeploy = file_subp.add_parser(
            Commands.Subcommands.Undeploy.LONG,
            aliases=[Commands.Subcommands.Undeploy.SHORT],
            description='Undeploy a file from a resource definition.')
        p_file_undeploy.add_argument(
            'file_name',
            type=str,
            help='Name of the file to undeploy')
        p_file_undeploy.add_argument(
            'resource_name',
            type=str,
            help='Name of the resource definition to undeploy the file from')
        p_file_undeploy.set_defaults(func=self.undeploy)

        self.check_subcommands(file_subp, subcmds)

    def list(self, args):
        lstmsg = self._linstor.file_list()
        return self.output_list(args, lstmsg, self.show_table)

    def show(self, args):
        showmsg = self._linstor.file_show(args.file_name)
        print(base64.b64decode(showmsg.files.content).decode(), end="")

    def modify(self, args):
        if sys.stdin.isatty():
            try:
                showmsg = self._linstor.file_show(args.file_name)
                initial_content = base64.b64decode(showmsg.files.content).decode()
            except linstor.LinstorApiCallError:
                # file does not exist yet
                initial_content = ""

            tf = tempfile.NamedTemporaryFile(suffix=".tmp", delete=False)
            try:
                tf.write(initial_content.encode())
                tf.close()
                _run_editor(tf.name)
                # Re-open the file by name after the editor exited. Many editors
                # save by renaming the original to a backup and writing a new
                # file under the original name, so the original file handle would
                # point to the stale backup and miss the changes.
                with open(tf.name, "rb") as edited:
                    input_str = edited.read()
            finally:
                os.unlink(tf.name)
        else:
            input_str = sys.stdin.read().encode()
        replies = self._linstor.file_modify(args.file_name, input_str)
        return self.handle_replies(args, replies)

    def delete(self, args):
        replies = self._linstor.file_delete(args.file_name)
        return self.handle_replies(args, replies)

    def deploy(self, args):
        replies = self._linstor.file_deploy(args.file_name, args.resource_name)
        return self.handle_replies(args, replies)

    def undeploy(self, args):
        replies = self._linstor.file_undeploy(args.file_name, args.resource_name)
        return self.handle_replies(args, replies)

    def show_table(self, args, lstmsg):
        tbl = linstor_client.Table(utf8=not args.no_utf8, colors=not args.no_color,
                                   pastable=args.pastable, truncate=args.truncate)
        for hdr in FileCommands._file_headers:
            tbl.add_header(hdr)

        for file in lstmsg.files:
            tbl.add_row([file.path])

        tbl.show()
