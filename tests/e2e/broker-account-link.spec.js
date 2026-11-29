import { test, expect } from '@playwright/test';

async function mountAccount(page) {
  await page.goto('/static/js/modules.config.json');
  await page.setContent('<main></main>');
  await page.evaluate(async () => {
    const { createAuthClient, createBrokerHttpAdapter } = await import('/static/js/services/authClient.js');
    await import('/static/js/components/AuthStatus.lit.js');
    const state = { mode: 'broker', status: 'signed_in',
      account: { uuid: 'fresh-identity', name: 'New Entra User', email: '' },
      capabilities: { pat: false, enrollment: false, logout: true, deleteAccount: false,
        reauthenticate: false, linkAccount: true } };
    const authentication = createAuthClient({ initialState: state, instance: '/',
      onAccountChanged: async () => {},
      adapter: createBrokerHttpAdapter({ apiUrl: '/api', fetchImpl: fetch,
        presentLogin: async () => false }) });
    const status = document.createElement('auth-status');
    status.authentication = authentication;
    document.body.appendChild(status);
    await status.updateComplete;
  });
}

test('sign-in collects an email and applies the returned account', async ({ page }) => {
  const requests = [];
  await page.route('**/api/auth/email', async route => {
    requests.push(route.request().postDataJSON());
    await route.fulfill({ json: { mode: 'broker', status: 'signed_in',
      account: { uuid: 'existing-owner', name: 'Existing Owner', email: 'owner@example.test' },
      permissions: ['admin'], capabilities: { pat: false, enrollment: false, logout: true,
        deleteAccount: false, reauthenticate: false, linkAccount: false } } });
  });
  await mountAccount(page);
  await page.getByLabel('Email address').fill('owner@example.test');
  await page.getByRole('button', { name: 'Continue', exact: true }).click();
  await expect(page.getByText('owner@example.test')).toBeVisible();
  expect(requests).toEqual([{ email: 'owner@example.test' }]);
});

test('sign-in preserves the entered email on rejection', async ({ page }) => {
  await page.route('**/api/auth/email', route => route.fulfill({
    status: 409, json: { detail: { message: 'Email address is already in use' } },
  }));
  await mountAccount(page);
  await page.getByLabel('Email address').fill('claimed@example.test');
  await page.getByRole('button', { name: 'Continue', exact: true }).click();
  await expect(page.getByText('Email address is already in use')).toBeVisible();
  await expect(page.getByLabel('Email address')).toHaveValue('claimed@example.test');
  await expect(page.getByRole('button', { name: 'Continue', exact: true })).toBeEnabled();
});