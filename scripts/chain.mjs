import { mkdir, readFile, appendFile } from 'node:fs/promises';
import { resolve, join } from 'node:path';
import { pathToFileURL } from 'node:url';
import { git, credentials, identity } from './git.mjs';

export function nextBranch(ref, count = 10) {
  if (ref === 'refs/heads/main') return 1;
  const match = /^refs\/heads\/part-(\d{4})$/.exec(ref);
  if (!match) throw new Error(`Unexpected source ref: ${ref}`);
  const n = Number(match[1]);
  if (n < 1 || n > count) throw new Error('Source branch out of range');
  return n === count ? null : n + 1;
}
export async function prepare({ directory, remote, repository, branch, env = process.env }) {
  // Fetch only main and this partition. Never fetch the preceding partition's pages.
  await mkdir(directory, { recursive: true });
  await git(directory, ['init'], { env });
  await git(directory, ['remote', 'add', 'origin', remote], { env });
  await identity(directory, env);
  const target = `part-${String(branch).padStart(4, '0')}`;
  const refs = await git(directory, ['ls-remote', '--heads', 'origin', `refs/heads/${target}`], { env, capture: true });
  const fetch = ['fetch', '--no-tags', '--filter=blob:none', 'origin', '+refs/heads/main:refs/remotes/origin/main'];
  if (refs) fetch.push(`+refs/heads/${target}:refs/remotes/origin/${target}`);
  await git(directory, fetch, { env });
  if (refs) {
    await git(directory, ['checkout', '-b', target, `origin/${target}`], { env });
    await git(directory, ['merge', '--no-edit', 'origin/main'], { env });
  } else {
    await git(directory, ['checkout', '-b', target, 'origin/main'], { env });
  }
  const config = JSON.parse(await readFile(join(directory, 'config.json'), 'utf8'));
  if (repository < 1 || repository > config.repositories || branch < 1 || branch > config.branches)
    throw new Error('Partition outside configured range');
  const mainCommit = await git(directory, ['rev-parse', 'origin/main'], { env, capture: true });
  return { target, mainCommit };
}
export async function publish({ directory, target, env = process.env }) {
  await git(directory, ['add', 'pages', 'README.md'], { env });
  await git(directory, ['commit', '-m', `Update reports for ${target}`], { env });
  // This is the only push: its event runs the next partition.
  await git(directory, ['push', 'origin', `HEAD:refs/heads/${target}`], { env });
}
async function main() {
  const [command] = process.argv.slice(2);
  const env = credentials(process.env.REPORT_TOKEN);
  const directory = join(process.env.RUNNER_TEMP, 'report-data');
  if (command === 'publish') {
    await publish({ directory, target: process.env.REPORT_TARGET, env });
    return;
  }
  if (command !== 'prepare') throw new Error('Expected prepare or publish');
  const match = /^[^/]+\/skt-([1-9]\d*)$/.exec(process.env.GITHUB_REPOSITORY ?? '');
  if (!match) throw new Error('Expected a skt-N repository');
  const config = JSON.parse(await readFile('config.json', 'utf8'));
  const branch = nextBranch(process.env.GITHUB_REF, config.branches);
  if (branch === null) return;
  const repository = Number(match[1]);
  const result = await prepare({ directory, remote: `https://github.com/${process.env.GITHUB_REPOSITORY}.git`, repository, branch, env });
  if (process.env.GITHUB_SHA && process.env.GITHUB_REF !== 'refs/heads/main') {
    // Fetch the event commit only if its cycle is not already available locally.
    await git(directory,['fetch','--no-tags','--filter=blob:none','origin',process.env.GITHUB_SHA],{env});
    let eventCycle='',mainCycle='';
    try { eventCycle=await git(directory,['show',process.env.GITHUB_SHA+':.report-cycle.json'],{env,capture:true}); } catch {}
    try { mainCycle=await readFile(join(directory,'.report-cycle.json'),'utf8'); } catch {}
    if (eventCycle.trim()!==mainCycle.trim()) { console.log('Older cycle push; current cycle owns the next partition'); return; }
  }
  await appendFile(process.env.GITHUB_OUTPUT,
    `directory=${directory}\ntarget=${result.target}\nrepository=${repository}\nbranch=${branch}\nmain_commit=${result.mainCommit}\n`);
}
if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href)
  main().catch(error => { console.error(error.message); process.exitCode = 1; });
