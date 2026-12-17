const { test, expect } = require('@playwright/test');
test.use({ serviceWorkers: 'block' });

test('Discord channel defaults use the destination catalog and can return to inheritance', async ({page}) => {
  const id = '123456789012345678';
  const channel = {id, project: 'demo', mode: '', provider: '', model: '', effort: '', options_count: 0, revision: 'v1'};
  const data = {channels: [channel], mode: 'ask', models: [
    {provider: 'codex', model: 'fast', efforts: ['medium', 'high']},
    {provider: 'claudeAgent', model: 'deep', efforts: ['low']},
  ]};
  const saves = [];
  await page.route('**/api/v1/discord/models', route => {
    const req = route.request();
    expect(req.headers()['x-grave-client']).toBe('1');
    if (req.method() === 'POST') {
      const body = req.postDataJSON();
      saves.push(body);
      Object.assign(channel, body, {revision: 'v2'});
    }
    return route.fulfill({json: data});
  });
  await page.goto('/grave/#discord-models');
  await expect(page.locator('#discord-channel')).toBeVisible();
  await expect(page.locator('#discord-model')).toBeHidden();
  await page.selectOption('#discord-provider', 'claudeAgent');
  await expect(page.locator('#discord-model')).toHaveValue('deep');
  await page.selectOption('#discord-provider', 'codex');
  await page.selectOption('#discord-effort', 'high');
  await page.selectOption('#discord-mode', 'auto');
  await page.click('#discord-save');
  await expect(page.locator('#discord-status')).toHaveText('Channel saved.');
  expect(saves[0]).toEqual({channel:id, revision:'v1', provider:'codex', model:'fast', effort:'high', mode:'auto'});
  await page.selectOption('#discord-provider', '');
  await page.click('#discord-save');
  await expect(page.locator('#discord-status')).toHaveText('Channel saved.');
  expect(saves[1]).toEqual({channel:id, revision:'v2', provider:'', model:'', effort:'', mode:'auto'});
});

test('a missing model is preserved and stale edits require a reload', async ({page}) => {
  const channel = {id:'123456789012345678', project:'demo', mode:'', provider:'old', model:'retired',
    effort:'high', options_count:1, revision:'one'};
  let submissions = 0;
  await page.route('**/api/v1/discord/models', route => {
    if (route.request().method() === 'POST') {
      submissions++;
      Object.assign(channel, {provider:'codex', model:'fast', effort:'', revision:'two'});
      return route.fulfill({status:409, json:{output:'Channel changed.'}});
    }
    return route.fulfill({json:{channels:[channel], mode:'ask', models:[{provider:'codex', model:'fast', efforts:[]}]}});
  });
  await page.goto('/grave/#discord-models');
  await expect(page.locator('#discord-model')).toHaveValue('retired');
  await expect(page.locator('#discord-save')).toBeDisabled();
  await page.selectOption('#discord-provider', '');
  await page.click('#discord-save');
  await expect(page.locator('#discord-status')).toContainText('Reload');
  await page.click('#discord-reload');
  await expect(page.locator('#discord-model')).toHaveValue('fast');
  expect(submissions).toBe(1);
});

test('Manage here reads Discord setup only from the selected grave', async ({page, request, baseURL}) => {
  const { origins, selectedURL, remote } = require('./origins');
  const writes = await origins(page, request, baseURL);
  const reads = [];
  page.on('request', req => {
    if (req.url().endsWith('/api/v1/discord/models') && req.method() === 'GET') reads.push(req.url());
  });
  await page.goto(selectedURL+'#discord-models');
  await expect(page.locator('#discord-info')).toContainText('No channels yet');
  expect(reads).toEqual([remote+'/grave/api/v1/discord/models']);
  expect(writes).toEqual([]);
  await page.unrouteAll({behavior: 'ignoreErrors'});
});
