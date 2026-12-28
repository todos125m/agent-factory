// Run from the repository root with playwright-core available and CHROME_PATH set.
// All requests are intercepted, including the API. No account, database or outside connection needed.
const {chromium} = require('playwright-core');
const assert = require('node:assert/strict');
const path = require('node:path');

async function check(browser, locale, width, dark) {
  const page = await browser.newPage({viewport:{width, height:860}, colorScheme:dark ? 'dark' : 'light'});
  page.setDefaultTimeout(6000);
  const errors = [];
  page.on('pageerror', err => errors.push(err.message));
  const fa = locale === 'fa';
  const claim = fa ? 'در این نظرسنجی ۴۲ شرکت حضور داشتند.' : 'The survey included 42 companies.';
  const url = 'https://www.census.gov/reports/' + 'a'.repeat(105);
  const link = {host:'census.gov', url, title:fa ? 'گزارش نظرسنجی شرکت‌ها' : 'Company survey',
    tier:1, observed:true, page_age:'2025-02-03', excerpt:claim, status:'supported'};
  const evidence = {checked_at:'2026-12-28T13:00:00Z', reviews:[
    {status:'supported', links:[link]}, {status:'conflict', links:[{...link,status:'conflict'}]},
    {status:'not_observed', links:[{host:'census.gov', url:url+'x', tier:1, observed:false, status:'not_observed'}]}]};
  const findings = [claim, claim.replace('42','45').replace('۴۲','۴۵'), fa ? 'بازار بزرگ‌تر شده است.' : 'The market grew.']
    .map((claim,i) => ({type:i ? 'INFERENCE' : 'FACT', claim, basis:i===2 ? url+'x' : url}));
  const output = {summary:fa ? 'دو ادعا به بررسی بیشتر نیاز دارند.' : 'Two claims need further review.', findings};
  const routes = {
    '/auth/state':{signed_in:true}, '/auth/me':{id:1, name:'Test'}, '/users/1/preferences':{ui_locale:locale},
    '/inbox':[], '/projects/1':{id:1,title:fa ? 'تحقیق بازار' : 'Market research',stage:'DISCOVERY',mode:'automatic'},
    '/projects/1/tasks':[{id:2,title:fa ? 'بررسی گزارش‌ها' : 'Review reports',status:'COMPLETED',
      risk:'low',owner:'researcher',depends_on:[],output}],
    '/projects/1/events':[{type:'task.completed',task_id:2,payload:{evidence}}], '/projects/1/usage':{}
  };
  await page.route('**/*', route => {
    const pathname = new URL(route.request().url()).pathname;
    if (pathname.startsWith('/app/')) {
      return route.fulfill({path:path.resolve('web',pathname.slice(5) || 'index.html')});
    }
    return route.fulfill({json:routes[pathname] || []});
  });
  await page.goto('http://localhost/app/#projects/1');
  await page.getByRole('tab').nth(1).click();
  const rows = page.locator('.evidence-item');
  assert.equal(await rows.count(),3);
  await rows.first().locator('summary').focus();
  await page.keyboard.press('Enter');
  assert.equal(await rows.first().locator('blockquote').innerText(),claim);
  assert.equal(await rows.first().locator('a').getAttribute('href'),url);
  await rows.nth(2).locator('summary').click();
  assert.equal(await rows.nth(2).locator('a').count(),0);
  assert.equal(await page.locator('html').getAttribute('dir'),fa?'rtl':'ltr');
  await page.evaluate(() => document.fonts.ready);
  await page.evaluate(() => window.scrollTo(0,0));
  assert(await page.locator('.topbar h1').evaluate(el => el.scrollWidth <= el.clientWidth));
  if (process.env.EVIDENCE_SHOTS) await page.screenshot({
    path:path.join(process.env.EVIDENCE_SHOTS,locale+'-'+width+'.png')});
  assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  assert.equal(await page.locator('.evidence-list').evaluate(el => el.scrollWidth <= el.clientWidth),true);
  routes['/projects/1/events'] = [];
  await page.reload();
  await page.getByRole('tab').nth(1).click();
  assert.equal(await page.locator('.is-legacy').count(),3);
  assert.equal(await page.locator('.ev-fact').count(),0);
  routes['/projects/1/events'] = [{type:'task.completed', task_id:2, payload:{structured:true}}];
  await page.reload();
  await page.getByRole('tab').nth(1).click();
  assert.equal(await page.locator('.structured-output').count(),1);
  assert.equal(await rows.count(),0);
  assert.deepEqual(errors,[]);
  await page.close();
  console.log('OK',locale,width,dark?'dark':'light');
}

(async () => {
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,headless:true});
  try {
    for (const locale of ['fa','en','tr']) {
      await check(browser,locale,360,locale==='en');
      await check(browser,locale,1280,locale!=='en');
    }
  } finally { await browser.close(); }
})().catch(err => { console.error(err); process.exitCode=1; });
