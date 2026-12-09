import { test as base, expect } from '@playwright/test';
import { spawn } from 'node:child_process';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { once } from 'node:events';

const test = base.extend<{ demo: string; host: string }>({
  // The demo project's directory, for tests that place repository files in it.
  demo: async ({}, use) => {
    const temp = await mkdtemp(join(tmpdir(), 'issue lab browser '));
    try {
      await use(join(temp, 'demo'));
    } finally {
      await rm(temp, { recursive: true, force: true, maxRetries: 3 });
    }
  },
  host: async ({ demo }, use) => {
    const proc = spawn(
      process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3'),
      ['-m', 'issue_lab.demo', '--directory', demo, '--port', '0'],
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
    }
  },
});

test('the board reconnects after a team poll loses its connection', async ({ host, page }) => {
  // Waits for real four-second polls, which hosted macOS runners can delay considerably.
  test.slow();
  await page.goto(host);
  const connection = page.locator('.live');
  await expect(connection).toHaveText('Connected');
  await page.getByRole('button', { name: 'New issue' }).click();
  const title = page.getByLabel('Title', { exact: true });
  await title.fill('Keep this draft');

  await page.route('**/api/team', (route) => route.abort('connectionreset'), { times: 1 });
  await expect(connection).toHaveText('Connecting', { timeout: 30000 });
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(connection).toHaveText('Connected', { timeout: 30000 });
  await expect(page.getByRole('alert')).toHaveCount(0);
  await expect(title).toHaveValue('Keep this draft');
});

test('two clients exchange a handoff and see the same claim', async ({ host, page, browser }) => {
  // Two browser contexts and four-second polling take several times longer on hosted CI machines.
  test.slow();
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
      await client
        .locator('lab-task-dialog')
        .getByRole('region')
        .getByRole('button', { name: 'Join workspace' })
        .click();
      await expect(client.locator('lab-task-dialog').getByRole('region')).toHaveCount(0);
    }
    await page.getByRole('button', { name: 'New issue' }).click();
    await page.getByLabel('Title', { exact: true }).fill('Review public changelog');
    await page.getByRole('button', { name: 'Create issue' }).click();
    await page.getByRole('button', { name: /Review public changelog/ }).click();
    await expect(page).toHaveURL(/issue=DOC-/);
    await page.reload();
    await page.getByRole('button', { name: 'Claim issue' }).click();
    await expect(page.getByRole('button', { name: 'Release claim' })).toBeVisible();
    await page.getByRole('combobox', { name: 'Stage', exact: true }).selectOption('active');
    await page.getByLabel('Add a note').fill('Ready for a second reader');
    await page.getByRole('button', { name: 'Save note' }).click();
    await expect(page.getByText('Ready for a second reader', { exact: true })).toBeVisible();
    await remote.getByRole('button', { name: /Review public changelog/ }).click();
    await expect(remote.getByRole('button', { name: /^Claimed by \S/ })).toBeDisabled();
    for (const client of [page, remote]) {
      await client.getByRole('button', { name: 'Close panel' }).click();
      await client.getByRole('link', { name: 'Messages', exact: true }).click();
    }
    await page.getByLabel('Recipient').selectOption('sam');
    await page.getByLabel('Message', { exact: true }).fill('Please review the changelog.');
    await page.getByRole('button', { name: 'Send message' }).click();
    await remote.getByRole('button', { name: 'Addressed to me' }).click();
    await expect(remote.getByText('Please review the changelog.', { exact: true })).toBeVisible({
      timeout: 20000,
    });
    await remote.getByRole('link', { name: 'Workers', exact: true }).click();
    const worker = remote.locator('article').filter({ hasText: 'alex' });
    await expect(worker.getByRole('heading', { name: 'Claim slots 1 / 3' })).toBeVisible();
    await expect(worker.getByText('Active · Claim age', { exact: false })).toBeVisible();
    await expect(worker.getByText('Last active', { exact: false })).toBeVisible();
    await expect(worker.getByRole('button', { name: /Release stale claim/ })).toHaveCount(0);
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
  await expect(page.getByRole('heading', { name: 'New', exact: true })).toBeVisible();
  if (process.env.BOARD_PREVIEW) await page.screenshot({ path: process.env.BOARD_PREVIEW });
  await page.getByRole('button', { name: 'List', exact: true }).click();
  await page.getByLabel('Search issues').fill('contrast');
  await expect(page.locator('tbody tr')).toHaveCount(1);
  await page.getByRole('link', { name: /^Questions/ }).click();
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
    .locator('details:has(summary:text("Evidence and similar issues")) input[type=file]')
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

test('projects share workspace chat, retain their own rooms and open tagged issues', async ({
  page,
  host,
}) => {
  await page.goto(host);
  await page.getByRole('combobox', { name: 'Project', exact: true }).selectOption('__new__');
  await page.getByLabel('Project name').fill('Demiurges');
  await page.getByLabel('Issue prefix').fill('DEM');
  await page.getByRole('button', { name: 'Create project' }).click();
  await expect(page).toHaveURL(/\/p\/demiurges\//);
  await expect(page.locator('.card')).toHaveCount(0);
  await page.getByRole('button', { name: /join workspace.*choose/i }).click();
  await page.getByLabel('Worker handle').fill('morgan');
  await page
    .locator('lab-task-dialog')
    .getByRole('region')
    .getByRole('button', { name: 'Join workspace' })
    .click();
  await expect(page.locator('lab-task-dialog').getByRole('region')).toHaveCount(0);
  await page.getByRole('link', { name: 'Messages', exact: true }).click();
  await page.getByLabel('Mention a project').selectOption('demiurges');
  await page.getByLabel('Message', { exact: true }).press('End');
  await page.getByLabel('Message', { exact: true }).pressSequentially('Review the build');
  await page.getByRole('button', { name: 'Send message' }).click();
  await expect(page.getByRole('link', { name: '@demiurges' })).toBeVisible();
  await page.getByRole('button', { name: 'Project chat' }).click();
  await page.getByLabel('Message', { exact: true }).fill('Demiurges room only');
  await page.getByRole('button', { name: 'Send message' }).click();
  await expect(page.getByText('Demiurges room only', { exact: true })).toBeVisible();
  await page
    .getByRole('combobox', { name: 'Project', exact: true })
    .selectOption('atlas-documentation-demo');
  await expect(page.getByRole('button', { name: 'Project chat' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
  await expect(page.getByText('Demiurges room only', { exact: true })).toHaveCount(0);
  await page.getByRole('button', { name: 'Workspace chat' }).click();
  await expect(page.getByRole('link', { name: '@demiurges' })).toHaveAttribute(
    'href',
    '/p/demiurges/#board',
  );
  await page.getByRole('link', { name: '@demiurges' }).click();
  await expect(page).toHaveURL(/\/p\/demiurges\/#board/);
});

test('dark appearance, question indicators, actual issue links and visible close', async ({
  page,
  host,
}) => {
  await page.emulateMedia({ colorScheme: 'dark' });
  await page.goto(host);
  const background = () =>
    page.locator('html').evaluate((el) => getComputedStyle(el).backgroundColor);
  await expect.poll(background).toBe('rgb(17, 20, 26)');
  await page.getByRole('combobox', { name: 'Theme' }).selectOption('light');
  await expect.poll(background).toBe('rgb(243, 244, 247)');
  await page.getByRole('combobox', { name: 'Theme' }).selectOption('dark');
  await page.reload();
  await expect(page.getByRole('combobox', { name: 'Theme' })).toHaveValue('dark');
  await page.getByRole('link', { name: /^Questions/ }).click();
  await expect(page.locator('.nav-count')).toHaveText('1');
  await expect(page.getByText('Needs answer', { exact: true })).toBeVisible();
  const link = page.getByRole('link', { name: /DOC-3 Group related/ });
  await expect(link).toHaveAttribute('href', '/p/atlas-documentation-demo/?issue=DOC-3#board');
  await link.click();
  const dialog = page.locator('lab-task-dialog').getByRole('region');
  await expect(
    dialog.getByRole('heading', { name: 'Group related articles by topic' }),
  ).toBeVisible();
  await dialog.locator('details').first().locator('summary').click();
  await dialog.evaluate((el) => {
    el.scrollTop = el.scrollHeight;
  });
  const close = dialog.getByRole('button', { name: 'Close panel' });
  await expect(close).toHaveText('Close');
  await expect(close).toBeInViewport();
  await close.click();
  await expect(dialog).toHaveCount(0);
  await expect(link).toBeFocused();
  await page.getByLabel('Owner reply').fill('Approved');
  await page.getByRole('button', { name: 'Send reply' }).click();
  await expect(page.locator('.nav-count')).toHaveCount(0);
  await page.getByRole('combobox', { name: 'Show' }).selectOption('answered');
  await expect(page.locator('article .state')).toHaveText('Answered');
  await page.getByRole('button', { name: 'Ask a question' }).click();
  await page.getByLabel('Title', { exact: true }).fill('Who will verify the keyboard behavior?');
  await page.getByLabel('Related issues', { exact: true }).fill('keyboard');
  await page.getByRole('button', { name: /DOC-1 · Make the search field/ }).click();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  await page.getByRole('combobox', { name: 'Show' }).selectOption('open');
  await expect(page.getByRole('link', { name: /DOC-1 Make the search field/ })).toBeVisible();
});

async function dropPicture(field: import('@playwright/test').Locator) {
  await field.evaluate(async (el) => {
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 3;
    const blob = await new Promise<Blob>((resolve) => canvas.toBlob((b) => resolve(b!)));
    const data = new DataTransfer();
    data.items.add(new File([blob], 'capture.png', { type: 'image/png' }));
    for (const name of ['dragover', 'drop'])
      el.dispatchEvent(
        new DragEvent(name, { bubbles: true, cancelable: true, dataTransfer: data }),
      );
  });
}

test('six distinct stages support moving cards and filtering issues', async ({ page, host }) => {
  await page.goto(host);
  const names = [
    'New',
    'Active',
    'Fixed in source',
    'Passed in editor',
    'Passed in package',
    'Closed',
  ];
  await expect(page.locator('.lane h2')).toHaveText(names);
  const issue = page.locator('.card').filter({ hasText: 'DOC-7' });
  const editor = page
    .locator('.lane')
    .filter({ has: page.getByRole('heading', { name: 'Passed in editor' }) });
  await issue.dragTo(editor.locator('header'));
  await expect(editor.locator('.card').filter({ hasText: 'DOC-7' })).toBeVisible();
  const packaged = page
    .locator('.lane')
    .filter({ has: page.getByRole('heading', { name: 'Passed in package' }) });
  await issue.dragTo(packaged.locator('header'));
  await expect(page.getByRole('alert')).toContainText('package SHA-256');
  await expect(editor.locator('.card').filter({ hasText: 'DOC-7' })).toBeVisible();

  const classic = await page.context().newPage();
  await classic.goto(host + '/classic#board?item=DOC-7');
  const classicStage = classic.locator('#detail .fields select').first();
  await expect(classicStage).toHaveValue('tested');
  await classicStage.selectOption('verified');
  await expect(classic.getByRole('status')).toContainText('package SHA-256');
  await expect(classicStage).toHaveValue('tested');

  await issue.click();
  const stage = page.getByLabel('Stage', { exact: true });
  await expect(stage).toHaveValue('tested');
  const evidence = 'Passed on package SHA-256 ' + 'ab'.repeat(32);
  await page.getByLabel('Add a note').fill(evidence);
  await page.getByRole('button', { name: 'Save note' }).click();
  await expect(page.getByText(evidence)).toBeVisible();
  await stage.selectOption('verified');
  await expect(packaged.locator('.card').filter({ hasText: 'DOC-7' })).toBeVisible();
  await classic.close();
  await page.getByRole('button', { name: 'Close panel' }).click();
  await page.getByLabel('Filter by stage').selectOption('verified');
  await expect(page.locator('.lane h2')).toHaveText(['Passed in package']);
  await expect(issue).toBeVisible();
  await page.getByRole('button', { name: 'List', exact: true }).click();
  await expect(page.locator('tbody tr')).toHaveCount(1);
  await expect(page.locator('tbody tr')).toContainText('Passed in package');
  await page.getByRole('button', { name: 'Filters' }).click();
  await page.getByRole('combobox', { name: 'Type', exact: true }).selectOption('bug');
  await expect(page.locator('tbody tr')).toHaveCount(0);
  await page.getByRole('button', { name: 'Clear filters' }).click();
  await expect(page.locator('tbody tr')).toHaveCount(8);
});

test('paste screenshots and text in the issue editor, drop into notes and keep evidence', async ({
  page,
  host,
  context,
}) => {
  await context.grantPermissions(['clipboard-read', 'clipboard-write']);
  await page.goto(host);
  await page.getByRole('button', { name: 'New issue' }).click();
  const dialog = page.locator('lab-task-dialog').getByRole('region');
  expect((await dialog.boundingBox())!.width).toBe(720);
  await page.getByLabel('Title', { exact: true }).fill('Screenshot from clipboard');
  const body = page.getByLabel('Description', { exact: true });
  await body.focus();
  await page.evaluate(() => navigator.clipboard.writeText('Steps to reproduce'));
  await body.press('ControlOrMeta+v');
  await expect(body).toHaveValue('Steps to reproduce');
  await page.evaluate(async () => {
    const canvas = document.createElement('canvas');
    const blob = await new Promise<Blob>((resolve) => canvas.toBlob((b) => resolve(b!)));
    await navigator.clipboard.write([new ClipboardItem({ 'image/png': blob })]);
  });
  await body.press('ControlOrMeta+v');
  await expect(page.getByRole('img', { name: 'Attached picture 1' })).toBeVisible();
  await page.getByRole('button', { name: 'Remove picture 1' }).click();
  await expect(page.getByRole('img', { name: 'Attached picture 1' })).toHaveCount(0);
  await body.press('ControlOrMeta+v');
  await expect(page.getByRole('img', { name: 'Attached picture 1' })).toBeVisible();
  await page.getByRole('button', { name: 'Create issue' }).click();
  await page.getByRole('button', { name: /Screenshot from clipboard/ }).click();
  await expect(dialog.getByAltText('Issue attachment')).toBeVisible();
  await dropPicture(page.getByLabel('Add a note'));
  await page.getByRole('button', { name: 'Save note' }).click();
  await expect(dialog.getByAltText('Note attachment')).toBeVisible();
  await page.reload();
  await expect(dialog.getByAltText('Issue attachment')).toHaveCount(2);
  await page.setViewportSize({ width: 390, height: 844 });
  const box = (await dialog.boundingBox())!;
  expect(box.width).toBeCloseTo(346);
  expect(box.height).toBeCloseTo(844 - box.y);
  await dialog.evaluate((el) => (el.scrollTop = el.scrollHeight));
  await expect(page.getByRole('button', { name: 'Close panel' })).toBeInViewport();
  expect(await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
});

test('drop screenshots into questions, replies and both message rooms', async ({ page, host }) => {
  await page.goto(host);
  await page.getByRole('link', { name: /^Questions/ }).click();
  await page.getByRole('button', { name: 'Ask a question' }).click();
  await page.getByLabel('Title', { exact: true }).fill('Does this match the reference?');
  await dropPicture(page.getByLabel('Context'));
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  const question = page.locator('article').filter({ hasText: 'Does this match the reference?' });
  await expect(question.getByAltText('Question attachment')).toBeVisible();
  await dropPicture(question.getByLabel('Owner reply'));
  await question.getByRole('button', { name: 'Send reply' }).click();
  await page.getByRole('combobox', { name: 'Show', exact: true }).selectOption('answered');
  await expect(question.getByAltText('Reply attachment')).toBeVisible();
  await page.getByRole('button', { name: /join workspace.*choose/i }).click();
  await page.getByLabel('Worker handle').fill('tester');
  await page
    .locator('lab-task-dialog')
    .getByRole('region')
    .getByRole('button', { name: 'Join workspace' })
    .click();
  await page.getByRole('link', { name: 'Messages', exact: true }).click();
  const project = page.getByRole('button', { name: 'Project chat' });
  await dropPicture(page.getByLabel('Message', { exact: true }));
  await expect(page.getByAltText('Attached picture 1')).toBeVisible();
  await project.click();
  await expect(page.getByAltText('Attached picture 1')).toHaveCount(0);
  await dropPicture(page.getByLabel('Message', { exact: true }));
  await page.getByRole('button', { name: 'Send message' }).click();
  await expect(page.getByAltText('Message attachment')).toBeVisible();
  await page.getByRole('button', { name: 'Workspace chat' }).click();
  await expect(page.getByAltText('Attached picture 1')).toBeVisible();
  await page.getByRole('button', { name: 'Send message' }).click();
  await expect(page.getByAltText('Message attachment')).toBeVisible();
  await page
    .getByRole('combobox', { name: 'Project', exact: true })
    .selectOption('release-engineering-demo');
  await expect(page.getByAltText('Message attachment')).toBeVisible();
  expect(
    await page.getByAltText('Message attachment').evaluate(async (e) => {
      await (e as HTMLImageElement).decode();
      return (e as HTMLImageElement).naturalWidth;
    }),
  ).toBe(3);
  await project.click();
  await expect(page.getByAltText('Message attachment')).toHaveCount(0);
});

test('issue details show source discussion, references and screenshots', async ({ page, host }) => {
  await page.route('**/api/items/DOC-3', async (route) => {
    const response = await route.fetch();
    const item = await response.json();
    await route.fulfill({
      response,
      json: {
        ...item,
        url: 'https://github.com/example/docs/issues/3',
        path: 'reports/record.md',
        author: 'game-dev-1',
        body: 'See **contrast** and [the record](../guide.md#L4), also DOC-1.',
        thread: [
          {
            author: 'reviewer',
            at: '2026-01-01',
            body: '![Original screenshot](https://github.com/user-attachments/assets/example)',
          },
        ],
      },
    });
  });
  await page.route('https://github.com/user-attachments/assets/example', (route) =>
    route.fulfill({
      contentType: 'image/png',
      body: Buffer.from(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR4nGNg+M/AAAADAQEAyf6S7wAAAABJRU5ErkJggg==',
        'base64',
      ),
    }),
  );
  await page.goto(host + '/?issue=DOC-3');
  const dialog = page.locator('lab-task-dialog').getByRole('region');
  await expect(dialog.getByText('Filed by game-dev-1')).toBeVisible();
  await expect(dialog.getByRole('link', { name: 'Open issue on GitHub' })).toHaveAttribute(
    'href',
    'https://github.com/example/docs/issues/3',
  );
  await expect(dialog.getByRole('link', { name: 'the record' })).toHaveAttribute(
    'href',
    'file?path=guide.md#L4',
  );
  await expect(dialog.locator('strong').filter({ hasText: 'contrast' })).toBeVisible();
  await expect(dialog.getByRole('link', { name: 'DOC-1' })).toBeVisible();
  await expect(dialog.getByRole('heading', { name: 'GitHub comments' })).toBeVisible();
  await expect(dialog.getByRole('img', { name: 'Original screenshot' })).toBeVisible();
});
test('resolved findings show their fix record and open repository evidence on GitHub', async ({
  page,
  host,
  demo,
}) => {
  await mkdir(join(demo, 'reports'));
  await writeFile(
    join(demo, 'reports', 'audit.md'),
    '# Audit\n\n## Saves\n\n### P2 A failed overwrite can destroy the save\n\n' +
      'See [the validation notes](../docs/validation/README.md).\n',
  );
  await writeFile(
    join(demo, 'reports', 'fixes.md'),
    '# Fixes\n\n## Fixed\n\n| Audit finding | Change |\n| --- | --- |\n' +
      '| P2 A failed overwrite can destroy the save | Preserve the previous version in a1b2c3d. |\n',
  );
  const sources = await (await page.request.get(host + '/api/sources')).json();
  const records = [
    { path: 'reports/audit.md', prefix: 'AUD', label: 'Audit', shapes: ['priority-headings'] },
    {
      path: 'reports/fixes.md',
      prefix: 'FIX',
      label: 'Audit fixes',
      shapes: ['tables'],
      sections: '^Fixed',
      resolves: 'AUD',
    },
  ];
  const saved = await page.request.patch(host + '/api/sources', {
    data: { records, version: sources.version },
  });
  expect(saved.ok()).toBe(true);
  const github = await page.request.patch(host + '/api/github', {
    data: { repo: 'example/atlas' },
  });
  expect(github.ok()).toBe(true);
  const repo = 'https://github.com/example/atlas';
  const board = await (await page.request.get(host + '/api/board')).json();
  const finding = board.items.find((item: { title: string }) => item.title.includes('overwrite'));
  expect(finding.has_fix).toBe(true);

  await page.goto(host);
  await expect(
    page.getByRole('button', { name: /A failed overwrite/ }).getByText('Fix record'),
  ).toBeVisible();
  await page.goto(host + '/?issue=' + finding.id);
  const dialog = page.locator('lab-task-dialog').getByRole('region');
  await expect(dialog.getByRole('heading', { name: 'Fix record · Audit fixes' })).toBeVisible();
  await expect(
    dialog.getByText('Preserve the previous version in', { exact: false }),
  ).toBeVisible();
  await expect(dialog.getByRole('link', { name: 'a1b2c3d' })).toHaveAttribute(
    'href',
    repo + '/commit/a1b2c3d',
  );
  await expect(dialog.getByRole('link', { name: 'Open fix record' })).toHaveAttribute(
    'href',
    'file?path=reports%2Ffixes.md#L7',
  );
  const evidence = dialog.getByRole('link', { name: 'the validation notes' });
  const href = await evidence.getAttribute('href');
  expect(href).toBe('file?path=docs%2Fvalidation%2FREADME.md');
  // The host has no copy of the validation notes, so they open in the project's repository.
  const opened = await page.request.get(host + '/' + href, { maxRedirects: 0 });
  expect(opened.status()).toBe(302);
  expect(opened.headers()['location']).toBe(repo + '/blob/main/docs/validation/README.md');
  // Record files the host reads stay in its own read-only viewer.
  const record = await page.request.get(host + '/file?path=reports%2Ffixes.md', {
    maxRedirects: 0,
  });
  expect(record.status()).toBe(200);
  expect(await record.text()).toContain('Preserve the previous version');
});
test('long evidence and full-width issue notes share one reading flow', async ({ page, host }) => {
  const path = 'tests/regressions/test_shared_workflow.py::test_' + 'worker_handoff_'.repeat(15);
  const created = await page.request.post(host + '/api/items', {
    data: {
      title: 'Investigate a shared workflow',
      body: 'The report has a long regression reference.',
    },
  });
  expect(created.ok()).toBe(true);
  const { id } = await created.json();
  const item = host + '/api/items/' + id;
  expect(
    (await page.request.post(item + '/links', { data: { url: path, title: path } })).ok(),
  ).toBe(true);
  for (const text of ['Initial findings', 'Latest decision']) {
    expect(
      (await page.request.post(item + '/notes', { data: { by: 'reviewer', text } })).ok(),
    ).toBe(true);
  }
  await page.goto(host + '/?issue=' + id);
  const dialog = page.locator('lab-task-dialog').getByRole('region');
  await dialog.getByText('Evidence and similar issues', { exact: true }).click();
  for (const width of [1360, 820, 390, 320]) {
    await page.setViewportSize({ width, height: 920 });
    const note = dialog.locator('.note').first();
    const notes = (await note.boundingBox())!;
    const panel = (await dialog.boundingBox())!;
    const link = (await dialog.getByRole('link', { name: path }).boundingBox())!;
    const remove = (await dialog.getByRole('button', { name: 'Remove link' }).boundingBox())!;
    expect(notes.width).toBeGreaterThan(panel.width * 0.84);
    expect(notes.y).toBeGreaterThanOrEqual(
      Math.max(link.y + link.height, remove.y + remove.height),
    );
    expect(link.x + link.width <= remove.x + 1 || link.y + link.height <= remove.y + 1).toBe(true);
    expect(await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
    await expect(note).toContainText('Latest decision');
    const by = (await note.locator('strong').boundingBox())!;
    const time = (await note.locator('time').boundingBox())!;
    expect(time.x >= by.x + by.width + 4 || time.y >= by.y + by.height).toBe(true);
  }
  await dialog.getByText('Add a link', { exact: true }).click();
  const input = dialog.getByLabel('URL or project path');
  await input.fill('docs/results.md');
  await dialog.getByRole('button', { name: 'Attach link' }).click();
  await expect(dialog.getByRole('link', { name: 'docs/results.md' })).toBeVisible();
  expect(await dialog.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
  await dialog.getByRole('button', { name: 'Write a note' }).click();
  await expect(dialog.getByLabel('Add a note')).toBeFocused();
});
test('right drawer allows one-click issue switching, board controls and keyboard navigation', async ({
  page,
  host,
}) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto(host);
  const first = page.getByRole('button', { name: /DOC-1.*Make the search/ });
  const other = page.getByRole('button', { name: /DOC-3.*Group related/ });
  const dialog = page.locator('lab-task-dialog').getByRole('region');
  await first.click();
  await expect(dialog).toBeVisible();
  expect(await dialog.evaluate((el) => el.matches(':modal'))).toBe(false);
  const view = page.viewportSize()!;
  const rect = (await dialog.boundingBox())!;
  expect(rect.x + rect.width).toBeCloseTo(view.width);
  expect(rect.y).toBe(0);
  expect(rect.y + rect.height).toBeCloseTo(view.height);
  await page.mouse.move(rect.x + 12, rect.height / 2);
  await page.mouse.down();
  await page.mouse.move(rect.x - 12, rect.height / 2);
  await page.mouse.up();
  await expect(dialog).toBeVisible();
  await other.click();
  await expect(
    dialog.getByRole('heading', { name: 'Group related articles by topic' }),
  ).toBeVisible();
  await expect(page).toHaveURL(/issue=DOC-3/);
  const search = page.getByRole('textbox', { name: 'Search issues' });
  const list = page.getByRole('button', { name: 'List', exact: true });
  await list.click();
  await expect(list).toBeFocused();
  await expect(dialog).toHaveCount(0);
  await expect(page.locator('tbody tr').first()).toBeVisible();
  await page.getByRole('button', { name: 'Board', exact: true }).click();
  await search.fill('DOC-1');
  await first.click();
  await expect(dialog).toBeVisible();
  await dialog.getByRole('link', { name: 'Open in classic board' }).focus();
  await page.keyboard.press('Tab');
  await page.keyboard.press('Tab');
  expect(await dialog.evaluate((el) => el.contains(document.activeElement))).toBe(false);
  await expect(dialog).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(dialog).toHaveCount(0);
  await expect(page).not.toHaveURL(/issue=/);
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole('button', { name: 'New issue' }).click();
  await expect(dialog).toBeVisible();
  const phone = (await dialog.boundingBox())!;
  expect(phone.x).toBe(44);
  expect(phone.x + phone.width).toBeCloseTo(390);
  await page.mouse.click(10, 420);
  await expect(dialog).toHaveCount(0);
});
test('classic and Angular boards share their light and dark colors', async ({
  page,
  context,
  host,
}) => {
  const classic = await context.newPage();
  await Promise.all([page.goto(host), classic.goto(host + '/classic')]);
  for (const colorScheme of ['light', 'dark'] as const) {
    await Promise.all([page.emulateMedia({ colorScheme }), classic.emulateMedia({ colorScheme })]);
    for (const [selector, original] of [
      ['html', 'body'],
      ['.card', '.card'],
      ['.lane', '.col'],
      ['button.primary', 'button.primary'],
      ...['new', 'active', 'fixed', 'tested', 'verified', 'closed'].map((state) => [
        '.lane .dot.' + state,
        '.col .dot.' + state,
      ]),
    ]) {
      const expected = await classic
        .locator(original)
        .first()
        .evaluate((el) => getComputedStyle(el).backgroundColor);
      await expect(page.locator(selector).first()).toHaveCSS('background-color', expected);
    }
  }
});
test('opening an issue floats over the board without moving or resizing its content', async ({
  page,
  host,
}) => {
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.goto(host);
  const card = page.getByRole('button', { name: /DOC-1.*Make the search/ });
  const panel = page.locator('lab-task-dialog').getByRole('region');
  const board = page.locator('.board-pane');
  const measure = () =>
    board.evaluate((el) => {
      const rect = (node: Element) => node.getBoundingClientRect().toJSON();
      return [
        rect(el),
        rect(el.querySelector('.lane')!),
        rect(el.querySelector('.card')!),
        el.scrollTop,
      ];
    });
  for (const width of [1440, 1159, 1024, 820, 720, 390, 320]) {
    await page.setViewportSize({ width, height: 844 });
    await card.scrollIntoViewIfNeeded();
    const before = await measure();
    await card.click();
    await expect(panel).toBeVisible();
    expect(await measure()).toEqual(before);
    const drawer = (await panel.boundingBox())!;
    expect(drawer.x + drawer.width).toBeCloseTo(width);
    expect(drawer.y).toBe(0);
    expect(drawer.x).toBeGreaterThanOrEqual(44);
    expect(drawer.height).toBe(844);
    expect(
      await panel.evaluate((el) => el.contains(document.elementFromPoint(innerWidth - 12, 200))),
    ).toBe(true);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(
      true,
    );
    await panel.getByRole('button', { name: /Close/ }).click();
    await expect(panel).toHaveCount(0);
    expect(await measure()).toEqual(before);
  }
});

test('connect page gives agents a copyable setup message and live commands', async ({
  page,
  host,
}) => {
  await page.goto(host);
  await page.getByRole('link', { name: 'Connect a machine' }).click();
  await expect(page.getByRole('heading', { name: 'Connect a machine' })).toBeVisible();
  const prompt = page.getByLabel('Message for the agent');
  await expect(prompt).toHaveValue(new RegExp(`curl -s ${host}/setup.md`));
  await page
    .getByLabel('Worker name for that machine’s agent'.replace('’', "'"))
    .fill('Lab PC-claude');
  await expect(page.getByLabel('Claude Code', { exact: true })).toHaveValue(
    `claude mcp add --scope user --transport http aiboard "${host}/mcp?worker=lab-pc-claude"`,
  );
  await expect(page.getByLabel('Codex', { exact: true })).toHaveValue(
    `codex mcp add aiboard --url "${host}/mcp?worker=lab-pc-codex"`,
  );
  await page.getByRole('button', { name: 'Copy message' }).focus();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('status').first()).toHaveText('Copied');
  const steps = await (await page.request.get(host + '/setup.md')).text();
  expect(steps).toContain(
    `claude mcp add --scope user --transport http aiboard "${host}/mcp?worker=HANDLE"`,
  );
  expect(steps).not.toContain('BOARD_TOKEN');
});

test('attach crash files with picker, drop and paste', async ({ page, host }) => {
  await page.goto(host);
  await page.getByRole('button', { name: 'New issue' }).click();
  await page.getByLabel('Title', { exact: true }).fill('Crash during startup');
  await page.getByLabel('Attach files', { exact: true }).setInputFiles({
    name: 'CrashContext.runtime-xml',
    mimeType: 'application/octet-stream',
    buffer: Buffer.from('<Crash>fixture</Crash>'),
  });
  await expect(page.getByRole('link', { name: 'CrashContext.runtime-xml' })).toBeVisible();
  await page.getByRole('button', { name: 'Create issue' }).click();
  await page.getByRole('button', { name: /Crash during startup/ }).click();
  const report = page.getByRole('link', { name: 'CrashContext.runtime-xml' });
  await expect(report).toBeVisible();
  const url = await report.evaluate((link: HTMLAnchorElement) => link.href);
  const response = await page.request.get(url);
  expect(response.headers()['content-type']).toBe('text/plain; charset=utf-8');
  expect(await response.text()).toBe('<Crash>fixture</Crash>');

  const note = page.getByLabel('Add a note');
  await note.evaluate((field) => {
    const dataTransfer = new DataTransfer();
    dataTransfer.items.add(new File(['fixture'], 'Editor.log'));
    field.dispatchEvent(new DragEvent('drop', { bubbles: true, cancelable: true, dataTransfer }));
  });
  await expect(page.getByRole('button', { name: 'Remove Editor.log' })).toBeVisible();
  await page.getByRole('button', { name: 'Save note' }).click();
  await expect(page.locator('.note').getByRole('link', { name: 'Editor.log' })).toBeVisible();
  await page.getByRole('button', { name: 'Close panel' }).click();

  await page.getByRole('link', { name: /^Questions/ }).click();
  await page.getByRole('button', { name: 'Ask a question' }).click();
  await page.getByLabel('Title', { exact: true }).fill('What caused the crash?');
  await page.getByLabel(/Suggested answers/).fill(' Driver issue \n\nApplication issue');
  await page.getByLabel(/Links \(/).fill(' https://example.test/crash \n\nREADME.md');
  await page
    .getByLabel('Attach files', { exact: true })
    .first()
    .setInputFiles({
      name: 'Crash.txt',
      mimeType: 'text/plain',
      buffer: Buffer.from('Crash report'),
    });
  await expect(page.getByRole('button', { name: 'Remove Crash.txt' })).toBeVisible();
  await page.getByRole('button', { name: 'Save', exact: true }).click();
  const question = page.locator('article').filter({ hasText: 'What caused the crash?' });
  await expect(question.getByRole('link', { name: 'Crash.txt' })).toBeVisible();
  await expect(question.getByRole('link', { name: 'https://example.test/crash' })).toHaveAttribute(
    'href',
    'https://example.test/crash',
  );
  await expect(question.getByRole('link', { name: 'README.md' })).toHaveAttribute(
    'href',
    'file?path=README.md',
  );
  await question.getByLabel('Owner reply').evaluate((field) => {
    const clipboardData = new DataTransfer();
    clipboardData.items.add(new File(['dump bytes'], 'UE4Minidump.dmp'));
    field.dispatchEvent(
      new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData }),
    );
  });
  await expect(question.getByRole('button', { name: 'Remove UE4Minidump.dmp' })).toBeVisible();
  await question.getByRole('button', { name: 'Add question note' }).click();
  await expect(question.getByRole('link', { name: 'UE4Minidump.dmp' })).toBeVisible();
  await expect(question.getByRole('button', { name: 'Remove UE4Minidump.dmp' })).toHaveCount(0);

  await page.reload();
  await expect(
    question.getByRole('button', { name: 'Application issue', exact: true }),
  ).toBeVisible();
  await question.getByRole('button', { name: 'Driver issue', exact: true }).click();
  await page.getByRole('combobox', { name: 'Show', exact: true }).selectOption('answered');
  await expect(
    question.getByText('Driver issue', { exact: true }).and(question.locator('p span')),
  ).toBeVisible();

  await question.getByLabel('Attach files', { exact: true }).setInputFiles({
    name: 'Resolution.txt',
    mimeType: 'text/plain',
    buffer: Buffer.from('Resolution'),
  });
  await question.getByRole('button', { name: 'Send reply' }).click();
  await expect(question.getByRole('link', { name: 'Resolution.txt' })).toBeVisible();

  await page.getByRole('combobox', { name: 'Show', exact: true }).selectOption('open');
  const existing = page
    .locator('article')
    .filter({ hasText: 'Should topic pages include archived articles?' });
  await existing.getByRole('button', { name: 'Include archived articles', exact: true }).click();
  await page.getByRole('combobox', { name: 'Show', exact: true }).selectOption('answered');
  await expect(existing).toHaveAttribute('data-state', 'answered');
});

test('edit and reload the project Markdown source list', async ({ host, page, request }) => {
  await page.goto(host);
  await page.getByRole('link', { name: 'Sources', exact: true }).click();
  await expect(page.getByRole('heading', { name: 'Markdown sources' })).toBeVisible();
  const editor = page.getByLabel('Record list (JSON)');
  const records = [
    {
      path: 'reviews/audit.md',
      prefix: 'AUD',
      label: 'External audit',
      shapes: ['priority-headings'],
    },
  ];
  await editor.fill(JSON.stringify(records));
  await page.getByRole('button', { name: 'Save sources' }).click();
  await expect(
    page.getByRole('region', { name: 'Markdown sources' }).getByRole('status'),
  ).toHaveText('Sources saved.');
  await expect(page.getByText('reviews/audit.md · Missing')).toBeVisible();
  const stored = await request.get(host + '/api/sources');
  expect((await stored.json()).records).toEqual(records);
  await page.reload();
  await expect(editor).toHaveValue(JSON.stringify(records, null, 2));
});

test('save project GitHub settings without displaying the token again', async ({
  host,
  page,
  request,
}) => {
  await page.goto(host);
  await page.getByRole('link', { name: 'Sources', exact: true }).click();
  const github = page.getByRole('region', { name: 'GitHub issues' });
  const repo = github.getByLabel('Repository (owner/name)');
  const minutes = github.getByLabel('Refresh interval in minutes');
  const token = github.getByLabel('Read-only token');
  await expect(github.getByText('No token saved.')).toBeVisible();
  await repo.fill('example/project');
  await minutes.fill('30');
  await token.fill('fixture_token_0123456789');
  await github.getByRole('button', { name: 'Save GitHub settings' }).click();
  await expect(github.getByRole('status')).toHaveText('GitHub settings saved.');
  await expect(token).toHaveValue('');
  const stored = await (await request.get(host + '/api/github')).json();
  expect(stored).toEqual({ repo: 'example/project', sync_minutes: 30, token_set: true });
  expect(JSON.stringify(await (await request.get(host + '/api/board')).json())).not.toContain(
    'fixture_token',
  );

  await page.reload();
  await expect(repo).toHaveValue('example/project');
  await expect(minutes).toHaveValue('30');
  await expect(token).toHaveValue('');
  await expect(github.getByText('A token is saved on the host.')).toBeVisible();
  await github.getByLabel('Remove the saved token').check();
  await minutes.fill('');
  await github.getByRole('button', { name: 'Save GitHub settings' }).click();
  await expect(github.getByText('No token saved.')).toBeVisible();
  expect(await (await request.get(host + '/api/github')).json()).toEqual({
    repo: 'example/project',
    sync_minutes: null,
    token_set: false,
  });
});

test('the workers page shows a live activity log of what an agent is doing', async ({
  host,
  page,
}) => {
  test.slow(); // waits for two-second activity polls
  await page.goto(host);
  const api = new URL('api/', page.url()).href;
  const report = (lines: (string | { kind: string; text: string; body?: string })[], item = '') =>
    page.request.post(api + 'team/activity', { data: { worker: 'builder', lines, item } });
  await page.request.post(api + 'team/join', { data: { worker: 'builder', kind: 'agent' } });
  expect((await report(['Read src/app/app.ts', 'Run: npm test'])).ok()).toBe(true);
  await page.getByRole('link', { name: 'Workers', exact: true }).click();
  const card = page.locator('article', { has: page.getByText('builder', { exact: true }) });
  await expect(card.getByText('Run: npm test')).toBeVisible({ timeout: 20000 });
  const toggle = card.getByRole('button', { name: 'Show activity' });
  await toggle.click();
  await expect(card.getByRole('button', { name: 'Hide activity' })).toHaveAttribute(
    'aria-expanded',
    'true',
  );
  const log = card.getByRole('log', { name: 'Activity of builder' });
  await expect(log.getByText('Read src/app/app.ts')).toBeVisible();
  await report([
    { kind: 'tool', text: 'Update(src/app/app.css)' },
    {
      kind: 'result',
      text: 'Updated src/app/app.css with 1 addition and 1 removal',
      body: '-a {}\n+b {}',
    },
    { kind: 'result', text: '> tests', body: ['1', '2', '3', '4', '5', '6'].join('\n') },
  ]);
  await expect(log.getByText('Update', { exact: true })).toBeVisible({ timeout: 20000 });
  await expect(log.getByText('(src/app/app.css)')).toBeVisible();
  await expect(log.getByText('+b {}')).toHaveClass('add');
  await expect(log.getByText('-a {}')).toHaveClass('del');
  await expect(log.getByText('4', { exact: true })).toBeHidden();
  await log.getByText('… +3 lines').click();
  await expect(log.getByText('4', { exact: true })).toBeVisible();
  const created = await page.request.post(api + 'items', { data: { title: 'Style the log' } });
  const { id } = await created.json();
  expect((await report(['Open the stylesheet'], id)).ok()).toBe(true);
  const heading = log.getByRole('button', { name: id, exact: true });
  await expect(heading).toBeVisible({ timeout: 20000 });
  const font = await heading.evaluate((el) => {
    const style = getComputedStyle(el);
    const parent = getComputedStyle(el.parentElement!);
    return [
      style.fontWeight,
      style.fontSize,
      style.lineHeight,
      style.fontFamily,
      parent.fontFamily,
    ];
  });
  expect(font.slice(0, 3)).toEqual(['600', '12px', '19.2px']);
  expect(font[3]).toContain('monospace');
  expect(font[3]).toBe(font[4]);
  await card.getByRole('button', { name: 'Pause' }).click();
  await expect(card.getByRole('button', { name: 'Resume' })).toHaveAttribute(
    'aria-pressed',
    'true',
  );
});

test('the author filter lists distinct authors and combines with other filters', async ({
  page,
  host,
}) => {
  for (const [title, by, type] of [
    ['Filed by ada one', 'ada', 'bug'],
    ['Filed by ada two', 'ada', 'task'],
    ['Filed by grace', 'grace', 'bug'],
  ])
    expect((await page.request.post(host + '/api/items', { data: { title, by, type } })).ok()).toBe(
      true,
    );
  await page.goto(host);
  await page.getByRole('button', { name: 'List', exact: true }).click();
  await page.getByRole('button', { name: 'Filters', exact: true }).click();
  const author = page.getByRole('combobox', { name: 'Author', exact: true });
  await expect(author.locator('option')).toHaveText(['Any author', 'ada', 'grace']);
  await page.getByRole('combobox', { name: 'Worker', exact: true }).focus();
  await page.keyboard.press('Tab');
  await expect(author).toBeFocused();
  await author.selectOption('ada');
  await expect(page.locator('tbody tr')).toHaveText([/Filed by ada/, /Filed by ada/]);
  await page.getByRole('combobox', { name: 'Type', exact: true }).selectOption('bug');
  await expect(page.locator('tbody tr')).toHaveText([/Filed by ada one/]);
  await author.selectOption('grace');
  await expect(page.locator('tbody tr')).toHaveText([/Filed by grace/]);
  await page.getByRole('button', { name: 'Clear filters' }).click();
  await expect(author).toHaveValue('');
  await expect(page.locator('tbody tr').filter({ hasText: 'Filed by' })).toHaveCount(3);
});

test('the workers page asks an agent on another machine to set up a worker', async ({
  host,
  page,
}) => {
  await page.addInitScript(() => localStorage.setItem('issue-lab.worker', 'morgan'));
  await page.goto(host);
  const api = new URL('api/', page.url()).href;
  await page.request.post(api + 'workspace/team/join', {
    data: { worker: 'morgan', kind: 'human' },
  });
  await page.request.post(api + 'workspace/team/join', {
    data: { worker: 'office-pc-claude', kind: 'agent' },
  });
  const saved = await page.request.patch(api + 'worker', {
    data: { repo: 'https://github.com/example/game.git', publish: 'main', checks: ['npm test'] },
  });
  expect(saved.ok()).toBe(true);
  await page.reload();
  await page.getByRole('link', { name: 'Workers', exact: true }).click();
  const section = page.getByRole('region', { name: 'Run a worker on another machine' });
  await expect(section.getByText('npm test', { exact: true })).toBeVisible();
  await expect(section.getByText('pushed to main')).toBeVisible();
  await expect(section.getByRole('link', { name: 'these steps' })).toHaveAttribute(
    'href',
    'worker-setup.md',
  );
  await section.getByLabel('Agent').selectOption('office-pc-claude');
  await section.getByRole('button', { name: 'Send setup request' }).click();
  await expect(section.getByRole('status')).toContainText('Sent command #');
  const commands = await (
    await page.request.get(api + 'workspace/commands?to=office-pc-claude')
  ).json();
  expect(commands[0].author).toBe('morgan');
  expect(commands[0].text).toContain('worker_setup tool');
});

test('workers carry creature names the owner can rename, and stages show their icons', async ({
  page,
  host,
}) => {
  await page.request.post(host + '/api/team/join', {
    data: { worker: 'office-pc-claude', kind: 'agent' },
  });
  await page.goto(host);
  await expect(page.locator('.lane .dot.new')).toHaveCSS('mask-image', /circle-dashed\.svg/);
  await expect(page.locator('.lane .dot.verified')).toHaveCSS('mask-image', /package-check\.svg/);
  await page.getByRole('link', { name: 'Workers', exact: true }).click();
  const card = page.locator('.workers article').filter({ hasText: 'office-pc-claude' });
  const name = card.locator('.who strong');
  await expect(name).not.toHaveText('office-pc-claude');
  await expect(name).not.toHaveText('');
  await card.getByText('Rename', { exact: true }).click();
  await card.getByLabel('Display name for office-pc-claude').fill('Office Kraken');
  await card.getByRole('button', { name: 'Save name' }).click();
  await expect(name).toHaveText('Office Kraken');
  await page.reload();
  await expect(name).toHaveText('Office Kraken');
  await card.getByText('Rename', { exact: true }).click();
  await card.getByRole('button', { name: 'Use a creature name' }).click();
  await expect(name).not.toHaveText('Office Kraken');
});

test('a question keeps one readable column with its reply actions on the attach line', async ({
  page,
  host,
}) => {
  await page.setViewportSize({ width: 1440, height: 900 });
  await page.goto(host);
  await page.getByRole('link', { name: /^Questions/ }).click();
  const question = page.locator('article.question').first();
  expect((await question.boundingBox())!.width).toBeLessThanOrEqual(920);
  const attach = (await question.getByText('Attach files', { exact: true }).boundingBox())!;
  const send = (await question.getByRole('button', { name: 'Send reply' }).boundingBox())!;
  expect(Math.abs(attach.y + attach.height / 2 - (send.y + send.height / 2))).toBeLessThan(4);
  expect(send.x).toBeGreaterThan(attach.x + attach.width);
  await page.setViewportSize({ width: 390, height: 844 });
  await expect(question.getByRole('button', { name: 'Send reply' })).toBeVisible();
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
});

test('activity rows line up and every time reads as a 24-hour clock', async ({ page, host }) => {
  const created = await page.request.post(host + '/api/items', {
    data: { title: 'Align activity' },
  });
  const { id } = await created.json();
  const text = 'Fixed in abc123.\n' + 'A long explanation of the cause, '.repeat(40);
  expect(
    (
      await page.request.post(host + '/api/items/' + id + '/notes', {
        data: { by: 'reviewer', text },
      })
    ).ok(),
  ).toBe(true);
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto(host + '/#activity');
  const rows = page.locator('.event');
  await expect(rows.first()).toBeVisible();
  const boxes = await rows.evaluateAll((all) =>
    all.map((row) => {
      const avatar = row.querySelector('.avatar')!.getBoundingClientRect();
      const body = row.querySelector('.avatar + div')!.getBoundingClientRect();
      return { width: Math.round(avatar.width), left: Math.round(body.left) };
    }),
  );
  expect(boxes.length).toBeGreaterThan(1);
  expect(new Set(boxes.map((b) => b.width)).size).toBe(1);
  expect(new Set(boxes.map((b) => b.left)).size).toBe(1);
  const times = await page.locator('.event time').allTextContents();
  expect(times.length).toBeGreaterThan(0);
  for (const time of times) expect(time).toMatch(/\d{2}:\d{2}:\d{2}$/);
  expect(times.join(' ')).not.toMatch(/\b[AP]M\b/);
});

test('claiming an issue moves it to Active and claimed issues lead the list', async ({
  page,
  host,
}) => {
  const api = host + '/api/';
  for (const title of ['Urgent but unclaimed', 'Minor but claimed']) {
    const priority = title.startsWith('Urgent') ? 1 : 4;
    expect((await page.request.post(api + 'items', { data: { title, priority } })).ok()).toBe(true);
  }
  const items = (await (await page.request.get(api + 'board')).json()).items;
  const minor = items.find((t: { title: string }) => t.title === 'Minor but claimed');
  await page.request.post(api + 'team/join', { data: { worker: 'builder', kind: 'agent' } });
  const claimed = await page.request.post(api + 'team/claim', {
    data: { worker: 'builder', item: minor.id },
  });
  expect((await claimed.json()).status).toBe('active');
  await page.goto(host);
  const active = page
    .locator('.lane')
    .filter({ has: page.getByRole('heading', { name: 'Active' }) });
  await expect(active.locator('.card').filter({ hasText: 'Minor but claimed' })).toBeVisible();
  await page.getByRole('button', { name: 'List' }).click();
  const rows = page.locator('table tbody tr');
  await expect(rows.filter({ hasText: 'Urgent but unclaimed' })).toBeVisible();
  const titles = await rows.allTextContents();
  const unclaimed = titles.findIndex((t) => t.includes('Urgent but unclaimed'));
  const mine = titles.findIndex((t) => t.includes('Minor but claimed'));
  expect(mine).toBeGreaterThanOrEqual(0);
  expect(mine).toBeLessThan(unclaimed);
  // Every claimed row comes before every unclaimed one.
  const workers = await rows.evaluateAll((all) =>
    all.map((row) => !row.textContent!.includes('Unclaimed')),
  );
  expect(workers.indexOf(false) === -1 || workers.lastIndexOf(true) < workers.indexOf(false)).toBe(
    true,
  );
});
