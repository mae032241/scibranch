"""Cross-process ledger locks survive private-file mode enforcement."""
import os
from pathlib import Path
import select
import subprocess
import sys

import pytest

from scidiscovery.research_loop import submission_ledger

pytestmark = pytest.mark.process_e2e


_CHILD = r'''
import sys
from pathlib import Path
from scidiscovery.research_loop import submission_ledger as ledger
path = Path(sys.argv[1])
role = sys.argv[2]
book = ledger.SubmissionLedger(path)
if role == 'writer':
    with ledger._write_transaction(path) as connection:
        connection.execute("UPDATE submissions SET source_path='committed' WHERE submission_ref='S001'")
        print('ready', flush=True)
        sys.stdin.readline()
    print('committed', flush=True)
elif role == 'reader':
    print(book.get(1, 'S001', read_only=True)['source_path'], flush=True)
else:
    print('started', flush=True)
    book.reserve(1, 'S002', attempt=0, command='run', request_bytes=b'{}', config_sha256='a' * 64)
    print('committed', flush=True)
'''


@pytest.mark.parametrize('observer', ['reader', 'second_writer'])
def test_live_transaction_keeps_sqlite_locks_and_sidecars(tmp_path, observer):
    path = tmp_path / 'host-runtime/submission-ledger.sqlite'
    book = submission_ledger.SubmissionLedger(path)
    book.reserve(1, 'S001', attempt=0, command='run', request_bytes=b'{}', config_sha256='a' * 64)
    environment = dict(os.environ)
    environment['PYTHONPATH'] = str(Path(submission_ledger.__file__).parents[2]) + os.pathsep + environment.get('PYTHONPATH', '')
    processes = []
    try:
        writer = subprocess.Popen([sys.executable, '-c', _CHILD, str(path), 'writer'],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment)
        processes.append(writer)
        assert select.select([writer.stdout], [], [], 5)[0], 'Writer did not begin its transaction'
        assert writer.stdout.readline().strip() == 'ready'
        sidecars = [path.with_name(path.name + suffix) for suffix in ('-wal', '-shm')]
        identities = [(item.stat().st_dev, item.stat().st_ino) for item in sidecars]
        other = subprocess.Popen([sys.executable, '-c', _CHILD, str(path), observer],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=environment)
        processes.append(other)
        if observer == 'reader':
            output, errors = other.communicate(timeout=5)
            assert other.returncode == 0, errors
            assert output.strip() == 'None'
        else:
            assert select.select([other.stdout], [], [], 5)[0], 'Second writer did not start'
            assert other.stdout.readline().strip() == 'started'
            assert not select.select([other.stdout], [], [], 0.25)[0], 'Second writer bypassed the first transaction'
        assert [(item.stat().st_dev, item.stat().st_ino) for item in sidecars] == identities
        writer.stdin.write('release\n')
        writer.stdin.flush()
        output, errors = writer.communicate(timeout=5)
        assert writer.returncode == 0, errors
        assert output.strip() == 'committed'
        if observer == 'second_writer':
            output, errors = other.communicate(timeout=5)
            assert other.returncode == 0, errors
            assert output.strip() == 'committed'
            assert book.get(1, 'S002') is not None
        assert book.get(1, 'S001')['source_path'] == 'committed'
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=5)
