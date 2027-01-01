"""Checked command execution and bundle transfer for local/SSH SWUpdate."""
import hashlib
import os
import shlex
import subprocess
import time
from datetime import datetime, timezone

import click
from rich.progress import Progress

from sima_cli.update.remote import init_ssh_session


OUTPUT_MARKER = '--- sima-cli output ---'


class Target:
    def __init__(self, ip=None, passwd='edgeai', *, strict=False):
        self.ip = ip
        self.passwd = passwd
        self.ssh = init_ssh_session(ip, password=passwd, strict=strict) if ip else None
        if self.ssh:
            self.ssh.get_transport().set_keepalive(15)

    def close(self):
        if self.ssh:
            self.ssh.close()

    def sync_clock(self, dryrun=False):
        """Use the invoking host's clock for remote updates with over five minutes of drift."""
        if not self.ip:
            return

        def drift():
            started = time.time()
            try:
                remote = int(self.run('date -u +%s').strip())
            except ValueError as exc:
                raise click.ClickException('Cannot read the DevKit clock; update stopped.') from exc
            host = (started + time.time()) / 2
            return remote, host, abs(remote - host)

        remote, host, difference = drift()
        if difference <= 300:
            return
        def utc(epoch):
            return datetime.fromtimestamp(epoch, timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')

        click.echo(f'DevKit clock: {utc(remote)}; host clock: {utc(host)} '
                   f'(drift {difference:.0f} seconds).')
        if dryrun:
            click.echo('Dry run: would synchronize the DevKit clock to host time.')
            return
        click.echo('Synchronizing the DevKit clock to host time...')
        self.run(f'date -u -s @{int(time.time())} >/dev/null')
        _, _, difference = drift()
        if difference > 5:
            raise click.ClickException(
                f'DevKit clock synchronization failed (drift {difference:.0f} seconds); update stopped.')
        click.echo('DevKit clock synchronized.')

    def run(self, script, stream=None, check=True):
        command = ['sudo', '-S', '-p', '', 'sh', '-c', script]
        process = None
        if self.ssh:
            stdin, stdout, stderr = self.ssh.exec_command(shlex.join(command))
            # Merge stderr at the channel to avoid deadlock from an unread pipe.
            stdout.channel.set_combine_stderr(True)
            stdin.write(self.passwd + '\n')
            stdin.flush()
            stdin.channel.shutdown_write()
        else:
            process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT)
            process.stdin.write((self.passwd + '\n').encode())
            process.stdin.close()
            stdout = process.stdout
        output = []
        line = bytearray()
        try:
            while True:
                data = stdout.read(1)
                if not data:
                    break
                if data in (b'\n', b'\r'):
                    text = line.decode('utf-8', errors='replace')
                    line.clear()
                    if stream:
                        stream(text)
                    else:
                        output.append(text)
                else:
                    line.extend(data)
            if line:
                text = line.decode('utf-8', errors='replace')
                stream(text) if stream else output.append(text)
            code = stdout.channel.recv_exit_status() if self.ssh else process.wait()
        except BaseException:
            if process:
                # Do not automatically kill or replay an installer after interruption.
                stdout.close()
            raise
        result = '\n'.join(output)
        if check and code != 0:
            raise click.ClickException(f'Target command failed (exit {code}). {result[-2000:]}')
        return result

    def capture(self, script):
        """Return only the script's stdout. run() mixes in stderr, such as warnings from sudo itself."""
        output = self.run(f"set -e\nvalue=$(\n{script}\n)\nprintf '%s\\n' '{OUTPUT_MARKER}' \"$value\"")
        _, found, value = output.partition(OUTPUT_MARKER + '\n')
        if not found:
            raise click.ClickException(f'Unexpected target output. {output[-2000:]}')
        return value

    def transfer(self, local, remote, move=False):
        digest = hashlib.sha256()
        with open(local, 'rb') as source:
            for block in iter(lambda: source.read(1024 * 1024), b''):
                digest.update(block)
        if self.ssh:
            # The private staging directory is owned by the authenticated user.
            with self.ssh.open_sftp() as sftp, Progress() as progress:
                task = progress.add_task('Transfer artifact', total=os.path.getsize(local))
                sftp.put(local, remote, callback=lambda done, total: progress.update(task, completed=done, total=total))
        else:
            self.run(('mv -- ' if move else 'cp -- ') + shlex.quote(local) + ' ' + shlex.quote(remote))
        actual = self.capture('sha256sum -- ' + shlex.quote(remote)).split()[0]
        if actual != digest.hexdigest():
            raise click.ClickException('Transferred artifact checksum does not match the downloaded bundle.')
