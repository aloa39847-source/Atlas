const { chromium } = require('playwright');
const fs = require('node:fs');
const path = require('node:path');

const baseURL = (process.env.ATLAS_BASE_URL || '').replace(/\/$/, '');
const email = process.env.ATLAS_AUDIT_EMAIL || '';
const password = process.env.ATLAS_AUDIT_PASSWORD || '';
const outDir = process.env.ATLAS_REPORT_DIR || path.join(process.cwd(), 'results');

if (!baseURL || !email || !password) {
  throw new Error('Missing authenticated audit environment configuration.');
}
fs.mkdirSync(outDir, { recursive: true });

(async () => {
  const report = {
    startedAt: new Date().toISOString(),
    target: 'isolated temporary production-image container; Demo/Shadow ledger only',
    checks: [],
    consoleErrors: [],
    pageErrors: [],
    failedRequests: [],
    httpErrors: [],
    unsafeExecutionRequests: [],
    shadowOrder: null,
    shadowClose: null,
    screenshot: 'atlas-authenticated-demo.png'
  };
  const check = (name, passed, details) => {
    report.checks.push({ name, passed: Boolean(passed), details: String(details || '') });
  };
  const browser = await chromium.launch({ headless: true });
  try {
    const context = await browser.newContext({
      viewport: { width: 1440, height: 1000 },
      ignoreHTTPSErrors: false
    });
    const page = await context.newPage();
    const apiResponses = [];

    page.on('console', msg => {
      if (msg.type() === 'error') report.consoleErrors.push(msg.text());
    });
    page.on('pageerror', error => report.pageErrors.push(error.message));
    page.on('requestfailed', request => {
      report.failedRequests.push({
        url: request.url(),
        error: request.failure()?.errorText || 'request failed'
      });
    });
    page.on('response', response => {
      const url = response.url();
      let pathname = '';
      try { pathname = new URL(url).pathname; } catch {}
      if (pathname.startsWith('/api/')) {
        apiResponses.push({ pathname, status: response.status() });
      }
      if (response.status() >= 400 && !pathname.endsWith('/favicon')) {
        report.httpErrors.push({ status: response.status(), url });
      }
      if (/\/api\/(master\/start|binance\/.*\/(?:order|orders|trade)(?:\/|$)|orders\/submit)/i.test(pathname)) {
        report.unsafeExecutionRequests.push({ pathname, method: response.request().method(), status: response.status() });
      }
    });

    const healthResponse = await page.request.get(baseURL + '/api/health', { timeout: 15000 });
    const health = await healthResponse.json().catch(() => ({}));
    check('Temporary app health', healthResponse.ok() && health?.ok === true, 'HTTP ' + healthResponse.status());

    const authResponse = await page.request.get(baseURL + '/api/auth/status', { timeout: 15000 });
    const authStatus = await authResponse.json().catch(() => ({}));
    check(
      'Temporary app requires authentication and has an isolated test user',
      authResponse.ok() && authStatus?.auth_required === true && authStatus?.has_user === true,
      'HTTP ' + authResponse.status() + '; auth_required=' + Boolean(authStatus?.auth_required) + '; has_user=' + Boolean(authStatus?.has_user)
    );

    await page.goto(baseURL + '/', { waitUntil: 'domcontentloaded', timeout: 45000 });
    await page.locator('input[autocomplete="username"]').waitFor({ timeout: 15000 });
    await page.locator('input[autocomplete="username"]').fill(email);
    await page.locator('input[autocomplete="current-password"]').fill(password);

    const loginResponsePromise = page.waitForResponse(response => {
      try { return new URL(response.url()).pathname === '/api/auth/login'; } catch { return false; }
    }, { timeout: 20000 });
    const meResponsePromise = page.waitForResponse(response => {
      try { return new URL(response.url()).pathname === '/api/auth/me'; } catch { return false; }
    }, { timeout: 20000 });
    await page.locator('.tt-login button.tt-primary').click();
    const loginResponse = await loginResponsePromise;
    const loginBody = await loginResponse.json().catch(() => ({}));
    check(
      'Dashboard login accepts the temporary allowlisted account',
      loginResponse.status() === 200 && Boolean(loginBody?.token),
      'HTTP ' + loginResponse.status()
    );

    const meResponse = await meResponsePromise;
    const meBody = await meResponse.json().catch(() => ({}));
    check('Authenticated session is established', meResponse.ok() && meBody?.authenticated === true, 'HTTP ' + meResponse.status());

    await page.locator('.tt-nav').waitFor({ timeout: 20000 });
    await page.getByRole('heading', { name: 'TITAN' }).waitFor({ timeout: 20000 });
    const stateResponse = await page.evaluate(async () => {
      const token = sessionStorage.getItem('titan_token') || '';
      const response = await fetch('/api/system/status', {
        headers: token ? { Authorization: 'Bearer ' + token } : {}
      });
      return { status: response.status, body: await response.json().catch(() => ({})) };
    });
    const initialState = stateResponse.body?.state || {};
    check(
      'Authenticated system status is readable and isolated target is Demo',
      stateResponse.status === 200 && initialState.account_target === 'demo' && initialState.environment_mode === 'demo',
      'HTTP ' + stateResponse.status + '; account_target=' + initialState.account_target + '; environment_mode=' + initialState.environment_mode
    );
    check(
      'Demo worker remains stopped before interaction testing',
      initialState.bot_run_state === 'stopped' && initialState.emergency_stop !== true && initialState.live_confirmed_by_user !== true,
      'bot_run_state=' + initialState.bot_run_state + '; emergency_stop=' + Boolean(initialState.emergency_stop) + '; live_confirmed=' + Boolean(initialState.live_confirmed_by_user)
    );

    await page.locator('.tt-nav').getByRole('button', { name: /التداول/ }).click();
    await page.locator('.tt-trading-layout').waitFor({ timeout: 15000 });
    const orderForm = page.locator('.tt-trading-layout form.tt-order-form');
    await orderForm.locator('select').selectOption('limit');
    const numericInputs = orderForm.locator('input[type="number"]');
    await numericInputs.nth(0).fill('60000');
    await numericInputs.nth(1).fill('0.001');

    const shadowOrderPromise = page.waitForResponse(response => {
      try { return new URL(response.url()).pathname === '/api/shadow/order'; } catch { return false; }
    }, { timeout: 20000 });
    await orderForm.getByRole('button', { name: /إرسال أمر Shadow/ }).click();
    const shadowOrderResponse = await shadowOrderPromise;
    const shadowOrderBody = await shadowOrderResponse.json().catch(() => ({}));
    report.shadowOrder = {
      status: shadowOrderResponse.status(),
      ok: shadowOrderBody?.ok === true,
      orderStatus: shadowOrderBody?.order?.status || null,
      positionId: shadowOrderBody?.position?.id ?? null
    };
    const shadowPositionId = shadowOrderBody?.position?.id ?? null;
    check(
      'Demo Shadow order is filled in the temporary internal ledger',
      shadowOrderResponse.ok() && shadowOrderBody?.ok === true && Boolean(shadowOrderBody?.order?.id) && Boolean(shadowPositionId),
      'HTTP ' + shadowOrderResponse.status() + '; order_status=' + report.shadowOrder.orderStatus + '; position_created=' + Boolean(shadowPositionId)
    );
    await page.getByText('تم تسجيل أمر Shadow التجريبي.', { exact: false }).waitFor({ timeout: 15000 });

    await page.locator('.tt-nav').getByRole('button', { name: /المحفظة/ }).click();
    const closeButton = page.locator('.tt-position-close').filter({ hasText: 'إغلاق' }).last();
    await closeButton.waitFor({ timeout: 20000 });
    check('Demo Shadow position appears in the authenticated portfolio', await closeButton.isVisible(), 'position_id=' + shadowPositionId);

    page.once('dialog', dialog => dialog.accept());
    const closeResponsePromise = page.waitForResponse(response => {
      try { return /^\/api\/positions\/\d+\/close$/.test(new URL(response.url()).pathname); } catch { return false; }
    }, { timeout: 20000 });
    await closeButton.click();
    const closeResponse = await closeResponsePromise;
    const closeBody = await closeResponse.json().catch(() => ({}));
    report.shadowClose = {
      status: closeResponse.status(),
      ok: closeBody?.ok === true,
      queued: closeBody?.queued === true,
      positionId: closeBody?.position_id ?? shadowPositionId
    };
    check(
      'Demo Shadow position closes through the protected close-position route',
      closeResponse.ok() && closeBody?.ok === true && closeBody?.queued !== true,
      'HTTP ' + closeResponse.status() + '; queued=' + Boolean(closeBody?.queued)
    );
    await page.getByText('تم إغلاق مركز Demo Shadow وتحديث المحفظة.', { exact: false }).waitFor({ timeout: 15000 });
    await page.getByText('لا توجد مراكز مفتوحة', { exact: true }).waitFor({ timeout: 15000 });
    check('Temporary Demo portfolio has no open positions after close', true, 'open positions = 0');

    const finalState = await page.evaluate(async () => {
      const token = sessionStorage.getItem('titan_token') || '';
      const response = await fetch('/api/system/status', {
        headers: token ? { Authorization: 'Bearer ' + token } : {}
      });
      return { status: response.status, body: await response.json().catch(() => ({})) };
    });
    const final = finalState.body?.state || {};
    check(
      'No trading worker or Live approval was activated by the audit',
      finalState.status === 200 && final.account_target === 'demo' && final.bot_run_state === 'stopped' &&
        final.live_confirmed_by_user !== true && final.emergency_stop !== true,
      'HTTP ' + finalState.status + '; account_target=' + final.account_target + '; bot_run_state=' + final.bot_run_state + '; live_confirmed=' + Boolean(final.live_confirmed_by_user)
    );
    check('No Binance order or master-start endpoint was called', report.unsafeExecutionRequests.length === 0, JSON.stringify(report.unsafeExecutionRequests));

    await page.screenshot({ path: path.join(outDir, report.screenshot), fullPage: true });
    check('No uncaught browser JavaScript exceptions', report.pageErrors.length === 0, report.pageErrors.join(' | '));
    check('No browser console errors', report.consoleErrors.length === 0, report.consoleErrors.join(' | '));
    const firstPartyErrors = apiResponses.filter(item => item.status >= 400);
    check('No failed authenticated Atlas API calls', firstPartyErrors.length === 0, JSON.stringify(firstPartyErrors));

    report.finishedAt = new Date().toISOString();
    report.summary = {
      passed: report.checks.filter(item => item.passed).length,
      failed: report.checks.filter(item => !item.passed).length
    };
    report.passed = report.summary.failed === 0;
    fs.writeFileSync(path.join(outDir, 'report.json'), JSON.stringify(report, null, 2));
    const esc = value => String(value).replace(/[&<>]/g, char => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' }[char]));
    const rows = report.checks.map(item =>
      '<tr><td>' + (item.passed ? 'PASS' : 'FAIL') + '</td><td>' + esc(item.name) + '</td><td><pre>' + esc(item.details) + '</pre></td></tr>'
    ).join('');
    const html = '<!doctype html><meta charset="utf-8"><title>Atlas Authenticated Demo Audit</title><h1>Atlas Authenticated Demo Audit</h1><p>Target: isolated temporary app / Demo Shadow only</p><p>Result: ' +
      (report.passed ? 'PASS' : 'FAIL') + ' — ' + report.summary.passed + ' passed, ' + report.summary.failed +
      ' failed</p><table border="1" cellpadding="8"><tr><th>Status</th><th>Check</th><th>Details</th></tr>' + rows +
      '</table><h2>Screenshot</h2><img src="' + report.screenshot + '" style="max-width:100%">';
    fs.writeFileSync(path.join(outDir, 'report.html'), html);
    console.log(JSON.stringify({ passed: report.passed, summary: report.summary }));
    if (!report.passed) process.exitCode = 1;
  } catch (error) {
    report.fatalError = error.message;
    report.finishedAt = new Date().toISOString();
    report.summary = {
      passed: report.checks.filter(item => item.passed).length,
      failed: report.checks.filter(item => !item.passed).length + 1
    };
    report.passed = false;
    fs.writeFileSync(path.join(outDir, 'report.json'), JSON.stringify(report, null, 2));
    throw error;
  } finally {
    await browser.close();
  }
})().catch(error => {
  console.error(error.message);
  process.exit(2);
});
