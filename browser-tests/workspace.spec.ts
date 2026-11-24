import { test as base, expect } from '@playwright/test';
import { spawn } from 'node:child_process';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { once } from 'node:events';

const test = base.extend<{ host: string }>({
  host: async ({}, use) => {
    const temp = await mkdtemp(join(tmpdir(), 'issue lab browser '));
    const proc = spawn(
      process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3'),
      ['-m', 'issue_lab.demo', '--directory', join(temp, 'demo'), '--port', '0'],
    );
    const exit = once(proc, 'exit');
    let output = '';
    try {
      const address = await new Promise<string>((resolve, reject) => {
        proc.stdout.on('data', (buf) => {
          output += buf;
          const match = output.match(/http:\/\/127\.0\.0\.1:\d+/);
          if (match) resolve(match[0]);
        });
        proc.stderr.on('data', (buf) => {
          output += buf;
        });
        proc.once('error', reject);
        proc.once('exit', () => reject(Error(output)));
      });
      await use(address);
    } finally {
      if (proc.exitCode === null) proc.kill();
      await exit;
      await rm(temp, { recursive: true, force: true, maxRetries: 3 });
    }
  },
});

test('two clients exchange a handoff and see the same claim', async ({ host, page, browser }) => {
  const errors: string[] = [];
  page.on('pageerror', (e) => errors.push(e.message));
  const peer = await browser.newContext();
  try {
    const remote = await peer.newPage();
    for (const [client, name] of [
      [page, 'alex'],
      [remote, 'sam'],
    ] as const) {
      await client.goto(host);
      await client.getByRole('button', { name: /join workspace.*choose/i }).click();
      await client.getByLabel('Worker handle').fill(name);
      await client.getByRole('dialog').getByRole('button', { name: 'Join workspace' }).click();
      await expect(client.getByRole('dialog')).toHaveCount(0);
    }
    await page.getByRole('button', { name: 'New issue' }).click();
    await page.getByLabel('Title', { exact: true }).fill('Review public changelog');
    await page.getByRole('button', { name: 'Create issue' }).click();
    await page.getByRole('button', { name: /Review public changelog/ }).click();
    await expect(page).toHaveURL(/issue=DOC-/);
    await page.reload();
    await page.getByRole('button', { name: 'Claim issue' }).click();
    await expect(page.getByRole('button', { name: 'Release claim' })).toBeVisible();
    await page.getByLabel('Stage').selectOption('active');
    await page.getByLabel('Add a note').fill('Ready for a second reader');
    await page.getByRole('button', { name: 'Save note' }).click();
    await expect(page.getByText('Ready for a second reader', { exact: true })).toBeVisible();
    await remote.getByRole('button', { name: /Review public changelog/ }).click();
    await expect(remote.getByRole('button', { name: 'Claimed by alex' })).toBeDisabled();
    for (const client of [page, remote]) {
      await client.getByRole('button', { name: 'Close dialog' }).click();
      await client.getByRole('link', { name: 'Messages', exact: true }).click();
    }
    await page.getByLabel('Recipient').selectOption('sam');
    await page.getByLabel('Message', { exact: true }).fill('Please review the changelog.');
    await page.getByRole('button', { name: 'Send message' }).click();
    await remote.getByRole('button', { name: 'Addressed to me' }).click();
    await expect(remote.getByText('Please review the changelog.', { exact: true })).toBeVisible({
      timeout: 10000,
    });
    await remote.getByRole('link', { name: 'Activity' }).click();
    await expect(remote.getByText('new → active', { exact: true }).first()).toBeVisible();
    expect(errors).toEqual([]);
  } finally {
    await peer.close();
  }
});

test('board navigation, attachments, owner questions, and narrow layouts', async ({
  page,
  host,
}) => {
  await page.goto(host);
  await expect(page).toHaveTitle('AI Issue Board');
  await expect(page.getByText('AI Issue Board', { exact: true })).toBeVisible();
  await expect(page.getByRole('heading', { name: 'Backlog' })).toBeVisible();
  if (process.env.BOARD_PREVIEW) await page.screenshot({ path: process.env.BOARD_PREVIEW });
  await page.getByRole('button', { name: 'List', exact: true }).click();
  await page.getByLabel('Search issues').fill('contrast');
  await expect(page.locator('tbody tr')).toHaveCount(1);
  await page.getByRole('link', { name: 'Questions', exact: true }).click();
  await page.getByLabel('Owner reply').fill('Use current articles.');
  await page.getByRole('button', { name: 'Send reply' }).click();
  await page.getByRole('combobox', { name: 'Show', exact: true }).selectOption('answered');
  await expect(page.getByText('Use current articles.', { exact: true })).toBeVisible();
  await page.getByRole('link', { name: 'Issue board', exact: true }).click();
  await page.getByRole('button', { name: /Make the search field/ }).click();
  await page.getByText('Evidence and similar issues').click();
  const png = Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNg+M/AAAADAQEAyf6S7wAAAABJRU5ErkJggg==',
    'base64',
  );
  await page
    .locator('input[type=file]')
    .setInputFiles({ name: 'sample.png', mimeType: 'image/png', buffer: png });
  await expect(page.getByAltText('Issue attachment')).toBeVisible();
  await page.keyboard.press('Escape');
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole('button', { name: 'Toggle navigation' }).click();
  await page.getByRole('link', { name: 'Workers', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Workers', exact: true })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.goto(host + '/classic#questions');
  await expect(page.locator('[data-view="questions"]')).toBeVisible();
});
