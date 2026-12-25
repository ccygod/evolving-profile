// Runs the same on macOS, Linux and Windows: a `NAME=value command` line in package.json does not work in cmd.exe.
import { spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';
import { packageStandalone } from './package-standalone.mjs';

const next = createRequire(import.meta.url).resolve('next/dist/bin/next');
const built = spawnSync(process.execPath, [next, 'build'], { stdio: 'inherit', env: { ...process.env, NODE_ENV: 'production' } });
if (built.status !== 0) process.exit(built.status ?? 1);
await packageStandalone();
