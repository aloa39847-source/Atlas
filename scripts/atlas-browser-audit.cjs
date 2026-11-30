const { chromium } = require('playwright');
const fs = require('node:fs');
const path = require('node:path');

const baseURL = (process.env.ATLAS_BASE_URL || 'http://127.0.0.1:8000').replace(/\/$/, '');
const outDir = process.env.ATLAS_REPORT_DIR || path.join(process.cwd(), 'results');
fs.mkdirSync(outDir, { recursive: true });

(async () => {
  const results = {
    startedAt: new Date().toISOString(),
    baseURL,
    checks: [],
    consoleErrors: [],
    pageErrors: [],
    failedRequests: [],
    httpErrors: [],
    screenshot: 'atlas-dashboard.png'
  };
  const check = (name, passed, details = '') => results.checks.push({ name, passed: Boolean(passed), details: String(details || '') });
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, ignoreHTTPSErrors: false });
    const authMeRequests = [];
    page.on('request', request => {
      try {
        if (new URL(request.url()).pathname === '/api/auth/me') authMeRequests.push(request.url());
      } catch {}
    });
    page.on('console', msg => { if (msg.type() === 'error') results.consoleErrors.push(msg.text()); });
    page.on('pageerror', error => results.pageErrors.push(error.message));
    page.on('requestfailed', request => results.failedRequests.push({ url: request.url(), error: request.failure()?.errorText || 'request failed' }));
    page.on('response', response => {
      if (response.status() >= 400 && !response.url().includes('/favicon')) {
        results.httpErrors.push({ status: response.status(), url: response.url() });
      }
    });

    let health;
    try {
      const response = await page.request.get(baseURL + '/api/health', { timeout: 15000 });
      health = { status: response.status(), body: await response.json().catch(() => ({})) };
      check('API health endpoint', response.ok() && health.body?.ok === true, JSON.stringify(health));
    } catch (error) {
      check('API health endpoint', false, error.message);
    }

    let authStatus;
    try {
      const response = await page.request.get(baseURL + '/api/auth/status', { timeout: 15000 });
      authStatus = { status: response.status(), body: await response.json().catch(() => ({})) };
      check('Authentication status endpoint responds', response.ok(), JSON.stringify(authStatus));
    } catch (error) {
      check('Authentication status endpoint responds', false, error.message);
    }

    let navigation;
    try {
      navigation = await page.goto(baseURL + '/', { waitUntil: 'domcontentloaded', timeout: 45000 });
    } catch (error) {
      results.navigationError = error.message;
    }
    check('Dashboard page returns HTTP 200', Boolean(navigation && navigation.status() === 200), navigation ? 'HTTP ' + navigation.status() : results.navigationError);
    await page.waitForTimeout(1500);
    const title = await page.title().catch(() => '');
    const bodyText = await page.locator('body').innerText({ timeout: 10000 }).catch(() => '');
    const bodyVisible = await page.locator('body').isVisible().catch(() => false);
    check('Dashboard document renders', bodyVisible && bodyText.trim().length > 0, 'title=' + title + '; bodyCharacters=' + bodyText.trim().length);
    const scriptCount = await page.locator('script[src]').count().catch(() => 0);
    check('Frontend JavaScript bundles are referenced', scriptCount > 0, 'scriptCount=' + scriptCount);
    check(
      'Anonymous dashboard boot avoids unnecessary session lookup',
      authMeRequests.length === 0,
      'auth_required=' + Boolean(authStatus?.body?.auth_required) + '; requests=' + JSON.stringify(authMeRequests)
    );

    await page.screenshot({ path: path.join(outDir, results.screenshot), fullPage: true }).catch(error => {
      results.screenshotError = error.message;
    });
    check('Browser page has no uncaught JavaScript exceptions', results.pageErrors.length === 0, results.pageErrors.join(' | '));
    check('Browser console has no error messages', results.consoleErrors.length === 0, results.consoleErrors.join(' | '));
    check('No failed browser network requests', results.failedRequests.length === 0, JSON.stringify(results.failedRequests));
    check('No HTTP error responses', results.httpErrors.length === 0, JSON.stringify(results.httpErrors));

    results.finishedAt = new Date().toISOString();
    results.passed = results.checks.every(item => item.passed);
    results.summary = { passed: results.checks.filter(item => item.passed).length, failed: results.checks.filter(item => !item.passed).length };
    fs.writeFileSync(path.join(outDir, 'report.json'), JSON.stringify(results, null, 2));
    const rows = results.checks.map(item => '<tr><td>' + (item.passed ? 'PASS' : 'FAIL') + '</td><td>' + item.name + '</td><td><pre>' + item.details.replace(/[&<>]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;'}[c])) + '</pre></td></tr>').join('');
    const html = '<!doctype html><meta charset="utf-8"><title>Atlas Browser Audit</title><h1>Atlas Browser Audit</h1><p>Target: ' + baseURL + '</p><p>Result: ' + (results.passed ? 'PASS' : 'FAIL') + ' — ' + results.summary.passed + ' passed, ' + results.summary.failed + ' failed</p><table border="1" cellpadding="8"><tr><th>Status</th><th>Check</th><th>Details</th></tr>' + rows + '</table><h2>Screenshot</h2><img src="' + results.screenshot + '" style="max-width:100%">';
    fs.writeFileSync(path.join(outDir, 'report.html'), html);
    console.log(JSON.stringify({ passed: results.passed, summary: results.summary, report: path.join(outDir, 'report.json') }));
    if (!results.passed) process.exitCode = 1;
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exit(2); });
