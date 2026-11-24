// Select the available Python interpreter on Windows, macOS and Linux.
import { spawn, spawnSync } from 'node:child_process';
const candidates = process.env.PYTHON
  ? [[process.env.PYTHON]]
  : process.platform === 'win32'
    ? [['python'], ['py', '-3'], ['python3']]
    : [['python3'], ['python']];
const selected = candidates.find(
  ([exe, ...args]) =>
    spawnSync(exe, [...args, '-c', 'import sys;sys.exit(sys.version_info < (3, 10))'], {
      stdio: 'ignore',
    }).status === 0,
);
if (!selected) throw new Error('Install Python 3.10+ or set PYTHON to its executable.');
const [exe, ...prefix] = selected;
const child = spawn(exe, [...prefix, ...process.argv.slice(2)], { stdio: 'inherit' });
for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => child.kill(signal));
child.on('exit', (code) => {
  process.exitCode = code ?? 1;
});
